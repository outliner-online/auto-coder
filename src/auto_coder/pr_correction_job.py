"""Durable runner adapter for synchronous PR review corrections."""

from __future__ import annotations

import json
import threading
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path
from typing import Callable

from .durable_repair_allowance import GenerationLifecycleState, RepairAllowanceLedger
from .local_job_handoff import InvocationOutcome, LocalJobClaim, LocalJobKind, LocalJobOffer, LocalJobRecord, LocalJobState, LocalJobStore
from .local_job_runner import LocalJobExecutionResult
from .local_review_repair import (
    LocalRepairAllowanceAuthority,
    LocalReviewRepairClaim,
    LocalReviewRepairOutcome,
    LocalReviewRepairRequest,
    LocalReviewRepairStore,
    execute_local_review_repair,
    local_review_repair_db_path,
    recover_confirmed_local_review_repair,
)
from .muse_background_observation import bind_muse_job_observation
from .review_feedback_marker import is_adjudication_feedback

ExecutorFactory = Callable[[str, LocalReviewRepairRequest], Callable[[LocalReviewRepairRequest, str], str]]
_recovered_provider_authority: ContextVar[Callable[[], bool] | None] = ContextVar("recovered_correction_provider_authority", default=None)


def revalidate_recovered_correction_provider_entry() -> None:
    """Repeat scoped authority after the backend's own private preparation."""
    authority = _recovered_provider_authority.get()
    if authority is None:
        return
    try:
        authorized = authority()
    except Exception as exc:
        raise RuntimeError(f"Recovered correction authority is unavailable during provider workspace preparation: {exc}") from exc
    if not authorized:
        raise RuntimeError("Recovered correction authority changed during provider workspace preparation")


def resume_pr_correction_publication(job: LocalJobRecord, job_store: LocalJobStore, *, github_client: object | None = None) -> str:
    """Resume a retained commit before downstream validation is awakened."""
    artifact = job_store.get_result_artifact(job.result_reference)
    if artifact is None:
        raise RuntimeError("local correction result artifact is unavailable")
    result = json.loads(artifact.output)
    phase = str(result.get("phase", ""))
    if phase != "publication_pending":
        return phase
    request = PRCorrectionJobAdapter._request(job)
    if github_client is None:
        from .util.gh_cache import GitHubClient

        github_client = GitHubClient.get_instance()
    from .pr_automation_guard import assess_pr_automation

    publication_authorizer = lambda: assess_pr_automation(github_client, request.repository, request.pr_number).allowed
    ledger = RepairAllowanceLedger()
    snapshot = ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number)
    generation = snapshot.get_outstanding_generation()
    if generation is None or generation.generation_id != job.owner_generation:
        raise RuntimeError("local correction allowance changed before publication recovery")
    authority = LocalRepairAllowanceAuthority(ledger, request, generation.generation_id, snapshot.epoch)
    outcome = execute_local_review_repair(
        request,
        store=LocalReviewRepairStore(local_review_repair_db_path(request.repository)),
        allowance_authority=authority,
        publication_authorizer=publication_authorizer,
    )
    if outcome.phase == "publication_pending":
        raise RuntimeError(outcome.reason)
    return outcome.phase


def build_captured_executor(backend_name: str, request: LocalReviewRepairRequest) -> Callable[[LocalReviewRepairRequest, str], str]:
    """Build only the backend policy captured by the accepted envelope."""
    from .cli_helpers import build_backend_manager
    from .llm_backend_config import active_repo_context, get_llm_config
    from .utils import bind_command_execution_cwd, reset_command_execution_cwd

    with active_repo_context(request.repository):
        config = get_llm_config(repo_name=request.repository)
        manager = build_backend_manager(
            selected_backends=[backend_name],
            primary_backend=backend_name,
            models={backend_name: config.get_model_for_backend(backend_name) or backend_name},
            automatic_session_resume=False,
        )

    def invoke(_request: LocalReviewRepairRequest, worktree: str) -> str:
        with active_repo_context(request.repository):
            token = bind_command_execution_cwd(worktree)
            try:
                return manager.run_prompt(request.prompt)
            finally:
                reset_command_execution_cwd(token)

    return invoke


