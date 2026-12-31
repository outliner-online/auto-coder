"""
Main automation engine for Auto-Coder.
"""

import asyncio
import dataclasses
import hashlib
import inspect
import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Union, cast

import httpx

if TYPE_CHECKING:
    from .specification_adoption import AdoptionOutcome
    from .specification_candidate_state import CandidateTicket
    from .specification_candidates import CandidateResult
    from .specification_operator_progression import SpecificationSelection
    from .specification_product_merge import ProductMergeOutcome

from . import fix_to_pass_tests_runner as fix_to_pass_tests_runner_module
from .adopted_specification_section import issue_author_text
from .adversarial_validation_scheduler import AdversarialValidationScheduler
from .automation_config import AutomationConfig, Candidate, CandidateProcessingResult, ExplicitTargetOutcome, ProcessResult, PRProcessingOutcome
from .backend_manager import LLMBackendManager, get_llm_backend_manager, run_llm_prompt
from .candidate_queue import CandidateQueue
from .ci_ready import ReadyTarget, ci_ready_enabled
from .ci_ready_evaluation import worker_readiness
from .claude_followup_waits import get_claude_followup_wait_store
from .codex_retry_reconciliation import CodexRetryReconciler
from .decomposition_analyzer import DecompositionIssue
from .decomposition_validation_lifecycle import (
    DECOMPOSITION_PUBLICATION_STAGE,
    DecompositionDecision,
    DecompositionValidationLifecycle,
)
from .dependency_observation_cache import DEPENDENCY_OBSERVATION_TTL, DependencyObservationCache
from .deployment_channel import repository_dispatch_authority
from .development_pr_admission import REPOSITORY as DEVELOPMENT_REPOSITORY
from .development_pr_admission import DevelopmentAdmissionRefused, development_pr_scope, require_admitted_pr_read
from .entity_invalidation import (
    EXTERNAL_MERGE_APPROVAL_RECHECK_SECONDS,
    EXTERNAL_MERGE_APPROVAL_WAIT,
    PROCESSING_FAILURE_BACKOFF_SECONDS,
    ClaimedInvalidation,
    CompletionOutcome,
    CompletionTransition,
    DeferredInvalidation,
    DurableInvalidationQueue,
    EntityIdentity,
    InvalidationDisposition,
    InvalidationTransition,
    ReevaluationOperationConflict,
    ReevaluationReceipt,
    issue_stabilization_deadline,
)
from .exceptions import AutoCoderRetryableBackendError, CloudSubmissionNotStartedError
from .execution_trace import EventKind, Outcome, current_scope, get_trace_collector
from .fix_to_pass_tests_runner import fix_to_pass_tests
from .git_branch import extract_number_from_branch, git_commit_with_retry, git_pull
from .git_commit import git_push
from .git_info import get_current_branch
from .github_ci_observer import ci_read_phase_method, end_ci_read_phase
from .github_pending_work import (
    PendingObligation,
    PendingReason,
    PendingWorkOwnershipError,
    PendingWorkPersistenceError,
    PendingWorkScheduler,
    StageOutcome,
    WorkIdentity,
    get_pending_work_store,
    is_current_pending_work_claim,
    repository_ownership_key,
)
from .github_request_governor import GitHubRequestDeferred, GitHubRequestGovernor, GovernorStateError
from .health_monitor import get_health_monitor, heartbeat, install_asyncio_diagnostics
from .implementation_ownership import (
    OwnershipStartDecision,
    begin_implementation_ownership,
    confirm_implementation_ownership,
    evaluate_implementation_start,
)
from .implementation_reclamation_scheduler import (
    ReclamationObligationStore,
    recover_obligations_at_startup,
    run_due_reclamation_checks,
    schedule_reevaluation_for_pr_owner,
)
from .implementation_skip_diagnostic import duplicate_suppression_guidance, explain_already_owned
from .implementation_slots import (
    ImplementationAdmissionPreparationRequired,
    ImplementationAdmissionRefused,
    ImplementationHierarchyConflict,
    ImplementationHierarchyUnavailable,
    ImplementationOwner,
    ImplementationOwnerResolutionError,
    ImplementationSlotObservation,
    ImplementationSlotRepository,
    ImplementationSlotUnavailable,
)
from .invocation_admission import GateSnapshot, GateState, InvocationAdmissionGate, install_invocation_gate, reset_invocation_gate
from .issue_admission_cache import IssueAdmissionCache
from .issue_context import extract_associated_issue_numbers, get_linked_issues_context
from .issue_implementation_service import IssueImplementationPorts, IssueImplementationRequest, IssueImplementationService
from .issue_implementation_worker import ImplementationLaneOutcome, IssueImplementationWorker
from .issue_job_finalizer import IssuePublicationResult
from .issue_job_runtime import IssueJobRuntime
from .issue_local_job import IssueJobAuthorizationPorts, IssueJobGitHubPort
from .issue_processor import create_feature_issues
from .issue_retry_admission import IssueRetryAdmissionService, IssueRetryDisposition, IssueRetryOrigin
from .issue_review_rerun import IssueReviewRerunOperation, ReviewSubject, SubjectRerunStatus
from .issue_review_service import (
    IssueReviewService,
    LaneItemOutcome,
    ReconciledReviewTarget,
    build_decomposition_descriptor,
    build_individual_descriptor,
)
from .issue_runtime_composition import IssueRuntimeComposition
from .issue_stage_routing import (
    IMPLEMENTATION_STAGE,
    REVIEW_STAGE,
    ContractIdentity,
    ImplementationRetryRequest,
    IssueStageRoutingStore,
    PendingLaneItem,
    ReviewRequirement,
    family_review_generation,
    implementation_classification,
    implementation_generation,
    review_classification,
    standalone_review_generation,
)
from .label_manager import LabelManager
from .llm_backend_config import active_repo_context, get_pr_review_allowlist_from_config, get_review_adjudicator_allowlist_from_config
from .local_job_handoff import CIRouteUpgrade, LocalJobClaim, LocalJobKind, LocalJobRecord, LocalJobStore, LocalJobStoreUnavailable, RetainedPRRepairClaim
from .local_job_runner import LocalJobRunner
from .logger_config import get_logger
from .managed_family import FamilyDeferred
from .managed_family_admission import FamilyAdmission
from .merge_operation_scheduler import get_merge_operation_scheduler
from .merge_operation_state import EffectName, MergeOperation, OperationStatus
from .objective_evidence import ObjectiveSubmissionUnavailable, submission_source_identity
from .open_target_observations import OpenTarget, OpenTargetObservations
from .parent_issue_reconciliation import ParentDeclarationStatus, ParentOperationalError, ParentSpecificationError, parse_parent_declaration
from .planning_pr_observer import PlanningPrObservation, PlanningPrObservationStore, PlanningPrObserver, PlanningPrRoleConsumer, PlanningPrRoleHandoffStore
from .pr_automation_guard import PRAutomationRefused
from .pr_processor import PR_PROCESSING_STAGE, DraftPRAdmissionEvidence, DraftPRRepairAuthority, LocalPRRepairContext, ReviewRepairRouteDecision
from .pr_processor import _create_pr_analysis_prompt as _engine_pr_prompt
from .pr_processor import _get_pr_diff as _pr_get_diff
from .pr_processor import draft_pr_repair_authority_scope, process_pull_request
from .progress_footer import ProgressStage
from .prompt_loader import render_prompt
from .reissue_required_store import ReissueRequiredStore
from .repo_job_trace import (
    RepoJobExecutionHandle,
    RepoJobExecutionScope,
    RepoJobFacts,
    RepoJobKind,
    RepoJobTarget,
    RepoJobTraceCollector,
    current_repo_job_scope,
    get_repo_job_trace_collector,
    observations_for_execution,
    resolve_repo_job_target,
    unassociated_observations_for_target,
)
from .requirement_contract import REQUIREMENT_CONTRACT_PARSER_VERSION, build_normative_issue_manifest
from .review_adjudication_github import ADJUDICATION_DB_ENV, DEFAULT_ADJUDICATION_DB_PATH, AdjudicationContextStore, AdjudicationSnapshot, ReviewAdjudicationService
from .review_capture import issue_review_audit
from .shutdown_context import install_admission_check, reset_admission_check
from .sibling_dependencies import (
    BlockedByDeclarationStatus,
    DependencySatisfaction,
    GraphValidity,
    IssueEvidence,
    IssueState,
    IssueType,
    evaluate_family_graph,
    parse_blocked_by_declaration,
)
from .specification_analyzer import IndividualRelationshipContext
from .specification_repository import SpecificationPairStore
from .specification_validation_lifecycle import (
    DIAGNOSTIC_EFFECT,
    READINESS_WITHDRAWAL_EFFECT,
    VALIDATION_PUBLICATION_STAGE,
    SpecificationValidationLifecycle,
    ValidationDecision,
    configured_provider_identity,
    validation_publication_identity,
)
from .test_log_utils import extract_important_errors
from .test_result import TestResult
from .trace_logger import get_trace_logger
from .update_manager import check_for_updates_and_restart
from .util.gh_cache import IMPLEMENTATION_READY_LABEL, GitHubClient, InvalidOpenEntitiesObservation, InvalidSubIssueRelationshipError, get_ghapi_client, is_implementation_ready, parse_parent_issue_number, parse_parent_issue_url_number, resolve_authoritative_item_type
from .util.github_action import check_and_handle_closed_state, get_github_actions_logs_from_url, is_item_closed_on_github
from .util.github_cache import get_github_cache
from .util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, GitHubReadCancelled, GitHubRequestError, RequestProvenance, cancel_github_reads_when, configure_github_request_boundary, is_issue_resource_read
from .utils import CommandExecutor, get_target_container, log_action
from .validation_scheduler import ValidationAdmissionDeferred, ValidationJob, ValidationScheduler
from .worker_startup_failure import StartupReconciliationFailure
from .workflow_pr_binding import WorkflowPrBinding, WorkflowPrBindingRepository

logger = get_logger(__name__)

_RECONCILIATION_ADMISSION_DEFERRALS = frozenset(
    {
        "request_in_flight",
        "admission_queue",
        "mutation_spacing",
        "request_rolling_window",
        "mutation_minute_window",
        "mutation_hour_window",
        "governor_initialization_contention",
        "governor_transaction_contention",
        "rate_limit_cooldown",
    }
)


def _reconciliation_admission_deferral(error: BaseException) -> GitHubRequestDeferred | None:
    """Recover a typed, definitely-unsent deferral from operational wrappers."""
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, GitHubRequestDeferred) and current.reason in _RECONCILIATION_ADMISSION_DEFERRALS and current.outcome.classification is GitHubApiOutcome.REFUSED and current.outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT:
            return current
        # Reconciliation deliberately wraps failures with ``raise ... from``.
        # Only that explicit causal chain is authoritative: implicit or
        # suppressed ``__context__`` may belong to an unrelated programming
        # error raised while a prior deferral was being handled.
        if not isinstance(current, (ParentOperationalError, FamilyDeferred)):
            return None
        current = current.__cause__
    return None


def _reconciliation_request_error(error: BaseException) -> GitHubRequestError | None:
    """Preserve admission, transport, and received read-throttle evidence."""
    deferred = _reconciliation_admission_deferral(error)
    if deferred is not None:
        return deferred
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, GitHubRequestError) and current.outcome.classification is GitHubApiOutcome.TRANSPORT_FAILURE:
            return current
        if isinstance(current, GitHubRequestError):
            outcome = current.outcome
            if (
                outcome.classification in {GitHubApiOutcome.PRIMARY_THROTTLED, GitHubApiOutcome.SECONDARY_THROTTLED, GitHubApiOutcome.THROTTLED}
                and outcome.context.method == "GET"
                and outcome.context.kind == "read"
                and outcome.delivery is DeliveryCertainty.HTTP_RESPONSE_RECEIVED
                and outcome.provenance is RequestProvenance.NETWORK
            ):
                return current
        if not isinstance(current, (ParentOperationalError, FamilyDeferred)):
            return None
        current = current.__cause__
    return None


LOCAL_JOB_WORKSPACE_RECLAMATION_INTERVAL_SECONDS = 60 * 60
MAINTENANCE_INTERVAL_SECONDS = 60
PLANNING_PR_WORKERS = 2
OPEN_PR_DISCOVERY_INTERVAL_SECONDS = 60 * 60
CAPACITY_STATE_CHECK_INTERVAL_SECONDS = 1
REFILL_RETRY_INTERVAL_SECONDS = 60
INVALID_REQUIREMENT_CONTRACT_MARKER_PREFIX = "auto-coder-invalid-requirement-contract"
INVALID_DEPENDENCY_MARKER_PREFIX = "auto-coder-invalid-sibling-dependency"
STARTUP_RECONCILIATION_STAGE = "startup-reconciliation"
STARTUP_RECONCILIATION_EFFECT = "startup-scan"
# Pending-work stage for an Issue hierarchy/readiness evaluation interrupted by
# a GitHub operational failure. See PR_PROCESSING_STAGE in pr_processor.py for
# the equivalent PR-side stage.
ISSUE_PROCESSING_STAGE = "specification-intake"
ISSUE_PROCESSING_REFRESH_EFFECT = "authoritative-refresh"
ISSUE_PARENT_RECONCILIATION_EFFECT = "authoritative-parent-reconciliation"
CODEX_RETRY_HANDOFF_STAGE = "codex-retry-handoff"
CODEX_RETRY_HANDOFF_EFFECT = "joined-bookkeeping"


def _is_issue_reconciliation_wait(obligation: PendingObligation) -> bool:
    """Limit intake gating to admission waits and received-parent reconciliation."""
    return obligation.reason is PendingReason.ADMISSION_DEFERRED or (obligation.reason is PendingReason.THROTTLED and ISSUE_PARENT_RECONCILIATION_EFFECT in obligation.unfinished_effects)


def _issue_content_revision(issue_data: Dict[str, Any]) -> str:
    """Stable fingerprint of the Issue inputs an evaluation decision relied on.

    Used to detect a changed title/body between deferral and resumption
    (REQ-003): a resumed evaluation must not authorize an action using
    observations that were current for a different revision of the Issue.
    """
    title = str(issue_data.get("title") or "")
    body = issue_author_text(str(issue_data.get("body") or ""))
    return hashlib.sha256(f"{title}\x1f{body}".encode("utf-8", "surrogatepass")).hexdigest()


_TARGET_OUTCOME_TO_TRACE_OUTCOME = {
    ExplicitTargetOutcome.SUCCESS: Outcome.COMPLETED,
    ExplicitTargetOutcome.DEFERRED: Outcome.DEFERRED,
    ExplicitTargetOutcome.SKIPPED: Outcome.SKIPPED,
    ExplicitTargetOutcome.BLOCKED: Outcome.BLOCKED,
    ExplicitTargetOutcome.FAILED: Outcome.FAILED,
}


def _record_issue_stage_result(
    item_number: int,
    stage_id: str,
    label: str,
    outcome: Outcome,
    facts: Optional[Dict[str, Any]] = None,
) -> None:
    """Record an Issue stage-result event using whatever execution scope is active.

    Uses the ambient ``ExecutionScope`` bound by the enclosing candidate
    evaluation (REQ-002); when none is bound the event is retained as
    legacy/unscoped by ``TraceCollector`` rather than inventing one. A
    diagnostic-recorder failure is caught here and never propagates into the
    admission/dispatch decision it is describing (REQ-008).
    """
    try:
        get_trace_collector().record_event(
            EventKind.STAGE_RESULT,
            stage_id=stage_id,
            origin=stage_id,
            label=label,
            outcome=outcome,
            facts=facts,
        )
    except Exception:
        logger.opt(exception=True).debug("Diagnostic trace recording failed for issue#{} stage {}; continuing", item_number, stage_id)


def _record_pr_stage_result(
    pr_number: int,
    stage_id: str,
    label: str,
    outcome: Outcome,
    facts: Optional[Dict[str, Any]] = None,
) -> None:
    """Record a PR stage-result event for a boundary reached before any execution scope opens.

    ``_PrProcessingStageHandler`` and ``_MergeOperationResumeHandler`` can
    discover a superseded/stale head and discard the obligation before ever
    calling ``AutomationEngine._process_single_candidate`` (REQ-001 of Issue
    #1946: strict-refresh failures or superseded-head exits before common
    processing must still emit their own execution-scoped evidence). A
    diagnostic-recorder failure here is caught and never affects the
    resumption decision it describes (REQ-008).
    """
    try:
        get_trace_collector().record_event(
            EventKind.STAGE_RESULT,
            stage_id=stage_id,
            origin=stage_id,
            label=label,
            outcome=outcome,
            facts=facts,
        )
    except Exception:
        logger.opt(exception=True).debug("Diagnostic trace recording failed for pr#{} stage {}; continuing", pr_number, stage_id)


def _map_candidate_result_outcome(result: "CandidateProcessingResult") -> Outcome:
    """Derive an honest execution outcome from what the boundary actually reported.

    Only fields the producing code already set are consulted (REQ-007): an
    explicit ``target_outcome`` is authoritative when present, otherwise the
    ordinary success/error/deferral flags decide. Anything this mapping
    cannot classify from real evidence stays UNKNOWN rather than defaulting
    to a successful outcome (REQ-001).
    """
    target_outcome = result.target_outcome
    if isinstance(target_outcome, str):
        try:
            target_outcome = ExplicitTargetOutcome(target_outcome)
        except ValueError:
            target_outcome = None
    if target_outcome is not None and target_outcome in _TARGET_OUTCOME_TO_TRACE_OUTCOME:
        return _TARGET_OUTCOME_TO_TRACE_OUTCOME[target_outcome]
    if result.capacity_deferred or result.refill_retry_required:
        return Outcome.DEFERRED
    if result.error:
        return Outcome.FAILED
    if result.success:
        return Outcome.COMPLETED
    return Outcome.UNKNOWN


def _require_handler_repository(repo_name: str, obligation: PendingObligation) -> None:
    """Fence every production handler before it can derive an external action."""
    if repository_ownership_key(obligation.identity.repository) != repository_ownership_key(repo_name):
        logger.error(
            "Pending-work handler ownership refused: configured repository={!r}, obligation repository={!r}",
            repo_name,
            obligation.identity.repository,
        )
        raise PendingWorkOwnershipError("Pending-work handler received a foreign obligation")


class _StartupReconciliationHandler:
    """Retries the durable startup-recovery obligation via the pending-work scheduler.

    Startup recovery has no partial, non-idempotent mutation of its own: it
    only reads authoritative GitHub state and durably (re)invalidates the
    entities it discovers, through the same path used for webhooks. An
    obligation left 'running' by a controller that stopped mid-dispatch is
    therefore simply retried the same way as a fresh dispatch.
    """

    def __init__(self, engine: "AutomationEngine", repo_name: str) -> None:
        self._engine = engine
        self._repo_name = repo_name

    def dispatch(self, obligation: PendingObligation) -> StageOutcome:
        _require_handler_repository(self._repo_name, obligation)
        return self._run()

    def recover(self, obligation: PendingObligation) -> StageOutcome:
        _require_handler_repository(self._repo_name, obligation)
        return self._run()

    def _run(self) -> StageOutcome:
        engine = self._engine
        loop = engine._loop
        assert loop is not None, "startup reconciliation obligation dispatched before the engine loop started"
        try:
            asyncio.run_coroutine_threadsafe(engine._attempt_startup_reconciliation(self._repo_name), loop).result()
        except GitHubRequestError as exc:
            return StageOutcome(error=exc)
        except InvalidOpenEntitiesObservation:
            # Only explicit enumeration validation failures become this block;
            # unrelated defects and operational errors keep their own paths.
            logger.error("Startup GitHub enumeration for {} returned invalid or incomplete observations; retaining an evaluation-failed operational block", self._repo_name)
            return StageOutcome(blocked_reason=PendingReason.EVALUATION_FAILED, blocked_error="Startup GitHub enumeration returned invalid or incomplete observations; inspect the response, correct the cause, then use pending-work retry for this obligation.")
        if engine.is_draining:
            return StageOutcome()
        assert engine._startup_reconciliation_event is not None
        loop.call_soon_threadsafe(engine._startup_reconciliation_event.set)
        return StageOutcome(completed_effects=(STARTUP_RECONCILIATION_EFFECT,))


@dataclasses.dataclass
class _ObservedPRCandidate(Candidate):
    """One uncached PR response for immediate admission, never a queue payload."""

    observation: Optional[tuple[str, int, dict]] = dataclasses.field(default=None, repr=False, compare=False)


def _strict_pr_observation(engine: "AutomationEngine", repository: str, number: int) -> tuple[Any, ReadyTarget | None]:
    """Share revocation on existing strict reads, including early resumption exits."""
    readiness = engine.invalidations.readiness if ci_ready_enabled() else None
    try:
        raw = engine.github.get_pull_request_metadata_strict(repository, number)
    except (httpx.HTTPStatusError, GitHubRequestError) as exc:
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else exc.status_code
        if status == 404 and readiness is not None:
            readiness.observe(repository, number, None)
        raise
    return raw, readiness.observe(repository, number, raw) if readiness is not None else None


class _PrProcessingStageHandler:
    """Resumes a PR evaluation deferred by a GitHub operational failure.

    Dispatch always re-establishes the PR's current head before authorizing
    anything: it never resends whatever decision was in flight when the
    original ``GitHubRequestError`` was raised. Resumption goes through
    ``AutomationEngine._process_single_candidate`` -- the same production
    entrypoint the ordinary worker pool uses -- so LabelManager ownership,
    author allow-listing, and every other admission gate apply identically to
    a resumed evaluation and a freshly discovered one (REQ-004).
    """

    def __init__(self, engine: "AutomationEngine", repo_name: str) -> None:
        self._engine = engine
        self._repo_name = repo_name

    def dispatch(self, obligation: PendingObligation) -> StageOutcome:
        _require_handler_repository(self._repo_name, obligation)
        return self._run(obligation)

    def recover(self, obligation: PendingObligation) -> StageOutcome:
        _require_handler_repository(self._repo_name, obligation)
        return self._run(obligation)

    def _run(self, obligation: PendingObligation) -> StageOutcome:
        entity = obligation.identity.entity
        pr_number: Optional[int] = None
        if entity.startswith("pr:"):
            try:
                pr_number = int(entity.split(":", 1)[1])
            except ValueError:
                pr_number = None
        if pr_number is None:
            logger.warning("Malformed PR pending-work identity {!r}; discarding obligation", entity)
            return StageOutcome(superseded=True)
        # Opening this resumption's own execution scope here -- before the
        # strict-refresh read and the superseded-head check -- gives it a
        # fresh execution identity even when it never reaches
        # ``_process_single_candidate`` (REQ-001 of Issue #1946). When that
        # call is reached, ``_process_single_candidate_unified`` detects it
        # is already nested in this same (repository, "pr", pr_number) scope
        # and continues it rather than opening a second one.
        try:
            handle_cm = get_trace_collector().start_execution(
                repository=self._repo_name,
                item_type="pr",
                item_number=pr_number,
                origin="pr-pending-work-resumption",
                stage_id="pr.pending-work-resume",
                label=f"pr#{pr_number} pending-work resumption",
            )
        except Exception:
            logger.opt(exception=True).debug("Diagnostic trace recording failed opening execution scope for pr#{}; continuing untraced", pr_number)
            outcome, _result = self._run_impl(obligation, pr_number)
            return outcome
        with handle_cm as handle:
            outcome, result = self._run_impl(obligation, pr_number)
            try:
                if result is not None:
                    handle.set_outcome(_map_candidate_result_outcome(result))
                elif outcome.superseded:
                    handle.set_outcome(Outcome.SUPERSEDED)
                elif outcome.error is not None:
                    handle.set_outcome(Outcome.DEFERRED)
                else:
                    handle.set_outcome(Outcome.UNKNOWN)
            except Exception:
                logger.opt(exception=True).debug("Diagnostic trace recording failed finishing execution scope for pr#{}; continuing", pr_number)
            return outcome

    def _run_impl(self, obligation: PendingObligation, pr_number: int) -> tuple[StageOutcome, Optional["CandidateProcessingResult"]]:
        engine = self._engine
        try:
            raw_pr, _ = _strict_pr_observation(engine, self._repo_name, pr_number)
        except GitHubRequestError as exc:
            _record_pr_stage_result(pr_number, "pr.strict-refresh", f"pr#{pr_number} strict refresh", Outcome.DEFERRED, {"reason": str(exc), "phase": "pending-work-resumption"})
            return StageOutcome(error=exc), None
        pr_data = engine.github.get_pr_details(raw_pr)
        if pr_data.get("state") == "closed" or pr_data.get("merged") is True:
            if engine._reconcile_terminal_pr_resumption(self._repo_name, pr_data) is False:
                return StageOutcome(), None
            _record_pr_stage_result(pr_number, "pr.pending-work-resume-refresh", f"pr#{pr_number} pending-work resume refresh", Outcome.SUPERSEDED, {"reason": "PR is terminal", "state": pr_data.get("state"), "merged": pr_data.get("merged") is True})
            return StageOutcome(superseded=True), None
        current_head = str((pr_data.get("head") or {}).get("sha") or "")
        # A changed head since deferral means the retained observations no
        # longer describe the PR being resumed. Discard this obligation and
        # let normal invalidation/webhook handling evaluate the new head on
        # its own terms rather than fabricating a re-evaluation here
        # (REQ-003, REQ-006).
        if obligation.identity.revision and current_head != obligation.identity.revision:
            _record_pr_stage_result(
                pr_number,
                "pr.pending-work-resume-refresh",
                f"pr#{pr_number} pending-work resume refresh",
                Outcome.SUPERSEDED,
                {"expected_head": obligation.identity.revision, "current_head": current_head},
            )
            return StageOutcome(superseded=True), None
        result = engine._process_single_candidate(self._repo_name, _ObservedPRCandidate(type="pr", data=pr_data, priority=0, observation=(self._repo_name, pr_number, raw_pr)), origin="pr-pending-work-resumption")
        if result.target_outcome is ExplicitTargetOutcome.DEFERRED:
            # The resumed evaluation hit another operational failure and has
            # already re-persisted its own obligation through the same defer
            # path; nothing further to apply here.
            return StageOutcome(), result
        return StageOutcome(completed_effects=obligation.unfinished_effects), result


class _MergeOperationResumeHandler:
    """Resumes a durable merge operation once its own retry deadline has passed.

    ``merge_operation_scheduler.MergeOperationScheduler`` owns only timing:
    it hands this handler the due ``MergeOperation`` and nothing more. This
    handler re-establishes the PR's current head before doing anything else
    and, when it still matches the operation's expected head, resumes
    through the very same ``AutomationEngine._process_single_candidate``
    entrypoint every other PR evaluation goes through (REQ-005, REQ-006).
    Normal processing re-validates CI/review/thread/mergeability conditions
    on its own before reaching ``pr_processor._merge_pr``, which is what
    actually advances the operation's still-unfinished effect through
    ``merge_operation_adapter`` -- this handler never calls GitHub itself and
    never re-implements that validation.
    """

    def __init__(self, engine: "AutomationEngine", repo_name: str) -> None:
        self._engine = engine
        self._repo_name = repo_name

    def __call__(self, operation: MergeOperation) -> None:
        from .merge_operation_state import owns_merge_operation

        if not owns_merge_operation(self._repo_name, operation.identity):
            raise ValueError("Merge-operation repository does not match the resume handler")
        pr_number = operation.identity.pr_number
        # As with ``_PrProcessingStageHandler``, this resumption's own scope
        # is opened here so a strict-refresh failure or a superseded-head
        # exit -- both before ``_process_single_candidate`` is ever called --
        # still carries a fresh execution identity (REQ-001 of Issue #1946).
        try:
            handle_cm = get_trace_collector().start_execution(
                repository=operation.identity.repository,
                item_type="pr",
                item_number=pr_number,
                origin="merge-operation-resumption",
                stage_id="pr.merge-operation-resume",
                label=f"pr#{pr_number} merge-operation resumption",
            )
        except Exception:
            logger.opt(exception=True).debug("Diagnostic trace recording failed opening execution scope for pr#{}; continuing untraced", pr_number)
            self._run_impl(operation, pr_number)
            return
        with handle_cm as handle:
            outcome = self._run_impl(operation, pr_number)
            try:
                handle.set_outcome(outcome)
            except Exception:
                logger.opt(exception=True).debug("Diagnostic trace recording failed finishing execution scope for pr#{}; continuing", pr_number)

    def _run_impl(self, operation: MergeOperation, pr_number: int) -> Outcome:
        engine = self._engine
        try:
            raw_pr, _ = _strict_pr_observation(engine, operation.identity.repository, pr_number)
        except GitHubRequestError as exc:
            logger.info("Could not refresh PR #{} for merge-operation resumption: {}", pr_number, exc)
            _record_pr_stage_result(pr_number, "pr.strict-refresh", f"pr#{pr_number} strict refresh", Outcome.DEFERRED, {"reason": str(exc), "phase": "merge-operation-resumption"})
            return Outcome.DEFERRED
        pr_data = engine.github.get_pr_details(raw_pr)
        if operation.status is OperationStatus.MERGE_CONFIRMED:
            # A closure retry never enters candidate, approval or merge dispatch.
            from .linked_issue_closure import LinkedIssueClosureStore
            from .pr_processor import _close_linked_issues, _confirmed_merge_commit_sha
            from .specification_product_merge import product_merge_policy

            repository = operation.identity.repository
            receipt = operation.effect(EffectName.MERGE).receipt
            sha = _confirmed_merge_commit_sha(repository, pr_number)
            outcome = Outcome.DEFERRED
            terminal = pr_data.get("number") == pr_number and pr_data.get("state") == "closed" and raw_pr.get("merged") is True
            if terminal and sha and receipt and receipt.merge_commit_sha == sha == raw_pr.get("merge_commit_sha"):
                policy = product_merge_policy(engine.github).reconcile(repository, pr_number)
                if policy.permitted_to_finalize and policy.status == "unmanaged":
                    _close_linked_issues(repository, pr_number, engine.github, confirmed_merge_commit_sha=sha, resume_only=True)
                    if (pr_number, sha) not in LinkedIssueClosureStore().pending(repository):
                        outcome = Outcome.COMPLETED
            _record_pr_stage_result(pr_number, "pr.merge-operation-resume-refresh", f"pr#{pr_number} merge-operation resume refresh", outcome, {"reason": "Linked-Issue closure pending" if outcome is Outcome.DEFERRED else "Linked-Issue closure settled"})
            return outcome
        if pr_data.get("state") == "closed" or pr_data.get("merged") is True:
            from .merge_operation_state import get_merge_operation_store

            if engine._reconcile_terminal_pr_resumption(operation.identity.repository, pr_data) is False:
                return Outcome.DEFERRED
            get_merge_operation_store().supersede(operation.identity)
            _record_pr_stage_result(pr_number, "pr.merge-operation-resume-refresh", f"pr#{pr_number} merge-operation resume refresh", Outcome.SUPERSEDED, {"reason": "PR is terminal", "state": pr_data.get("state"), "merged": pr_data.get("merged") is True})
            return Outcome.SUPERSEDED
        from .pr_processor import _pr_automation_decision, _reconcile_guarded_merge

        guard = _pr_automation_decision(engine.github, operation.identity.repository, pr_number)
        if not guard.allowed:
            if guard.blocked:
                try:
                    _reconcile_guarded_merge(engine.github, operation.identity.repository, pr_number)
                except Exception as exc:
                    logger.warning("Stopped PR merge receipt remains unresolved: {}", exc)
            return Outcome.BLOCKED if guard.blocked else Outcome.DEFERRED
        current_head = str((pr_data.get("head") or {}).get("sha") or "")
        if current_head and current_head != operation.expected_head_sha:
            # A newer head invalidates this operation's own execution
            # permission; normal invalidation/webhook handling evaluates the
            # new head on its own terms rather than this handler fabricating
            # a re-evaluation for it (REQ-006).
            from .merge_operation_state import get_merge_operation_store
            from .specification_product_merge import product_merge_policy

            observed = product_merge_policy(engine.github, operations=get_merge_operation_store()).reconcile(operation.identity.repository, pr_number)
            if not observed.open_for_attempt and not observed.permitted_to_finalize:
                _record_pr_stage_result(pr_number, "pr.merge-operation-resume-refresh", f"pr#{pr_number} merge-operation resume refresh", Outcome.DEFERRED, {"reason": observed.reason})
                return Outcome.DEFERRED
            get_merge_operation_store().supersede(operation.identity)
            _record_pr_stage_result(
                pr_number,
                "pr.merge-operation-resume-refresh",
                f"pr#{pr_number} merge-operation resume refresh",
                Outcome.SUPERSEDED,
                {"expected_head": operation.expected_head_sha, "current_head": current_head},
            )
            return Outcome.SUPERSEDED
        result = engine._process_single_candidate(operation.identity.repository, Candidate(type="pr", data=pr_data, priority=0), origin="merge-operation-resumption")
        return _map_candidate_result_outcome(result)


class _IssueProcessingStageHandler:
    """Resumes an Issue hierarchy/readiness evaluation deferred by a GitHub failure.

    See ``_PrProcessingStageHandler`` for the equivalent PR-side contract;
    this handler applies the same freshness and admission requirements to
    Issue evaluation.
    """

    def __init__(self, engine: "AutomationEngine", repo_name: str) -> None:
        self._engine = engine
        self._repo_name = repo_name

    def dispatch(self, obligation: PendingObligation) -> StageOutcome:
        _require_handler_repository(self._repo_name, obligation)
        return self._run(obligation)

    def recover(self, obligation: PendingObligation) -> StageOutcome:
        _require_handler_repository(self._repo_name, obligation)
        return self._run(obligation)

    def _run(self, obligation: PendingObligation) -> StageOutcome:
        engine = self._engine
        entity = obligation.identity.entity
        issue_number: Optional[int] = None
        if entity.startswith("issue:"):
            try:
                issue_number = int(entity.split(":", 1)[1])
            except ValueError:
                issue_number = None
        if issue_number is None:
            logger.warning("Malformed Issue pending-work identity {!r}; discarding obligation", entity)
            return StageOutcome(superseded=True)
        if engine._refill_admission_paused(self._repo_name, issue_number, "issue"):
            logger.info(
                "Issue pending-work evaluation remains unfinished behind refill fault repository={} issue={} stage={}",
                self._repo_name,
                issue_number,
                ISSUE_PROCESSING_STAGE,
            )
            return StageOutcome()
        if engine._future_issue_provider_read_wait(self._repo_name, issue_number) is not None:
            # Ordinary native invalidation custody already owns the next full
            # evaluation. Do not spend another authority read on this wake.
            return StageOutcome(completed_effects=obligation.unfinished_effects)
        try:
            fresh_issue = engine.github.get_issue_dispatch_snapshot_strict(self._repo_name, issue_number)
        except GitHubRequestError as exc:
            return StageOutcome(error=exc)
        except Exception as exc:
            logger.opt(exception=True).warning("Issue pending-work initial refresh failed repository={} issue={}", self._repo_name, issue_number)
            return StageOutcome(blocked_reason=PendingReason.EVALUATION_FAILED, blocked_error=str(exc))
        if not isinstance(fresh_issue, dict) or fresh_issue.get("number") != issue_number or "pull_request" in fresh_issue:
            # No longer an authoritative open Issue snapshot; nothing left for
            # this obligation to authorize.
            return StageOutcome(superseded=True)
        current_revision = _issue_content_revision(fresh_issue)
        if obligation.identity.revision and current_revision != obligation.identity.revision:
            return StageOutcome(superseded=True)
        candidate = Candidate(type="issue", data=fresh_issue, priority=0, issue_number=issue_number)
        try:
            result = engine._process_single_candidate(self._repo_name, candidate, origin="issue-pending-work-resumption")
        except GitHubRequestError as exc:
            return StageOutcome(error=exc)
        except Exception as exc:
            logger.opt(exception=True).warning("Issue pending-work evaluation failed repository={} issue={}", self._repo_name, issue_number)
            return StageOutcome(blocked_reason=PendingReason.EVALUATION_FAILED, blocked_error=str(exc))
        if result.dispatch_result is not None and result.dispatch_result.read_deferral is not None:
            engine._retain_issue_provider_read_wait(result, obligation.not_before)
            return StageOutcome(completed_effects=obligation.unfinished_effects)
        if result.target_outcome is ExplicitTargetOutcome.DEFERRED or result.error:
            if result.error:
                logger.warning(
                    "Issue pending-work evaluation remains unfinished repository={} issue={} stage={} reason={}",
                    self._repo_name,
                    issue_number,
                    ISSUE_PROCESSING_STAGE,
                    result.error,
                )
            if isinstance(result.failure, GitHubRequestError):
                if _reconciliation_admission_deferral(result.failure) is not None:
                    retained = get_pending_work_store(self._repo_name).get(obligation.identity)
                    if retained is not None and retained.reason is PendingReason.ADMISSION_DEFERRED and retained.not_before > obligation.not_before:
                        return StageOutcome()
                if result.failure.outcome.classification in {GitHubApiOutcome.PRIMARY_THROTTLED, GitHubApiOutcome.SECONDARY_THROTTLED, GitHubApiOutcome.THROTTLED}:
                    retained = get_pending_work_store(self._repo_name).get(obligation.identity)
                    if retained is not None and retained.reason in {PendingReason.THROTTLED, PendingReason.RETRIES_EXHAUSTED} and retained.throttle_attempts > obligation.throttle_attempts:
                        # Common admission already retained this received throttle.
                        # Keep its deadline/budget instead of spending the same
                        # response twice or overwriting it as evaluation_failed.
                        return StageOutcome()
                return StageOutcome(error=result.failure)
            if result.error:
                return StageOutcome(blocked_reason=PendingReason.EVALUATION_FAILED, blocked_error=result.error)
            return StageOutcome()
        return StageOutcome(completed_effects=obligation.unfinished_effects)


class _CodexRetryHandoffStageHandler:
    """Finish accepted Codex bookkeeping without re-entering Issue dispatch."""

    def __init__(self, reconciler: CodexRetryReconciler, repo_name: str) -> None:
        self._reconciler = reconciler
        self._repo_name = repo_name

    def dispatch(self, obligation: PendingObligation) -> StageOutcome:
        _require_handler_repository(self._repo_name, obligation)
        return self._run(obligation)

    def recover(self, obligation: PendingObligation) -> StageOutcome:
        _require_handler_repository(self._repo_name, obligation)
        return self._run(obligation)

    def _run(self, obligation: PendingObligation) -> StageOutcome:
        request_id = obligation.identity.revision
        outcome, reason = self._reconciler.reconcile(request_id)
        if outcome in {ExplicitTargetOutcome.SUCCESS, ExplicitTargetOutcome.SKIPPED}:
            return StageOutcome(completed_effects=obligation.unfinished_effects)
        logger.info("Codex retry handoff {} remains pending: {}", request_id, reason)
        # Keep the durable obligation waiting. PendingWorkScheduler interprets
        # an empty outcome as unfinished and schedules another normal turn.
        return StageOutcome()


class _ValidationPublicationStageHandler:
    """History-only adapter for callers inspecting retired publication stages."""

    def __init__(self, engine: "AutomationEngine", repo_name: str) -> None:
        self._repo_name = repo_name

    def dispatch(self, obligation: PendingObligation) -> StageOutcome:
        _require_handler_repository(self._repo_name, obligation)
        return StageOutcome(blocked_reason=PendingReason.EVALUATION_FAILED, blocked_error="Issue-body review publication is retired; submit work to its specification repository")

    recover = dispatch


class _DecompositionPublicationStageHandler(_ValidationPublicationStageHandler):
    """Historical decomposition publications have the same disposition."""


class EngineLifecycle(str, Enum):
    """Observable lifecycle of the long-running automation daemon."""

    RUNNING = "running"
    DRAINING = "draining"
    FAILED_AWAITING_DRAIN = "failed_awaiting_drain"
    STOPPED = "stopped"
    FORCED = "forced"


@dataclasses.dataclass(frozen=True)
class RefillFault:
    """An engine-lifetime admission barrier created by an unexpected refill fault."""

    repository: str
    target: Optional[int]
    phase: str
    exception_class: str
    disposition: str
    retry_not_before: Optional[float]


@dataclasses.dataclass
class _SpecificationProgression:
    """Coordination for one registered planning progression pass."""

    families: dict[str, asyncio.Lock] = dataclasses.field(default_factory=dict)


class AutomationEngine:
    """Main automation engine that orchestrates GitHub and LLM integration."""

    def __init__(
        self,
        github_client: GitHubClient,
        config: Optional[AutomationConfig] = None,
        *,
        specification_selection: "SpecificationSelection | None" = None,
    ) -> None:
        """Initialize automation engine."""
        self.github = github_client
        self.github_request_governor = GitHubRequestGovernor()
        # The boundary installs the waiting admission form: this controller runs
        # several workers against one origin, so its own pacing deferrals must
        # delay a request rather than fail it.
        configure_github_request_boundary(self.github_request_governor.admit_blocking, self.github_request_governor.observe)
        # Construction is deliberately non-serving. ``start_automation`` replaces
        # this with an immutable repository-bound scheduler before recovery.
        self.pending_work_scheduler: PendingWorkScheduler | None = None
        self._pending_work_repository_key: str | None = None
        self.merge_operation_scheduler = get_merge_operation_scheduler()
        self.config = config or AutomationConfig()
        self.cmd = CommandExecutor()
        self.queue = CandidateQueue()
        invalidation_path = Path(os.environ.get("AUTO_CODER_INVALIDATION_DB", "~/.auto-coder/entity-invalidations.sqlite3")).expanduser()
        self.invalidations = DurableInvalidationQueue(invalidation_path)
        adjudication_path = Path(os.environ.get(ADJUDICATION_DB_ENV, DEFAULT_ADJUDICATION_DB_PATH)).expanduser()
        self.review_adjudications = ReviewAdjudicationService(self.github, AdjudicationContextStore(adjudication_path))
        routing_path = Path(os.environ.get("AUTO_CODER_ISSUE_STAGE_ROUTING_DB", "~/.auto-coder/issue-stage-routing.sqlite3")).expanduser()
        self.issue_stage_routing = IssueStageRoutingStore(routing_path)
        self._issue_routing_locks_guard = threading.Lock()
        self._issue_routing_locks: dict[tuple[str, int], threading.RLock] = {}
        self._lane_context = threading.local()
        self.issue_admission_cache = IssueAdmissionCache()
        self.dependency_observations = DependencyObservationCache()
        self._invalidation_drain_lock = asyncio.Lock()
        self._invalidation_wake_event: Optional[asyncio.Event] = None
        self._refill_lock = asyncio.Lock()
        # Issue #2148: set by a reclamation due-check's on_capacity_freed
        # callback to request the capacity-refill loop treat the next tick
        # as a refill opportunity even if it hasn't independently observed
        # a store identity change yet.
        self._refill_wake_requested = False
        self._refill_faults: dict[tuple[str, Optional[int], str], RefillFault] = {}
        self._refill_faults_lock = threading.Lock()
        self.startup_reconciled = False
        self.startup_reconciliation_error: Optional[str] = None
        self.startup_failure_recovery_enabled = False
        self.startup_failure: StartupReconciliationFailure | None = None
        self._startup_reconciliation_event: Optional[asyncio.Event] = None
        self.active_workers: Dict[int, Optional[Candidate]] = {}
        self.open_target_observations = OpenTargetObservations()
        self.open_prs_snapshot: List[Dict[str, Any]] = []
        self.open_issues_snapshot: List[Dict[str, Any]] = []
        self._wake_up_event: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._pr_merged_or_closed: bool = False
        self.implementation_slots: Optional[ImplementationSlotRepository] = None
        # Guards check-then-act access to `self.implementation_slots` from
        # `_get_implementation_slots`/`get_implementation_slot_snapshot`, so
        # a read-only diagnostic observation racing a concurrent lifecycle
        # binding call can never rebind (or be rebound past) the winner
        # (REQ-006 of Issue #1993).
        self._implementation_slots_lock = threading.Lock()
        self._specification_validators: Dict[str, SpecificationValidationLifecycle] = {}
        self._decomposition_validators: Dict[str, DecompositionValidationLifecycle] = {}
        # One Lifecycle per repository for the process lifetime. Semantic
        # policy identity no longer depends on execution routing (Issue
        # #2081, REQ-001), so a backend/model/fallback configuration change
        # is not a reason to rebuild this cache; each `decide()` call reads
        # the currently configured route fresh for execution provenance only
        # (REQ-004, REQ-005). Tests and embedding callers may still inject a
        # lifecycle directly by assigning into these dicts.
        self._validator_cache_lock = threading.RLock()
        self.validation_scheduler = ValidationScheduler(self.config.validation_concurrency)
        # The Review lane runs on its own capacity boundary so occupied
        # implementation slots cannot consume Review worker capacity and
        # long-running reviews cannot occupy Implementation workers (REQ-009).
        self.review_scheduler = ValidationScheduler(self.config.validation_concurrency)
        self.adversarial_validation_scheduler = AdversarialValidationScheduler(self.config.adversarial_validation_concurrency)
        self._lifecycle = EngineLifecycle.RUNNING
        self._lifecycle_lock = threading.Lock()
        self.daemon_serving = False
        self.graceful_terminal_observer: Optional[Callable[[str], None]] = None
        self._dependency_family_locks: Dict[tuple[str, int], threading.RLock] = {}
        self._dependency_family_locks_guard = threading.Lock()
        self._shutdown_event: Optional[asyncio.Event] = None
        self._force_stop_event: Optional[asyncio.Event] = None
        self._critical_operations: Dict[asyncio.Task[Any], str] = {}
        self._critical_thread_finished: Dict[asyncio.Task[Any], threading.Event] = {}
        # One invocation-admission gate per daemon lifetime (Issue #2009):
        # finer-grained, per-LLM-call shutdown protection that runs alongside
        # the coarser worker/maintenance-level `_run_local_critical` wait
        # this class already owns. Retiring that broader wait in favor of
        # this gate is a separate follow-up (#2010); today this gate only
        # tracks invocations and never gates the daemon's own exit.
        self.invocation_gate = InvocationAdmissionGate()
        self.local_job_store: Optional[LocalJobStore] = None
        self._pr_local_job_runner: Optional[LocalJobRunner] = None
        self._issue_job_runtimes: Dict[str, IssueJobRuntime] = {}
        self._issue_runtime_composition: Optional[IssueRuntimeComposition] = None
        # Local workspace reclamation has its own provider-neutral cadence.
        # Claiming advances the deadline before store access so a broken store
        # cannot turn the producer into a cleanup retry hot loop.
        self._next_local_job_workspace_reclamation = time.monotonic() + LOCAL_JOB_WORKSPACE_RECLAMATION_INTERVAL_SECONDS
        self.planning_pr_observation_consumer: Optional[Callable[[PlanningPrObservation], bool]] = None
        self._planning_pr_role_consumers: Dict[str, PlanningPrRoleConsumer] = {}
        self._specification_selection = specification_selection

        # Note: Report directories are created per repository,
        # so we do not create one here (created in _save_report)

    @property
    def lifecycle(self) -> EngineLifecycle:
        """Return the current daemon lifecycle state safely across worker threads."""
        with self._lifecycle_lock:
            return self._lifecycle

    @property
    def is_draining(self) -> bool:
        return self.lifecycle is not EngineLifecycle.RUNNING

    def invocation_admission_snapshot(self) -> GateSnapshot:
        """Expose this daemon lifetime's per-invocation admission state for diagnostics."""
        return self.invocation_gate.snapshot()

    def request_graceful_shutdown(self, reason: str) -> bool:
        """Stop admission and request a drain. Return true for the first request."""
        with self._lifecycle_lock:
            if self._lifecycle not in {EngineLifecycle.RUNNING, EngineLifecycle.FAILED_AWAITING_DRAIN}:
                return False
            self._lifecycle = EngineLifecycle.DRAINING
            self.daemon_serving = False
        self.invocation_gate.close_admission(reason)
        logger.warning(f"Graceful shutdown requested by {reason}; entering draining state")
        # Issue #2010 REQ-007: report exactly what graceful draining actually
        # waits for -- each still-unsettled admitted LLM invocation's own
        # repository/target/stage/state -- rather than the coarser whole
        # worker/maintenance thread-ownership descriptions in
        # `_critical_operations`, which are interrupted (not awaited) and
        # must never be presented as paid critical work.
        unsettled = self.invocation_gate.unsettled_snapshot()
        if unsettled:
            descriptions = [f"{u.repository}#{u.target} stage={u.stage} state={u.state.value}" for u in unsettled]
            logger.warning(f"Waiting for {len(unsettled)} protected LLM invocation(s) to reach a durable checkpoint: {descriptions}")
        else:
            logger.warning("No protected LLM invocation is in flight; shutdown proceeds without waiting for one")
        local_operations = list(self._critical_operations.values())
        if local_operations:
            logger.info(f"Interrupting {len(local_operations)} unrelated local operation(s) without waiting for their natural completion: {local_operations}")
        if self._loop is not None and self._shutdown_event is not None:
            self._loop.call_soon_threadsafe(self._shutdown_event.set)
        if self._wake_up_event is not None and self._loop is not None:
            self._loop.call_soon_threadsafe(self._wake_up_event.set)
        return True

    def request_force_stop(self, reason: str) -> None:
        """Abandon the graceful wait after an explicit second interrupt."""
        with self._lifecycle_lock:
            self._lifecycle = EngineLifecycle.FORCED
        self.invocation_gate.force_stop(reason)
        logger.error(f"Forced shutdown requested by {reason}; local work may require restart recovery")
        if self._loop is not None and self._force_stop_event is not None:
            self._loop.call_soon_threadsafe(self._force_stop_event.set)

    async def _run_local_critical(self, description: str, function: Any, *args: Any, skip_unentered_on_drain: bool = False) -> Any:
        """Own synchronous work until its thread really returns, despite cancellation."""
        thread_finished = threading.Event()
        thread_submitted = False
        admitted = False
        abandoned = False

        def run_owned() -> tuple[bool, Any]:
            nonlocal admitted
            try:
                if skip_unentered_on_drain:
                    with self._lifecycle_lock:
                        if abandoned or self._lifecycle is not EngineLifecycle.RUNNING:
                            return True, False
                        admitted = True
                try:
                    return True, function(*args)
                except BaseException as exc:
                    return False, exc
            finally:
                thread_finished.set()

        async def submit_owned() -> tuple[bool, Any]:
            try:
                return await asyncio.to_thread(run_owned)
            except asyncio.CancelledError:
                raise
            except BaseException:
                # Function exceptions are returned by run_owned, so an error
                # here means the executor could not enter the owned call.
                thread_finished.set()
                raise

        async def run_in_thread() -> tuple[bool, Any]:
            nonlocal thread_submitted
            # Keep BaseException on the awaiting coroutine.  Letting a shielded
            # child task finish with KeyboardInterrupt/SystemExit makes asyncio
            # treat it as a loop-level termination before the caller can observe
            # and handle the exception.
            token = install_admission_check(lambda: not self.is_draining)
            gate_token = install_invocation_gate(self.invocation_gate)
            try:
                try:
                    # Shield the submitted work so cancellation cannot remove a
                    # queued executor call without its completion observation.
                    thread_submitted = True
                    return await asyncio.shield(submit_owned())
                except BaseException as exc:
                    return False, exc
            finally:
                reset_invocation_gate(gate_token)
                reset_admission_check(token)

        task = asyncio.create_task(run_in_thread(), name=f"local-critical:{description}")

        def observe_unsubmitted(done: asyncio.Task[Any]) -> None:
            if not thread_submitted:
                thread_finished.set()

        task.add_done_callback(observe_unsubmitted)
        self._critical_operations[task] = description
        self._critical_thread_finished[task] = thread_finished
        try:
            try:
                completed, value = await asyncio.shield(task)
            except asyncio.CancelledError:
                if skip_unentered_on_drain:
                    with self._lifecycle_lock:
                        if self._lifecycle is EngineLifecycle.DRAINING and not admitted:
                            abandoned = True
                    if abandoned:
                        # The queued callback can no longer enter business work.
                        # Unregister it before releasing the durable claim.
                        self._critical_operations.pop(task, None)
                        self._critical_thread_finished.pop(task, None)
                        task.cancel()
                        return False
                # asyncio cancellation cannot stop a running executor thread. Keep
                # ownership and its durable lifecycle until the real boundary.
                if self.lifecycle is not EngineLifecycle.FORCED:
                    completed, value = await asyncio.shield(task)
                    if not self.is_draining:
                        # Supervisor cancellation after a companion loop fails
                        # must stop this caller once its owned work finishes.
                        # Only an explicit graceful drain consumes cancellation
                        # so its callers can finalize the completed result.
                        raise
                else:
                    raise
            if completed:
                return value
            raise value
        finally:
            if task.done() and thread_finished.is_set():
                self._critical_operations.pop(task, None)
                self._critical_thread_finished.pop(task, None)

    async def _wait_for_protected_invocations(self) -> None:
        """Wait only for admitted LLM invocations to reach a durable checkpoint.

        Issue #2010 REQ-001/REQ-002/REQ-003: graceful draining's exit gate is
        narrowed to exactly the set this daemon's `invocation_gate` tracks --
        an individual token/quota-consuming inference/agent invocation
        admitted before closure, continuously protected through its
        checkpoint. It never re-widens to the coarser `_critical_operations`
        thread-ownership map (a whole worker/maintenance function), which is
        interrupted independently (see `shutdown_interrupt.py` and the
        cooperative `new_work_allowed()` checks already threaded through
        `issue_processor.py`/`pr_processor.py`/`validation_scheduler.py`) and
        must never delay process exit. A second interrupt (`force_stop`)
        abandons this wait immediately, reporting a forced -- not
        successfully graceful -- drain.
        """
        while True:
            snapshot = self.invocation_gate.snapshot()
            if snapshot.state is GateState.FORCED or not snapshot.unsettled:
                return
            logger.info("Draining protected LLM invocation(s): " + ", ".join(f"{u.repository}#{u.target} stage={u.stage} state={u.state.value}" for u in snapshot.unsettled))
            force_wait = asyncio.create_task(self._force_stop_event.wait()) if self._force_stop_event is not None else None
            poll_wait = asyncio.create_task(asyncio.sleep(0.05))
            waiters = {poll_wait} | ({force_wait} if force_wait is not None else set())
            done, pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if force_wait is not None and force_wait in done:
                return

    async def _wait_for_interrupted_local_work(self) -> None:
        """Reap the coarser thread-ownership wrapper's own bookkeeping.

        `_run_local_critical` shields its thread from asyncio cancellation so
        a caller never observes a claim/decision as released while the real
        executor thread is still running (REQ-004/REQ-005). Since Issue #2010
        REQ-003, that thread is no longer expected to run to its unrelated
        work's natural completion: `shutdown_interrupt.py`'s cooperative
        subprocess interruption and the `new_work_allowed()` checks already
        threaded through the business-logic call graph make it return
        promptly once admission has closed, so this wait -- unlike before
        Issue #2010 -- settles quickly instead of blocking on maintenance's
        own external response or timeout. It is not itself the daemon's
        exit gate for a *protected* invocation; `_wait_for_protected_invocations`
        already covers that.
        """
        while self._critical_operations:
            # A forced cancellation can leave the shielded thread task in the
            # map after its caller exits. Task completion alone is insufficient:
            # cancellation of the asyncio wrapper does not stop its thread.
            for task in tuple(self._critical_operations):
                finished = self._critical_thread_finished.get(task)
                if task.done() and finished is not None and finished.is_set():
                    self._critical_operations.pop(task, None)
                    self._critical_thread_finished.pop(task, None)
            if not self._critical_operations:
                return
            pending = {task for task in self._critical_operations if not task.done()}
            logger.info(f"Waiting for {len(self._critical_operations)} interrupted local operation(s) to finish returning: {list(self._critical_operations.values())}")
            force_wait = asyncio.create_task(self._force_stop_event.wait()) if self._force_stop_event is not None else None
            # A cancelled wrapper may already be done while its thread remains
            # live; poll the real completion signal without spinning on it.
            poll = asyncio.create_task(asyncio.sleep(0.05)) if len(pending) != len(self._critical_operations) else None
            waiters = pending | ({force_wait} if force_wait is not None else set()) | ({poll} if poll is not None else set())
            done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            if poll is not None and poll not in done:
                poll.cancel()
                await asyncio.gather(poll, return_exceptions=True)
            if force_wait is not None:
                if force_wait in done:
                    return
                force_wait.cancel()
                await asyncio.gather(force_wait, return_exceptions=True)
            await asyncio.sleep(0)

    def _claim_local_job_workspace_reclamation(self) -> bool:
        """Claim the hourly provider-neutral local workspace cleanup cycle."""
        now = time.monotonic()
        if now < self._next_local_job_workspace_reclamation:
            return False

        self._next_local_job_workspace_reclamation = now + LOCAL_JOB_WORKSPACE_RECLAMATION_INTERVAL_SECONDS
        return True

    def notify_pr_merged_or_closed(self) -> None:
        """Signal that a PR was merged or closed, interrupting any active wait in the producer loop."""
        logger.info("PR merged or closed event received; requesting early wake-up of producer loop")
        self._pr_merged_or_closed = True
        if self._wake_up_event is not None:
            if self._loop is not None and not self._loop.is_closed():
                try:
                    self._loop.call_soon_threadsafe(self._wake_up_event.set)
                except RuntimeError:
                    self._wake_up_event.set()
            else:
                self._wake_up_event.set()

    async def _sleep_or_wake(self, sleep_time: float) -> bool:
        """Sleep for sleep_time seconds, or cut short if a PR is merged/closed.

        Returns:
            True if woken up early (by PR merge/close), False if sleep completed normally.
        """
        if self._pr_merged_or_closed:
            self._pr_merged_or_closed = False
            if self._wake_up_event is not None:
                self._wake_up_event.clear()
            logger.info("PR merged/closed event was already queued; cutting short wait time and resuming immediately")
            return True

        if self._wake_up_event is None:
            self._wake_up_event = asyncio.Event()
        self._wake_up_event.clear()

        try:
            await asyncio.wait_for(self._wake_up_event.wait(), timeout=sleep_time)
            self._pr_merged_or_closed = False
            self._wake_up_event.clear()
            logger.info("Wait time cut short by PR merged/closed event; resuming main loop immediately")
            return True
        except asyncio.TimeoutError:
            return False

    def _check_if_pr_merged_or_closed(self, candidate: Candidate, result: CandidateProcessingResult) -> bool:
        """Check if the processing result indicates a PR was merged or closed."""
        for action in result.actions:
            action_lower = action.lower()
            if "successfully merged pr" in action_lower or "merged pr #" in action_lower or "was merged" in action_lower:
                return True
            if "closed pr #" in action_lower or "closed unfixable pr" in action_lower or "closing pr" in action_lower:
                return True
        return False

    def _get_specification_validator(self, repo_name: str) -> SpecificationValidationLifecycle:
        with self._validator_cache_lock:
            validator = self._specification_validators.get(repo_name)
            if validator is None:
                validator = SpecificationValidationLifecycle(repo_name, configured_provider_identity())
                self._specification_validators[repo_name] = validator
            return validator

    def _is_issue_specification_validation_enabled(self, repo_name: str, config: Optional[AutomationConfig] = None) -> bool:
        """Return whether individual Issue specification validation is enabled."""
        cfg = config or self.config
        if cfg is not None and getattr(cfg, "repo_name", None) == repo_name:
            return bool(getattr(cfg, "issue_specification_validation", True))
        if cfg is not None and not getattr(cfg, "issue_specification_validation", True):
            return False
        from .llm_backend_config import get_issue_specification_validation_from_config

        return get_issue_specification_validation_from_config(repo_name=repo_name)

    def _is_issue_decomposition_validation_enabled(self, repo_name: str, config: Optional[AutomationConfig] = None) -> bool:
        """Return whether parent/child decomposition validation is enabled."""
        cfg = config or self.config
        if cfg is not None and getattr(cfg, "repo_name", None) == repo_name:
            return bool(getattr(cfg, "issue_decomposition_validation", True))
        if cfg is not None and not getattr(cfg, "issue_decomposition_validation", True):
            return False
        from .llm_backend_config import get_issue_decomposition_validation_from_config

        return get_issue_decomposition_validation_from_config(repo_name=repo_name)

    def _is_pr_adversarial_validation_enabled(self, repo_name: str, config: Optional[AutomationConfig] = None) -> bool:
        """Return whether PR adversarial validation is enabled."""
        cfg = config or self.config
        if cfg is not None and getattr(cfg, "repo_name", None) == repo_name:
            return bool(getattr(cfg, "pr_adversarial_validation", True)) and bool(getattr(cfg, "ENABLE_ADVERSARIAL_VALIDATION", True))
        if cfg is not None and (not getattr(cfg, "pr_adversarial_validation", True) or not getattr(cfg, "ENABLE_ADVERSARIAL_VALIDATION", True)):
            return False
        from .llm_backend_config import get_pr_adversarial_validation_from_config

        return get_pr_adversarial_validation_from_config(repo_name=repo_name)

    def _is_pr_review_thread_gate_enabled(self, repo_name: str, config: Optional[AutomationConfig] = None) -> bool:
        """Return whether PR review thread gate is enabled."""
        cfg = config or self.config
        if cfg is not None and getattr(cfg, "repo_name", None) == repo_name:
            return bool(getattr(cfg, "pr_review_thread_gate", True))
        if cfg is not None and not getattr(cfg, "pr_review_thread_gate", True):
            return False
        from .llm_backend_config import get_pr_review_thread_gate_from_config

        return get_pr_review_thread_gate_from_config(repo_name=repo_name)

    def _is_automatic_test_fix_enabled(self, repo_name: str, config: Optional[AutomationConfig] = None) -> bool:
        """Return whether automatic test fix is enabled."""
        cfg = config or self.config
        if cfg is not None and getattr(cfg, "repo_name", None) == repo_name:
            return bool(getattr(cfg, "automatic_test_fix", True))
        if cfg is not None and not getattr(cfg, "automatic_test_fix", True):
            return False
        from .llm_backend_config import get_automatic_test_fix_from_config

        return get_automatic_test_fix_from_config(repo_name=repo_name)

    def _get_decomposition_validator(self, repo_name: str) -> DecompositionValidationLifecycle:
        with self._validator_cache_lock:
            validator = self._decomposition_validators.get(repo_name)
            if validator is None:
                validator = DecompositionValidationLifecycle(repo_name, configured_provider_identity())
                self._decomposition_validators[repo_name] = validator
            return validator

    def _fetch_authoritative_decomposition_set(self, repo_name: str, parent_number: int) -> Optional[tuple[Dict[str, Any], List[Dict[str, Any]]]]:
        """Reconcile every member, then fetch one stable native direct-child set."""
        if isinstance(self.github, GitHubClient):
            self._reconcile_declared_family(repo_name, parent_number)
        parent = self.github.get_issue_dispatch_snapshot_strict(repo_name, parent_number)
        if not isinstance(parent, dict) or parent.get("number") != parent_number or "pull_request" in parent:
            return None
        if not isinstance(self.github, GitHubClient):
            members = self._native_direct_children(repo_name, parent_number)
            if members is None:
                members = []
            if not isinstance(members, list):
                return None
            authoritative_children = []
            for member in members:
                number = member.get("number") if isinstance(member, dict) else None
                if not isinstance(number, int) or isinstance(number, bool):
                    return None
                child = self.github.get_issue_dispatch_snapshot_strict(repo_name, number)
                if not isinstance(child, dict) or child.get("number") != number or "pull_request" in child:
                    return None
                authoritative_children.append(child)
            return parent, authoritative_children
        parent = self._reconcile_parent_issue(repo_name, parent_number, parent)
        members = self.github.get_direct_sub_issues_strict(repo_name, parent_number)
        if not isinstance(members, list):
            return None
        confirmed_numbers: set[int] = set()
        for member in members:
            number = member.get("number") if isinstance(member, dict) else None
            if not isinstance(number, int) or isinstance(number, bool) or number in confirmed_numbers:
                return None
            confirmed_numbers.add(number)
        authoritative_children = []
        for number in sorted(confirmed_numbers):
            child = self.github.get_issue_dispatch_snapshot_strict(repo_name, number)
            if not isinstance(child, dict) or child.get("number") != number or "pull_request" in child:
                return None
            child = self._reconcile_parent_issue(repo_name, number, child)
            native_parent = self.github.get_parent_issue_details_strict(repo_name, number)
            if not isinstance(child, dict) or child.get("number") != number or not isinstance(native_parent, dict) or native_parent.get("number") != parent_number:
                raise ParentOperationalError(f"native parent for child #{number} is not #{parent_number}")
            authoritative_children.append(child)
        self._require_shallow_hierarchy(repo_name, parent_number, parent, authoritative_children)
        return parent, authoritative_children

    def _reconcile_declared_family(self, repo_name: str, parent_number: int) -> None:
        """Discover declarations, then validate related HTTP snapshots.

        The list is only a discovery hint. Unrelated Issues are never individually
        refreshed here; native members and cached declarations for this parent
        use strict readers with HTTP freshness before validation or dispatch.
        Body-only additions absent from the list are discovered after its refresh.
        """
        enumerator = getattr(self.github, "get_open_issue_declarations", None)
        if not callable(enumerator):
            raise ParentOperationalError("cached open-Issue discovery is unavailable")

        logger.info("Discovering family declarations for Issue #{} from cache-aware Issue bodies", parent_number)
        previous: Optional[dict[int, str]] = None
        for _attempt in range(5):
            try:
                open_entities = enumerator(repo_name)
                if not isinstance(open_entities, list):
                    raise ParentOperationalError("cached open-Issue discovery was malformed")
                discovered: dict[int, tuple[Dict[str, Any], str]] = {}
                seen: set[int] = set()
                for entity in open_entities:
                    if not isinstance(entity, dict):
                        raise ParentOperationalError("cached open-Issue discovery was malformed")
                    hint = parse_parent_declaration(entity.get("body"))
                    if hint.status is not ParentDeclarationStatus.SUPPORTED or hint.parent_number != parent_number:
                        continue
                    number = entity.get("number")
                    if not isinstance(number, int) or isinstance(number, bool) or number in seen:
                        raise ParentOperationalError("cached family discovery contained an invalid or duplicate Issue")
                    seen.add(number)
                    snapshot = self.github.get_issue_dispatch_snapshot_strict(repo_name, number)
                    if not isinstance(snapshot, dict) or snapshot.get("number") != number or "pull_request" in snapshot:
                        raise ParentOperationalError(f"authoritative open Issue #{number} could not be confirmed")
                    if not self._is_open_issue(snapshot):
                        continue
                    declaration = parse_parent_declaration(snapshot.get("body"))
                    if declaration.status is ParentDeclarationStatus.SUPPORTED and declaration.parent_number == parent_number:
                        discovered[number] = (snapshot, str(snapshot.get("body") or ""))

                native = self.github.get_direct_sub_issues_strict(repo_name, parent_number)
                if not isinstance(native, list):
                    raise ParentOperationalError(f"cannot establish direct-child membership for Issue #{parent_number}")
                for member in native:
                    number = member.get("number") if isinstance(member, dict) else None
                    if not isinstance(number, int) or isinstance(number, bool):
                        raise ParentOperationalError(f"direct-child membership for Issue #{parent_number} was malformed")
                    snapshot = self.github.get_issue_dispatch_snapshot_strict(repo_name, number)
                    declaration = parse_parent_declaration(snapshot.get("body"))
                    if declaration.status is ParentDeclarationStatus.INVALID:
                        raise ParentSpecificationError(f"Issue #{number}: {declaration.reason or 'invalid Parent-Issue declaration'}")
                    if declaration.status is ParentDeclarationStatus.SUPPORTED and declaration.parent_number != parent_number:
                        raise ParentSpecificationError(f"Parent-Issue declaration #{declaration.parent_number} conflicts with native parent #{parent_number}")

                for number, (snapshot, _body) in sorted(discovered.items()):
                    self._reconcile_parent_issue(repo_name, number, snapshot)
                generation = {number: body for number, (_snapshot, body) in discovered.items()}
                if previous == generation:
                    _record_issue_stage_result(
                        parent_number,
                        "issue.family-discovery",
                        f"issue#{parent_number} family discovery",
                        Outcome.COMPLETED,
                        {"discovery_source": "cached-open-issue-list", "discovery_payload": "issue-bodies", "relationship_reads": "http-cache-freshness", "live_scope": "related-declarations-and-native-children", "declared_issue_numbers": sorted(discovered), "authorizes_execution": False},
                    )
                    return
                previous = generation
            except (ParentSpecificationError, ParentOperationalError):
                raise
            except Exception as exc:
                raise ParentOperationalError(f"declaration-aware family discovery failed: {exc}") from exc
        raise ParentOperationalError("declared family did not stabilize during authoritative discovery")

    def _require_shallow_hierarchy(
        self,
        repo_name: str,
        parent_number: int,
        parent: Dict[str, Any],
        children: List[Dict[str, Any]],
    ) -> None:
        """Reject a graph member that is both a child and a parent.

        GitHub supports deeper sub-issue trees, but Auto-Coder's decomposition
        contract deliberately has exactly one relationship level.  These reads
        are strict so unavailable evidence cannot silently flatten a real tree.
        """
        parent_reader = getattr(self.github, "get_parent_issue_details_strict", None)
        child_reader = getattr(self.github, "get_direct_sub_issues_strict", None)
        if not callable(parent_reader) or not callable(child_reader):
            raise ParentOperationalError("authoritative shallow-hierarchy readers are unavailable")
        ancestor = parent_reader(repo_name, parent_number)
        if ancestor is not None:
            raise ParentSpecificationError(f"Issue #{parent_number} is both a child and a parent; nested hierarchies are unsupported")
        for child in children:
            number = child.get("number")
            descendants = child_reader(repo_name, int(cast(int, number)))
            if not isinstance(descendants, list):
                raise ParentOperationalError(f"cannot establish direct-child membership for Issue #{number}")
            if descendants:
                raise ParentSpecificationError(f"Issue #{number} is both a child and a parent; nested hierarchies are unsupported")

    def _complete_container_parent(
        self,
        repo_name: str,
        parent_number: int,
        decomposition_decision: DecompositionDecision,
        child_decisions: dict[int, ValidationDecision],
    ) -> tuple[bool, str]:
        """Close an exactly validated, fully completed parent specification set."""

        def record(completed: bool, reason: str) -> tuple[bool, str]:
            _record_issue_stage_result(
                parent_number,
                "issue.container-parent-completion",
                f"issue#{parent_number} container-parent completion",
                Outcome.COMPLETED if completed else Outcome.DEFERRED,
                {"parent_number": parent_number, "reason": reason},
            )
            return completed, reason

        try:
            from .managed_family import ManagedFamilyStore
            from .managed_family_admission import complete_managed_family

            if ManagedFamilyStore().by_root(repo_name, parent_number) is not None:
                return record(*complete_managed_family(self.github, repo_name, parent_number))
            current = self._fetch_authoritative_decomposition_set(repo_name, parent_number)
            if current is None:
                return record(False, "authoritative parent/direct-child state is unavailable")
            parent, children = current
            if not self._is_open_issue(parent) or not is_implementation_ready(parent):
                return record(False, "parent is no longer open and submitted")
            decomposition = self._get_decomposition_validator(repo_name)
            if decomposition_decision.verdict != "READY" or decomposition.identity(parent, children) != decomposition_decision.identity:
                return record(False, "decomposition validation identity is stale or is not READY")
            from .managed_work_settlement import ManagedWorkSettlementService

            settlements = ManagedWorkSettlementService(self.github)
            family = [settlements.read(repo_name, int(child["number"])) for child in children]
            if any(child.managed for child in family):
                for child_result in family:
                    if not child_result.verified_product_delivery or not child_result.cleanup_settled:
                        return record(False, f"Child #{child_result.issue_number} awaits verified product delivery and specification cleanup")
            individual = self._get_specification_validator(repo_name)
            for child in children:
                number = child.get("number")
                if not isinstance(number, int) or child.get("state") != "closed":
                    return record(False, "a direct child is no longer closed")
                decision = child_decisions.get(number)
                relationship = self._child_review_context(parent, children, number)
                identity = individual.identity(number, str(child.get("title") or ""), str(child.get("body") or ""), relationship)
                if decision is None or decision.verdict != "READY" or decision.identity != identity:
                    return record(False, f"individual validation for child #{number} is stale or is not READY")
            self.github.close_issue(repo_name, parent_number)
            closed = self.github.get_issue_dispatch_snapshot_strict(repo_name, parent_number)
            if not isinstance(closed, dict) or closed.get("state") != "closed":
                return record(False, "GitHub did not confirm parent closure")
            return record(True, "Completed - closed container parent after all direct children completed")
        except Exception as exc:
            return record(False, f"authoritative parent completion failed: {exc}")

    def _native_direct_children(self, repo_name: str, issue_number: int) -> Optional[List[Dict[str, Any]]]:
        """Read native direct children, tolerating legacy adapters without hierarchy surface.

        Small legacy adapters represent only standalone Issues and expose no
        native hierarchy readers; lane callers treat an absent surface as an
        empty membership rather than failing admission refresh. Transport
        errors still propagate so retry and deferral keep working.
        """
        reader = getattr(self.github, "get_direct_sub_issues_strict", None)
        if not callable(reader):
            return None
        members = reader(repo_name, issue_number)
        return list(members) if isinstance(members, list) else []

    def _get_authoritative_parent_number(self, repo_name: str, issue_number: int, snapshot: Dict[str, Any]) -> Optional[int]:
        """Resolve the current native parent without trusting collected hints."""
        parent_number = snapshot.get("parent_issue_number")
        if not isinstance(parent_number, int):
            parent_number = parse_parent_issue_url_number(snapshot.get("parent_issue_url"))
        if isinstance(parent_number, int):
            return parent_number
        parent_reader = getattr(self.github, "get_parent_issue_details_strict", None)
        parent = parent_reader(repo_name, issue_number) if callable(parent_reader) else None
        number = parent.get("number") if isinstance(parent, dict) else None
        return number if isinstance(number, int) and not isinstance(number, bool) else None

    def _get_authoritative_parent_or_defer(
        self,
        repo_name: str,
        issue_number: int,
        snapshot: Dict[str, Any],
        result: CandidateProcessingResult,
    ) -> tuple[Optional[int], Optional[CandidateProcessingResult]]:
        """Resolve a live parent, durably retaining a typed admission refusal.

        Native-parent discovery occurs more than once during common Issue
        admission, including after the per-Issue generation lock is acquired.
        Keep this narrow boundary shared so every lookup preserves supported
        admission, transport, and received read-throttle evidence while other
        failures retain their normal error behavior.
        """
        try:
            return self._get_authoritative_parent_number(repo_name, issue_number, snapshot), None
        except Exception as exc:
            deferred = self._defer_wrapped_reconciliation(repo_name, issue_number, snapshot, exc, result)
            if deferred is not None:
                return None, deferred
            raise

    def _defer_initial_issue_stabilization(self, repo_name: str, snapshot: Dict[str, Any]) -> bool:
        """Persist creation-anchored reevaluation and report whether it is deferred."""
        created_at = snapshot.get("created_at")
        number = snapshot.get("number")
        if not isinstance(created_at, str) or not isinstance(number, int):
            return False
        deadline = issue_stabilization_deadline(created_at)
        if deadline is None or deadline <= time.time():
            _record_issue_stage_result(number, "issue.creation-stabilization", f"issue#{number} creation stabilization", Outcome.COMPLETED, {"issue_number": number})
            return False
        self.invalidations.invalidate(EntityIdentity(repo_name, "issue", number), not_before=deadline)
        _record_issue_stage_result(number, "issue.creation-stabilization", f"issue#{number} creation stabilization", Outcome.DEFERRED, {"issue_number": number, "deadline": deadline})
        return True

    def _reconcile_parent_issue(self, repo_name: str, issue_number: int, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """Reconcile metadata and return only a snapshot bearing that declaration."""
        current = snapshot
        for _attempt in range(5):
            declaration = parse_parent_declaration(current.get("body"))
            try:
                native = self.github.get_parent_issue_details_strict(repo_name, issue_number)
            except Exception as exc:
                raise ParentOperationalError(f"cannot read native parent: {exc}") from exc
            native_number = native.get("number") if isinstance(native, dict) else None

            if declaration.status is ParentDeclarationStatus.INVALID:
                raise ParentSpecificationError(declaration.reason or "invalid Parent-Issue declaration")
            if declaration.status is ParentDeclarationStatus.ABSENT:
                return current
            if declaration.status is ParentDeclarationStatus.SUPPORTED:
                declared = declaration.parent_number
                assert declared is not None
                if declared == issue_number:
                    raise ParentSpecificationError("an Issue cannot declare itself as its parent")
                if isinstance(native_number, int) and native_number != declared:
                    raise ParentSpecificationError(f"Parent-Issue declaration #{declared} conflicts with native parent #{native_number}")
                if native_number == declared:
                    return current
                if native_number is None:
                    try:
                        target = self.github.get_issue_dispatch_snapshot_strict(repo_name, declared)
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code == 404:
                            raise ParentSpecificationError(f"declared parent #{declared} does not exist") from exc
                        raise ParentOperationalError(f"cannot resolve declared parent #{declared}: {exc}") from exc
                    except Exception as exc:
                        raise ParentOperationalError(f"cannot resolve declared parent #{declared}: {exc}") from exc
                    if not isinstance(target, dict) or target.get("number") != declared or "pull_request" in target:
                        raise ParentSpecificationError(f"declared parent #{declared} is not an Issue in {repo_name}")
                    if not self._is_open_issue(target):
                        raise ParentSpecificationError(f"declared parent #{declared} is closed")
                    try:
                        target_parent = self.github.get_parent_issue_details_strict(repo_name, declared)
                        child_members = self.github.get_direct_sub_issues_strict(repo_name, issue_number)
                    except Exception as exc:
                        raise ParentOperationalError(f"cannot validate shallow Parent-Issue relationship: {exc}") from exc
                    if target_parent is not None:
                        raise ParentSpecificationError(f"declared parent #{declared} is already a child; nested hierarchies are unsupported")
                    if not isinstance(child_members, list):
                        raise ParentOperationalError(f"cannot establish direct-child membership for Issue #{issue_number}")
                    if child_members:
                        raise ParentSpecificationError(f"Issue #{issue_number} is already a parent and cannot become a child")
                    child_id = current.get("id")
                    if not isinstance(child_id, int) or isinstance(child_id, bool):
                        raise ParentOperationalError("authoritative child snapshot omitted its database ID")
                    try:
                        self.github.add_sub_issue_strict(repo_name, declared, issue_number, child_id)
                    except InvalidSubIssueRelationshipError as exc:
                        raise ParentSpecificationError(str(exc)) from exc
                    except Exception as exc:
                        raise ParentOperationalError(f"cannot materialize Parent-Issue relationship: {exc}") from exc

            try:
                refreshed = self.github.get_issue_dispatch_snapshot_strict(repo_name, issue_number)
                refreshed_parent = self.github.get_parent_issue_details_strict(repo_name, issue_number)
            except Exception as exc:
                raise ParentOperationalError(f"cannot re-fetch reconciled relationship: {exc}") from exc
            if not isinstance(refreshed, dict) or refreshed.get("number") != issue_number or "pull_request" in refreshed:
                raise ParentOperationalError("GitHub returned an ambiguous reconciled Issue snapshot")
            refreshed_number = refreshed_parent.get("number") if isinstance(refreshed_parent, dict) else None
            if declaration.status is ParentDeclarationStatus.SUPPORTED and refreshed_number != declaration.parent_number:
                raise ParentOperationalError("GitHub did not confirm the materialized Parent-Issue relationship")
            if parse_parent_declaration(refreshed.get("body")) == declaration:
                return refreshed
            current = refreshed
        raise ParentOperationalError("Parent-Issue declaration did not stabilize during reconciliation")

    def _reconcile_validation_snapshot(self, repo_name: str, issue_number: int, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """Reconcile declarations on an authoritative validation input."""
        if isinstance(self.github, GitHubClient) and parse_parent_declaration(snapshot.get("body")).status is not ParentDeclarationStatus.ABSENT:
            return self._reconcile_parent_issue(repo_name, issue_number, snapshot)
        return snapshot

    def _dependency_family_lock(self, repo_name: str, parent_number: int) -> threading.RLock:
        with self._dependency_family_locks_guard:
            return self._dependency_family_locks.setdefault((repo_name, parent_number), threading.RLock())

    def _reject_sibling_dependency(self, repo_name: str, issue_number: int, parent_number: int, body: str, reason: str) -> None:
        """Finish every still-current rejection effect independently."""
        digest = hashlib.sha256(f"{issue_author_text(body)}\0{parent_number}\0{reason}".encode()).hexdigest()
        marker = f"<!-- {INVALID_DEPENDENCY_MARKER_PREFIX}:{digest} -->"
        failures: list[str] = []
        try:
            current = self.github.get_issue_dispatch_snapshot_strict(repo_name, issue_number)
            native_parent = self.github.get_parent_issue_details_strict(repo_name, issue_number)
            if current.get("body") != body or not isinstance(native_parent, dict) or native_parent.get("number") != parent_number:
                return
            comments = self.github.get_issue_comments_strict(repo_name, issue_number)
            if not any(marker in str(comment.get("body") or "") for comment in comments if isinstance(comment, dict)):
                self.github.add_comment_to_issue(
                    repo_name,
                    issue_number,
                    f"{marker}\n## Auto-Coder sibling dependency validation\n\n"
                    f"Implementation submission is withdrawn because `{reason}`. `Blocked-By` may name only distinct Issues "
                    f"whose authoritative direct parent is #{parent_number}; use comma-separated local references such as `Blocked-By: #123, #456`. "
                    f"The readiness submission on Issue #{issue_number} and its authoritative parent #{parent_number} is being withdrawn.",
                )
        except Exception as exc:
            failures.append(f"diagnostic: {exc}")
        for target in (issue_number, parent_number):
            try:
                current = self.github.get_issue_dispatch_snapshot_strict(repo_name, issue_number)
                native_parent = self.github.get_parent_issue_details_strict(repo_name, issue_number)
                if current.get("body") != body or not isinstance(native_parent, dict) or native_parent.get("number") != parent_number:
                    return
                target_snapshot = current if target == issue_number else self.github.get_issue_dispatch_snapshot_strict(repo_name, target)
                if is_implementation_ready(target_snapshot):
                    self.github.remove_labels(repo_name, target, [IMPLEMENTATION_READY_LABEL])
            except Exception as exc:
                failures.append(f"label #{target}: {exc}")
        if failures:
            raise ParentOperationalError("dependency rejection effects remain incomplete: " + "; ".join(failures))

    def _reconcile_sibling_dependencies(self, repo_name: str, issue_number: int, snapshot: Dict[str, Any]) -> DependencySatisfaction:
        """Materialize and gate a complete sibling dependency family from live REST evidence."""
        from .managed_family_admission import registered_issue_gate

        admission = registered_issue_gate(self.github, repo_name, issue_number, check_open=True, check_dependencies=True)
        if admission is not None:
            if admission.eligible:
                return DependencySatisfaction.SATISFIED
            if admission.status == "blocked":
                return DependencySatisfaction.INVALID
            return DependencySatisfaction.UNAVAILABLE if admission.status == "deferred" else DependencySatisfaction.WAITING
        parent_decl = parse_parent_declaration(snapshot.get("body"))
        if parent_decl.status is ParentDeclarationStatus.SUPPORTED:
            snapshot = self._reconcile_parent_issue(repo_name, issue_number, snapshot)
        parent_decl = parse_parent_declaration(snapshot.get("body"))
        native_parent = self.github.get_parent_issue_details_strict(repo_name, issue_number)
        parent_number = native_parent.get("number") if isinstance(native_parent, dict) else None
        standalone = native_parent is None and parent_decl.status is ParentDeclarationStatus.ABSENT
        declaration = parse_blocked_by_declaration(snapshot.get("body"), parent_decl.status, standalone=standalone)
        if standalone and declaration.status is BlockedByDeclarationStatus.SUPPORTED and declaration.dependencies == frozenset():
            return DependencySatisfaction.SATISFIED
        if declaration.status is BlockedByDeclarationStatus.INVALID and isinstance(parent_number, int):
            self._reject_sibling_dependency(repo_name, issue_number, parent_number, str(snapshot.get("body") or ""), declaration.reason or "invalid Blocked-By declaration")
            return DependencySatisfaction.INVALID
        if declaration.status is BlockedByDeclarationStatus.ABSENT and not isinstance(parent_number, int):
            return DependencySatisfaction.SATISFIED
        if not isinstance(parent_number, int):
            raise ParentOperationalError("dependency parent relationship is not yet materialized")

        with self._dependency_family_lock(repo_name, parent_number):
            # Materialize supported parent declarations before sibling membership is judged.
            current = snapshot
            declaration = parse_blocked_by_declaration(current.get("body"), parse_parent_declaration(current.get("body")).status)
            desired_refs = set(declaration.dependencies or ()) if declaration.status is BlockedByDeclarationStatus.SUPPORTED else set()
            for number in sorted(desired_refs):
                target = self.github.get_issue_dispatch_snapshot_strict(repo_name, number)
                target_parent_decl = parse_parent_declaration(target.get("body"))
                if target_parent_decl.status is ParentDeclarationStatus.SUPPORTED:
                    self._reconcile_parent_issue(repo_name, number, target)

            parent_snapshot = self.github.get_issue_dispatch_snapshot_strict(repo_name, parent_number)
            members = self.github.get_direct_sub_issues_strict(repo_name, parent_number)
            member_numbers = {int(member["number"]) for member in members}
            children = []
            for number in sorted(member_numbers):
                child = self.github.get_issue_dispatch_snapshot_strict(repo_name, number)
                child_parent_decl = parse_parent_declaration(child.get("body"))
                if child_parent_decl.status is ParentDeclarationStatus.SUPPORTED:
                    child = self._reconcile_parent_issue(repo_name, number, child)
                children.append(child)
            confirmed_members = self.github.get_direct_sub_issues_strict(repo_name, parent_number)
            if {int(member["number"]) for member in confirmed_members} != member_numbers:
                raise ParentOperationalError("authoritative dependency family changed during observation")
            if parent_snapshot.get("number") != parent_number:
                raise ParentOperationalError("authoritative dependency parent is unavailable")
            evidence: dict[int, IssueEvidence] = {}
            referenced: set[int] = set()
            native_by_child: dict[int, frozenset[int]] = {}
            snapshots = {int(child["number"]): child for child in children}
            for number, child in snapshots.items():
                native_items = self.github.get_blocked_by_strict(repo_name, number)
                native = frozenset(int(item["number"]) for item in native_items)
                native_by_child[number] = native
                child_decl = parse_blocked_by_declaration(child.get("body"), parse_parent_declaration(child.get("body")).status)
                referenced.update(native)
                referenced.update(child_decl.dependencies or ())
                evidence[number] = IssueEvidence(number, repo_name, IssueType.ISSUE, IssueState.CLOSED if child.get("state") == "closed" else IssueState.OPEN, parent_number, str(child.get("body") or ""), native)
            for number in referenced - set(evidence):
                try:
                    target = self.github.get_issue_dispatch_snapshot_strict(repo_name, number)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        evidence[number] = IssueEvidence(number, repo_name, IssueType.ISSUE, IssueState.UNAVAILABLE, None, "", frozenset(), True)
                        continue
                    raise
                target_parent = self.github.get_parent_issue_details_strict(repo_name, number)
                evidence[number] = IssueEvidence(
                    number,
                    repo_name,
                    IssueType.PULL_REQUEST if "pull_request" in target else IssueType.ISSUE,
                    IssueState.CLOSED if target.get("state") == "closed" else IssueState.OPEN,
                    target_parent.get("number") if isinstance(target_parent, dict) else None,
                    str(target.get("body") or ""),
                    frozenset(),
                )

            graph = evaluate_family_graph(evidence, parent_number, repo_name)
            invalid = [(number, result) for number, result in graph.results.items() if result.is_valid_graph is GraphValidity.INVALID]
            if invalid:
                for number, result in invalid:
                    child = snapshots[number]
                    self._reject_sibling_dependency(repo_name, number, parent_number, str(child.get("body") or ""), result.reason or "invalid desired dependency graph")
                return DependencySatisfaction.INVALID
            if any(result.is_valid_graph is GraphValidity.UNRESOLVED for result in graph.results.values()):
                raise ParentOperationalError("desired sibling dependency graph is unresolved")

            # No graph mutation starts until every family declaration has passed.
            for number, result in graph.results.items():
                if result.declaration_status is not BlockedByDeclarationStatus.SUPPORTED:
                    continue
                desired = set(result.desired_dependencies or ())
                actual = set(native_by_child[number])
                for dependency_number in sorted(actual - desired):
                    declaring = self.github.get_issue_dispatch_snapshot_strict(repo_name, number)
                    declaring_parent = self.github.get_parent_issue_details_strict(repo_name, number)
                    if declaring.get("body") != snapshots[number].get("body") or not isinstance(declaring_parent, dict) or declaring_parent.get("number") != parent_number:
                        raise ParentOperationalError("dependency declaration or family membership changed before mutation")
                    dependency = self.github.get_issue_dispatch_snapshot_strict(repo_name, dependency_number)
                    self.github.mutate_blocked_by_strict(repo_name, number, int(dependency["id"]), add=False)
                for dependency_number in sorted(desired - actual):
                    declaring = self.github.get_issue_dispatch_snapshot_strict(repo_name, number)
                    declaring_parent = self.github.get_parent_issue_details_strict(repo_name, number)
                    if declaring.get("body") != snapshots[number].get("body") or not isinstance(declaring_parent, dict) or declaring_parent.get("number") != parent_number:
                        raise ParentOperationalError("dependency declaration or family membership changed before mutation")
                    dependency = self.github.get_issue_dispatch_snapshot_strict(repo_name, dependency_number)
                    self.github.mutate_blocked_by_strict(repo_name, number, int(dependency["id"]), add=True)

            # A complete family readback (including reverse edges) fences lost responses and stale writes.
            for number, result in graph.results.items():
                incoming = self.github.get_blocked_by_strict(repo_name, number)
                self.github.get_blocking_strict(repo_name, number)
                expected = set(result.desired_dependencies or ())
                if {int(item["number"]) for item in incoming} != expected:
                    raise ParentOperationalError("native dependency graph did not confirm desired equality")
                latest = self.github.get_issue_dispatch_snapshot_strict(repo_name, number)
                if latest.get("body") != snapshots[number].get("body"):
                    raise ParentOperationalError("dependency declaration changed during reconciliation")
            return graph.results.get(issue_number, next(iter(graph.results.values()))).satisfaction

    def _preflight_explicit_issue_relationships(self, repo_name: str, issue_number: int, *, refresh_all: bool = False) -> Dict[str, Any]:
        """Read explicit Issue intent without synchronizing declarations into GitHub."""
        return self.github.get_issue_dispatch_snapshot_strict(repo_name, issue_number)

    @staticmethod
    def _traced_validation_job(
        repo_name: str,
        item_number: int,
        stage_id: str,
        label: str,
        facts: Optional[Dict[str, Any]],
        fn: Any,
    ) -> Any:
        """Run a validation-scheduler operation inside its own fresh execution scope.

        ``ValidationScheduler.submit`` copies the submitting thread's
        contextvars into the worker-pool thread that runs ``fn``, which
        would otherwise make this asynchronous job's diagnostic evidence
        appear to belong to whichever worker most recently opened a scope
        for the parent Issue. Opening a fresh ``ExecutionScope`` here, before
        calling ``fn``, gives the job its own execution identity (REQ-002)
        instead of borrowing the caller's.

        A diagnostic-recorder failure (opening the scope or recording the
        result) is caught and logged rather than allowed to prevent ``fn``
        from running or to change the decision it returns (REQ-008).

        This is also the single shared choke point for durable review-audit
        recording (Issue #1984): every standalone, forced/explicit,
        retained-owner-reevaluation, parent/child-scheduling, and
        pending-work-resumption path funnels its ``decide()`` call through
        here (see ``_submit_individual_validation``, ``_schedule_parent_validations``,
        and ``IssueReviewService``'s injected ``trace_job``), so wrapping
        ``fn`` with ``issue_review_audit.run_traced_review`` here — instead
        of inside the lifecycles themselves — covers every caller with one
        implementation. That wrapping is itself best-effort and
        non-authorizing (REQ-007): it never changes ``fn``'s return value or
        raised exception.
        """
        collector = get_trace_collector()

        def run_audited() -> Any:
            return issue_review_audit.run_traced_review(
                repository=repo_name,
                target_number=item_number,
                stage_id=stage_id,
                facts=facts,
                origin="automation_engine._traced_validation_job",
                fn=fn,
            )

        try:
            handle_cm = collector.start_execution(
                repository=repo_name,
                item_type="issue",
                item_number=item_number,
                origin="validation-scheduler",
                stage_id=stage_id,
                label=label,
                facts=facts,
            )
        except Exception:
            logger.opt(exception=True).debug("Diagnostic trace recording failed opening validation scope for issue#{}; continuing untraced", item_number)
            return run_audited()
        with handle_cm as handle:
            try:
                decision = run_audited()
            except BaseException:
                try:
                    handle.set_outcome(Outcome.FAILED)
                except Exception:
                    logger.opt(exception=True).debug("Diagnostic trace recording failed for issue#{} validation job; continuing", item_number)
                raise
            verdict = getattr(decision, "verdict", None)
            verdict_outcomes = {"READY": Outcome.COMPLETED, "BLOCKED": Outcome.BLOCKED, "ERROR": Outcome.FAILED}
            outcome = verdict_outcomes.get(verdict, Outcome.UNKNOWN) if isinstance(verdict, str) else Outcome.UNKNOWN
            try:
                handle.set_outcome(outcome)
                collector.record_event(
                    EventKind.STAGE_RESULT,
                    stage_id=stage_id,
                    origin="validation-scheduler",
                    label=label,
                    outcome=outcome,
                    facts={**(facts or {}), "verdict": verdict, "evaluation_source": getattr(decision, "evaluation_source", "unrecorded")},
                )
            except Exception:
                logger.opt(exception=True).debug("Diagnostic trace recording failed for issue#{} validation job; continuing", item_number)
            return decision

    def _submit_individual_validation(
        self,
        repo_name: str,
        item_number: int,
        identity_key: str,
        operation: Any,
        origin: str,
        scheduler: Optional[ValidationScheduler] = None,
        audit_identity: Any = None,
    ) -> ValidationJob[ValidationDecision]:
        """Submit every individual review through the diagnostic job boundary.

        The scheduler may return an existing future.  The producing operation is
        therefore traced inside the submitted callable, while this caller records
        only that it queued or joined the exact identity.  Diagnostic failures are
        deliberately isolated by the existing collector APIs.
        """
        facts: Dict[str, Any] = {
            "issue_number": item_number,
            "review_kind": "individual",
            "validation_identity": identity_key,
            "caller_origin": origin,
            "audit_identity": audit_identity,
            "audit_queued_time": datetime.now(timezone.utc).isoformat(),
        }
        _record_issue_stage_result(
            item_number,
            "issue.individual-validation-observation",
            f"issue#{item_number} individual validation observation",
            Outcome.DEFERRED,
            {**facts, "observation": "submitted-or-joined"},
        )
        bound = scheduler if scheduler is not None else self.validation_scheduler
        return bound.submit(
            f"individual:{identity_key}",
            partial(
                self._traced_validation_job,
                repo_name,
                item_number,
                "issue.individual-validation-job",
                f"issue#{item_number} individual validation job",
                facts,
                operation,
            ),
        )

    @staticmethod
    def _consume_individual_validation(
        item_number: int,
        identity_key: str,
        job: ValidationJob[ValidationDecision],
        origin: str,
    ) -> ValidationDecision:
        """Observe a shared result without claiming the producer's execution."""
        try:
            decision = job.result()
        except BaseException as exc:
            outcome = Outcome.CANCELLED if isinstance(exc, (asyncio.CancelledError, ValidationAdmissionDeferred)) else Outcome.FAILED
            _record_issue_stage_result(
                item_number,
                "issue.individual-validation-observation",
                f"issue#{item_number} individual validation observation",
                outcome,
                {"review_kind": "individual", "validation_identity": identity_key, "caller_origin": origin, "observation": "consume-error"},
            )
            raise
        verdict = decision.verdict
        decision_identity = getattr(getattr(decision, "identity", None), "key", identity_key)
        outcome = {"READY": Outcome.COMPLETED, "BLOCKED": Outcome.BLOCKED, "ERROR": Outcome.FAILED}.get(verdict, Outcome.UNKNOWN)
        _record_issue_stage_result(
            item_number,
            "issue.individual-validation-observation",
            f"issue#{item_number} individual validation observation",
            outcome,
            {
                "review_kind": "individual",
                "validation_identity": identity_key,
                "decision_identity": decision_identity,
                "caller_origin": origin,
                "observation": "consumed",
                "verdict": verdict,
                "evaluation_source": getattr(decision, "evaluation_source", "unrecorded"),
            },
        )
        return decision

    def capture_confirmed_issue_objective(
        self,
        repo_name: str,
        snapshot: Dict[str, Any],
        submission_identity: str,
    ) -> None:
        """Capture the identified owner-approved revision at readiness intake."""
        number = snapshot.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            raise ValueError("Objective submission is missing its Issue number")
        source = submission_source_identity(snapshot, submission_identity)
        store = self._get_specification_validator(repo_name).objective_store
        body = str(snapshot.get("body") or "")
        # Readiness proves initial submission, not a fresh scope preflight.
        # Conflicting wording waits for the explicit scope request/decision flow.
        title = snapshot.get("title")
        store.capture_submission(number, body, source, title=title if isinstance(title, str) else None)

    def mark_issue_objective_submission_pending(self, repo_name: str, snapshot: Dict[str, Any], source_identity: str) -> None:
        """Persist readiness intake without claiming that its actor approved text."""
        number = snapshot.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            raise ValueError("Objective submission is missing its Issue number")
        self._get_specification_validator(repo_name).objective_store.mark_submission_pending(number, source_identity)

    def require_confirmed_issue_objective(self, repo_name: str, snapshot: Dict[str, Any]) -> None:
        """Require intake evidence without treating a later dispatch read as submission."""
        number = snapshot.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            raise ValueError("Objective submission is missing its Issue number")
        self._get_specification_validator(repo_name).objective_store.require_confirmed_submission(
            number,
            str(snapshot.get("body") or ""),
        )

    def has_confirmed_issue_objective(self, repo_name: str, snapshot: Dict[str, Any]) -> bool:
        """Return whether this Issue belongs to a captured readiness submission."""
        number = snapshot.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            raise ValueError("Objective submission is missing its Issue number")
        return self._get_specification_validator(repo_name).objective_store.has_confirmed_submission(number)

    def _requires_confirmed_issue_objective(self, repo_name: str, snapshot: Dict[str, Any]) -> bool:
        """Require attributable submission evidence, including for legacy work."""
        number = snapshot.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            raise ValueError("Objective submission is missing its Issue number")
        return True

    def _require_confirmed_issue_objectives(self, repo_name: str, members: Sequence[dict[str, object]]) -> None:
        """Check durable intake before a review can establish baseline history."""
        try:
            for member in members:
                if self._requires_confirmed_issue_objective(repo_name, member):
                    self.require_confirmed_issue_objective(repo_name, member)
        except (OSError, ValueError) as exc:
            raise ObjectiveSubmissionUnavailable(str(exc)) from exc

    def _review_objectives_available(self, repo_name: str, target_number: int, members: Sequence[dict[str, object]]) -> bool:
        """Keep resumed review work pending without manufacturing legacy evidence."""
        try:
            self._require_confirmed_issue_objectives(repo_name, members)
        except ObjectiveSubmissionUnavailable:
            _record_issue_stage_result(
                target_number,
                "issue.readiness-admission",
                f"issue#{target_number} readiness admission",
                Outcome.DEFERRED,
                {"reason": "Deferred - confirmed Objective submission requires owner decision"},
            )
            return False
        return True

    def _schedule_parent_validations(
        self,
        repo_name: str,
        authoritative_set: tuple[Dict[str, Any], List[Dict[str, Any]]],
        config: Optional[AutomationConfig] = None,
        selected_child_number: Optional[int] = None,
        scheduler: Optional[ValidationScheduler] = None,
    ) -> tuple[Optional[ValidationJob[DecompositionDecision]], dict[int, ValidationJob[ValidationDecision]]]:
        """Eagerly submit a stable parent generation under the given bound.

        The default shared bound preserves the historical eager paths; Review
        production callers pass the independent review scheduler (REQ-009).
        """
        parent, children = authoritative_set
        parent_number = int(parent["number"])
        self._require_confirmed_issue_objectives(repo_name, (parent, *children))
        if isinstance(self.github, GitHubClient):
            waiting = False
            for member in [parent, *children]:
                created_at = member.get("created_at")
                number = member.get("number")
                if not isinstance(created_at, str) or not isinstance(number, int) or issue_stabilization_deadline(created_at) is None:
                    logger.warning("Family reconciliation deferred for {}/#{}: unavailable creation timestamp on Issue #{}", repo_name, parent_number, number)
                    raise ValidationAdmissionDeferred("family member creation timestamp is unavailable")
                waiting = self._defer_initial_issue_stabilization(repo_name, member) or waiting
            if waiting:
                logger.info("Family reconciliation waiting for creation deadlines for {}/#{}", repo_name, parent_number)
                raise ValidationAdmissionDeferred("family creation stabilization deadline has not passed")
        member_numbers = sorted(int(child["number"]) for child in children)
        set_job: Optional[ValidationJob[DecompositionDecision]] = None
        if self._is_issue_decomposition_validation_enabled(repo_name, config):
            decomposition = self._get_decomposition_validator(repo_name)
            set_identity = decomposition.identity(parent, children)
            parent_manifest = build_normative_issue_manifest(int(parent["number"]), str(parent.get("title") or ""), str(parent.get("body") or ""))
            child_inputs = [
                DecompositionIssue(
                    build_normative_issue_manifest(int(child["number"]), str(child.get("title") or ""), str(child.get("body") or "")),
                    str(child.get("body") or ""),
                )
                for child in children
            ]
            bound = scheduler if scheduler is not None else self.validation_scheduler
            set_job = bound.submit(
                f"decomposition:{set_identity.key}",
                lambda: self._traced_validation_job(
                    repo_name,
                    parent_number,
                    "issue.decomposition-validation-job",
                    f"issue#{parent_number} decomposition validation job",
                    {
                        "parent_number": parent_number,
                        "member_issue_numbers": member_numbers,
                        "validation_identity": set_identity.key,
                        "audit_identity": set_identity,
                        "audit_queued_time": datetime.now(timezone.utc).isoformat(),
                    },
                    lambda: decomposition.decide(set_identity, DecompositionIssue(parent_manifest, str(parent.get("body") or "")), child_inputs),
                ),
            )
        else:
            _record_issue_stage_result(
                parent_number,
                "issue.decomposition-validation-job",
                f"issue#{parent_number} decomposition validation job",
                Outcome.SKIPPED,
                {"parent_number": parent_number, "member_issue_numbers": member_numbers, "reason": "decomposition validation is disabled"},
            )
            # This is a genuine "would have reviewed but the flag says no"
            # decision point feeding directly into scheduling (Issue #1984,
            # REQ-001, REQ-003): no LLM job or authorization decision is
            # created for this generation, so it is recorded as a durable
            # BYPASSED observation rather than silently producing no audit
            # trail at all.
            issue_review_audit.record_bypassed(
                repository=repo_name,
                target_number=parent_number,
                review_kind=issue_review_audit.REVIEW_KIND_ISSUE_DECOMPOSITION,
                origin="automation_engine._schedule_parent_validations:disabled",
            )
        child_jobs: dict[int, ValidationJob[ValidationDecision]] = {}
        if self._is_issue_specification_validation_enabled(repo_name, config):
            individual = self._get_specification_validator(repo_name)
            for child in children:
                number = int(child["number"])
                if selected_child_number is not None and number != selected_child_number:
                    continue
                if not self._is_authoritatively_open_issue(child):
                    continue
                title = str(child.get("title") or "")
                body = str(child.get("body") or "")
                manifest = build_normative_issue_manifest(number, title, body)
                relationship_context = self._child_review_context(parent, children, number)
                identity = individual.identity(number, title, body, relationship_context)
                child_jobs[number] = self._submit_individual_validation(
                    repo_name,
                    number,
                    identity.key,
                    partial(individual.decide, manifest, title, body, relationship_context),
                    "parent-child-scheduling",
                    scheduler,
                    identity,
                )
        else:
            # Mirrors the decomposition-disabled BYPASSED observation above,
            # one per child that would otherwise have been individually
            # reviewed as part of this family generation.
            for child in children:
                number = int(child["number"])
                if selected_child_number is not None and number != selected_child_number:
                    continue
                if not self._is_authoritatively_open_issue(child):
                    continue
                issue_review_audit.record_bypassed(
                    repository=repo_name,
                    target_number=number,
                    review_kind=issue_review_audit.REVIEW_KIND_ISSUE_SPECIFICATION,
                    origin="automation_engine._schedule_parent_validations:disabled",
                )
        return set_job, child_jobs

    @staticmethod
    def _child_review_context(parent: Dict[str, Any], children: List[Dict[str, Any]], issue_number: int) -> IndividualRelationshipContext:
        """Serialize only caller-reconciled graph evidence for child analysis."""

        def contract(issue: Dict[str, Any]) -> dict[str, object]:
            number = int(issue["number"])
            title = str(issue.get("title") or "")
            body = str(issue.get("body") or "")
            manifest = build_normative_issue_manifest(number, title, body)
            return {
                "issue_number": number,
                "relationship": "parent" if number == int(parent["number"]) else "sibling",
                "title": title,
                "normative_manifest": [{"requirement_id": item.requirement_id, "text": item.text} for item in manifest.requirements],
                "body_non_normative_evidence": body,
            }

        related = [contract(parent)] + [contract(child) for child in children if int(child["number"]) != issue_number]
        return IndividualRelationshipContext(
            role="child",
            related_contracts=json.dumps(related, ensure_ascii=False, indent=2),
            parent_number=int(parent["number"]),
        )

    def _authorize_and_apply_blocked(
        self,
        validator: SpecificationValidationLifecycle,
        github: object,
        decision: ValidationDecision,
        submission_is_current: Optional[Callable[[], bool]] = None,
    ) -> Optional[str]:
        """Publish a standalone BLOCKED decision without initiating repair.

        Publication and readiness withdrawal are review effects.  With no
        specification editor configured, they must not reserve an automatic
        repair generation or pretend that one completed.
        """
        return validator.apply_blocked(github, decision, submission_is_current)

    def _authorize_and_apply_inherited_blocked(
        self,
        validator: SpecificationValidationLifecycle,
        github: object,
        decision: ValidationDecision,
        set_is_current: Callable[[], bool],
    ) -> Optional[str]:
        """Publish an inherited-child BLOCKED decision without initiating repair."""
        return validator.apply_inherited_blocked(github, decision, set_is_current)

    def _authorize_and_apply_decomposition_blocked(
        self,
        validator: DecompositionValidationLifecycle,
        github: object,
        decision: DecompositionDecision,
        fetch_set: Callable[[int], Optional[tuple[Dict[str, Any], List[Dict[str, Any]]]]],
    ) -> Optional[str]:
        """Publish a decomposition BLOCKED decision without initiating repair."""
        return validator.apply_blocked(github, decision, fetch_set)

    def _family_individual_identities_match(
        self,
        validator: SpecificationValidationLifecycle,
        current_set: tuple[Dict[str, Any], List[Dict[str, Any]]],
        decisions: dict[int, ValidationDecision],
    ) -> bool:
        """Require exact-current individual evidence for every direct child."""
        parent, children = current_set
        open_children = [child for child in children if self._is_authoritatively_open_issue(child)]
        if set(decisions) != {int(child["number"]) for child in open_children}:
            return False
        for child in open_children:
            number = int(child["number"])
            relationship = self._child_review_context(parent, children, number)
            identity = validator.identity(number, str(child.get("title") or ""), str(child.get("body") or ""), relationship)
            if decisions[number].identity != identity:
                return False
        return True

    def _join_parent_validations(
        self,
        decomposition_job: Optional[ValidationJob[DecompositionDecision]],
        child_jobs: dict[int, ValidationJob[ValidationDecision]],
    ) -> tuple[Optional[DecompositionDecision], dict[int, ValidationDecision]]:
        """Join a submitted batch completely before propagating any failure."""
        decomposition_decision: Optional[DecompositionDecision] = None
        child_decisions: dict[int, ValidationDecision] = {}
        first_error: Optional[BaseException] = None
        if decomposition_job is not None:
            try:
                decomposition_decision = decomposition_job.result()
                decomposition_identity = getattr(decomposition_decision, "identity", None)
                parent_identity = getattr(decomposition_identity, "parent", None)
                ambient_scope = current_scope()
                parent_number = getattr(parent_identity, "issue_number", ambient_scope.item_number if ambient_scope is not None else -1)
                identity_key = getattr(decomposition_identity, "key", decomposition_job.identity_key.removeprefix("decomposition:"))
                _record_issue_stage_result(
                    parent_number,
                    "issue.decomposition-validation-observation",
                    f"issue#{parent_number} decomposition validation observation",
                    {"READY": Outcome.COMPLETED, "BLOCKED": Outcome.BLOCKED, "ERROR": Outcome.FAILED}.get(decomposition_decision.verdict, Outcome.UNKNOWN),
                    {
                        "review_kind": "decomposition",
                        "validation_identity": identity_key,
                        "observation": "consumed",
                        "verdict": decomposition_decision.verdict,
                    },
                )
            except BaseException as exc:
                first_error = exc
        for number, job in child_jobs.items():
            try:
                identity_key = job.identity_key.removeprefix("individual:")
                child_decisions[number] = self._consume_individual_validation(number, identity_key, job, "parent-child-consumer")
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
        return decomposition_decision, child_decisions

    def _standalone_relationship_is_current(self, repo_name: str, issue_number: int, snapshot: Dict[str, Any]) -> bool:
        """Reject and, when blocked, apply a parent submission discovered late."""
        if isinstance(self.github, GitHubClient):
            snapshot = self._preflight_explicit_issue_relationships(repo_name, issue_number)
        parent_number = self._get_authoritative_parent_number(repo_name, issue_number, snapshot)
        if parent_number is None:
            return True
        authoritative_set = self._fetch_authoritative_decomposition_set(repo_name, parent_number)
        if authoritative_set is None or issue_number not in {child.get("number") for child in authoritative_set[1]}:
            return False
        if is_implementation_ready(authoritative_set[0]):
            if self._defer_initial_issue_stabilization(repo_name, authoritative_set[0]):
                return False
            if self._is_issue_decomposition_validation_enabled(repo_name):
                validator = self._get_decomposition_validator(repo_name)
                decomposition_job, child_jobs = self._schedule_parent_validations(repo_name, authoritative_set)
                decision, _ = self._join_parent_validations(decomposition_job, child_jobs)
                if decision is not None and decision.verdict == "BLOCKED":
                    self._authorize_and_apply_decomposition_blocked(
                        validator,
                        self.github,
                        decision,
                        lambda number: self._fetch_authoritative_decomposition_set(repo_name, number),
                    )
        # Even READY was obtained after individual validation started, so this
        # attempt must restart through the ordered set-before-child workflow.
        return False

    def _standalone_validation_is_current(self, repo_name: str, decision: ValidationDecision) -> bool:
        """Verify that an individual identity is still the required standalone identity."""
        snapshot = self.github.get_issue_dispatch_snapshot_strict(repo_name, decision.identity.issue_number)
        if not isinstance(snapshot, dict) or not self._is_open_issue(snapshot) or not is_implementation_ready(snapshot):
            return False
        if isinstance(self.github, GitHubClient):
            snapshot = self._reconcile_parent_issue(repo_name, decision.identity.issue_number, snapshot)
        validator = self._get_specification_validator(repo_name)
        if validator.identity(decision.identity.issue_number, str(snapshot.get("title") or ""), str(snapshot.get("body") or "")) != decision.identity:
            return False
        if self._get_authoritative_parent_number(repo_name, decision.identity.issue_number, snapshot) is not None:
            return False
        child_reader = getattr(self.github, "get_direct_sub_issues_strict", None)
        children = child_reader(repo_name, decision.identity.issue_number) if callable(child_reader) else []
        return isinstance(children, list) and not children

    def _validate_submitted_parent_generation_for_child(
        self,
        repo_name: str,
        issue_number: int,
        snapshot: Dict[str, Any],
        *,
        target_only: bool = False,
        relationships_preflight_done: bool = False,
    ) -> None:
        """Submitted family verification is performed by the normal specification intake."""
        return None

    def _authorize_issue_dispatch(self, repo_name: str, issue_number: int, snapshot: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        from .managed_family_admission import registered_issue_gate

        gate = registered_issue_gate(self.github, repo_name, issue_number, check_dependencies=True)
        return self._managed_dispatch_snapshot(repo_name, issue_number, gate) if gate else None

    def _wake_pending_work(self) -> None:
        if self.pending_work_scheduler is not None:
            self.pending_work_scheduler.wake()

    def _bind_pending_work_scheduler(self, repo_name: str) -> None:
        """Install the repository boundary and every production stage handler."""
        repository_key = repository_ownership_key(repo_name)
        if self._pending_work_repository_key not in {None, repository_key}:
            raise PendingWorkOwnershipError("AutomationEngine pending work is already repository-bound")
        # READY is established from the repository's own durable destination
        # before any dependent work; a non-ready store refuses here and never
        # falls back to shared storage or an empty queue.
        store = get_pending_work_store(repo_name)
        self._pending_work_repository_key = repository_key
        slots = self._get_implementation_slots(repo_name)
        composition = IssueRuntimeComposition(
            repo_name,
            store,
            self._get_issue_job_runtime(repo_name, slots),
            self._codex_retry_reconciler(repo_name),
        )
        self.pending_work_scheduler = composition.register(
            {
                STARTUP_RECONCILIATION_STAGE: _StartupReconciliationHandler(self, repo_name),
                PR_PROCESSING_STAGE: _PrProcessingStageHandler(self, repo_name),
                ISSUE_PROCESSING_STAGE: _IssueProcessingStageHandler(self, repo_name),
                CODEX_RETRY_HANDOFF_STAGE: _CodexRetryHandoffStageHandler(composition.retry_reconciler, repo_name),
            }
        )
        from .managed_readiness_projection import STAGE, ManagedReadinessHandler

        self.pending_work_scheduler.register_handler(STAGE, ManagedReadinessHandler(self.github, repo_name))
        self._issue_runtime_composition = composition

    async def start_automation(self, repo_name: str, concurrency: Optional[int] = None) -> None:
        """Start independent Issue and PR pools with ``concurrency`` workers each."""
        from .release_maintenance import automation_suspended

        if automation_suspended():
            raise RuntimeError("Release automation is suspended for authorized maintenance")
        self._get_local_job_store()
        self.activate_managed_intake(repo_name)
        self._bind_pending_work_scheduler(repo_name)
        if concurrency is None:
            concurrency = self.config.MAX_CONCURRENT_TASKS
        self._loop = asyncio.get_running_loop()

        from .pr_correction_job import resume_pr_correction_publication
        from .pr_local_job_runtime import build_pr_local_job_adapters, build_pr_repair_finalizer

        # PR and Issue lanes must read the same durable authority used by
        # admission and explicit recovery paths.
        local_job_store = self._get_local_job_store()

        def wake_published_head(repository: str, number: int, _head_sha: str) -> bool:
            assert self._loop is not None
            wake = asyncio.run_coroutine_threadsafe(self.invalidate_entity(repository, "pr", number), self._loop)
            wake.result()
            return True

        repair_finalizer = build_pr_repair_finalizer(
            self.github,
            local_job_store,
            wake_published_head,
            self._get_implementation_slots(repo_name),
        )

        from .local_pr_repair_recovery import (
            LOCAL_PR_REPAIR_FINALIZATION_STAGE,
            LocalPRRepairFinalizationHandler,
            rediscover_pr_repair_finalizations,
        )

        assert self.pending_work_scheduler is not None
        self.pending_work_scheduler.register_handler(
            LOCAL_PR_REPAIR_FINALIZATION_STAGE,
            LocalPRRepairFinalizationHandler(repo_name, local_job_store, repair_finalizer),
        )

        def wake_pr_validation(job: Any) -> None:
            assert self._loop is not None
            if job.kind in {LocalJobKind.PR_MERGE_CONFLICT, LocalJobKind.PR_CI_FAILURE}:
                rediscover_pr_repair_finalizations(repo_name, local_job_store, get_pending_work_store(repo_name))
                self._wake_pending_work()
                return
            phase = resume_pr_correction_publication(job, local_job_store, github_client=self.github)
            wake = asyncio.run_coroutine_threadsafe(self.invalidate_entity(job.repository, "pr", job.target_number), self._loop)
            wake.result()
            claim = LocalJobClaim(job, True)
            local_job_store.record_effect(claim, "pr-validation-wake", "completed", f"durable PR invalidation scheduled after {phase}")
            local_job_store.settle(claim, "PR validation wake scheduled")

        local_job_runner = LocalJobRunner(
            local_job_store,
            self.invocation_gate,
            repository=repo_name,
            capacity=max(1, concurrency),
            adapters=build_pr_local_job_adapters(self.github, self.config, local_job_store),
            completion_wake=wake_pr_validation,
        )
        self._pr_local_job_runner = local_job_runner

        async def poll_local_jobs() -> None:
            assert self._shutdown_event is not None
            while not self._shutdown_event.is_set():
                await asyncio.to_thread(local_job_runner.poll)
                try:
                    await asyncio.wait_for(self._shutdown_event.wait(), timeout=0.2)
                except asyncio.TimeoutError:
                    pass

        logger.info(f"Starting automation for repository: {repo_name} with {concurrency} Issue workers and {concurrency} PR workers")

        # Both recoveries acquire SQLite write locks.  The private bridge is
        # already serving at this point, so never make its event loop wait for
        # a contended database transaction.
        await asyncio.to_thread(self._recover_startup_stores, repo_name)
        await self._enqueue_pending_invalidations(repo_name)

        # Record resource usage and unhandled asyncio errors for the whole run
        self._shutdown_event = asyncio.Event()
        self._force_stop_event = asyncio.Event()
        if self.is_draining:
            self._shutdown_event.set()

        # The pending-work scheduler must be available (supervising its own
        # durable obligations, including any left 'running' by a controller
        # that stopped mid-dispatch) before startup reconciliation finishes,
        # so retained work from a previous run is never orphaned by a fresh
        # enumeration that only marks entities dirty again.
        self._startup_reconciliation_event = asyncio.Event()
        assert self.pending_work_scheduler is not None
        assert self._issue_runtime_composition is not None

        def wake_issue_publication(_job: Any) -> None:
            self._resume_local_issue_publications(repo_name, self._get_implementation_slots(repo_name))

        pending_work_task = self._issue_runtime_composition.start_recovery(
            self._shutdown_event,
            schedule_retry=lambda request_id, issue_number: self._rediscover_codex_retry_handoff(repo_name, request_id, issue_number),
        )

        # A pending approval/merge effect (Issue #1939) is resumed by its own
        # dedicated scheduler rather than PR_PROCESSING_STAGE: its deadlines,
        # throttle counters, and receipts already live durably in
        # MergeOperationStore (Issue #1937), so this loop reads that store's
        # own due() timings directly instead of duplicating them into a
        # second obligation store.
        self.merge_operation_scheduler.register_resume_handler(_MergeOperationResumeHandler(self, repo_name), repository=repo_name)
        merge_operation_task = asyncio.create_task(self.merge_operation_scheduler.run(self._shutdown_event), name="merge-operation-scheduler")
        claude_followup_recovery_task = asyncio.create_task(
            self._claude_followup_recovery_loop(repo_name),
            name="claude-followup-quota-recovery",
        )

        recovery_tasks = [pending_work_task, merge_operation_task, claude_followup_recovery_task]
        if not self.is_draining:
            # Webhooks are not a durable event log. Recover work missed while
            # this process was offline (including open PR ownership, which
            # must be discovered before releasing startup reservations)
            # before claiming steady-state correctness. A local admission
            # deferral or an actual GitHub throttle/authentication/forbidden
            # response does not terminate the daemon here: it is retained as
            # a durable pending-work obligation and retried by the
            # pending-work scheduler, independent of the ordinary worker
            # pool started below, which must not begin before recovery
            # succeeds.
            if not await self._reconcile_startup_or_retain_failure(repo_name, recovery_tasks):
                local_job_runner.close(wait=False)
                return

        if self.is_draining:
            await self._complete_graceful_drain(recovery_tasks)
            local_job_runner.close(wait=False)
            return

        local_job_task = asyncio.create_task(poll_local_jobs(), name="durable-local-job-runner")

        # Sync repo_name to environment for subprocesses (like test.sh)
        os.environ["REPO_NAME"] = repo_name

        self._wake_up_event = asyncio.Event()
        self._pr_merged_or_closed = False
        install_asyncio_diagnostics(self._loop)
        get_health_monitor().start()
        heartbeat("engine:start", repo_name)

        # Maintenance and GitHub work have independent scheduling paths.
        producer_task = asyncio.create_task(self._producer_loop(repo_name), name="producer")
        specification_task = asyncio.create_task(self._specification_progression_loop(repo_name), name="specification-progression")
        specification_display_task = asyncio.create_task(self._specification_display_loop(repo_name), name="adopted-specification-display")
        invalidation_task = asyncio.create_task(self._invalidation_loop(repo_name), name="github-invalidations")
        # Accepted Codex runs are durable and therefore need no webhook to
        # resume initial-PR recovery after registration or process restart.
        slot_repository = self._get_implementation_slots(repo_name)
        if isinstance(slot_repository, ImplementationSlotRepository):
            from .codex_work_reconstruction import reconstruct_active_codex_work

            try:
                await asyncio.to_thread(reconstruct_active_codex_work, repo_name, slot_repository)
            except Exception as exc:
                # Incomplete reconstruction must remain fail-closed. Senders
                # independently require current accounting before transport.
                logger.error(f"Codex work reconstruction is incomplete for {repo_name}: {type(exc).__name__}: {exc}")
        from .cloud_run import CloudRunRepository
        from .codex_observation import CodexObservationService
        from .codex_pr_recovery import CodexPRRecoveryMonitor, CodexPRRecoveryStore
        from .codex_wham_client import CodexWhamClient

        codex_recovery_task: Optional[asyncio.Task[Any]] = None
        try:
            cloud_runs = CloudRunRepository(repo_name)
            wham = CodexWhamClient()
            recovery = CodexPRRecoveryMonitor(
                cloud_runs,
                CodexObservationService(self.github, cloud_runs, wham),
                wham,
                CodexPRRecoveryStore(),
                lambda number: self.invalidate_entity(repo_name, "pr", number),
            )
            codex_recovery_task = asyncio.create_task(recovery.run(self._shutdown_event), name="codex-initial-pr-recovery")
        except Exception as exc:
            # Corrupt/unwritable claim state fails closed for reminders without
            # preventing ordinary Issue/PR work from serving the repository.
            logger.error(f"Codex initial-PR recovery is unavailable for {repo_name}: {type(exc).__name__}")
        capacity_task = asyncio.create_task(self._capacity_refill_loop(repo_name), name="implementation-capacity-refill") if isinstance(slot_repository, ImplementationSlotRepository) else None
        local_runner, local_runner_task = self._issue_runtime_composition.start_local_jobs(
            self._shutdown_event,
            capacity=self.config.MAX_CONCURRENT_IMPLEMENTATIONS,
            completion_wake=wake_issue_publication,
        )

        # Reserve worker capacity for each type so either lane can make progress.
        workers = [asyncio.create_task(self._worker_loop(repo_name, offset * concurrency + i, item_type), name=f"{item_type}-worker-{i}") for offset, item_type in enumerate(("issue", "pr")) for i in range(concurrency)]

        all_loop_tasks = [producer_task, specification_task, specification_display_task, invalidation_task, pending_work_task, merge_operation_task, claude_followup_recovery_task, local_job_task, *workers]
        if codex_recovery_task is not None:
            all_loop_tasks.append(codex_recovery_task)
        if capacity_task is not None:
            all_loop_tasks.append(capacity_task)
        all_loop_tasks.append(local_runner_task)
        shutdown_wait = asyncio.create_task(self._shutdown_event.wait(), name="graceful-shutdown-request")
        try:
            # Serving starts only after every required steady-state task exists
            # and immediately before their supervising wait becomes active.
            self.daemon_serving = self.lifecycle is EngineLifecycle.RUNNING and self.startup_reconciled and all(not task.done() for task in all_loop_tasks)
            try:
                done, _ = await asyncio.wait({*all_loop_tasks, shutdown_wait}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                # Cancellation and exceptions skip the statement following an
                # await.  Clear readiness before any cancellation joins so a
                # still-responsive bridge cannot report a dead supervisor as
                # serving while cleanup is blocked on owned work.
                self.daemon_serving = False
            if shutdown_wait in done:
                await self._complete_graceful_drain(all_loop_tasks)
                return

            shutdown_wait.cancel()
            await asyncio.gather(shutdown_wait, return_exceptions=True)
            core_loops_exited = producer_task.done() and all(worker.done() for worker in workers)
            for task in all_loop_tasks:
                task.cancel()
            await asyncio.gather(*all_loop_tasks, return_exceptions=True)
            for completed_task in done:
                if completed_task in all_loop_tasks and not completed_task.cancelled():
                    completed_task.result()
            if core_loops_exited:
                # Producer and workers returning together is the historical
                # silent-stop boundary. Companion loops are deliberately
                # cancelled because they otherwise wait indefinitely.
                logger.warning("Automation engine stopped: producer and all workers exited without being cancelled")
                get_health_monitor().record_event("engine_stop", "all engine tasks exited", f"workers={len(workers)}")
            else:
                logger.warning("Automation engine stopped: an orchestration loop exited unexpectedly")
                get_health_monitor().record_event("engine_stop", "engine task exited", f"workers={len(workers)}")
        except asyncio.CancelledError:
            for task in all_loop_tasks:
                task.cancel()
            await asyncio.gather(*all_loop_tasks, return_exceptions=True)
            logger.info("Automation engine stopped")
            get_health_monitor().record_event("engine_stop", "cancelled", "")
            raise
        except BaseException as e:
            logger.opt(exception=True).error(f"Automation engine stopped by an unhandled error: {e}")
            get_health_monitor().record_event("engine_stop", f"unhandled error: {type(e).__name__}: {e}", "")
            raise
        finally:
            self.daemon_serving = False
            if local_runner is not None:
                local_runner.close(wait=False)
            shutdown_wait.cancel()
            local_job_runner.close(wait=False)
            get_health_monitor().log_snapshot(reason="engine_stop")

    async def _complete_graceful_drain(self, tasks: list[asyncio.Task[Any]]) -> None:
        """Use the same owned checkpoints for serving and failed-startup drains."""
        # Admission stopped synchronously when the lifecycle changed.
        # Cancel loop waiters, but shielded synchronous operations retain
        # ownership and make their callers wait for the true boundary.
        for task in tasks:
            task.cancel()
        await self._wait_for_protected_invocations()
        await self._wait_for_interrupted_local_work()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.lifecycle is EngineLifecycle.FORCED:
            logger.error("Automation engine force-stopped before its local drain completed")
            get_health_monitor().record_event("engine_stop", "forced", "")
        else:
            with self._lifecycle_lock:
                self._lifecycle = EngineLifecycle.STOPPED
            logger.info("Automation engine graceful drain completed")
            get_health_monitor().record_event("engine_stop", "gracefully drained", "")
            if self.graceful_terminal_observer is not None:
                await asyncio.to_thread(self.graceful_terminal_observer, "graceful drain completed")

    async def _reconcile_startup_or_retain_failure(self, repo_name: str, tasks: list[asyncio.Task[Any]]) -> bool:
        """Irrevocably abandon this startup lifetime, then await normal shutdown.

        This is a controller disposition, not a claim that an exception type
        proves a permanent external cause. Operational/deferred errors and
        cancellation are not failure authority.
        This applies only to a managed release bridge, never an ordinary CLI or
        beta daemon, and only before the steady-state task set is created.
        """
        try:
            await self._perform_startup_reconciliation(repo_name)
            return True
        except Exception as error:
            # An explicit operational cause remains operational even when a
            # reconciliation adapter wraps it. Never turn deferral, transport,
            # storage unavailability or cancellation into failure authority.
            pending: list[BaseException] = [error]
            seen: set[int] = set()
            while pending:
                cause = pending.pop()
                if id(cause) in seen:
                    continue
                seen.add(id(cause))
                if isinstance(
                    cause, (GitHubRequestError, GitHubReadCancelled, LocalJobStoreUnavailable, PendingWorkPersistenceError, ImplementationSlotUnavailable, ImplementationHierarchyUnavailable, ParentOperationalError, GovernorStateError, OSError, sqlite3.Error, httpx.HTTPError, asyncio.CancelledError)
                ):
                    raise
                pending.extend(value for value in (cause.__cause__, cause.__context__) if value is not None)
                if isinstance(cause, BaseExceptionGroup):
                    pending.extend(cause.exceptions)
            if not self.startup_failure_recovery_enabled or self.daemon_serving:
                raise
            with self._lifecycle_lock:
                if self._lifecycle is not EngineLifecycle.RUNNING:
                    raise
                self.startup_failure = StartupReconciliationFailure(uuid.uuid4().hex)
                self.startup_reconciled = False
                self._lifecycle = EngineLifecycle.FAILED_AWAITING_DRAIN
                self.daemon_serving = False
            self.invocation_gate.close_admission("startup_reconciliation_abandoned")
            logger.error("Managed release startup reconciliation abandoned; retaining owned work until graceful drain")
            get_health_monitor().record_event("engine_startup_failure", "startup_reconciliation_abandoned", "")
            assert self._shutdown_event is not None
            try:
                await self._shutdown_event.wait()
                await self._complete_graceful_drain(tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            return False

    def _get_local_job_store(self) -> LocalJobStore:
        """Return the engine-wide durable authority for daemon and explicit routes."""
        if self.local_job_store is None:
            self.local_job_store = LocalJobStore()
        return self.local_job_store

    def _dependabot_participation_store(self, pr: dict, config: AutomationConfig) -> Optional[LocalJobStore]:
        from .pr_processor import _is_feature_slotless_dependabot_pr

        if config.IGNORE_DEPENDABOT_PRS or not _is_feature_slotless_dependabot_pr(pr):
            return None
        try:
            return self._get_local_job_store()
        except (OSError, sqlite3.Error) as exc:
            raise LocalJobStoreUnavailable("Dependabot repair participation is unavailable") from exc

    def _issue_job_authorization_ports(self) -> IssueJobAuthorizationPorts:
        """Expose only the policy operations required at provider entry."""
        return IssueJobAuthorizationPorts(
            github=cast(IssueJobGitHubPort, self.github),
            main_branch=self.config.MAIN_BRANCH,
            author_allowed=self._is_issue_author_allowed,
            authorize_dispatch=self._authorize_issue_dispatch,
            implementation_generation=self._compute_implementation_generation,
            retained_generation=self._retained_issue_generation,
        )

    def _get_issue_job_runtime(self, repo_name: str, slots: ImplementationSlotRepository) -> IssueJobRuntime:
        """Lazily assemble the shared local Issue runtime for a repository."""
        store = self._get_local_job_store()
        existing = self._issue_job_runtimes.get(repo_name)
        if existing is not None and existing.store is store and existing.slots is slots:
            return existing

        from .issue_processor import _create_pr_for_issue

        def create_pr(record: Any, summary: str) -> object:
            from .issue_job_finalizer import IssueJobFinalizer
            from .managed_implementation_handoff import current_job_contract

            contract = current_job_contract(self.github, record)
            issue = self.github.get_issue(repo_name, record.target_number)
            if not isinstance(issue, dict):
                issue = {"number": record.target_number, "title": getattr(issue, "title", "Unknown"), "body": getattr(issue, "body", "") or "", "labels": getattr(issue, "labels", []) or []}
            return _create_pr_for_issue(
                repo_name,
                issue,
                record.work_branch,
                record.implementation_target_branch,
                summary,
                self.github,
                self.config,
                None,
                return_publication_evidence=True,
                publication_attempt=record.job_id,
                publication_ledger=IssueJobFinalizer.publication_ledger(repo_name, store),
                publication_job=record,
                managed_contract=contract,
                implementation_attempt=record.upstream_attempt,
                implementation_incarnation=record.upstream_incarnation,
            )

        def observe(result: IssuePublicationResult, origin: str, owner_restored: bool) -> None:
            outcome = Outcome.COMPLETED if result.disposition in {"published", "no_change"} else Outcome.FAILED if result.disposition in {"cannot_fix", "failed", "interrupted"} else Outcome.DEFERRED
            get_trace_collector().record_event(
                EventKind.STAGE_RESULT,
                stage_id="issue.local-publication-finalization",
                origin=origin,
                label=f"issue job {result.job_id} publication finalization",
                outcome=outcome,
                facts={
                    "job_id": result.job_id,
                    "disposition": result.disposition,
                    "pr_number": result.pr_number,
                    "diagnostic": result.diagnostic,
                    "owner_restored": owner_restored,
                    "verification_id": result.verification_id,
                    "pending_reason": result.pending_reason.value if result.pending_reason else "",
                },
            )

        runtime = IssueJobRuntime(
            repo_name,
            store,
            slots,
            self.invocation_gate,
            self._issue_job_authorization_ports(),
            Path.cwd(),
            lambda repository, branch: self.github.find_pr_by_head_branch_strict(repository, branch),
            create_pr,
            observe,
        )
        self._issue_job_runtimes[repo_name] = runtime
        return runtime

    async def _perform_startup_reconciliation(self, repo_name: str) -> None:
        """Complete startup recovery, retrying governed admission failures durably.

        A fresh cycle's first attempt runs inline. A retained cycle resumes only
        through the scheduler, preserving its deadline and operational block.
        A ``GitHubRequestError`` -- a local
        admission deferral or a provider failure -- does not terminate the
        daemon: the attempt is retained as a durable pending-work obligation
        with a stable repository-scoped identity (stable across restarts, since it is keyed
        only by repository and stage). Only admission deferrals and actual
        throttles are retried automatically by the already-running pending-work
        scheduler, independent of the ordinary worker pool. Operational blocks
        require a selected operator retry after correcting the cause. This
        method then waits for that obligation to resolve -- or for shutdown --
        without blocking the event loop, so webhook receipt, status, and
        graceful shutdown remain responsive while recovery is incomplete. Any
        other exception is a genuine defect and continues to propagate.
        """
        self.issue_admission_cache.invalidate(repo_name)
        self.dependency_observations = DependencyObservationCache()
        identity = WorkIdentity(repo_name, "startup", STARTUP_RECONCILIATION_STAGE)
        try:
            retained = await asyncio.to_thread(get_pending_work_store(repo_name).get, identity)
            if retained is not None:
                logger.warning("Startup reconciliation for {} waits for its retained {} obligation (not_before={}); {}", repo_name, retained.reason.value, retained.not_before, retained.last_error)
                self._wake_pending_work()
            elif self._startup_reconciliation_event is None or not self._startup_reconciliation_event.is_set():
                # Recovery may have completed and retired the row while get()
                # was in flight. Its success event forbids a duplicate inline
                # scan; otherwise absence permits the first fresh attempt.
                await self._attempt_startup_reconciliation(repo_name)
                if not self.is_draining:
                    await asyncio.to_thread(get_pending_work_store(repo_name).supersede, identity)
                return
        except GitHubRequestError as exc:
            obligation = await asyncio.to_thread(get_pending_work_store(repo_name).defer, identity, exc, (STARTUP_RECONCILIATION_EFFECT,))
            if obligation.automatically_retryable:
                logger.warning("Startup GitHub reconciliation for {} deferred ({}); the daemon stays up and the pending-work scheduler will retry automatically (next eligible at {})", repo_name, obligation.reason.value, obligation.not_before)
            else:
                logger.warning(
                    "Startup GitHub reconciliation for {} blocked ({}); the daemon stays up with startup incomplete; no automatic retry is scheduled. {} Use pending-work retry --repository {} --entity startup --stage {} after correcting the cause.",
                    repo_name,
                    obligation.reason.value,
                    obligation.last_error,
                    repo_name,
                    STARTUP_RECONCILIATION_STAGE,
                )
            self._wake_pending_work()
        except LocalJobStoreUnavailable as exc:
            await asyncio.to_thread(
                get_pending_work_store(repo_name).ensure_reevaluation,
                identity,
                (STARTUP_RECONCILIATION_EFFECT,),
            )
            logger.warning("Startup local-job reconciliation for {} deferred: {}", repo_name, exc)
            self._wake_pending_work()

        assert self._startup_reconciliation_event is not None and self._shutdown_event is not None
        wait_ready = asyncio.ensure_future(self._startup_reconciliation_event.wait())
        wait_shutdown = asyncio.ensure_future(self._shutdown_event.wait())
        try:
            await asyncio.wait({wait_ready, wait_shutdown}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pending_wait in (wait_ready, wait_shutdown):
                if not pending_wait.done():
                    pending_wait.cancel()
            await asyncio.gather(wait_ready, wait_shutdown, return_exceptions=True)

    def _recover_startup_stores(self, repo_name: str) -> None:
        """Restore interrupted arrivals by exact generation, without walking families."""
        from .managed_family import FamilyBlocked, ManagedFamilyStore
        from .managed_family_admission import adopted_implementation_generation

        plans = ManagedFamilyStore()
        for member in self.issue_stage_routing.interrupted_implementations(repo_name):
            try:
                plan = plans.for_issue(repo_name, member)
            except FamilyBlocked:
                # Removed members have no active submission to recover.
                continue
            if plan is None or member not in plan.member_numbers:
                continue
            state = plans.work.work(repo_name, member)
            if state.adopted and not state.terminal:
                generation = adopted_implementation_generation(plan, member, state.adopted)
                self.issue_stage_routing.recover_implementation(repo_name, member, generation)
        recovered_identities = self.invalidations.recover(repo_name)
        self._record_recovered_dependency_work(repo_name, recovered_identities)

    async def _attempt_startup_reconciliation(self, repo_name: str) -> None:
        """One full attempt at startup recovery: PR ownership, then Issue/PR enumeration.

        Used for both the inline first attempt and every scheduler-driven
        retry, so a resumed scan always performs a complete fresh discovery
        rather than resuming from stale partial state.
        """
        # Strict local-job enumeration is part of the admission barrier. An
        # unavailable/corrupt authority is not equivalent to an empty store;
        # the startup pending-work controller retries this whole phase.
        if self._pr_local_job_runner is not None:
            await asyncio.to_thread(self._pr_local_job_runner.recover_unsettled, strict=True)
            from .local_pr_repair_recovery import rediscover_pr_repair_finalizations

            await asyncio.to_thread(
                rediscover_pr_repair_finalizations,
                repo_name,
                self._get_local_job_store(),
                get_pending_work_store(repo_name),
                strict=True,
            )
            self._wake_pending_work()

        # Discover open PR ownership before releasing startup reservations. A
        # PR linked only by branch metadata has no Issue timeline event and
        # may not have been recorded if the previous process stopped before
        # its first candidate scan.
        slots = self._get_implementation_slots(repo_name)
        await asyncio.to_thread(self._recover_ci_releases, repo_name, slots)
        await asyncio.to_thread(slots.reconcile, self.github, True)
        await asyncio.to_thread(self._resume_local_issue_publications, repo_name, slots)
        from .local_job_workspace_cleanup import reclaim_finalized_workspaces

        try:
            await asyncio.to_thread(reclaim_finalized_workspaces, self._get_local_job_store(), repo_name)
        except Exception as exc:
            # Cleanup is retried by the producer's normal maintenance cycle;
            # it must not hold the unrelated startup reconciliation barrier.
            logger.opt(exception=True).error("Startup local job workspace reclamation failed: {}", exc)
        # Issue #2148 REQ-002: recover terminal-PR-backed reclamation candidates
        # and unfinished obligations, including owners whose PRs closed while
        # this daemon was offline and are therefore absent from the open-PR
        # enumeration above. This only schedules a check; run_due_reclamation_checks
        # (serviced from the capacity-refill loop) performs the actual fresh
        # observation before retiring anything.
        await asyncio.to_thread(recover_obligations_at_startup, slots)
        await self._reconcile_open_github_entities(repo_name)
        # Rediscovery queues identities. Family routing belongs to the
        # existing producer cycle and is not a prerequisite for workers.
        with self._lifecycle_lock:
            if self._lifecycle is EngineLifecycle.RUNNING and self.startup_failure is None:
                self.startup_reconciled = True

    def _resume_local_issue_publications(self, repo_name: str, slots: ImplementationSlotRepository, *, job_id: Optional[str] = None, origin: str = "startup-recovery") -> tuple[IssuePublicationResult, ...]:
        """Resume exact job-owned publication effects without model re-entry."""
        from .local_job_handoff import InvocationOutcome, LocalJobState

        store = self._get_local_job_store()
        jobs = (store.get(job_id),) if job_id is not None else store.discover_unsettled()
        restored_jobs: set[str] = set()
        for job in jobs:
            if job is None or job.repository != repo_name or job.kind is not LocalJobKind.ISSUE_IMPLEMENTATION or job.invocation_outcome is not InvocationOutcome.COMPLETED or job.state not in {LocalJobState.RESULT_RECORDED, LocalJobState.DOWNSTREAM_EFFECTS_PENDING}:
                continue
            owner = ImplementationOwner("issue", job.target_number)
            try:
                with slots.serialize(owner):
                    if slots.owner_incarnation(owner) is not None:
                        continue
                    snapshot = self.github.get_issue_dispatch_snapshot_strict(repo_name, job.target_number)
                    if snapshot.get("state", "").lower() != "open" or not self._is_issue_author_allowed(snapshot):
                        continue
                    from .managed_implementation_handoff import current_job_contract

                    current_job_contract(self.github, job)
                    generation = self._retained_issue_generation(repo_name, job.target_number, snapshot)
                    if slots.restore_local_issue_execution(job, generation):
                        restored_jobs.add(job.job_id)
            except Exception as exc:
                logger.warning("Retaining local publication {} without owner restoration: {}", job.job_id, exc)

        return self._get_issue_job_runtime(repo_name, slots).finalize(job_id=job_id, origin=origin, restored_job_ids=frozenset(restored_jobs))

    def _resume_explicit_issue(self, repo_name: str, number: int) -> CandidateProcessingResult:
        """Resolve retained ownership directly, without admitting a new implementation."""
        from .issue_dispatch import DispatchOutcome, DispatchResult, IssueAttemptIdentity
        from .security_utils import redact_string

        result = CandidateProcessingResult(type="issue", number=number, success=False, target_outcome=ExplicitTargetOutcome.DEFERRED)
        with get_trace_collector().start_execution(repository=repo_name, item_type="issue", item_number=number, origin="explicit-single-target", stage_id="issue.local-session-resume", label=f"issue#{number} session resume") as handle:
            try:
                store = self._get_local_job_store()
                slots = self._get_implementation_slots(repo_name)
                active_ids = slots.active_execution_ids(ImplementationOwner("issue", number))
                evidence = store.issue_job_evidence(repo_name, number)
                bound = [entry.job for entry in evidence if entry.job.implementation_execution_id in active_ids]
                if not bound and len(evidence) == 1:
                    bound = [evidence[0].job]
                if len(bound) != 1:
                    raise RuntimeError("No unambiguous retained local job exists for this Issue")
                job = bound[0]
                if not job.adopted_specification_id or not job.specification_pair_identity:
                    raise RuntimeError("This retained Issue execution has no previously adopted specification and repository pair")
                from .local_job_handoff import LocalJobState
                from .managed_implementation_handoff import current_job_contract

                if job.state in {LocalJobState.PENDING, LocalJobState.RUNNING}:
                    current_job_contract(self.github, job)
                if job.state is LocalJobState.PENDING or (job.state is LocalJobState.RUNNING and not job.provider_entered):
                    raise RuntimeError("Retained job has not entered a provider; use ordinary processing")
                repo_owner, repo_name_part = repo_name.split("/", 1)
                identity = IssueAttemptIdentity(repo_owner, repo_name_part, number, job.upstream_attempt)
                result.dispatch_result = DispatchResult(identity, DispatchOutcome.LOCAL_ACCEPTED, job.backend_name, "local", job.job_id, claim_incarnation=job.upstream_incarnation)
                self._run_explicit_local_issue(repo_name, result, resume=True)
            except Exception as exc:
                result.target_reason = redact_string(f"Cannot resume Issue #{number}: {exc}")[:2000]
                result.error = result.target_reason
                result.actions.append(result.target_reason)
            get_trace_collector().record_event(
                EventKind.STAGE_RESULT,
                stage_id="issue.local-session-resume",
                origin="explicit-single-target",
                label="Retained Issue session resume",
                outcome=_map_candidate_result_outcome(result),
                facts={"job_id": result.dispatch_result.provider_reference if result.dispatch_result else "", "backend": result.dispatch_result.backend_name if result.dispatch_result else "", "reason": result.target_reason or ""},
            )
            handle.set_outcome(_map_candidate_result_outcome(result))
        return result

    def _complete_explicit_local_issue(self, repo_name: str, result: CandidateProcessingResult) -> None:
        """Keep target-scoped completion evidence after dispatch releases its scope."""
        with get_trace_collector().start_execution(repository=repo_name, item_type="issue", item_number=cast(int, result.number), origin="explicit-single-target", stage_id="issue.local-completion", label=f"issue#{result.number} local completion") as handle:
            self._run_explicit_local_issue(repo_name, result)
            handle.set_outcome(_map_candidate_result_outcome(result))

    def _run_explicit_local_issue(self, repo_name: str, result: CandidateProcessingResult, *, resume: bool = False) -> None:
        """Drive only the accepted target through execution and publication."""
        from .local_job_handoff import LocalJobState

        dispatch = result.dispatch_result
        assert dispatch is not None
        store = self._get_local_job_store()
        job_id = dispatch.provider_reference
        job = store.get(job_id)
        if job is None or job.repository != repo_name or job.kind is not LocalJobKind.ISSUE_IMPLEMENTATION or job.target_number != result.number or job.upstream_incarnation != dispatch.claim_incarnation:
            raise RuntimeError("Accepted local implementation job does not match the explicit target")
        slots = self._get_implementation_slots(repo_name)
        self._get_issue_job_runtime(repo_name, slots).wait_for_target(job_id, resume=resume)
        job = store.get(job_id)
        if job is None:
            raise RuntimeError("Accepted local implementation job disappeared")
        result.success = False
        result.target_outcome = ExplicitTargetOutcome.DEFERRED
        result.target_reason = f"Local implementation job {job_id} remains {job.state.value}: {job.diagnostic or 'execution requires reconciliation'}"
        if job.state in {LocalJobState.RESULT_RECORDED, LocalJobState.DOWNSTREAM_EFFECTS_PENDING, LocalJobState.SETTLED}:
            publication = self._resume_local_issue_publications(repo_name, slots, job_id=job_id, origin="explicit-single-target")[0]
            if publication.disposition in {"published", "no_change"}:
                result.success = True
                result.target_outcome = ExplicitTargetOutcome.SUCCESS
                result.target_reason = f"Published PR #{publication.pr_number} for issue #{result.number}" if publication.disposition == "published" else f"Local implementation completed with no changes for issue #{result.number}"
            elif publication.disposition in {"cannot_fix", "failed", "interrupted"}:
                result.target_outcome = ExplicitTargetOutcome.FAILED
                result.target_reason = f"Local implementation {publication.disposition} for issue #{result.number}"
                if publication.disposition == "failed" and job.provider_entered:
                    reason = job.diagnostic if job.diagnostic in {"provider_not_started", "muse_stale_final"} else "provider_unknown"
                    result.target_reason = f"{reason} ({job.backend_name}) for issue #{result.number}, job {job_id}"
            else:
                result.target_reason = f"Local implementation publication deferred: {publication.diagnostic}"
        result.actions.append(result.target_reason)
        result.error = None if result.success else result.target_reason

    def _recover_ci_releases(self, repository: str, slots: ImplementationSlotRepository) -> None:
        store = self._get_local_job_store()
        for number in store.pending_ci_release_numbers(repository):
            if not self._replay_ci_release(store, repository, number, slots):
                logger.warning("Retaining conflicting CI execution for {}#{}", repository, number)

    @staticmethod
    def _replay_ci_release(store: LocalJobStore, repository: str, number: int, slots: ImplementationSlotRepository) -> bool:
        release = store.pending_ci_release(repository, number)
        if release is not None:
            prior = ImplementationOwner(release["owner_kind"], release["owner_number"])
            if not slots.release_superseded_ci_execution(prior, release["owner_incarnation"], number, release["execution_id"], release["job_id"]):
                return False
            store.confirm_ci_release(release["job_id"])
        return True

    def _verified_ci_upgrade(self, store: LocalJobStore, job: LocalJobRecord, claim: RetainedPRRepairClaim, metadata: dict, owner: ImplementationOwner, incarnation: str) -> tuple[CIRouteUpgrade, ReviewRepairRouteDecision] | None:
        """Only the original, never-routed CI offer may acquire a same-thread successor."""
        from .cloud_pr_followup import ci_evidence, verify_correction_history
        from .llm_backend_config import get_llm_config
        from .local_pr_repair_job import local_pr_repair_evidence_identity
        from .pr_automation_guard import assess_pr_automation
        from .pr_processor import ReviewRepairRouteDisposition, _select_recovered_review_repair_route
        from .pr_repair_dispatch import RepairKind

        if owner.kind != "issue" or not job.adopted_specification_id or job.upstream_attempt != job.upstream_incarnation:
            return None
        if job.result_reference or job.invocation_outcome or not claim.failed_check_identities:
            return None
        captured = json.loads(job.invocation_input)
        if not isinstance(captured, dict) or "recovered_origin" in captured:
            return None
        evidence = local_pr_repair_evidence_identity(job.adopted_specification_id, claim.head_sha, claim.base_identity, RepairKind.CI_FAILURE, claim.failed_check_identities)
        if evidence != job.upstream_attempt or evidence != claim.source_evidence_identity or hashlib.sha256(job.invocation_input.encode()).hexdigest() != job.input_identity:
            return None
        expected = {
            "repository": job.repository,
            "pr_number": job.target_number,
            "kind": RepairKind.CI_FAILURE.value,
            "head_repository": claim.head_repository,
            "base_repository": claim.base_repository,
            "head_ref": claim.head_ref,
            "base_ref": claim.base_ref,
            "head_sha": claim.head_sha,
            "base_identity": claim.base_identity,
            "backend_name": job.backend_name,
            "adopted_specification_id": job.adopted_specification_id,
            "implementation_execution_id": job.implementation_execution_id,
            "upstream_attempt": evidence,
            "upstream_incarnation": evidence,
            "source_evidence_identity": evidence,
        }
        if any(captured.get(k) != v for k, v in expected.items()):
            return None
        if get_llm_config(repo_name=job.repository).resolve_backend_type(job.backend_name) != "codex-exec-cloud":
            return None
        ci_evidence(job.repository, claim.head_sha, claim.failed_check_identities)
        if not assess_pr_automation(self.github, job.repository, job.target_number).allowed:
            return None
        route = _select_recovered_review_repair_route(job.repository, metadata, self.github, None, ci=True)
        if (
            route.disposition is not ReviewRepairRouteDisposition.RECOVERED_SYNCHRONOUS
            or not route.recovered_origin.startswith("cloud-publication:")
            or route.evidence is None
            or route.evidence.head_sha != claim.head_sha
            or (route.base_ref, route.base_sha, route.backend_name) != (claim.base_ref, claim.base_identity, job.backend_name)
        ):
            return None
        _, thread, key = route.recovered_origin.split(":", 2)
        source = store.get(key)
        if not source or (source.target_number, source.owner_incarnation, source.adopted_specification_id) != (owner.number, incarnation, job.adopted_specification_id):
            return None
        if source.cloud_predecessor:
            return None
        chain, _, _ = verify_correction_history(store, source, thread)
        if chain.turns:
            return None
        return CIRouteUpgrade(route.recovered_origin, source), route

    def _reconcile_ci_retirement(self, repository: str, candidate: Candidate, slots: ImplementationSlotRepository, owner: ImplementationOwner, explicit_only: bool) -> bool:
        """Recover an interrupted release before deciding whether ordinary PR work may proceed."""
        from .local_job_handoff import LocalJobState

        number = int(candidate.data["number"])
        store = self._get_local_job_store()
        if not self._replay_ci_release(store, repository, number, slots):
            return False
        if explicit_only:
            return True
        job = store.unsettled_pr_repair(repository, number)
        if job is None or job.kind is not LocalJobKind.PR_CI_FAILURE:
            return True
        if job.provider_entered or job.state not in {LocalJobState.PENDING, LocalJobState.RUNNING}:
            return False
        claim = store.get_pr_repair_claim(job.job_id)
        incarnation = slots.owner_incarnation(owner)
        if not claim or not incarnation or job.implementation_execution_id not in slots.active_execution_ids(owner):
            return False

        def identity(metadata: Mapping[str, Any]) -> tuple[str, ...]:
            return tuple(value for side in ("head", "base") for value in (metadata[side]["repo"]["full_name"], metadata[side]["ref"], metadata[side]["sha"]))

        def open_target(pr: Mapping[str, Any]) -> bool:
            return pr.get("number") == number and pr.get("state") == "open" and pr.get("merged") is False and pr.get("merged_at") is None

        def classification(pr: dict) -> tuple[object, ...]:
            # Match the inputs to author, local publication, draft and automation
            # checks. Activity counters and timestamps convey no repair authority.
            from .automation_config import get_author_id
            from .pr_automation_guard import has_pending_pr_label
            from .utils import get_pr_author_login

            user = pr.get("user") or {}
            return (
                get_author_id(pr),
                get_pr_author_login(pr),
                user.get("login"),
                user.get("id"),
                user.get("type"),
                pr.get("body"),
                pr.get("draft"),
                pr.get("mergeable") is False,
                pr.get("commits"),
                has_pending_pr_label(pr.get("labels")),
                pr["head"]["repo"].get("id"),
                pr["base"]["repo"].get("id"),
            )

        metadata = self.github.get_pull_request_metadata_strict(repository, number)
        if not open_target(metadata):
            return False
        current = identity(metadata)
        previous = (claim.head_repository, claim.head_ref, claim.head_sha, claim.base_repository, claim.base_ref, claim.base_identity)
        if not all(isinstance(value, str) and value.strip() == value and value for value in current + previous):
            return False
        if current != identity(candidate.data) or current[0] != repository or current[3] != repository or previous[0] != repository or previous[3] != repository:
            return False

        from .cloud_pr_followup import follows_pr_head

        upgrade = None
        if current == previous:
            try:
                initial_classification = classification(metadata)
                proof = self._verified_ci_upgrade(store, job, claim, metadata, owner, incarnation)
            except Exception:
                return False
            if not proof:
                return False
            upgrade, route = proof
        elif current[:2] == previous[:2] and current[3:] == previous[3:] and follows_pr_head(job):
            return False
        if slots.resolve_owner("pr", metadata, self.github) != owner:
            return False

        prior_state = job.state

        def retire(record: LocalJobRecord) -> bool:
            args = (record, claim, owner.kind, owner.number, incarnation, current[2], current[5])
            if upgrade:
                if record.invocation_input != job.invocation_input or record.input_identity != job.input_identity:
                    return False
                return store.retire_ci_repair(*args, upgrade=upgrade)
            return store.retire_ci_repair(*args)

        def settle() -> bool:
            nonlocal prior_state
            generation = candidate.invalidation_generation
            fence = self.invalidations.latest_processing_claim(ClaimedInvalidation(EntityIdentity(repository, "pr", number), generation)) if generation is not None else nullcontext(True)
            with fence as latest:
                if not latest:
                    return False
                if retire(job):
                    return True
                # A runner refusing entry returns its claim to PENDING without a
                # completion wake. Reconcile once while both fences still hold.
                if job.state is not LocalJobState.RUNNING or not job.execution_incarnation.strip() or not job.runner_owner.strip():
                    return False
                pending = store.unsettled_pr_repair(repository, number)
                if pending is None or pending.state is not LocalJobState.PENDING or pending.job_id != job.job_id or pending.implementation_execution_id != job.implementation_execution_id:
                    return False
                prior_state = pending.state
                return retire(pending)

        # Changed-target retirement must never wait on a provider's CI barrier.
        with ExitStack() as checks:
            if upgrade:
                from .ci_repair_authority import current_ci_failure_authority
                from .pr_processor import _select_recovered_review_repair_route

                authority = checks.enter_context(current_ci_failure_authority(self.github, repository, number, claim.head_sha, recovery_policies=getattr(self.config, "CI_CANCELLATION_RECOVERY", ())))
                if not authority.allowed or not authority.snapshot or authority.head_sha != claim.head_sha or authority.failure_identities != claim.failed_check_identities:
                    return False
                subject = authority.snapshot.subject
                if (subject.repository, subject.pr_number, subject.head_sha) != (repository, number, claim.head_sha):
                    return False
                latest = self.github.get_pull_request_metadata_strict(repository, number)
                try:
                    if not open_target(latest) or identity(latest) != current or classification(latest) != initial_classification:
                        return False
                except (AttributeError, KeyError, TypeError, ValueError):
                    return False
                verified = _select_recovered_review_repair_route(repository, latest, self.github, None, ci=True)
                if verified != route:
                    return False
            if not slots.release_superseded_ci_execution(owner, incarnation, number, job.implementation_execution_id, job.job_id, settle, upgrade=upgrade):
                return False
        store.confirm_ci_release(job.job_id)
        _record_pr_stage_result(
            number,
            "pr.repair-delegation",
            f"pr#{number} local repair admission",
            Outcome.DEFERRED,
            {
                "effect": "local-pr-repair-admission",
                "admission_status": "superseded",
                "job_id": job.job_id,
                "backend": job.backend_name,
                "repair_kind": claim.repair_kind,
                "reason": "CI_ORIGIN_UPGRADED" if upgrade else "Authoritative PR head/base changed before provider entry",
                "provider_started": False,
                "prior_state": prior_state.value,
                "prior_head": claim.head_sha,
                "current_head": current[2],
            },
        )
        return True

    def _retire_superseded_pending_pr_repair(self, repo_name: str, job: LocalJobRecord, slots: ImplementationSlotRepository) -> bool:
        """Release only an unentered stale claim before normal PR re-evaluation."""
        from .local_job_handoff import LocalJobKind, LocalJobState
        from .pr_local_job_runtime import read_conflict_repair_metadata

        if job.repository != repo_name or job.state is not LocalJobState.PENDING or job.provider_entered or job.execution_incarnation:
            return False
        store = self._get_local_job_store()
        claim = store.get_pr_repair_claim(job.job_id)
        if claim is None:
            return False
        try:
            metadata = read_conflict_repair_metadata(self.github, repo_name, job.target_number) if job.kind is LocalJobKind.PR_MERGE_CONFLICT else self.github.get_pull_request_metadata_strict(repo_name, job.target_number)
            head, base = metadata.get("head") or {}, metadata.get("base") or {}
            current = ((head.get("repo") or {}).get("full_name"), head.get("ref"), head.get("sha"), (base.get("repo") or {}).get("full_name"), base.get("ref"), base.get("sha") or base.get("identity"))
            retained = (claim.head_repository, claim.head_ref, claim.head_sha, claim.base_repository, claim.base_ref, claim.base_identity)
            if not all(current) or not all(retained) or current == retained:
                return False

            from .cloud_pr_followup import follows_pr_head

            if current[:2] == retained[:2] and current[3:] == retained[3:] and follows_pr_head(job):
                return False
        except Exception:
            return False
        reason = "Retired unentered local PR repair because authoritative PR head/base changed"
        if not store.settle_unentered_pr_repair(job, reason):
            return False
        slots.finish_execution_by_id(job.implementation_execution_id)
        _record_pr_stage_result(
            job.target_number,
            "pr.repair-delegation",
            f"pr#{job.target_number} local repair admission",
            Outcome.DEFERRED,
            {"effect": "local-pr-repair-admission", "admission_status": "superseded", "job_id": job.job_id, "backend": job.backend_name, "repair_kind": claim.repair_kind, "reason": reason, "provider_started": False},
        )
        return True

    def _complete_explicit_local_pr_repair(self, repo_name: str, result: CandidateProcessingResult) -> None:
        """Wake and observe only the durable PR job accepted by ``--only``."""
        from .pr_local_job_runtime import build_pr_local_job_adapters, build_pr_repair_finalizer

        repair = result.repair_result
        handoff = repair.local_handoff if repair is not None else None
        if handoff is None:
            return
        store = self._get_local_job_store()
        job = store.get(handoff.job_id)
        if job is None or job.repository != repo_name or job.target_number != result.number or job.kind not in {LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_MERGE_CONFLICT} or job.implementation_execution_id != handoff.implementation_execution_id:
            raise RuntimeError("Accepted local PR repair job does not match the explicit target")
        slots = self._get_implementation_slots(repo_name)

        def wake_published_head(repository: str, number: int, head_sha: str) -> bool:
            if repository != repo_name or number != result.number or not head_sha:
                return False
            try:
                transition = self.invalidations.invalidate_with_transition(EntityIdentity(repository, "pr", number))
                self.review_adjudications.mark_unavailable(repository, number, f"PR repair published {head_sha}")
            except Exception:
                logger.opt(exception=True).error(f"Could not retain explicit PR #{number} publication invalidation")
                return False
            if transition.accepted and self._loop is not None and self._invalidation_wake_event is not None:
                self._loop.call_soon_threadsafe(self._invalidation_wake_event.set)
            return transition.accepted

        finalizer = build_pr_repair_finalizer(self.github, store, wake_published_head, slots)
        runner = LocalJobRunner(
            store,
            self.invocation_gate,
            repository=repo_name,
            capacity=1,
            adapters=build_pr_local_job_adapters(self.github, self.config, store),
            completion_wake=lambda completed: finalizer.finalize(completed.job_id),
            job_ids=frozenset({job.job_id}),
        )
        try:
            runner.poll()
            while runner.active_count():
                time.sleep(0.1)
            runner.recover_unsettled()
            runner.wake_downstream()
        finally:
            runner.close(wait=True)
        current = store.get(job.job_id)
        if current is None:
            raise RuntimeError("Accepted local PR repair job disappeared")
        publication = finalizer.finalize(job.job_id)
        candidate_sha = str(getattr(publication, "candidate_sha", ""))
        artifact = store.get_execution_result_artifact(job.job_id, current.execution_incarnation)
        if artifact is not None:
            try:
                from .pr_processing_evidence import restore_editing_invocations
                from .pr_repair_workspace import PRRepairWorkspaceProducer

                verified = PRRepairWorkspaceProducer(store).revalidate_result(current, artifact, candidate_sha=candidate_sha)
                restore_editing_invocations(verified.manifest.editing_invocations)
            except Exception:
                logger.opt(exception=True).warning("Could not project retained editing evidence for local PR repair {}", job.job_id)
        from .pr_repair_dispatch import PRRepairResult, RepairDisposition, RepairFactState

        publication_disposition = getattr(getattr(publication, "disposition", None), "value", "")
        if publication_disposition == "published":
            result.repair_result = PRRepairResult(
                RepairDisposition.APPLIED,
                tuple(result.actions),
                "Exact local PR repair candidate was published; fresh PR validation remains required",
                attempt_started=True,
                receipt_state=RepairFactState.AVAILABLE,
                receipt=job.job_id,
                resulting_head_state=RepairFactState.AVAILABLE,
                resulting_head=candidate_sha,
                synchronization_state=RepairFactState.AVAILABLE,
                synchronized=True,
                repository=repo_name,
                pr_number=int(result.number or 0),
                input_head=handoff.input_head,
                local_handoff=handoff,
            )
        result.target_outcome = ExplicitTargetOutcome.DEFERRED
        result.success = False
        result.target_reason = f"Local PR repair job {job.job_id} is {current.state.value}; fresh PR validation remains required"
        if current.diagnostic and publication_disposition != "published":
            result.target_reason += f": {current.diagnostic}"
        result.actions.append(result.target_reason)
        result.error = None

    async def _reconcile_open_github_entities(self, repo_name: str) -> None:
        """One attempt at recovery through the normal invalidation path.

        Enumeration observations never complete or clean an entity. They only
        mark its stable identity dirty; workers subsequently perform the same
        strict current-state fetch and eligibility decision used for webhooks.
        Consequently, a webhook arriving after an older enumeration observation
        cannot be cleared by reconciliation. A malformed or incomplete page
        fails the whole operation (see ``get_open_entities_strict``), so a
        caller never advertises recovery as complete from a partial result.
        """
        self.startup_reconciled = False
        self.startup_reconciliation_error = None
        try:
            observation_revision = self.open_target_observations.revision()
            entities = await asyncio.to_thread(self.github.get_open_entities_strict, repo_name)
            open_issue_numbers = {issue.number for issue in entities.issues}
            for issue in entities.issues:
                not_before = issue_stabilization_deadline(issue.created_at) if issue.created_at is not None else None
                await self.invalidate_entity(repo_name, "issue", issue.number, not_before=not_before)
            # Webhooks are not an event log. A lane target may have closed or
            # been reparented while the daemon was offline and therefore be
            # absent from the open enumeration; explicitly re-authorize every
            # such durable target so stale eligibility cannot survive restart.
            for number in self.issue_stage_routing.targets(repo_name):
                if number not in open_issue_numbers:
                    await self.invalidate_entity(repo_name, "issue", number)
            for number in entities.pull_requests:
                await self.invalidate_entity(repo_name, "pr", number)
            from .specification_work_state import WorkStateStore

            product_bindings = await asyncio.to_thread(WorkflowPrBindingRepository(repo_name).registered_product_prs)
            if product_bindings:
                work = WorkStateStore()
                for role in product_bindings:
                    if role.pr_number is not None and role.pr_number not in entities.pull_requests and len(role.members) == 1:
                        state = await asyncio.to_thread(work.work, repo_name, role.members[0])
                        if state.terminal is None:
                            await self.invalidate_entity(repo_name, "pr", role.pr_number)
            # A publication interrupted before confirmation remains a durable
            # targeted obligation even if an enumeration implementation omits
            # it. The subsequent PR worker always performs a fresh strict read.
            for number in self.review_adjudications.store.tracked_prs(repo_name):
                if number not in entities.pull_requests:
                    await self.invalidate_entity(repo_name, "pr", number)
        except BaseException as exc:
            self.startup_reconciliation_error = f"{type(exc).__name__}: {exc}"
            self.open_target_observations.fail(self.startup_reconciliation_error)
            logger.opt(exception=True).error(f"Startup GitHub reconciliation failed for {repo_name}: {exc}")
            raise
        self.open_target_observations.complete(
            [OpenTarget("issue", issue.number, created_at=issue.created_at or "") for issue in entities.issues] + [OpenTarget("pr", number) for number in entities.pull_requests],
            observation_revision,
        )
        logger.info(f"Startup GitHub reconciliation completed for {repo_name}: " f"{len(entities.issues)} Issues and {len(entities.pull_requests)} PRs invalidated")

    def _registered_planning_bindings(self, repo_name: str):
        """Read retained pairs and exact confirmed roles, never repository listings."""
        for pair in SpecificationPairStore().list_for_implementation(repo_name):
            binding_store = WorkflowPrBindingRepository(pair.specification.canonical_name)
            yield from binding_store.active_registered_planning_prs(repo_name)

    def _planning_pr_role_consumer(self, repo_name: str) -> PlanningPrRoleConsumer:
        consumer = self._planning_pr_role_consumers.get(repo_name.casefold())
        if consumer is None:
            consumer = PlanningPrRoleConsumer(PlanningPrRoleHandoffStore(repo_name))
            self._planning_pr_role_consumers[repo_name.casefold()] = consumer
        return consumer

    def current_planning_pr_observations(self, repo_name: str, role: str) -> tuple[PlanningPrObservation, ...]:
        """Expose work already accepted by the production registered-role consumer."""
        return self._planning_pr_role_consumer(repo_name).current(role)

    async def next_planning_pr_observation(self, role: str, repo_name: Optional[str] = None) -> PlanningPrObservation:
        """Receive the current durable observation for a registered role."""
        selected = repo_name or self.config.repo_name
        consumer = self._planning_pr_role_consumers.get(selected.casefold()) if selected else None
        if consumer is None and repo_name is None and len(self._planning_pr_role_consumers) == 1:
            consumer = next(iter(self._planning_pr_role_consumers.values()))
        if consumer is None:
            if not selected:
                raise RuntimeError("planning PR consumer repository is unavailable")
            consumer = self._planning_pr_role_consumer(selected)
        return await consumer.receive(role)

    def acknowledge_planning_pr_observation(self, observation: PlanningPrObservation) -> bool:
        """Acknowledge only the exact revision accepted by its role consumer."""
        return self._planning_pr_role_consumer(observation.implementation_repository).acknowledge(observation)

    def current_specification_occurrence(self, repo_name: str, ticket: "CandidateTicket") -> PlanningPrObservation | None:
        identity = ticket.identity
        for seen in self.current_planning_pr_observations(repo_name, "specification"):
            if (seen.binding_id, seen.head_sha, seen.revision, seen.delivery_id) == (identity.binding_id, identity.head_sha, identity.observation_revision, identity.delivery_id):
                return seen
        return None

    async def _progress_registered_planning_prs(self, repo_name: str) -> None:
        await self._reconcile_registered_planning_prs(repo_name, progression=_SpecificationProgression())

    async def _reconcile_registered_planning_prs(self, repo_name: str, *, binding_id: str | None = None, progression: _SpecificationProgression | None = None) -> PlanningPrObservation | None:
        """Refresh observations. The periodic pass also drives each eligible occurrence."""
        from .specification_merge_runtime import claim_specification_progression
        from .specification_repository import workflow_repository_read_client

        selection = self._specification_selection
        if selection and (repo_name, binding_id) != (selection.binding.implementation_repository, selection.binding.binding_id):
            raise ValueError("Refresh is outside the selected specification PR")
        consumer = self._planning_pr_role_consumer(repo_name)
        token = consumer.begin_refresh(binding_id)
        if selection:
            await asyncio.to_thread(selection.require_current)
            bindings = {selection.binding.binding_id: selection.binding}
        else:
            try:
                bindings = await asyncio.to_thread(lambda: {b.binding_id: b for b in self._registered_planning_bindings(repo_name)})
            except Exception as exc:
                logger.opt(exception=True).warning("Could not enumerate registered planning PRs for {}: {}", repo_name, exc)
                bindings = {}
        consumer.withdraw_missing(set(bindings), token)
        if not bindings:
            return None
        observations = PlanningPrObservationStore(repo_name)

        def observe(binding: WorkflowPrBinding) -> PlanningPrObservation | None:
            with workflow_repository_read_client(self.github, binding.repository) as planning:
                observer = PlanningPrObserver(planning, observations, self.planning_pr_observation_consumer or consumer.store.accept)
                snapshot = observer.read(binding, expected_head=selection.head if selection else None)
                if self.is_draining:
                    return None
                if selection:
                    selection.require_current()
                return consumer.deliver(observer, snapshot, token)

        async def refresh(binding: WorkflowPrBinding) -> PlanningPrObservation | None:
            key = binding.binding_id
            if self.is_draining or not consumer.owns_refresh(key, token):
                return None
            try:
                seen = await asyncio.to_thread(observe, binding)
            except Exception as exc:
                if selection:
                    raise
                logger.opt(exception=True).warning("Could not observe registered planning PR {}#{} ({}): {}", binding.repository, binding.pr_number, key, exc)
                seen = None
            if self.planning_pr_observation_consumer is not None or not consumer.owns_refresh(key, token):
                return None
            return consumer.refresh(key, seen)

        if binding_id is not None:
            fresh = await refresh(bindings[binding_id]) if binding_id in bindings else None
            if not consumer.owns_refresh(binding_id, token):
                raise ValueError("A newer planning PR refresh superseded this decision")
            return fresh

        if progression is None:
            for binding in bindings.values():
                await refresh(binding)
            return None

        # Each worker takes the next binding as soon as it finishes. No batch
        # barrier between a durable handoff and that occurrence's decision.
        remaining = iter(bindings.values())

        async def worker() -> None:
            for binding in remaining:
                if self.is_draining:
                    return
                try:
                    if binding.purpose == "specification":
                        with claim_specification_progression(binding) as claimed:
                            if not claimed:
                                continue
                            current = await refresh(binding)
                            if current and not self.is_draining:
                                await self._advance_registered_specification_merges(repo_name, occurrence=current, progression=progression)
                    else:
                        await refresh(binding)
                except Exception as exc:
                    logger.opt(exception=True).warning("Planning PR {}#{} awaits retry: {}", binding.repository, binding.pr_number, exc)

        async with asyncio.TaskGroup() as group:
            for _ in range(min(PLANNING_PR_WORKERS, len(bindings))):
                group.create_task(worker())
        return None

    async def _discover_changed_submissions(self, repository: str) -> None:
        from .managed_issue_intake import ManagedIssueIntake

        intake = await asyncio.to_thread(ManagedIssueIntake)
        after, through = await asyncio.to_thread(intake.polling_window, repository, datetime.now(timezone.utc))
        rows = await asyncio.to_thread(intake.changed, self.github, repository, after, through)
        for number, native_id, stamp in rows:
            await self.invalidate_entity(repository, "issue", number, delivery_id=f"specification-intake:{native_id}:{stamp}", event_type="specification-intake", action="observed")
        await asyncio.to_thread(intake.polled, repository, through)

    async def _advance_managed_specifications(self, repo_name: str) -> None:
        """Resume durable accepted specification submissions, never product dispatch."""
        from .managed_specification_workflow import ManagedSpecificationWorkflow

        workflow = await asyncio.to_thread(ManagedSpecificationWorkflow, self.github, self.config)
        plans = await asyncio.to_thread(workflow.plans.unfinished_publications, repo_name)
        for plan in plans:
            if self.is_draining:
                return
            try:
                progress = await self._run_local_critical("accepted specification drafting", workflow.advance, plan, skip_unentered_on_drain=True)
                if self.is_draining:
                    return
                for group in progress.groups:
                    if group.status in {"blocked", "deferred", "decision_required"}:
                        logger.info("Specification for {} members {} is {}: {}", repo_name, group.members, group.status, group.detail)
            except Exception as exc:
                logger.warning("Managed specification {}#{} awaits reconciliation: {}", repo_name, plan.root.issue, exc)

    async def _reconcile_managed_families(self, repo_name: str) -> set[int]:
        """Reevaluate product lanes from durable family/adoption evidence without drafting."""
        from .managed_family import ManagedFamilyStore
        from .managed_family_admission import complete_managed_family
        from .managed_specification_workflow import route_managed_family

        routed_members: set[int] = set()
        if self.is_draining:
            return routed_members
        try:
            plans = await asyncio.to_thread(lambda: ManagedFamilyStore().active(repo_name))
        except Exception as exc:
            logger.warning("Managed family enumeration for {} remains pending: {}", repo_name, exc)
            return routed_members
        for plan in plans:
            if self.is_draining:
                break
            try:
                terminal_family = await asyncio.to_thread(route_managed_family, self, plan, repo_name)
                if self.is_draining:
                    break
                routed_members.update(plan.member_numbers)
                if terminal_family:
                    await asyncio.to_thread(complete_managed_family, self.github, repo_name, plan.root.issue)
            except Exception as exc:
                logger.warning("Managed family {}#{} awaits reconciliation: {}", repo_name, plan.root.issue, exc)
        return routed_members

    async def _advance_registered_specification_merges(self, repo_name: str, *, occurrence: PlanningPrObservation | None = None, progression: _SpecificationProgression | None = None) -> None:
        """Advance only the handed-off occurrence when called by a progression worker."""
        scope = progression or _SpecificationProgression()
        offers = (occurrence,) if occurrence else self.current_planning_pr_observations(repo_name, "specification")
        for observation in offers:
            try:
                await self._advance_registered_specification_occurrence(repo_name, observation, scope)
            except Exception as exc:
                logger.warning("Registered specification merge for {}#{} remains pending: {}", observation.repository, observation.pr_number, exc)

    async def _advance_registered_specification_occurrence(self, repo_name: str, observation: PlanningPrObservation, progression: _SpecificationProgression | None = None) -> "AdoptionOutcome | CandidateResult":
        """Advance one current handoff through the normal review and merge authority."""
        from .managed_family import ManagedFamilyStore
        from .specification_adoption import AdoptionOutcome, SpecificationAdoptionService
        from .specification_candidates import PublishedPass
        from .specification_merge import SpecificationMergeService
        from .specification_merge_runtime import claim_specification_family, specification_candidates_for_pair
        from .specification_work_state import WorkStateStore

        scope = progression or _SpecificationProgression()
        work = await asyncio.to_thread(WorkStateStore)
        registered = await asyncio.to_thread(work.specification, observation.binding_id)
        if registered is None or registered.pair.implementation.canonical_name.casefold() != repo_name.casefold():
            return AdoptionOutcome("pending", observation.binding_id, "No matching registered specification operation")
        review = registered.state not in {"adopted", "withdrawn", "rejected"} and observation.state == "open" and await asyncio.to_thread(work.possible_spec_merge, observation.binding_id) is None
        plan = await asyncio.to_thread(ManagedFamilyStore(work).for_issue, repo_name, registered.binding.members[0]) if review else None
        guard = scope.families.setdefault(plan.plan_id, asyncio.Lock()) if plan else nullcontext()
        async with guard:
            family = claim_specification_family(repo_name, plan.root.issue) if plan and plan.tracking else nullcontext(True)
            with family as claimed:
                if not claimed:
                    return AdoptionOutcome("pending", observation.binding_id, "Another progression is active for this specification family")
                if self.is_draining or observation not in self.current_planning_pr_observations(repo_name, "specification"):
                    return AdoptionOutcome("pending", observation.binding_id, "The registered specification observation is no longer current")
                candidates = await asyncio.to_thread(specification_candidates_for_pair, self.github, registered.pair)
                published = None
                if plan:
                    assessment = await candidates.assess_for_merge(self, observation)
                    if isinstance(assessment, PublishedPass):
                        published = assessment
                    elif assessment.status != "ready" or assessment.ticket is None:
                        logger.info("Specification review for {}#{} is {}: {}", observation.repository, observation.pr_number, assessment.status, assessment.detail)
                        return assessment
                service = SpecificationMergeService(SpecificationAdoptionService(candidates, work))
                if published is None:
                    result = await service.advance(self, observation)
                else:
                    result = await service.advance(self, observation, published=published)
                    if result.status == "adopted":
                        # Only acknowledge the exact occurrence authorized inside the sender.
                        settled = await asyncio.to_thread(work.specification, observation.binding_id)
                        if settled and settled.ticket:
                            observation = self.current_specification_occurrence(repo_name, settled.ticket) or observation
                if result.status in {"adopted", "withdrawn", "rejected"}:
                    self.acknowledge_planning_pr_observation(observation)
                    if result.status == "adopted" and registered.state != "adopted":
                        logger.info("Specification adoption for {}#{} at {}: {}", observation.repository, observation.pr_number, result.revisions[0].commit, result.reason)
                        self.notify_pr_merged_or_closed()
                elif result.reason:
                    logger.info("Specification merge for {}#{} remains {}: {}", observation.repository, observation.pr_number, result.status, result.reason)
                return result

    async def _reconcile_terminal_specification_cleanup(self, repo_name: str) -> None:
        """Resume terminal effects even when the product Issue is already closed."""
        from .managed_no_change import recover_managed_no_change
        from .managed_work_settlement import ManagedWorkSettlementService
        from .specification_cleanup import SpecificationCleanupService
        from .specification_work_state import WorkStateStore
        from .workflow_pr_binding import WorkflowPrPurpose

        try:
            await asyncio.to_thread(recover_managed_no_change, self.github, repo_name)
        except Exception as exc:
            logger.warning("Could not recover managed no-change verification for {}: {}", repo_name, exc)
        try:
            work = await asyncio.to_thread(WorkStateStore)
            terminal = await asyncio.to_thread(work.terminal_work, repo_name)
            if not terminal:
                return
            service = await asyncio.to_thread(SpecificationCleanupService, self.github)
            coordinator = ManagedWorkSettlementService(self.github, cleanup=service)
            observations = {item.binding_id: item for item in self.current_planning_pr_observations(repo_name, WorkflowPrPurpose.CANCELLATION_CLEANUP.value)}
        except Exception as exc:
            logger.warning("Could not enumerate terminal specification cleanup for {}: {}", repo_name, exc)
            return
        for item in terminal:
            try:
                progress = await asyncio.to_thread(service.store.by_work, repo_name, item.issue_number)
                observation = observations.get(progress.binding_id) if progress else None
                result = await asyncio.to_thread(coordinator.advance, repo_name, item.issue_number, observation)
                cleanup = result.cleanup
                if observation and cleanup and cleanup.settled and cleanup.record and cleanup.record.binding_id == observation.binding_id:
                    self.acknowledge_planning_pr_observation(observation)
                if not result.workflow_settled:
                    logger.info("Managed terminal effects for {}#{} remain pending: {}", repo_name, item.issue_number, result.reason or (cleanup.reason if cleanup else "awaiting a terminal decision"))
            except Exception as exc:
                logger.warning("Specification cleanup for {}#{} remains pending: {}", repo_name, item.issue_number, exc)

    async def _reconcile_adopted_specification_mirrors(self, repo_name: str) -> None:
        from .adopted_specification_mirror import reconcile_adopted_specification_mirrors

        await self._run_local_critical("adopted specification display", reconcile_adopted_specification_mirrors, self.github, repo_name, skip_unentered_on_drain=True)

    async def _specification_display_loop(self, repo_name: str) -> None:
        while not self.is_draining:
            try:
                await self._reconcile_adopted_specification_mirrors(repo_name)
            except Exception as exc:
                logger.warning("Adopted specification display reconciliation pending for {}: {}", repo_name, type(exc).__name__)
            if self.is_draining:
                return
            await asyncio.sleep(MAINTENANCE_INTERVAL_SECONDS)

    async def _specification_progression_loop(self, repo_name: str) -> None:
        """Drive registered specification work independently of product dispatch.

        A dedicated periodic wait avoids consuming the product producer's wake.
        The existing observation, ticket, and adoption stores remain the handoff;
        a restart does not need an in-memory notification to recover either lane.
        """
        from .specification_repository import reuse_workflow_read_auth

        while not self.is_draining:
            with reuse_workflow_read_auth():
                for operation in (
                    self._discover_changed_submissions,
                    self._progress_registered_planning_prs,
                    self._advance_managed_specifications,
                ):
                    if self.is_draining:
                        return
                    try:
                        await operation(repo_name)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.opt(exception=True).warning("Specification progression {} for {} awaits retry: {}", operation.__name__, repo_name, exc)
            if self.is_draining:
                return
            await asyncio.sleep(MAINTENANCE_INTERVAL_SECONDS)

    async def _discover_unregistered_pull_requests(self, repo_name: str) -> None:
        """Use the listing only to discover identities for the strict PR worker."""
        pulls = await self._run_local_critical(
            "periodic open PR discovery",
            self.github.get_open_pull_requests_strict,
            repo_name,
            skip_unentered_on_drain=True,
        )
        if self.is_draining:
            return
        numbers = []
        for pr in pulls:
            number = pr.get("number")
            if type(number) is not int or number <= 0:
                raise ValueError("GitHub open PR listing contained an invalid PR number")
            numbers.append(number)
        for number in dict.fromkeys(numbers):
            if self.is_draining:
                return
            if not self.open_target_observations.contains("pr", number):
                try:
                    await self.invalidate_entity(repo_name, "pr", number, undiscovered_pr_only=True)
                finally:
                    # A post-insert failure must not strand a committed dirty row.
                    if self._invalidation_wake_event is not None:
                        self._invalidation_wake_event.set()

    async def _producer_loop(self, repo_name: str) -> None:
        """Run product dispatch and maintenance without awaiting specification review."""
        logger.info("Producer started")
        get_trace_logger().log("System", "Producer started", details={"repo_name": repo_name})

        # Check closed branch once at start (as per original run method)
        if not await self._run_local_critical("startup closed-branch reconciliation", self._check_and_handle_closed_branch, repo_name):
            logger.info("Closed item handled on startup, continuing to producer loop")
            get_health_monitor().record_event("producer_startup", "closed item handled on startup", repo_name)

        iteration = 0
        next_pr_discovery = time.monotonic() + OPEN_PR_DISCOVERY_INTERVAL_SECONDS
        while not self.is_draining:
            try:
                iteration += 1
                if self._claim_local_job_workspace_reclamation():
                    from .local_job_workspace_cleanup import reclaim_finalized_workspaces

                    try:
                        await self._run_local_critical(
                            "local job workspace reclamation",
                            reclaim_finalized_workspaces,
                            self._get_local_job_store(),
                            repo_name,
                        )
                    except Exception as exc:
                        # The claimed deadline intentionally remains advanced:
                        # report the failed opportunity, then let unrelated
                        # producer maintenance run and retry on the next cycle.
                        logger.opt(exception=True).error("Local job workspace reclamation failed: {}", exc)

                    if self.is_draining:
                        return

                if self.startup_reconciled and time.monotonic() >= next_pr_discovery:
                    try:
                        await self._discover_unregistered_pull_requests(repo_name)
                    except Exception as exc:
                        logger.warning("Periodic open PR discovery for {} awaits retry: {}", repo_name, type(exc).__name__)
                    next_pr_discovery = time.monotonic() + OPEN_PR_DISCOVERY_INTERVAL_SECONDS
                    if self.is_draining:
                        return

                heartbeat("producer:check-updates", f"iteration {iteration}")
                # Terminal settlement may recover product no-change verification.
                # Keep that product work out of specification progression.
                await self._reconcile_terminal_specification_cleanup(repo_name)
                routed_members = await self._reconcile_managed_families(repo_name)
                if routed_members:
                    await self._run_local_critical(
                        "adopted Issue implementation dispatch",
                        partial(self.pump_issue_implementation_lane, managed_members=routed_members, max_items=len(routed_members)),
                        repo_name,
                        skip_unentered_on_drain=True,
                    )
                # Check updates
                await self._run_local_critical("update check", check_for_updates_and_restart)
                if self.is_draining:
                    return

                heartbeat("producer:maintenance-sleep", f"{MAINTENANCE_INTERVAL_SECONDS}s")
                await self._sleep_or_wake(MAINTENANCE_INTERVAL_SECONDS)

            except asyncio.CancelledError:
                logger.info("Producer loop cancelled")
                get_health_monitor().record_event("producer_exit", "cancelled", f"iteration {iteration}")
                raise
            except Exception as e:
                logger.opt(exception=True).error(f"Error in producer loop: {e}")
                get_health_monitor().record_event("producer_error", f"{type(e).__name__}: {e}", f"iteration {iteration}")
                if self.is_draining:
                    return
                await asyncio.sleep(60)  # Sleep on error

    async def _invalidation_loop(self, repo_name: str) -> None:
        """Consume durable invalidations promptly, including delayed Issue work."""
        self._invalidation_wake_event = asyncio.Event()
        wake = self._invalidation_wake_event
        stop_reader = threading.Event()
        residual: Optional[asyncio.Task[None]] = None
        watches: Optional[asyncio.Task[int]] = None
        try:
            while True:
                # Clear first: arrivals and reader completion during this pass
                # remain observable before the next wait.
                wake.clear()
                if residual is not None and residual.done():
                    residual.result()
                    residual = None
                if residual is None:
                    due = await asyncio.to_thread(self.invalidations.seconds_until_next_ci_correlation, repo_name)
                    if due is not None and due <= 0:
                        residual = asyncio.create_task(self._drain_ci_webhooks(repo_name, stop_reader), name="github-ci-correlations")
                        residual.add_done_callback(lambda _task: wake.set())
                # Known PRs, including arrivals during the network read, never
                # wait for the residual task or its origin-wide governor permit.
                await AutomationEngine._promote_ci_batches(self.invalidations, repo_name)
                if watches is not None and watches.done():
                    watches.result()
                    watches = None
                if watches is None and await asyncio.to_thread(self.invalidations.ci_watch_due, repo_name):
                    watches = asyncio.create_task(asyncio.to_thread(self._promote_ci_watches, repo_name, stop_reader), name="github-ci-watches")
                    watches.add_done_callback(lambda _task: wake.set())
                await self._enqueue_pending_invalidations(repo_name)
                delay = await asyncio.to_thread(self.invalidations.seconds_until_next_ready, repo_name)
                # A running reader owns the due watch clock until its completion
                # wakes us. Webhook batches must still fire during the read.
                deadline = self.invalidations.seconds_until_next_ci if watches is None else self.invalidations.seconds_until_next_ci_webhook
                ci_delay = await asyncio.to_thread(deadline, repo_name, include_correlations=residual is None)
                if ci_delay is not None:
                    delay = ci_delay if delay is None else min(delay, ci_delay)
                try:
                    if delay is None:
                        await wake.wait()
                    else:
                        await asyncio.wait_for(wake.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            # Cancelling asyncio.to_thread cannot stop a transmitted read.
            # Keep the reader owned through its real return and settlement,
            # refuse unsent reads, and do not claim another SHA during close.
            stop_reader.set()
            readers = [reader for reader in (residual, watches) if reader is not None]
            finished = asyncio.gather(*readers, return_exceptions=True)
            while not finished.done():
                try:
                    await asyncio.shield(finished)
                except asyncio.CancelledError:
                    continue
            for result in finished.result():
                if isinstance(result, BaseException):
                    raise result

    def _promote_ci_watches(self, repo_name: str, stop_reader: threading.Event) -> int:
        """A timer can suppress admission, never authorize an effect."""
        from .dispatch_claim_store import DispatchIdentity, get_dispatch_claim_store
        from .github_ci_observer import ci_read_phase, is_current_ci_observation
        from .pr_review_cycle import PrReviewCycleRepository
        from .pr_review_effects import ReviewEffectRepository
        from .util.github_action import _check_github_actions_status, ci_watch_fingerprint, ci_watch_pr_identity, settled_ci_dispatch

        def needs_recovery(number: int) -> bool:
            if get_pending_work_store(repo_name).has_pending_entity(f"pr:{number}") or ReviewEffectRepository(repo_name).has_unfinished_effect(number):
                return True
            cycle = PrReviewCycleRepository(repo_name).snapshot(number)
            return bool(cycle.pending_effect or cycle.active_claim or cycle.retry_not_before)

        def observe(number: int, head: str, paired: bool) -> Optional[str]:
            try:
                if paired and get_dispatch_claim_store().accepted_run_id(DispatchIdentity(repo_name, number, head, "ci.yml")) is None:
                    return None
                if needs_recovery(number):
                    return None
                with cancel_github_reads_when(lambda _context: stop_reader.is_set()), ci_read_phase("ci-watch"):
                    pr = self.github.get_pull_request_metadata_strict(repo_name, number)
                    if pr.get("number") != number or pr["head"]["sha"] != head or ci_watch_pr_identity(repo_name, pr) is None:
                        return None
                    checks = _check_github_actions_status(repo_name, pr, self.config, self.github)
                    fingerprint = ci_watch_fingerprint(repo_name, pr, checks)
                    if not fingerprint or needs_recovery(number) or (paired and not settled_ci_dispatch(checks)):
                        return None
                    if checks.observation is None or not is_current_ci_observation(checks.observation):
                        return None
                    return fingerprint
            except Exception as exc:
                # The ordinary worker owns authoritative retirement and retry policy.
                logger.warning(f"CI watch needs reevaluation repository={repo_name} pr={number} error={type(exc).__name__}")
                return None

        return self.invalidations.promote_due_ci_watches(repo_name, observe=observe, stopping=stop_reader.is_set)

    async def _claude_followup_recovery_loop(self, repo_name: str) -> None:
        """Re-enter authoritative PR evaluation when retained quota waits mature."""
        store = get_claude_followup_wait_store()
        assert self._shutdown_event is not None
        while not self._shutdown_event.is_set():
            try:
                due_prs = await asyncio.to_thread(store.due_prs, repo_name)
                for pr_number in due_prs:
                    evaluation_started = time.time()
                    raw_pr = await asyncio.to_thread(self.github.get_pull_request_metadata_strict, repo_name, pr_number)
                    pr_data = self.github.get_pr_details(raw_pr)
                    if str(pr_data.get("state") or raw_pr.get("state") or "").lower() == "closed":
                        await asyncio.to_thread(store.retire_obsolete_pr_work, repo_name, pr_number, evaluation_started)
                        continue
                    result = await self._run_local_critical(
                        f"Claude follow-up recovery for PR #{pr_number}",
                        partial(
                            self._process_single_candidate,
                            origin="claude-followup-quota-recovery",
                        ),
                        repo_name,
                        Candidate(type="pr", data=pr_data, priority=0),
                    )
                    if result.success and not result.error and result.outcome is PRProcessingOutcome.SUCCESS:
                        await asyncio.to_thread(store.retire_obsolete_pr_work, repo_name, pr_number, evaluation_started)
                next_due = await asyncio.to_thread(store.next_due_at, repo_name)
                delay = 60.0 if next_due is None else max(1.0, next_due - time.time())
            except Exception as exc:
                logger.opt(exception=True).error("Claude follow-up recovery failed repository={}: {}", repo_name, exc)
                delay = 60.0
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _drain_ci_webhooks(self, repo_name: str, stop_requested: Optional[threading.Event] = None) -> None:
        """Drain residuals once; the daemon promotes known work independently."""
        while stop_requested is None or not stop_requested.is_set():
            sha = await asyncio.to_thread(self.invalidations.claim_ci_correlation, repo_name)
            if sha is None:
                break
            if stop_requested is not None and stop_requested.is_set():
                await asyncio.to_thread(self.invalidations.release_ci_correlation, repo_name, sha, retry_after=0)
                break
            try:
                with cancel_github_reads_when(lambda _context: stop_requested.is_set()) if stop_requested is not None else nullcontext():
                    numbers = await asyncio.to_thread(self.github.get_pull_request_numbers_for_commit, repo_name, sha)
            except Exception as exc:
                logger.warning(f"CI correlation pending repository={repo_name} sha={sha[:12]} error={type(exc).__name__}")
                await asyncio.to_thread(self.invalidations.release_ci_correlation, repo_name, sha)
                break
            completed = await asyncio.to_thread(self.invalidations.finish_ci_correlation, repo_name, sha, numbers)
            if completed:
                logger.info(f"CI correlation complete repository={repo_name} sha={sha[:12]} targets={len(numbers)}")
                # These targets are known now. Notify before the same reader
                # can block on another SHA, not only when its whole drain ends.
                if stop_requested is not None and self._invalidation_wake_event is not None:
                    self._invalidation_wake_event.set()
            else:
                logger.info(f"CI correlation superseded repository={repo_name} sha={sha[:12]}; retained for reevaluation")
                # A sustained burst may already have exhausted the bounded
                # quiet window. Service ready PRs before retrying this SHA.
                break
        await AutomationEngine._promote_ci_batches(self.invalidations, repo_name)

    @staticmethod
    async def _promote_ci_batches(invalidations: DurableInvalidationQueue, repo_name: str) -> None:
        """Promote known webhook batches independently of network readers."""
        promoted = await asyncio.to_thread(invalidations.promote_due_ci, repo_name)
        if promoted:
            logger.info(f"Promoted coalesced CI batches repository={repo_name} count={promoted}")

    @staticmethod
    def _issue_refill_priority(issue: Dict[str, Any]) -> int:
        """Apply the configured candidate scan's Issue priority semantics."""
        labels = issue.get("labels", []) or []
        names = {label if isinstance(label, str) else label.get("name") for label in labels if isinstance(label, (str, dict))}
        if names.intersection({"breaking-change", "breaking", "api-change", "deprecation", "version-major"}):
            return 7
        return 3 if "urgent" in names else 0

    @staticmethod
    def _is_open_issue(issue: Dict[str, Any]) -> bool:
        """Return whether an authoritative Issue snapshot is currently open."""
        # Legacy GitHub adapters omit state for successfully fetched open
        # Issues; an explicit closed state is nevertheless authoritative.
        return str(issue.get("state") or "open").lower() == "open"

    def _is_authoritatively_open_issue(self, issue: Dict[str, Any]) -> bool:
        """Accept open-state evidence only when the strict snapshot supplies it."""
        state = issue.get("state")
        if state is None and not isinstance(self.github, GitHubClient):
            # Small legacy/local adapters historically represent only
            # successfully fetched open Issues and omit the REST state field.
            return True
        if not isinstance(state, str) or state.lower() not in {"open", "closed"}:
            raise ParentOperationalError("authoritative Issue snapshot has unavailable or malformed state")
        return state.lower() == "open"

    @staticmethod
    def _routing_contract(repo_name: str, snapshot: Dict[str, Any], role: str) -> ContractIdentity:
        number = snapshot.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            raise ParentOperationalError("authoritative Issue snapshot omitted its number")
        stable_id = snapshot.get("id")
        issue_id = stable_id if isinstance(stable_id, int) and not isinstance(stable_id, bool) else number
        return ContractIdentity(repo_name, number, issue_id, str(snapshot.get("title") or ""), issue_author_text(str(snapshot.get("body") or "")), role)

    def _managed_dispatch_snapshot(self, repository: str, number: int, admission: FamilyAdmission, *, check_author: bool = True) -> Optional[Dict[str, Any]]:
        if not admission.eligible:
            return None
        try:
            snapshot = self.github.get_issue_dispatch_snapshot_strict(repository, number)
        except GitHubRequestError as exc:
            # Keep transport and quota evidence on the durable retry path even
            # when the target is the only native read required for dispatch.
            if _reconciliation_request_error(exc) is None:
                raise
            raise ParentOperationalError("Managed Issue dispatch state unavailable") from exc
        if not isinstance(snapshot, dict) or snapshot.get("number") != number or snapshot.get("id") != admission.native_id or "pull_request" in snapshot or not self._is_open_issue(snapshot) or (check_author and not self._is_issue_author_allowed(snapshot)):
            return None
        return snapshot

    def _retained_issue_generation(self, repo_name: str, number: int, snapshot: Dict[str, Any]) -> str:
        """Validate an exact job after current_job_contract, without authorizing provider entry."""
        from .managed_family_admission import registered_issue_gate

        gate = registered_issue_gate(self.github, repo_name, number, check_open=True, for_start=False)
        if gate is None or not gate.eligible or snapshot.get("number") != number or snapshot.get("id") != gate.native_id or "pull_request" in snapshot or snapshot.get("state") != "open" or not self._is_issue_author_allowed(snapshot):
            raise ParentOperationalError("The retained job no longer owns an open, authorized Issue")
        return gate.generation

    def _compute_implementation_generation(
        self,
        repo_name: str,
        snapshot: Dict[str, Any],
        family_set: Optional[tuple[Dict[str, Any], List[Dict[str, Any]]]],
    ) -> str:
        """Resolve an implementation generation solely from the admitted family and adoption."""
        from .managed_family_admission import registered_issue_gate

        number = snapshot.get("number")
        gate = registered_issue_gate(self.github, repo_name, number, check_open=True, check_dependencies=True) if type(number) is int else None
        if gate is None or not gate.eligible or gate.native_id != snapshot.get("id"):
            raise ParentOperationalError(gate.reason if gate else "This Issue has no submitted and adopted specification")
        return gate.generation

    def _start_issue_implementation_execution(
        self,
        repo_name: str,
        slots: ImplementationSlotRepository,
        owner: ImplementationOwner,
        generation: Optional[str],
        **start_kwargs: Any,
    ) -> tuple[Optional[str], bool]:
        """Start a durable local execution, binding it to production ownership (#2061).

        Returns ``(execution_id, already_owned)``. ``already_owned`` is
        ``True`` only when this exact Implementation generation already has a
        durable production start recorded elsewhere (REQ-002, REQ-006) and
        must not be attempted again; every other refusal is an ordinary
        capacity/hierarchy/generation-conflict deferral indicated by a
        ``None`` execution id, identical to today's behavior.

        ``generation`` is ``None`` for owners the ownership adapter does not
        track (a standalone PR, or a recurrent provider-owned task); in that
        case this is a plain passthrough to ``slots.start_execution``.
        """
        if generation is None:
            return slots.start_execution(owner, **start_kwargs), False
        routing = self.issue_stage_routing
        gate = evaluate_implementation_start(routing, slots, repo_name, owner, generation)
        if gate.decision is OwnershipStartDecision.ALREADY_OWNED:
            return None, True
        if not gate.may_start:
            return None, False
        begin_implementation_ownership(routing, repo_name, owner, gate)
        execution_id = slots.start_execution(owner, generation=generation, **start_kwargs)
        if execution_id is not None:
            confirm_implementation_ownership(routing, repo_name, owner, generation)
        return execution_id, False

    def _routing_members_are_stable(self, repo_name: str, members: List[Dict[str, Any]]) -> bool:
        """Retain creation-anchored invalidations until every member is stable."""
        stable = True
        now = time.time()
        for member in members:
            number = member.get("number")
            created_at = member.get("created_at")
            if not isinstance(number, int) or not isinstance(created_at, str):
                if isinstance(self.github, GitHubClient):
                    raise ParentOperationalError("authoritative routing snapshot omitted creation evidence")
                # Legacy test/local adapters do not claim complete GitHub
                # authority and historically omit creation timestamps.
                continue
            deadline = issue_stabilization_deadline(created_at)
            if deadline is None:
                raise ParentOperationalError(f"Issue #{number} has an invalid creation timestamp")
            if deadline > now:
                self.invalidations.invalidate(EntityIdentity(repo_name, "issue", number), not_before=deadline)
                stable = False
        return stable

    def activate_managed_intake(self, repository: str) -> datetime:
        from .managed_issue_intake import ManagedIssueIntake

        return ManagedIssueIntake().activate(repository)

    def observe_managed_issue(self, repository: str, number: int, observation: Optional[dict[str, Any]] = None, *, fresh_invalidation: bool = False) -> FamilyAdmission:
        """Route normal Issue-origin work using attributed native intent and adopted specification evidence."""
        from .managed_issue_intake import ManagedIssueIntake
        from .managed_specification_workflow import ManagedSpecificationWorkflow

        intake = ManagedIssueIntake()
        workflow = ManagedSpecificationWorkflow(self.github, self.config, intake.work)
        if self.config.ISSUE_ALLOWLIST == [] and workflow.plans.for_issue(repository, number) is None:
            admission = FamilyAdmission("blocked", "No Issue owner is currently allowed to submit new work")
        else:
            try:
                invalidation_revision = self.invalidations.issue_change_revision(EntityIdentity(repository, "issue", number))
            except sqlite3.Error:
                # Optional negative reuse may lose acceleration, but cannot
                # replace native admission when its fence cannot be read.
                invalidation_revision = None
            with repository_dispatch_authority(repository):
                admission = intake.observe(workflow, repository, number, self._is_issue_author_allowed, observation=observation, invalidation_revision=invalidation_revision, fresh_invalidation=fresh_invalidation)
        if admission.failure is not None:
            native_deferral = _reconciliation_admission_deferral(admission.failure)
            if native_deferral:
                raise native_deferral
        result = Outcome.COMPLETED if admission.eligible else Outcome.BLOCKED if admission.status == "blocked" else Outcome.DEFERRED
        _record_issue_stage_result(number, "issue.specification-intake", f"issue#{number} specification intake", result, {"admission": admission.status, "reason": admission.reason, "plan_id": admission.plan_id})
        return admission

    def _route_registered_issue(self, repo_name: str, number: int) -> FamilyAdmission:
        from .managed_family import ManagedFamilyStore
        from .managed_specification_workflow import route_managed_family

        outcome = self.observe_managed_issue(repo_name, number)
        if outcome.plan_id:
            plan = ManagedFamilyStore().for_issue(repo_name, number)
            if plan is not None:
                route_managed_family(self, plan, repo_name, target=number, admission=outcome)
        return outcome

    def _route_standalone_issue(self, repo_name: str, issue: Dict[str, Any]) -> None:
        self._route_registered_issue(repo_name, int(issue["number"]))

    def _route_issue_family(self, repo_name: str, parent: Dict[str, Any], children: List[Dict[str, Any]]) -> None:
        self._route_registered_issue(repo_name, int(parent["number"]))

    def _withdraw_closed_individual_authority(self, repo_name: str, issue_number: int, closed_period: int) -> None:
        """Durably fence work admitted before authoritative closure was observed."""
        reruns = self._get_specification_validator(repo_name).reruns
        subject = ReviewSubject(repo_name, "individual", issue_number)
        closure_request = f"observed-closure:{subject.key}:{closed_period}"
        status = reruns.accept(closure_request, (subject,))[0]
        reruns.defer(subject, status.authority, f"individual review for Issue #{issue_number} is deferred because the subject is closed")

    def _issue_routing_lock(self, repo_name: str, issue_number: int) -> threading.RLock:
        """Serialize strict classification and closure effects for one Issue."""
        key = (repo_name, issue_number)
        with self._issue_routing_locks_guard:
            return self._issue_routing_locks.setdefault(key, threading.RLock())

    def _revoke_closed_issue_eligibility(self, repo_name: str, issue_number: int) -> None:
        """Only current submitted work has an active implementation lane."""
        from .managed_family import ManagedFamilyStore

        if ManagedFamilyStore().for_issue(repo_name, issue_number) is not None:
            self.issue_stage_routing.remove_target(repo_name, issue_number)

    def _route_issue_stages_authoritatively(self, repo_name: str, issue_number: int, snapshot: Dict[str, Any]) -> None:
        with self._issue_routing_lock(repo_name, issue_number):
            outcome = self._route_registered_issue(repo_name, issue_number)
            # Closed candidates do not reach the ordinary processing retry path.
            if snapshot.get("state") == "closed" and outcome.plan_id and outcome.retryable and outcome.failure is not None:
                raise outcome.failure

    def _route_issue_stages_after_validation_if_admitted(self, repo_name: str, issue_number: int, snapshot: Dict[str, Any]) -> bool:
        """Enter post-validation routing only while lifecycle admission is open."""
        with self._lifecycle_lock:
            if self._lifecycle is not EngineLifecycle.RUNNING:
                return False
        self._route_issue_stages_authoritatively(repo_name, issue_number, snapshot)
        return True

    def _refresh_issue_stage_routing(self, repo_name: str, issue_number: int) -> None:
        """Reclassify after processing from a new strict GitHub snapshot."""
        with self._issue_routing_lock(repo_name, issue_number):
            try:
                snapshot = self.github.get_issue_dispatch_snapshot_strict(repo_name, issue_number)
            except Exception as error:
                if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 404:
                    self.issue_stage_routing.remove_target(repo_name, issue_number)
                    return
                raise
            if not isinstance(snapshot, dict) or snapshot.get("number") != issue_number or "pull_request" in snapshot:
                raise ParentOperationalError(f"cannot refresh Issue #{issue_number} routing from ambiguous authority")
            self._route_issue_stages_authoritatively(repo_name, issue_number, snapshot)

    def _create_and_prepare_closed_issue_candidate(self, repo_name: str, issue_number: int) -> tuple[Optional[Candidate], bool]:
        """Bind a worker's strict closed read to all closure/family effects."""
        with self._issue_routing_lock(repo_name, issue_number):
            factory = self._create_candidate_from_single
            # Candidate sources can implement the established four-argument
            # protocol. The production factory additionally accepts the
            # narrowly scoped cancellation flag; detect that capability rather
            # than breaking alternate sources with a fifth positional value.
            if "cancel_initial_refusal" in inspect.signature(factory).parameters:
                candidate = factory(repo_name, "issue", issue_number, True, cancel_initial_refusal=True)
            else:
                candidate = factory(repo_name, "issue", issue_number, True)
            if candidate is None or candidate.data.get("state") != "closed":
                return candidate, False
            self.issue_admission_cache.observe(repo_name, candidate.data, authoritative=True)
            self._route_issue_stages_authoritatively(repo_name, issue_number, candidate.data)
            return candidate, True

    def _get_review_service(self, repo_name: str) -> IssueReviewService:
        raise RuntimeError("Issue-body review is retired. Review the registered specification pull request.")

    def pump_issue_review_lane(self, repo_name: str, origin: str = "review-lane-pump", max_items: int = 8) -> list[LaneItemOutcome]:
        """Legacy review queues are retained as history."""
        return []

    def pump_issue_implementation_lane(
        self,
        repo_name: str,
        origin: str = "implementation-lane-pump",
        max_items: int = 8,
        *,
        managed_members: Optional[set[int]] = None,
    ) -> list[ImplementationLaneOutcome]:
        """Consume one priority/FIFO pass over pending implementations.

        The producer considers only members of reconciled submissions. Historical
        rows do not trigger intake. Each deferred target waits for the next pass
        while independent targets may still acquire a free slot.
        """
        worker = IssueImplementationWorker(self.issue_stage_routing)
        outcomes: list[ImplementationLaneOutcome] = []

        def refresh(item: PendingLaneItem) -> Optional[PendingLaneItem]:
            self._refresh_issue_stage_routing(repo_name, item.target_number)
            return self.issue_stage_routing.get(repo_name, IMPLEMENTATION_STAGE, item.target_number)

        def dispatch(item: PendingLaneItem) -> str:
            snapshot = self.github.get_issue_dispatch_snapshot_strict(repo_name, item.target_number)
            if not isinstance(snapshot, dict) or snapshot.get("number") != item.target_number:
                return "stale"
            candidate = Candidate("issue", snapshot, item.priority, issue_number=item.target_number, implementation_generation=item.generation)
            self._lane_context.implementation = True
            try:
                result = self._process_single_candidate(repo_name, candidate, origin=origin)
            finally:
                self._lane_context.implementation = False
            if self.issue_stage_routing.is_implementation_owned(repo_name, item.target_number, item.generation) and not self.issue_stage_routing.implementation_not_started(repo_name, item.target_number, item.generation):
                return "owned"
            if result.target_outcome in {ExplicitTargetOutcome.SKIPPED, ExplicitTargetOutcome.BLOCKED}:
                return "stale"
            return "deferred"

        for item in self.issue_stage_routing.pending(repo_name, IMPLEMENTATION_STAGE):
            if self.is_draining or len(outcomes) >= max_items:
                break
            if self._future_issue_provider_read_wait(repo_name, item.target_number) is not None:
                continue
            if managed_members is not None:
                if item.target_number not in managed_members or self._refill_admission_paused(repo_name, item.target_number) or self._future_issue_admission_deferral(repo_name, item.target_number) is not None:
                    continue
                if not self._get_implementation_slots(repo_name).normal_capacity_snapshot()[0]:
                    break
            try:
                outcomes.append(worker.run_item(item, refresh=refresh, dispatch=dispatch))
            except Exception as exc:
                logger.warning("Implementation lane {}#{} awaits retry: {}", repo_name, item.target_number, exc)
        return outcomes

    def accept_issue_review_rerun(self, request_id: str, subjects: Sequence[ReviewSubject]) -> tuple[SubjectRerunStatus, ...]:
        raise ValueError("Issue-body review is retired. Review the registered specification pull request.")

    def _admit_issue_review_rerun(self, subject: ReviewSubject) -> Optional[str]:
        """Create reconstructible review-only work or explain its deferral."""
        snapshot = self.github.get_issue_dispatch_snapshot_strict(subject.repository, subject.issue_number)
        if not isinstance(snapshot, dict) or snapshot.get("number") != subject.issue_number or "pull_request" in snapshot:
            return f"authoritative Issue #{subject.issue_number} snapshot is unavailable"
        if subject.kind == "individual" and not self._is_authoritatively_open_issue(snapshot):
            if isinstance(snapshot.get("state"), str) and str(snapshot["state"]).lower() == "closed":
                return f"individual review for Issue #{subject.issue_number} is deferred because the subject is closed"
            return f"individual review for Issue #{subject.issue_number} is deferred because authoritative open-state evidence is unavailable"
        self._route_issue_stages_authoritatively(subject.repository, subject.issue_number, snapshot)
        target_number = subject.issue_number
        parent_number = self._get_authoritative_parent_number(subject.repository, subject.issue_number, snapshot)
        if parent_number is not None:
            target_number = parent_number
        item = self.issue_stage_routing.get(subject.repository, REVIEW_STAGE, target_number)
        if item is None:
            return f"current authoritative admission deferred {subject.kind} review for Issue #{subject.issue_number}"
        return None

    def _recover_issue_review_reruns(self, repo_name: str) -> tuple[SubjectRerunStatus, ...]:
        return ()

    def _reconcile_review_target(self, repo_name: str, issue_number: int, snapshot: Optional[Dict[str, Any]] = None) -> Optional[ReconciledReviewTarget]:
        """Refresh one Review target from authoritative state for one lane attempt."""
        if snapshot is None:
            snapshot = self.github.get_issue_dispatch_snapshot_strict(repo_name, issue_number)
        if not isinstance(snapshot, dict):
            return None
        try:
            self._route_issue_stages_authoritatively(repo_name, issue_number, snapshot)
        except (ParentSpecificationError, ParentOperationalError):
            return None
        item = self.issue_stage_routing.get(repo_name, REVIEW_STAGE, issue_number)
        if item is None:
            try:
                parent_number = self._get_authoritative_parent_number(repo_name, issue_number, snapshot)
            except (ParentSpecificationError, ParentOperationalError):
                return None
            if parent_number is not None and parent_number != issue_number:
                return self._reconcile_review_target(repo_name, parent_number)
            return self._terminal_recovery_target(repo_name, issue_number, snapshot)
        try:
            descriptors = self._review_target_descriptors(repo_name, issue_number, snapshot)
        except (ParentSpecificationError, ParentOperationalError):
            return None
        if descriptors is None or not set(item.remaining_identity_keys).issubset({descriptor.identity_key for descriptor in descriptors}):
            return None

        def reevaluate() -> None:
            try:
                self._refresh_issue_stage_routing(repo_name, issue_number)
            except Exception:
                logger.opt(exception=True).debug("Review handoff reevaluation failed for issue#{}; leaving durable state", issue_number)

        return ReconciledReviewTarget(issue_number, item.generation, descriptors, reevaluate)

    def _terminal_recovery_target(self, repo_name: str, issue_number: int, snapshot: Dict[str, Any]) -> Optional[ReconciledReviewTarget]:
        """Rebuild a completed generation from durable terminal decisions.

        After a crash between decision persistence and the routing wake, the
        pending item is gone but every enabled exact-current identity is
        durably terminal. The generation is recomputed from the same
        contracts and stored verdicts the routing classification uses, so
        recovery re-issues effects and the wake without a new review.
        """
        try:
            descriptors = self._review_target_descriptors(repo_name, issue_number, snapshot)
        except (ParentSpecificationError, ParentOperationalError):
            return None
        if not descriptors:
            return None
        validator = self._get_specification_validator(repo_name)
        decomposition_validator = self._get_decomposition_validator(repo_name)
        requirements: list[ReviewRequirement] = []
        for descriptor in descriptors:
            if descriptor.kind == "decomposition":
                if descriptor.identity is None:
                    return None
                decomposition_stored = decomposition_validator.store.get(descriptor.identity)
                if decomposition_stored is None or decomposition_stored.verdict not in {"READY", "BLOCKED"}:
                    return None
                requirements.append(ReviewRequirement("decomposition", issue_number, descriptor.identity_key, decomposition_stored.verdict))
            else:
                individual_identity = validator.identity(descriptor.number, descriptor.title, descriptor.body, descriptor.relationship)
                if individual_identity.key != descriptor.identity_key:
                    return None
                individual_stored = validator.store.get(individual_identity)
                if individual_stored is None or individual_stored.verdict not in {"READY", "BLOCKED"}:
                    return None
                requirements.append(ReviewRequirement(descriptor.kind, descriptor.number, descriptor.identity_key, individual_stored.verdict))
        parent_number = self._get_authoritative_parent_number(repo_name, issue_number, snapshot)
        if parent_number is not None:
            return None
        members = self._native_direct_children(repo_name, issue_number)
        if members is None:
            members = []
        if not isinstance(members, list):
            members = []
        if members:
            family = self._fetch_authoritative_decomposition_set(repo_name, issue_number)
            if family is None:
                return None
            parent_contract = self._routing_contract(repo_name, family[0], "parent")
            child_contracts = [self._routing_contract(repo_name, child, "child") for child in family[1]]
            generation = family_review_generation(repo_name, parent_contract, child_contracts, requirements)
        else:
            contract = self._routing_contract(repo_name, snapshot, "standalone")
            generation = standalone_review_generation(contract, requirements)

        def reevaluate() -> None:
            try:
                self._refresh_issue_stage_routing(repo_name, issue_number)
            except Exception:
                logger.opt(exception=True).debug("Review recovery reevaluation failed for issue#{}; leaving durable state", issue_number)

        return ReconciledReviewTarget(issue_number, generation, descriptors, reevaluate)

    def _describe_current_review_identities(self, repo_name: str, issue_number: int) -> Optional[tuple[Any, ...]]:
        """Describe enabled exact-current identities without requiring a pending item.

        Effect-authority checks use this so a persisted terminal decision can
        authorize its publication effects even after routing removed the
        completed pending item.
        """
        try:
            snapshot = self.github.get_issue_dispatch_snapshot_strict(repo_name, issue_number)
        except Exception:
            return None
        if not isinstance(snapshot, dict):
            return None
        try:
            return self._review_target_descriptors(repo_name, issue_number, snapshot)
        except (ParentSpecificationError, ParentOperationalError):
            return None
        except Exception:
            logger.opt(exception=True).debug("Review identity refresh failed for issue#{}; deferring", issue_number)
            return None

    def _review_target_descriptors(self, repo_name: str, issue_number: int, snapshot: Dict[str, Any]) -> Optional[tuple[Any, ...]]:
        """Describe every enabled exact-current validation identity for one lane target."""
        parent_number = self._get_authoritative_parent_number(repo_name, issue_number, snapshot)
        if parent_number is not None:
            family = self._fetch_authoritative_decomposition_set(repo_name, parent_number)
            if family is None:
                return None
            member_numbers = {int(parent_number)}
            member_numbers.update(int(child["number"]) for child in family[1] if isinstance(child.get("number"), int))
            if issue_number not in member_numbers:
                return None
            return self._family_review_descriptors(repo_name, family)
        members = self._native_direct_children(repo_name, issue_number)
        if members is None:
            members = []
        if not isinstance(members, list):
            if isinstance(self.github, GitHubClient):
                return None
            members = []
        if members:
            family = self._fetch_authoritative_decomposition_set(repo_name, issue_number)
            if family is None:
                return None
            return self._family_review_descriptors(repo_name, family)
        if not self._is_authoritatively_open_issue(snapshot) or not self._is_issue_specification_validation_enabled(repo_name):
            return ()
        if not self._review_objectives_available(repo_name, issue_number, (snapshot,)):
            return ()
        validator = self._get_specification_validator(repo_name)
        title = str(snapshot.get("title") or "")
        body = str(snapshot.get("body") or "")
        manifest = build_normative_issue_manifest(issue_number, title, body)
        return (build_individual_descriptor(validator, issue_number, title, body, manifest),)

    def _family_review_descriptors(self, repo_name: str, authoritative_set: tuple[Dict[str, Any], List[Dict[str, Any]]]) -> tuple[Any, ...]:
        """Describe the decomposition identity plus every enabled child identity."""
        parent, children = authoritative_set
        parent_number = int(parent["number"])
        if not self._review_objectives_available(repo_name, parent_number, (parent, *children)):
            return ()
        descriptors: list[Any] = []
        if self._is_issue_decomposition_validation_enabled(repo_name):
            decomposition = self._get_decomposition_validator(repo_name)
            parent_manifest = build_normative_issue_manifest(parent_number, str(parent.get("title") or ""), str(parent.get("body") or ""))
            child_inputs = [
                DecompositionIssue(
                    build_normative_issue_manifest(int(child["number"]), str(child.get("title") or ""), str(child.get("body") or "")),
                    str(child.get("body") or ""),
                )
                for child in children
            ]
            descriptors.append(
                build_decomposition_descriptor(
                    decomposition,
                    parent_number,
                    parent,
                    children,
                    DecompositionIssue(parent_manifest, str(parent.get("body") or "")),
                    child_inputs,
                )
            )
        if self._is_authoritatively_open_issue(parent) and self._is_issue_specification_validation_enabled(repo_name):
            individual = self._get_specification_validator(repo_name)
            for child in children:
                if not self._is_authoritatively_open_issue(child):
                    continue
                number = int(child["number"])
                title = str(child.get("title") or "")
                body = str(child.get("body") or "")
                manifest = build_normative_issue_manifest(number, title, body)
                relationship = self._child_review_context(parent, children, number)
                descriptors.append(build_individual_descriptor(individual, number, title, body, manifest, relationship, "child", parent_number))
        return tuple(descriptors)

    def _review_individual_via_lane(
        self,
        repo_name: str,
        issue_number: int,
        title: str,
        body: str,
        relationship_context: Optional[IndividualRelationshipContext],
        origin: str,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> tuple[Optional[ValidationDecision], bool]:
        return None, False

    @staticmethod
    def _verify_stored_individual_decision(
        validator: SpecificationValidationLifecycle,
        issue_number: int,
        title: str,
        body: str,
        relationship_context: Optional[IndividualRelationshipContext],
        identity: Any,
    ) -> Optional[ValidationDecision]:
        """Re-establish terminal-reuse authority for an already-persisted identity.

        This re-validation never invokes the reviewer backend for an
        authorized terminal: the lifecycle returns the stored decision after
        checking evidence, baselines, and Objective anchors, and unavailable
        or inconsistent authority becomes retryable ERROR (REQ-019).
        """
        stored = validator.store.get(identity)
        if stored is None or stored.verdict not in {"READY", "BLOCKED"}:
            return None
        manifest = build_normative_issue_manifest(issue_number, title, body)
        verified = validator.decide(manifest, title, body, relationship_context)
        if verified.verdict in {"READY", "BLOCKED"} and verified.identity == identity:
            return verified
        return None

    async def _refill_normal_implementation_slots(self, repo_name: str) -> bool:
        """Evaluate one level-triggered refill obligation from fresh GitHub state.

        Returning false keeps the obligation pending. Candidate rejection is a
        completed evaluation, while an incomplete enumeration is not.
        """
        async with self._refill_lock:
            slots = self._get_implementation_slots(repo_name)
            entry_capacity = await self._observe_refill_capacity(repo_name, slots, "refill_entry_capacity_observation")
            if entry_capacity is None:
                return False
            if entry_capacity[0] == 0:
                return True
            blocked_issue_numbers: set[int] = set()
            reconciliation_retry_required = False
            try:
                entities = await asyncio.to_thread(self.github.get_open_entities_strict, repo_name)
                candidates: List[Candidate] = []
                open_issue_snapshots: List[Dict[str, Any]] = []
                for observed in entities.issues:
                    if self._future_issue_admission_deferral(repo_name, observed.number) is not None or self._future_issue_provider_read_wait(repo_name, observed.number) is not None:
                        blocked_issue_numbers.add(observed.number)
                        continue
                    try:
                        snapshot = await asyncio.to_thread(
                            self.github.get_issue_dispatch_snapshot_strict,
                            repo_name,
                            observed.number,
                        )
                    except GitHubRequestDeferred as exc:
                        deferred = _reconciliation_admission_deferral(exc)
                        if deferred is None:
                            raise
                        self._defer_issue_evaluation(
                            repo_name,
                            observed.number,
                            {"number": observed.number},
                            deferred,
                            CandidateProcessingResult(type="issue", number=observed.number),
                            revision_known=False,
                        )
                        blocked_issue_numbers.add(observed.number)
                        continue
                    if not isinstance(snapshot, dict) or snapshot.get("number") != observed.number:
                        raise RuntimeError(f"GitHub returned an ambiguous Issue snapshot for #{observed.number}")
                    if "pull_request" in snapshot or not self._is_open_issue(snapshot):
                        continue
                    issue_data = self.github.get_issue_details(snapshot)
                    if not isinstance(issue_data, dict) or issue_data.get("number") != observed.number:
                        raise RuntimeError(f"GitHub returned invalid Issue details for #{observed.number}")
                    open_issue_snapshots.append(issue_data)
                for issue_data in open_issue_snapshots:
                    if issue_data["number"] in blocked_issue_numbers:
                        continue
                    if not self._is_issue_author_allowed(issue_data):
                        continue
                    candidate = Candidate(type="issue", data=issue_data, priority=self._issue_refill_priority(issue_data), issue_number=issue_data["number"])
                    candidates.append(candidate)
                candidates.sort(key=lambda value: (-value.priority, value.data.get("created_at", ""), value.issue_number or 0))
            except PendingWorkPersistenceError as exc:
                self._record_refill_fault(
                    repo_name,
                    None,
                    "refill_enumeration_persistence",
                    exc,
                    "intervention_required",
                )
                return True
            except Exception as exc:
                logger.warning(f"Authoritative Issue refill enumeration failed for {repo_name}; obligation remains pending: {exc}")
                return False

            retry_required = reconciliation_retry_required
            for candidate in candidates:
                if self.is_draining:
                    return True
                if self._refill_admission_paused(repo_name, candidate.issue_number, "issue"):
                    continue
                candidate_capacity = await self._observe_refill_capacity(repo_name, slots, "candidate_capacity_observation")
                if candidate_capacity is None:
                    return False
                if candidate_capacity[0] == 0:
                    break
                # The common dispatch path repeats strict readiness, contract,
                # hierarchy, ownership, authorization, duplicate and atomic
                # capacity admission checks immediately before implementation.
                if self.is_draining:
                    return True
                try:
                    result = await self._run_local_critical(
                        f"capacity refill issue #{candidate.issue_number}",
                        partial(self._process_single_candidate, origin="capacity-refill-intake"),
                        repo_name,
                        candidate,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._record_candidate_refill_exception(repo_name, candidate.issue_number, exc)
                    # A target-scoped fault must not prevent an independent
                    # candidate from using remaining capacity in this pass.
                    continue
                if result.dispatch_result is not None and result.dispatch_result.read_deferral is not None:
                    try:
                        await asyncio.to_thread(self._retain_issue_provider_read_wait, result)
                    except PendingWorkPersistenceError as exc:
                        self._record_candidate_refill_exception(repo_name, candidate.issue_number, exc)
                    # The exact target wake now belongs to the ordinary native
                    # queue, not the repository's generic refill cadence.
                    continue
                retry_required = retry_required or result.refill_retry_required
            return not retry_required

    def _record_candidate_refill_exception(self, repo_name: str, candidate_number: Optional[int], exc: Exception) -> None:
        """Classify an escaped refill dispatch from authoritative failure scope."""
        persistence_failure = isinstance(exc, PendingWorkPersistenceError)
        target = None if persistence_failure else getattr(exc, "_auto_coder_fault_issue", candidate_number)
        phase = "pending_work_persistence" if persistence_failure else "candidate_dispatch"
        self._record_refill_fault(repo_name, target, phase, exc, "intervention_required")

    def _record_refill_fault(
        self,
        repo_name: str,
        target: Optional[int],
        phase: str,
        exc: Exception,
        disposition: str,
        retry_not_before: Optional[float] = None,
    ) -> None:
        fault = RefillFault(repo_name, target, phase, type(exc).__name__, disposition, retry_not_before)
        key = (repo_name, target, disposition)
        with self._refill_faults_lock:
            previous = self._refill_faults.get(key)
            self._refill_faults[key] = fault
        if previous != fault:
            logger.opt(exception=exc).error(
                "Capacity refill fault repository={} target={} phase={} disposition={} retry_not_before={}",
                repo_name,
                target,
                phase,
                disposition,
                retry_not_before,
            )

    def _clear_capacity_fault(self, repo_name: str) -> None:
        with self._refill_faults_lock:
            self._refill_faults = {key: fault for key, fault in self._refill_faults.items() if not (fault.repository == repo_name and fault.disposition == "capacity_unavailable")}

    def _refill_admission_paused(self, repo_name: str, target: Optional[int], item_type: str = "issue") -> bool:
        with self._refill_faults_lock:
            return any(fault.repository == repo_name and (fault.disposition == "capacity_unavailable" or (fault.disposition == "intervention_required" and (fault.target is None or (item_type == "issue" and fault.target == target)))) for fault in self._refill_faults.values())

    def _refill_fault_snapshot(self) -> tuple[RefillFault, ...]:
        with self._refill_faults_lock:
            return tuple(self._refill_faults.values())

    async def _observe_refill_capacity(self, repo_name: str, slots: ImplementationSlotRepository, phase: str) -> Optional[tuple[int, tuple[int, int]]]:
        try:
            observation = await asyncio.to_thread(slots.normal_capacity_snapshot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            retry_at = time.time() + max(1.0, min(60.0, REFILL_RETRY_INTERVAL_SECONDS))
            self._record_refill_fault(repo_name, None, phase, exc, "capacity_unavailable", retry_at)
            return None
        self._clear_capacity_fault(repo_name)
        return observation

    async def _run_due_reclamation_checks(self, repo_name: str, slots: ImplementationSlotRepository) -> int:
        """Service due terminal-PR-backed reclamation obligations for *repo_name* once.

        Issue #2148 REQ-003/REQ-006: piggybacks on the existing capacity-refill
        loop tick rather than adding a new global poller. On any release, the
        capacity-refill path for the same daemon run is invoked directly so a
        freed slot can admit a new Issue without waiting for an unrelated
        webhook or the next scheduled tick.
        """
        cloud_manager: Optional[Any] = None
        cloud_run_store: Optional[Any] = None
        cloud_provider_stores_available = True
        codex_wham_client: Optional[Any] = None
        try:
            from .cloud_manager import CloudManager
            from .cloud_run import CloudRunRepository
            from .codex_wham_client import CodexWhamClient

            cloud_manager = CloudManager(repo_name)
            cloud_run_store = CloudRunRepository(repo_name)
            codex_wham_client = CodexWhamClient()
        except Exception as exc:
            cloud_provider_stores_available = False
            logger.debug(f"Cloud provider stores unavailable for reclamation checks on {repo_name}: {exc}")

        def _on_capacity_freed() -> None:
            self._refill_wake_requested = True

        try:
            return await asyncio.to_thread(
                run_due_reclamation_checks,
                slots,
                None,
                github_client=self.github,
                cloud_manager=cloud_manager,
                cloud_run_store=cloud_run_store,
                cloud_provider_stores_available=cloud_provider_stores_available,
                codex_wham_client=codex_wham_client,
                routing=self.issue_stage_routing,
                on_capacity_freed=_on_capacity_freed,
            )
        except Exception as exc:
            logger.error(f"Reclamation due-check pass failed for {repo_name}: {exc}")
            return 0

    async def _capacity_refill_loop(self, repo_name: str) -> None:
        """Observe shared slot state and service capacity transitions without GitHub polling."""
        try:
            slots = self._get_implementation_slots(repo_name)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Shared-state initialization cannot be classified as a safe read
            # retry. Keep the service alive but repository-paused until the
            # engine is intentionally stopped.
            self._record_refill_fault(repo_name, None, "service_initialization", exc, "intervention_required")
            while not self.is_draining:
                await asyncio.sleep(CAPACITY_STATE_CHECK_INTERVAL_SECONDS)
            return
        previous_count = 0
        previous_identity: Optional[tuple[int, int]] = None
        refill_pending = False
        capacity_initialized = False
        while not self.is_draining:
            try:
                self._refill_wake_requested = False
                await self._run_due_reclamation_checks(repo_name, slots)
                if self._refill_wake_requested:
                    refill_pending = True
                observed = await self._observe_refill_capacity(repo_name, slots, "capacity_observation")
                if observed is None:
                    # A successful recovery must service the opportunity even
                    # when no later slot transition or webhook occurs.
                    refill_pending = True
                    await asyncio.sleep(max(1.0, min(60.0, REFILL_RETRY_INTERVAL_SECONDS)))
                    continue
                available_count, identity = observed
                if available_count > 0:
                    # Check retained obligations even without a transition:
                    # capacity may have become free before retention committed,
                    # or this process may have restarted with free capacity.
                    await self._wake_pr_capacity_waiters(repo_name)
                if available_count > 0 and (refill_pending or (capacity_initialized and (previous_count == 0 or identity != previous_identity))):
                    refill_pending = True
                    logger.info("Normal implementation capacity became available; requesting fresh Issue refill")
                previous_count, previous_identity = available_count, identity
                capacity_initialized = True
                if refill_pending and available_count > 0 and not self._refill_admission_paused(repo_name, None):
                    refill_pending = not await self._refill_normal_implementation_slots(repo_name)
                    # Owned callbacks consume cancellation while their checkpoint
                    # returns; do not start another observation or idle wait.
                    if self.is_draining:
                        return
                    current = await self._observe_refill_capacity(repo_name, slots, "post_dispatch_capacity_observation")
                    if current is None:
                        refill_pending = True
                        await asyncio.sleep(max(1.0, min(60.0, REFILL_RETRY_INTERVAL_SECONDS)))
                        continue
                    current_count, current_identity = current
                    if current_count > 0 and current_identity != previous_identity:
                        refill_pending = True
                    previous_count, previous_identity = current_count, current_identity
                delay = REFILL_RETRY_INTERVAL_SECONDS if refill_pending else CAPACITY_STATE_CHECK_INTERVAL_SECONDS
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._record_refill_fault(repo_name, None, "service_control", exc, "intervention_required")
                delay = CAPACITY_STATE_CHECK_INTERVAL_SECONDS
            if self.is_draining:
                return
            await asyncio.sleep(delay)

    async def _wake_pr_capacity_waiters(self, repo_name: str) -> int:
        identities = await asyncio.to_thread(self.invalidations.wake_pr_capacity_waiters, repo_name)
        for identity in identities:
            self._record_pr_capacity_wait(identity, Outcome.COMPLETED, "capacity_guard_released")
        if identities and self._invalidation_wake_event is not None:
            self._invalidation_wake_event.set()
        return len(identities)

    @staticmethod
    def _record_pr_capacity_wait(identity: EntityIdentity, outcome: Outcome, reason: str) -> None:
        """Diagnostics cannot alter a committed capacity scheduling transition."""
        try:
            collector = get_trace_collector()
            with collector.start_execution(
                repository=identity.repository,
                item_type="pr",
                item_number=identity.number,
                origin="durable-invalidation-worker",
                stage_id="pr.capacity-wait",
                label=f"pr#{identity.number} capacity scheduling",
            ) as handle:
                collector.record_event(EventKind.STAGE_RESULT, stage_id="pr.capacity-wait", origin="durable-invalidation-worker", outcome=outcome, facts={"reason": reason, "effect": "scheduling-only"})
                handle.set_outcome(outcome)
        except Exception:
            logger.opt(exception=True).debug("Capacity wait diagnostic failed; preserving durable state")

    async def _worker_loop(self, repo_name: str, worker_id: int, item_type: Optional[str] = None) -> None:
        """Process candidates from the selected queue lane."""
        with active_repo_context(repo_name):
            logger.info(f"Worker {worker_id} started")
            get_trace_logger().log("System", f"Worker {worker_id} started")

            # Early continues still run the claim finalizer, then must stop
            # before another queue wait if owned work consumed cancellation.
            while not self.is_draining:
                heartbeat(f"worker-{worker_id}:idle", f"queue={self.queue.qsize()}")
                candidate = await self.queue.get_for_type(item_type)
                if self.is_draining:
                    # Durable queued ownership remains recoverable by recover()
                    # on the next run; shutdown never executes it merely to
                    # empty this process's in-memory queue.
                    self.queue.task_done()
                    return
                item_number = candidate.data.get("number", "N/A")
                decision_completed = False
                deferral_committed = False
                stop_after_persistence_failure = False
                retry_failed_processing = False
                definitive_refusal_reason: Optional[str] = None
                unfinished_processing_disposition = False
                invalidation_claim: Optional[ClaimedInvalidation] = None
                repo_job_scope: Optional[RepoJobExecutionScope] = None
                closed_issue_prepared = False

                # Ownership starts at dequeue, including authoritative refresh
                # and submitted-parent validation before ordinary dispatch.
                self.active_workers[worker_id] = candidate
                heartbeat(f"worker-{worker_id}:processing", f"{candidate.type} #{item_number}")
                try:
                    if candidate.invalidation_generation is not None:
                        invalidation_claim = ClaimedInvalidation(
                            EntityIdentity(repo_name, candidate.type, int(item_number)),
                            candidate.invalidation_generation,
                            candidate.urgent_admission,
                        )
                        if not await asyncio.to_thread(self.invalidations.begin_processing, invalidation_claim):
                            continue
                        if candidate.type == "issue":
                            provider_wait = await asyncio.to_thread(self._future_issue_provider_read_wait, repo_name, int(item_number))
                            if provider_wait is not None:
                                decision_completed = False
                                try:
                                    await asyncio.to_thread(self.invalidations.defer, invalidation_claim, provider_wait.reason, provider_wait.retry_not_before)
                                except Exception:
                                    stop_after_persistence_failure = True
                                    self._record_worker_failure_backoff(invalidation_claim, Outcome.FAILED, None)
                                    raise
                                deferral_committed = True
                                if self._invalidation_wake_event is not None:
                                    self._invalidation_wake_event.set()
                                continue
                            pending_admission = await asyncio.to_thread(
                                self._future_issue_admission_deferral,
                                repo_name,
                                int(item_number),
                            )
                            if pending_admission is not None:
                                await asyncio.to_thread(
                                    self.invalidations.defer,
                                    invalidation_claim,
                                    pending_admission.reason.value,
                                    pending_admission.not_before,
                                    "pending-work-admission-deadline",
                                )
                                deferral_committed = True
                                logger.info(
                                    "Worker {} retained issue #{} until pending admission deadline {}",
                                    worker_id,
                                    item_number,
                                    pending_admission.not_before,
                                )
                                continue
                        if candidate.type == "dependency":
                            repo_job_scope = await self._expand_dependency_obligation(repo_name)
                            decision_completed = True
                            continue
                        if candidate.type == "issue":
                            refusal = await asyncio.to_thread(self._cached_issue_refusal, repo_name, int(item_number), self.config)
                            if refusal is not None:
                                self._record_cached_issue_refusal(repo_name, refusal, "durable-invalidation-worker")
                                decision_completed = True
                                continue
                            if await asyncio.to_thread(self._defer_observed_dependency_wait, repo_name, int(item_number), invalidation_claim):
                                deferral_committed = True
                                if self._invalidation_wake_event is not None:
                                    self._invalidation_wake_event.set()
                                continue
                        if candidate.type == "issue":
                            try:
                                authoritative_candidate, closed_issue_prepared = await self._run_local_critical(
                                    f"worker {worker_id} strict closed preparation for issue #{item_number}",
                                    self._create_and_prepare_closed_issue_candidate,
                                    repo_name,
                                    int(item_number),
                                )
                            except GitHubReadCancelled:
                                refusal = await asyncio.to_thread(self._cached_issue_refusal, repo_name, int(item_number), self.config)
                                if refusal is not None:
                                    self._record_cached_issue_refusal(repo_name, refusal, "durable-invalidation-worker")
                                    decision_completed = True
                                # If newer evidence removed the refusal, release
                                # this claim for reevaluation rather than authorize
                                # work from the superseded webhook observation.
                                continue
                        else:
                            authoritative_candidate = await asyncio.to_thread(
                                self._create_candidate_from_single,
                                repo_name,
                                candidate.type,
                                int(item_number),
                                True,
                            )
                        if authoritative_candidate is None:
                            # A successful authoritative read can decide that an
                            # absent or ineligible entity needs no processing.
                            if candidate.type == "issue":
                                self.issue_stage_routing.remove_target(repo_name, int(item_number))
                            decision_completed = True
                            continue
                        authoritative_candidate.invalidation_generation = candidate.invalidation_generation
                        authoritative_candidate.urgent_admission = candidate.urgent_admission
                        candidate = authoritative_candidate
                        self.active_workers[worker_id] = candidate

                        if candidate.type == "issue" and not closed_issue_prepared:
                            self.issue_admission_cache.observe(repo_name, candidate.data, authoritative=True)
                            refusal = await asyncio.to_thread(self._cached_issue_refusal, repo_name, int(item_number), self.config)
                            if refusal is not None:
                                self._record_cached_issue_refusal(repo_name, refusal, "durable-invalidation-worker")
                                decision_completed = True
                                continue
                            await self._run_local_critical(
                                f"worker {worker_id} stage routing for issue #{item_number}",
                                self._route_issue_stages_authoritatively,
                                repo_name,
                                int(item_number),
                                candidate.data,
                            )
                            # Persist review-needed work before the legacy
                            # inline validator runs. Missing/ERROR/in-flight
                            # identities therefore remain recoverable even if
                            # validation raises or the process stops.
                            validation_error: Optional[BaseException] = None
                            try:
                                await self._run_local_critical(
                                    f"worker {worker_id} submitted-parent validation for issue #{item_number}",
                                    self._validate_submitted_parent_generation_for_child,
                                    repo_name,
                                    int(item_number),
                                    candidate.data,
                                )
                            except (Exception, asyncio.CancelledError) as exc:
                                # Post-validation reconciliation must not
                                # replace an already unfinished validation (or
                                # cancellation) with a terminal metadata
                                # refusal. Preserve the earlier disposition as
                                # the authority for this claimed generation.
                                validation_error = exc
                            if self.is_draining:
                                # Validation is already durable, but admission
                                # has closed for the next authoritative stage.
                                # Leave this generation (and any newer one)
                                # unacknowledged so startup can reconcile it.
                                return
                            try:
                                # Validation may have persisted only a subset
                                # before ERROR. Re-read durable decisions so the
                                # lane retains exactly the retryable identities.
                                routing_started = await self._run_local_critical(
                                    f"worker {worker_id} post-validation stage routing for issue #{item_number}",
                                    self._route_issue_stages_after_validation_if_admitted,
                                    repo_name,
                                    int(item_number),
                                    candidate.data,
                                    skip_unentered_on_drain=True,
                                )
                            except (Exception, asyncio.CancelledError):
                                if validation_error is not None:
                                    raise validation_error
                                raise
                            if not routing_started:
                                return
                            if validation_error is not None:
                                raise validation_error
                            if self.is_draining:
                                return

                    logger.info(f"Worker {worker_id} processing {candidate.type} #{item_number}")
                    heartbeat(f"worker-{worker_id}:processing", f"{candidate.type} #{item_number}")

                    # An invalidation candidate was fetched strictly above. Do
                    # not overwrite that authority with the cached closed-state
                    # helper: a reopened entity may still have a cached closed
                    # representation. Direct/operator candidates retain their
                    # existing explicit closed-state check.
                    is_closed = candidate.data.get("state") == "closed" if invalidation_claim is not None else is_item_closed_on_github(repo_name, candidate.type, item_number, self.github)
                    if is_closed:
                        logger.info(f"Worker {worker_id} skipping closed {candidate.type} #{item_number}")
                        if candidate.type == "pr":
                            key = candidate.approval_wait_key
                            if invalidation_claim is not None and key and await asyncio.to_thread(self._approval_wait_key, repo_name, int(item_number), previous=key) == key:
                                await asyncio.to_thread(self.invalidations.defer, invalidation_claim, EXTERNAL_MERGE_APPROVAL_WAIT, time.time() + EXTERNAL_MERGE_APPROVAL_RECHECK_SECONDS, key)
                                deferral_committed = True
                                if self._invalidation_wake_event is not None:
                                    self._invalidation_wake_event.set()
                                continue
                            # A conflict during this strict refresh must survive until the next claim.
                            merge_outcome = candidate.refreshed_merge if invalidation_claim is not None else None
                            if merge_outcome is None:
                                merge_outcome = await asyncio.to_thread(self._reconcile_closed_product_merge_outcome, repo_name, int(item_number))
                            terminal_nondelivery = invalidation_claim is not None and merge_outcome.closed_without_delivery
                            if not (merge_outcome.permitted_to_finalize or terminal_nondelivery):
                                if invalidation_claim is not None:
                                    # Conflicting refresh and policy snapshots cannot establish a passive wait.
                                    await asyncio.to_thread(self.invalidations.defer, invalidation_claim, "Awaiting attributable product integration", time.time() + 60, "pr-merge-reconciliation")
                                    deferral_committed = True
                                continue
                            # This state came from the validated HTTP snapshot above.
                            # A retirement failure leaves completion false, so
                            # the generation remains durable and retryable.
                            await asyncio.to_thread(self.invalidations.retire_ci_watches, repo_name, int(item_number))
                            # Issue #2148 REQ-001: this terminal early-return path
                            # (a closed PR observed via invalidation/refresh, not
                            # ordinary mutating PR work) must still make the old
                            # owner eligible for reclamation.
                            await asyncio.to_thread(self._schedule_pr_owner_reclamation, repo_name, candidate.data)
                            if terminal_nondelivery:
                                try:
                                    with get_trace_collector().start_execution(repository=repo_name, item_type="pr", item_number=int(item_number), origin="durable-invalidation-worker", stage_id="pr.closed-nondelivery", label=f"pr#{item_number} closed without delivery") as handle:
                                        _record_pr_stage_result(int(item_number), "pr.closed-nondelivery", f"pr#{item_number} closed without delivery", Outcome.COMPLETED, {"reason": merge_outcome.reason, "work_settled": False})
                                        handle.set_outcome(Outcome.COMPLETED)
                                except Exception:
                                    logger.opt(exception=True).debug("Closed PR non-delivery diagnostic failed; preserving retirement")
                            self.notify_pr_merged_or_closed()
                        decision_completed = True
                        continue

                    get_trace_logger().log("Worker", f"Worker {worker_id} started processing {candidate.type} #{item_number}", item_type=candidate.type, item_number=item_number, details={"worker_id": worker_id})

                    # Process candidate
                    if candidate.type == "issue" and invalidation_claim is not None:
                        try:
                            result = await self._run_local_critical(
                                f"worker {worker_id} {candidate.type} #{item_number}",
                                partial(self._process_single_candidate, origin="durable-invalidation-worker"),
                                repo_name,
                                candidate,
                            )
                            unfinished_processing_disposition = bool(result.error) and not result.definitive_parent_refusal
                        finally:
                            # Ordinary standalone validation occurs inside the
                            # processing path. Consume any newly durable READY
                            # or BLOCKED decision before acknowledging the
                            # invalidation, including when later admission
                            # raises after decision persistence.
                            await self._run_local_critical(
                                f"worker {worker_id} final stage routing for issue #{item_number}",
                                self._refresh_issue_stage_routing,
                                repo_name,
                                int(item_number),
                            )
                    else:
                        result = await self._run_local_critical(
                            f"worker {worker_id} {candidate.type} #{item_number}",
                            partial(self._process_single_candidate, origin="durable-invalidation-worker"),
                            repo_name,
                            candidate,
                        )
                    if result.definitive_parent_refusal and result.error:
                        # A relationship refusal completes the evaluation only
                        # after all obsolete target-owned lane work is durably
                        # retired.  This cleanup is independent of repairing or
                        # even parsing the rejected declaration.
                        await asyncio.to_thread(
                            self.issue_stage_routing.retire_refused_target,
                            repo_name,
                            int(item_number),
                        )
                        definitive_refusal_reason = result.error
                    decision_completed = (not bool(result.error) or result.blocked_cacheable or result.definitive_parent_refusal) and not (candidate.urgent_admission and result.capacity_deferred)
                    read_wait = result.dispatch_result.read_deferral if result.dispatch_result is not None else None
                    if invalidation_claim is not None and candidate.type == "issue" and read_wait is not None:
                        decision_completed = False
                        try:
                            retained = await asyncio.to_thread(self.invalidations.defer, invalidation_claim, "issue_provider_read_deferred", max(read_wait.retry_at, result.retry_not_before or 0))
                        except Exception as persistence_error:
                            stop_after_persistence_failure = True
                            self._record_worker_failure_backoff(invalidation_claim, Outcome.FAILED, None)
                            raise RuntimeError("Issue provider read-wait persistence failed") from persistence_error
                        deferral_committed = True
                        self._record_issue_provider_read_wait(result, retained.retry_not_before)
                        if self._invalidation_wake_event is not None:
                            self._invalidation_wake_event.set()
                    elif invalidation_claim is not None and candidate.type == "issue" and result.refill_retry_required and result.retry_not_before is not None:
                        await asyncio.to_thread(self.invalidations.defer, invalidation_claim, result.target_reason or "Specification intake awaits native evidence", result.retry_not_before, "specification-intake")
                        decision_completed = False
                        deferral_committed = True
                    retry_failed_processing = bool(result.error) and not decision_completed

                    if invalidation_claim is not None and candidate.type == "pr" and result.capacity_deferred and not result.error:
                        decision_completed = False
                        try:
                            await asyncio.to_thread(self.invalidations.retain_pr_capacity_wait, invalidation_claim, result.retry_not_before)
                        except Exception:
                            stop_after_persistence_failure = True
                            self._record_pr_capacity_wait(invalidation_claim.identity, Outcome.FAILED, "capacity_wait_persistence_failed")
                            raise
                        deferral_committed = True
                        # Parking the claim makes overdue CI watches visible again.
                        # Recompute deadlines without releasing the capacity guard.
                        if self._invalidation_wake_event is not None:
                            self._invalidation_wake_event.set()
                        self._record_pr_capacity_wait(invalidation_claim.identity, Outcome.DEFERRED, "implementation_capacity_unavailable")

                    if invalidation_claim is not None and not deferral_committed and candidate.type == "pr" and result.outcome is PRProcessingOutcome.DEFERRED and result.retry_not_before is not None:
                        # Timed PR processing waits are never completion, even if
                        # persisting their wake fails. Retain this claim rather than allowing
                        # the generic finalizer to acknowledge or release it.
                        decision_completed = False
                        try:
                            retained = await asyncio.to_thread(
                                self.invalidations.defer,
                                invalidation_claim,
                                result.target_reason or "two-tier review work remains pending",
                                result.retry_not_before,
                                "pr-processing-cycle" if result.target_reason else "pr-review-cycle",
                            )
                        except Exception as persistence_error:
                            stop_after_persistence_failure = True
                            self._record_worker_failure_backoff(invalidation_claim, Outcome.FAILED, None)
                            raise RuntimeError("Pending PR processing retry persistence failed") from persistence_error
                        deferral_committed = True
                        logger.info(
                            "Retained PR processing wake repository={} pr={} retry_at={}",
                            repo_name,
                            item_number,
                            retained.retry_not_before,
                        )
                        if self._invalidation_wake_event is not None:
                            self._invalidation_wake_event.set()

                    if candidate.type == "issue" and result.target_outcome is ExplicitTargetOutcome.DEFERRED:
                        diagnostic = result.target_reason or "; ".join(result.actions) or result.error or "pending evaluation"
                        logger.info("Worker {} deferred issue #{}: {}", worker_id, item_number, diagnostic)
                        get_trace_logger().log(
                            "Worker",
                            f"Worker {worker_id} deferred issue #{item_number}",
                            item_type="issue",
                            item_number=item_number,
                            details={"worker_id": worker_id, "outcome": ExplicitTargetOutcome.DEFERRED.value, "actions": result.actions},
                        )
                    elif (candidate.type == "issue" or (candidate.type == "pr" and not result.error)) and result.target_outcome is ExplicitTargetOutcome.SKIPPED:
                        diagnostic = result.target_reason or "; ".join(result.actions) or "evaluation skipped"
                        logger.info("Worker {} evaluated/skipped {} #{}: {}", worker_id, candidate.type, item_number, diagnostic)
                        get_trace_logger().log(
                            "Worker",
                            f"Worker {worker_id} evaluated/skipped {candidate.type} #{item_number}",
                            item_type=candidate.type,
                            item_number=item_number,
                            details={"worker_id": worker_id, "outcome": ExplicitTargetOutcome.SKIPPED.value, "actions": result.actions, **({"reason": diagnostic} if candidate.type == "pr" else {})},
                        )
                    elif result.error:
                        logger.error(f"Worker {worker_id} failed to process {candidate.type} #{item_number}: {result.error}")
                        get_trace_logger().log("Worker", f"Worker {worker_id} failed to process {candidate.type} #{item_number}", item_type=candidate.type, item_number=item_number, details={"worker_id": worker_id, "error": result.error})
                    elif candidate.type == "pr" and result.outcome is PRProcessingOutcome.BLOCKED:
                        diagnostic = result.target_reason or "; ".join(result.actions)
                        logger.warning("Worker {} blocked pr #{}: {}", worker_id, item_number, diagnostic)
                        get_trace_logger().log("Worker", f"Worker {worker_id} blocked pr #{item_number}", item_type="pr", item_number=item_number, details={"worker_id": worker_id, "outcome": "blocked", "reason": diagnostic, "actions": result.actions, "requires_external_intervention": True})
                    elif candidate.type == "pr" and result.outcome is PRProcessingOutcome.DEFERRED:
                        diagnostic = "; ".join(result.actions)
                        logger.info(f"Worker {worker_id} deferred pr #{item_number}: {diagnostic}")
                        get_trace_logger().log("Worker", f"Worker {worker_id} deferred pr #{item_number}", item_type="pr", item_number=item_number, details={"worker_id": worker_id, "outcome": result.outcome.value, "actions": result.actions})
                    elif candidate.type == "pr":
                        logger.info("Worker {} evaluated pr #{}: {}", worker_id, item_number, "; ".join(result.actions))
                        get_trace_logger().log("Worker", f"Worker {worker_id} evaluated pr #{item_number}", item_type="pr", item_number=item_number, details={"worker_id": worker_id, "outcome": "evaluated", "actions": result.actions, "effect_confirmation": "not_inferred"})
                    else:
                        logger.info(f"Worker {worker_id} successfully processed {candidate.type} #{item_number}")
                        get_trace_logger().log("Worker", f"Worker {worker_id} successfully processed {candidate.type} #{item_number}", item_type=candidate.type, item_number=item_number, details={"worker_id": worker_id})

                    # Check if PR was merged or closed during candidate processing
                    if self._check_if_pr_merged_or_closed(candidate, result):
                        self.notify_pr_merged_or_closed()

                except asyncio.CancelledError:
                    logger.info(f"Worker {worker_id} cancelled")
                    get_health_monitor().record_event("worker_exit", f"worker {worker_id} cancelled", f"{candidate.type} #{item_number}")
                    raise
                except Exception as e:
                    deferred = e if isinstance(e, GitHubRequestDeferred) else _reconciliation_admission_deferral(e)
                    if deferred is not None:
                        if invalidation_claim is None:
                            raise
                        context = deferred.outcome.context
                        try:
                            retained = await asyncio.to_thread(
                                self.invalidations.defer,
                                invalidation_claim,
                                deferred.reason,
                                deferred.retry_at,
                                context.api_origin,
                            )
                        except Exception as persistence_error:
                            stop_after_persistence_failure = True
                            logger.opt(exception=True).error("Failed to persist authoritative-refresh deferral " f"repository={repo_name} entity={candidate.type}#{item_number} " f"reason={deferred.reason} api_origin={context.api_origin}: {persistence_error}")
                            get_health_monitor().record_event(
                                "worker_error",
                                f"worker {worker_id}: deferral persistence failed: {type(persistence_error).__name__}",
                                f"{candidate.type} #{item_number}",
                            )
                        else:
                            deferral_committed = True
                            log = logger.error if deferred.reason == "governor_state_unavailable" else logger.warning
                            log("Authoritative refresh safely deferred " f"repository={repo_name} entity={candidate.type}#{item_number} " f"reason={retained.reason} retry_at={retained.retry_not_before} " f"api_origin={retained.api_origin or 'unknown'}")
                            if self._invalidation_wake_event is not None:
                                self._invalidation_wake_event.set()
                    elif isinstance(e, ParentSpecificationError) and invalidation_claim is not None and candidate.type == "issue" and not unfinished_processing_disposition:
                        # Typed production reconciliation failures are
                        # definitive.  Arbitrary BLOCKED results and exception
                        # message text never enter this path.
                        try:
                            await asyncio.to_thread(
                                self.issue_stage_routing.retire_refused_target,
                                repo_name,
                                int(item_number),
                            )
                        except Exception:
                            retry_failed_processing = True
                            logger.opt(exception=True).error(
                                "Failed to retire refused Issue work repository={} issue={} generation={}",
                                repo_name,
                                item_number,
                                invalidation_claim.generation,
                            )
                        else:
                            definitive_refusal_reason = str(e)
                            decision_completed = True
                    else:
                        logger.opt(exception=True).error(f"Worker {worker_id} error processing candidate: {e}")
                        get_health_monitor().record_event("worker_error", f"worker {worker_id}: {type(e).__name__}: {e}", f"{candidate.type} #{item_number}")
                        retry_failed_processing = True
                finally:
                    completion_transition = None
                    if invalidation_claim is not None:
                        if decision_completed:
                            completion_transition = self.invalidations.complete_with_outcome(invalidation_claim)
                        elif not deferral_committed and not stop_after_persistence_failure and retry_failed_processing:
                            try:
                                retained = await asyncio.to_thread(
                                    self.invalidations.defer,
                                    invalidation_claim,
                                    "operational_processing_failure",
                                    time.time() + PROCESSING_FAILURE_BACKOFF_SECONDS,
                                )
                            except Exception as persistence_error:
                                stop_after_persistence_failure = True
                                logger.opt(exception=True).error("Failed to persist worker failure backoff repository={} entity={}#{}: {}", repo_name, candidate.type, item_number, persistence_error)
                                self._record_worker_failure_backoff(invalidation_claim, Outcome.FAILED, None)
                            else:
                                deferral_committed = True
                                self._record_worker_failure_backoff(invalidation_claim, Outcome.DEFERRED, retained.retry_not_before)
                                if self._invalidation_wake_event is not None:
                                    self._invalidation_wake_event.set()
                        elif not deferral_committed and not stop_after_persistence_failure:
                            self.invalidations.release(invalidation_claim)
                            # Uncommitted/cancelled work remains recoverable;
                            # caught operational failures retain their own
                            # durable deadline before reaching this branch.
                            if self._invalidation_wake_event is not None:
                                asyncio.get_running_loop().call_later(60, self._invalidation_wake_event.set)
                    if repo_job_scope is not None:
                        self._record_dependency_claim_acknowledgement(repo_name, repo_job_scope, invalidation_claim, decision_completed, completion_transition)
                    if definitive_refusal_reason is not None and invalidation_claim is not None:
                        acknowledgement = completion_transition.outcome.value if completion_transition is not None else "not-attempted"
                        logger.warning(
                            "Completed BLOCKED Parent-Issue evaluation repository={} issue={} generation={} reason={} acknowledgement={}",
                            repo_name,
                            item_number,
                            invalidation_claim.generation,
                            definitive_refusal_reason,
                            acknowledgement,
                        )
                        get_trace_logger().log(
                            "Worker",
                            f"Issue #{item_number} Parent-Issue evaluation blocked",
                            item_type="issue",
                            item_number=item_number,
                            details={
                                "worker_id": worker_id,
                                "repository": repo_name,
                                "generation": invalidation_claim.generation,
                                "reason": definitive_refusal_reason,
                                "acknowledgement": acknowledgement,
                                "outcome": "blocked",
                            },
                        )
                    self.active_workers[worker_id] = None
                    self.queue.task_done()
                    if decision_completed:
                        await self._enqueue_pending_invalidations(repo_name)
                        # PR processing may have registered the first CI watch
                        # after the scheduler parked with no timer. Recompute its
                        # durable deadlines, including all later checkpoint wakes.
                        if candidate.type == "pr" and self._invalidation_wake_event is not None:
                            self._invalidation_wake_event.set()
                if self.is_draining:
                    logger.info(f"Worker {worker_id} reached its graceful drain checkpoint")
                    return
                if stop_after_persistence_failure:
                    logger.error(f"Worker {worker_id} stopped after deferral persistence failure")
                    return

    @staticmethod
    def _record_worker_failure_backoff(claim: ClaimedInvalidation, outcome: Outcome, retry_at: Optional[float]) -> None:
        """Observe the committed retry transition without governing its outcome."""
        try:
            identity = claim.identity
            collector = get_trace_collector()
            facts = {"reason": "retry_state_persistence_failed" if outcome is Outcome.FAILED else "operational_processing_failure", "retry_at": retry_at, "generation": claim.generation}
            with collector.start_execution(
                repository=identity.repository,
                item_type=identity.entity_type,
                item_number=identity.number,
                origin="durable-invalidation-worker",
                stage_id="worker.failure-backoff",
                label=f"{identity.entity_type}#{identity.number} failed reevaluation retry",
            ) as handle:
                collector.record_event(EventKind.STAGE_RESULT, stage_id="worker.failure-backoff", origin="durable-invalidation-worker", outcome=outcome, facts=facts)
                handle.set_outcome(outcome)
        except Exception:
            logger.opt(exception=True).debug("Worker failure-backoff diagnostic recording failed; preserving durable outcome")

    def _record_recovered_dependency_work(self, repo_name: str, recovered_identities: list[EntityIdentity]) -> None:
        """Record startup-recovered dependency-rescan work (REQ-001, REQ-004).

        Documents "known pending work exists as of now" only -- it never
        reconstructs a lost original trigger, delivery, or execution.
        Diagnostic-recorder failures are caught and never affect startup.
        """
        target = resolve_repo_job_target(repo_name, RepoJobKind.DEPENDENCY_RESCAN.value)
        if target is None:
            return
        for identity in recovered_identities:
            if identity.entity_type != "dependency":
                continue
            try:
                get_repo_job_trace_collector().record_recovered(
                    target,
                    origin="startup-recovery",
                    label=f"{repo_name} dependency-rescan work recovered at startup",
                    facts=RepoJobFacts(queue_phase="dirty"),
                )
            except Exception:
                logger.opt(exception=True).debug("Diagnostic trace recording failed for recovered dependency-rescan work; continuing")

    def _record_dependency_claim_acknowledgement(
        self,
        repo_name: str,
        scope: RepoJobExecutionScope,
        invalidation_claim: Optional[ClaimedInvalidation],
        decision_completed: bool,
        completion_transition: Optional[CompletionTransition],
    ) -> None:
        """Record the dependency-rescan job's own claim-acknowledgement outcome (REQ-007, REQ-008).

        Recorded against the execution `scope` captured while the scan ran,
        even though that execution's own `execution-finished` observation
        was already emitted before the outer worker loop reaches its claim
        completion/release -- this call attaches a late stage-reached fact to
        the same execution id rather than reopening or duplicating it.
        Never raises: a diagnostic failure here must never mask, or be
        confused with, the real claim outcome it describes.
        """
        try:
            collector = get_repo_job_trace_collector()
            if completion_transition is not None:
                if completion_transition.outcome is CompletionOutcome.CLEARED:
                    outcome, disposition = Outcome.COMPLETED, completion_transition.outcome.value
                elif completion_transition.outcome is CompletionOutcome.FOLLOWUP_PENDING:
                    outcome, disposition = Outcome.DEFERRED, completion_transition.outcome.value
                else:
                    outcome, disposition = Outcome.FAILED, completion_transition.outcome.value
                facts = RepoJobFacts(handoff_disposition=disposition, observed_invalidation_generation=completion_transition.latest_generation)
            elif invalidation_claim is not None and not decision_completed:
                outcome = Outcome.FAILED
                facts = RepoJobFacts(failure_reason="dependency_claim_released_without_completion")
            else:
                outcome = Outcome.UNKNOWN
                facts = None
            collector.record_stage_reached(
                "dependency-rescan.claim-acknowledged",
                origin="durable-invalidation-worker",
                label=f"{repo_name} dependency-rescan claim acknowledgement",
                outcome=outcome,
                facts=facts,
                scope=scope,
            )
        except Exception:
            logger.opt(exception=True).debug("Diagnostic trace recording failed for dependency-rescan claim acknowledgement; continuing")

    async def _expand_dependency_obligation(self, repo_name: str) -> Optional[RepoJobExecutionScope]:
        """Discover affected Issues from a complete, current open-Issue scan.

        Discovery deliberately precedes candidate filtering and does not rely
        on native reverse edges.  Each discovered identity becomes its own
        durable generation before the scoped obligation is acknowledged.

        Opens its own `RepoJobExecutionScope` (Issue #2001) covering
        enumeration and every handoff; returns that scope (or None when
        diagnostics are unavailable) so the caller can attach the later
        claim-acknowledgement observation to the same execution id. A
        diagnostic failure here never blocks or changes the real scan.
        """
        target = resolve_repo_job_target(repo_name, RepoJobKind.DEPENDENCY_RESCAN.value)
        collector = get_repo_job_trace_collector()
        handle = None
        if target is not None:
            try:
                prior_refs = tuple(observation.observation_id for observation in unassociated_observations_for_target(collector.get_snapshot(target), target))
                handle = collector.start_execution(
                    target,
                    origin="durable-invalidation-worker",
                    stage_id="dependency-rescan.execution",
                    label=f"{repo_name} dependency-rescan execution",
                    facts=RepoJobFacts(source_observation_refs=prior_refs),
                )
            except Exception:
                logger.opt(exception=True).debug("Diagnostic trace recording failed opening dependency-rescan execution scope; continuing untraced")
                handle = None
        if handle is None:
            await self._expand_dependency_obligation_impl(repo_name, collector, None)
            return None
        with handle:
            await self._expand_dependency_obligation_impl(repo_name, collector, handle)
            return handle.scope

    async def _expand_dependency_obligation_impl(self, repo_name: str, collector: RepoJobTraceCollector, handle: Optional[RepoJobExecutionHandle]) -> None:
        def record_stage(stage_id: str, label: str, outcome: Optional[Outcome] = None, facts: Optional[RepoJobFacts] = None) -> None:
            if handle is None:
                return
            try:
                collector.record_stage_reached(stage_id, origin="durable-invalidation-worker", label=label, outcome=outcome, facts=facts)
            except Exception:
                logger.opt(exception=True).debug("Diagnostic trace recording failed for dependency-rescan stage {}; continuing", stage_id)

        record_stage("dependency-rescan.enumeration-started", f"{repo_name} dependency-rescan enumeration started")
        try:
            entities = await asyncio.to_thread(self.github.get_open_entities_strict, repo_name)
        except Exception:
            record_stage("dependency-rescan.enumeration-failed", f"{repo_name} dependency-rescan enumeration failed", outcome=Outcome.FAILED, facts=RepoJobFacts(scan_available=False))
            raise
        issues = getattr(entities, "issues", None)
        if not isinstance(issues, list):
            record_stage("dependency-rescan.enumeration-failed", f"{repo_name} dependency-rescan enumeration malformed", outcome=Outcome.FAILED, facts=RepoJobFacts(scan_available=False))
            raise RuntimeError("authoritative dependency discovery returned malformed Issues")
        record_stage(
            "dependency-rescan.enumeration-completed",
            f"{repo_name} dependency-rescan enumeration completed",
            outcome=Outcome.COMPLETED,
            facts=RepoJobFacts(scan_available=True, discovered_issue_count=len(issues)),
        )

        for issue in issues:
            number = getattr(issue, "number", None)
            if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
                record_stage(
                    "dependency-rescan.enumeration-failed",
                    f"{repo_name} dependency-rescan enumeration returned an invalid Issue",
                    outcome=Outcome.FAILED,
                    facts=RepoJobFacts(scan_available=False, discovered_issue_count=len(issues)),
                )
                raise RuntimeError("authoritative dependency discovery returned an invalid Issue")
            deadline = issue_stabilization_deadline(issue.created_at) if issue.created_at is not None else None
            try:
                await self.invalidate_entity(repo_name, "issue", number, not_before=deadline)
            except Exception:
                self._record_dependency_rescan_completion(collector, handle, record_stage, repo_name, len(issues), outcome=Outcome.FAILED)
                raise

        self._record_dependency_rescan_completion(collector, handle, record_stage, repo_name, len(issues), outcome=Outcome.COMPLETED)
        if handle is not None:
            handle.set_outcome(Outcome.COMPLETED)

    def _record_dependency_rescan_completion(
        self,
        collector: RepoJobTraceCollector,
        handle: Optional[RepoJobExecutionHandle],
        record_stage,
        repo_name: str,
        discovered_issue_count: int,
        outcome: Outcome,
    ) -> None:
        """Derive REQ-006's per-attempt handoff totals from this execution's own recorded handoffs.

        Reading the totals back from the observations this same attempt just
        published (rather than a separately maintained counter) keeps one
        source of truth: the totals can never drift from what a reader would
        independently recompute from the retained evidence.
        """
        attempted = confirmed = failed_or_unconfirmed = new_pending = coalesced = followup_required = 0
        if handle is not None:
            try:
                snapshot = collector.get_snapshot(resolve_repo_job_target(repo_name, RepoJobKind.DEPENDENCY_RESCAN.value))
                handoffs = [o for o in observations_for_execution(snapshot, handle.scope.execution_id) if o.stage_id == "dependency-rescan.handoff"]
                attempted = len(handoffs)
                for observation in handoffs:
                    if observation.outcome == Outcome.COMPLETED.value:
                        confirmed += 1
                    else:
                        failed_or_unconfirmed += 1
                    disposition = observation.facts.handoff_disposition if observation.facts is not None else None
                    if disposition == InvalidationDisposition.NEW_PENDING.value:
                        new_pending += 1
                    elif disposition == InvalidationDisposition.COALESCED.value:
                        coalesced += 1
                    elif disposition == InvalidationDisposition.FOLLOWUP_REQUIRED.value:
                        followup_required += 1
            except Exception:
                logger.opt(exception=True).debug("Diagnostic trace recording failed tallying dependency-rescan handoffs; continuing")
        record_stage(
            "dependency-rescan.completed",
            f"{repo_name} dependency-rescan {'completed' if outcome is Outcome.COMPLETED else 'incomplete'}",
            outcome=outcome,
            facts=RepoJobFacts(
                discovered_issue_count=discovered_issue_count,
                attempted_handoff_count=attempted,
                confirmed_handoff_count=confirmed,
                failed_or_unconfirmed_handoff_count=failed_or_unconfirmed,
                new_pending_handoff_count=new_pending,
                coalesced_handoff_count=coalesced,
                followup_required_handoff_count=followup_required,
            ),
        )

    async def invalidate_entity(
        self,
        repo_name: str,
        entity_type: str,
        number: int,
        delivery_id: Optional[str] = None,
        event_type: Optional[str] = None,
        action: Optional[str] = None,
        not_before: Optional[float] = None,
        urgent_admission: bool = False,
        issue_snapshot: Optional[dict[str, object]] = None,
        dependency_trigger_issue_refs: Optional[Sequence[int]] = None,
        *,
        undiscovered_pr_only: bool = False,
    ) -> bool:
        """Durably mark an entity dirty and arrange an authoritative reevaluation.

        `dependency_trigger_issue_refs` is diagnostic-only (Issue #2001): the
        positively identified source Issue reference(s) that produced this
        call, used solely to record dependency-rescan intake/handoff
        evidence. It never changes admission, coalescing, or scheduling.
        """
        # Fence in-flight negative decisions before yielding to queue I/O. These
        # observations may stop work, but never replace authoritative admission.
        self.issue_admission_cache.invalidate(repo_name)
        if entity_type == "issue" and event_type is not None:
            if event_type == "issues" and action not in {"deleted", "transferred"} and issue_snapshot is not None and issue_snapshot.get("number") == number:
                self.dependency_observations.observe(repo_name, issue_snapshot)
            elif event_type != "issue_comment":
                self.dependency_observations.invalidate(repo_name, number)
        if issue_snapshot is not None:
            self.issue_admission_cache.observe(repo_name, issue_snapshot)
        self.github_request_governor.wake_admission_waiters()

        dependency_job_target = resolve_repo_job_target(repo_name, RepoJobKind.DEPENDENCY_RESCAN.value) if entity_type == "dependency" else None
        ambient_scope = current_repo_job_scope()
        handoff_scope = ambient_scope if (entity_type == "issue" and ambient_scope is not None and ambient_scope.repository == repo_name and ambient_scope.job_kind == RepoJobKind.DEPENDENCY_RESCAN.value) else None

        try:
            transition = await asyncio.to_thread(
                self.invalidations.invalidate_with_transition,
                EntityIdentity(repo_name, entity_type, number),
                delivery_id,
                event_type,
                action,
                not_before,
                urgent_admission,
                pr_already_observed=partial(self.open_target_observations.contains, "pr", number) if undiscovered_pr_only else None,
            )
        except Exception:
            self._record_dependency_invalidation_failure(dependency_job_target, handoff_scope, number, event_type, action, delivery_id, dependency_trigger_issue_refs)
            raise
        accepted = transition.accepted
        if undiscovered_pr_only and not accepted:
            return False
        if dependency_job_target is not None:
            self._record_dependency_intake(dependency_job_target, transition, event_type, action, delivery_id, dependency_trigger_issue_refs)
        if handoff_scope is not None:
            self._record_dependency_handoff(handoff_scope, number, transition, not_before)
        associated_pr_invalidated = False
        if entity_type == "issue":
            # Contract edits invalidate every associated same-head PR. This
            # reverse relationship is established from the last complete
            # authoritative manifest set, never from a webhook body.
            for pr_number in self.review_adjudications.store.affected_prs(repo_name, number):
                associated_pr_invalidated = await asyncio.to_thread(self.invalidations.invalidate, EntityIdentity(repo_name, "pr", pr_number)) or associated_pr_invalidated
                self.review_adjudications.mark_unavailable(repo_name, pr_number, "contributing Issue invalidated")
        elif entity_type == "pr":
            self.review_adjudications.mark_unavailable(repo_name, number, "PR evidence invalidated")
        if accepted and entity_type == "issue" and event_type is not None:
            await asyncio.to_thread(self.invalidations.wake_dependency_waiters, repo_name)
        if (accepted or associated_pr_invalidated) and not self.is_draining:
            await self._enqueue_pending_invalidations(repo_name)
            if self._invalidation_wake_event is not None:
                self._invalidation_wake_event.set()
        return accepted

    async def accept_private_reevaluation(
        self,
        *,
        operation_id: str,
        repository: str,
        channel: str,
        target_type: str,
        target_number: int,
        expected_process_run_id: str,
        expected_deployment_generation: str,
        current_process_run_id: str,
        current_deployment_generation: str,
    ) -> tuple[ReevaluationReceipt, bool]:
        """Admit one incarnation-bound command through the ordinary durable queue."""
        target = EntityIdentity(repository, target_type, target_number)
        # Historical receipts are immutable observations. They deliberately do
        # not depend on the accepting worker still being alive.
        existing = await asyncio.to_thread(self.invalidations.get_reevaluation_receipt, operation_id)
        if existing is not None:
            matches = (
                existing.repository == repository
                and existing.channel == channel
                and existing.target_type == target_type
                and existing.target_number == target_number
                and existing.requested_process_run_id == expected_process_run_id
                and existing.requested_deployment_generation == expected_deployment_generation
            )
            if not matches:
                raise ReevaluationOperationConflict(operation_id)
            logger.info("Private reevaluation replay operation_id={} target={}#{} accepting_process_run_id={}", operation_id, target_type, target_number, existing.accepting_process_run_id)
            return existing, True

        receipt, replay = await asyncio.to_thread(
            self._commit_private_reevaluation,
            operation_id,
            repository,
            channel,
            target,
            expected_process_run_id,
            expected_deployment_generation,
            current_process_run_id,
            current_deployment_generation,
        )

        if not replay:
            self.github_request_governor.wake_admission_waiters()
            await self._enqueue_pending_invalidations(repository)
            if self._invalidation_wake_event is not None:
                self._invalidation_wake_event.set()
        logger.info("Private reevaluation {} operation_id={} target={}#{} process_run_id={} disposition={}", "replayed" if replay else "accepted", operation_id, target_type, target_number, current_process_run_id, receipt.disposition.value)
        return receipt, replay

    def _commit_private_reevaluation(
        self,
        operation_id: str,
        repository: str,
        channel: str,
        target: EntityIdentity,
        expected_process_run_id: str,
        expected_deployment_generation: str,
        current_process_run_id: str,
        current_deployment_generation: str,
    ) -> tuple[ReevaluationReceipt, bool]:
        """Own lifecycle ordering and the blocking durable acceptance boundary."""
        # This is the same lock used to close daemon admission. Running the
        # entire boundary in a worker thread keeps competing socket requests
        # reachable while preserving one order with synchronous shutdown.
        with self._lifecycle_lock:
            raced = self.invalidations.get_reevaluation_receipt(operation_id)
            if raced is not None:
                matches = (
                    raced.repository == repository
                    and raced.channel == channel
                    and raced.target_type == target.entity_type
                    and raced.target_number == target.number
                    and raced.requested_process_run_id == expected_process_run_id
                    and raced.requested_deployment_generation == expected_deployment_generation
                )
                if not matches:
                    raise ReevaluationOperationConflict(operation_id)
                return raced, True
            if self._lifecycle is not EngineLifecycle.RUNNING or not self.startup_reconciled or not self.daemon_serving:
                raise RuntimeError("worker_not_ready")
            if expected_process_run_id != current_process_run_id or expected_deployment_generation != current_deployment_generation:
                raise RuntimeError("wrong_incarnation")
            self.issue_admission_cache.invalidate(repository)
            associated: tuple[int, ...] = ()
            if target.entity_type == "issue":
                self.dependency_observations.invalidate(repository, target.number)
                associated = tuple(self.review_adjudications.store.affected_prs(repository, target.number))
                for pr_number in associated:
                    self.review_adjudications.mark_unavailable(repository, pr_number, "contributing Issue invalidated")
            else:
                self.review_adjudications.mark_unavailable(repository, target.number, "PR evidence invalidated")
            return self.invalidations.accept_management_reevaluation(
                operation_id=operation_id,
                repository=repository,
                channel=channel,
                target=target,
                requested_process_run_id=expected_process_run_id,
                requested_deployment_generation=expected_deployment_generation,
                accepting_process_run_id=current_process_run_id,
                accepting_deployment_generation=current_deployment_generation,
                associated_prs=associated,
            )

    @staticmethod
    def _dependency_trigger_facts(
        event_type: Optional[str],
        action: Optional[str],
        delivery_id: Optional[str],
        source_issue_refs: Optional[Sequence[int]],
        **extra: Any,
    ) -> RepoJobFacts:
        collector = get_repo_job_trace_collector()
        return RepoJobFacts(
            trigger_event=event_type,
            trigger_action=action,
            trigger_delivery_refs=collector.clip_trigger_delivery_refs((delivery_id,) if delivery_id else ()),
            source_issue_refs=collector.clip_source_issue_refs(tuple(source_issue_refs) if source_issue_refs else ()),
            **extra,
        )

    def _record_dependency_intake(
        self,
        target: RepoJobTarget,
        transition: InvalidationTransition,
        event_type: Optional[str],
        action: Optional[str],
        delivery_id: Optional[str],
        source_issue_refs: Optional[Sequence[int]],
    ) -> None:
        """Record REQ-003 dependency-triggering intake evidence.

        Records every call -- accepted, duplicate, or (via the caller's
        except-clause counterpart) failed -- as its own retained intake
        observation, never collapsing multiple retained triggers into only
        the last one. Diagnostic failures are caught and never affect the
        real intake outcome they describe.
        """
        try:
            queue_phase = transition.disposition.value if transition.accepted and transition.disposition is not None else ("duplicate_delivery" if not transition.accepted else None)
            get_repo_job_trace_collector().record_intake(
                target,
                origin="github-webhook" if event_type != "sentry" else "sentry-webhook",
                label=f"{target.repository} dependency-rescan intake",
                facts=self._dependency_trigger_facts(event_type, action, delivery_id, source_issue_refs, queue_phase=queue_phase),
            )
        except Exception:
            logger.opt(exception=True).debug("Diagnostic trace recording failed for dependency-rescan intake; continuing")

    def _record_dependency_handoff(
        self,
        scope: RepoJobExecutionScope,
        number: int,
        transition: InvalidationTransition,
        not_before: Optional[float],
    ) -> None:
        """Record one REQ-006 Issue invalidation handoff reached during an active dependency-rescan execution."""
        try:
            collector = get_repo_job_trace_collector()
            collector.record_stage_reached(
                "dependency-rescan.handoff",
                origin="durable-invalidation-worker",
                label=f"{scope.repository} dependency-rescan handoff to issue #{number}",
                outcome=Outcome.COMPLETED if transition.accepted else Outcome.FAILED,
                facts=RepoJobFacts(
                    target_issue_refs=collector.clip_target_issue_refs((number,)),
                    handoff_disposition=transition.disposition.value if transition.disposition is not None else None,
                    scheduled_retry_not_before=not_before,
                ),
                scope=scope,
            )
        except Exception:
            logger.opt(exception=True).debug("Diagnostic trace recording failed for dependency-rescan handoff to issue #{}; continuing", number)

    def _record_dependency_invalidation_failure(
        self,
        dependency_job_target: Optional[RepoJobTarget],
        handoff_scope: Optional[RepoJobExecutionScope],
        number: int,
        event_type: Optional[str],
        action: Optional[str],
        delivery_id: Optional[str],
        source_issue_refs: Optional[Sequence[int]],
    ) -> None:
        """Record a durable-persistence failure reaching REQ-003/REQ-006's intake or handoff boundary (AS-004, AS-006)."""
        try:
            collector = get_repo_job_trace_collector()
            if dependency_job_target is not None:
                collector.record_intake(
                    dependency_job_target,
                    origin="github-webhook" if event_type != "sentry" else "sentry-webhook",
                    label=f"{dependency_job_target.repository} dependency-rescan intake persistence failed",
                    facts=self._dependency_trigger_facts(event_type, action, delivery_id, source_issue_refs, failure_reason="persistence_failed"),
                )
            if handoff_scope is not None:
                collector.record_stage_reached(
                    "dependency-rescan.handoff",
                    origin="durable-invalidation-worker",
                    label=f"{handoff_scope.repository} dependency-rescan handoff to issue #{number} persistence failed",
                    outcome=Outcome.FAILED,
                    facts=RepoJobFacts(target_issue_refs=collector.clip_target_issue_refs((number,)), failure_reason="persistence_failed"),
                    scope=handoff_scope,
                )
        except Exception:
            logger.opt(exception=True).debug("Diagnostic trace recording failed for dependency-rescan persistence failure; continuing")

    def refresh_review_adjudications(self, repo_name: str, pr_data: Dict[str, Any]) -> tuple[AdjudicationSnapshot, ...]:
        """Refresh the production adjudication snapshot for a targeted PR."""
        number = pr_data.get("number")
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            raise ValueError("PR adjudication refresh requires a positive PR number")
        # Suspend first: strict configuration lookup itself can fail and must
        # never leave a previously positive snapshot consumable.
        self.review_adjudications.mark_unavailable(repo_name, number, "authorization policy refresh is pending")
        reviewer_ids = get_pr_review_allowlist_from_config(repo_name=repo_name)
        adjudicator_ids = get_review_adjudicator_allowlist_from_config(repo_name=repo_name)
        self.review_adjudications.apply_authorization_policy(repo_name, number, reviewer_ids or (), adjudicator_ids or ())
        if (not reviewer_ids or not adjudicator_ids) and not self.review_adjudications.store.ledgers_for_pr(repo_name, number):
            return ()
        authoritative = self.github.get_pull_request_metadata_strict(repo_name, number)
        require_admitted_pr_read(repo_name, number, authoritative)
        if not isinstance(authoritative, dict):
            raise RuntimeError(f"GitHub did not return authoritative PR metadata for PR #{number}")
        issue_numbers = extract_associated_issue_numbers(pr_data=authoritative)
        # The adjudication service selects the bound sole member for managed PRs.
        return self.review_adjudications.refresh(repo_name, number, authoritative, issue_numbers, reviewer_ids or (), adjudicator_ids or ())

    def get_review_adjudication_snapshots(self, repo_name: str, pr_number: int) -> tuple[AdjudicationSnapshot, ...]:
        """Expose persisted-before-publication observations to read-only consumers."""
        return self.review_adjudications.snapshots(repo_name, pr_number)

    def _defer_observed_dependency_wait(self, repo_name: str, number: int, claim: ClaimedInvalidation) -> bool:
        """Delivery receipts in the submitted family determine dependency readiness."""
        return False

    def _approval_wait_key(self, repository: str, number: int, native: Mapping | None = None, *, previous: str = "") -> str | None:
        from .specification_product_merge import product_merge_policy

        if self.config.review_without_merge_pr_url or self.config.development_pr_admission is not None:
            return None
        try:
            return product_merge_policy(self.github).approval_wait_key(repository, number, native, previous=previous)
        except Exception:
            return None

    async def _enqueue_pending_invalidations(self, repo_name: str) -> None:
        """Claim durable identities, fetch authoritative state, and queue decisions."""
        if self.is_draining:
            return
        async with self._invalidation_drain_lock:
            await asyncio.to_thread(self.invalidations.refresh_approval_waits, repo_name, lambda number, key: self._approval_wait_key(repo_name, number, previous=key) == key)
            while not self.is_draining and (claim := await asyncio.to_thread(self.invalidations.claim, repo_name)):
                # Only stable identity crosses the durable-to-memory boundary.
                # Authoritative state is fetched after a worker marks this claim
                # processing, so notifications received before that point coalesce.
                candidate = Candidate(
                    type=claim.identity.entity_type,
                    data={"number": claim.identity.number},
                    priority=1 if claim.identity.entity_type == "pr" else 0,
                    issue_number=claim.identity.number if claim.identity.entity_type == "issue" else None,
                    invalidation_generation=claim.generation,
                    urgent_admission=claim.urgent_admission,
                )
                await self.queue.put(candidate)

    def get_status(self) -> Dict[str, Any]:
        """Get the current status of the automation engine."""
        queue_items = list(self.queue._queue) if hasattr(self.queue, "_queue") else []

        # Helper to check if item is in queue or processing
        processing_map = {}  # (type, number) -> worker_id
        for wid, c in self.active_workers.items():
            if c:
                processing_map[(c.type, c.data.get("number"))] = wid

        queued_map = {}  # (type, number) -> priority
        for c in queue_items:
            queued_map[(c.type, c.data.get("number"))] = c.priority

        open_items_status = []
        observed_targets, open_target_observation = self.open_target_observations.snapshot()
        observed_prs = [{"number": item.number, "title": item.title, "created_at": item.created_at} for item in observed_targets if item.kind == "pr"]
        observed_issues = [{"number": item.number, "title": item.title, "created_at": item.created_at} for item in observed_targets if item.kind == "issue"]

        # Legacy callers may still supply advisory polling snapshots. They do
        # not turn an unobserved event-driven enumeration into a known empty.
        if open_target_observation["availability"] == "unavailable" and not observed_targets:
            observed_prs = self.open_prs_snapshot
            observed_issues = self.open_issues_snapshot

        # Process PRs
        for pr in observed_prs:
            number = pr.get("number")
            status_str = "Open"
            worker_id = processing_map.get(("pr", number))
            if worker_id is not None:
                status_str = f"Processing (Worker {worker_id})"
            elif ("pr", number) in queued_map:
                status_str = f"Queued (Priority {queued_map[('pr', number)]})"

            open_items_status.append(
                {
                    "type": "pr",
                    "number": number,
                    "title": pr.get("title"),
                    "status": status_str,
                    "created_at": pr.get("created_at"),
                }
            )

        # Process Issues
        for issue in observed_issues:
            number = issue.get("number")
            status_str = "Open"
            worker_id = processing_map.get(("issue", number))
            if worker_id is not None:
                status_str = f"Processing (Worker {worker_id})"
            elif ("issue", number) in queued_map:
                status_str = f"Queued (Priority {queued_map[('issue', number)]})"

            open_items_status.append(
                {
                    "type": "issue",
                    "number": number,
                    "title": issue.get("title"),
                    "status": status_str,
                    "created_at": issue.get("created_at"),
                }
            )

        status = {
            "lifecycle": self.lifecycle.value,
            # Diagnostic only: coarse worker/maintenance thread-ownership
            # descriptions, interrupted (not awaited) during graceful
            # draining. Never paid critical work by itself -- see
            # "protected_invocations" for what draining actually waits on
            # (Issue #2010 REQ-007).
            "local_critical_operations": list(self._critical_operations.values()),
            "protected_invocations": [
                {
                    "repository": u.repository,
                    "target": u.target,
                    "stage": u.stage,
                    "state": u.state.value,
                }
                for u in self.invocation_gate.unsettled_snapshot()
            ],
            "startup_reconciliation": {
                "complete": self.startup_reconciled,
                "error": self.startup_reconciliation_error,
            },
            "queue_length": self.queue.qsize(),
            "queue_items": [
                {
                    "type": c.type,
                    "number": c.data.get("number"),
                    "priority": c.priority,
                    "title": c.data.get("title"),
                }
                for c in queue_items
            ],
            "active_workers": {
                wid: (
                    {
                        "type": c.type,
                        "number": c.data.get("number"),
                        "title": c.data.get("title"),
                    }
                    if c
                    else None
                )
                for wid, c in self.active_workers.items()
            },
            "open_items": open_items_status,
            "open_target_observation": open_target_observation,
            "pending_work": self.pending_work_scheduler.snapshot() if self.pending_work_scheduler is not None else [],
            "merge_operations": self.merge_operation_scheduler.snapshot(),
            "refill_faults": [dataclasses.asdict(fault) for fault in self._refill_fault_snapshot()],
        }
        return status

    def _check_and_handle_closed_branch(self, repo_name: str) -> bool:
        """
        Check if the current branch corresponds to a closed PR or Issue and handle it.

        This method:
        1. Identifies the current branch
        2. Determines if it corresponds to a PR or Issue (by extracting number from branch name)
        3. Checks if that PR/Issue is closed on GitHub
        4. If closed, checkout main and call check_and_handle_closed_state

        Args:
            repo_name: Repository name in format 'owner/repo'

        Returns:
            True if processing should continue (item is not closed), False otherwise (will exit)
        """
        try:
            # Get current branch name
            current_branch = get_current_branch()
            if not current_branch:
                logger.debug("Could not get current branch, skipping closed branch check")
                return True

            logger.debug(f"Current branch: {current_branch}")

            # Extract issue/PR number from branch name
            # Branch naming convention: issue-<number> (not pr-<number>)
            item_number = extract_number_from_branch(current_branch)
            if item_number is None:
                logger.debug(f"Branch '{current_branch}' does not match issue/PR pattern, skipping closed branch check")
                return True

            # Determine item type based on branch name pattern
            # According to AGENTS.md, only 'issue-<number>' pattern is used
            # (pr-<number> pattern is prohibited)
            item_type = "issue"
            if "issue-" not in current_branch.lower():
                # If somehow we have a pr-<number> branch (shouldn't happen per AGENTS.md)
                # treat it as a PR
                item_type = "pr"

            logger.info(f"Found {item_type} #{item_number} in branch '{current_branch}', checking if closed...")

            # Get current item state from GitHub
            if item_type == "issue":
                # Use GitHubClient directly instead of repo object
                issue = self.github.get_issue(repo_name, item_number)
                current_item = self.github.get_issue_details(issue)
            else:
                # Use GitHubClient directly instead of repo object
                pr = self.github.get_pull_request(repo_name, item_number)
                current_item = self.github.get_pr_details(pr)

            # Check if item is closed
            if current_item.get("state") == "closed":
                logger.info(f"{item_type.capitalize()} #{item_number} is closed, switching to main branch and calling check_and_handle_closed_state")

                # Call check_and_handle_closed_state which will:
                # 1. Switch to main branch
                # 2. Return True if the item was closed and handled
                handled = check_and_handle_closed_state(
                    repo_name,
                    item_type,
                    item_number,
                    self.config,
                    self.github,
                    current_item=current_item,
                )
                # If it was handled (closed), return False to indicate we should stop
                # processing this item/branch and move on (e.g. return to main loop)
                return not handled

            # Item is not closed, continue processing
            logger.debug(f"{item_type.capitalize()} #{item_number} is open, continuing processing")
            return True

        except Exception as e:
            logger.warning(f"Failed to check/handle closed branch state: {e}")
            # Continue processing on error
            return True

    @ci_read_phase_method
    def _get_candidates(self, repo_name: str, max_items: Optional[int] = None) -> List[Candidate]:
        """Collect PR/Issue candidates with priority.

        Priority definitions:
        - 7: Breaking-change PR (breaking-change, breaking, api-change, deprecation, version-major)
        - 4: Urgent + unmergeable PR (highest priority after breaking-change)
        - 3: Urgent + mergeable PR or urgent issue
        - 2: Unmergeable PR needing conflict resolution
        - 1: PR requiring fixes (GH Actions failed but mergeable), or mergeable
             with passing checks but blocked awaiting corrective changes on the
             current HEAD per Auto-Coder's own adversarial review (issue #1731)
        - 0: Regular issues

        Sort order:
        - Priority descending (7 -> 0)
        - Creation time ascending (oldest first)
        """
        from .issue_context import extract_linked_issues_from_pr_body
        from .pr_processor import (
            _close_empty_pr,
            _dependency_bot_flag_decision,
            _dependency_bot_readiness_decision,
            _is_automatic_test_fix_enabled,
            _is_dependabot_pr,
            _is_feature_slotless_dependabot_pr,
            _reject_unsafe_codex_cloud_pr,
            evaluate_pr_ingress,
            is_current_head_adversarial_review_blocked,
        )
        from .pr_progress_policy import ProgressPhase, ProgressRoute, PRProgressInputs, PRProgressScope, select_pr_progress
        from .util.github_action import (
            _check_github_actions_status,
            check_github_actions_and_exit_if_in_progress,
        )

        candidates: List[Candidate] = []
        requeued_issue_numbers: set[int] = set()

        try:

            # Preload PR data and GitHub Actions statuses to avoid N+1 API calls
            # Optimized to use get_open_prs_json to batch fetch details
            # This replaces the need for get_open_pull_requests which triggers separate API calls
            pr_data_list = self.github.get_open_prs_json(repo_name)

            # Update snapshot
            self.open_prs_snapshot = pr_data_list

            # Sort by creation date ascending (oldest first) to match processing order expectation
            pr_data_list.sort(key=lambda x: x.get("created_at", ""))

            safe_pr_data_list = []
            guarded_open_pr_numbers: set[int] = set()
            withheld_open_pr_numbers: set[int] = set()
            for pr_data in pr_data_list:
                pr_number = pr_data.get("number")
                if not isinstance(pr_number, int):
                    logger.warning(f"Skipping PR missing/invalid number in data: {pr_data}")
                    continue

                from .pr_processor import _pr_automation_decision

                guard = _pr_automation_decision(self.github, repo_name, pr_number)
                if not guard.allowed:
                    if guard.blocked:
                        self._schedule_pending_pr_capacity_check(repo_name, pr_data, guard.paused)
                    guarded_open_pr_numbers.add(pr_number)
                    continue

                authority = evaluate_pr_ingress(self.github, repo_name, pr_data, automatic=True)
                if not authority.allow_ordinary_processing:
                    logger.info("PR #{} withheld at ingress: {}", pr_number, authority.reason)
                    withheld_open_pr_numbers.add(pr_number)
                    continue

                # Cleanup can close a PR, so it follows publication and bot
                # authority checks but still precedes label and CI scheduling.
                try:
                    unsafe_branch_result = _reject_unsafe_codex_cloud_pr(self.github, repo_name, pr_data, self.config, refresh_metadata=False)
                except PRAutomationRefused as exc:
                    if exc.decision.blocked:
                        self._schedule_pending_pr_capacity_check(repo_name, pr_data, exc.decision.paused)
                    guarded_open_pr_numbers.add(pr_number)
                    continue
                if unsafe_branch_result.closed or unsafe_branch_result.metadata_error:
                    for action in unsafe_branch_result.actions:
                        logger.info(f"PR #{pr_number}: {action}")
                    continue
                safe_pr_data_list.append(unsafe_branch_result.authoritative_pr_data or pr_data)

            pr_data_list = safe_pr_data_list

            for pr_data in pr_data_list:
                labels = pr_data.get("labels", []) or []

                pr_number = pr_data.get("number")
                if not isinstance(pr_number, int):
                    logger.warning(f"Skipping PR missing/invalid number in data: {pr_data}")
                    continue

                # Check PR author allowlist before any processing
                if not self._is_pr_author_allowed(pr_data):
                    logger.debug(f"Skipping PR #{pr_number} - author not in PR allowlist")
                    continue

                # Close PRs that have zero effective diff.
                # Runs before label and stale checks so empty PRs are cleaned up and retried immediately.
                end_ci_read_phase("empty-pr-policy")
                try:
                    empty_pr_result = _close_empty_pr(self.github, repo_name, pr_data, self.config)
                except PRAutomationRefused as exc:
                    if exc.decision.blocked:
                        self._schedule_pending_pr_capacity_check(repo_name, pr_data, exc.decision.paused)
                    guarded_open_pr_numbers.add(pr_number)
                    continue
                if empty_pr_result.closed:
                    for action in empty_pr_result.actions:
                        logger.info(f"PR #{pr_number}: {action}")
                    # Queue the unlocked issue(s) right away so the new attempt starts in
                    # this cycle instead of waiting for the next poll.
                    for issue_number in empty_pr_result.issue_numbers:
                        issue_candidate = self._create_candidate_from_single(repo_name, "issue", issue_number)
                        if issue_candidate:
                            issue_candidate.priority = 3
                            candidates.append(issue_candidate)
                            requeued_issue_numbers.add(issue_number)
                            logger.info(f"Queued issue #{issue_number} for a new attempt after closing empty PR #{pr_number}")
                    continue

                # Skip if another instance is processing (@auto-coder label present) using LabelManager check
                with LabelManager(
                    self.github,
                    repo_name,
                    pr_number,
                    item_type="pr",
                    skip_label_add=True,
                    known_labels=pr_data.get("labels"),
                ) as should_process:
                    if not should_process:
                        continue

                # Observe once for this immutable head. The policy owns route
                # selection; the helper below retains only its deployment-
                # approval effect and receives this same evidence.
                checks = _check_github_actions_status(repo_name, pr_data, self.config, self.github)
                should_continue = check_github_actions_and_exit_if_in_progress(
                    repo_name,
                    pr_data,
                    self.config,
                    self.github,
                    switch_branch_on_in_progress=False,
                    item_type="pr",
                    github_checks=checks,
                )

                # Do not use the helper's aggregate Boolean as route authority.
                head_sha = str(pr_data.get("head", {}).get("sha") or "")
                if not head_sha:
                    logger.debug(f"Skipping PR #{pr_number} - current head is unavailable")
                    continue
                progress = select_pr_progress(
                    PRProgressInputs(
                        scope=PRProgressScope(repo_name, pr_number, head_sha),
                        phase=ProgressPhase.CANDIDATE_COLLECTION,
                        ci=checks.observation,
                        mergeable=pr_data.get("mergeable") if isinstance(pr_data.get("mergeable"), bool) else None,
                        remediation_enabled=self.config.ENABLE_MERGEABILITY_REMEDIATION,
                        ci_success=checks.success,
                        ci_pending=checks.in_progress,
                    )
                )
                if progress.route is ProgressRoute.EXCLUDE_CANDIDATE:
                    logger.debug(f"Skipping PR #{pr_number} at progress policy: {progress.reason} ({progress.ci_state.value})")
                    continue
                if not should_continue:
                    logger.info(f"PR #{pr_number} retained by candidate progress policy ({progress.reason})")

                mergeable = pr_data.get("mergeable", True)

                # Handle dependency-bot PRs based on configuration, using the
                # same flag/readiness decisions as the mandatory common
                # admission gate in `_process_single_candidate_unified_impl`
                # (Issue #1995, REQ-008). This is an optional, non-authoritative
                # prefilter over facts already collected in this loop (this
                # PR is already known-open from `get_open_prs_json`, and
                # `checks` was already computed above): it can never
                # substitute for that mandatory boundary's own fresh,
                # same-HEAD confirmation (REQ-005).
                try:
                    controller_identity = self.github.get_authenticated_controller_identity(repo_name)
                except Exception:
                    controller_identity = None
                dependency_bot_flag_decision = _dependency_bot_flag_decision(
                    _is_dependabot_pr(pr_data, controller_identity),
                    self.config.IGNORE_DEPENDABOT_PRS,
                    self.config.AUTO_MERGE_DEPENDABOT_PRS,
                )
                if dependency_bot_flag_decision is None:
                    dependency_bot_decision = _dependency_bot_readiness_decision(
                        is_open=True,
                        mergeable=mergeable,
                        ci_error=checks.error if (not checks.success and not checks.in_progress) else None,
                        ci_pending=checks.in_progress,
                        ci_success=checks.success,
                    )
                else:
                    dependency_bot_decision = dependency_bot_flag_decision
                if not dependency_bot_decision.allowed:
                    participating = False
                    if _is_feature_slotless_dependabot_pr(pr_data) and not self.config.IGNORE_DEPENDABOT_PRS:
                        try:
                            participating = self._get_local_job_store().get_dependabot_repair_participation_strict(repo_name, pr_number) is not None
                        except Exception as exc:
                            logger.warning(f"Deferring Dependabot PR #{pr_number}: participation is unavailable: {exc}")
                            continue
                    repair_candidate = _is_feature_slotless_dependabot_pr(pr_data) and not self.config.IGNORE_DEPENDABOT_PRS and _is_automatic_test_fix_enabled(self.config, repo_name) and not checks.success and not checks.in_progress and checks.error is None
                    if participating or repair_candidate:
                        logger.debug(f"Retaining actual Dependabot PR #{pr_number} for serialized compatibility-repair admission")
                    else:
                        logger.debug(f"Skipping dependency-bot PR #{pr_number} at collector prefilter: {dependency_bot_decision.reason}")
                        continue

                # Calculate priority
                # Enhanced priority logic to distinguish unmergeable PRs
                if any(
                    label in labels
                    for label in [
                        "breaking-change",
                        "breaking",
                        "api-change",
                        "deprecation",
                        "version-major",
                    ]
                ):
                    # Breaking-change PRs get highest priority (7)
                    pr_priority = 7
                elif "urgent" in labels:
                    # Urgent items get high priority
                    if not mergeable:
                        pr_priority = 4  # Urgent + unmergeable (highest urgent priority)
                    else:
                        pr_priority = 3  # Urgent + mergeable
                elif not mergeable:
                    pr_priority = 2  # Unmergeable PRs (elevated from priority 1)
                elif not checks.success:
                    pr_priority = 1  # Fix-required but mergeable PRs
                else:
                    pr_priority = 2
                    if self._is_pr_adversarial_validation_enabled(repo_name, self.config):
                        try:
                            store = self._dependabot_participation_store(pr_data, self.config)
                            if is_current_head_adversarial_review_blocked(self.github, repo_name, pr_data, self.config, store):
                                # Current-head material violations need a corrective commit (#1731).
                                pr_priority = 1
                        except LocalJobStoreUnavailable as exc:
                            logger.warning(f"Deferring PR #{pr_number}: {exc}")
                            continue

                candidates.append(
                    Candidate(
                        type="pr",
                        data=pr_data,
                        priority=pr_priority,
                        branch_name=pr_data.get("head", {}).get("ref"),
                        related_issues=extract_linked_issues_from_pr_body(pr_data.get("body", "")),
                    )
                )

            # Discovery is independent of implementation concurrency and result
            # limits. Always scan ordinary Issues here; priority sorting and max_items
            # are applied afterward, while durable slots authorize implementation.
            all_issues = self.github.get_open_issues_json(repo_name)

            # Update snapshot
            self.open_issues_snapshot = all_issues

            # Build map for fast lookup of open issues
            issue_map = {i["number"]: i for i in all_issues}

            # Numbers of the PRs that are currently open, used to tell a live PR apart
            # from a closed one still listed in an issue timeline
            # A withheld PR remains open and still owns its linked Issue.
            # Excluding it from processing must not launch a replacement attempt.
            open_pr_numbers = guarded_open_pr_numbers | withheld_open_pr_numbers | {pr.get("number") for pr in pr_data_list if isinstance(pr.get("number"), int)}

            for issue_data in all_issues:
                number = issue_data.get("number")
                if not isinstance(number, int):
                    logger.warning(f"Issue data missing or invalid number: {issue_data}")
                    continue

                # Check Issue author allowlist before any processing
                if not self._is_issue_author_allowed(issue_data):
                    logger.debug(f"Skipping Issue #{number} - author not in Issue allowlist")
                    continue

                labels = issue_data.get("labels", []) or []

                # Filter out issues created within the last 10 minutes
                created_at_str = issue_data.get("created_at")
                if created_at_str:
                    # Parse the timestamp string
                    # Example: "2024-07-15T12:34:56Z"
                    created_at = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))

                    # Ensure it's timezone-aware (UTC)
                    if created_at.tzinfo is None:
                        created_at = created_at.replace(tzinfo=timezone.utc)

                    # Get current time in UTC
                    now_utc = datetime.now(timezone.utc)

                    # If created within the last 5 minutes, skip
                    if now_utc - created_at < timedelta(minutes=5):
                        logger.debug(f"Skipping issue #{issue_data.get('number')} - created less than 5 minutes ago")
                        continue

                # Skip if has sub-issues or linked PR
                # Already queued
                if number in requeued_issue_numbers:
                    continue

                # Skip if another instance is processing (@auto-coder label present) using LabelManager check
                with LabelManager(
                    self.github,
                    repo_name,
                    number,
                    item_type="issue",
                    skip_label_add=True,
                    known_labels=labels,
                ) as should_process:
                    if not should_process:
                        continue

                # Calculate priority
                # Priority levels:
                # - 7: Breaking-change (breaking-change, breaking, api-change, deprecation, version-major)
                # - 3: Urgent
                # - 0: Regular issues
                issue_priority = self._issue_refill_priority(issue_data)

                candidates.append(
                    Candidate(
                        type="issue",
                        data=issue_data,
                        priority=issue_priority,
                        issue_number=number,
                    )
                )

            # Sort by priority descending, type (issue first), creation time ascending
            def _type_order(t: str) -> int:
                return 0 if t == "issue" else 1

            candidates.sort(
                key=lambda x: (
                    -x.priority,
                    _type_order(x.type),
                    x.data.get("created_at", ""),
                )
            )

            # Trim if max items specified
            if isinstance(max_items, int) and max_items > 0:
                candidates = candidates[:max_items]

            return candidates
        finally:
            # Clear the sub-issue cache when candidate acquisition is finished
            self.github.clear_sub_issue_cache()

    def _is_issue_author_allowed(self, issue_data: Optional[Dict[str, Any]]) -> bool:
        """Check if the author of the issue is present in the issue allowlist."""
        from .automation_config import get_author_id, is_author_allowlisted

        allowlist = getattr(self.config, "ISSUE_ALLOWLIST", None)
        if allowlist is None:
            allowlist = getattr(self.config, "issue_allowlist", None)
        author_id = get_author_id(issue_data)
        return is_author_allowlisted(author_id, allowlist)

    def _is_pr_author_allowed(self, pr_data: Optional[Dict[str, Any]]) -> bool:
        """Check if the author of the PR is present in the PR allowlist."""
        from .automation_config import get_author_id, is_author_allowlisted

        allowlist = getattr(self.config, "PR_ALLOWLIST", None)
        if allowlist is None:
            allowlist = getattr(self.config, "pr_allowlist", None)
        author_id = get_author_id(pr_data)
        return is_author_allowlisted(author_id, allowlist)

    def _has_open_sub_issues(self, repo_name: str, candidate: Candidate) -> bool:
        """Check if target issue has unresolved sub-issues.
        - candidate is expected to be an element from _get_candidates (type: issue)
        Lookup failures propagate so dispatch fails closed.
        """
        try:
            if candidate.type != "issue":
                return False
            issue_data = candidate.data or {}
            issue_number = candidate.issue_number or issue_data.get("number")
            if not issue_number:
                return False
            if issue_data.get("has_open_sub_issues"):
                return True
            metadata_children = issue_data.get("refill_metadata_open_children", {})
            if isinstance(metadata_children, dict) and metadata_children.get(issue_number):
                return True
            if isinstance(self.github, GitHubClient):
                sub_issues = self.github.get_open_sub_issues_strict(repo_name, issue_number)
            else:
                lookup = getattr(self.github, "get_open_sub_issues", None)
                sub_issues = lookup(repo_name, issue_number) if callable(lookup) else []
            if isinstance(sub_issues, list) and sub_issues:
                return True
            if self.open_issues_snapshot:
                fallback_children = [other["number"] for other in self.open_issues_snapshot if isinstance(other.get("number"), int) and other.get("parent_issue_number") == issue_number and other.get("number") != issue_number]
                if fallback_children:
                    return True
            return False
        except Exception as e:
            logger.warning(f"Failed to check open sub-issues for issue #{candidate.issue_number or issue_data.get('number', 'N/A')}: {e}")
            raise

    def _issue_refusal_policy(self, repo_name: str, config: AutomationConfig) -> str:
        return repr((config, self._is_issue_specification_validation_enabled(repo_name, config), self._is_issue_decomposition_validation_enabled(repo_name, config)))

    def _cached_issue_refusal(self, repo_name: str, number: int, config: AutomationConfig) -> Optional[CandidateProcessingResult]:
        """Old Issue-body and readiness decisions cannot gate specification intake."""
        return None

    def _record_cached_issue_refusal(self, repo_name: str, result: CandidateProcessingResult, origin: str) -> None:
        """Expose the negative-only boundary even when a worker skips refresh."""
        number = result.number
        if number is None:
            return

        def record() -> None:
            _record_issue_stage_result(number, "issue.cached-blocked-admission", f"issue#{number} cached blocked admission", Outcome.BLOCKED, {"reason": result.error or result.target_reason or "cached refusal", "evidence_source": "local-negative-cache", "authorizes_execution": False})

        ambient = current_scope()
        if ambient is not None and ambient.repository == repo_name and ambient.item_type == "issue" and ambient.item_number == number:
            record()
        else:
            try:
                with get_trace_collector().start_execution(repository=repo_name, item_type="issue", item_number=number, origin=origin, stage_id="issue.execution", label=f"issue#{number} execution") as handle:
                    record()
                    handle.set_outcome(Outcome.BLOCKED)
            except Exception:
                logger.opt(exception=True).debug("Could not record cached Issue refusal")

    def _process_single_candidate_unified(
        self,
        repo_name: str,
        candidate: Candidate,
        config: AutomationConfig,
        cloud_mode: bool = False,
        explicit_only: bool = False,
        force: bool = False,
        continue_execution: bool = False,
        advance_issue_attempt: bool = False,
        generation_serialized: bool = False,
        authoritative_parent_number: Optional[int] = None,
        origin: str = "worker",
        retry: bool = False,
        retry_request_id: Optional[str] = None,
        automatic_pr: bool = False,
    ) -> CandidateProcessingResult:
        """Open (or continue) an execution-scoped trace, then dispatch to the real implementation.

        A fresh top-level execution is opened whenever this call is not
        already nested inside a matching (repository, item_type, item_number)
        scope -- covering every origin listed in REQ-001 as well as a
        recursive dispatch into a *different* Issue (e.g. a container
        parent's open child, REQ-002: separate items always have separate
        execution scopes). A call that is already inside a matching scope
        (e.g. the ``generation_serialized`` re-entry for the same owner, or
        a validation-triggered continuation) is nested work that keeps
        participating in the caller's execution instead (REQ-002).
        """
        item_number = candidate.data.get("number")
        if config.development_pr_admission is not None:
            try:
                if candidate.type != "pr" or not explicit_only or force or retry or not config.AUTO_MERGE:
                    raise DevelopmentAdmissionRefused("Development admission requires its explicit auto-merge PR")
                config.development_pr_admission.require(repo_name, item_number, candidate.data)
                config.development_pr_admission.require(repo_name, item_number, self.github.get_pull_request_metadata_strict(repo_name, item_number))
            except (DevelopmentAdmissionRefused, OSError, RuntimeError, httpx.HTTPError) as exc:
                return CandidateProcessingResult(type=candidate.type, number=item_number, target_outcome=ExplicitTargetOutcome.DEFERRED, outcome=PRProcessingOutcome.DEFERRED, target_reason=str(exc), actions=[str(exc)])
        if config.review_without_merge_pr_url and (candidate.type != "pr" or config.review_without_merge_pr_url != f"https://github.com/{repo_name}/pull/{item_number}"):
            return CandidateProcessingResult(type=candidate.type, number=item_number, error="Review-without-merge target mismatch", target_outcome=ExplicitTargetOutcome.BLOCKED)
        ambient = current_scope()
        already_scoped = ambient is not None and ambient.repository == repo_name and ambient.item_type == candidate.type and ambient.item_number == item_number
        impl_args = (
            repo_name,
            candidate,
            config,
            cloud_mode,
            explicit_only,
            force,
            continue_execution,
            advance_issue_attempt,
            generation_serialized,
            authoritative_parent_number,
            origin,
            retry,
            retry_request_id,
            automatic_pr,
        )

        def dispatch() -> CandidateProcessingResult:
            if self._refill_admission_paused(repo_name, cast(Optional[int], item_number), candidate.type):
                reason = f"Automatic evaluation paused after an unexpected refill fault for {repo_name}"
                return CandidateProcessingResult(
                    type=candidate.type,
                    number=item_number if isinstance(item_number, int) else None,
                    title=candidate.data.get("title"),
                    error=reason,
                    target_outcome=ExplicitTargetOutcome.DEFERRED,
                    target_reason=reason,
                    actions=[reason],
                    refill_retry_required=False,
                )
            cache_issue = candidate.type == "issue" and isinstance(item_number, int) and not isinstance(item_number, bool) and not continue_execution and not retry
            if cache_issue:
                provider_wait = self._future_issue_provider_read_wait(repo_name, cast(int, item_number))
                if provider_wait is not None:
                    reason = f"Deferred Issue provider read wait for {repo_name}#{item_number}; retry_at={provider_wait.retry_not_before}"
                    return CandidateProcessingResult(
                        type="issue",
                        number=cast(int, item_number),
                        title=candidate.data.get("title"),
                        error=reason,
                        target_outcome=ExplicitTargetOutcome.DEFERRED,
                        target_reason=reason,
                        actions=[reason],
                        retry_not_before=provider_wait.retry_not_before,
                    )
                retained = self._future_issue_admission_deferral(repo_name, cast(int, item_number))
                if retained is not None:
                    reason = f"Deferred evaluation for {repo_name} issue #{item_number}: " f"stage={ISSUE_PROCESSING_STAGE}; reason={retained.reason.value}; " f"retry_at={retained.not_before}"
                    logger.info(reason)
                    return CandidateProcessingResult(
                        type="issue",
                        number=cast(int, item_number),
                        title=candidate.data.get("title"),
                        error=reason,
                        target_outcome=ExplicitTargetOutcome.DEFERRED,
                        target_reason=reason,
                        actions=[reason],
                        refill_retry_required=True,
                    )
            try:
                result = self._process_single_candidate_unified_impl(*impl_args)
            except GitHubRequestDeferred as exc:
                # Strict Issue snapshots are repeated after owner/generation
                # serialization and immediately before final dispatch. Keep
                # every supported, definitely-unsent refusal on the same
                # durable boundary as the initial admission read instead of
                # allowing a later read to escape or become a plain error.
                deferred = _reconciliation_admission_deferral(exc)
                if candidate.type != "issue" or not isinstance(item_number, int) or isinstance(item_number, bool) or deferred is None:
                    raise
                result = self._defer_issue_evaluation(
                    repo_name,
                    item_number,
                    candidate.data,
                    deferred,
                    CandidateProcessingResult(
                        type="issue",
                        number=item_number,
                        title=candidate.data.get("title"),
                    ),
                )
            except ParentOperationalError as exc:
                # Hierarchy rechecks can run before or after the inner admission
                # handlers. Never let an unavailable relationship stop the worker.
                if candidate.type != "issue" or not isinstance(item_number, int) or isinstance(item_number, bool):
                    raise
                reason = f"Parent-Issue reconciliation is temporarily unavailable: {exc}"
                result = CandidateProcessingResult(
                    type="issue",
                    number=item_number,
                    title=candidate.data.get("title"),
                    error=reason,
                    target_outcome=ExplicitTargetOutcome.DEFERRED,
                    actions=["Deferred - Parent-Issue reconciliation requires retry"],
                    refill_retry_required=True,
                )
                deferred_result = self._defer_wrapped_reconciliation(repo_name, item_number, candidate.data, exc, result)
                if deferred_result is not None:
                    result = deferred_result
                    result.actions = ["Deferred - Parent-Issue reconciliation requires retry"]
                logger.warning("Deferred relationship reconciliation for {}/#{}: {}", repo_name, item_number, exc)
                if deferred_result is None:
                    _record_issue_stage_result(item_number, "issue.parent-reconciliation", f"issue#{item_number} parent reconciliation", Outcome.DEFERRED, {"reason": result.error})
            except ImplementationSlotUnavailable as exc:
                # Owner serialization and durable-state reads precede the
                # admission handler below. Their failure must defer this item
                # rather than terminate the daemon's capacity-refill task.
                reason = f"Implementation ownership is temporarily unavailable: {exc}"
                logger.warning("Deferred {}/{}#{}: {}", repo_name, candidate.type, item_number, reason)
                result = CandidateProcessingResult(
                    type=candidate.type,
                    number=item_number,
                    title=candidate.data.get("title"),
                    error=reason,
                    target_outcome=ExplicitTargetOutcome.DEFERRED,
                    actions=["Deferred - implementation ownership requires retry"],
                    refill_retry_required=True,
                )
                if isinstance(item_number, int) and not isinstance(item_number, bool):
                    record_stage = _record_issue_stage_result if candidate.type == "issue" else _record_pr_stage_result
                    record_stage(item_number, f"{candidate.type}.implementation-admission", f"{candidate.type}#{item_number} implementation admission", Outcome.DEFERRED, {"reason": reason})
            except Exception as exc:
                # Preserve the innermost real target while recursive child
                # dispatch unwinds to the refill containment boundary.
                if candidate.type == "issue" and isinstance(item_number, int) and not isinstance(item_number, bool):
                    if not hasattr(exc, "_auto_coder_fault_issue"):
                        setattr(exc, "_auto_coder_fault_issue", item_number)
                raise
            return result

        if not isinstance(item_number, int) or isinstance(item_number, bool) or already_scoped:
            return dispatch()
        try:
            handle_cm = get_trace_collector().start_execution(
                repository=repo_name,
                item_type=candidate.type,
                item_number=item_number,
                origin=origin,
                stage_id=f"{candidate.type}.execution",
                label=f"{candidate.type}#{item_number} execution",
            )
        except Exception:
            logger.opt(exception=True).debug("Diagnostic trace recording failed opening execution scope for {}#{}; continuing untraced", candidate.type, item_number)
            return dispatch()
        with handle_cm as handle:
            result = dispatch()
            try:
                handle.set_outcome(_map_candidate_result_outcome(result))
            except Exception:
                logger.opt(exception=True).debug("Diagnostic trace recording failed finishing execution scope for {}#{}; continuing", candidate.type, item_number)
            return result

    def _process_single_candidate_unified_impl(
        self,
        repo_name: str,
        candidate: Candidate,
        config: AutomationConfig,
        cloud_mode: bool = False,
        explicit_only: bool = False,
        force: bool = False,
        continue_execution: bool = False,
        advance_issue_attempt: bool = False,
        generation_serialized: bool = False,
        authoritative_parent_number: Optional[int] = None,
        origin: str = "worker",
        retry: bool = False,
        retry_request_id: Optional[str] = None,
        automatic_pr: bool = False,
    ) -> CandidateProcessingResult:
        """Unified function for processing single issue or PR candidate.

        Handles all common logic: LabelManager, branch_context, error handling.
        This consolidates the logic from both batch processing (_process_single_candidate)
        and single processing (process_single).

        Args:
            repo_name: Repository name
            candidate: Target candidate to process
            config: AutomationConfig instance
            cloud_mode: Whether to use cloud mode for processing (default: False)
            continue_execution: Whether this is an internal lifecycle transition that
                must continue the caller's execution for the same logical owner.
            origin: Diagnostic label propagated to a recursive dispatch into a
                different Issue (e.g. a container parent's open child); does
                not affect processing behavior.

        Returns:
            Processing result
        """
        from .label_manager import LabelManager

        pr_followup = candidate.type == "pr" and config.cloud_followup is not None
        manual_retry = explicit_only and force and retry and candidate.type == "issue"
        if manual_retry and not retry_request_id:
            retry_request_id = f"implementation-retry-{uuid.uuid4().hex}"
        result = CandidateProcessingResult(
            type=candidate.type,
            number=candidate.data.get("number"),
            title=candidate.data.get("title"),
            success=False,
            actions=[],
            error=None,
        )

        if pr_followup and not (explicit_only and force and retry):
            result.target_outcome = ExplicitTargetOutcome.FAILED
            result.target_reason = "PR CI follow-up requires explicit single-target retry authority"
            return result

        # Reject candidates that cannot enter an implementation lifecycle before
        # persisting ownership.  Otherwise an open but ineligible item can leak a
        # slot indefinitely because reconciliation correctly sees it as nonterminal.
        item_number = candidate.data.get("number")
        if not isinstance(item_number, int) or isinstance(item_number, bool):
            result.error = f"Item number is missing for {candidate.type} #{candidate.data.get('number', 'N/A')}"
            return result
        if candidate.type == "pr":
            from .pr_processor import _defer_origin, _pr_automation_decision, _strict_pr_metadata_error, evaluate_pr_ingress

            guard = _pr_automation_decision(self.github, repo_name, item_number)
            if not guard.allowed:
                if guard.blocked:
                    self._schedule_pending_pr_capacity_check(repo_name, candidate.data, guard.paused)
                result.target_outcome = ExplicitTargetOutcome.BLOCKED if guard.blocked else ExplicitTargetOutcome.DEFERRED
                result.outcome = PRProcessingOutcome.BLOCKED if guard.blocked else PRProcessingOutcome.DEFERRED
                result.target_reason = guard.reason
                result.actions = [guard.reason]
                if not guard.blocked:
                    result.retry_not_before = time.time() + 60
                return result

            # A claimed invalidation and pending-work resumption already read the
            # uncached REST record. Consume it once, before any adjudication.
            # Keep the independent refresh at reserved dispatch.
            refresh = automatic_pr
            observation_error = None
            if automatic_pr and isinstance(candidate, _ObservedPRCandidate) and candidate.observation is not None:
                repository, number, raw = candidate.observation
                candidate.observation = None
                observation_error = _strict_pr_metadata_error(raw)
                if not observation_error:
                    if repository != repo_name or number != item_number or raw.get("number") != number or not guard.head_sha or raw["head"].get("sha") != guard.head_sha:
                        observation_error = "Strict PR observation differs from current automation identity"
                    else:
                        candidate.data = raw.copy()
                        refresh = False
            authority = _defer_origin(item_number, observation_error) if observation_error else evaluate_pr_ingress(self.github, repo_name, candidate.data, refresh_metadata=refresh, automatic=automatic_pr)
            if not authority.allow_ordinary_processing:
                result.outcome = PRProcessingOutcome.DEFERRED
                result.target_outcome = ExplicitTargetOutcome.DEFERRED
                result.target_reason = authority.reason
                result.retry_not_before = authority.retry_not_before
                result.actions = [authority.reason]
                return result
            try:
                self.refresh_review_adjudications(repo_name, candidate.data)
            except DevelopmentAdmissionRefused as exc:
                result.outcome = PRProcessingOutcome.DEFERRED
                result.target_outcome = ExplicitTargetOutcome.DEFERRED
                result.target_reason = str(exc)
                result.actions = [str(exc)]
                return result
            except Exception as exc:
                # Configured adjudication is fail-closed: processing must not
                # consume a stale positive decision after an incomplete read.
                result.error = f"Review adjudication refresh failed: {exc}"
                return result
        if candidate.type == "pr" and not self._is_pr_author_allowed(candidate.data):
            logger.info(f"Skipping PR #{item_number} - author not in PR allowlist")
            result.target_outcome = ExplicitTargetOutcome.SKIPPED
            result.target_reason = "PR author is not in the allowlist"
            _record_pr_stage_result(item_number, "pr.author-admission", f"pr#{item_number} author admission", Outcome.SKIPPED, {"reason": result.target_reason})
            return result
        if candidate.type == "pr":
            # Common dependency-bot processing-policy gate (Issue #1995):
            # every PR-processing origin funnels through this impl before any
            # implementation reservation, execution, or admission-related PR
            # membership is created, so a startup/webhook-discovered candidate
            # cannot bypass the policy that `_get_candidates()` also applies.
            from .pr_processor import DependencyBotAdmissionDecision, _is_feature_slotless_dependabot_pr, evaluate_dependency_bot_admission

            try:
                participation_store = self._dependabot_participation_store(candidate.data, config)
            except LocalJobStoreUnavailable as exc:
                dependency_bot_decision = DependencyBotAdmissionDecision(False, ExplicitTargetOutcome.DEFERRED, str(exc))
            else:
                dependency_bot_decision = evaluate_dependency_bot_admission(self.github, repo_name, candidate.data, config, participation_store)
            if not dependency_bot_decision.allowed:
                logger.info(f"Refusing PR #{item_number} at dependency-bot admission gate: {dependency_bot_decision.reason}")
                result.target_outcome = dependency_bot_decision.outcome
                result.target_reason = dependency_bot_decision.reason
                _record_pr_stage_result(
                    item_number,
                    "pr.dependency-bot-admission",
                    f"pr#{item_number} dependency-bot admission",
                    Outcome(dependency_bot_decision.outcome.value) if dependency_bot_decision.outcome else Outcome.SKIPPED,
                    {"reason": dependency_bot_decision.reason},
                )
                if dependency_bot_decision.outcome is ExplicitTargetOutcome.DEFERRED:
                    result.refill_retry_required = True
                    if _is_feature_slotless_dependabot_pr(candidate.data):
                        result.outcome = PRProcessingOutcome.DEFERRED
                        result.retry_not_before = time.time() + 60
                return result
        from .managed_family_admission import complete_managed_family, registered_issue_gate

        family_admission = self.observe_managed_issue(repo_name, item_number, candidate.data, fresh_invalidation=candidate.invalidation_generation is not None) if candidate.type == "issue" else None
        if family_admission is not None:
            facts = {"admission": family_admission.status, "plan_id": family_admission.plan_id}
            if candidate.implementation_generation is not None and candidate.implementation_generation != family_admission.generation and not family_admission.retryable:
                result.target_outcome = ExplicitTargetOutcome.SKIPPED
                result.target_reason = "The queued implementation generation is no longer current"
                result.actions = [result.target_reason]
                _record_issue_stage_result(item_number, "issue.sibling-dependency-gate", f"issue#{item_number} sibling dependency gate", Outcome.SKIPPED, {**facts, "reason": result.target_reason})
                return result
            if family_admission.status == "tracking":
                result.success, result.target_reason = complete_managed_family(self.github, repo_name, item_number)
                result.target_outcome = ExplicitTargetOutcome.SUCCESS if result.success else ExplicitTargetOutcome.DEFERRED
                _record_issue_stage_result(
                    item_number,
                    "issue.container-parent-completion",
                    f"issue#{item_number} container-parent completion",
                    Outcome.COMPLETED if result.success else Outcome.DEFERRED,
                    {**facts, "parent_number": item_number, "reason": result.target_reason},
                )
                result.actions = [result.target_reason]
                return result
            dispatch_snapshot = self._managed_dispatch_snapshot(repo_name, item_number, family_admission, check_author=False)
            if dispatch_snapshot is not None and not self._is_issue_author_allowed(dispatch_snapshot):
                result.target_reason = "Issue author is not in the allowlist"
                result.actions = [result.target_reason]
                result.target_outcome = ExplicitTargetOutcome.SKIPPED
                _record_issue_stage_result(item_number, "issue.author-admission", f"issue#{item_number} author admission", Outcome.SKIPPED, {**facts, "reason": result.target_reason})
                return result
            reason = family_admission.reason
            if dispatch_snapshot is None and family_admission.eligible:
                reason = "Managed Issue is no longer open, identified, and author-allowed"
            gate_outcome = Outcome.COMPLETED if dispatch_snapshot is not None else {"blocked": Outcome.BLOCKED, "terminal": Outcome.SKIPPED}.get(family_admission.status, Outcome.DEFERRED)
            _record_issue_stage_result(item_number, "issue.sibling-dependency-gate", f"issue#{item_number} sibling dependency gate", gate_outcome, {**facts, "reason": reason})
            if dispatch_snapshot is None:
                if family_admission.failure is not None:
                    retained_failure = self._defer_wrapped_reconciliation(repo_name, item_number, candidate.data, family_admission.failure, result)
                    if retained_failure is not None:
                        return retained_failure
                    result.failure = family_admission.failure
                    result.error = family_admission.reason
                if family_admission.retryable:
                    result.refill_retry_required = True
                    result.retry_not_before = time.time() + REFILL_RETRY_INTERVAL_SECONDS
                result.target_reason = reason
                result.target_outcome = ExplicitTargetOutcome.BLOCKED if family_admission.status == "blocked" else ExplicitTargetOutcome.DEFERRED
                result.actions = [result.target_reason]
                return result
            candidate.data.update(dispatch_snapshot)

        # Validation and other authorization work above belongs to the already
        # started critical operation and may publish its decision. A drain that
        # arrived while it ran must stop before implementation ownership or any
        # local/cloud provider dispatch is started.
        if self.is_draining:
            result.target_outcome = ExplicitTargetOutcome.DEFERRED
            result.actions = ["Deferred - graceful shutdown began before implementation dispatch"]
            return result

        slots = self._get_implementation_slots(repo_name)
        if candidate.type == "pr":
            from .pr_processor import _is_feature_slotless_dependabot_pr

            if _is_feature_slotless_dependabot_pr(candidate.data):
                try:
                    participation = self._get_local_job_store().get_dependabot_repair_participation_strict(repo_name, item_number)
                except Exception as exc:
                    result.outcome = PRProcessingOutcome.DEFERRED
                    result.target_outcome = ExplicitTargetOutcome.DEFERRED
                    result.target_reason = str(exc)
                    result.retry_not_before = time.time() + 60
                    return result
                if participation is None:
                    return self._process_slotless_dependabot(repo_name, candidate, config, cloud_mode, explicit_only, force, advance_issue_attempt, automatic_pr)
        try:
            owner = slots.resolve_owner(candidate.type, candidate.data, self.github)
        except ImplementationOwnerResolutionError as exc:
            result.error = f"Cannot safely resolve logical implementation owner: {exc}"
            return result
        except Exception as exc:
            result.error = str(exc)
            return result

        draft_evidence = DraftPRAdmissionEvidence()
        head = candidate.data.get("head") or {}
        expected_draft_head = (str(head.get("ref") or ""), str(head.get("sha") or ""))
        draft_authority = DraftPRRepairAuthority(repo_name, item_number, *expected_draft_head, (owner.number,) if owner.kind == "issue" else ()) if candidate.type == "pr" and candidate.data.get("draft") is True and not explicit_only else None

        def check_fresh_pr_admission() -> Optional[str]:
            if not draft_evidence.prepared:
                raise ImplementationAdmissionPreparationRequired("Fresh draft evidence must be prepared outside the store lock")
            return draft_evidence.blocker

        fresh_pr_admission = {"fresh_admission_check": check_fresh_pr_admission} if draft_authority is not None else {}

        def start_reserved_execution(generation: Optional[str], **start_kwargs: Any) -> tuple[Optional[str], bool]:
            try:
                return self._start_issue_implementation_execution(repo_name, slots, owner, generation, **start_kwargs)
            except ImplementationAdmissionPreparationRequired:
                from .pr_processor import draft_pr_implementation_blocker

                # start_execution has unwound its store lock. Strict GitHub and
                # provider reads must not serialize unrelated slot writers.
                draft_evidence.blocker = draft_pr_implementation_blocker(repo_name, item_number, self.github, owner.number if owner.kind == "issue" else None, expected_head=expected_draft_head, evidence=draft_evidence)
                draft_evidence.prepared = True
                return self._start_issue_implementation_execution(repo_name, slots, owner, generation, **start_kwargs)

        implementation_pr = item_number if candidate.type == "pr" and owner.kind != "pr" else None
        labels = candidate.data.get("labels", [])
        urgent_issue = candidate.type == "issue" and isinstance(labels, list) and any(label == "urgent" or (isinstance(label, dict) and label.get("name") == "urgent") for label in labels)

        generation_context: Dict[str, Any] = {}

        def issue_generation_is_current() -> bool:
            if candidate.type != "issue":
                return True
            if family_admission is not None:
                if candidate.implementation_generation is not None:
                    # The service repeats this check under dispatch authority. A
                    # competing start removes the claimed arrival on ownership.
                    claim = self.issue_stage_routing.get(repo_name, IMPLEMENTATION_STAGE, item_number)
                    if claim is None or claim.generation != candidate.implementation_generation or claim.state != "starting":
                        return False
                fresh = registered_issue_gate(self.github, repo_name, item_number, check_dependencies=True)
                if fresh is not None and fresh.retryable and fresh.failure is not None:
                    raise ParentOperationalError(fresh.reason) from fresh.failure
                if fresh != family_admission:
                    return False
                latest = self._managed_dispatch_snapshot(repo_name, item_number, fresh)
                if latest is None:
                    return False
                generation_context["snapshot"] = latest
                labels = latest.get("labels", [])
                return not urgent_issue or any(label == "urgent" or isinstance(label, dict) and label.get("name") == "urgent" for label in labels)
            return False

        if candidate.type == "issue":
            if not issue_generation_is_current():
                result.target_outcome = ExplicitTargetOutcome.SKIPPED
                result.actions = ["Skipped - validated Issue generation changed before ownership admission"]
                return result
            assert family_admission is not None
            initial_implementation_generation = family_admission.generation
            slots = self._get_implementation_slots(repo_name)
            owner = ImplementationOwner("issue", item_number)

            def refresh_generation() -> Optional[str]:
                if not issue_generation_is_current():
                    return None
                return family_admission.generation

            def dispatch_issue(retry_authority: Optional[ImplementationRetryRequest]) -> CandidateProcessingResult:
                if retry_authority is not None and not manual_retry:
                    self._get_local_job_store()
                    return self._process_single_candidate_reserved(repo_name, candidate, config, cloud_mode, retry_authority=retry_authority, explicit_only=explicit_only)
                if retry_authority is not None:
                    if explicit_only:
                        return self._process_single_candidate_reserved(
                            repo_name,
                            candidate,
                            config,
                            cloud_mode,
                            manual_retry=True,
                            retry_authority=retry_authority,
                            explicit_only=True,
                        )
                    return self._process_single_candidate_reserved(
                        repo_name,
                        candidate,
                        config,
                        cloud_mode,
                        manual_retry=True,
                        retry_authority=retry_authority,
                    )
                if advance_issue_attempt:
                    if explicit_only:
                        return self._process_single_candidate_reserved(
                            repo_name,
                            candidate,
                            config,
                            cloud_mode,
                            advance_issue_attempt=True,
                            explicit_only=True,
                        )
                    return self._process_single_candidate_reserved(
                        repo_name,
                        candidate,
                        config,
                        cloud_mode,
                        advance_issue_attempt=True,
                    )
                if explicit_only:
                    return self._process_single_candidate_reserved(repo_name, candidate, config, cloud_mode, explicit_only=True)
                return self._process_single_candidate_reserved(repo_name, candidate, config, cloud_mode)

            def explain_duplicate_generation(generation: str, execution_id: str) -> str:
                try:
                    return explain_already_owned(self._get_local_job_store(), repo_name, item_number, generation, execution_id).message
                except Exception:
                    logger.opt(exception=True).debug("Duplicate-start diagnostic failed for issue#{}; preserving refusal", item_number)
                    prefix, retry_guidance = duplicate_suppression_guidance(repo_name, item_number)
                    return f"{prefix} Supplementary outcome evidence is unavailable. {retry_guidance}"

            def record_retry_authority(authority: ImplementationRetryRequest, is_manual: bool) -> None:
                _record_issue_stage_result(
                    item_number,
                    "issue.manual-retry" if is_manual else "issue.specification-successor",
                    f"issue#{item_number} manual retry authorized" if is_manual else f"issue#{item_number} replacement specification admitted",
                    Outcome.COMPLETED,
                    {
                        "reason": "explicit --only --force --retry" if is_manual else "settled implementation superseded by adoption",
                        "owner": owner.key,
                        "request_id": authority.request_id,
                        "attempt_id": authority.attempt_id,
                        "generation": authority.generation,
                        "phase": "owned",
                    },
                )

            service = IssueImplementationService(self.issue_stage_routing, slots, self._get_local_job_store() if manual_retry else self.local_job_store)
            request = IssueImplementationRequest(
                repository=repo_name,
                target_number=item_number,
                initial_generation=initial_implementation_generation,
                adoption_id=family_admission.adoption_id,
                explicit_only=explicit_only,
                continue_execution=continue_execution,
                manual_retry=manual_retry,
                retry_request_id=retry_request_id,
                urgent=urgent_issue,
            )
            ports = IssueImplementationPorts(
                refresh_generation=refresh_generation,
                dispatch=dispatch_issue,
                is_draining=lambda: self.is_draining,
                github_client=self.github if isinstance(self.github, GitHubClient) else None,
                reconciliation_client=self.github,
                explain_duplicate=explain_duplicate_generation,
                record_duplicate=lambda generation, explanation: _record_issue_stage_result(
                    item_number,
                    "issue.implementation-duplicate-suppression",
                    f"issue#{item_number} duplicate automatic-start suppression",
                    Outcome.SKIPPED,
                    {"generation": generation, "explanation": explanation},
                ),
                record_retry=record_retry_authority,
                record_not_started=lambda generation, reason: _record_issue_stage_result(
                    item_number,
                    "issue.implementation-not-started",
                    f"issue#{item_number} preparation retry",
                    Outcome.DEFERRED,
                    {"generation": generation, "reason": reason, "provider_started": False},
                ),
                record_release=lambda released: _record_issue_stage_result(
                    item_number,
                    "issue.cloud-submission-slot-release",
                    f"issue#{item_number} Cloud submission slot cleanup",
                    Outcome.COMPLETED if released else Outcome.DEFERRED,
                    {"slot_released": released, "reason": "Cloud submission did not start"},
                ),
                bind_validation_identity=lambda _execution_id: slots.record_validation_identity(owner, family_admission.generation),
                reconcile_retry_receipt=lambda request_id: self._reconcile_recorded_codex_retry(repo_name, request_id),
            )
            try:
                return service.execute(request, ports)
            except ImplementationHierarchyConflict as exc:
                result.target_outcome = ExplicitTargetOutcome.DEFERRED
                result.actions = [f"Deferred - direct parent/child implementation conflict ({exc})"]
                return result
            except ImplementationHierarchyUnavailable as exc:
                result.error = f"Cannot establish authoritative hierarchy for implementation admission: {exc}"
                result.refill_retry_required = True
                return result

        # Try to reuse an existing owner before reconciliation.  In particular,
        # this atomically records a newly discovered branch-linked PR while its
        # Issue owner still exists.  Reconciling first could release that owner
        # when the closed Issue has no timeline relationship for the PR.
        with repository_dispatch_authority(repo_name):
            try:
                generation_is_current = issue_generation_is_current()
            except Exception as exc:
                deferred_result = self._defer_wrapped_reconciliation(repo_name, item_number, candidate.data, exc, result)
                if deferred_result is not None:
                    return deferred_result
                result.error = f"Cannot confirm Issue generation before ownership admission: {exc}"
                result.refill_retry_required = True
                return result
            if not generation_is_current:
                result.target_outcome = ExplicitTargetOutcome.SKIPPED
                result.actions = ["Skipped - validated Issue generation changed before ownership admission"]
                return result
            if self.is_draining:
                result.target_outcome = ExplicitTargetOutcome.DEFERRED
                result.actions = ["Deferred - graceful shutdown began before implementation ownership admission"]
                return result
            if candidate.type == "pr":
                try:
                    ready = self._reconcile_ci_retirement(repo_name, candidate, slots, owner, explicit_only)
                except Exception as exc:
                    logger.warning("Could not reconcile CI repair for {}#{}: {}", repo_name, item_number, exc)
                    result.error = "CI repair reconciliation unavailable"
                    ready = False
                if not ready:
                    result.outcome = PRProcessingOutcome.DEFERRED
                    result.target_outcome = ExplicitTargetOutcome.DEFERRED
                    result.target_reason = result.error or "Retained CI repair requires reconciliation"
                    result.actions = [result.target_reason]
                    _record_pr_stage_result(item_number, "pr.implementation-admission", f"pr#{item_number} implementation admission", Outcome.DEFERRED, {"owner": owner.key, "reason": result.target_reason})
                    return result
            if explicit_only and candidate.type == "pr":
                retained = self._get_local_job_store().unsettled_pr_repair(repo_name, item_number)
                if pr_followup and (retained is not None or slots.active_execution_ids(owner) or slots.has_provider_sessions(owner)):
                    result.outcome = PRProcessingOutcome.DEFERRED
                    result.target_outcome = ExplicitTargetOutcome.DEFERRED
                    result.target_reason = "PR has an active or unsettled repair or owner. Reconcile before following up"
                    result.actions = [result.target_reason]
                    _record_pr_stage_result(item_number, "pr.implementation-admission", f"pr#{item_number} implementation admission", Outcome.DEFERRED, {"owner": owner.key, "reason": result.target_reason})
                    return result
                if retained is not None and self._retire_superseded_pending_pr_repair(repo_name, retained, slots):
                    retained = None
                if retained is not None:
                    from .pr_repair_dispatch import LocalPRRepairHandoff, PRRepairResult, RepairDisposition, RepairKind

                    retained_execution = retained.implementation_execution_id
                    claim = self._get_local_job_store().get_pr_repair_claim(retained.job_id)
                    execution_restored = False
                    if claim is not None and retained_execution and retained_execution not in slots.active_execution_ids(owner):
                        execution_restored = slots.restore_local_pr_repair_execution(retained, owner)
                    attached = claim is not None and bool(retained_execution) and retained_execution in slots.active_execution_ids(owner)
                    reason = f"Attached explicit processing to retained local PR repair job {retained.job_id}" if attached else "Cannot attach explicit processing to retained PR repair authority or execution"
                    _record_pr_stage_result(
                        item_number,
                        "pr.repair-delegation",
                        f"pr#{item_number} local repair admission",
                        Outcome.DEFERRED,
                        {
                            "effect": "local-pr-repair-admission",
                            "repair_kind": claim.repair_kind if claim is not None else "",
                            "backend": retained.backend_name,
                            "admission_status": "retained" if attached else "deferred",
                            "job_id": retained.job_id if attached else "",
                            "reason": reason,
                            "execution_restored": execution_restored,
                        },
                    )
                    if attached:
                        assert claim is not None
                        kind = RepairKind.CI_FAILURE if retained.kind is LocalJobKind.PR_CI_FAILURE else RepairKind.MERGE_CONFLICT
                        attached_handoff = LocalPRRepairHandoff(
                            retained.job_id,
                            repo_name,
                            item_number,
                            kind,
                            claim.head_sha,
                            claim.base_identity,
                            retained_execution,
                        )
                        result.repair_result = PRRepairResult(
                            RepairDisposition.DEFERRED,
                            (reason,),
                            reason,
                            repository=repo_name,
                            pr_number=item_number,
                            input_head=claim.head_sha,
                            base_ref=claim.base_ref,
                            local_handoff=attached_handoff,
                        )
                    result.actions = [reason]
                    result.target_outcome = ExplicitTargetOutcome.DEFERRED
                    result.target_reason = reason
                    return result
            execution_id = slots.current_execution_id(owner) if continue_execution else None
            inherited_execution = execution_id is not None
            owner_existed_before_admission = owner in slots.active_owners()
            already_owned = False
            auto_retry_deferred = False
            retry_authority = None
            try:
                if not inherited_execution:
                    implementation_key = self._compute_implementation_generation(repo_name, generation_context["snapshot"], generation_context.get("family_set")) if candidate.type == "issue" else None
                    if manual_retry:
                        assert implementation_key is not None
                        assert retry_request_id is not None
                        admission = IssueRetryAdmissionService(self.issue_stage_routing, slots).admit(
                            repo_name,
                            item_number,
                            implementation_key,
                            retry_request_id,
                            IssueRetryOrigin.MANUAL,
                            github_client=self.github if isinstance(self.github, GitHubClient) else None,
                            bypass_capacity=explicit_only,
                        )
                        if admission.disposition is IssueRetryDisposition.FAILED:
                            result.error = f"Cannot acquire durable Issue retry authority: {admission.reason}"
                            return result
                        execution_id = admission.authority.ownership_reference if admission.disposition is IssueRetryDisposition.OWNED and admission.authority is not None else None
                        already_owned = False
                        retry_authority = admission.authority if admission.disposition is IssueRetryDisposition.OWNED else None
                        auto_retry_deferred = admission.disposition in {IssueRetryDisposition.DEFERRED, IssueRetryDisposition.STALE}
                        if admission.disposition is IssueRetryDisposition.DEFERRED:
                            result.actions = [f"Deferred - {admission.reason}"]
                    else:
                        retry_authority = None
                        execution_id, already_owned = start_reserved_execution(
                            implementation_key,
                            implementation_pr=implementation_pr,
                            **fresh_pr_admission,
                            bypass_capacity=explicit_only,
                            bypass_active_execution=explicit_only and force and candidate.type == "pr" and not pr_followup,
                            allow_urgent_emergency=urgent_issue,
                            github_client=self.github if owner.kind == "issue" and isinstance(self.github, GitHubClient) else None,
                        )
                if execution_id is None and not already_owned and not explicit_only and not auto_retry_deferred:
                    slots.reconcile(self.github)
                    try:
                        generation_is_current = issue_generation_is_current()
                    except Exception as exc:
                        deferred_result = self._defer_wrapped_reconciliation(repo_name, item_number, candidate.data, exc, result)
                        if deferred_result is not None:
                            return deferred_result
                        result.error = f"Cannot confirm Issue generation during capacity reconciliation: {exc}"
                        result.refill_retry_required = True
                        return result
                    if not generation_is_current:
                        result.target_outcome = ExplicitTargetOutcome.SKIPPED
                        result.actions = ["Skipped - validated Issue generation changed during capacity reconciliation"]
                        return result
                    implementation_key = self._compute_implementation_generation(repo_name, generation_context["snapshot"], generation_context.get("family_set")) if candidate.type == "issue" else None
                    execution_id, already_owned = start_reserved_execution(
                        implementation_key,
                        implementation_pr=implementation_pr,
                        **fresh_pr_admission,
                        allow_urgent_emergency=urgent_issue,
                        github_client=self.github if owner.kind == "issue" and isinstance(self.github, GitHubClient) else None,
                    )
            except ImplementationAdmissionRefused as exc:
                result.outcome = PRProcessingOutcome.DEFERRED
                result.target_outcome = ExplicitTargetOutcome.DEFERRED
                result.target_reason = str(exc)
                result.actions = [str(exc)]
                _record_pr_stage_result(item_number, "pr.implementation-admission", f"pr#{item_number} implementation admission", Outcome.DEFERRED, {"owner": owner.key, "reason": str(exc)})
                return result
            except ImplementationHierarchyConflict as exc:
                result.target_outcome = ExplicitTargetOutcome.DEFERRED
                result.actions = [f"Deferred - direct parent/child implementation conflict ({exc})"]
                return result
            except ImplementationHierarchyUnavailable as exc:
                result.error = f"Cannot establish authoritative hierarchy for implementation admission: {exc}"
                result.refill_retry_required = True
                return result
            except ImplementationSlotUnavailable as exc:
                # A missing/malformed/inconsistent generation binding (or any
                # other unreadable durable ownership evidence) must fail
                # closed for this owner only (REQ-008 of #2061); letting this
                # propagate would abort every other candidate in the same
                # batch (e.g. the capacity-refill loop), not just this one.
                result.error = f"Cannot safely establish implementation ownership evidence for {owner.key}: {exc}"
                result.refill_retry_required = True
                return result
        if already_owned:
            result.target_outcome = ExplicitTargetOutcome.SKIPPED
            assert implementation_key is not None
            try:
                skip_diagnostic = explain_already_owned(
                    self._get_local_job_store(),
                    repo_name,
                    item_number,
                    implementation_key,
                    slots.current_execution_id(owner) or "",
                )
                explanation = skip_diagnostic.message
            except Exception:
                logger.opt(exception=True).debug("Duplicate-start diagnostic failed for issue#{}; preserving refusal", item_number)
                prefix, retry_guidance = duplicate_suppression_guidance(repo_name, item_number)
                explanation = f"{prefix} Supplementary outcome evidence is unavailable. {retry_guidance}"
            result.actions = [explanation]
            _record_issue_stage_result(
                item_number,
                "issue.implementation-duplicate-suppression",
                f"issue#{item_number} duplicate automatic-start suppression",
                Outcome.SKIPPED,
                {"generation": implementation_key, "explanation": explanation},
            )
            return result
        if execution_id is None:
            # Classify once: the execution may finish before we persist the wait.
            owner_busy = bool(slots.active_execution_ids(owner))
            reason = "active execution already exists" if owner_busy else "logical implementation limit is occupied"
            if candidate.type == "pr":
                result.outcome = PRProcessingOutcome.DEFERRED
                admission_facts: dict[str, object] = {"owner": owner.key, "reason": reason}
                if automatic_pr and owner_busy:
                    result.target_reason = reason
                    result.retry_not_before = time.time() + 60
                    admission_facts["retry_not_before"] = result.retry_not_before
                _record_pr_stage_result(item_number, "pr.implementation-admission", f"pr#{item_number} implementation admission", Outcome.DEFERRED, admission_facts)
            result.target_outcome = ExplicitTargetOutcome.DEFERRED
            if not result.actions:
                result.actions = [f"Deferred - {reason} ({owner.key})"]
            result.capacity_deferred = not owner_busy
            return result

        if candidate.type == "pr":
            _record_pr_stage_result(item_number, "pr.implementation-admission", f"pr#{item_number} implementation admission", Outcome.COMPLETED, {"owner": owner.key, "reused_owner": owner_existed_before_admission})

        try:
            # Issue force changes scheduling eligibility, not generation-level
            # serialization. PR forced recovery retains its separate execution.
            if explicit_only and force and candidate.type == "pr" and not pr_followup:
                if advance_issue_attempt:
                    result = self._process_single_candidate_reserved(
                        repo_name,
                        candidate,
                        config,
                        cloud_mode,
                        force_adversarial_validation=True,
                        advance_issue_attempt=True,
                    )
                else:
                    result = self._process_single_candidate_reserved(repo_name, candidate, config, cloud_mode, force_adversarial_validation=True)
            else:
                with slots.serialize(owner), draft_pr_repair_authority_scope(draft_evidence.authority or draft_authority):
                    if retry_authority is not None:
                        _record_issue_stage_result(
                            item_number,
                            "issue.manual-retry",
                            f"issue#{item_number} manual retry authorized",
                            Outcome.COMPLETED,
                            {
                                "reason": "explicit --only --force --retry",
                                "owner": owner.key,
                                "request_id": retry_authority.request_id,
                                "attempt_id": retry_authority.attempt_id,
                                "generation": retry_authority.generation,
                                "phase": "owned",
                            },
                        )
                        result = self._process_single_candidate_reserved(
                            repo_name,
                            candidate,
                            config,
                            cloud_mode,
                            manual_retry=True,
                            retry_authority=retry_authority,
                            **({"explicit_only": True} if explicit_only and candidate.type == "issue" else {}),
                        )
                        result.actions.insert(
                            0,
                            f"Retry accepted for issue #{item_number}: request={retry_authority.request_id} attempt={retry_authority.attempt_id} phase=owned",
                        )
                    elif pr_followup:
                        result = self._process_single_candidate_reserved(repo_name, candidate, config, cloud_mode, explicit_only=True)
                    elif advance_issue_attempt:
                        if explicit_only and candidate.type == "issue":
                            result = self._process_single_candidate_reserved(repo_name, candidate, config, cloud_mode, advance_issue_attempt=True, explicit_only=True)
                        else:
                            result = self._process_single_candidate_reserved(repo_name, candidate, config, cloud_mode, advance_issue_attempt=True)
                    else:
                        if explicit_only and candidate.type == "issue":
                            result = self._process_single_candidate_reserved(repo_name, candidate, config, cloud_mode, explicit_only=True)
                        elif automatic_pr:
                            result = self._process_single_candidate_reserved(repo_name, candidate, config, cloud_mode, automatic_pr=True)
                        else:
                            result = self._process_single_candidate_reserved(repo_name, candidate, config, cloud_mode)
        finally:
            from .issue_dispatch import DispatchOutcome

            local_job_owns_execution = candidate.type == "issue" and result.dispatch_result is not None and result.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED
            if candidate.type == "pr" and not inherited_execution:
                try:
                    retained = self._get_local_job_store().pr_repair_for_execution(repo_name, item_number, execution_id)
                except RuntimeError as exc:
                    retained = None
                    local_job_owns_execution = True
                    result.target_outcome = ExplicitTargetOutcome.DEFERRED
                    result.error = f"Cannot confirm local PR repair ownership transfer: {exc}"
                if retained is not None:
                    handoff = result.repair_result.local_handoff if result.repair_result is not None else None
                    if handoff is not None and (handoff.job_id != retained.job_id or handoff.implementation_execution_id != execution_id):
                        result.error = "Durable local PR repair handoff identity does not match its retained execution"
                    local_job_owns_execution = True
            if not inherited_execution and not local_job_owns_execution:
                slots.finish_execution(owner, execution_id)
                if result.cloud_submission_not_started is True:
                    if candidate.type == "issue" and implementation_key is not None:
                        self.issue_stage_routing.record_implementation_not_started(repo_name, item_number, implementation_key, result.error or "all dispatch candidates confirmed not started")
                        _record_issue_stage_result(item_number, "issue.implementation-not-started", f"issue#{item_number} preparation retry", Outcome.DEFERRED, {"generation": implementation_key, "reason": result.error, "provider_started": False})
                    from .cloud_manager import CloudManager
                    from .cloud_run import CloudRunRepository

                    released = False
                    # Quota filtering can reject dispatch before the provider
                    # reads its journal. Preserve even unmirrored remote work.
                    with slots.serialize(owner):
                        try:
                            runs = CloudRunRepository(repo_name).list_for_issue(owner.number)
                            binding = CloudManager(repo_name).read_bindings_strict().get(str(owner.number))
                            if not runs and binding is None:
                                released = slots.release_unbound_idle_owner(owner)
                        except Exception as exc:
                            logger.warning(f"Retaining {owner.key} after rejected Cloud submission: cannot confirm absent provider ownership: {exc}")
                    _record_issue_stage_result(owner.number, "issue.cloud-submission-slot-release", f"issue#{owner.number} Cloud submission slot cleanup", Outcome.COMPLETED if released else Outcome.DEFERRED, {"slot_released": released, "reason": "Cloud submission did not start"})
                if not owner_existed_before_admission and result.actions == ["Skipped - another instance started processing (@auto-coder label added)"]:
                    slots.release_unbound_idle_owner(owner)
                slots.reconcile(self.github)
        return result

    def _process_slotless_dependabot(
        self,
        repo_name: str,
        candidate: Candidate,
        config: AutomationConfig,
        cloud_mode: bool,
        explicit_only: bool,
        force: bool,
        advance_issue_attempt: bool,
        automatic_pr: bool = False,
    ) -> CandidateProcessingResult:
        """Hold existing per-PR mutation authority without a feature reservation.

        Dependency repairs remain governed by the processor's existing skip
        policy. No asynchronous implementation execution is created here.
        """
        from .pr_processor import _fetch_authoritative_dependency_bot_pr, _is_feature_slotless_dependabot_pr, evaluate_dependency_bot_admission

        number = candidate.data["number"]
        result = CandidateProcessingResult(type="pr", number=number, title=candidate.data.get("title"), target_outcome=ExplicitTargetOutcome.DEFERRED, outcome=PRProcessingOutcome.DEFERRED)
        slots = self._get_implementation_slots(repo_name)
        pr_owner = ImplementationOwner("pr", number)
        # Prepare/read the shared store without creating a reservation, including
        # on the first evaluation in a newly configured repository.
        slots.active_execution_ids(pr_owner)

        def defer(reason: str, *, retryable: bool = True) -> CandidateProcessingResult:
            result.target_reason = reason
            result.actions = [f"Deferred - {reason}"]
            result.retry_not_before = time.time() + 60 if retryable else None
            _record_pr_stage_result(number, "pr.implementation-admission", f"pr#{number} implementation admission", Outcome.DEFERRED, {"owner": pr_owner.key, "capacity_class": "slotless-dependabot", "reason": reason, "retry_not_before": result.retry_not_before})
            return result

        with ExitStack() as locks:
            if not locks.enter_context(slots.try_serialize(pr_owner)):
                return defer("Dependabot PR is already being processed")
            refreshed, error = _fetch_authoritative_dependency_bot_pr(self.github, repo_name, candidate.data, number)
            if error or refreshed is None:
                result.refill_retry_required = True
                return defer(f"Cannot refresh slotless Dependabot identity: {error}")
            if refreshed.get("number") != number or not _is_feature_slotless_dependabot_pr(refreshed):
                return defer("Slotless Dependabot author or PR identity changed", retryable=False)
            candidate.data = refreshed
            if not self._is_pr_author_allowed(refreshed):
                return defer("PR author is not in the allowlist", retryable=False)
            decision = evaluate_dependency_bot_admission(self.github, repo_name, refreshed, config)
            if not decision.allowed:
                result.target_outcome = decision.outcome
                result.refill_retry_required = decision.outcome is ExplicitTargetOutcome.DEFERRED
                result.retry_not_before = time.time() + 60 if result.refill_retry_required else None
                result.target_reason = decision.reason
                result.actions = [decision.reason]
                _record_pr_stage_result(number, "pr.dependency-bot-admission", f"pr#{number} dependency-bot admission", Outcome(decision.outcome.value) if decision.outcome else Outcome.SKIPPED, {"reason": decision.reason})
                return result
            owner = slots.resolve_owner("pr", refreshed, self.github)
            if owner != pr_owner and not locks.enter_context(slots.try_serialize(owner)):
                return defer("Dependabot logical owner is already being processed")
            if any(slots.active_execution_ids(retained_owner) for retained_owner in {owner, pr_owner}):
                return defer("Dependabot PR has retained implementation execution ownership")
            if any(slots.has_provider_sessions(retained_owner) for retained_owner in {owner, pr_owner}):
                # Membership is not a provider liveness observation. In particular,
                # standalone PR membership has no independent cleanup scanner;
                # retain it visibly without introducing provider-status polling.
                return defer("Dependabot PR has retained provider membership; independent lifecycle settlement is required", retryable=False)
            if self._get_local_job_store().unsettled_pr_repair(repo_name, number) is not None:
                return defer("Dependabot PR has retained local repair ownership")
            _record_pr_stage_result(number, "pr.implementation-admission", f"pr#{number} implementation admission", Outcome.COMPLETED, {"owner": pr_owner.key, "capacity_class": "slotless-dependabot", "feature_slot_reserved": False})
            return self._process_single_candidate_reserved(repo_name, candidate, config, cloud_mode, force_adversarial_validation=explicit_only and force, advance_issue_attempt=advance_issue_attempt, automatic_pr=automatic_pr)

    @staticmethod
    def _is_difficult_issue(candidate: Candidate) -> bool:
        return any(str(label.get("name") if isinstance(label, dict) else label).strip().lower() == "difficult" for label in candidate.data.get("labels") or [])

    def _process_single_candidate_reserved(
        self,
        repo_name: str,
        candidate: Candidate,
        config: AutomationConfig,
        cloud_mode: bool = False,
        force_adversarial_validation: bool = False,
        advance_issue_attempt: bool = False,
        manual_retry: bool = False,
        retry_authority: Optional[ImplementationRetryRequest] = None,
        explicit_only: bool = False,
        automatic_pr: bool = False,
    ) -> CandidateProcessingResult:
        """Process a candidate under reserved execution or slotless PR serialization."""
        result = CandidateProcessingResult(
            type=candidate.type,
            number=candidate.data.get("number"),
            title=candidate.data.get("title"),
            success=False,
            actions=[],
            error=None,
        )

        if self.is_draining:
            result.target_outcome = ExplicitTargetOutcome.DEFERRED
            result.actions = ["Deferred - graceful shutdown began before reserved dispatch"]
            return result
        if manual_retry and retry_authority is None:
            result.target_outcome = ExplicitTargetOutcome.DEFERRED
            result.error = "Explicit retry dispatch requires durable owned retry authority"
            result.actions = ["Deferred - explicit retry dispatch authority is unavailable"]
            return result

        try:
            # Get item number and type
            item_number = candidate.data.get("number")
            item_type = candidate.type

            # Ensure item_number is not None
            if item_number is None:
                raise ValueError(f"Item number is missing for {item_type} #{candidate.data.get('number', 'N/A')}")

            implementation_slots = self._get_implementation_slots(repo_name)
            previous_binding = None
            if manual_retry and item_type == "issue":
                from .cloud_manager import CloudManager

                previous_binding = CloudManager(repo_name).read_bindings_strict().get(str(item_number))

            pr_followup = item_type == "pr" and config.cloud_followup is not None
            if item_type == "pr":
                from .pr_processor import _reject_unsafe_codex_cloud_pr, _require_pr_automation, evaluate_pr_ingress

                _require_pr_automation(self.github, repo_name, item_number)

                authority = evaluate_pr_ingress(self.github, repo_name, candidate.data, automatic=automatic_pr)
                if not authority.allow_ordinary_processing:
                    result.outcome = PRProcessingOutcome.DEFERRED
                    result.target_outcome = ExplicitTargetOutcome.DEFERRED
                    result.target_reason = authority.reason
                    result.retry_not_before = authority.retry_not_before
                    result.actions = [authority.reason]
                    return result

                if not pr_followup:
                    unsafe_branch_result = _reject_unsafe_codex_cloud_pr(self.github, repo_name, candidate.data, config, refresh_metadata=False)
                    if unsafe_branch_result.closed:
                        result.actions = list(unsafe_branch_result.actions)
                        result.success = True
                        result.target_outcome = ExplicitTargetOutcome.SUCCESS
                        return result
                    if unsafe_branch_result.metadata_error:
                        result.actions = list(unsafe_branch_result.actions)
                        result.error = unsafe_branch_result.metadata_error
                        if config.development_pr_admission is not None:
                            result.outcome = PRProcessingOutcome.DEFERRED
                            result.target_outcome = ExplicitTargetOutcome.DEFERRED
                            result.target_reason = unsafe_branch_result.metadata_error
                        return result
                    candidate.data = unsafe_branch_result.authoritative_pr_data or candidate.data

            # Check author allowlists before any processing or API actions
            if item_type == "pr" and not self._is_pr_author_allowed(candidate.data):
                logger.info(f"Skipping PR #{item_number} - author not in PR allowlist")
                result.target_outcome = ExplicitTargetOutcome.SKIPPED
                result.target_reason = "PR author is not in the allowlist"
                return result
            elif item_type == "issue" and not self._is_issue_author_allowed(candidate.data):
                logger.info(f"Skipping Issue #{item_number} - author not in Issue allowlist")
                result.target_outcome = ExplicitTargetOutcome.SKIPPED
                result.target_reason = "Issue author is not in the allowlist"
                return result

            # Candidate data is not an authority for GitHub's item type. The
            # Issues API represents pull requests as issue-like objects, and
            # candidates can also arrive from retries, explicit target_type
            # arguments, or other internal enqueue paths. Gate at the common
            # Issue dispatch boundary, before labels, attempts, branches,
            # CloudRuns, or task-start comments are ever created.
            if item_type == "issue":
                authoritative_type = self._get_authoritative_item_type(repo_name, item_number)
                if authoritative_type != "issue":
                    raise ValueError(f"Refusing Issue dispatch for {repo_name}#{item_number}: GitHub identifies the target as {authoritative_type}")
                if advance_issue_attempt:
                    from .attempt_manager import increment_attempt

                    increment_attempt(repo_name, item_number)

            if pr_followup:
                from .pr_processor import admit_cloud_ci_followup

                if not explicit_only:
                    raise ValueError("PR CI follow-up requires explicit single-target retry authority")
                owner = implementation_slots.resolve_owner("pr", candidate.data, self.github)
                context = LocalPRRepairContext(self._get_local_job_store(), implementation_slots.current_execution_id(owner) or "")
                result.repair_result = admit_cloud_ci_followup(repo_name, item_number, self.github, config, context)
                result.outcome = PRProcessingOutcome.DEFERRED
                result.target_outcome = ExplicitTargetOutcome.DEFERRED
                result.target_reason = result.repair_result.reason
                result.actions = [result.target_reason]
                return result

            # Close empty PRs before the label gate below.
            if item_type == "pr":
                from .pr_processor import _close_empty_pr

                empty_pr_result = _close_empty_pr(self.github, repo_name, candidate.data, config)
                if empty_pr_result.closed:
                    for action in empty_pr_result.actions:
                        logger.info(f"PR #{item_number}: {action}")
                    result.actions = list(empty_pr_result.actions)
                    # Start the new attempt on the unlocked issue(s) right away
                    for issue_number in empty_pr_result.issue_numbers:
                        result.actions.extend(self._process_unlocked_issue(repo_name, issue_number, config, cloud_mode))
                    result.success = True
                    result.target_outcome = ExplicitTargetOutcome.SUCCESS
                    return result

            # Use LabelManager context manager to handle @auto-coder label automatically
            with LabelManager(
                self.github,
                repo_name,
                item_number,
                item_type=item_type,
                config=config,
                # A replacement attempt continues the Issue's existing logical
                # ownership. Its retained @auto-coder label belongs to this
                # lifecycle, not another worker, so it must not reject the handoff.
                known_labels=candidate.data.get("labels") if candidate.data else None,
            ) as should_process:
                if not should_process:
                    get_trace_logger().log("Skip", f"Skipping {item_type} #{item_number} - already processing", item_type=item_type, item_number=item_number, details={"reason": "label_exists"})
                    result.target_outcome = ExplicitTargetOutcome.SKIPPED
                    result.actions = ["Skipped - another instance started processing (@auto-coder label added)"]
                    return result

                if item_type == "issue":
                    is_difficult = self._is_difficult_issue(candidate)
                    if config.cloud_followup and (is_difficult or not manual_retry or retry_authority is None or retry_authority.request_id != config.cloud_followup.request_id):
                        raise ValueError("Cloud follow-up requires the exact ordinary retry authority")
                    from .managed_implementation_contract import is_operator_dispatch
                    from .opensandbox_issue import OPENSANDBOX_PROVIDER, opensandbox_difficult_issue_selected, opensandbox_issue_selected

                    operator = explicit_only and manual_retry and not config.cloud_followup and is_operator_dispatch(retry_authority)
                    sibling = not (manual_retry or retry_authority or config.cloud_followup) and opensandbox_issue_selected(repo_name, item_number) and (not is_difficult or (explicit_only and opensandbox_difficult_issue_selected(repo_name, item_number)))
                    if not sibling and os.environ.get("AUTO_CODER_DEVELOPMENT_CONTROLLER") == "1":
                        # Neither provider has been entered. Preserve ordinary same-generation continuation.
                        result.cloud_submission_not_started = True
                        result.target_outcome = ExplicitTargetOutcome.DEFERRED
                        result.target_reason = "Development controller requires the assigned OpenSandbox route"
                        result.actions = [result.target_reason]
                        _record_issue_stage_result(item_number, "issue.dispatch-route", f"issue#{item_number} dispatch route: OpenSandbox assignment unavailable", Outcome.DEFERRED, {"route": OPENSANDBOX_PROVIDER, "reason": "provider_unavailable"})
                        return result
                    operator_candidates = None
                    if operator:
                        from .issue_dispatch import DispatchOutcome, DispatchResult, IssueAttemptIdentity
                        from .issue_processor import operator_issue_candidates

                        assert retry_authority is not None
                        try:
                            operator_candidates = operator_issue_candidates(repo_name, item_number, difficult=is_difficult)
                        except (ValueError, OSError):
                            operator_candidates = []
                        if not operator_candidates:
                            repo_owner, repo_short_name = repo_name.split("/", 1)
                            identity = IssueAttemptIdentity(repo_owner, repo_short_name, item_number, retry_authority.attempt_id)
                            result.target_outcome = ExplicitTargetOutcome.FAILED
                            result.outcome = PRProcessingOutcome.FAILED
                            result.error = result.target_reason = "provider_unavailable: no eligible supervised Issue backend for this repository"
                            result.dispatch_result = DispatchResult(identity, DispatchOutcome.FAILED, diagnostic="provider_unavailable")
                            result.actions = [result.error]
                            _record_issue_stage_result(item_number, "issue.dispatch-route", f"issue#{item_number} dispatch route", Outcome.FAILED, {"route": "operator", "reason": "provider_unavailable"})
                            return result
                    if is_difficult and not operator and not sibling:
                        # For difficult issues, delegate to backend_with_high_score_cloud directly
                        logger.info(f"Issue #{item_number} has 'difficult' label. Delegating to backend_with_high_score_cloud.")
                        get_trace_logger().log("Dispatch", f"Dispatching issue #{item_number} to High Score Cloud Backend (difficult label)", item_type="issue", item_number=item_number, details={"mode": "high_score_cloud"})
                        _record_issue_stage_result(item_number, "issue.dispatch-route", f"issue#{item_number} dispatch route", Outcome.COMPLETED, {"route": "high-score-cloud"})
                        from .issue_processor import _process_issue_high_score_cloud

                        result.actions = _process_issue_high_score_cloud(
                            repo_name,
                            candidate.data,
                            config,
                            self.github,
                            label_context=should_process,
                            implementation_slots=implementation_slots,
                            local_job_store=(self._get_local_job_store() if explicit_only or self.local_job_store is not None else None),
                            implementation_execution_id=implementation_slots.current_execution_id(ImplementationOwner("issue", item_number)) or "",
                            dispatch_observer=lambda dispatch: setattr(result, "dispatch_result", dispatch.result),
                            **({"manual_retry": True} if manual_retry else {}),  # type: ignore[arg-type]
                            **({"retry_authority": retry_authority} if retry_authority is not None else {}),  # type: ignore[arg-type]
                        )
                    else:
                        route = "operator" if operator else "ordinary"
                        if sibling:
                            route = OPENSANDBOX_PROVIDER
                        get_trace_logger().log("Dispatch", f"Dispatching issue #{item_number} through the {route} backend pool", item_type="issue", item_number=item_number, details={"mode": route})
                        _record_issue_stage_result(item_number, "issue.dispatch-route", f"issue#{item_number} dispatch route", Outcome.COMPLETED, {"route": route})
                        from .issue_processor import _dispatch_issue_candidates, _ordinary_issue_candidates

                        dispatch = _dispatch_issue_candidates(
                            repo_name,
                            candidate.data,
                            config,
                            self.github,
                            [OPENSANDBOX_PROVIDER] if sibling else operator_candidates if operator_candidates is not None else _ordinary_issue_candidates(repo_name),
                            require_supervised=manual_retry and not config.cloud_followup,
                            label_context=should_process,
                            implementation_slots=implementation_slots,
                            retry_authority=retry_authority,
                            local_job_store=(self._get_local_job_store() if sibling or explicit_only or self.local_job_store is not None else None),
                            implementation_execution_id=implementation_slots.current_execution_id(ImplementationOwner("issue", item_number)) or "",
                            **({"opensandbox": True} if sibling else {}),
                        )
                        result.actions = dispatch.actions
                        result.dispatch_result = dispatch.result

                    # Cloud launchers persist the authoritative provider task in
                    # CloudManager. Mirror that production output into logical
                    # slot membership before the local launch execution returns,
                    # so later generations cannot validate around remote work.
                    from .cloud_manager import CloudManager
                    from .issue_dispatch import DispatchOutcome

                    if result.dispatch_result is not None and result.dispatch_result.outcome not in {
                        DispatchOutcome.LOCAL_COMPLETED,
                        DispatchOutcome.LOCAL_ACCEPTED,
                        DispatchOutcome.REMOTE_ACCEPTED,
                    }:
                        result.success = False
                        failed_sibling = sibling and result.dispatch_result.outcome is DispatchOutcome.FAILED
                        result.outcome = PRProcessingOutcome.FAILED if failed_sibling else PRProcessingOutcome.DEFERRED
                        result.target_outcome = ExplicitTargetOutcome.FAILED if failed_sibling else ExplicitTargetOutcome.DEFERRED
                        result.target_reason = result.dispatch_result.diagnostic
                        result.error = result.dispatch_result.diagnostic
                        read_deferral = result.dispatch_result.read_deferral
                        result.cloud_submission_not_started = result.dispatch_result.outcome is DispatchOutcome.DEFERRED and result.dispatch_result.tracking_complete and (read_deferral is not None or not result.dispatch_result.claim_incarnation)
                        if read_deferral is not None:
                            result.retry_not_before = max(result.retry_not_before or 0, read_deferral.retry_at)
                        if not result.actions and result.dispatch_result.diagnostic:
                            result.actions = [result.dispatch_result.diagnostic]
                        return result

                    remote_accepted = result.dispatch_result is not None and result.dispatch_result.outcome is DispatchOutcome.REMOTE_ACCEPTED
                    # An older CSV pointer is not a supervised job's receipt.
                    binding = CloudManager(repo_name).get_binding(item_number) if not operator or remote_accepted else None
                    if manual_retry and ((is_difficult and not operator) or remote_accepted):
                        # Codex retries are classified from their exact durable
                        # receipt, never from action wording or whether an
                        # arbitrary CSV pointer happened to change.
                        assert retry_authority is not None
                        classification = self._reconcile_recorded_codex_retry(repo_name, retry_authority.request_id)
                        if classification is not None:
                            outcome, reason = classification
                            result.target_outcome = outcome
                            result.target_reason = reason
                            result.actions.append(reason)
                            result.success = outcome in {ExplicitTargetOutcome.SUCCESS, ExplicitTargetOutcome.SKIPPED}
                            if outcome is ExplicitTargetOutcome.DEFERRED:
                                result.error = reason
                            return result
                        if binding is None or binding == previous_binding:
                            raise RuntimeError("Manual retry did not establish a new provider tracking target")
                    if binding is not None:
                        owner = ImplementationOwner("issue", item_number)
                        if not self._get_implementation_slots(repo_name).record_provider_session(owner, binding.task_id):
                            raise RuntimeError(f"Could not retain asynchronous implementation ownership for issue #{item_number}")
                    result.success = True
                    result.target_outcome = ExplicitTargetOutcome.SUCCESS
                elif item_type == "pr":
                    # PR processing
                    pr_result = process_pull_request(
                        self.github,
                        config,
                        repo_name,
                        candidate.data,
                        force_adversarial_validation=force_adversarial_validation,
                        adversarial_validation_scheduler=self.adversarial_validation_scheduler,
                        stage_routing=self.issue_stage_routing,
                        implementation_slots=self._get_implementation_slots(repo_name),
                        local_repair_context=LocalPRRepairContext(
                            self._get_local_job_store(),
                            implementation_slots.current_execution_id(implementation_slots.resolve_owner("pr", candidate.data, self.github)) or "",
                            forced_retry=force_adversarial_validation,
                        ),
                    )
                    result.actions = pr_result.actions_taken
                    # Check if there was an error during processing
                    if pr_result.error:
                        result.error = pr_result.error
                    result.outcome = pr_result.outcome
                    result.retry_not_before = pr_result.retry_not_before
                    result.target_reason = pr_result.target_reason
                    result.repair_result = pr_result.repair_result
                    result.final_gate = pr_result.final_gate
                    result.success = pr_result.outcome != PRProcessingOutcome.FAILED
                    result.target_outcome = {
                        PRProcessingOutcome.BLOCKED: ExplicitTargetOutcome.BLOCKED,
                        PRProcessingOutcome.SUCCESS: ExplicitTargetOutcome.SUCCESS,
                        PRProcessingOutcome.DEFERRED: ExplicitTargetOutcome.DEFERRED,
                        PRProcessingOutcome.FAILED: ExplicitTargetOutcome.FAILED,
                    }[pr_result.outcome]

        except PRAutomationRefused as exc:
            guard = exc.decision
            if guard.blocked:
                self._schedule_pending_pr_capacity_check(repo_name, candidate.data, guard.paused)
            result.target_outcome = ExplicitTargetOutcome.BLOCKED if guard.blocked else ExplicitTargetOutcome.DEFERRED
            result.outcome = PRProcessingOutcome.BLOCKED if guard.blocked else PRProcessingOutcome.DEFERRED
            result.target_reason = guard.reason
            result.actions = [guard.reason]
            if not guard.blocked:
                result.retry_not_before = time.time() + 60
        except CloudSubmissionNotStartedError as e:
            result.cloud_submission_not_started = True
            result.error = str(e)
            result.actions = [f"Deferred: {e}"]
            result.target_outcome = ExplicitTargetOutcome.DEFERRED
            result.outcome = PRProcessingOutcome.DEFERRED
        except AutoCoderRetryableBackendError as e:
            diagnostic = str(e)
            result.actions.append(f"Deferred: {diagnostic}")
            result.error = diagnostic
            result.outcome = PRProcessingOutcome.DEFERRED
            result.success = True
            result.target_outcome = ExplicitTargetOutcome.DEFERRED
            logger.warning(f"Deferred {candidate.type} #{candidate.data.get('number', 'N/A')} after retryable backend failure: {diagnostic}")
        except Exception as e:
            result.error = str(e)
            result.target_outcome = ExplicitTargetOutcome.FAILED
            result.target_reason = str(e)
            logger.error(f"Error processing {candidate.type} #{candidate.data.get('number', 'N/A')}: {e}")

        return result

    def _defer_issue_evaluation(
        self,
        repo_name: str,
        item_number: int,
        issue_data: Dict[str, Any],
        error: GitHubRequestError,
        result: CandidateProcessingResult,
        *,
        revision_known: bool = True,
        governor_deadline: float | None = None,
        unfinished_effects: tuple[str, ...] = (ISSUE_PROCESSING_REFRESH_EFFECT, ISSUE_PROCESSING_STAGE),
    ) -> CandidateProcessingResult:
        """Retain an Issue hierarchy/readiness evaluation interrupted by GitHub.

        Mirrors ``process_pull_request``'s ``GitHubRequestError`` handling for
        PRs (see ``pr_processor.py``): the obligation is durably registered
        with the pending-work scheduler (``ISSUE_PROCESSING_STAGE``) instead of
        being reported as an ordinary error, so a registered stage handler
        resumes it through current authoritative state (REQ-001, REQ-002).
        """
        # Initial refill enumeration can be refused before a snapshot exists.
        # Its empty revision requires a fresh strict read when due rather than
        # pretending the number-only placeholder was authoritative content.
        revision = _issue_content_revision(issue_data) if revision_known else ""
        identity = WorkIdentity(repo_name, f"issue:{item_number}", ISSUE_PROCESSING_STAGE, revision)
        obligation = get_pending_work_store(repo_name).defer(
            identity,
            error,
            unfinished_effects,
            governor_deadline=governor_deadline,
        )
        logger.warning(
            "Deferred GitHub reconciliation repository={} issue={} stage={} reason={} api_origin={} retry_at={} delivery={}",
            repo_name,
            item_number,
            ISSUE_PROCESSING_STAGE,
            getattr(error, "reason", obligation.reason.value),
            error.outcome.context.api_origin,
            obligation.not_before,
            error.outcome.delivery.value,
        )
        self._wake_pending_work()
        result.error = str(error)
        if isinstance(error, GitHubRequestDeferred):
            result.failure = error
        result.target_outcome = ExplicitTargetOutcome.DEFERRED
        result.target_reason = (
            f"Deferred reconciliation for {repo_name} issue #{item_number}: "
            f"stage={ISSUE_PROCESSING_STAGE}; "
            f"reason={getattr(error, 'reason', obligation.reason.value)}; "
            f"api_origin={error.outcome.context.api_origin}; "
            f"retry_at={obligation.not_before}; "
            f"delivery={error.outcome.delivery.value}"
        )
        result.actions = [result.target_reason]
        result.refill_retry_required = True
        return result

    def _defer_wrapped_reconciliation(
        self,
        repo_name: str,
        item_number: int,
        issue_data: Dict[str, Any],
        error: BaseException,
        result: CandidateProcessingResult,
    ) -> CandidateProcessingResult | None:
        """Retain supported reconciliation failures without losing certainty."""
        deferred = _reconciliation_request_error(error)
        if deferred is None:
            return None
        throttle_deadline = None
        effects: tuple[str, ...] = (ISSUE_PROCESSING_REFRESH_EFFECT, ISSUE_PROCESSING_STAGE)
        if deferred.outcome.classification in {GitHubApiOutcome.PRIMARY_THROTTLED, GitHubApiOutcome.SECONDARY_THROTTLED, GitHubApiOutcome.THROTTLED}:
            # Retain the server reset and a local floor even without Retry-After.
            # Every resumed read still passes the shared governor, which can
            # impose a later deadline after repeated or concurrent throttles.
            metadata = deferred.outcome.metadata
            reset = metadata.rate_limit_reset if metadata.rate_limit_remaining == 0 else None
            throttle_deadline = max(time.time() + 60, reset or 0)
            effects += (ISSUE_PARENT_RECONCILIATION_EFFECT,)
        result = self._defer_issue_evaluation(repo_name, item_number, issue_data, deferred, result, governor_deadline=throttle_deadline, unfinished_effects=effects)
        if isinstance(deferred, GitHubRequestDeferred) or deferred.outcome.classification in {GitHubApiOutcome.PRIMARY_THROTTLED, GitHubApiOutcome.SECONDARY_THROTTLED, GitHubApiOutcome.THROTTLED}:
            result.failure = deferred
        if deferred.outcome.classification is not GitHubApiOutcome.REFUSED:
            _record_issue_stage_result(item_number, "issue.parent-reconciliation", f"issue#{item_number} parent reconciliation", Outcome.DEFERRED, {"reason": str(deferred), "delivery": deferred.outcome.delivery.value})
        return result

    def _defer_validation_publication(
        self,
        repo_name: str,
        item_number: int,
        decision: ValidationDecision,
        error: GitHubRequestError,
        result: CandidateProcessingResult,
    ) -> CandidateProcessingResult:
        """Retain a BLOCKED publication (diagnostic/readiness-withdrawal) interrupted by GitHub.

        Unlike ``_defer_issue_evaluation`` this never reports the durable
        ``BLOCKED`` terminal outcome on an operational failure (REQ-006): a
        publication interruption stays a DEFERRED, automatically-resumable
        obligation on ``VALIDATION_PUBLICATION_STAGE``, and only the effects
        this specific decision has not yet durably completed (per the
        ``SpecificationValidationStore`` flags) are retained (REQ-001, REQ-002).
        """
        identity = validation_publication_identity(repo_name, item_number, decision.identity.key)
        validator = self._get_specification_validator(repo_name)
        current = validator.store.get(decision.identity)
        unfinished: tuple[str, ...] = ()
        if current is None or not current.findings_published:
            unfinished += (DIAGNOSTIC_EFFECT,)
        if current is None or not current.readiness_removed:
            unfinished += (READINESS_WITHDRAWAL_EFFECT,)
        obligation = get_pending_work_store(repo_name).defer(identity, error, unfinished)
        logger.warning(
            "Deferred BLOCKED publication for Issue #{} after GitHub operational failure {}; next eligible at {}",
            item_number,
            obligation.reason.value,
            obligation.not_before,
        )
        self._wake_pending_work()
        result.error = str(error)
        result.target_outcome = ExplicitTargetOutcome.DEFERRED
        result.actions = [f"Deferred BLOCKED publication: {obligation.reason.value}"]
        return result

    def _reconcile_terminal_pr_resumption(self, repo_name: str, pr_data: dict[str, object]) -> bool:
        """End stale resumption work without admitting another implementation.

        The caller has freshly observed terminal PR metadata. Ordinary slot
        reconciliation still checks execution liveness and complete ownership;
        Issue-owned work uses the existing retirement obligation as well.
        """
        pr_number = pr_data["number"]
        if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
            raise ValueError("Terminal PR resumption requires a positive PR number")
        if not self._reconcile_closed_product_merge(repo_name, pr_number):
            return False
        self.invalidations.retire_ci_watches(repo_name, pr_number)
        self._schedule_pr_owner_reclamation(repo_name, pr_data)
        self._get_implementation_slots(repo_name).reconcile(self.github)
        self.notify_pr_merged_or_closed()
        return True

    def _reconcile_closed_product_merge(self, repo_name: str, pr_number: int) -> bool:
        # Finalization/resumption callers retain their settlement-only gate.
        result = self._reconcile_closed_product_merge_outcome(repo_name, pr_number)
        if result.closed_without_delivery:
            _record_pr_stage_result(pr_number, "pr.merge-delivery", f"pr#{pr_number} merge delivery", Outcome.DEFERRED, {"status": result.status, "reason": result.reason})
        return result.permitted_to_finalize

    def _reconcile_closed_product_merge_outcome(self, repo_name: str, pr_number: int, observed: Mapping | None = None) -> "ProductMergeOutcome":
        """Keep affirmative PR non-delivery separate from work settlement permission."""
        from .specification_product_merge import ProductMergeOutcome, product_merge_policy

        if self.config.review_without_merge_pr_url:
            return ProductMergeOutcome("pending", "Review without merge does not reconcile product delivery")

        result = product_merge_policy(self.github).reconcile(repo_name, pr_number, observe_external=True, observed=observed)
        if result.permitted_to_finalize:
            if result.decision is not None:
                from .managed_work_settlement import reconcile_managed_delivery

                reconcile_managed_delivery(self.github, result.decision)
        elif not result.closed_without_delivery:
            _record_pr_stage_result(pr_number, "pr.merge-delivery", f"pr#{pr_number} merge delivery", Outcome.DEFERRED, {"status": result.status, "reason": result.reason})
            logger.info("Product merge reconciliation for {}#{} remains {}: {}", repo_name, pr_number, result.status, result.reason)
        return result

    def _schedule_pending_pr_capacity_check(self, repo_name: str, pr_data: Dict[str, Any], observed_pause: bool) -> None:
        """Wake capacity reconciliation without retiring PR checkpoints or starting work."""
        from .pr_automation_guard import has_pending_pr_label

        try:
            # A latched intervention stop can precede label evaluation. Its list
            # metadata is only a wake hint; the capacity producer reads GitHub fresh.
            if not observed_pause and not has_pending_pr_label(pr_data.get("labels", [])):
                return
            slots = self._get_implementation_slots(repo_name)
            schedule_reevaluation_for_pr_owner(pr_data, slots, self.github, reason="pending-label")
        except Exception as exc:
            logger.warning("Could not schedule pending PR capacity check in {}: {}", repo_name, exc)

    def _schedule_pr_owner_reclamation(self, repo_name: str, pr_data: Dict[str, Any], reason: str = "pr-closed") -> None:
        """Resolve a closed/merged PR's owner and schedule its reclamation check.

        Issue #2148 REQ-001: a terminal PR observation must make the affected
        ordinary Issue owner eligible for reconciliation without itself
        starting a new coding execution. Failures here are logged and
        swallowed -- this is a best-effort scheduling hint, never a blocker
        for the caller's own (already-authorized) completion.
        """
        try:
            from .pr_processor import _retire_closed_cloud_checkpoint

            number = pr_data["number"]
            if type(number) is not int or number <= 0:
                raise ValueError("Terminal PR checkpoint retirement requires a positive PR number")
            _retire_closed_cloud_checkpoint(repo_name, number)
        except Exception as exc:
            logger.warning(f"Could not retire closed-PR checkpoint series in {repo_name}: {exc}")
        try:
            slots = self._get_implementation_slots(repo_name)
            number = pr_data.get("number")
            if type(number) is int and number > 0:
                slots.reconcile_closed_parked_pr(number, self.github)
            schedule_reevaluation_for_pr_owner(pr_data, slots, self.github, reason=reason)
        except Exception as exc:
            logger.warning(f"Could not schedule reclamation reevaluation for PR reclamation in {repo_name}: {exc}")

    def _get_implementation_slots(self, repo_name: str) -> ImplementationSlotRepository:
        with self._implementation_slots_lock:
            if self.implementation_slots is None or self.implementation_slots.repo_name != repo_name:
                self.implementation_slots = ImplementationSlotRepository(repo_name, self.config.MAX_CONCURRENT_IMPLEMENTATIONS)
            return self.implementation_slots

    def _schedule_codex_retry_handoff(self, repo_name: str, request_id: str, issue_number: int) -> None:
        identity = WorkIdentity(repo_name, f"issue:{issue_number}:retry:{request_id}", CODEX_RETRY_HANDOFF_STAGE, request_id)
        get_pending_work_store(repo_name).schedule_reevaluation(identity, (CODEX_RETRY_HANDOFF_EFFECT,))
        self._wake_pending_work()

    def _rediscover_codex_retry_handoff(self, repo_name: str, request_id: str, issue_number: int) -> None:
        """Create missing startup work without rearming retained retry state."""
        identity = WorkIdentity(repo_name, f"issue:{issue_number}:retry:{request_id}", CODEX_RETRY_HANDOFF_STAGE, request_id)
        pending_store = get_pending_work_store(repo_name)
        if pending_store.get(identity) is None:
            pending_store.schedule_reevaluation(identity, (CODEX_RETRY_HANDOFF_EFFECT,))
        self._wake_pending_work()

    def _reconcile_recorded_codex_retry(self, repo_name: str, request_id: str) -> tuple[ExplicitTargetOutcome, str] | None:
        from .retry_dispatch import RetryDispatchRepository

        handoff = RetryDispatchRepository(repo_name).get(request_id)
        if handoff is None or handoff.route != "codex-cloud":
            return None
        return self._codex_retry_reconciler(repo_name).reconcile(request_id)

    def _codex_retry_reconciler(self, repo_name: str) -> CodexRetryReconciler:
        """Wire accepted-retry reconciliation to this controller's stores."""
        return CodexRetryReconciler(
            repo_name,
            self._get_implementation_slots(repo_name),
            lambda request_id, issue_number: self._schedule_codex_retry_handoff(repo_name, request_id, issue_number),
            self.github,
        )

    def get_implementation_slot_snapshot(self, repo_name: str) -> ImplementationSlotObservation:
        """Public read-only occupancy observation for `repo_name`'s slot store.

        When this controller is not yet bound to any repository (before any
        worker/admission call has run), or is already bound to exactly
        `repo_name`, this reuses (and, only in the unbound case, lazily
        establishes) the same instance admission/lifecycle operations use,
        so the dashboard observes this controller's actual effective store
        and normal limit rather than a default substitute.

        Deliberately never lets this read *replace* an existing binding to
        a *different* repository: that would rebind live controller state
        as a side effect of a read-only diagnostic call (REQ-006).
        Establishing the *first* binding from an unbound (`None`)
        controller is not a rebind, so this diagnostic read can still be
        what lazily establishes the binding admission/lifecycle operations
        reuse afterward -- but that check-then-establish step shares
        `_implementation_slots_lock` with `_get_implementation_slots`, so a
        concurrent lifecycle call that wins the race to establish a
        *different* repository's binding is never subsequently overwritten
        by this observation once it resumes: this method re-reads the
        binding under the same lock immediately before acting, rather than
        trusting an earlier, possibly now-stale read. Only a genuine
        mismatch (whether observed on the first read or discovered after
        losing the race) constructs a standalone, uncached repository
        object scoped to `repo_name` -- observing that repository's own
        correctly-selected store without ever touching or replacing the
        controller's actual binding. This is a non-blocking diagnostic
        read only; it never creates, repairs or mutates durable slot state.
        """
        with self._implementation_slots_lock:
            current = self.implementation_slots
            if current is None:
                self.implementation_slots = ImplementationSlotRepository(repo_name, self.config.MAX_CONCURRENT_IMPLEMENTATIONS)
                repository = self.implementation_slots
            elif current.repo_name == repo_name:
                repository = current
            else:
                repository = ImplementationSlotRepository(repo_name, self.config.MAX_CONCURRENT_IMPLEMENTATIONS)
        return repository.snapshot()

    def _get_authoritative_item_type(self, repo_name: str, item_number: int) -> str:
        """Establish an issue-like target's authoritative GitHub type.

        A caller-supplied candidate type is not authoritative: GitHub's Issues
        API represents pull requests as issue-like objects, and candidates can
        arrive already misclassified from stale collections, explicit
        target_type arguments, or other internal enqueue paths. Delegates to
        the shared implementation (util.gh_cache.resolve_authoritative_item_type)
        so every Issue dispatch path
        uses the same cache-bypassing lookup and the same fail-closed behavior.
        """
        return resolve_authoritative_item_type(self.github, repo_name, item_number)

    def _process_unlocked_issue(
        self,
        repo_name: str,
        issue_number: int,
        config: AutomationConfig,
        cloud_mode: bool,
        advance_attempt: bool = False,
    ) -> List[str]:
        """Process an issue unlocked after empty PR closure.

        Args:
            repo_name: Repository name
            issue_number: Issue to start the next attempt on
            config: AutomationConfig instance
            cloud_mode: Whether to use cloud mode for processing

        Returns:
            Actions taken while processing the issue
        """
        issue_candidate = self._create_candidate_from_single(repo_name, "issue", issue_number)
        if not issue_candidate:
            logger.warning(f"Could not build a candidate for issue #{issue_number}, skipping the new attempt")
            return [f"Failed to start a new attempt for issue #{issue_number}"]

        logger.info(f"Starting a new attempt for issue #{issue_number}")
        issue_result = self._process_single_candidate_unified(
            repo_name,
            issue_candidate,
            config,
            cloud_mode=cloud_mode,
            continue_execution=True,
            advance_issue_attempt=advance_attempt,
            origin="stale-provider-session-reassignment",
        )
        actions = [f"Started a new attempt for issue #{issue_number}"] + list(issue_result.actions)
        if issue_result.error:
            actions.append(f"Error processing issue #{issue_number}: {issue_result.error}")
        return actions

    def _process_single_candidate(self, repo_name: str, candidate: Candidate, origin: str = "worker") -> CandidateProcessingResult:
        """Process a single candidate (issue/PR).

        Args:
            repo_name: Repository name
            candidate: Target candidate to process
            origin: Diagnostic label for what triggered this evaluation
                (REQ-001); does not affect processing behavior.

        Returns:
            Processing result
        """
        # Daemon intake may run before start_automation has assembled the
        # repository runner. Establish the same lazy durable authority before
        # dispatch routing decides between handoff and synchronous execution.
        if candidate.type == "issue":
            self._get_local_job_store()

        if self.config.cloud_mode is not None:
            cloud_mode = self.config.cloud_mode
        else:
            from .llm_backend_config import is_cloud_mode_enabled

            cloud_mode = is_cloud_mode_enabled(repo_name=repo_name)

        readiness = worker_readiness(self.invalidations.readiness, candidate.ready_target, candidate.invalidation_generation) if ci_ready_enabled() and candidate.type == "pr" and candidate.ready_target is not None and candidate.invalidation_generation is not None else nullcontext()
        with readiness:
            return self._process_single_candidate_unified(
                repo_name,
                candidate,
                self.config,
                cloud_mode=cloud_mode,
                origin=origin,
                automatic_pr=candidate.type == "pr",
            )

    def _future_issue_admission_deferral(self, repo_name: str, issue_number: int) -> PendingObligation | None:
        """Return the target's retained admission deadline while it is closed."""
        now = time.time()
        entity = f"issue:{issue_number}"
        for obligation in get_pending_work_store(repo_name).all_pending():
            if obligation.identity.entity == entity and obligation.identity.stage == ISSUE_PROCESSING_STAGE and _is_issue_reconciliation_wait(obligation) and obligation.not_before > now and not is_current_pending_work_claim(obligation):
                return obligation
        return None

    def _future_issue_provider_read_wait(self, repo_name: str, issue_number: int) -> DeferredInvalidation | None:
        retained = self.invalidations.get_deferred(EntityIdentity(repo_name, "issue", issue_number))
        return retained if retained is not None and retained.reason == "issue_provider_read_deferred" and retained.retry_not_before > time.time() else None

    def _retain_issue_provider_read_wait(self, result: CandidateProcessingResult, deadline_floor: float = 0) -> None:
        """Hand a non-worker dispatch wait to the existing native queue."""
        from .issue_dispatch import DispatchOutcome

        dispatch = result.dispatch_result
        if dispatch is None or dispatch.read_deferral is None:
            raise ValueError("A structured Issue provider read wait is required")
        evidence = dispatch.read_deferral
        if (
            dispatch.outcome is not DispatchOutcome.DEFERRED
            or not dispatch.tracking_complete
            or dispatch.provider != "codex-cloud"
            or (dispatch.identity.full_repository_name, dispatch.identity.issue_number, dispatch.identity.implementation_attempt_id, dispatch.claim_incarnation) != (evidence.repository, evidence.issue_number, evidence.attempt, evidence.incarnation)
        ):
            raise ValueError("The read wait does not identify this exact unsent dispatch")
        try:
            retained = self.invalidations.retain_issue_dispatch_wait(evidence, max(deadline_floor, evidence.retry_at, result.retry_not_before or 0))
        except Exception as exc:
            error = PendingWorkPersistenceError("Could not retain Issue provider read-wait custody")
            self._record_refill_fault(evidence.repository, None, "issue_provider_read_wait_persistence", error, "intervention_required")
            raise error from exc
        self._record_issue_provider_read_wait(result, retained.retry_not_before)
        if self._loop is not None and self._invalidation_wake_event is not None:
            self._loop.call_soon_threadsafe(self._invalidation_wake_event.set)

    @staticmethod
    def _record_issue_provider_read_wait(result: CandidateProcessingResult, deadline: float) -> None:
        dispatch = result.dispatch_result
        if dispatch is None or dispatch.read_deferral is None:
            return
        evidence = dispatch.read_deferral
        logger.warning("Retained Issue provider read wait repository={} issue={} phase={} retry_at={} error={}", evidence.repository, evidence.issue_number, evidence.phase, deadline, result.error)
        try:
            collector = get_trace_collector()
            with collector.start_execution(evidence.repository, "issue", evidence.issue_number, origin="issue-provider-read-wait", stage_id="issue.dispatch.read-wait") as handle:
                _record_issue_stage_result(
                    evidence.issue_number,
                    "issue.dispatch.read-wait",
                    f"issue#{evidence.issue_number} provider read wait",
                    Outcome.DEFERRED,
                    {"reason": "issue_provider_read_deferred", "phase": evidence.phase, "retry_at": deadline, "effect": "scheduling-only", "attempt": evidence.attempt, "incarnation": evidence.incarnation},
                )
                handle.set_outcome(Outcome.DEFERRED)
        except Exception:
            logger.opt(exception=True).debug("Issue read-wait diagnostic failed; preserving durable custody")

    def _pending_work_refusal(self, repo_name: str) -> Optional[str]:
        """Return a refusal message unless ``repo_name``'s pending-work storage is READY.

        Establishes READY (including atomic fresh initialization when no
        legacy work exists) before any repository work that could depend on
        pending-work retention or resumption.
        """
        try:
            get_pending_work_store(repo_name)
        except PendingWorkPersistenceError as exc:
            logger.error("Refusing repository work for {}: {}", repo_name, exc)
            return str(exc)
        return None

    def run(self, repo_name: str) -> Dict[str, Any]:
        """Run the main automation process."""
        logger.info(f"Starting automation for repository: {repo_name}")
        refusal = self._pending_work_refusal(repo_name)
        if refusal is not None:
            return {
                "repository": repo_name,
                "timestamp": datetime.now().isoformat(),
                "issues_processed": [],
                "prs_processed": [],
                "errors": [refusal],
            }

        # Check if current branch corresponds to a closed PR/Issue
        if not self._check_and_handle_closed_branch(repo_name):
            # check_and_handle_closed_state will handle branch switching and exit
            # This line should not be reached, but just in case
            return {
                "repository": repo_name,
                "timestamp": datetime.now().isoformat(),
                "issues_processed": [],
                "prs_processed": [],
                "errors": ["Exited due to closed item on current branch"],
            }

        # Get LLM backend information
        llm_backend_info = self._get_llm_backend_info()

        results: Dict[str, Any] = {
            "repository": repo_name,
            "timestamp": datetime.now().isoformat(),
            "llm_backend": llm_backend_info["backend"],
            "llm_provider": llm_backend_info["provider"],
            "llm_model": llm_backend_info["model"],
            "issues_processed": [],
            "prs_processed": [],
            "errors": [],
        }

        try:
            # Get initial candidates
            total_processed = 0

            while True:
                heartbeat("run:check-updates", repo_name)

                # Check for updates and restart if necessary
                check_for_updates_and_restart()

                # Pull latest changes for monitored repository
                try:
                    logger.info("Pulling latest changes for monitored repository...")
                    pull_res = git_pull()
                    if not pull_res.success:
                        logger.warning(f"Failed to pull latest changes: {pull_res.stderr}")
                except Exception as e:
                    logger.warning(f"Failed to pull monitored repository: {e}")

                # Get candidates
                candidates = self._get_candidates(repo_name)

                if not candidates:
                    logger.info("No more candidates found, ending automation")
                    break

                # Process all candidates in this batch
                batch_processed = 0
                for candidate in candidates:
                    try:
                        logger.info(f"Processing {candidate.type} #{candidate.data.get('number', 'N/A')}")
                        heartbeat("run:processing", f"{candidate.type} #{candidate.data.get('number', 'N/A')}")

                        # Process the candidate
                        result = self._process_single_candidate(repo_name, candidate, origin="batch-scan-worker")

                        # Track results
                        # Convert dataclass to dict for backward compatibility with existing code
                        result_dict = {
                            "type": result.type,
                            "number": result.number,
                            "title": result.title,
                            "success": result.success,
                            "actions": result.actions,
                            "error": result.error,
                            "outcome": result.outcome.value,
                        }
                        if candidate.type == "issue":
                            results["issues_processed"].append(result_dict)  # type: ignore
                        elif candidate.type == "pr":
                            results["prs_processed"].append(result_dict)  # type: ignore

                        batch_processed += 1
                        total_processed += 1

                        logger.info(f"Successfully processed {candidate.type} #{candidate.data.get('number', 'N/A')}")

                    except Exception as e:
                        error_msg = f"Failed to process candidate: {e}"
                        logger.error(error_msg)
                        results["errors"].append(error_msg)  # type: ignore

                # If no candidates were processed in this batch, end the loop
                if batch_processed == 0:
                    logger.info("No candidates were processed in this batch, ending automation")
                    break

                # Clear GitHub API cache after each batch
                get_github_cache().clear()
                logger.debug("Cleared GitHub API cache")
            # Save results report
            self._save_report(results, "automation_report", repo_name)

            logger.info(f"Automation completed for {repo_name}")
            return results

        except Exception as e:
            error_msg = f"Automation failed for {repo_name}: {e}"
            logger.error(error_msg)
            results["errors"].append(error_msg)  # type: ignore
            return results

    def process_single(
        self,
        repo_name: str,
        target_type: str,
        number: int,
        cloud_mode: bool = False,
        *,
        explicit_only: bool = False,
        force: bool = False,
        retry: bool = False,
        resume: bool = False,
    ) -> Dict[str, Any]:
        """Process a single issue or PR by number.

        Args:
            repo_name: Repository name
            target_type: Type of target ('issue' or 'pr')
            number: Issue or PR number
            cloud_mode: Whether to use cloud mode for processing (default: False)

        Returns:
            Dictionary with processing results
        """
        if self.config.review_without_merge_pr_url and (not explicit_only or target_type != "pr" or force or retry or resume or self.config.AUTO_MERGE or self.config.review_without_merge_pr_url != f"https://github.com/{repo_name}/pull/{number}"):
            raise ValueError("Review-without-merge requires its exact explicit PR target and disabled auto-merge")
        admission = self.config.development_pr_admission
        if admission is not None and (repo_name != DEVELOPMENT_REPOSITORY or not explicit_only or target_type != "pr" or number != admission.number or force or retry or resume or not self.config.AUTO_MERGE):
            raise ValueError("Development admission requires its exact explicit Outliner auto-merge PR")
        if retry and not (explicit_only and force):
            raise ValueError("retry requires explicit_only and force")
        if resume and (not explicit_only or retry):
            raise ValueError("resume requires explicit_only and cannot be combined with retry")
        # The scoped development route must identify an actual PR before
        # initializing admission bookkeeping or recording terminal absence.
        refusal = None if self.config.review_without_merge_pr_url or admission is not None else self._pending_work_refusal(repo_name)
        if refusal is not None:
            refused: Dict[str, Any] = {
                "repository": repo_name,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "issues_processed": [],
                "prs_processed": [],
                "errors": [refusal],
            }
            if explicit_only:
                refused.update(
                    target_number=number,
                    target_type=target_type if target_type in {"issue", "pr"} else None,
                    target_outcome=ExplicitTargetOutcome.FAILED.value,
                    target_actions=[],
                    target_reason=refusal,
                )
            return refused
        with active_repo_context(repo_name), development_pr_scope(admission):
            os.environ["REPO_NAME"] = repo_name
            self.config.repo_name = repo_name
            from .llm_backend_config import is_cloud_mode_enabled

            cloud_mode = cloud_mode and (is_cloud_mode_enabled(repo_name=repo_name))
            from datetime import datetime

            with ProgressStage("Processing single PR/IS"):
                # Check if current branch corresponds to a closed PR/Issue
                if not resume and not self.config.cloud_followup and not self.config.review_without_merge_pr_url and admission is None and not self._check_and_handle_closed_branch(repo_name):
                    # check_and_handle_closed_state will handle branch switching and exit
                    # This line should not be reached, but just in case
                    closed_result: Dict[str, Any] = {
                        "repository": repo_name,
                        "timestamp": datetime.now().isoformat(),
                        "issues_processed": [],
                        "prs_processed": [],
                        "errors": ["Exited due to closed item on current branch"],
                    }
                    if explicit_only:
                        closed_result.update(
                            target_number=number,
                            target_type=target_type if target_type in {"issue", "pr"} else None,
                            target_outcome=ExplicitTargetOutcome.FAILED.value,
                            target_actions=[],
                            target_reason="Exited due to closed item on current branch",
                        )
                    return closed_result

                logger.info(f"Processing single target: type={target_type}, number={number} for {repo_name}")
                result = ProcessResult(
                    repository=repo_name,
                    timestamp=datetime.now().isoformat(),
                    target_number=number if explicit_only else None,
                )

                def explicit_result() -> Dict[str, Any]:
                    return {
                        "repository": result.repository,
                        "timestamp": result.timestamp,
                        "issues_processed": result.issues_processed,
                        "prs_processed": result.prs_processed,
                        "errors": result.errors,
                        "target_number": result.target_number,
                        "target_type": result.target_type,
                        "target_outcome": result.target_outcome,
                        "target_actions": result.target_actions,
                        "target_reason": result.target_reason,
                        "repair_result": result.repair_result,
                        "final_gate": result.final_gate,
                    }

                try:
                    retry_request_id = f"implementation-retry-{uuid.uuid4().hex}" if retry else None
                    # Create a Candidate from the single item
                    candidate = self._create_candidate_from_single(repo_name, target_type, number, propagate_errors=True) if explicit_only else self._create_candidate_from_single(repo_name, target_type, number)
                    if not candidate:
                        if explicit_only:
                            result.target_outcome = ExplicitTargetOutcome.FAILED.value
                            result.target_reason = f"Could not resolve requested target #{number}"
                            result.errors.append(result.target_reason)
                        return explicit_result()

                    if retry and candidate.type != "issue" and not (candidate.type == "pr" and self.config.cloud_followup):
                        raise ValueError("--retry supports Issue targets only")

                    if explicit_only:
                        result.target_type = candidate.type if candidate.type in {"issue", "pr"} else None

                    followup = self.config.cloud_followup
                    if followup:
                        if not (retry and explicit_only and force and candidate.type in {"issue", "pr"}):
                            raise ValueError("Cloud follow-up requires an explicit Issue or PR CI retry")
                        if candidate.type == "issue":
                            followup.preflight(self._get_local_job_store(), self._get_implementation_slots(repo_name), self.github, repo_name, number)
                            retry_request_id = followup.request_id
                        elif self.config.AUTO_MERGE or followup.hosted_check is not None:
                            raise ValueError("Cloud PR CI follow-up requires no auto-merge or hosted check")
                        else:
                            retry_request_id = None

                    if self.config.review_without_merge_pr_url or admission is not None:
                        refusal = self._pending_work_refusal(repo_name)
                        if refusal is not None:
                            result.target_outcome = ExplicitTargetOutcome.FAILED.value
                            result.target_reason = refusal
                            result.errors.append(refusal)
                            return explicit_result()

                    if resume:
                        if candidate.type != "issue":
                            raise ValueError("--resume supports Issue targets only")
                        resumed = self._resume_explicit_issue(repo_name, number)
                        result.target_outcome = resumed.target_outcome.value if resumed.target_outcome else ExplicitTargetOutcome.FAILED.value
                        result.target_reason = resumed.target_reason or resumed.error
                        result.target_actions = list(resumed.actions)
                        if resumed.success:
                            result.issues_processed.append({"issue_data": candidate.data, "actions_taken": resumed.actions})
                        elif resumed.error:
                            result.errors.append(resumed.error)
                        return explicit_result()

                    # Use unified processing function
                    processing_args = (repo_name, candidate, self.config, cloud_mode)
                    if explicit_only and retry_request_id is not None:
                        processing_result = self._process_single_candidate_unified(
                            *processing_args,
                            explicit_only=True,
                            force=force,
                            origin="explicit-single-target",
                            retry=retry,
                            retry_request_id=retry_request_id,
                        )
                    elif explicit_only:
                        processing_result = self._process_single_candidate_unified(
                            *processing_args,
                            explicit_only=True,
                            force=force,
                            origin="explicit-single-target",
                            retry=retry,
                        )
                    else:
                        processing_result = self._process_single_candidate_unified(*processing_args, origin="explicit-single-target")

                    from .issue_dispatch import DispatchOutcome

                    if explicit_only and candidate.type == processing_result.type == "issue" and processing_result.number == number and processing_result.dispatch_result is not None and processing_result.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED:
                        self._complete_explicit_local_issue(repo_name, processing_result)
                    if explicit_only and candidate.type == processing_result.type == "pr" and processing_result.number == number and processing_result.repair_result is not None and processing_result.repair_result.local_handoff is not None:
                        self._complete_explicit_local_pr_repair(repo_name, processing_result)

                    if explicit_only:
                        result.target_actions = list(processing_result.actions)
                        result.target_reason = processing_result.target_reason or processing_result.error or (processing_result.actions[0] if processing_result.actions else None)
                        result.repair_result = processing_result.repair_result
                        result.final_gate = processing_result.final_gate
                        identity_matches = processing_result.number == number and processing_result.type == candidate.type
                        target_outcome = processing_result.target_outcome
                        if not identity_matches:
                            diagnostic = f"Explicit target identity mismatch: requested {candidate.type} #{number}, " f"processed {processing_result.type} #{processing_result.number}"
                            result.errors.append(diagnostic)
                            result.target_reason = diagnostic
                            result.target_outcome = ExplicitTargetOutcome.FAILED.value
                        elif target_outcome is None:
                            diagnostic = f"Explicit processing returned no authoritative outcome for {candidate.type} #{number}"
                            result.errors.append(diagnostic)
                            result.target_reason = diagnostic
                            result.target_outcome = ExplicitTargetOutcome.FAILED.value
                        elif target_outcome is ExplicitTargetOutcome.SUCCESS and processing_result.error:
                            diagnostic = f"Contradictory successful outcome for {candidate.type} #{number}: {processing_result.error}"
                            result.errors.append(diagnostic)
                            result.target_reason = diagnostic
                            result.target_outcome = ExplicitTargetOutcome.FAILED.value
                        else:
                            result.target_outcome = target_outcome.value

                    # Only add to processed list if there was no error and processing succeeded
                    if processing_result.error:
                        # Add error to errors list instead of processed list
                        error_msg = f"Error processing {candidate.type} #{candidate.data.get('number', 'N/A')}: {processing_result.error}"
                        result.errors.append(error_msg)
                        if candidate.type == "pr":
                            result.prs_processed.append(
                                {
                                    "pr_data": candidate.data,
                                    "actions_taken": processing_result.actions,
                                    "outcome": processing_result.outcome.value,
                                }
                            )
                    elif processing_result.success:
                        # Convert to the format expected by process_single
                        if candidate.type == "issue":
                            processed_item = {
                                "issue_data": candidate.data,
                                "actions_taken": processing_result.actions,
                            }
                            result.issues_processed.append(processed_item)
                        elif candidate.type == "pr":
                            processed_item = {
                                "pr_data": candidate.data,
                                "actions_taken": processing_result.actions,
                                "outcome": processing_result.outcome.value,
                            }
                            result.prs_processed.append(processed_item)

                    # After processing, check if the single PR/issue is now closed
                    try:
                        if admission is None and (result.issues_processed or result.prs_processed):
                            # Get the processed item
                            first_processed_item: Dict[str, Any]
                            item_number = None
                            item_type = None

                            if result.issues_processed:
                                first_processed_item = result.issues_processed[0]
                                issue_data: Dict[str, Any] = first_processed_item.get("issue_data", {})
                                item_number = issue_data.get("number")
                                item_type = "issue"
                            elif result.prs_processed:
                                first_processed_item = result.prs_processed[0]
                                pr_data: Dict[str, Any] = first_processed_item.get("pr_data", {})
                                item_number = pr_data.get("number")
                                item_type = "pr"

                            if item_number and item_type:
                                # Check the current state of the item
                                from .util.github_action import check_and_handle_closed_state

                                check_and_handle_closed_state(
                                    repo_name,
                                    item_type,
                                    item_number,
                                    self.config,
                                    self.github,
                                )
                    except Exception as e:
                        logger.warning(f"Failed to check/handle closed item state: {e}")

                except DevelopmentAdmissionRefused as deferred:
                    result.target_type = "pr"
                    result.target_outcome = ExplicitTargetOutcome.DEFERRED.value
                    result.target_reason = str(deferred)
                    result.target_actions = [str(deferred)]

                except GitHubRequestDeferred as deferred:
                    result.target_outcome = ExplicitTargetOutcome.DEFERRED.value if explicit_only else None
                    result.target_reason = str(deferred)
                    result.errors.append(str(deferred))
                    logger.warning("Single target #{} deferred: {}", number, deferred)

                except Exception as e:
                    msg = f"Error in process_single: {e}"
                    logger.error(msg)
                    result.errors.append(msg)
                    if explicit_only:
                        result.target_outcome = ExplicitTargetOutcome.FAILED.value
                        result.target_reason = msg

            # Convert dataclass to dict for backward compatibility with existing code
            output: Dict[str, Any] = {
                "repository": result.repository,
                "timestamp": result.timestamp,
                "issues_processed": result.issues_processed,
                "prs_processed": result.prs_processed,
                "errors": result.errors,
            }
            if explicit_only:
                output.update(
                    target_number=result.target_number,
                    target_type=result.target_type,
                    target_outcome=result.target_outcome or ExplicitTargetOutcome.FAILED.value,
                    target_actions=result.target_actions,
                    target_reason=result.target_reason,
                    repair_result=result.repair_result,
                    final_gate=result.final_gate,
                )
                if result.target_outcome is None:
                    diagnostic = f"Explicit processing produced no outcome for target #{number}"
                    output["errors"].append(diagnostic)
                    output["target_reason"] = diagnostic
            return output

    def create_feature_issues(self, repo_name: str) -> List[Dict[str, Any]]:
        """Analyze repository and create feature enhancement issues."""
        with active_repo_context(repo_name):
            os.environ["REPO_NAME"] = repo_name
            self.config.repo_name = repo_name
            return create_feature_issues(
                self.github,
                self.config,
                repo_name,
            )

    def fix_to_pass_tests(
        self,
        llm_backend_manager: Any,
        max_attempts: Optional[int] = None,
        message_backend_manager: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Run tests and, if failing, repeatedly request LLM fixes until tests pass."""
        if self.config.repo_name:
            os.environ["REPO_NAME"] = self.config.repo_name
        run_override = getattr(self, "_run_local_tests", None)
        apply_override = getattr(self, "_apply_workspace_test_fix", None)

        if callable(run_override) or callable(apply_override):
            original_run = fix_to_pass_tests_runner_module.run_local_tests
            original_apply = fix_to_pass_tests_runner_module.apply_workspace_test_fix
            try:
                if callable(run_override):
                    fix_to_pass_tests_runner_module.run_local_tests = run_override
                if callable(apply_override):
                    fix_to_pass_tests_runner_module.apply_workspace_test_fix = apply_override
                return fix_to_pass_tests(
                    self.config,
                    llm_backend_manager,
                    max_attempts,
                    message_backend_manager,
                )
            finally:
                fix_to_pass_tests_runner_module.run_local_tests = original_run
                fix_to_pass_tests_runner_module.apply_workspace_test_fix = original_apply

        return fix_to_pass_tests(
            self.config,
            llm_backend_manager,
            max_attempts,
            message_backend_manager,
        )

    def _get_llm_backend_info(self) -> Dict[str, Optional[str]]:
        """Get LLM backend, provider, and model information for telemetry."""

        info: Dict[str, Optional[str]] = {
            "backend": None,
            "provider": None,
            "model": None,
        }

        def _extract_from_manager(
            manager: Optional[Any],
        ) -> Optional[Dict[str, Optional[str]]]:
            if manager is None:
                return None

            getter = getattr(manager, "get_last_backend_provider_and_model", None)
            if callable(getter):
                try:
                    backend, provider, model = getter()
                    return {"backend": backend, "provider": provider, "model": model}
                except Exception:
                    pass

            getter = getattr(manager, "get_last_backend_and_model", None)
            if callable(getter):
                try:
                    backend, model = getter()
                    return {"backend": backend, "provider": None, "model": model}
                except Exception:
                    pass
            return None

        try:
            sources = (
                lambda: get_llm_backend_manager(),
                lambda: LLMBackendManager.get_llm_instance(),
                lambda: LLMBackendManager._instance,
            )

            for source in sources:
                try:
                    details = _extract_from_manager(source())
                except (RuntimeError, AttributeError):
                    continue
                if details:
                    info.update(details)
                    return info
        except Exception as e:
            logger.debug(f"Error getting LLM backend info: {e}")

        return info

    def _save_report(self, data: Dict[str, Any], filename: str, repo_name: Optional[str] = None) -> None:
        """Save report to file.

        Args:
            data: Report data to save
            filename: Base filename (without timestamp and extension)
            repo_name: Repository name (e.g., 'owner/repo'). If provided, saves to
                      ~/.auto-coder/{repository}/ instead of the default reports/ directory.
        """
        try:
            # If repository name is specified, use repository-specific directory
            if repo_name:
                reports_dir = self.config.get_reports_dir(repo_name)
            else:
                reports_dir = self.config.REPORTS_DIR

            # Create reports directory if it doesn't exist
            os.makedirs(reports_dir, exist_ok=True)

            filepath = os.path.join(
                reports_dir,
                f"{filename}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json",
            )
            # Secure file creation with 0o600 permissions
            fd = os.open(filepath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                # Ensure permissions are correct even if file existed
                os.chmod(filepath, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            log_action(f"Report saved to {filepath}")
        except Exception as e:
            logger.error(f"Error saving report {filename}: {e}")

    def _create_pr_analysis_prompt(
        self,
        repo_name: str,
        pr_data: Dict[str, Any],
        pr_diff: str = "",
    ) -> str:
        """Compatibility wrapper used in tests to expose the PR prompt builder."""
        return _engine_pr_prompt(repo_name, pr_data, pr_diff, self.config)

    def _get_pr_diff(self, repo_name: str, pr_number: int) -> str:
        """Get PR diff for analysis."""
        return _pr_get_diff(repo_name, pr_number, self.config)

    def _take_issue_actions(
        self,
        repo_name: str,
        issue_data: Dict[str, Any],
        backend_manager: Optional[Any] = None,
        retry_authority: Optional[ImplementationRetryRequest] = None,
    ) -> List[str]:
        """Take actions on an issue using direct LLM CLI analysis and implementation."""
        from .issue_processor import _take_issue_actions as _take_issue_actions_func

        return _take_issue_actions_func(
            repo_name,
            issue_data,
            self.config,
            self.github,
            backend_manager=backend_manager,
            implementation_slots=self._get_implementation_slots(repo_name),
            **({"retry_authority": retry_authority} if retry_authority is not None else {}),  # type: ignore[arg-type]
        )

    def _apply_issue_actions_directly(self, repo_name: str, issue_data: Dict[str, Any]) -> List[str]:
        """Ask LLM CLI to analyze an issue and take appropriate actions directly."""
        from .issue_processor import _apply_issue_actions_directly as _apply_issue_actions_directly_func

        return _apply_issue_actions_directly_func(
            repo_name,
            issue_data,
            self.config,
            self.github,
        )

    def _commit_changes(self, fix_suggestion: Dict[str, Any]) -> str:
        """Commit changes made by the automation."""
        try:
            # Use git_commit_with_retry for centralized commit logic
            commit_message = f"Auto-Coder: {fix_suggestion.get('summary', 'Fix applied')}"
            commit_result = git_commit_with_retry(commit_message)

            if commit_result.success:
                return f"Committed changes: {commit_message}"
            else:
                return f"Failed to commit changes: {commit_result.stderr}"
        except Exception as e:
            return f"Error committing changes: {e}"

    # Additional methods needed by tests
    def _resolve_pr_merge_conflicts(self, repo_name: str, pr_number: int) -> bool:
        """Resolve merge conflicts for a PR."""
        try:
            # Get PR details to determine the base branch
            # repo = self.github.get_repository(repo_name)
            # pr = repo.get_pull(pr_number)
            pr = self.github.get_pull_request(repo_name, pr_number)
            pr_data = self.github.get_pr_details(pr)
            base_branch = pr_data.get("base_branch", "main")

            # Clean up any existing conflicts
            self.cmd.run_command(["git", "reset", "--hard", "HEAD"])
            self.cmd.run_command(["git", "clean", "-fd"])
            self.cmd.run_command(["git", "merge", "--abort"])

            # Checkout the PR branch
            # Checkout the PR branch
            # Use direct git commands instead of gh pr checkout
            # Fetch the PR head to a local branch named pr-<number>
            fetch_ref = f"pull/{pr_number}/head:pr-{pr_number}"
            self.cmd.run_command(["git", "fetch", "origin", fetch_ref])
            self.cmd.run_command(["git", "checkout", f"pr-{pr_number}"])

            # If base branch is not main, fetch and merge it
            if base_branch != "main":
                self.cmd.run_command(["git", "fetch", "origin", base_branch])
                # Resolve base to a fully qualified remote ref to avoid ambiguity
                origin_ref = f"refs/remotes/origin/{base_branch}"
                base_check = self.cmd.run_command(["git", "rev-parse", "--verify", origin_ref])
                resolved_base = origin_ref if base_check.success else base_branch
                self.cmd.run_command(["git", "merge", resolved_base])

            # Push the resolved conflicts
            self.cmd.run_command(["git", "push"])

            return True
        except Exception as e:
            logger.error(f"Failed to resolve merge conflicts for PR #{pr_number}: {e}")
            return False

    def _update_with_base_branch(self, repo_name: str, pr_data: Dict[str, Any]) -> List[str]:
        """Update PR branch with latest changes from base branch."""
        import subprocess

        actions = []

        try:
            # Get the base branch from PR data, default to 'main'
            base_branch = pr_data.get("base_branch", "main")
            pr_number = pr_data.get("number", 999)

            # Fetch the latest changes from origin
            fetch_result = subprocess.run(["git", "fetch", "origin"], capture_output=True, text=True)
            if fetch_result.returncode != 0:
                return [f"Failed to fetch from origin: {fetch_result.stderr}"]

            # Check how many commits behind the base branch we are
            rev_list_result = subprocess.run(
                [
                    "git",
                    "rev-list",
                    "--count",
                    f"HEAD..refs/remotes/origin/{base_branch}",
                ],
                capture_output=True,
                text=True,
            )

            if rev_list_result.returncode == 0:
                commits_behind = int(rev_list_result.stdout.strip())
                if commits_behind > 0:
                    actions.append(f"{commits_behind} commits behind {base_branch}")

                    # Merge the base branch
                    merge_result = subprocess.run(
                        [
                            "git",
                            "merge",
                            f"refs/remotes/origin/{base_branch}",
                            "--no-edit",
                        ],
                        capture_output=True,
                        text=True,
                    )

                    if merge_result.returncode == 0:
                        actions.append(f"Successfully merged {base_branch} branch into PR #{pr_number}")

                        # Push the updated branch
                        push_result = subprocess.run(["git", "push"], capture_output=True, text=True)
                        if push_result.returncode == 0:
                            actions.append("Pushed updated branch")
                            actions.append(self.FLAG_SKIP_ANALYSIS)
                        else:
                            actions.append(f"Failed to push: {push_result.stderr}")
                    else:
                        actions.append(f"Failed to merge {base_branch}: {merge_result.stderr}")
                else:
                    actions.append(f"PR #{pr_number} is up to date with {base_branch} branch")
            else:
                actions.append(f"Could not determine commit status: {rev_list_result.stderr}")

        except Exception as e:
            actions.append(f"Error updating with base branch: {e}")

        return actions

    def _get_repository_context(self, repo_name: str) -> Dict[str, Any]:
        """Get repository context information."""
        try:
            repo = self.github.get_repository(repo_name)
            return {
                "name": repo.name,
                "description": repo.description or "",
                "language": repo.language or "",
                "stars": repo.stargazers_count,
                "forks": repo.forks_count,
            }
        except Exception as e:
            logger.error(f"Failed to get repository context for {repo_name}: {e}")
            # Return minimal fallback data
            return {
                "name": repo_name.split("/")[-1] if "/" in repo_name else repo_name,
                "description": "Unable to fetch description",
                "language": "Unknown",
                "stars": 0,
                "forks": 0,
            }

    def _format_feature_issue_body(self, suggestion: Dict[str, Any]) -> str:
        from .issue_processor import _format_feature_issue_body

        return _format_feature_issue_body(suggestion)

    def _should_auto_merge_pr(self, analysis: Dict[str, Any], pr_data: Dict[str, Any]) -> bool:
        """Determine if PR should be auto-merged."""
        return analysis.get("risk_level") == "low" and not pr_data.get("draft", False)

    def _run_pr_tests(self, repo_name: str, pr_data: Dict[str, Any]) -> Dict[str, Any]:
        """Run tests for PR."""
        test_script_path = self.config.TEST_SCRIPT_PATH

        if not os.path.exists(test_script_path):
            return {
                "success": False,
                "errors": f"Test script not found: {test_script_path}",
                "return_code": -1,
            }

        try:
            target_container = get_target_container(self.config)
            if target_container:
                logger.info(f"Running PR tests via target container: {target_container}")
                cmd_list = ["docker", "exec", target_container, "bash", test_script_path]
            else:
                logger.info(f"Running PR tests via script: {test_script_path}")
                cmd_list = ["bash", test_script_path]

            result = self.cmd.run_command(
                cmd_list,
                timeout=self.cmd.DEFAULT_TIMEOUTS["test"],
            )

            if result.success:
                return {"success": True, "output": result.stdout}
            else:
                return {
                    "success": False,
                    "output": result.stdout,
                    "errors": result.stderr,
                    "return_code": result.returncode,
                }
        except Exception as e:
            return {
                "success": False,
                "errors": f"Failed to execute tests: {e}",
                "return_code": -1,
            }

    def _extract_important_errors(self, test_result: Union[TestResult, Dict[str, Any]]) -> str:
        """Extract important errors using the structured TestResult flow when available.

        Falls back to the legacy regex-based extraction when conversion fails.
        """
        try:
            # Prefer structured extractor from fix_to_pass_tests_runner
            if isinstance(test_result, TestResult):
                return cast(
                    str,
                    extract_important_errors(test_result),
                )
            # Convert legacy dict payloads to TestResult for better extraction
            tr = fix_to_pass_tests_runner_module._to_test_result(test_result)
            return cast(str, extract_important_errors(tr))
        except Exception:
            # Legacy fallback: minimal regex-based extraction from dict payloads
            import re

            important_lines: List[str] = []
            output = ""
            errors_field = ""
            try:
                if isinstance(test_result, dict):
                    output = str(test_result.get("output", ""))
                    errors_field = str(test_result.get("errors", ""))
            except Exception:
                pass

            if output:
                error_patterns = [
                    r"ERROR:.*",
                    r"FAILED:.*",
                    r"Failures?:.*",
                    r"Error.*",
                    r"Exception.*",
                    r"Traceback.*",
                ]
                for line in output.split("\n"):
                    line = line.strip()
                    if any(re.search(pattern, line, re.IGNORECASE) for pattern in error_patterns):
                        if line and line not in important_lines:
                            important_lines.append(line)

            if errors_field and errors_field not in important_lines:
                important_lines.append(errors_field)

            return "\n".join(important_lines)

    def _apply_github_actions_fix(
        self,
        repo_name: str,
        pr_data: Dict[str, Any],
        test_result: TestResult,
        github_logs: Optional[str] = None,
    ) -> List[str]:
        """Apply GitHub Actions fix using structured TestResult context.

        - Accepts TestResult to enable richer, framework-aware error extraction
        - Passes structured metadata to the LLM prompt for targeted fixes
        """
        actions: List[str] = []

        try:
            # Derive a concise error summary using the structured extractor
            error_summary = cast(
                str,
                fix_to_pass_tests_runner_module.extract_important_errors(test_result),
            )
            if not github_logs:
                github_logs = error_summary

            # Prepare enhanced prompt with structured context
            linked_issues_context = get_linked_issues_context(self.github, repo_name, pr_data.get("body", ""), pr_data)

            prompt = render_prompt(
                "pr.github_actions_fix_direct",
                linked_issues_context=linked_issues_context,
                data={
                    "repo_name": repo_name,
                    "pr_title": pr_data.get("title", "N/A"),
                    "pr_body": pr_data.get("body", "N/A"),
                    "pr_number": pr_data.get("number", "N/A"),
                    "github_logs": (github_logs or ""),
                    # Structured enhancements
                    "structured_errors": test_result.extraction_context or {},
                    "framework_type": test_result.framework_type or "unknown",
                },
            )

            llm_response = run_llm_prompt(prompt)
            preview = (llm_response or "").strip()[:256]
            actions.append(f"Applied GitHub Actions fix{': ' + preview + '...' if preview else ''}")

            # Commit the changes using the centralized commit logic
            commit_result = git_commit_with_retry(f"Auto-Coder: Fix GitHub Actions issues for PR #{pr_data.get('number', 'N/A')}")
            if commit_result.success:
                actions.append("Committed changes")

                # Push the changes
                push_result = git_push()
                if push_result.success:
                    actions.append("Pushed changes")
                else:
                    actions.append(f"Failed to push: {push_result.stderr}")
            else:
                actions.append(f"Failed to commit: {commit_result.stderr}")

        except Exception as e:
            actions.append(f"Error applying GitHub Actions fix: {e}")

        return actions

    def _format_direct_fix_comment(self, pr_data: Dict[str, Any], github_logs: str, fix_actions: List[str]) -> str:
        """Format direct fix comment."""
        return f"Auto-Coder Applied GitHub Actions Fixes\n\n**PR:** #{pr_data['number']} - {pr_data['title']}\n\nError: {github_logs}\n\nFixes applied: {', '.join(fix_actions)}"

    def parse_commit_history_with_actions(self, repo_name: str, search_depth: int = 10) -> List[Dict[str, Any]]:
        """Parse git commit history and identify commits that triggered GitHub Actions.

        Args:
            repo_name: Repository name in format 'owner/repo'
            search_depth: Number of recent commits to check (default: 10)

        Returns:
            List of commits that have GitHub Actions runs with status information.
            Each dict contains: commit_hash, message, actions_status, actions_url
        """
        import subprocess

        try:
            # Use git log --oneline to retrieve recent commit history
            result = subprocess.run(
                ["git", "log", "--oneline", f"-{search_depth}"],
                capture_output=True,
                text=True,
                timeout=30,
            )

            if result.returncode != 0:
                logger.error(f"Failed to get git log: {result.stderr}")
                return []

            commits_with_actions = []

            # Parse the output to extract commit hashes and messages
            lines = result.stdout.strip().split("\n")

            for line in lines:
                if not line.strip():
                    continue

                # Parse commit hash and message (format: "hash message")
                # Strip leading/trailing whitespace from line first
                line = line.strip()
                parts = line.split(" ", 1)
                if len(parts) < 2:
                    continue

                commit_hash = parts[0]
                commit_message = parts[1]

                # Skip lines with empty commit hash (e.g., malformed lines)
                if not commit_hash:
                    continue

                # Check if this commit has associated GitHub Actions runs
                try:
                    # Use GhApi to list workflow runs for this commit
                    if callable(getattr(type(self.github), "api_for", None)):
                        api = self.github.api_for(repo_name, required_permissions={"actions": "read"})
                    else:
                        api = get_ghapi_client(self.github.token)
                    owner, repo = repo_name.split("/")

                    runs_resp = api.actions.list_workflow_runs_for_repo(owner, repo, head_sha=commit_hash, per_page=1)
                    runs = runs_resp.get("workflow_runs", [])

                    if not runs:
                        logger.debug(f"Commit {commit_hash[:8]}: No GitHub Actions runs found")
                        continue

                    # Check if there are any runs (success or failure)
                    actions_status = None
                    actions_url = ""

                    for run in runs:
                        status = (run.get("conclusion") or run.get("status") or "").lower()
                        # Only include relevant statuses
                        if status in [
                            "success",
                            "completed",
                            "failure",
                            "failed",
                            "cancelled",
                            "pass",
                            "timed_out",
                        ]:
                            actions_status = status
                            actions_url = run.get("html_url", "")
                            break

                    # Only add commits that have completed Action runs
                    if actions_status:
                        commits_with_actions.append(
                            {
                                "commit_hash": commit_hash,
                                "message": commit_message,
                                "actions_status": actions_status,
                                "actions_url": actions_url,
                            }
                        )
                        logger.info(f"Commit {commit_hash[:8]}: Found Actions run with status '{actions_status}'")

                except Exception as e:
                    logger.warning(f"Error checking Actions for commit {commit_hash[:8]}: {e}")
                    continue

            logger.info(f"Found {len(commits_with_actions)} commits with GitHub Actions")
            return commits_with_actions

        except Exception as e:
            logger.error(f"Error parsing commit history: {e}")
            return []

    def _create_candidate_from_single(self, repo_name: str, target_type: str, number: int, propagate_errors: bool = False, cancel_initial_refusal: bool = False) -> Optional[Candidate]:
        """Create a Candidate from a single issue or PR.

        Args:
            repo_name: Repository name
            target_type: Type of target ('issue' or 'pr')
            number: Issue or PR number
            cancel_initial_refusal: Allow this initial Issue GET to use a
                completed local refusal received during admission waiting.
        Returns:
            Candidate or None if failed
        """
        from .issue_context import extract_linked_issues_from_pr_body

        try:
            # Handle 'auto' type
            if target_type == "auto" and propagate_errors:
                target_type = self.github.get_item_type_strict(repo_name, number)
            if target_type == "auto":
                # Prefer PR to avoid mislabeling PR issues.
                # get_pull_request() returns an empty result instead of raising when the
                # number belongs to an issue, so the number has to be verified.
                target_type = "issue"
                try:
                    pr = self.github.get_pull_request(repo_name, number)
                    pr_data = self.github.get_pr_details(pr) if pr else None
                    if pr_data and pr_data.get("number"):
                        target_type = "pr"
                except Exception:
                    pass

            if target_type == "pr":
                # Get PR data
                ready_target = None
                # repo = self.github.get_repository(repo_name)
                # pr = repo.get_pull(number)
                if propagate_errors:
                    try:
                        # Invalidation completion needs a cache-bypassing API
                        # result that distinguishes authoritative 404 from a
                        # transport failure. get_pull_request() intentionally
                        # flattens both to None for legacy polling callers.
                        pr, ready_target = _strict_pr_observation(self, repo_name, number)
                    except httpx.HTTPStatusError as error:
                        if error.response.status_code == 404:
                            if self.config.development_pr_admission is not None:
                                raise DevelopmentAdmissionRefused("Admitted development PR is absent or unavailable") from error
                            if self.config.review_without_merge_pr_url:
                                raise ValueError(f"Requested PR #{number} in {repo_name} is absent or unavailable (authenticated PR lookup returned HTTP 404)") from error
                            logger.info(f"PR #{number} no longer exists in {repo_name}")
                            self.open_target_observations.observe(OpenTarget("pr", number), "absent")
                            # This strict 404 is authoritative terminal evidence.
                            # Commit retirement before returning absence to the
                            # durable worker, which may then complete generation.
                            self.invalidations.retire_ci_watches(repo_name, number)
                            # Issue #2148 REQ-001/AS-006: an explicit single-target
                            # (--only/--force) or otherwise-authoritative closure
                            # observation of a PR must make its old owner eligible
                            # for reclamation without starting a new execution.
                            self._schedule_pr_owner_reclamation(repo_name, {"number": number})
                            return None
                        raise
                else:
                    pr = self.github.get_pull_request(repo_name, number)
                if self.config.development_pr_admission is not None:
                    self.config.development_pr_admission.require(repo_name, number, pr)
                pr_data = self.github.get_pr_details(pr) if pr else None
                if self.config.development_pr_admission is not None:
                    # Keep strict REST scope fields (notably html_url/merged)
                    # that the ordinary display-oriented serializer omits.
                    pr_data = {**(pr or {}), **(pr_data or {})}
                    self.config.development_pr_admission.require(repo_name, number, pr_data)
                if pr is None or not pr_data or not pr_data.get("number"):
                    logger.error(f"PR #{number} not found in {repo_name}")
                    return None
                approval_wait_key = None
                refreshed_merge = None
                if propagate_errors:
                    state = str(pr_data.get("state") or "")
                    self.open_target_observations.observe(OpenTarget("pr", number, str(pr_data.get("title") or ""), str(pr_data.get("created_at") or "")), state)
                    if pr_data.get("state") == "closed" and pr.get("merged") is True:
                        approval_wait_key = self._approval_wait_key(repo_name, number, pr)
                    already_pending = self.invalidations.observe_product_refresh(repo_name, number, approval_wait_key)
                    if approval_wait_key and not already_pending:
                        from .specification_product_merge import MISSING_APPROVAL_REASON

                        _record_pr_stage_result(number, "pr.merge-delivery", f"pr#{number} merge delivery", Outcome.DEFERRED, {"status": "pending", "reason": MISSING_APPROVAL_REASON})
                    elif not approval_wait_key and pr_data.get("state") == "closed":
                        if pr.get("merged") is True:
                            refreshed_merge = self._reconcile_closed_product_merge_outcome(repo_name, number, pr)
                            settled = refreshed_merge.permitted_to_finalize
                        else:
                            settled = self._reconcile_closed_product_merge(repo_name, number)
                        if settled:
                            self.invalidations.retire_ci_watches(repo_name, number)
                            self._schedule_pr_owner_reclamation(repo_name, pr_data)
                    elif pr_data.get("state") == "open":
                        self.invalidations.restore_ci_watches_for_open_lifecycle(
                            repo_name,
                            number,
                            str(pr_data.get("head", {}).get("sha") or ""),
                        )
                if not propagate_errors and pr_data.get("state") == "closed":
                    self._reconcile_closed_product_merge(repo_name, number)
                if not self._is_pr_author_allowed(pr_data):
                    logger.info(f"Skipping PR #{number} - author not in PR allowlist")
                    return None
                branch_name = pr_data.get("head_branch")
                pr_body = pr_data.get("body", "")
                related_issues = []
                if pr_body:
                    related_issues = extract_linked_issues_from_pr_body(pr_body)

                return _ObservedPRCandidate(
                    observation=(repo_name, number, pr) if propagate_errors else None,
                    type="pr",
                    data=pr_data,
                    priority=0,  # Single processing doesn't need priority
                    branch_name=branch_name,
                    related_issues=related_issues,
                    approval_wait_key=approval_wait_key,
                    refreshed_merge=refreshed_merge,
                    ready_target=ready_target,
                )
            elif target_type == "issue":
                if propagate_errors:
                    try:
                        # This one strict snapshot is both the type authority and
                        # the candidate source. A second, failure-flattening read
                        # could otherwise turn a transport outage into absence.
                        cancellation = cancel_github_reads_when(lambda context: is_issue_resource_read(context, repo_name, number) and self._cached_issue_refusal(repo_name, number, self.config) is not None) if cancel_initial_refusal else nullcontext()
                        # End the cancellation scope before closure cleanup,
                        # which can itself need authoritative reads and effects.
                        with cancellation:
                            issue = self.github.get_issue_dispatch_snapshot_strict(repo_name, number)
                    except httpx.HTTPStatusError as error:
                        if error.response.status_code == 404:
                            logger.info(f"Issue #{number} no longer exists in {repo_name}")
                            self.open_target_observations.observe(OpenTarget("issue", number), "absent")
                            return None
                        raise
                    if "pull_request" in issue:
                        logger.error(f"Refusing Issue candidate for {repo_name}#{number}: GitHub identifies the target as pr")
                        return None
                else:
                    authoritative_type = self._get_authoritative_item_type(repo_name, number)
                    if authoritative_type != "issue":
                        logger.error(f"Refusing Issue candidate for {repo_name}#{number}: GitHub identifies the target as {authoritative_type}")
                        return None

                    # Get issue data
                    # repo = self.github.get_repository(repo_name)
                    # issue = repo.get_issue(number)
                    issue = self.github.get_issue(repo_name, number)
                issue_data = self.github.get_issue_details(issue)
                if not issue_data or not issue_data.get("number"):
                    return None
                if propagate_errors:
                    self.open_target_observations.observe(OpenTarget("issue", number, str(issue_data.get("title") or ""), str(issue_data.get("created_at") or "")), str(issue_data.get("state") or ""))
                if propagate_errors and issue_data.get("state") == "closed":
                    # This data came from the matching strict snapshot above.
                    # Commit closure effects before allowlist/admission filters
                    # can turn the candidate into an early successful absence.
                    self._revoke_closed_issue_eligibility(repo_name, number)
                if not self._is_issue_author_allowed(issue_data):
                    logger.info(f"Skipping issue #{number} - author not in issue allowlist")
                    return None

                return Candidate(
                    type="issue",
                    data=issue_data,
                    priority=0,  # Single processing doesn't need priority
                    issue_number=number,
                )
        except (GitHubRequestDeferred, GitHubReadCancelled):
            # Preserve unsent cancellation and deferral control flow so the
            # worker can finish a refusal or retain its durable schedule.
            raise
        except Exception as e:
            logger.error(f"Failed to create candidate for {target_type} #{number}: {e}")
            if self.config.development_pr_admission is not None:
                raise DevelopmentAdmissionRefused("Development PR admission changed or scope is unavailable") from e
            if propagate_errors:
                raise
            return None

        return None

    # Constants
    FLAG_SKIP_ANALYSIS = "[SKIP_LLM_ANALYSIS]"


def build_pr_local_job_adapters(github: Any, config: AutomationConfig, store: LocalJobStore, repository_path: Path | None = None) -> dict[LocalJobKind, Any]:
    """Compose every production durable PR execution adapter."""
    from .pr_local_job_runtime import build_pr_local_job_adapters as compose_adapters

    return compose_adapters(github, config, store, repository_path=repository_path)
