"""Issue-only implementation ownership, dispatch, and settlement orchestration.

Authorization remains controller-owned.  This service starts only after the
controller has validated a current Issue/family generation and supplies narrow
callbacks for repeating that check and entering the existing provider boundary.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from typing import Callable, Optional

from .automation_config import CandidateProcessingResult, ExplicitTargetOutcome
from .cloud_manager import CloudManager
from .cloud_run import CloudRunRepository
from .deployment_channel import repository_dispatch_authority
from .implementation_ownership import (
    OwnershipStartDecision,
    acquire_serialized_retry,
    begin_implementation_ownership,
    confirm_implementation_ownership,
    evaluate_implementation_start,
)
from .implementation_slots import ImplementationOwner, ImplementationSlotRepository, SuccessorGuard
from .issue_dispatch import DispatchOutcome, IssueAttemptIdentity
from .issue_retry_admission import IssueRetryAdmissionService, IssueRetryDisposition, IssueRetryOrigin
from .issue_stage_routing import ImplementationRetryRequest, IssueStageRoutingStore, RetryRequestConflict
from .local_job_handoff import LocalJobRecord, LocalJobStore
from .logger_config import get_logger
from .managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts, SupervisedRetry, bind_execution_adoption

logger = get_logger(__name__)


@dataclass(frozen=True)
class IssueImplementationRequest:
    """Authorized inputs for one exact Issue implementation generation."""

    repository: str
    target_number: int
    initial_generation: str
    explicit_only: bool = False
    continue_execution: bool = False
    manual_retry: bool = False
    retry_request_id: Optional[str] = None
    urgent: bool = False
    resume_owned_generation: bool = False
    adoption_id: str | None = None


@dataclass(frozen=True)
class IssueImplementationPorts:
    """Narrow controller/effect ports consumed by the orchestration boundary."""

    refresh_generation: Callable[[], Optional[str]]
    dispatch: Callable[[Optional[ImplementationRetryRequest]], CandidateProcessingResult]
    is_draining: Callable[[], bool]
    github_client: object | None = None
    reconciliation_client: object | None = None
    explain_duplicate: Optional[Callable[[str, str], str]] = None
    record_duplicate: Optional[Callable[[str, str], None]] = None
    record_retry: Optional[Callable[[ImplementationRetryRequest, bool], None]] = None
    record_not_started: Optional[Callable[[str, Optional[str]], None]] = None
    record_release: Optional[Callable[[bool], None]] = None
    bind_validation_identity: Optional[Callable[[str], bool]] = None
    reconcile_retry_receipt: Optional[Callable[[str], tuple[ExplicitTargetOutcome, str] | None]] = None
    owner_already_serialized: bool = False
    reconcile_after_dispatch: bool = True


class IssueImplementationService:
    """Own the Issue execution lifetime from ownership through settlement."""

    def __init__(self, routing: IssueStageRoutingStore, slots: ImplementationSlotRepository, local_jobs: Optional[LocalJobStore] = None) -> None:
        self._routing = routing
        self._slots = slots
        self._local_jobs = local_jobs

    def execute(self, request: IssueImplementationRequest, ports: IssueImplementationPorts) -> CandidateProcessingResult:
        owner = ImplementationOwner("issue", request.target_number)
        result = CandidateProcessingResult(type="issue", number=request.target_number)
        generation = request.initial_generation

        if ports.is_draining():
            result.target_outcome = ExplicitTargetOutcome.DEFERRED
            result.actions = ["Deferred - graceful shutdown began before implementation dispatch"]
            return result

        with repository_dispatch_authority(request.repository):
            current = ports.refresh_generation()
            if current != generation:
                result.target_outcome = ExplicitTargetOutcome.SKIPPED
                result.actions = ["Skipped - validated Issue generation changed before ownership admission"]
                return result
            if ports.is_draining():
                result.target_outcome = ExplicitTargetOutcome.DEFERRED
                result.actions = ["Deferred - graceful shutdown began before implementation ownership admission"]
                return result

            execution_id = self._slots.current_execution_id(owner) if request.continue_execution else None
            inherited_execution = execution_id is not None
            owner_existed = owner in self._slots.active_owners()
            retry_authority: Optional[ImplementationRetryRequest] = None
            retry_deferred = False
            already_owned = False

            predecessor = None
            # A new supervised operator job owns a private checkout. Keep cross-generation
            # replacement and stopped-thread continuation on their existing protocols.
            from .stale_jules_recovery import is_recovery_request_id

            key = request.retry_request_id
            if request.manual_retry and key and (key.startswith("specification-successor-") or is_recovery_request_id(key)):
                result.target_outcome = ExplicitTargetOutcome.DEFERRED
                result.actions = ["Automatic request cannot authorize a manual retry"]
                return result
            operator = bool(request.manual_retry and request.explicit_only and request.adoption_id and key and not key.startswith("cloud-followup-") and self._local_jobs is not None and not inherited_execution)
            independent = operator and self._slots.implementation_generation(owner) == generation
            if request.adoption_id and not inherited_execution and not independent:
                try:
                    contracts = ManagedImplementationContracts(ports.reconciliation_client or ports.github_client)
                    if len(contracts.work.history(request.repository, owner.number)) > 1:
                        with self._slots.serialize(owner):
                            predecessor = contracts.settled_predecessor(request.repository, owner.number, request.adoption_id, generation, self._local_jobs, self._routing, manual_retry=request.manual_retry)
                            if predecessor:
                                retry_authority = self._successor(request, owner, ports, predecessor, contracts)
                                if retry_authority is None:
                                    already_owned = True
                                elif retry_authority.status == "owned":
                                    execution_id = retry_authority.ownership_reference
                                else:
                                    retry_deferred = True
                                    result.actions = ["Deferred - replacement implementation awaits ownership"]
                except (ManagedContractUnavailable, RetryRequestConflict) as exc:
                    result.target_outcome = ExplicitTargetOutcome.DEFERRED
                    result.actions = [f"Deferred - reconcile retained implementation: {exc}"]
                    result.refill_retry_required = True
                    return result

            if not inherited_execution and not predecessor:
                if request.manual_retry:
                    if request.retry_request_id is None:
                        raise ValueError("manual retry requires a durable request id")
                    admission = IssueRetryAdmissionService(self._routing, self._slots, self._local_jobs).admit(
                        request.repository,
                        request.target_number,
                        generation,
                        request.retry_request_id,
                        IssueRetryOrigin.MANUAL,
                        github_client=ports.github_client,
                        bypass_capacity=request.explicit_only,
                        independent=independent,
                    )
                    if admission.disposition is IssueRetryDisposition.FAILED:
                        result.error = f"Cannot acquire durable Issue retry authority: {admission.reason}"
                        return result
                    retry_authority = admission.authority if admission.disposition is IssueRetryDisposition.OWNED else None
                    execution_id = retry_authority.ownership_reference if retry_authority is not None else None
                    retry_deferred = admission.disposition in {IssueRetryDisposition.DEFERRED, IssueRetryDisposition.STALE}
                    if admission.disposition is IssueRetryDisposition.DEFERRED:
                        result.actions = [f"Deferred - {admission.reason}"]
                else:
                    execution_id, already_owned = self._start(owner, generation, request, ports.github_client)

            if execution_id is None and not already_owned and not request.explicit_only and not retry_deferred:
                self._slots.reconcile(ports.reconciliation_client)
                current = ports.refresh_generation()
                if current != generation:
                    result.target_outcome = ExplicitTargetOutcome.SKIPPED
                    result.actions = ["Skipped - validated Issue generation changed during capacity reconciliation"]
                    return result
                execution_id, already_owned = self._start(owner, generation, request, ports.github_client)

        if already_owned:
            result.target_outcome = ExplicitTargetOutcome.SKIPPED
            execution = self._slots.current_execution_id(owner) or ""
            explanation = ports.explain_duplicate(generation, execution) if ports.explain_duplicate else "Skipped - this Issue generation already has implementation ownership"
            result.actions = [explanation]
            if ports.record_duplicate is not None:
                ports.record_duplicate(generation, explanation)
            return result
        if execution_id is None:
            reason = "active execution already exists" if self._slots.active_execution_ids(owner) else "logical implementation limit is occupied"
            result.target_outcome = ExplicitTargetOutcome.DEFERRED
            if not result.actions:
                result.actions = [f"Deferred - {reason} ({owner.key})"]
            result.capacity_deferred = not bool(self._slots.active_execution_ids(owner))
            return result

        waiting_for_owner_lock = False
        finished_retry = False
        try:
            if retry_authority is not None and ports.record_retry is not None:
                ports.record_retry(retry_authority, request.manual_retry)
            serialization = nullcontext() if ports.owner_already_serialized else self._slots.serialize(owner)
            waiting_for_owner_lock = True
            with serialization:
                waiting_for_owner_lock = False
                finished_retry = retry_authority is not None and execution_id not in self._slots.active_execution_ids(owner)
                try:
                    contracts = ManagedImplementationContracts(ports.reconciliation_client or ports.github_client)
                    if independent and retry_authority and self._local_jobs:
                        repo_owner, repo_short_name = request.repository.split("/", 1)
                        identity = IssueAttemptIdentity(repo_owner, repo_short_name, owner.number, retry_authority.attempt_id)
                        transfer = contracts.dispatch_guard.inspect_local_job_authority(identity)
                        if transfer and not transfer.admitted:
                            # Replay does not own cleanup of the transferred execution.
                            finished_retry = True
                            result.target_outcome = ExplicitTargetOutcome.DEFERRED
                            result.actions = [f"Retry {retry_authority.request_id} already transferred to a durable local job"]
                            return result
                    if finished_retry:
                        assert retry_authority is not None
                        receipt = contracts.retained_retry(retry_authority)
                        result.dispatch_result = receipt
                        classification = ports.reconcile_retry_receipt(retry_authority.request_id) if ports.reconcile_retry_receipt else None
                        if classification is None:
                            outcome = ExplicitTargetOutcome.SUCCESS if receipt.tracking_complete else ExplicitTargetOutcome.DEFERRED
                            classification = outcome, receipt.diagnostic or f"Retained {receipt.outcome.value} receipt for retry {retry_authority.request_id}"
                        result.target_outcome, result.target_reason = classification
                        result.success = result.target_outcome in {ExplicitTargetOutcome.SUCCESS, ExplicitTargetOutcome.SKIPPED}
                        result.actions = [result.target_reason]
                        if not result.success:
                            result.error = result.target_reason
                        return result
                    if not inherited_execution and ports.bind_validation_identity is not None and not ports.bind_validation_identity(execution_id):
                        result.error = "Could not bind implementation ownership to validated Issue generation"
                        return result
                    if predecessor and request.adoption_id:
                        if contracts.settled_predecessor(request.repository, owner.number, request.adoption_id, generation, self._local_jobs, self._routing) != predecessor:
                            raise ManagedContractUnavailable("Replacement implementation evidence changed")
                        if retry_authority is None or self._slots.retry_acquisition_reference(owner, retry_authority.request_id, retry_authority.attempt_id, generation) != execution_id:
                            raise ManagedContractUnavailable("Replacement execution lost retry ownership")
                    adopted = contracts.admit_execution(request.repository, request.target_number, execution_id, generation, self._slots, inherited=inherited_execution)
                except ManagedContractUnavailable as exc:
                    result.target_outcome = ExplicitTargetOutcome.DEFERRED
                    result.actions = [f"Deferred managed implementation: {exc}"]
                    result.cloud_submission_not_started = not finished_retry
                    result.refill_retry_required = True
                    return result
                scope = None
                if predecessor and retry_authority and not request.manual_retry:
                    scope = SupervisedRetry(retry_authority, self._routing)
                elif operator and not predecessor and retry_authority and retry_authority.request_id == key and adopted.adoption_id == request.adoption_id:
                    scope = SupervisedRetry(retry_authority, self._routing, manual=True)
                with bind_execution_adoption(adopted, supervised_retry=scope):
                    result = ports.dispatch(retry_authority)
                if retry_authority is not None:
                    result.actions.insert(0, f"Retry accepted for issue #{request.target_number}: request={retry_authority.request_id} attempt={retry_authority.attempt_id} phase=owned")
        finally:
            local_transfer = result.dispatch_result is not None and result.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED
            if not finished_retry and not inherited_execution and not local_transfer:
                if waiting_for_owner_lock and retry_authority is None and not owner_existed:
                    reason = "Owner lock was unavailable before dispatch"
                    self._routing.record_implementation_not_started(request.repository, owner.number, generation, reason)
                    if ports.record_not_started is not None:
                        ports.record_not_started(generation, reason)
                    self._slots.finish_execution(owner, execution_id, release_unused_reservation=True)
                else:
                    self._slots.finish_execution(owner, execution_id)
                # A rejected retry proves nothing about its predecessor's generation.
                blocked_retry = retry_authority is not None and result.dispatch_result is not None and result.dispatch_result.publication_blocked
                if result.cloud_submission_not_started is True and not blocked_retry and not independent:
                    self._routing.record_implementation_not_started(request.repository, request.target_number, generation, result.error or "all dispatch candidates confirmed not started", successor=retry_authority if predecessor else None)
                    if ports.record_not_started is not None:
                        ports.record_not_started(generation, result.error)
                    # The typed read wait settles only its exact operation and
                    # publication role. Preserve the owner's other accounting.
                    if result.dispatch_result is None or result.dispatch_result.read_deferral is None:
                        released = False
                        with self._slots.serialize(owner):
                            try:
                                runs = CloudRunRepository(request.repository).list_for_issue(owner.number)
                                binding = CloudManager(request.repository).read_bindings_strict().get(str(owner.number))
                                if not runs and binding is None:
                                    released = self._slots.release_unbound_idle_owner(owner)
                            except Exception as exc:
                                logger.warning("Retaining {} after rejected Cloud submission: cannot confirm absent provider ownership: {}", owner.key, exc)
                        if ports.record_release is not None:
                            ports.record_release(released)
                if not owner_existed and result.actions == ["Skipped - another instance started processing (@auto-coder label added)"]:
                    self._slots.release_unbound_idle_owner(owner)
                if ports.reconcile_after_dispatch:
                    self._slots.reconcile(ports.reconciliation_client)
        return result

    def _successor(self, request: IssueImplementationRequest, owner: ImplementationOwner, ports: IssueImplementationPorts, predecessor: LocalJobRecord, contracts: ManagedImplementationContracts) -> ImplementationRetryRequest | None:
        """Called under owner serialization. Never retire stopped work or inherit its thread."""
        repo, issue, generation = request.repository, owner.number, request.initial_generation
        key = f"specification-successor-{generation}"
        if request.manual_retry:
            if not request.retry_request_id or request.retry_request_id.startswith(("cloud-followup-", "specification-successor-")):
                raise ManagedContractUnavailable("Replacement requires a distinct retry request")
            key = request.retry_request_id
        retries = self._routing.retry_requests(repo, issue)
        unstarted = [r for r in retries if r.generation == generation and r.confirmed_unstarted]
        if unstarted and not request.manual_retry:
            if not self._routing.implementation_not_started(repo, issue, generation) and not any(r.generation == generation and r.status == "owned" and not r.confirmed_unstarted for r in retries):
                raise ManagedContractUnavailable("Missing the successor non-start receipt")
            key += "-" + unstarted[-1].attempt_id
        stale = []
        for prior in retries:
            if prior.confirmed_unstarted:
                if prior.request_id == key:
                    raise ManagedContractUnavailable("A non-started retry requires a fresh request")
                continue
            if prior.request_id == key and (prior.generation != generation or prior.status == "invalidated"):
                raise ManagedContractUnavailable("Retry request does not authorize the current generation")
            if prior.status == "owned" and prior.generation == generation:
                return None
            if prior.status == "pending" and (prior.request_id != key or prior.generation != generation):
                if (
                    prior.generation != generation
                    and prior.request_id.startswith(f"specification-successor-{prior.generation}")
                    and prior.predecessor_captured
                    and not prior.predecessor_provider
                    and prior.refusal == "local execution contention or capacity unavailable"
                    and not prior.ownership_reference
                    and self._slots.implementation_generation(owner) != prior.generation
                    and not self._routing.is_implementation_owned(repo, issue, prior.generation)
                ):
                    stale.append(prior)
                else:
                    raise ManagedContractUnavailable("Another retry has unresolved ownership")
        gate = evaluate_implementation_start(self._routing, self._slots, repo, owner, generation)
        if gate.decision is OwnershipStartDecision.ALREADY_OWNED:
            return None
        if not gate.may_start or self._slots.has_qualifying_implementation_activity(owner):
            raise ManagedContractUnavailable("Implementation ownership is still active")
        previous = self._slots.implementation_generation(owner)
        if previous is not None and previous != predecessor.owner_generation and not (self._routing.implementation_not_started(repo, issue, previous) and (previous == generation or any(r.generation == previous and r.confirmed_unstarted for r in retries))):
            raise ManagedContractUnavailable("The retained slot generation changed")
        if previous == predecessor.owner_generation and not self._slots.matches_retained_issue(predecessor):
            raise ManagedContractUnavailable("The retained slot no longer belongs to the settled job")
        incarnation = self._slots.owner_incarnation(owner)
        revision = self._slots.owner_activity_revision(owner)
        if ports.refresh_generation() != generation:
            raise ManagedContractUnavailable("The submitted family changed before successor acquisition")

        def check_adoption() -> None:
            state = contracts.work.work(repo, issue)
            if not state.adopted or state.adopted.adoption_id != request.adoption_id or state.hold or state.terminal or state.reservation:
                raise ManagedContractUnavailable("Active adoption changed before replacement acquisition")

        check_adoption()
        for prior in stale:
            if self._routing.invalidate_retry_request(prior.request_id, generation, "Replacement changed after capacity refusal").status != "invalidated":
                raise ManagedContractUnavailable("Stale successor acquired ownership")
        begin_implementation_ownership(self._routing, repo, owner, gate)
        self._routing.accept_retry_request(key, repo, issue, generation)
        guard = SuccessorGuard(incarnation, previous, revision, check_adoption)
        try:
            return acquire_serialized_retry(self._routing, self._slots, repo, issue, generation, key, github_client=ports.github_client, bypass_capacity=request.explicit_only, successor_guard=guard)
        except ManagedContractUnavailable:
            # The slot compare refused before writing. Do not leave a pending
            # automatic request blocking a subsequently adopted generation.
            if not request.manual_retry:
                from .managed_family_admission import registered_issue_gate

                changed = registered_issue_gate(contracts.github, repo, issue, work=contracts.work)
                if changed and changed.eligible and changed.generation != generation:
                    self._routing.invalidate_retry_request(key, changed.generation, "Adoption changed before acquisition")
            raise

    def _start(
        self,
        owner: ImplementationOwner,
        generation: str,
        request: IssueImplementationRequest,
        github_client: object | None,
    ) -> tuple[Optional[str], bool]:
        if request.resume_owned_generation:
            execution_id = self._slots.start_execution(
                owner,
                generation=generation,
                bypass_capacity=request.explicit_only,
                allow_urgent_emergency=request.urgent,
                github_client=github_client,
            )
            if execution_id is not None:
                confirm_implementation_ownership(self._routing, request.repository, owner, generation)
            return execution_id, False
        gate = evaluate_implementation_start(self._routing, self._slots, request.repository, owner, generation)
        if gate.decision is OwnershipStartDecision.ALREADY_OWNED:
            return None, True
        if not gate.may_start:
            return None, False
        begin_implementation_ownership(self._routing, request.repository, owner, gate)
        execution_id = self._slots.start_execution(
            owner,
            generation=generation,
            bypass_capacity=request.explicit_only,
            allow_urgent_emergency=request.urgent,
            github_client=github_client,
        )
        if execution_id is not None:
            confirm_implementation_ownership(self._routing, request.repository, owner, generation)
        return execution_id, False
