"""Send a native head-conditional merge for an approved, registered specification PR."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from .issue_context import merge_closing_issue_references
from .merge_operation_adapter import attempt_merge, controller_merge_sender
from .merge_operation_state import EffectName, EffectState, MergeOperation, MergeOperationIdentity, MergeOperationStore, get_merge_operation_store
from .planning_pr_observer import PlanningPrObservation
from .pr_automation_guard import assess_pr_automation
from .specification_adoption import AdoptionOutcome, SpecificationAdoptionService
from .specification_candidate_checks import require_passing_head_checks
from .specification_candidate_publication import _git
from .specification_candidate_state import CandidateTicket
from .specification_candidates import PublishedPass
from .specification_repository import ResolvedRepositoryIdentity
from .specification_work_state import SpecificationMergeAttempt
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowPrBinding

if TYPE_CHECKING:
    from .automation_engine import AutomationEngine

_MERGE_POLICY_FIELDS = (("squash", "allow_squash_merge"), ("merge", "allow_merge_commit"), ("rebase", "allow_rebase_merge"))


def _merge_methods(planning: GitHubClient, target: ResolvedRepositoryIdentity) -> dict[str, bool]:
    # Repository metadata is visible at Metadata read, but GitHub exposes merge
    # settings at Contents write, the scope already required for the merge PUT.
    api = planning.api_for(target.canonical_name, required_permissions={"contents": "write"}, extra_headers={"Cache-Control": "no-cache"})
    repo = api.repos.get(*target.canonical_name.split("/"))
    repository_id = repo.get("id")
    if repo.get("full_name") != target.canonical_name or (target.repository_id is not None and (type(repository_id) is not int or repository_id != target.repository_id)):
        raise ValueError("Native specification repository differs from the recorded target")
    return {method: repo[key] for method, key in _MERGE_POLICY_FIELDS if type(repo.get(key)) is bool}


def check_planning_merge(planning: GitHubClient, checkout: Path, binding: WorkflowPrBinding, target: ResolvedRepositoryIdentity, number: int, sha: str) -> None:
    repo = target.canonical_name
    guard = assess_pr_automation(planning, repo, number)
    if not guard.allowed or guard.head_sha != sha:
        raise ValueError(guard.reason or "The current specification PR is unavailable for automation")
    pr = planning.get_pull_request_metadata_strict(repo, number)
    base, head = pr["base"], pr["head"]
    if (
        (pr.get("number"), pr.get("state"), base["repo"]["full_name"], base["ref"], head["repo"]["full_name"], head["ref"], head["sha"]) != (number, "open", repo, target.target_branch, binding.head_repository, binding.head_ref, sha)
        or target.repository_id is not None
        and (base["repo"].get("id") != target.repository_id or head["repo"].get("id") != target.repository_id)
    ):
        raise ValueError("Specification PR no longer identifies the approved native repository, branch and head")
    if pr.get("draft") is not False or pr.get("merged") is not False or pr.get("mergeable") is not True or pr.get("mergeable_state") != "clean":
        raise ValueError("The native specification PR and its applicable checks are not clear to merge")
    checks = planning.get_check_runs_for_ref_strict(repo, sha)
    require_passing_head_checks(sha, checks)
    # GitHub can close Issues through manual associations or through commit messages
    # integrated into the target branch. Inspect both before authorizing a send.
    messages = _git(checkout, "log", "--format=%B%x00", base["sha"] + ".." + sha, "--").decode()
    if not isinstance(pr.get("body"), str) or not isinstance(pr.get("title"), str) or any(merge_closing_issue_references(value, repo) for value in (pr["title"], pr["body"], *messages.split("\0"))):
        raise ValueError("Missing specification PR text or an unauthorized Issue-closing directive")
    routes = planning.get_pr_merge_routes_strict(repo, number)
    if (routes.repository, routes.pr_number, routes.head_sha) != (repo, number, sha) or routes.auto_merge or routes.queued or routes.closing_issues:
        raise ValueError("The registered specification PR has a deferred merge route, Issue-closing link or changed head")


class PlanningMergeRejected(ValueError):
    """A definitive refusal is still current for the same native head and policy."""


def send_planning_merge(
    operations: MergeOperationStore, planning: GitHubClient, target: ResolvedRepositoryIdentity, observation: PlanningPrObservation, scope: str, retire_unclaimed: Callable[[MergeOperation], None], authorize: Callable[[MergeOperationIdentity, int, str], None], *, resources: ExitStack | None = None
) -> None:
    identity = MergeOperationIdentity("https://api.github.com", observation.repository, observation.pr_number)
    if observation.repository != target.canonical_name:
        raise ValueError("Observed specification merge destination differs from the registered repository")
    existing = operations.get(identity)
    if existing and existing.not_before > time.time():
        raise ValueError("Existing native merge attempt awaits its retry deadline")
    methods = _merge_methods(planning, target)
    method = next((name for name, allowed in methods.items() if allowed), None)
    if method is None:
        if len(methods) < len(_MERGE_POLICY_FIELDS):
            raise ValueError("Synchronous merge policy is unavailable for the specification repository")
        raise ValueError("No supported synchronous merge method is enabled in the specification repository")
    if existing:
        effect = existing.effect(EffectName.MERGE)
        if effect.state in {EffectState.RUNNING, EffectState.DELIVERY_UNKNOWN}:
            retire_unclaimed(existing)
        elif effect.state is EffectState.CONFIRMED_COMPLETE:
            raise ValueError("Native specification merge awaits readback")
        elif effect.state is EffectState.CONFIRMED_REJECTED and existing.expected_head_sha == observation.head_sha:
            rejected = operations.get_attempt(identity, EffectName.MERGE, effect.generation, effect.attempt_id)
            if methods.get(existing.merge_method) is not False or not rejected or rejected.attempt_scope != scope:
                raise PlanningMergeRejected("Native rejection requires a corrected repository policy or an explicit retry")
            operations.manual_reset_effect(identity, EffectName.MERGE)
    token, sender = controller_merge_sender(planning, target.canonical_name, require_app=scope.startswith("specification:"))
    operation = operations.get_or_create(identity, expected_head_sha=observation.head_sha, merge_method=method, approval_credential_role="", reviewer_identity="", needs_approval=False)
    # Release resources acquired by the authorizer on the actual sender
    # thread, even when the awaiting scheduler has been cancelled.
    with resources or ExitStack():
        attempt_merge(operations, token, identity, sender_binding=sender, expected_generation=operation.generation, expected_head_sha=observation.head_sha, attempt_scope=scope, attempt_authorizer=authorize)


class SpecificationMergeTarget:
    """One destination ref in a progression pass. Reads may overlap, sends cannot."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.revision = 0

    @contextmanager
    def claim(self, revision: int) -> Iterator[None]:
        if not self._lock.acquire(blocking=False):
            raise ValueError("Another registered merge is updating the specification branch")
        try:
            if revision != self.revision:
                raise ValueError("Recheck the specification branch after a concurrent merge attempt")
            try:
                yield
            finally:
                self.revision += 1
        finally:
            self._lock.release()


