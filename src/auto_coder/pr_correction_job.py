"""Durable runner adapter for synchronous PR review corrections."""

from __future__ import annotations

import hashlib
import json
import threading
from contextvars import ContextVar
from dataclasses import asdict
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .durable_repair_allowance import GenerationLifecycleState, RepairAllowanceLedger
from .local_job_handoff import InvocationOutcome, LocalJobClaim, LocalJobKind, LocalJobOffer, LocalJobRecord, LocalJobResultArtifact, LocalJobState, LocalJobStore
from .local_job_runner import LocalJobExecutionResult
from .local_llm_observability import observe_local_llm_call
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
from .opensandbox_ci_repair import original_publication, repair_history, require_session_target, resolve_session_publication
from .opensandbox_issue import OPENSANDBOX_PROVIDER, invoke_opensandbox_issue, record_session_repair_publication
from .review_feedback_marker import is_adjudication_feedback

if TYPE_CHECKING:
    from .cloud_pr_followup import PendingCorrection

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
    retry_receipt = job.backend_name == OPENSANDBOX_PROVIDER and job.invocation_outcome is InvocationOutcome.FAILED and phase == "awaiting_validation"
    if phase != "publication_pending" and not retry_receipt:
        return phase
    request = PRCorrectionJobAdapter._request(job)
    if github_client is None:
        from .util.gh_cache import GitHubClient

        github_client = GitHubClient.get_instance()
    from .pr_automation_guard import assess_pr_automation

    publication_authorizer = lambda: assess_pr_automation(github_client, request.repository, request.pr_number).allowed
    repairs = LocalReviewRepairStore(local_review_repair_db_path(request.repository))
    if job.backend_name == OPENSANDBOX_PROVIDER:
        adapter = PRCorrectionJobAdapter(github_client, build_captured_executor, job_store)
        publication_authorizer = lambda: adapter._can_publish(job, request)
        if job_store.get(job.job_id) != job or job.state is not LocalJobState.DOWNSTREAM_EFFECTS_PENDING or verified_correction_artifact(job_store, job, InvocationOutcome.FAILED) != artifact:
            raise RuntimeError("OpenSandbox recovery artifact changed")
        retained = repairs.get(request)
        if retry_receipt or (retained and retained.phase == "awaiting_validation"):
            # Push readback already succeeded. Only the exact broker acknowledgment
            # can be reconciled, even if the first reply was lost.
            adapter.confirm_recovered_publication(job, request, repairs)
            return "awaiting_validation"
    ledger = RepairAllowanceLedger()
    snapshot = ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number)
    generation = snapshot.get_outstanding_generation()
    if generation is None or generation.generation_id != job.owner_generation:
        raise RuntimeError("local correction allowance changed before publication recovery")
    authority = LocalRepairAllowanceAuthority(ledger, request, generation.generation_id, snapshot.epoch)
    outcome = execute_local_review_repair(
        request,
        store=repairs,
        allowance_authority=authority,
        local_job_id=job.job_id,
        opensandbox_session=job.backend_name == OPENSANDBOX_PROVIDER,
        publication_authorizer=publication_authorizer,
    )
    if outcome.phase == "publication_pending":
        raise RuntimeError(outcome.reason)
    if job.backend_name == OPENSANDBOX_PROVIDER and outcome.published:
        adapter.confirm_recovered_publication(job, request, repairs)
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
    for name in ("scoped_input", "scoped_base_sha", "scoped_discussions", "scoped_contract"):
        if not captured[name]:
            captured.pop(name)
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
        if "scoped_discussions" in raw:
            raw["scoped_discussions"] = tuple(tuple(item) for item in raw["scoped_discussions"])
        return LocalReviewRepairRequest(**raw)

    def authorize_provider_entry(self, job: LocalJobRecord) -> bool:
        with self._executor_lock:
            self._executors.pop(job.job_id, None)
        native_session = job.backend_name == OPENSANDBOX_PROVIDER
        authorized = self._authority_is_current(job)
        if authorized:
            request = self._request(job)
            if native_session:
                source = resolve_session_publication(self.job_store, job, github=self.github_client, base_sha=request.scoped_base_sha, head_repository=request.head_repository, head_ref=request.head_ref, head_sha=request.head_sha)

                def native_executor(current: LocalReviewRepairRequest, worktree: str) -> str:
                    execution = self.job_store.get(job.job_id)
                    if execution is None or not execution.provider_entered or execution.source_commit != current.head_sha or Path(execution.workspace_path) != Path(worktree).resolve() or not self._authority_is_current(job, prepared_provider=True):
                        raise RuntimeError("OpenSandbox review authority changed before isolated entry")

                    def authorize_repair() -> bool:
                        return (
                            current == request
                            and self.job_store.get(job.job_id) == execution
                            and original_publication(self.job_store, job, request.head_repository, request.head_ref) == source.publication
                            and repair_history(self.job_store, job, source.publication) == source.history
                            and self._authority_is_current(job, prepared_provider=True)
                        )

                    with observe_local_llm_call(backend=OPENSANDBOX_PROVIDER, backend_type=OPENSANDBOX_PROVIDER, provider="codex", model=None, invocation_id=job.execution_incarnation, continuation=True, is_noedit=False):
                        return invoke_opensandbox_issue(execution, Path(worktree), current.prompt, repair=source, authorize_repair=authorize_repair).output

                executor: Callable[[LocalReviewRepairRequest, str], str] = native_executor
            else:
                executor = self.executor_factory(job.backend_name, request)
            with self._executor_lock:
                self._executors[job.job_id] = executor
        return authorized

    def _authority_is_current(self, job: LocalJobRecord, *, admitted_recovery: bool = False, prepared_provider: bool = False, disconnected: bool = False, publication_retry: bool = False) -> bool:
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
        if (route.backend_name == OPENSANDBOX_PROVIDER) != (job.backend_name == OPENSANDBOX_PROVIDER):
            return False
        if job.backend_name == OPENSANDBOX_PROVIDER and (not request.feedback_identities or not request.scoped_input or not request.scoped_discussions):
            return False
        if route.evidence != metadata:
            return False
        threads = self.github_client.get_pr_review_threads_strict(request.repository, request.pr_number)  # type: ignore[attr-defined]
        if job.backend_name == OPENSANDBOX_PROVIDER:
            from .pr_processor import _opensandbox_review_scope

            scope = _opensandbox_review_scope(self.github_client, route, threads, set(request.feedback_identities), job.adopted_specification_id)
            if (scope.reconciliation_key, scope.base_sha, scope.contract, scope.discussions) != (request.scoped_input, request.scoped_base_sha, request.scoped_contract, request.scoped_discussions):
                return False
        elif request.scoped_input:
            from .controller_identity_history import controller_author_set_for_client
            from .pr_processor import _scoped_local_contract_identity
            from .review_thread_validation import substantive_discussion_digest

            live = self.github_client.get_pull_request_metadata_strict(request.repository, request.pr_number)  # type: ignore[attr-defined]
            if not isinstance(live, dict) or live.get("number") != request.pr_number or live.get("state") != "open" or live.get("merged") is True or (live.get("head") or {}).get("sha") != request.head_sha or (live.get("base") or {}).get("sha") != request.scoped_base_sha:
                return False
            if not request.scoped_contract or _scoped_local_contract_identity(self.github_client, request.repository, live) != request.scoped_contract:
                return False
            authors = controller_author_set_for_client(self.github_client, request.repository)
            expected = dict(request.scoped_discussions)
            actual = {thread.id: substantive_discussion_digest(thread, authors) for thread in threads if thread.id in expected}
            if actual != expected or not expected:
                return False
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
        invocation_matches = bool(repair and repair.local_job_id == job.job_id and (repair.invocation_entered if admitted_recovery or prepared_provider or disconnected else not repair.invocation_entered))
        if prepared_provider:
            current_job = self.job_store.get(job.job_id)
            if repair is None or repair.phase != "executing" or current_job is None or (current_job.state, current_job.execution_incarnation, current_job.runner_owner) != (LocalJobState.RUNNING, job.execution_incarnation, job.runner_owner):
                return False
        expected_state = GenerationLifecycleState.CONFIRMED_DELIVERED if prepared_provider or disconnected or publication_retry else GenerationLifecycleState.RESERVED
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
            publication_authorizer=lambda: self._can_publish(job, request),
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

    def _can_publish(self, job: LocalJobRecord, request: LocalReviewRepairRequest) -> bool:
        if not self._publication_allowed(request):
            return False
        if job.backend_name == OPENSANDBOX_PROVIDER:
            publication = original_publication(self.job_store, job, request.head_repository, request.head_ref)
            require_session_target(self.github_client, job, publication, request.head_sha, request.scoped_base_sha)
        return True

    def confirm_recovered_publication(self, job: LocalJobRecord, request: LocalReviewRepairRequest, store: LocalReviewRepairStore) -> None:
        retained = store.get(request)
        if not retained or not self._confirm_native_publication(job, request, store) or store.get(request) != retained:
            raise RuntimeError("OpenSandbox repair publication receipt is unconfirmed")
        if not self.job_store.record_effect(LocalJobClaim(job, True), "opensandbox_review_recovery", "completed", f"{job.result_reference}:{retained.result_sha}"):
            raise RuntimeError("OpenSandbox review recovery was not retained")

    def _confirm_native_publication(self, job: LocalJobRecord, request: LocalReviewRepairRequest, store: LocalReviewRepairStore) -> bool:
        from .development_pr_admission import development_repair_observation

        try:
            retained = store.get(request)
            if (
                retained is None
                or not retained.invocation_entered
                or retained.local_job_id != job.job_id
                or retained.phase != "awaiting_validation"
                or retained.publication_send_state != "entered"
                or (retained.head_sha, retained.head_ref) != (request.head_sha, request.head_ref)
                or (request.repository, request.pr_number, request.attempt_id, request.adopted_specification_id) != (job.repository, job.target_number, job.upstream_attempt, job.adopted_specification_id)
                or job.upstream_incarnation != f"{retained.incarnation}:{job.owner_generation}"
            ):
                return False
            publication = original_publication(self.job_store, job, request.head_repository, request.head_ref)
            execution = self.job_store.get(job.job_id)
            if execution is None or execution.execution_incarnation != job.execution_incarnation or execution.source_commit != request.head_sha or not execution.provider_entered:
                return False
            with development_repair_observation(execution, request.head_ref, retained.result_sha):
                if not self._publication_allowed(request):
                    return False
                require_session_target(self.github_client, job, publication, retained.result_sha, request.scoped_base_sha)
            record_session_repair_publication(job, ref=request.head_ref, admitted_head=request.head_sha, resulting_head=retained.result_sha)
            return True
        except Exception:
            return False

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

        backend_type = OPENSANDBOX_PROVIDER if job.backend_name == OPENSANDBOX_PROVIDER else get_llm_config(repo_name=job.repository).resolve_backend_type(job.backend_name)
        observe_job = backend_type in {"muse", "codex-exec-cloud"}
        terminal_response = ""

        def observed_executor(current_request: LocalReviewRepairRequest, worktree: str) -> str:
            nonlocal terminal_response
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
                    response = executor(current_request, worktree)
                    if backend_type in {OPENSANDBOX_PROVIDER, "codex-exec-cloud"}:
                        terminal_response = response
                    return response
            finally:
                _recovered_provider_authority.reset(token)

        outcome = execute_local_review_repair(
            request,
            store=store,
            executor=observed_executor if observe_job or request.recovered_origin or backend_type == OPENSANDBOX_PROVIDER else executor,
            allowance_authority=authority,
            accepted_claim=LocalReviewRepairClaim(True, "executing", request.attempt_id, incarnation),
            local_job_id=job.job_id,
            opensandbox_session=job.backend_name == OPENSANDBOX_PROVIDER,
            provider_entry_authorizer=lambda: self._authority_is_current(job),
            provider_entry_checkpoint=checkpoint,
            publication_authorizer=lambda: self._can_publish(job, request),
        )
        artifact = asdict(outcome)
        if terminal_response:
            artifact["terminal_response"] = terminal_response
        output = json.dumps(artifact, sort_keys=True)
        if job.backend_name == OPENSANDBOX_PROVIDER and outcome.published and not self._confirm_native_publication(job, request, store):
            return LocalJobExecutionResult(InvocationOutcome.FAILED, output, "broker repair publication receipt is unconfirmed")
        result = InvocationOutcome.COMPLETED
        if outcome.phase == "terminal_failure":
            result = InvocationOutcome.CANNOT_FIX
        elif outcome.phase in {"indeterminate", "publication_pending"}:
            result = InvocationOutcome.FAILED
        return LocalJobExecutionResult(
            result,
            output,
            outcome.reason,
            definitely_not_started=outcome.phase == "not_started",
        )

    def recover_interrupted(self, job: LocalJobRecord, *, retained_request: LocalReviewRepairRequest | None = None) -> LocalJobExecutionResult | None:
        """Resume a retained controller commit without entering the model again."""
        request = self._request(job)
        store = LocalReviewRepairStore(local_review_repair_db_path(request.repository))
        retained = store.get(request)
        if retained_request is not None and request != retained_request:
            return None
        if retained is None or retained.phase not in {"indeterminate", "publication_pending", "awaiting_validation"} or retained.local_job_id != job.job_id:
            return None
        if retained_request is not None and retained.phase == "awaiting_validation":
            return None
        ledger = RepairAllowanceLedger()
        snapshot = ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number)
        generation = snapshot.get_outstanding_generation()
        if generation is None or generation.generation_id != job.owner_generation:
            return None
        authority = LocalRepairAllowanceAuthority(ledger, request, generation.generation_id, snapshot.epoch)
        if retained.phase == "indeterminate" or retained_request is not None:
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
            outcome = execute_local_review_repair(request, store=store, allowance_authority=authority, local_job_id=job.job_id, opensandbox_session=job.backend_name == OPENSANDBOX_PROVIDER, publication_authorizer=lambda: self._can_publish(job, request))
        if outcome.phase == "publication_pending":
            return None
        if job.backend_name == OPENSANDBOX_PROVIDER and outcome.published and not self._confirm_native_publication(job, request, store):
            return None
        result = InvocationOutcome.FAILED if outcome.phase == "indeterminate" else InvocationOutcome.COMPLETED
        return LocalJobExecutionResult(result, json.dumps(asdict(outcome), sort_keys=True), outcome.reason)