def offer_pr_correction_job(
    request: LocalReviewRepairRequest,
    backend_name: str,
    *,
    store: LocalJobStore | None = None,
    repair_store: LocalReviewRepairStore | None = None,
    allowance_ledger: RepairAllowanceLedger | None = None,
) -> LocalJobRecord | None:
    """Atomically transfer a definitely-unentered correction to the runner."""
    if request.head_repository != request.repository:
        return None
    captured = asdict(request)
    if not request.adopted_specification_id:
        captured.pop("adopted_specification_id")
    payload = json.dumps(captured, sort_keys=True, separators=(",", ":"))
    store = store or LocalJobStore()
    repair_store = repair_store or LocalReviewRepairStore(local_review_repair_db_path(request.repository))
    allowance_ledger = allowance_ledger or RepairAllowanceLedger()
    retained = repair_store.get(request)
    if retained is not None and retained.phase in {"executing", "not_started"} and retained.local_job_id:
        existing = store.get(retained.local_job_id)
        snapshot = allowance_ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number)
        generation = snapshot.get_outstanding_generation()
        if (
            existing is not None
            and existing.state is not LocalJobState.SETTLED
            and existing.upstream_attempt == request.attempt_id
            and existing.owner_incarnation == str(retained.incarnation)
            and generation is not None
            and generation.lifecycle_state
            in {
                GenerationLifecycleState.RESERVED,
                GenerationLifecycleState.CONFIRMED_DELIVERED,
                GenerationLifecycleState.PENDING_REVALIDATION,
            }
            and generation.generation_id == existing.owner_generation
        ):
            return existing
    if retained is not None and retained.phase == "executing" and not retained.invocation_entered and not retained.local_job_id:
        # A prior controller may have acquired the review owner but lost the
        # cross-store race to another unsettled PR edit. Re-enter the atomic
        # transfer instead of permanently stranding that valid retained claim.
        offer = LocalJobOffer(LocalJobKind.PR_REVIEW_CORRECTION, request.repository, request.pr_number, request.attempt_id, backend_name, payload, adopted_specification_id=request.adopted_specification_id)
        return store.offer_pr_correction(offer, request, repair_store, allowance_ledger)
    claim = repair_store.admit(request)
    if not claim.admitted:
        retained = repair_store.get(request, claim.attempt_id)
        return store.get(retained.local_job_id) if retained is not None and retained.local_job_id else None
    offer = LocalJobOffer(LocalJobKind.PR_REVIEW_CORRECTION, request.repository, request.pr_number, request.attempt_id, backend_name, payload, adopted_specification_id=request.adopted_specification_id)
    return store.offer_pr_correction(offer, request, repair_store, allowance_ledger)