class SpecificationMergeService:
    def __init__(self, adoption: SpecificationAdoptionService, operations: MergeOperationStore | None = None, *, target: SpecificationMergeTarget | None = None) -> None:
        self.target = target or SpecificationMergeTarget()
        self.operations = operations or adoption.merge_operations or get_merge_operation_store()
        self.adoption = SpecificationAdoptionService(adoption.candidates, adoption.store, merge_operations=self.operations)
        self.candidates = adoption.candidates

    def _retire_unclaimed(self, binding_id: str, native: MergeOperation) -> None:
        effect = native.effect(EffectName.MERGE)
        record = self.operations.get_attempt(native.identity, EffectName.MERGE, effect.generation, effect.attempt_id)
        if not record or record.attempt_scope != "specification:" + binding_id or record.receipt or record.expected_head_sha != native.expected_head_sha:
            raise ValueError("Unattributed native merge attempt requires reconciliation")
        attempt = SpecificationMergeAttempt(native.identity.repository, native.identity.pr_number, native.expected_head_sha, effect.generation, effect.attempt_id)
        if not self.adoption.store.fence_unclaimed_spec_merge(binding_id, attempt):
            raise ValueError("A possibly delivered specification merge awaits native readback")
        if not self.operations.record_confirmed_unsent(native.identity, EffectName.MERGE, effect.attempt_id, effect.generation, "Specification work claim was never acquired and has been fenced"):
            raise ValueError("Native specification attempt changed during pre-send recovery")

    async def advance(self, engine: AutomationEngine, observation: PlanningPrObservation, *, published: PublishedPass | None = None) -> AdoptionOutcome:
        binding_id = observation.binding_id
        try:
            op = await asyncio.to_thread(self.adoption.store.specification, binding_id)
            if (
                op is None
                or observation.role != "specification"
                or (observation.repository, observation.pr_number, observation.implementation_repository) != (op.binding.repository, op.binding.pr_number, op.binding.implementation_repository)
                or self.candidates.repository != observation.implementation_repository
            ):
                raise ValueError("The observed specification PR has no matching registered work")
            possible = await asyncio.to_thread(self.adoption.store.possible_spec_merge, binding_id)
            if op.state in {"adopted", "withdrawn", "rejected"} or observation.state != "open" or possible is not None:
                return await asyncio.to_thread(self.adoption.reconcile, binding_id)
            if published is not None:
                if published.review.binding != op.binding or published.review.observation != observation:
                    raise ValueError("Published findings do not match this registered specification")
            else:
                history = await asyncio.to_thread(self.candidates.state.history, binding_id)
                if not history or history[-1].status != "ready":
                    raise ValueError("The specification PR awaits an approved whole-member candidate")
                ticket = history[-1].ticket
                if (ticket.identity.head_sha, ticket.identity.observation_revision, ticket.identity.delivery_id) != (observation.head_sha, observation.revision, observation.delivery_id):
                    raise ValueError("The approved specification candidate does not identify this observation")
                outcome = await self.adoption.authorize(engine, ticket)
                if outcome.status != "authorized":
                    return outcome
            loop = asyncio.get_running_loop()
            publication_checked = False
            resources = ExitStack()

            def authorize(identity: MergeOperationIdentity, generation: int, attempt_id: str) -> None:
                nonlocal publication_checked
                if engine.is_draining:
                    raise ValueError("Specification merge interrupted by shutdown")
                revision = self.target.revision
                # The adapter runs in a worker thread. Refresh the candidate on the owning
                # event loop before claiming the entire group in the ordering authority.
                if (identity.api_origin, identity.repository, identity.pr_number) != ("https://api.github.com", observation.repository, observation.pr_number):
                    raise ValueError("The reserved native attempt is outside the registered specification repository")
                if published is None:
                    current = asyncio.run_coroutine_threadsafe(self.adoption.authorize(engine, ticket), loop).result()
                    if current.status != "authorized":
                        raise ValueError(current.reason or "The passing candidate was superseded")
                check_planning_merge(self.candidates.planning, self.candidates.specification_checkout, op.binding, op.pair.specification, observation.pr_number, observation.head_sha)
                # A newly posted review has no merge authority by itself. Complete its
                # observation only here, after the native guards and inside the reservation.
                if published is not None:
                    publication_checked = True
                    approved = asyncio.run_coroutine_threadsafe(self.adoption.authorize_published(engine, published), loop).result()
                else:
                    if not asyncio.run_coroutine_threadsafe(self.candidates.ready_for_adoption(engine, ticket), loop).result():
                        raise ValueError("The candidate decision changed before the specification merge")
                    approved = ticket
                # A concurrent sender can move the base during final authorization.
                # Defer before claiming work, never queue an already checked send.
                resources.enter_context(self.target.claim(revision))
                record = self.operations.get_attempt(identity, EffectName.MERGE, generation, attempt_id)
                if not record or record.expected_head_sha != observation.head_sha or record.outcome != "reserved" or record.attempt_scope != "specification:" + binding_id:
                    raise ValueError("The adapter no longer owns the exact specification merge attempt")
                if engine.is_draining or not self.candidates.state.ready(approved) or engine.current_specification_occurrence(self.candidates.repository, approved) is None:
                    raise ValueError("The candidate decision was superseded before the work claim")
                self.adoption.store.claim_spec_merge(binding_id, approved, SpecificationMergeAttempt(identity.repository, identity.pr_number, observation.head_sha, generation, attempt_id))

            try:
                await asyncio.to_thread(send_planning_merge, self.operations, self.candidates.planning, op.pair.specification, observation, "specification:" + binding_id, lambda native: self._retire_unclaimed(binding_id, native), authorize, resources=resources)
            except Exception:
                # A native policy or retry gate can defer the send before the final read.
                # Preserve a verified open-PR decision for recovery without sending or
                # retrying an already attempted confirmation.
                if published is not None and not publication_checked and not engine.is_draining:
                    await self.adoption.authorize_published(engine, published)
                raise
            return await asyncio.to_thread(self.adoption.reconcile, binding_id)
        except Exception as exc:
            return AdoptionOutcome("pending", binding_id, str(exc) or type(exc).__name__)