def verified_correction_artifact(jobs: LocalJobStore, job: LocalJobRecord, expected: InvocationOutcome | None) -> LocalJobResultArtifact | None:
    artifact = jobs.get_execution_result_artifact(job.job_id, job.execution_incarnation)
    if not artifact or artifact.outcome is not expected or job.invocation_outcome is not expected or artifact.artifact_id != job.result_reference:
        return None
    material = json.dumps([job.job_id, job.execution_incarnation, artifact.outcome.value, artifact.output], separators=(",", ":"))
    if hashlib.sha256(material.encode()).hexdigest() != artifact.artifact_id:
        return None
    return artifact


class SettledCorrection(str, Enum):
    INDETERMINATE = "settled_indeterminate"
    UNVERIFIED = "settled_unverified"


def classify_settled_correction(job: LocalJobRecord, request: LocalReviewRepairRequest, backend: str, authority: LocalRepairAllowanceAuthority) -> SettledCorrection:
    """Only a matching entered backend failure can retire the Strong retry timer."""
    if job.state is not LocalJobState.SETTLED or job.invocation_outcome is not InvocationOutcome.FAILED or not job.provider_entered or not job.execution_incarnation:
        return SettledCorrection.UNVERIFIED
    jobs = LocalJobStore()
    repairs = LocalReviewRepairStore(local_review_repair_db_path(request.repository))
    row = repairs.get(request)
    offer = LocalJobOffer(LocalJobKind.PR_REVIEW_CORRECTION, request.repository, request.pr_number, request.attempt_id, backend, job.invocation_input, adopted_specification_id=request.adopted_specification_id)
    if (
        row is None
        or row.phase != "indeterminate"
        or not row.invocation_entered
        or not row.reason
        or row.result_sha
        or row.publication_started
        or row.publication_send_state != "not_entered"
        or row.pre_push_evidence_json
        or row.workspace_path != job.workspace_path
        or row.expected_push_url != request.expected_push_url
        or row.local_job_id != job.job_id
        or (row.head_sha, row.head_ref, row.feedback_identities) != (request.head_sha, request.head_ref, request.feedback_identities)
        or (job.kind, job.repository, job.target_number, job.upstream_attempt, job.backend_name) != (offer.kind, offer.repository, offer.target_number, offer.upstream_attempt, backend)
        or (job.job_id, job.input_identity, job.adopted_specification_id) != (offer.job_id, offer.input_identity, request.adopted_specification_id)
        or (job.source_commit, job.source_ref) != (request.head_sha, request.head_ref)
        or job.owner_generation != authority.generation_id
        or job.owner_incarnation != job.upstream_incarnation
        or job.owner_incarnation != f"{row.incarnation}:{authority.generation_id}"
        or PRCorrectionJobAdapter._request(job) != request
    ):
        return SettledCorrection.UNVERIFIED
    artifact = verified_correction_artifact(jobs, job, InvocationOutcome.FAILED)
    result = json.loads(artifact.output) if artifact else None
    if not isinstance(result, dict) or result.get("executed") is not True or result.get("published") is not False or result != asdict(LocalReviewRepairOutcome("indeterminate", f"local backend outcome is indeterminate: {row.reason}", executed=True)):
        return SettledCorrection.UNVERIFIED
    snapshot = authority.ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number)
    generation = snapshot.get_outstanding_generation()
    if (
        snapshot.epoch != authority.epoch
        or generation is None
        or generation.generation_id != job.owner_generation
        or generation.lifecycle_state != GenerationLifecycleState.CONFIRMED_DELIVERED
        or generation.bundle_reference != request.attempt_id
        or jobs.get_execution_result_artifact(job.job_id, job.execution_incarnation) != artifact
        or jobs.get(job.job_id) != job
        or repairs.get(request) != row
    ):
        return SettledCorrection.UNVERIFIED
    return SettledCorrection.INDETERMINATE


