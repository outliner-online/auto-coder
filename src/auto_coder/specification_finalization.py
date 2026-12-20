"""Order verified product delivery without sending a native merge or running implementation."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Protocol

from .issue_destination import implementation_branch
from .merge_operation_state import ConfirmationSource, EffectName, EffectReceipt, EffectState, MergeOperationIdentity, MergeOperationStore, get_merge_operation_store
from .specification_artifact import SpecificationArtifactReference
from .specification_work_state import AdoptedRevision, FinalReservation, FinalTarget, TerminalDecision, WorkConflict, WorkStateStore
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrBindingRepository, WorkflowPrPurpose


@dataclass(frozen=True)
class ProductVerification:
    """A passing implementation verification for one exact adopted file and product revision."""

    issue_number: int
    adoption_id: str
    specification: SpecificationArtifactReference
    target: FinalTarget
    base_sha: str = ""
    gates: str = ""


class ProductVerificationAuthority(Protocol):
    def current_pass(self, verification_id: str) -> ProductVerification | None:
        """Return a complete per-REQ pass with applicable checks, or None if no current pass exists."""
        ...


@dataclass(frozen=True)
class _NativeAttempt:
    api_origin: str
    repository: str
    pr_number: int
    head: str
    generation: int
    attempt_id: str

    @property
    def operation(self) -> MergeOperationIdentity:
        return MergeOperationIdentity(self.api_origin, self.repository, self.pr_number)


def _full_commit(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) is not None


class ProductFinalizationService:
    """Use the shared work decision authority and exact receipt for the controller-owned attempt."""

    def __init__(
        self,
        work: WorkStateStore,
        github: GitHubClient,
        verification: ProductVerificationAuthority,
        merge_operations: MergeOperationStore | None = None,
        *,
        ledger_for: Callable[[str], WorkflowPrBindingRepository] = WorkflowPrBindingRepository,
    ) -> None:
        self.work = work
        self.github = github
        self.verification = verification
        self.operations = merge_operations or get_merge_operation_store()
        self.ledger_for = ledger_for

    @staticmethod
    def _agrees(proof: ProductVerification, adopted: AdoptedRevision, verification_id: str) -> bool:
        target, pair = proof.target, adopted.pair
        return (
            bool(verification_id)
            and target.verification_id == verification_id
            and proof.adoption_id == adopted.adoption_id
            and proof.specification == SpecificationArtifactReference(pair.implementation.canonical_name, pair.specification.canonical_name, proof.issue_number, adopted.commit, adopted.path)
            and target.repository == pair.implementation.canonical_name
            and proof.issue_number == adopted.issue_number
            and target.branch == implementation_branch(pair.implementation, adopted.issue_number)
            and _full_commit(target.sha)
        )

    def _product_binding(self, issue: int, target: FinalTarget, adopted: AdoptedRevision) -> WorkflowPrBinding:
        if type(target.pr_number) is not int or target.pr_number <= 0 or not target.binding_id:
            raise WorkConflict("Product finalization needs a repository-qualified implementation PR")
        result = self.ledger_for(target.repository).get_by_pr(target.pr_number)
        binding = result.binding
        if (
            result.disposition is not WorkflowBindingDisposition.CONFIRMED
            or binding is None
            or binding.state != "confirmed"
            or binding.binding_id != target.binding_id
            or binding.members != (issue,)
            or binding.purpose != WorkflowPrPurpose.IMPLEMENTATION.value
            or binding.repository != target.repository
            or binding.pr_number != target.pr_number
            or binding.target_branch != target.branch
            or binding.implementation_repository != target.repository
            or binding.specification_repository != adopted.pair.specification.canonical_name
            or binding.specification_branch != adopted.pair.specification.target_branch
        ):
            raise WorkConflict("No matching confirmed product PR role and repository pair")
        return binding

    def _product_pr(self, binding: WorkflowPrBinding, target: FinalTarget, adopted: AdoptedRevision, *, receipt_only: bool = False) -> Mapping:
        assert target.pr_number is not None
        pr = self.github.get_pull_request_metadata_strict(target.repository, target.pr_number)
        base, head = pr.get("base") or {}, pr.get("head") or {}
        if (
            pr.get("number") != target.pr_number
            or (base.get("repo") or {}).get("full_name") != target.repository
            or (adopted.pair.implementation.repository_id is not None and (base.get("repo") or {}).get("id") != adopted.pair.implementation.repository_id)
            or (not receipt_only and (base.get("ref") != target.branch or target.branch != implementation_branch(adopted.pair.implementation, adopted.issue_number, role=binding)))
            or not adopted.pair.implementation.matches_pr_head(binding.head_repository, head.get("repo") or {})
            or head.get("ref") != binding.head_ref
            or head.get("sha") != target.sha
        ):
            raise WorkConflict("Observed product PR does not match the reserved repository, target, and head")
        return pr

    def _target_commit(self, target: FinalTarget, adopted: AdoptedRevision) -> str:
        owner, name = target.repository.split("/")
        api = self.github.api_for(target.repository, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
        identity = api.repos.get(owner, name)
        if identity.get("full_name") != target.repository or (adopted.pair.implementation.repository_id is not None and identity.get("id") != adopted.pair.implementation.repository_id):
            raise WorkConflict("Product target repository no longer matches its admitted identity")
        ref = api.git.get_ref(owner, name, "heads/" + target.branch)
        obj = ref.get("object")
        if ref.get("ref") != "refs/heads/" + target.branch or not isinstance(obj, Mapping) or obj.get("type") != "commit" or not _full_commit(obj.get("sha")):
            raise WorkConflict("Authoritative product target commit is unavailable")
        return str(obj["sha"])

    def _check_target(self, proof: ProductVerification, adopted: AdoptedRevision) -> None:
        target = proof.target
        if target.kind == "pr":
            binding = self._product_binding(proof.issue_number, target, adopted)
            pr = self._product_pr(binding, target, adopted)
            if proof.base_sha and pr.get("base", {}).get("sha") != proof.base_sha:
                raise WorkConflict("The reviewed product base changed during finalization")
            if pr.get("state") != "open" or pr.get("merged") is not False:
                raise WorkConflict("The product PR is not confirmed open and unmerged")
        elif target.kind == "no_change":
            if target.pr_number is not None or target.binding_id:
                raise WorkConflict("Verified no-change delivery cannot claim a product PR")
        else:
            raise WorkConflict("Unknown product finalization target")

    def reserve(self, request_id: str, verification_id: str) -> FinalReservation:
        """Only the authoritative verifier can supply the target of a new reservation."""
        existing = self.work.final(request_id)
        if existing is not None:
            if not verification_id or existing.target.verification_id != verification_id:
                raise WorkConflict("Finalization request already identifies a different verification")
            return existing
        proof = self.verification.current_pass(verification_id)
        if proof is None:
            raise WorkConflict("Product verification is missing or no longer current")
        current = self.work.work(proof.target.repository, proof.issue_number)
        if current.adopted is None or not self._agrees(proof, current.adopted, verification_id):
            raise WorkConflict("Product verification does not match the complete adopted specification")
        self._check_target(proof, current.adopted)
        return self.work.reserve_final(proof.target.repository, proof.issue_number, proof.adoption_id, proof.target, request_id)

    def _reservation(self, request_id: str, token: str) -> FinalReservation:
        reservation = self.work.final(request_id)
        if reservation is None or reservation.token != token:
            raise WorkConflict("Unknown or superseded finalization reservation")
        return reservation

    def release_unsent(self, request_id: str, token: str, reason: str) -> FinalReservation:
        """Release an unclaimed reservation; a potentially sent effect requires reconciliation."""
        return self.work.release_final(request_id, token, reason)

    def claim_merge(self, request_id: str, token: str, operation: MergeOperationIdentity, generation: int, attempt_id: str) -> FinalReservation:
        """Call as the final authorizer after the adapter reserves an attempt and before the wire send."""
        reservation = self._reservation(request_id, token)
        target = reservation.target
        if reservation.state != "reserved" or target.kind != "pr" or target.pr_number is None or (operation.api_origin, operation.repository, operation.pr_number) != ("https://api.github.com", target.repository, target.pr_number):
            raise WorkConflict("The native operation does not own this product reservation")
        proof = self.verification.current_pass(target.verification_id)
        adopted = self.work.work(target.repository, reservation.issue_number).adopted
        if not proof or proof.target != target or proof.issue_number != reservation.issue_number or not adopted or proof.adoption_id != reservation.adoption_id or not self._agrees(proof, adopted, target.verification_id):
            raise WorkConflict("Product verification changed before the merge attempt")
        self._check_target(proof, adopted)
        current = self.operations.get(operation)
        if not current or current.generation != generation or current.expected_head_sha != target.sha:
            raise WorkConflict("Native merge operation generation or reviewed product head changed")
        effect = current.effect(EffectName.MERGE)
        if effect.state is not EffectState.RUNNING or effect.generation != generation or not attempt_id or effect.attempt_id != attempt_id:
            raise WorkConflict("Native merge attempt is not the current exclusive sender")
        attempt = _NativeAttempt(operation.api_origin, operation.repository, operation.pr_number, target.sha, generation, attempt_id)
        return self.work.mark_possible(request_id, token, effect_identity=json.dumps(asdict(attempt), sort_keys=True))

    def reconcile(self, request_id: str, token: str) -> FinalReservation | TerminalDecision:
        """Reconcile an existing decision across restart, without issuing any merge request."""
        reservation = self._reservation(request_id, token)
        work = self.work.work(reservation.repository, reservation.issue_number)
        if reservation.state == "completed":
            if not work.terminal or work.terminal.request_id != request_id:
                raise WorkConflict("Completed reservation has no matching product delivery decision")
            return work.terminal
        if reservation.state == "released":
            return reservation
        target = reservation.target
        if work.adopted is None or work.adopted.adoption_id != reservation.adoption_id:
            raise WorkConflict("Reservation has no matching adopted baseline")
        if target.kind == "no_change":
            try:
                proof = self.verification.current_pass(target.verification_id)
                if not proof or proof.issue_number != reservation.issue_number or proof.target != target or not self._agrees(proof, work.adopted, target.verification_id):
                    reason = "No-change verification is no longer current"
                elif self._target_commit(target, work.adopted) != target.sha:
                    reason = "The verified product target commit changed"
                else:
                    reason = ""
            except Exception as exc:
                reason = f"Unable to verify the current no-change target ({type(exc).__name__})"
            if reason:
                return self.work.release_final(request_id, token, reason, invalidate_verification=True)
            return self.work.complete_final(request_id, token, target.sha)
        if reservation.state != "possible":
            return reservation
        attempt = _NativeAttempt(**json.loads(reservation.effect_identity))
        if (attempt.api_origin, attempt.repository, attempt.pr_number, attempt.head) != ("https://api.github.com", target.repository, target.pr_number, target.sha):
            raise WorkConflict("Native attempt correlation does not match the reserved product")
        record = self.operations.get_attempt(attempt.operation, EffectName.MERGE, attempt.generation, attempt.attempt_id)
        if record is None or record.expected_head_sha != target.sha:
            return reservation
        outcome = record.outcome.removeprefix("stale_")
        if outcome in {"confirmed_unsent", "confirmed_rejected"}:
            return self.work.release_final(request_id, token, record.outcome, definitive=True)

        try:
            binding = self._product_binding(reservation.issue_number, target, work.adopted)
            # A changed base cannot erase an observed merge of this PR and
            # head. Record native truth independently of Issue delivery.
            pr = self._product_pr(binding, target, work.adopted, receipt_only=binding.explicit_destination)
        except Exception:
            # The possible native effect still owns this Issue across outages and
            # conflicting remote observations; only correlated evidence can settle it.
            return reservation
        result_sha = pr.get("merge_commit_sha")
        if pr.get("state") != "closed" or pr.get("merged") is not True or not isinstance(result_sha, str) or not _full_commit(result_sha):
            return reservation
        if record.receipt is None:
            observed = EffectReceipt(ConfirmationSource.STATE_OBSERVATION, target_head_sha=target.sha, merge_commit_sha=result_sha)
            self.operations.record_confirmed_complete(attempt.operation, EffectName.MERGE, attempt.attempt_id, attempt.generation, observed)
            record = self.operations.get_attempt(attempt.operation, EffectName.MERGE, attempt.generation, attempt.attempt_id)
        if not record or record.outcome.removeprefix("stale_") != "confirmed_complete" or not record.receipt or record.receipt.target_head_sha != target.sha or record.receipt.merge_commit_sha != result_sha:
            return reservation
        if pr["base"].get("ref") != target.branch or target.branch != implementation_branch(work.adopted.pair.implementation, reservation.issue_number, role=binding):
            raise WorkConflict(f"Native merge observed outside the verified Issue destination {target.repository}:{target.branch}")
        return self.work.complete_final(request_id, token, result_sha)
