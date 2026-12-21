"""Freeze reviewed specification bytes and reconcile their native merge in the planning repository."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from .merge_operation_state import ConfirmationSource, EffectName, EffectReceipt, MergeOperationIdentity, MergeOperationStore, get_merge_operation_store
from .specification_artifact import SpecificationArtifactReference, SpecificationArtifactSuccess, canonical_specification_path, read_specification_artifact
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

    def _merged_commit(self, operation: SpecOperation, ticket: CandidateTicket) -> str:
        binding = operation.binding
        assert binding.pr_number is not None
        native = self.candidates.planning.get_pull_request_metadata_strict(binding.repository, binding.pr_number)
        if native.get("state") != "closed" or native.get("merged") is not True:
            raise ValueError("The registered specification PR has no confirmed native merge")
        base, head = native["base"], native["head"]
        if native.get("number") != binding.pr_number or base["repo"]["full_name"] != binding.repository or base["ref"] != binding.target_branch or head["repo"]["full_name"] != binding.head_repository or head["ref"] != binding.head_ref or head["sha"] != ticket.identity.head_sha:
            raise ValueError("Native merge does not identify the authorized repository, target branch and reviewed head")
        repo_id = operation.pair.specification.repository_id
        if repo_id is not None and base["repo"].get("id") != repo_id:
            raise ValueError("Native merge target does not match the recorded specification repository ID")
        return _sha(native.get("merge_commit_sha"))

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
            if operation.state != "authorized" or ticket is None:
                raise ValueError("Awaiting the confirmed specification publication and its authorized passing review")
            binding = self._confirmed(operation, ticket)
            attempt = self.store.possible_spec_merge(binding_id)
            if binding.publication_attempt.startswith("operator-amendment-") and (attempt is None or not self.candidates.state.family_pass_survives(ticket)):
                raise ValueError("Amendment requires the retained passing review and controller merge attempt")
            if attempt is not None:
                self._check_receipt(binding_id, ticket, attempt)
            result_sha = self._merged_commit(operation, ticket)
            checkout = self.candidates.specification_checkout
            _checkout_objects(checkout, binding.repository, result_sha, github=self.candidates.planning)
            actual = {}
            for number in binding.members:
                reference = SpecificationArtifactReference(binding.implementation_repository, binding.repository, number, result_sha, canonical_specification_path(number))
                item = read_specification_artifact(checkout, binding.repository, reference)
                if not isinstance(item, SpecificationArtifactSuccess):
                    raise ValueError(f"Could not verify integrated {reference.path} at {result_sha}: {item.cause}")
                actual[number] = _digest(item.text)
            if actual != operation.member_digests:
                raise ValueError("The integrated specification files differ from the exact approved member content")
            # Use the native result, never a simulated merge or the current
            # S target tip. Later unrelated target commits cannot revoke it.
            if self._merged_commit(operation, ticket) != result_sha:
                raise ValueError("Native merged specification evidence changed during verification")
            # Same-HEAD checks or owner feedback can supersede a pass while
            # the candidate is open. A closed PR is not itself a new review.
            history = self.candidates.state.history(binding_id)
            if history and history[-1].ticket.generation > ticket.generation:
                raise ValueError("A later specification assessment superseded the captured passing review")
            if attempt is not None:
                self._check_receipt(binding_id, ticket, attempt, result_sha)
            self.candidates.confirm_review_sources(binding, operation.pair, ticket)
            revisions = self.store.adopt(binding_id, ticket, result_sha, merge_attempt=attempt)
            return self._release(AdoptionOutcome("adopted", binding_id, revisions=revisions))
        except Exception as exc:
            return self._pending(binding_id, str(exc) or type(exc).__name__, ticket)

    def _check_receipt(self, binding_id: str, ticket: CandidateTicket, attempt: SpecificationMergeAttempt, result_sha: str | None = None) -> None:
        identity = MergeOperationIdentity("https://api.github.com", attempt.repository, attempt.pr_number)
        store = self.merge_operations or get_merge_operation_store()
        args = (identity, EffectName.MERGE, attempt.generation, attempt.attempt_id)
        record = store.get_attempt(*args)
        if not record or record.attempt_scope != "specification:" + binding_id or record.expected_head_sha != attempt.head_sha or (attempt.repository, attempt.pr_number, attempt.head_sha) != (ticket.identity.repository, ticket.identity.pr_number, ticket.identity.head_sha):
            raise ValueError("Native attempt evidence does not identify this specification and its reviewed head")
        if record.outcome.removeprefix("stale_") in {"confirmed_unsent", "confirmed_rejected"}:
            self.store.release_spec_merge(binding_id, attempt)
            raise ValueError("The specification merge was definitively unsent or rejected")
        if result_sha is None:
            return
        if record.receipt is None:
            receipt = EffectReceipt(ConfirmationSource.STATE_OBSERVATION, target_head_sha=attempt.head_sha, merge_commit_sha=result_sha)
            store.record_confirmed_complete(identity, EffectName.MERGE, attempt.attempt_id, attempt.generation, receipt)
            record = store.get_attempt(*args)
        if not record or record.outcome.removeprefix("stale_") != "confirmed_complete" or not record.receipt or (record.receipt.target_head_sha, record.receipt.merge_commit_sha) != (attempt.head_sha, result_sha):
            raise ValueError("Native specification merge receipt disagrees with the observed integration")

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