def recover_disconnected_review(repository: str, number: int, github, pending: PendingCorrection) -> LocalReviewRepairOutcome | None:
    """Serialize both first recovery and receipt consumption across restarts."""
    from .runtime_locks import ensure_lock_directory, file_lock, lock_path

    jobs = LocalJobStore()
    path = lock_path(repository, jobs.path, "cloud-review", pending.job_id)
    ensure_lock_directory(path)
    with file_lock(path, reentrant=False):
        return _consume_disconnected_review(jobs, repository, number, github, pending)


def _consume_disconnected_review(jobs: LocalJobStore, repository: str, number: int, github, pending: PendingCorrection) -> LocalReviewRepairOutcome | None:

    from .cloud_pr_followup import PendingCorrection, correction_authorized, recover_correction
    from .codex_exec_cloud_edits import apply_cloud_edit
    from .codex_exec_cloud_progress import CloudInvocationIdentity, CloudStartReceipt, cloud_disconnect
    from .codex_exec_cloud_push import CloudDelivery, _git
    from .muse_background_observation import MuseJobObservationContext
    from .worktree_utils import get_current_local_workspace, isolated_local_llm_worktree

    with jobs._operation_connection() as db:
        rows = db.execute(
            "SELECT s.job_id,s.execution_id,s.origin,s.thread_id,s.prior_turns,s.request_sha256,s.native_turn FROM cloud_pr_sends s " "JOIN local_jobs j ON j.job_id=s.job_id WHERE j.repository=? AND j.target_number=? AND (s.native_turn IS NULL OR s.job_id=?) LIMIT 2",
            (repository, number, pending.job_id),
        ).fetchall()
        if len(rows) != 1 or PendingCorrection(*rows[0]) != pending:
            return None
        start = db.execute("SELECT * FROM codex_cloud_starts WHERE execution_id=?", (pending.execution,)).fetchone()
    job = jobs.get(pending.job_id)
    if not start or not job or job.kind != LocalJobKind.PR_REVIEW_CORRECTION or job.cloud_edit_transport != "push" or not job.provider_entered or job.invocation_outcome != InvocationOutcome.FAILED or job.state not in (LocalJobState.DOWNSTREAM_EFFECTS_PENDING, LocalJobState.SETTLED):
        return None
    adapter = PRCorrectionJobAdapter(github, build_captured_executor, jobs)
    request = adapter._request(job)
    offer = LocalJobOffer(job.kind, repository, number, request.attempt_id, job.backend_name, job.invocation_input, adopted_specification_id=request.adopted_specification_id)
    if not request.recovered_origin.startswith("cloud-publication:") or (offer.job_id, offer.input_identity, request.repository, request.pr_number, request.head_sha, request.head_ref, request.head_repository) != (
        job.job_id,
        job.input_identity,
        repository,
        number,
        job.source_commit,
        job.source_ref,
        repository,
    ):
        return None
    artifact = verified_correction_artifact(jobs, job, InvocationOutcome.FAILED)
    if artifact is None:
        return None
    result = json.loads(artifact.output)
    repairs = LocalReviewRepairStore(local_review_repair_db_path(repository))
    record = repairs.get(request)
    if not record:
        return None
    prefix = "codex exec --cloud failed (exit 1): "
    identity = CloudInvocationIdentity(*start[:9])
    suffix = "; " + CloudStartReceipt(identity, pending.thread, "observed").conclusion()
    # The terminal transition clears the workspace and replaces the disconnect
    # reason. The original failed invocation artifact still proves that reason.
    terminal = record.terminal_refusal
    if not isinstance(result, dict) or not isinstance(result.get("reason"), str):
        return None
    reason = result["reason"].removeprefix("local backend outcome is indeterminate: ")
    if (
        (terminal and (not pending.native_turn or record.workspace_path or record.pre_push_evidence_json))
        or (not terminal and (record.phase != "indeterminate" or record.reason != reason or record.workspace_path != job.workspace_path))
        or not record.invocation_entered
        or record.publication_started
        or record.result_sha
        or record.publication_send_state != "not_entered"
        or (record.local_job_id, record.head_sha, record.head_ref, record.expected_push_url, record.feedback_identities) != (job.job_id, job.source_commit, job.source_ref, request.expected_push_url, request.feedback_identities)
        or job.owner_incarnation != job.upstream_incarnation
        or job.upstream_incarnation != f"{record.incarnation}:{job.owner_generation}"
        or result != asdict(LocalReviewRepairOutcome("indeterminate", f"local backend outcome is indeterminate: {reason}", executed=True))
        or not reason.startswith(prefix)
        or not reason.endswith(suffix)
        or not cloud_disconnect(reason.removeprefix(prefix).removesuffix(suffix))
    ):
        return None
    ledger = RepairAllowanceLedger()
    snapshot = ledger.get_snapshot("https://api.github.com", repository, number)
    authority = LocalRepairAllowanceAuthority(ledger, request, job.owner_generation or "", snapshot.epoch)

    def current(_job):
        return repairs.get(request) == record and jobs.get(job.job_id) == job and jobs.get_execution_result_artifact(job.job_id, job.execution_incarnation) == artifact and adapter._authority_is_current(job, disconnected=True)

    managed = MuseJobObservationContext(jobs, job, job.runner_owner, current)
    if not correction_authorized(managed, pending):
        return None
    if terminal:
        generation = snapshot.get_outstanding_generation()
        if not generation or generation.owning_identity != "local-review-repair" or set(generation.covered_blocker_ids) != set(request.feedback_identities):
            return None
        if recover_correction(managed, identity, pending) != "CANNOT_FIX":
            return None
        return recover_confirmed_local_review_repair(request, "CANNOT_FIX", store=repairs, allowance_authority=authority, publication_authorizer=lambda: adapter._publication_allowed(request), disconnected=record)
    root = Path(record.workspace_path)
    if root.is_symlink() or root.parent.is_symlink():
        return None
    dirty = bool(_git(root, "status", "--porcelain", "--untracked-files=all"))
    if dirty and not pending.native_turn:
        return None
    with isolated_local_llm_worktree(root):
        binding = get_current_local_workspace()
        if not binding:
            return None
        delivery = CloudDelivery.for_execution(managed, binding, pending.execution)

        expected_tree = ""

        def prepare(answer: str) -> None:
            nonlocal expected_tree
            if answer == "CANNOT_FIX":
                if dirty:
                    raise ValueError("Refused correction has unexpected edits")
                delivery.verify()
            else:
                from .codex_exec_cloud_edits import is_cloud_review_no_edit

                if is_cloud_review_no_edit(job.source_commit, answer):
                    if dirty:
                        raise ValueError("Cloud no-change recovery has unexpected edits")
                    delivery.verify()
                    expected_tree = apply_cloud_edit(binding.workspace, job.source_commit, answer, allow_empty=True).tree
                    return
                pushed = delivery.fetch(answer)
                expected_tree = _git(binding.workspace, "rev-parse", pushed[0] + "^{tree}")
                if dirty:
                    # Only the exact prior handoff can survive a consumer crash.
                    _git(binding.workspace, "add", "-A")
                    if _git(binding.workspace, "write-tree") != expected_tree:
                        raise ValueError("Retained Cloud workspace differs from the staged edit")
                else:
                    apply_cloud_edit(binding.workspace, job.source_commit, answer, pushed=pushed)

        answer = recover_correction(managed, identity, pending, prepare=prepare)
    return recover_confirmed_local_review_repair(request, answer, store=repairs, allowance_authority=authority, publication_authorizer=lambda: adapter._publication_allowed(request), disconnected=record, expected_tree=expected_tree)