class PRCorrectionJobAdapter:
    """Revalidate exact-head authority immediately before local model entry."""

    def __init__(self, github_client: object, executor_factory: ExecutorFactory, job_store: LocalJobStore | None = None) -> None:
        self.github_client = github_client
        self.executor_factory = executor_factory
        self.job_store = job_store or LocalJobStore()
        self._executor_lock = threading.Lock()
        self._executors: dict[str, Callable[[LocalReviewRepairRequest, str], str]] = {}

    @staticmethod
    def _request(job: LocalJobRecord) -> LocalReviewRepairRequest:
        raw = json.loads(job.invocation_input)
        raw["feedback_identities"] = tuple(raw["feedback_identities"])
        return LocalReviewRepairRequest(**raw)

    def authorize_provider_entry(self, job: LocalJobRecord) -> bool:
        with self._executor_lock:
            self._executors.pop(job.job_id, None)
        authorized = self._authority_is_current(job)
        if authorized:
            request = self._request(job)
            executor = self.executor_factory(job.backend_name, request)
            with self._executor_lock:
                self._executors[job.job_id] = executor
        return authorized

    def _authority_is_current(self, job: LocalJobRecord, *, admitted_recovery: bool = False, prepared_provider: bool = False, publication_retry: bool = False) -> bool:
        from .managed_implementation_contract import ManagedImplementationContracts

        request = self._request(job)
        if job.kind is not LocalJobKind.PR_REVIEW_CORRECTION or request.attempt_id != job.upstream_attempt:
            return False
        if job.adopted_specification_id != request.adopted_specification_id:
            return False
        managed = ManagedImplementationContracts(self.github_client).resolve_repair(job.repository, job.target_number, job.adopted_specification_id)
        if managed is not None and managed.render() not in request.prompt:
            return False
        from .pr_automation_guard import assess_pr_automation

        if not assess_pr_automation(self.github_client, request.repository, request.pr_number).allowed:
            return False
        metadata = self.github_client.get_pull_request_routing_metadata_strict(request.repository, request.pr_number)  # type: ignore[attr-defined]
        if metadata.state != "open" or (metadata.head_sha, metadata.head_ref, metadata.head_repository) != (request.head_sha, request.head_ref, request.head_repository):
            return False
        from .pr_processor import (
            _LOCAL_REPAIR_MARKERS,
            ReviewRepairRouteDisposition,
            _revalidate_local_review_repair_route,
            _review_feedback_identity,
            _select_review_repair_route,
            is_change_provenance_thread,
        )

        current_pr = {
            "number": request.pr_number,
            "body": metadata.body,
            "head": {"ref": metadata.head_ref, "sha": metadata.head_sha, "repo": {"full_name": metadata.head_repository}},
        }
        if request.recovered_origin:
            current_pr.update(state="open", base={"ref": request.base_ref, "sha": request.base_sha, "repo": {"full_name": request.repository}})
        elif not any(marker in metadata.body for marker in _LOCAL_REPAIR_MARKERS):
            if not metadata.author_login:
                return False
            current_pr["user"] = {"login": metadata.author_login}
        route = _select_review_repair_route(request.repository, current_pr, self.github_client, self.job_store)
        route = _revalidate_local_review_repair_route(route, request.repository, current_pr, self.github_client, self.job_store)
        if request.recovered_origin:
            if route.disposition is not ReviewRepairRouteDisposition.RECOVERED_SYNCHRONOUS or (route.recovered_origin, route.backend_name, route.base_ref, route.base_sha) != (request.recovered_origin, job.backend_name, request.base_ref, request.base_sha):
                return False
        elif route.disposition is not ReviewRepairRouteDisposition.LOCAL_REQUIRED:
            return False
        if route.evidence != metadata:
            return False
        threads = self.github_client.get_pr_review_threads_strict(request.repository, request.pr_number)  # type: ignore[attr-defined]
        actionable: set[str] = set()
        for thread in threads:
            if thread.is_resolved or thread.is_outdated or is_change_provenance_thread(thread):
                continue
            addressed_through = max(
                (index for index, comment in enumerate(thread.comments) if "<!-- auto-coder-review-addressed:v1 -->" in comment.body),
                default=-1,
            )
            for index, comment in enumerate(thread.comments):
                if index <= addressed_through or is_adjudication_feedback(comment.body):
                    continue
                actionable.add(_review_feedback_identity(f"{request.repository}#{request.pr_number}:local:", thread, index))
        if not set(request.feedback_identities) <= actionable:
            return False
        repair = LocalReviewRepairStore(local_review_repair_db_path(request.repository)).get(request)
        generation = RepairAllowanceLedger().get_snapshot("https://api.github.com", request.repository, request.pr_number).get_outstanding_generation()
        invocation_matches = bool(repair and repair.local_job_id == job.job_id and (repair.invocation_entered if admitted_recovery or prepared_provider else not repair.invocation_entered))
        if prepared_provider:
            current_job = self.job_store.get(job.job_id)
            if repair is None or repair.phase != "executing" or current_job is None or (current_job.state, current_job.execution_incarnation, current_job.runner_owner) != (LocalJobState.RUNNING, job.execution_incarnation, job.runner_owner):
                return False
        expected_state = GenerationLifecycleState.CONFIRMED_DELIVERED if prepared_provider or publication_retry else GenerationLifecycleState.RESERVED
        return bool(invocation_matches and generation and generation.lifecycle_state is expected_state and generation.generation_id == job.owner_generation and generation.bundle_reference == request.attempt_id)

    def authorize_recovery(self, job: LocalJobRecord) -> bool:
        """Authorize the already-entered correction, never a fresh allowance."""
        return self._authority_is_current(job, admitted_recovery=True)

    def recover_continuation(
        self,
        job: LocalJobRecord,
        provider_session: str,
        remaining_seconds: float,
    ) -> LocalJobExecutionResult | None:
        """Reuse a retained correction result when it reached publication."""
        del provider_session, remaining_seconds
        downstream = self.recover_interrupted(job)
        if downstream is not None:
            return downstream
        continuation = self.job_store.get_continuation(job.job_id)
        if continuation is None or not continuation.final_output:
            return None
        request = self._request(job)
        ledger = RepairAllowanceLedger()
        snapshot = ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number)
        generation = snapshot.get_outstanding_generation()
        if generation is None or generation.generation_id != job.owner_generation:
            return None
        authority = LocalRepairAllowanceAuthority(ledger, request, generation.generation_id, snapshot.epoch)
        outcome = recover_confirmed_local_review_repair(
            request,
            continuation.final_output,
            store=LocalReviewRepairStore(local_review_repair_db_path(request.repository)),
            allowance_authority=authority,
            publication_authorizer=lambda: self._publication_allowed(request),
        )
        if outcome.phase in {"indeterminate", "publication_pending"}:
            return None
        result = InvocationOutcome.CANNOT_FIX if outcome.phase == "terminal_failure" else InvocationOutcome.COMPLETED
        return LocalJobExecutionResult(result, json.dumps(asdict(outcome), sort_keys=True), outcome.reason)

    def _publication_allowed(self, request: LocalReviewRepairRequest) -> bool:
        from .managed_implementation_contract import ManagedImplementationContracts
        from .pr_automation_guard import assess_pr_automation

        ManagedImplementationContracts(self.github_client).resolve_repair(request.repository, request.pr_number, request.adopted_specification_id)
        return assess_pr_automation(self.github_client, request.repository, request.pr_number).allowed

    def invoke(self, job: LocalJobRecord) -> LocalJobExecutionResult:
        """Invoke directly while preserving the durable entry checkpoint."""
        return self.invoke_at_provider_entry(job, lambda: self.job_store.mark_provider_entered(LocalJobClaim(job, True)))

    def invoke_at_provider_entry(self, job: LocalJobRecord, checkpoint: Callable[[], bool]) -> LocalJobExecutionResult:
        """Prepare first, then revalidate and checkpoint actual model entry."""
        request = self._request(job)
        with self._executor_lock:
            executor = self._executors.pop(job.job_id)
        store = LocalReviewRepairStore(local_review_repair_db_path(request.repository))
        incarnation = int(job.upstream_incarnation.split(":", 1)[0])
        ledger = RepairAllowanceLedger()
        snapshot = ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number)
        authority = LocalRepairAllowanceAuthority(ledger, request, job.owner_generation or "", snapshot.epoch)

        from .llm_backend_config import get_llm_config

        backend_type = get_llm_config(repo_name=job.repository).resolve_backend_type(job.backend_name)
        observe_job = backend_type == "muse" or (backend_type == "codex-exec-cloud" and job.cloud_edit_transport == "push")

        def observed_executor(current_request: LocalReviewRepairRequest, worktree: str) -> str:
            workspace = Path(worktree).resolve()
            claim = LocalJobClaim(job, True)
            if not self.job_store.bind_workspace(
                claim,
                workspace_path=workspace,
                source_commit=current_request.head_sha,
                source_ref=current_request.head_ref,
                work_branch=current_request.head_ref,
                publication_remote="origin",
                owner_incarnation=job.upstream_incarnation,
                owner_generation=job.owner_generation,
            ):
                raise RuntimeError("PR correction workspace could not be bound to its local job")
            observed_job = self.job_store.get(job.job_id)
            if observed_job is None:
                raise RuntimeError("PR correction local job disappeared before provider entry")
            token = _recovered_provider_authority.set((lambda: self._authority_is_current(job, prepared_provider=True)) if request.recovered_origin else None)
            try:
                with bind_muse_job_observation(self.job_store, observed_job, observed_job.runner_owner, authorize_entry=lambda _: self._authority_is_current(job, prepared_provider=True)):
                    return executor(current_request, worktree)
            finally:
                _recovered_provider_authority.reset(token)

        outcome = execute_local_review_repair(
            request,
            store=store,
            executor=observed_executor if observe_job or request.recovered_origin else executor,
            allowance_authority=authority,
            accepted_claim=LocalReviewRepairClaim(True, "executing", request.attempt_id, incarnation),
            local_job_id=job.job_id,
            provider_entry_authorizer=lambda: self._authority_is_current(job),
            provider_entry_checkpoint=checkpoint,
            publication_authorizer=lambda: self._publication_allowed(request),
        )
        result = InvocationOutcome.COMPLETED
        if outcome.phase == "terminal_failure":
            result = InvocationOutcome.CANNOT_FIX
        elif outcome.phase in {"indeterminate", "publication_pending"}:
            result = InvocationOutcome.FAILED
        return LocalJobExecutionResult(
            result,
            json.dumps(asdict(outcome), sort_keys=True),
            outcome.reason,
            definitely_not_started=outcome.phase == "not_started",
        )

    def recover_interrupted(self, job: LocalJobRecord, *, retained_request: LocalReviewRepairRequest | None = None) -> LocalJobExecutionResult | None:
        """Resume a retained controller commit without entering the model again."""
        request = self._request(job)
        store = LocalReviewRepairStore(local_review_repair_db_path(request.repository))
        retained = store.get(request)
        if retained_request is not None and (request != retained_request or retained is None or retained.phase != "indeterminate"):
            return None
        if retained is None or retained.phase not in {"indeterminate", "publication_pending", "awaiting_validation"} or retained.local_job_id != job.job_id:
            return None
        ledger = RepairAllowanceLedger()
        snapshot = ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number)
        generation = snapshot.get_outstanding_generation()
        if generation is None or generation.generation_id != job.owner_generation:
            return None
        authority = LocalRepairAllowanceAuthority(ledger, request, generation.generation_id, snapshot.epoch)
        if retained.phase == "indeterminate":
            from .review_identity_recovery import recover_identity_failure

            recovered = recover_identity_failure(self.job_store, job, store, retained, authority, lambda: self._authority_is_current(job, admitted_recovery=True, publication_retry=True))
            if not recovered or not recovered.published:
                return None
            outcome = recovered
        elif retained.phase == "awaiting_validation":
            authority.mark_completion(code_changed=True, evidence=f"local correction published as {retained.result_sha}")
            outcome = LocalReviewRepairOutcome(
                "awaiting_validation",
                f"published {retained.result_sha} to {request.head_ref}; independent validation is required",
                executed=True,
                published=True,
            )
        else:
            outcome = execute_local_review_repair(request, store=store, allowance_authority=authority, publication_authorizer=lambda: self._publication_allowed(request))
        if outcome.phase == "publication_pending":
            return None
        result = InvocationOutcome.FAILED if outcome.phase == "indeterminate" else InvocationOutcome.COMPLETED
        return LocalJobExecutionResult(result, json.dumps(asdict(outcome), sort_keys=True), outcome.reason)
