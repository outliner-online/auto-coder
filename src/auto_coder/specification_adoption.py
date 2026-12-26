"""Freeze reviewed specification bytes and reconcile their native merge in the planning repository."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from .merge_operation_state import ConfirmationSource, EffectAttemptRecord, EffectName, MergeOperationIdentity, MergeOperationStore, get_merge_operation_store
from .planning_pr_observer import PlanningPrObserver
from .specification_artifact import SpecificationArtifactReference, SpecificationArtifactSuccess, canonical_specification_path, read_specification_artifact
from .specification_candidate_checks import candidate_feedback, require_passing_head_checks
from .specification_candidate_publication import _checkout_objects, _sha
from .specification_candidate_state import CandidateTicket
from .specification_candidates import PublishedPass, SpecificationCandidateService
from .specification_repository import specification_pair_identity
from .specification_work_state import AdoptedRevision, SpecificationMergeAttempt, SpecOperation, WorkStateStore
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrPurpose

if TYPE_CHECKING:
    from .automation_engine import AutomationEngine


@dataclass(frozen=True)
class AdoptionOutcome:
    status: Literal["authorized", "pending", "adopted", "withdrawn", "rejected"]
    binding_id: str
    reason: str = ""
    revisions: tuple[AdoptedRevision, ...] = ()


def _digest(text: str) -> str:
    # The immutable artifact reader decodes strict UTF-8 without newline translation.
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SpecificationAdoptionService:
    def __init__(self, candidates: SpecificationCandidateService, store: WorkStateStore | None = None, *, merge_operations: MergeOperationStore | None = None) -> None:
        self.candidates = candidates
        self.store = store or WorkStateStore()
        self.merge_operations = merge_operations

    def _confirmed(self, operation: SpecOperation, ticket: CandidateTicket) -> WorkflowPrBinding:
        binding, pair, identity = operation.binding, operation.pair, ticket.identity
        p, s = pair.implementation, pair.specification
        if (
            binding.purpose != WorkflowPrPurpose.SPECIFICATION.value
            or binding.state != "confirmed"
            or binding.implementation_repository != self.candidates.repository
            or binding.implementation_repository != p.canonical_name
            or binding.repository != s.canonical_name
            or binding.target_branch != s.target_branch
            or identity.pair_identity != specification_pair_identity(pair)
            or identity.repository != s.canonical_name
            or identity.binding_id != binding.binding_id
            or identity.pr_number != binding.pr_number
            or tuple(n for n, _, _ in identity.members) != binding.members
        ):
            raise ValueError("The reviewed ticket does not match the registered specification PR and members")
        for number in binding.members:
            if self.candidates.pairs.read(p.canonical_name, number, binding.publication_attempt, p.repository_id) != pair:
                raise ValueError(f"Recorded repository pair is unavailable or conflicting for {p.canonical_name}#{number}")
        ledger = self.candidates.publisher.ledger_for(s.canonical_name)
        current = ledger.get_by_pr(identity.pr_number)
        if current.disposition is not WorkflowBindingDisposition.CONFIRMED or current.binding != binding:
            raise ValueError("The specification PR no longer has the registered role and ownership")
        return binding

    def _pending(self, binding_id: str, reason: str, ticket: CandidateTicket | None = None) -> AdoptionOutcome:
        try:
            self.store.defer_spec(binding_id, reason, ticket=ticket)
        except Exception as exc:
            return AdoptionOutcome("pending", binding_id, f"{reason}; could not retain pending diagnostic: {exc}")
        return AdoptionOutcome("pending", binding_id, reason)

    async def authorize_published(self, engine: AutomationEngine, published: PublishedPass) -> CandidateTicket:
        """Freeze the same immutable bytes checked in the reserved attempt's final review."""
        fresh = await self.candidates.confirm_published(engine, published)
        ticket = fresh.ticket
        operation = self.store.specification(ticket.identity.binding_id)
        if operation is None or self._confirmed(operation, ticket) != fresh.binding or not self.candidates.state.ready(ticket):
            raise ValueError("The passing candidate no longer owns this specification")
        self.store.authorize(fresh.binding.binding_id, ticket, {n: _digest(text) for n, text in fresh.documents.items()})
        return ticket

    async def authorize(self, engine: AutomationEngine, ticket: CandidateTicket) -> AdoptionOutcome:
        """Retain an exact passing ticket and every approved member digest while the PR is open."""
        binding_id = ticket.identity.binding_id
        try:
            operation = self.store.specification(binding_id)
            if operation is None:
                return AdoptionOutcome("pending", binding_id, "No controller-registered creation intent or specification PR")
            settled = self._settled(operation)
            if settled:
                return settled
            binding = self._confirmed(operation, ticket)
            snapshot = await asyncio.to_thread(self.candidates.publisher.snapshot, binding, self.candidates.specification_checkout, ticket.identity.head_sha)
            if snapshot.invalid_contracts or set(snapshot.artifacts) != set(binding.members):
                raise ValueError("Some candidate members lack a valid immutable contract")
            digests = {n: _digest(artifact.text) for n, artifact in snapshot.artifacts.items()}
            # The review origin rechecks the current Issue objectives, exact S
            # role/head/base, check state, feedback, and grouped family here.
            if not await self.candidates.ready_for_adoption(engine, ticket):
                raise ValueError("The exact current specification candidate has no authorized passing review")
            self.store.authorize(binding_id, ticket, digests)
            return AdoptionOutcome("authorized", binding_id)
        except Exception as exc:
            return self._pending(binding_id, str(exc) or type(exc).__name__, ticket)

    def _merged_pr(self, operation: SpecOperation, ticket: CandidateTicket) -> dict:
        binding = operation.binding
        assert binding.pr_number is not None
        native = self.candidates.planning.get_pull_request_metadata_strict(binding.repository, binding.pr_number)
        if native.get("state") != "closed" or native.get("merged") is not True:
            raise ValueError("The registered specification PR has no confirmed native merge")
        base, head = native.get("base"), native.get("head")
        if not isinstance(base, Mapping) or not isinstance(head, Mapping):
            raise ValueError("Native merge is missing the target branch or reviewed head evidence")
        base_repo, head_repo = base.get("repo"), head.get("repo")
        if not isinstance(base_repo, Mapping) or not isinstance(head_repo, Mapping):
            raise ValueError("Native merge is missing the target or reviewed head repository evidence")
        if native.get("number") != binding.pr_number or base_repo.get("full_name") != binding.repository or base.get("ref") != binding.target_branch or head_repo.get("full_name") != binding.head_repository or head.get("ref") != binding.head_ref or head.get("sha") != ticket.identity.head_sha:
            raise ValueError("Native merge does not identify the authorized repository, target branch and reviewed head")
        repo_id = operation.pair.specification.repository_id
        if repo_id is not None and (base_repo.get("id") != repo_id or head_repo.get("id") != repo_id):
            raise ValueError("Native merge target does not match the recorded specification repository ID")
        return native

    def reconcile(self, binding_id: str) -> AdoptionOutcome:
        """Adopt all reviewed member files in one ordered decision after their actual confirmed merge."""
        ticket: CandidateTicket | None = None
        try:
            operation = self.store.specification(binding_id)
            if operation is None:
                return AdoptionOutcome("pending", binding_id, "Unknown formal specification operation")
            settled = self._settled(operation)
            if settled:
                return settled
            ticket = operation.ticket
            if ticket is None:
                history = self.candidates.state.history(binding_id)
                if history and history[-1].status == "ready":
                    ticket = history[-1].ticket
            if ticket is None:
                raise ValueError("Awaiting the registered specification and its exact passing review")
            binding = self._confirmed(operation, ticket)
            if not self.candidates.state.family_pass_survives(ticket):
                raise ValueError("The retained passing specification review is missing or superseded")
            attempt = self.store.possible_spec_merge(binding_id)
            record = self._attempt_record(binding_id, ticket, attempt) if attempt else None
            if record and record.outcome.removeprefix("stale_") in {"confirmed_unsent", "confirmed_rejected"}:
                assert attempt is not None
                self.store.release_spec_merge(binding_id, attempt)
                attempt = None
                record = None
                native = self.candidates.planning.get_pull_request_metadata_strict(binding.repository, ticket.identity.pr_number)
                if native.get("merged") is not True:
                    raise ValueError("The specification merge was definitively unsent or rejected")

            native = self._merged_pr(operation, ticket)
            result_sha = _sha(native.get("merge_commit_sha"))
            actor = native.get("merged_by")
            if not isinstance(actor, Mapping) or type(actor.get("id")) is not int or actor["id"] <= 0 or not isinstance(actor.get("login"), str) or not actor["login"]:
                raise ValueError("Native specification merge actor evidence is unavailable")

            receipt = record.receipt if record else None
            sender = record.sender_binding if record else None
            automatic = actor.get("type") == "Bot"
            if automatic:
                if sender is None or (actor["login"].casefold(), actor["id"]) != (sender.bot_login, sender.bot_account_id):
                    raise ValueError("Native specification merge actor differs from the verified Controller App")
                if receipt is None or receipt.confirmation_source is not ConfirmationSource.OWN_RESPONSE:
                    raise ValueError("Awaiting correlated Controller merge response evidence for this attempt")
                if (receipt.target_head_sha, receipt.merge_commit_sha) != (ticket.identity.head_sha, result_sha):
                    raise ValueError("Native specification merge receipt disagrees with the observed integration")
            elif actor.get("type") != "User" or actor["login"].casefold().endswith("[bot]"):
                raise ValueError("Native specification merge has no authoritative human or Controller App attribution")

            if not automatic and receipt and receipt.confirmation_source is ConfirmationSource.OWN_RESPONSE and sender is None:
                raise ValueError("A historical unbound Controller merge response cannot establish manual adoption")

            approved = operation.member_digests or self._member_digests(binding, ticket.identity.head_sha)
            actual = self._member_digests(binding, result_sha)
            if actual != approved:
                raise ValueError("The integrated specification files differ from the exact approved member content")
            self.candidates.confirm_review_sources(binding, operation.pair, ticket)
            if not automatic:
                self._verify_manual(binding, ticket, native, actor)
            final = self._merged_pr(operation, ticket)
            if (final.get("merge_commit_sha"), final.get("merged_by")) != (result_sha, actor):
                raise ValueError("Native merged specification evidence changed during verification")
            if not self.candidates.state.family_pass_survives(ticket):
                raise ValueError("A later specification assessment superseded the captured passing review")
            self._confirmed(operation, ticket)
            if automatic:
                assert attempt is not None and receipt is not None
                identity = MergeOperationIdentity("https://api.github.com", attempt.repository, attempt.pr_number)
                if not self._native_operations().record_confirmed_complete(identity, EffectName.MERGE, attempt.attempt_id, attempt.generation, receipt):
                    raise ValueError("The verified Controller merge attempt is no longer current")
            if operation.ticket is None:
                self.store.authorize(binding_id, ticket, approved)
            reason = "Verified Controller App merge" if automatic else "Externally verified manual adoption"
            revisions = self.store.adopt(binding_id, ticket, result_sha, merge_attempt=attempt, reason=reason)
            return self._release(AdoptionOutcome("adopted", binding_id, reason, revisions))
        except Exception as exc:
            return self._pending(binding_id, str(exc) or type(exc).__name__, ticket)

    def _member_digests(self, binding: WorkflowPrBinding, sha: str) -> dict[int, str]:
        checkout = self.candidates.specification_checkout
        _checkout_objects(checkout, binding.repository, sha, github=self.candidates.planning)
        digests = {}
        for number in binding.members:
            reference = SpecificationArtifactReference(binding.implementation_repository, binding.repository, number, sha, canonical_specification_path(number))
            item = read_specification_artifact(checkout, binding.repository, reference)
            if not isinstance(item, SpecificationArtifactSuccess):
                raise ValueError(f"Could not verify {reference.path} at {sha}: {item.cause}")
            digests[number] = _digest(item.text)
        return digests

    def _verify_manual(self, binding: WorkflowPrBinding, ticket: CandidateTicket, native: dict, actor: Mapping) -> None:
        planning = self.candidates.planning
        repo, number, head = binding.repository, ticket.identity.pr_number, ticket.identity.head_sha
        checks = planning.get_check_runs_for_ref_strict(repo, head)
        require_passing_head_checks(head, checks)
        reviews = planning.get_pr_reviews_strict(repo, number, require_complete=True)
        observation = PlanningPrObserver._snapshot(binding, native, reviews, checks, ())
        feedback = candidate_feedback(planning, observation)
        if feedback.checks or feedback.blockers:
            raise ValueError("Independent specification CI or review verification failed: " + ", ".join((*feedback.checks, *feedback.blockers)))
        api = planning.api_for(repo, required_permissions={"metadata": "read"}, extra_headers={"Cache-Control": "no-cache"})
        permission = api.repos.get_collaborator_permission_level(*repo.split("/"), actor["login"])
        user = permission.get("user")
        if permission.get("permission") not in {"write", "admin"} or not isinstance(user, Mapping) or (user.get("id"), user.get("login")) != (actor["id"], actor["login"]):
            raise ValueError("Manual specification merge actor lacks verified write authority for the destination repository")

    def _native_operations(self) -> MergeOperationStore:
        return self.merge_operations or get_merge_operation_store()

    def _attempt_record(self, binding_id: str, ticket: CandidateTicket, attempt: SpecificationMergeAttempt) -> EffectAttemptRecord:
        identity = MergeOperationIdentity("https://api.github.com", attempt.repository, attempt.pr_number)
        record = self._native_operations().get_attempt(identity, EffectName.MERGE, attempt.generation, attempt.attempt_id)
        if not record or record.attempt_scope != "specification:" + binding_id or record.expected_head_sha != attempt.head_sha or (attempt.repository, attempt.pr_number, attempt.head_sha) != (ticket.identity.repository, ticket.identity.pr_number, ticket.identity.head_sha):
            raise ValueError("Native attempt evidence does not identify this specification and its reviewed head")
        return record

    def withdraw(self, binding_id: str, reason: str, *, rejected: bool = False) -> AdoptionOutcome:
        """Apply the controller's explicit disposition, including an unpublished creation intent."""
        if not reason.strip():
            raise ValueError("An attributable withdrawal or rejection reason is required")
        try:
            self.store.withdraw(binding_id, reason, rejected=rejected)
            operation = self.store.specification(binding_id)
            if operation is not None:
                settled = self._settled(operation)
                if settled is not None:
                    return settled
            return AdoptionOutcome("pending", binding_id, "The formal specification operation could not be withdrawn")
        except Exception as exc:
            return AdoptionOutcome("pending", binding_id, str(exc) or type(exc).__name__)

    def recover_binding(self, binding_id: str) -> None:
        """Finish releasing the binding's member claims after the ordered transition committed."""
        operation = self.store.specification(binding_id)
        if operation is None or operation.state not in {"adopted", "withdrawn", "rejected"}:
            raise ValueError("Only a settled formal specification may release its PR role claims")
        ledger = self.candidates.publisher.ledger_for(operation.binding.repository)
        retired = ledger.retire(binding_id, superseded=operation.state == "adopted", prepared_binding=operation.binding)
        if retired.disposition is not WorkflowBindingDisposition.CONFIRMED:
            raise RuntimeError(retired.diagnostic or "Could not release this settled specification PR binding")

    def _settled(self, operation: SpecOperation) -> AdoptionOutcome | None:
        binding_id, state = operation.binding.binding_id, operation.state
        if state not in {"adopted", "withdrawn", "rejected"}:
            return None
        revisions: tuple[AdoptedRevision, ...] = ()
        if state == "adopted":
            if operation.ticket is None or not operation.result_sha:
                raise ValueError("Adopted operation is missing its retained ticket or result commit")
            revisions = self.store.adopt(binding_id, operation.ticket, operation.result_sha)
        if state == "adopted":
            return self._release(AdoptionOutcome("adopted", binding_id, operation.reason, revisions))
        return self._release(AdoptionOutcome("rejected" if state == "rejected" else "withdrawn", binding_id, operation.reason))

    def _release(self, outcome: AdoptionOutcome) -> AdoptionOutcome:
        try:
            self.recover_binding(outcome.binding_id)
        except Exception as exc:
            # A lost role release is recoverable and must not erase adoption.
            return replace(outcome, reason=f"{outcome.reason} Binding retirement pending: {exc}".strip())
        return outcome
