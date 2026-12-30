"""Merge and reconcile the registered single-file cleanup on the specification repository."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Literal

from .merge_operation_state import ConfirmationSource, EffectName, EffectReceipt, EffectState, MergeOperation, MergeOperationIdentity, MergeOperationStore, get_merge_operation_store
from .planning_pr_observer import PlanningPrObservation
from .specification_candidate_checks import candidate_feedback
from .specification_candidate_publication import _checkout_objects, _git, _sha
from .specification_cleanup_publication import CleanupPublicationConflict, CleanupPublisher
from .specification_cleanup_state import CleanupConflict, CleanupOwnership, CleanupRecord, CleanupStore
from .specification_merge import PlanningMergeRejected, check_planning_merge, confirm_claimed_planning_base, send_planning_merge
from .specification_work_state import SpecificationMergeAttempt
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrPurpose

CleanupMergeStatus = Literal["merged", "already_clean", "pending", "unknown", "conflict", "rejected"]


@dataclass(frozen=True)
class CleanupMergeOutcome:
    status: CleanupMergeStatus
    reason: str = ""
    result_sha: str = ""
    record: CleanupRecord | None = None


class CleanupMergeService:
    def __init__(self, store: CleanupStore, publisher: CleanupPublisher, operations: MergeOperationStore | None = None) -> None:
        self.store = store
        self.publisher = publisher
        self.github = publisher.github
        self.checkout = publisher.checkout
        self.ownership = CleanupOwnership(store, self.github, self.checkout, publisher)
        self.operations = operations or get_merge_operation_store()

    def _binding(self, record: CleanupRecord, seen: PlanningPrObservation) -> WorkflowPrBinding:
        s = record.pair.specification
        result = self.publisher.ledger_for(s.canonical_name).get_by_pr(seen.pr_number)
        binding = result.binding
        if (
            result.disposition is not WorkflowBindingDisposition.CONFIRMED
            or binding is None
            or binding.state != "confirmed"
            or binding.publication_attempt != record.cleanup_id
            or record.adoption is None
            or binding.members != (record.terminal.issue_number,)
            or record.adoption.adoption_id != record.terminal.adoption_id
            or binding.purpose != WorkflowPrPurpose.CANCELLATION_CLEANUP.value
            or binding.implementation_repository != record.pair.implementation.canonical_name
            or (binding.repository, binding.head_repository, binding.specification_repository) != (s.canonical_name, s.canonical_name, s.canonical_name)
            or (binding.target_branch, binding.specification_branch) != (s.target_branch, s.target_branch)
            or (binding.binding_id, binding.pr_number) != (record.binding_id, record.pr_number)
            or (seen.binding_id, seen.pr_number, seen.role, seen.implementation_repository) != (binding.binding_id, binding.pr_number, binding.purpose, binding.implementation_repository)
            or (seen.repository, seen.head_repository, seen.head_ref, seen.base_repository, seen.base_branch) != (binding.repository, binding.head_repository, binding.head_ref, binding.repository, binding.target_branch)
        ):
            raise CleanupPublicationConflict("The observed PR does not identify the registered terminal cleanup and fixed repository pair")
        return binding

    def _native_pr(self, record: CleanupRecord, binding: WorkflowPrBinding, sha: str) -> Mapping[str, object]:
        repo = binding.repository
        assert binding.pr_number is not None
        pr = self.github.get_pull_request_metadata_strict(repo, binding.pr_number)
        head, base = pr["head"], pr["base"]
        s = record.pair.specification
        if (
            (pr.get("number"), base["repo"]["full_name"], base["ref"], head["repo"]["full_name"], head["ref"], head["sha"]) != (binding.pr_number, repo, s.target_branch, binding.head_repository, binding.head_ref, sha)
            or s.repository_id is not None
            and (head["repo"].get("id") != s.repository_id or base["repo"].get("id") != s.repository_id)
        ):
            raise CleanupPublicationConflict("Native cleanup integration differs from the registered repository, target branch or reviewed head")
        return pr

    def _result_sha(self, record: CleanupRecord, binding: WorkflowPrBinding, attempt: SpecificationMergeAttempt) -> str:
        pr = self._native_pr(record, binding, attempt.head_sha)
        if pr.get("state") != "closed" or pr.get("merged") is not True:
            raise ValueError("The possibly delivered cleanup merge has no positive native integration yet")
        return _sha(pr.get("merge_commit_sha"))

    def _verify_integration(self, record: CleanupRecord, binding: WorkflowPrBinding, attempt: SpecificationMergeAttempt, sha: str) -> str:
        adoption = record.adoption
        assert adoption is not None
        reviewed = self.publisher.validate_head(binding, record.parent_sha, attempt.head_sha, adoption)
        repo = binding.repository
        tip = self.ownership.target_sha(record.pair)
        _checkout_objects(self.checkout, repo, tip, sha, github=self.github)
        self.ownership.require_first_parent(sha, tip)
        parents = _git(self.checkout, "show", "-s", "--format=%P", sha).decode().split()
        if not parents or len(parents) > 2 or (len(parents) == 2 and parents[1] != reviewed.head_sha):
            raise CleanupPublicationConflict("The native integration parents do not identify the reviewed cleanup")
        parent = parents[0]
        self.ownership.require_first_parent(reviewed.parent_sha, parent)
        # For squash/rebase, the reviewed SHA need not be a parent. Its entire
        # effect must still be exactly the registered deletion on the target.
        before = self.publisher.owned_blob(adoption, parent)
        changes = _git(self.checkout, "diff", "--no-renames", "--name-status", "-z", parent, sha, "--")
        remains = _git(self.checkout, "ls-tree", "-z", "--full-tree", sha, "--", reviewed.path)
        if before != (reviewed.mode, reviewed.blob_sha) or changes != b"D\0" + reviewed.path.encode() + b"\0" or remains:
            raise CleanupPublicationConflict("The integrated tree does not remove exactly the reviewed, continuously owned specification file")

        return tip

    def _reconcile(self, record: CleanupRecord, binding: WorkflowPrBinding, attempt: SpecificationMergeAttempt) -> CleanupMergeOutcome:
        identity = MergeOperationIdentity("https://api.github.com", binding.repository, attempt.pr_number)
        args = (identity, EffectName.MERGE, attempt.generation, attempt.attempt_id)
        native = self.operations.get_attempt(*args)
        if native is None or native.attempt_scope != binding.purpose + ":" + binding.binding_id or native.expected_head_sha != attempt.head_sha or (attempt.repository, attempt.pr_number, attempt.head_sha) != (binding.repository, binding.pr_number, record.reviewed_head):
            raise CleanupPublicationConflict("Native merge attempt lacks the exact cleanup binding and reviewed head")
        outcome = native.outcome.removeprefix("stale_")
        if outcome in {"confirmed_unsent", "confirmed_rejected"}:
            reason = "The reserved cleanup merge was definitively unsent" if outcome == "confirmed_unsent" else "The specification repository rejected the cleanup merge"
            released = self.store.release_attempt(record, attempt, reason)
            return CleanupMergeOutcome("pending" if outcome == "confirmed_unsent" else "rejected", reason, record=released)
        result_sha = self._result_sha(record, binding, attempt)
        tip = self._verify_integration(record, binding, attempt, result_sha)
        if self._result_sha(record, binding, attempt) != result_sha:
            raise CleanupPublicationConflict("The native cleanup merge result changed during verification")
        current_tip = self.ownership.target_sha(record.pair)
        if current_tip != tip:
            _checkout_objects(self.checkout, binding.repository, current_tip, github=self.github)
            self.ownership.require_first_parent(result_sha, current_tip)
        if native.receipt is None:
            receipt = EffectReceipt(ConfirmationSource.STATE_OBSERVATION, target_head_sha=attempt.head_sha, merge_commit_sha=result_sha)
            self.operations.record_confirmed_complete(identity, EffectName.MERGE, attempt.attempt_id, attempt.generation, receipt)
            native = self.operations.get_attempt(*args)
        if not native or native.outcome.removeprefix("stale_") != "confirmed_complete" or not native.receipt or (native.receipt.target_head_sha, native.receipt.merge_commit_sha) != (attempt.head_sha, result_sha):
            raise CleanupPublicationConflict("Native cleanup receipt disagrees with the actual integrated deletion")
        confirmed = self.store.confirm(record, attempt, result_sha)
        return CleanupMergeOutcome("merged", result_sha=result_sha, record=confirmed)

    def _retire_unclaimed(self, record: CleanupRecord, scope: str, op: MergeOperation) -> None:
        effect = op.effect(EffectName.MERGE)
        native = self.operations.get_attempt(op.identity, EffectName.MERGE, effect.generation, effect.attempt_id)
        if not native or native.attempt_scope != scope or native.receipt or native.expected_head_sha != op.expected_head_sha:
            raise CleanupPublicationConflict("Unattributed native cleanup attempt requires reconciliation")
        attempt = SpecificationMergeAttempt(op.identity.repository, op.identity.pr_number, op.expected_head_sha, effect.generation, effect.attempt_id)
        if not self.store.fence_unclaimed(record, attempt):
            raise ValueError("A possibly delivered cleanup merge awaits native readback")
        if not self.operations.record_confirmed_unsent(op.identity, EffectName.MERGE, effect.attempt_id, effect.generation, "The native cleanup reservation was fenced before acquiring the work claim"):
            raise ValueError("The native cleanup attempt changed during pre-send recovery")

    def advance(self, cleanup_id: str, observation: PlanningPrObservation) -> CleanupMergeOutcome:
        record = self.store.get(cleanup_id)
        if record is None:
            return CleanupMergeOutcome("conflict", "The terminal cleanup is unregistered")
        try:
            binding = self._binding(record, observation)
            if record.discrepancy:
                return CleanupMergeOutcome("conflict", record.discrepancy, record=record)
            if record.status in {"merged", "already_clean"}:
                return CleanupMergeOutcome("merged" if record.status == "merged" else "already_clean", result_sha=record.result_sha, record=record)
            if record.attempt is not None:
                return self._reconcile(record, binding, record.attempt)

            self.store.authorize(record)
            current = self.ownership.inspect(record)
            adoption = record.adoption
            assert adoption is not None
            if not current.present:
                pr = self._native_pr(record, binding, _sha(observation.head_sha))
                if pr.get("state") not in {"open", "closed"} or type(pr.get("merged")) is not bool:
                    raise ValueError("Publication readback is incomplete for the observed independent deletion")
                self.publisher.validate_head(binding, record.parent_sha, observation.head_sha, adoption)
                # An absent target alone cannot settle a possibly sent operation.
                # Fence a native reservation with no claim before classifying absence.
                existing = self.operations.get(MergeOperationIdentity("https://api.github.com", binding.repository, observation.pr_number))
                if existing:
                    effect = existing.effect(EffectName.MERGE)
                    if effect.state in {EffectState.RUNNING, EffectState.DELIVERY_UNKNOWN}:
                        self._retire_unclaimed(record, binding.purpose + ":" + binding.binding_id, existing)
                    elif effect.state is EffectState.CONFIRMED_COMPLETE:
                        return CleanupMergeOutcome("unknown", "The cleanup has a native completion with no corresponding work claim", record=record)
                settled = self.store.already_clean(record, current.target_sha, publication_reconciled=True)
                return CleanupMergeOutcome("already_clean", result_sha=current.target_sha, record=settled)
            if observation.state != "open" or observation.merged:
                return CleanupMergeOutcome("conflict", "Registered cleanup is closed without an attributable integrated deletion", record=record)
            self.publisher.validate_head(binding, record.parent_sha, _sha(observation.head_sha), adoption)
            record = self.store.review_head(record, observation.head_sha)
            reviewed = record
            scope = binding.purpose + ":" + binding.binding_id

            def authorize(identity: MergeOperationIdentity, generation: int, attempt_id: str) -> None:
                nonlocal record
                if (identity.api_origin, identity.repository, identity.pr_number) != ("https://api.github.com", binding.repository, binding.pr_number):
                    raise CleanupPublicationConflict("The reserved native merge belongs to a different cleanup target")
                native = self.operations.get_attempt(identity, EffectName.MERGE, generation, attempt_id)
                if not native or (native.outcome, native.attempt_scope, native.expected_head_sha) != ("reserved", scope, observation.head_sha):
                    raise CleanupPublicationConflict("The native reservation does not identify the reviewed cleanup head")
                checks = self.github.get_check_runs_for_ref_strict(binding.repository, observation.head_sha)
                reviews = self.github.get_pr_reviews_strict(binding.repository, observation.pr_number, require_complete=True)
                feedback = candidate_feedback(self.github, replace(observation, checks=tuple(checks), reviews=tuple(reviews)))
                if feedback.checks or feedback.blockers:
                    raise ValueError("Cleanup head has outstanding checks or review findings: " + ", ".join((*feedback.checks, *feedback.blockers)))
                if self._binding(reviewed, observation) != binding:
                    raise CleanupPublicationConflict("The registered cleanup role changed before send")
                self.publisher.validate_head(binding, reviewed.parent_sha, observation.head_sha, adoption)
                target = self.ownership.inspect(reviewed)
                if not target.present:
                    raise ValueError("The terminal specification file is already absent before send")
                destination = reviewed.pair.specification
                base = check_planning_merge(self.github, self.checkout, binding, destination, observation.pr_number, observation.head_sha)
                if target.target_sha != base:
                    raise ValueError("The specification branch differs from the verified cleanup base")
                record = self.store.claim(reviewed, SpecificationMergeAttempt(identity.repository, identity.pr_number, observation.head_sha, generation, attempt_id))
                confirm_claimed_planning_base(self.github, destination, binding, identity.pr_number, observation.head_sha, base)

            send_planning_merge(self.operations, self.github, record.pair.specification, observation, scope, lambda native: self._retire_unclaimed(reviewed, scope, native), authorize)
            if record.attempt is None:
                return CleanupMergeOutcome("pending", "The native cleanup merge is awaiting admission", record=record)
            return self._reconcile(record, binding, record.attempt)
        except PlanningMergeRejected as exc:
            return CleanupMergeOutcome("rejected", str(exc), record=record)
        except (CleanupPublicationConflict, CleanupConflict) as exc:
            return CleanupMergeOutcome("conflict", str(exc), record=record)
        except Exception as exc:
            return CleanupMergeOutcome("unknown" if record.attempt is not None else "pending", str(exc) or type(exc).__name__, record=record)
