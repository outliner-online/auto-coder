"""
PR processing functionality for Auto-Coder automation engine.
"""

import asyncio
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from string import Template
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple, TypedDict, cast

from auto_coder.backend_manager import BackendManager, get_llm_backend_manager, run_llm_prompt
from auto_coder.cli_helpers import create_high_score_backend_manager
from auto_coder.cloud_manager import CloudManager, claude_session_alias
from auto_coder.github_ci_observer import ci_observation_merge_authority, ci_read_phase, end_ci_read_phase
from auto_coder.util.gh_cache import GitHubClient, PullRequestRoutingMetadata, ReviewThread, ReviewThreadComment, get_ghapi_client
from auto_coder.util.github_action import DetailedChecksResult, GitHubActionsStatusResult, _check_github_actions_status, _get_github_actions_logs, check_github_actions_and_exit_if_in_progress, ci_watch_fingerprint, get_detailed_checks_from_history, is_ci_observation_recovered, settled_ci_dispatch

from .accepted_finding_bridge import AMBIGUOUS, ASSOCIATED, BINDING_CURRENT, AcceptedFindingBridge, AcceptedFindingProjection, AcceptedFindingRecord, OrdinaryDisposition, ProjectionTarget, source_identity_for
from .adversarial_validation_attempts import AdversarialValidationAttempt, AdversarialValidationAttemptRepository, ClosureRecovery, ClosureReviewTarget
from .adversarial_validation_scheduler import AdversarialValidationScheduler
from .adversarial_validator import (
    AdversarialValidationContext,
    AdversarialValidationResult,
    NativeRecoveryContinuation,
    accepted_finding_dispositions,
    adversarial_validation_codex_feedback_marker,
    adversarial_validation_comment_marker,
    build_adversarial_validation_context,
    count_adversarial_validation_comments,
    default_accepted_finding_bridge,
    format_adversarial_finding_comment,
    format_adversarial_review_summary,
    format_adversarial_validation_comment,
    format_test_oracle_gap_comment,
    native_recovery_context_matches,
    observed_roots_from_claimed_threads,
    project_accepted_findings,
    run_adversarial_validation,
    validation_input_identity,
    validation_snapshot_is_current,
)
from .attempt_manager import build_pr_attempt_trigger, get_current_attempt, increment_attempt
from .automation_config import AutomationConfig, EmptyPRResult, ExplicitTargetOutcome, ProcessedPRResult, PRProcessingOutcome
from .base_update_execution import BaseUpdateConflictExecutionService, BaseUpdateExecutionRequest
from .bounded_repair_bundle import (
    BundleDataAbsentError,
    build_repair_handoff_bundle,
    render_bounded_repair_payload,
    validate_repair_handoff_bundle,
)
from .branch_manager import BranchManager
from .canonical_pr_blocker_ledger import BlockerDisposition, BlockerLedgerSnapshot, CanonicalPRBlockerLedger
from .checkout_lock import checkout_lock, serialize_checkout, worktree_registry_lock
from .ci_ready import ci_ready_enabled
from .ci_ready_evaluation import observe_readiness
from .ci_ready_store import CIReadyStore
from .ci_repair_authority import current_ci_failure_authority
from .ci_repair_feedback import build_ci_repair_feedback
from .ci_repair_verification import FocusedVerification, dedupe_targets, follow_up_budget_exhausted, verify_targets
from .claude_followup_waits import ClaudeFollowupHoldActive, get_claude_followup_wait_store, wait_from_error
from .codex_cloud_task import canonical_codex_cloud_task_url, extract_codex_cloud_task_id, is_valid_codex_cloud_task_id
from .codex_pr_attribution import AttributionDisposition, AttributionResult, CodexPrAttributionRepository, resolve_codex_pr_origin, task_ids_from_text
from .conflict_resolver import ConflictPublicationDisposition, _get_merge_conflict_info, resolve_merge_conflicts_with_llm, resolve_pr_merge_conflicts
from .controller_identity_history import ControllerAttribution, ControllerAuthorSet, ControllerIdentityHistoryError, assert_active_controller_authority, controller_author_set_for_client, controller_authority_scope
from .deferred_pr_validation import DeferredPRValidation, DeferredPRValidationStateError, DeferredPRValidationStore, deferred_validation_policy_identity
from .development_pr_admission import DevelopmentAdmissionRefused, admitted_pr_read, development_merge_observation, require_admitted_pr_read
from .dispatch_claim_store import DispatchIdentity, DispatchOutcome, get_dispatch_claim_store
from .editable_review import ReviewChangesProduced, ReviewWorkspaceSnapshot, assert_review_workspace_unchanged, bind_editable_review, capture_review_workspace, published_review_correction_for_head, resume_pending_review_publication
from .effective_decision_application import (
    HANDOFF_DISPATCHED,
    HANDOFF_PENDING,
    HANDOFF_WAITING,
    PUBLICATION_CONFIRMED,
    PUBLICATION_PENDING,
    WAIT_ALLOWANCE_EXHAUSTED,
    WAIT_ASSOCIATION_EVIDENCE,
    WAIT_INDETERMINATE,
    WAIT_ROUTE_UNAVAILABLE,
    AcceptanceFence,
    ApprovalAuthority,
    DecisionApplication,
    DecisionRetentionError,
    EffectiveDecisionStore,
    OrdinaryCorrectionEvidence,
    RetainedDecision,
    ReviewDisposition,
    build_retained_record,
    classify_repair_handoff,
    closure_attempt_key,
    closure_projection_readable,
    closure_ready,
    derive_application,
    evidence_revision,
    outstanding_records,
    raw_ordinary_clear,
    retain_ordinary_correction,
    saved_pass_is_clearance,
    settle_accepted_gaps,
)
from .effective_review_decision import EffectiveNextAction
from .entity_invalidation import PROCESSING_FAILURE_BACKOFF_SECONDS, DurableInvalidationQueue
from .exceptions import AutoCoderRetryableBackendError, ClaudeFollowupUsageLimitError, DeliveryCertainty
from .execution_trace import EventKind, Outcome, get_trace_collector
from .external_review_feedback import retain_external_review_feedback
from .fix_to_pass_tests_runner import run_local_tests
from .git_branch import branch_context, git_checkout_branch, git_commit_with_retry
from .git_commit import commit_and_push_changes, git_push, save_commit_failure_history
from .git_info import get_commit_log
from .github_app_reviewer import ExactReviewComment, GitHubAppReviewer, ReviewerAppIdentity, load_reviewer_app_config, publish_adversarial_review, recover_pending_adversarial_publications, resolve_reviewer_app_identity, resolve_reviewer_mutation_credential, strip_review_attachment_note
from .github_pending_work import PendingReason, WorkIdentity, get_pending_work_store
from .github_request_governor import GitHubRequestDeferred
from .implementation_slots import ImplementationOwner, ImplementationSlotRepository
from .invocation_admission import bind_ci_repair_designation, bind_invocation_target, bind_pr_review_designation
from .issue_context import IssueOracleResolution, extract_linked_issues_from_pr_body, get_linked_issues_context, managed_review_context, resolve_issue_oracles, validate_issue_references
from .issue_stage_routing import IMPLEMENTATION_STAGE, ImplementationRetryRequest, IssueStageRoutingStore
from .label_manager import LabelManager, LabelOperationError, filter_legacy_auto_coder_label
from .llm_backend_config import get_pr_review_allowlist_from_config, get_review_adjudicator_allowlist_from_config
from .local_ci_repair_execution import CorrectionPorts, LocalCIRepairPorts, LocalCIRepairRequest, LocalCIRepairResult, execute_correction, execute_local_ci_repair
from .local_job_handoff import LocalJobKind, LocalJobRecord, LocalJobState, LocalJobStore, LocalJobStoreUnavailable
from .local_review_repair import LocalReviewRepairOutcome, LocalReviewRepairRequest
from .logger_config import get_gh_logger, get_logger
from .native_test_preparation import prepare_native_recovery
from .native_test_recovery import NativeRecoveryIdentity, NativeRecoveryPublication, NativeRecoveryRecord
from .ordinary_closure_evidence import ApplicationStatus, ClosureEvidenceRecord, EvidenceState, ObservedTarget, clean_ordinary_pass, restore_ordinary_result
from .ordinary_correction_references import build_correction_reference_context
from .ordinary_repair_provenance import OrdinaryRepairRequest, capture_ordinary_request
from .pr_automation_guard import PENDING_LABEL_REASON, PRAutomationRefused
from .pr_blocker_closure import _BLOCKER_ID_RE, _GAP_ID_RE
from .pr_processing_evidence import FinalGateEvidence
from .pr_progress_policy import CIEvidenceState, ProgressPhase, ProgressRoute, PRProgressInputs, PRProgressScope, select_pr_progress
from .pr_repair import ExistingPrRepairTarget, build_existing_pr_repair_prompt
from .pr_repair import controller_feedback_client as _controller_feedback_client
from .pr_repair import resolve_existing_pr_repair_target
from .pr_repair_dispatch import (
    PRRepairRequest,
    PRRepairResult,
    RepairDisposition,
    RepairFactState,
    RepairKind,
    RepairOrigin,
    dispatch_pr_repair,
)
from .pr_repair_guard import (
    PrRepairExhaustionInfo,
    check_pr_repair_exhaustion,
    publish_exhaustion_comment_deduped,
)
from .pr_review_cycle import PHASE_ORDINARY_CLOSURE, PHASE_STRONG_PENDING, VERDICT_FINDINGS, VERDICT_PASS, ClaimContendedError, ContractSnapshot, Finding
from .pr_review_cycle import FindingDisposition as DurableFindingDisposition
from .pr_review_cycle import NotApplicableError, PendingStrongResult, RoundProvenance, StaleTransitionError, StrongAuditRound, StrongPolicyIdentity
from .pr_review_effects import CONFIRMED, REJECTED, UNCERTAIN, AcceptedReviewPayload, EffectAttempt, EffectOperation, ReviewEffectExecutor, ReviewEffectRepository
from .pr_review_execution import ReviewExecutionInput, ReviewMode, execute_review
from .pr_review_resumption import (
    RetainedClosureResumption,
    SavedReviewAssessment,
    SavedReviewReplayResult,
    SavedReviewRequest,
    SavedReviewResumptionService,
)
from .progress_decorators import progress_stage
from .progress_footer import ProgressStage, newline_progress
from .prompt_loader import get_prompt_template, render_prompt
from .review_adjudication import AdjudicationStatus
from .review_adjudication_github import ADJUDICATION_DB_ENV, DEFAULT_ADJUDICATION_DB_PATH, AdjudicationContextStore, AdjudicationSnapshot, ReviewAdjudicationService, reconcile_pair_thread, reconcile_thread
from .review_adjudication_orchestrator import (
    ADJUDICATION_EFFECTS_DB_ENV,
    DEFAULT_ADJUDICATION_EFFECTS_DB_PATH,
    AdjudicationEffectStore,
    format_overrule_explanation,
    plan_adjudication_effects,
)
from .review_capture.pr_adversarial_audit import (
    PrAdversarialReviewTarget,
    begin_executed_review,
    compute_policy_identity,
    find_reusable_source_review_id,
    finish_executed_review,
    linked_issue_membership,
    record_bypassed,
    record_effect,
    record_reused,
)
from .review_feedback_marker import is_adjudication_feedback, reply_claims_review_addressed, reply_requests_review_correction
from .review_thread_closure_receipt import CLOSURE_RECEIPT_PREFIX, ClosureReceipt, closure_receipt_lock, observe_closure_receipt, put_receipt
from .review_thread_validation import (
    ClaimedReviewThread,
    StaleReviewThreadRegistry,
    StaleReviewThreadRegistryError,
    StaleReviewThreadResolutionError,
    change_provenance_reply_fingerprint,
    classify_review_threads,
    is_change_provenance_thread,
    render_claimed_review_threads_section,
    reopen_review_threads_after_publication_failure,
    resolve_addressed_review_threads,
    retry_pending_stale_review_thread_rollbacks,
    substantive_discussion_digest,
)
from .reviewer_followup import ReviewerFollowup
from .reviewer_session_registry import ReviewerSessionRegistry, TestOracleGap
from .runtime_locks import LockAcquisitionTimeout, ensure_lock_directory, file_lock, lock_path
from .security_utils import redact_string
from .shutdown_context import new_work_allowed
from .speculative_jules_lifecycle import ArtifactClassification, LifecycleDecision, get_speculative_jules_lifecycle
from .test_log_utils import extract_all_failed_tests, extract_first_failed_test, extract_important_errors
from .test_result import TestResult
from .trace_logger import get_trace_logger
from .two_tier_pr_gate import TwoTierPrGate
from .util.github_action import _create_github_action_log_summary
from .util.github_request_outcome import DeliveryCertainty as GitHubDeliveryCertainty
from .util.github_request_outcome import GitHubApiOutcome, GitHubRequestError, RequestProvenance
from .utils import _COMMAND_EXECUTION_CWD, CommandExecutor, CommandResult, bind_command_execution_cwd, get_pr_author_login, is_same_github_login, log_action, reset_command_execution_cwd
from .validation_runners import effective_validation_runner_profiles, validation_runner_configuration_digest, verification_metadata_from_exception
from .verification_reporting import verification_trace_facts
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrBindingRepository
from .worktree_utils import WorkspaceHandoffError

if TYPE_CHECKING:
    from .ordinary_pair_admission import OrdinaryPreparedClaim

logger = get_logger(__name__)
cmd = CommandExecutor()


@dataclass(frozen=True)
class DraftPRRepairAuthority:
    repository: str = ""
    pr_number: int = 0
    head_ref: str = ""
    head_sha: str = ""
    issue_numbers: tuple[int, ...] = ()
    provider: str = ""
    task_id: str = ""
    attribution_token: str = ""


@dataclass
class DraftPRAdmissionEvidence:
    prepared: bool = False
    blocker: Optional[str] = None
    authority: Optional[DraftPRRepairAuthority] = None


_draft_pr_repair_authority: ContextVar[Optional[DraftPRRepairAuthority]] = ContextVar("draft_pr_repair_authority", default=None)


@contextmanager
def draft_pr_repair_authority_scope(authority: Optional[DraftPRRepairAuthority]):
    token = _draft_pr_repair_authority.set(authority)
    try:
        yield
    finally:
        _draft_pr_repair_authority.reset(token)


@dataclass(frozen=True)
class LocalPRRepairContext:
    store: LocalJobStore
    implementation_execution_id: str
    # Explicit ``--only --force`` PR processing: a repair whose exact evidence
    # already settled (e.g. CANNOT_FIX) may be admitted as a new attempt.
    forced_retry: bool = False


_local_pr_repair_context: ContextVar[Optional[LocalPRRepairContext]] = ContextVar("local_pr_repair_context", default=None)


@contextmanager
def local_pr_repair_context(context: Optional[LocalPRRepairContext]):
    token = _local_pr_repair_context.set(context)
    try:
        yield
    finally:
        _local_pr_repair_context.reset(token)


_local_pr_repair_scope = local_pr_repair_context


def _has_dependabot_repair_participation(repo_name: str, pr_data: Dict[str, Any], store: Optional[LocalJobStore] = None) -> bool:
    """Read the durable route fact for an actual Dependabot PR."""
    if not _is_feature_slotless_dependabot_pr(pr_data):
        return False
    context = _local_pr_repair_context.get()
    if store is None:
        if context is None:
            return False
        store = context.store
    number = pr_data.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        raise LocalJobStoreUnavailable("Dependabot repair participation target is malformed")
    return store.get_dependabot_repair_participation_strict(repo_name, number) is not None


# Pending-work stage for a PR evaluation interrupted by a GitHub operational
# failure (local admission deferral, throttle, authentication, or forbidden
# response). Registered with the process-wide PendingWorkScheduler so a
# deferred obligation is actually consumed instead of being retained forever.
PR_PROCESSING_STAGE = "pr-processing"
PR_PROCESSING_REFRESH_EFFECT = "authoritative-refresh"


def _record_pr_stage(
    pr_number: int,
    stage_id: str,
    label: str,
    outcome: Outcome,
    facts: Optional[Dict[str, Any]] = None,
    kind: EventKind = EventKind.STAGE_RESULT,
) -> None:
    """Record a PR-processing stage event using the ambient execution scope.

    The scope is bound by ``AutomationEngine`` before this module's boundary
    functions run (REQ-002 of Issue #1944); when none is bound, ``TraceCollector``
    retains the event as legacy/unscoped rather than inventing one. A
    diagnostic-recorder failure is caught here and never propagates into the
    PR admission/CI/review/merge/repair decision it is describing (REQ-008).
    """
    try:
        merged_facts = {"pr_number": pr_number, **(facts or {})}
        get_trace_collector().record_event(
            kind,
            stage_id=stage_id,
            origin=stage_id,
            label=label,
            outcome=outcome,
            facts=merged_facts,
        )
    except Exception:
        logger.debug(f"Diagnostic trace recording failed for pr#{pr_number} stage {stage_id}; continuing", exc_info=True)


def _remove_reviewer_sessions_for_closed_pr(repo_name: str, pr_number: int) -> None:
    """Best-effort removal of every backend's reviewer association for a closed PR."""
    try:
        ReviewerSessionRegistry().remove_pr(repo_name, pr_number)
    except OSError as exc:
        logger.warning(f"Failed to remove reviewer sessions for closed PR #{pr_number}: {exc}")


_cloud_review_delivery_lock = threading.RLock()
_cloud_conflict_delivery_lock = threading.RLock()

CODEX_REVIEW_SUMMARY_MARKER = "<!-- codex-pull-request-review-summary -->"
CODEX_REVIEW_BOT_LOGIN = "chatgpt-codex-connector[bot]"
CLOUD_REVIEW_FEEDBACK_MARKER_PREFIX = "auto-coder-cloud-review-feedback:v1:"
CLOUD_CONFLICT_FOLLOWUP_MARKER_PREFIX = "auto-coder-cloud-conflict-followup:v1:"


@dataclass(frozen=True)
class TwoTierGateInputs:
    gate: TwoTierPrGate
    contract: ContractSnapshot
    policy: StrongPolicyIdentity
    head_sha: str
    base_sha: str
    head_repository: str = ""
    head_ref: str = ""
    resolution: Optional[IssueOracleResolution] = None


def _two_tier_gate_inputs(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
) -> Optional[TwoTierGateInputs]:
    """Resolve H/B/M/P only when the optional strong tier is configured.

    Eligibility is deliberately resolved here rather than inferred from PR prose.
    A failed lookup is represented by an exception so it cannot become a confirmed
    Issue-less result and silently bypass the gate.
    """
    from .llm_backend_config import get_llm_config
    from .requirement_contract import parse_requirement_contract

    llm_config = get_llm_config()
    strong = llm_config.get_backend_strong_pr_adversarial_validation()
    order = llm_config.get_strong_pr_adversarial_validation_backend_order()
    if strong is None and not order:
        return None

    resolution = resolve_issue_oracles(github_client, repo_name, pr_data=pr_data)
    if resolution.error:
        raise RuntimeError(resolution.error)
    if not resolution.issues:
        return None

    requirements: List[str] = []
    issue_ids: List[str] = []
    for issue in resolution.issues:
        issue_ids.append(f"#{issue.number}")
        parsed_contract = parse_requirement_contract(issue.number, issue.body)
        if parsed_contract.error:
            raise RuntimeError(parsed_contract.error)
        requirements.extend(f"Issue #{issue.number} {requirement_id}: {text}" for requirement_id, text in parsed_contract.entries)
    if not requirements:
        return None

    route = tuple(order) or ((strong.name,) if strong is not None else ())
    model_options = {
        "route": route,
        "default": llm_config.get_strong_pr_adversarial_validation_default_backend(),
        "backend_type": getattr(strong, "backend_type", None),
        "model": getattr(strong, "model", None),
        "options": getattr(strong, "options", None),
    }
    contract = ContractSnapshot(tuple(issue_ids), "\n".join(requirements), resolution.adopted_identity, managed_review_context(resolution.managed_contract) if resolution.managed_contract else "")
    policy = StrongPolicyIdentity(
        "backend_strong_pr_adversarial_validation",
        json.dumps(model_options, sort_keys=True, default=str),
        "v1",
    )
    head_sha = str((pr_data.get("head") or {}).get("sha") or "")
    base_sha = str((pr_data.get("base") or {}).get("sha") or "")
    if not head_sha or not base_sha:
        raise RuntimeError("PR head/base identity is unavailable for required strong audit")
    head = pr_data.get("head") or {}
    return TwoTierGateInputs(TwoTierPrGate(repo_name), contract, policy, head_sha, base_sha, str((head.get("repo") or {}).get("full_name") or ""), str(head.get("ref") or ""), resolution)


def _ensure_review_base_commit(worktree: str, base_sha: str) -> None:
    """Acquire the exact reviewed base without moving a branch or FETCH_HEAD."""
    verify_command = ["git", "cat-file", "-e", f"{base_sha}^{{commit}}"]
    if CommandExecutor.run_command(verify_command, cwd=worktree).success:
        return
    fetched = CommandExecutor.run_command(
        ["git", "fetch", "--no-tags", "--no-write-fetch-head", "origin", base_sha],
        cwd=worktree,
    )
    if not fetched.success:
        diagnostic = redact_string(fetched.stderr.strip() or fetched.stdout.strip() or "no Git diagnostic")[:2000]
        raise RuntimeError(f"reviewed base {base_sha} fetch failed (exit={fetched.returncode}): {diagnostic}")
    verified = CommandExecutor.run_command(verify_command, cwd=worktree)
    if not verified.success:
        diagnostic = redact_string(verified.stderr.strip() or verified.stdout.strip() or "no Git diagnostic")[:2000]
        raise RuntimeError(f"reviewed base {base_sha} verification failed (exit={verified.returncode}): {diagnostic}")


def _execute_pending_strong_audit(
    repo_name: str,
    pr_number: int,
    inputs: TwoTierGateInputs,
    *,
    allow_retry_override: bool = False,
    admit_review: Optional[Callable[[], None]] = None,
    expected_version: Optional[int] = None,
    current_target: Optional[Callable[[], Tuple[TwoTierGateInputs, str]]] = None,
    expected_lifecycle_token: str = "",
) -> Tuple[bool, str]:
    """Claim, execute, and durably accept one production strong-audit round."""
    expected_identity = (
        inputs.head_sha,
        inputs.base_sha,
        inputs.contract.identity,
        inputs.policy.identity,
        expected_lifecycle_token,
    )

    def observe_current_target() -> bool:
        if current_target is None:
            return True
        refreshed, lifecycle_token = current_target()
        return (
            refreshed.head_sha,
            refreshed.base_sha,
            refreshed.contract.identity,
            refreshed.policy.identity,
            lifecycle_token,
        ) == expected_identity

    try:
        if not observe_current_target():
            return False, "strong-audit target changed before admission"
    except Exception as exc:
        return False, f"strong-audit target could not be confirmed before admission: {exc}"

    if admit_review is not None:
        admit_review()
    provenance = RoundProvenance(inputs.head_sha, inputs.base_sha)
    try:
        claim = inputs.gate.state.claim_strong_audit(
            pr_number,
            provenance,
            inputs.contract,
            inputs.policy,
            expected_version=expected_version,
            allow_retry_override=allow_retry_override,
            expected_opening_token=expected_lifecycle_token,
            resume_candidate=current_target is not None and repo_name == inputs.gate.state.repo_name,
        )
    except ClaimContendedError:
        return False, "another controller owns the live strong-audit claim"
    except NotApplicableError as exc:
        return False, str(exc)
    except StaleTransitionError as exc:
        return False, f"strong-audit wait changed before admission: {exc}"
    except Exception as exc:
        return False, f"strong-audit admission persistence failed: {exc}"

    def finish(candidate: PendingStrongResult, reusable: bool, diagnostic: str = "") -> Tuple[bool, str]:
        try:
            current = observe_current_target()
        except PRAutomationRefused:
            raise
        except Exception as exc:
            if not reusable or not expected_lifecycle_token:
                raise
            inputs.gate.state.defer_strong_result(pr_number, claim, expected_lifecycle_token, candidate)
            return False, f"strong-audit final target check pending: {exc}"
        if not current:
            inputs.gate.state.reject_stale_claim(pr_number, claim.claim_id)
            return False, "strong-audit target changed before result acceptance"
        if diagnostic or candidate.verdict not in {VERDICT_PASS, VERDICT_FINDINGS}:
            reason = diagnostic or f"strong reviewer returned {candidate.verdict}"
            inputs.gate.state.abandon_claim(pr_number, claim.claim_id, reason)
            return False, reason
        inputs.gate.state.record_strong_result(pr_number, claim.claim_id, candidate.verdict, candidate.reviewer_provenance, list(candidate.findings))
        return True, f"accepted {candidate.verdict} from {candidate.reviewer_provenance}; publication remains pending"

    try:
        if claim.candidate is not None:
            return finish(claim.candidate, True)
        with isolated_pr_head_worktree(repo_name, pr_number, inputs.head_sha) as worktree:
            from .cli_helpers import resolve_adversarial_validation_availability

            availability_error: Optional[Exception] = None
            try:
                availability = resolve_adversarial_validation_availability("strong_pr", execution_cwd=worktree)
            except Exception as exc:
                # An error is still an observation of the captured target. Do
                # not consume its selected wait until applicability is checked.
                availability_error = exc
            try:
                target_is_current = observe_current_target()
            except Exception:
                inputs.gate.state.reject_stale_claim(pr_number, claim.claim_id)
                raise
            if not target_is_current:
                reason = "strong-audit target changed during fresh availability evaluation"
                inputs.gate.state.reject_stale_claim(pr_number, claim.claim_id)
                return False, reason
            if availability_error is not None:
                raise availability_error
            if availability.backend_manager is None:
                reason = "strong reviewer route is EXHAUSTED" if availability.exhausted else "strong reviewer route is UNAVAILABLE"
                inputs.gate.state.abandon_claim(
                    pr_number,
                    claim.claim_id,
                    reason,
                    retry_not_before=availability.retry_not_before_epoch or 0.0,
                )
                return False, reason

            _ensure_review_base_commit(worktree, inputs.base_sha)
            diff = CommandExecutor.run_command(
                ["git", "diff", "--no-ext-diff", "--binary", inputs.base_sha, inputs.head_sha],
                cwd=worktree,
            )
            tracked = CommandExecutor.run_command(["git", "ls-files"], cwd=worktree)
            for evidence_name, evidence in (("reviewed diff", diff), ("tracked repository paths", tracked)):
                if not evidence.success:
                    diagnostic = redact_string(evidence.stderr.strip() or evidence.stdout.strip() or "no Git diagnostic")[:2000]
                    raise RuntimeError(f"required {evidence_name} evidence is unavailable (exit={evidence.returncode}): {diagnostic}")
            from .strong_correction_scope import review_context

            review_input = ReviewExecutionInput(
                mode=ReviewMode.STRONG_AUDIT,
                round_id=claim.claim_id,
                attempt_id=f"{claim.open_epoch}:{claim.based_on_version}",
                head_sha=inputs.head_sha,
                base_sha=inputs.base_sha,
                contract=inputs.contract,
                policy=inputs.policy,
                repository_evidence="Pinned initial source snapshot. Tracked paths:\n" + tracked.stdout,
                correction_scope_context=review_context(repo_name, pr_number),
                diff_evidence=diff.stdout,
                repository=repo_name,
                pr_number=pr_number,
            )
            source_snapshot = capture_review_workspace(worktree, inputs.head_sha)
            if admit_review is not None:
                admit_review()
            try:
                with bind_editable_review(source_snapshot), bind_pr_review_designation():
                    result = execute_review(review_input, availability.backend_manager, worktree)
                    assert_review_workspace_unchanged()
            except ReviewChangesProduced as changes:
                ReviewerSessionRegistry().invalidate_transport_for_pr(repo_name, pr_number)
                if changes.strong_findings is None:
                    reason = changes.refusal_reason or "The Strong reviewer left source edits without a demonstrated input-head finding"
                    inputs.gate.state.abandon_claim(pr_number, claim.claim_id, reason)
                    return False, reason
                result = changes.strong_findings
        reusable = (
            result.is_complete
            and result.mode == ReviewMode.STRONG_AUDIT
            and result.round_id == claim.claim_id
            and result.attempt_id == review_input.attempt_id
            and result.repository == repo_name == inputs.gate.state.repo_name
            and result.pr_number == pr_number
            and (result.head_sha, result.base_sha, result.contract_identity, result.policy_identity) == expected_identity[:4]
        )
        return finish(PendingStrongResult(result.verdict, result.reviewer_provenance, result.findings), reusable, result.diagnostic)
    except PRAutomationRefused:
        inputs.gate.state.reject_stale_claim(pr_number, claim.claim_id)
        raise
    except Exception as exc:
        inputs.gate.state.abandon_claim(pr_number, claim.claim_id, str(exc))
        return False, f"strong audit execution failed: {exc}"


@dataclass(frozen=True)
class OrdinaryClosureOutcome:
    """What the retained ordinary assessment achieved; ``upheld`` means a complete assessment retained a finding."""

    accepted: bool = False
    reason: str = ""
    provenance: str = ""
    upheld: bool = False
    attempt_id: str = ""
    attempt_sequence: int = 0


@dataclass(frozen=True)
class ClosureContextCapture:
    """The controller-captured closure context for one ordinary invocation, or why none applies."""

    review_input: Optional[ReviewExecutionInput] = None
    reason: str = ""


def _outstanding_strong_round(inputs: TwoTierGateInputs, pr_number: int) -> Tuple[Optional[Any], str]:
    """The accepted strong round whose finding bundle a repair head must close, else why none applies."""
    snapshot = inputs.gate.state.snapshot(pr_number)
    strong_round = snapshot.accepted_strong_round
    if snapshot.closed or snapshot.phase != PHASE_ORDINARY_CLOSURE or strong_round is None or not snapshot.open_findings:
        return None, "no accepted strong finding bundle is outstanding"
    if strong_round.base_sha != inputs.base_sha or strong_round.contract_identity != inputs.contract.identity or strong_round.policy_identity != inputs.policy.identity:
        return None, "retained strong evidence is stale for the current base, contract, or policy"
    return strong_round, ""


def _renew_stale_strong_round(github_client: Any, repo_name: str, pr_number: int, inputs: TwoTierGateInputs, result: AdversarialValidationResult, actions: List[str], processing_status: Optional[ProcessedPRResult] = None) -> bool:
    """Renew stale audit authority after ordinary convergence without closing retained findings."""
    snapshot = inputs.gate.state.snapshot(pr_number)
    previous = snapshot.accepted_strong_round
    if previous is None or not snapshot.open_findings or (previous.base_sha, previous.contract_identity, previous.policy_identity) == (inputs.base_sha, inputs.contract.identity, inputs.policy.identity):
        return False
    bridge, target = _accepted_state_inputs(repo_name, {"number": pr_number, "base": {"sha": inputs.base_sha}}, inputs.head_sha)
    projection = project_accepted_findings(bridge, target, ())
    if not closure_projection_readable(projection) or not raw_ordinary_clear(settle_accepted_gaps(result, projection)):
        return False
    observer = _ClosureTargetObserver(github_client, repo_name, pr_number)
    observed = observer()
    if (observed.head_sha, observed.base_sha, observed.contract.identity, observed.policy.identity) != (inputs.head_sha, inputs.base_sha, inputs.contract.identity, inputs.policy.identity):
        raise RuntimeError("PR review target changed before renewed strong audit admission")

    def current_target() -> Tuple[TwoTierGateInputs, str]:
        observer()
        assert observer.inputs is not None
        return observer.inputs, ""

    inputs.gate.ordinary_pass(pr_number, inputs.head_sha, inputs.base_sha, inputs.contract)
    accepted, reason = _execute_pending_strong_audit(
        repo_name,
        pr_number,
        inputs,
        current_target=current_target,
        admit_review=lambda: _require_pr_automation(github_client, repo_name, pr_number),
    )
    published, publication_reason = _consume_pending_two_tier_publication(repo_name, pr_number, inputs, observer, github_client=github_client)
    actions.append(f"Renewed stale strong audit for PR #{pr_number}: {reason}; {publication_reason}; retained findings still require independent closure")
    _record_pr_stage(
        pr_number,
        "pr.strong-audit",
        f"pr#{pr_number} strong audit",
        Outcome.COMPLETED if accepted and published else Outcome.DEFERRED,
        {"backend": inputs.policy.strong_route, "head": inputs.head_sha, "base": inputs.base_sha, "reason": reason, "publication_reason": publication_reason, "renewed_strong_required": True},
    )
    return True


def _capture_ordinary_closure_input(repo_name: str, pr_number: int, inputs: TwoTierGateInputs, attempt: Any, worktree: str) -> ClosureContextCapture:
    """Capture the authoritative closure context before the one ordinary invocation.

    The finding bundle comes from the durable review cycle, never from the
    GitHub thread view, so a finding whose thread is absent from the claimed view
    is still presented to the reviewer. An unobservable input yields no context
    and an explicit reason; the outstanding findings then keep blocking merge.
    """
    strong_round, reason = _outstanding_strong_round(inputs, pr_number)
    if strong_round is None:
        return ClosureContextCapture(reason=reason)
    snapshot = inputs.gate.state.snapshot(pr_number)
    diff = CommandExecutor.run_command(["git", "diff", "--no-ext-diff", "--binary", strong_round.head_sha, inputs.head_sha], cwd=worktree)
    tracked = CommandExecutor.run_command(["git", "ls-files"], cwd=worktree)
    if not diff.success or not tracked.success:
        return ClosureContextCapture(reason="required cumulative diff or repository evidence is unavailable")
    # An empty cumulative diff is itself observed evidence (a same-head correction
    # or rebuttal changed nothing), not a missing observation.
    cumulative_diff = diff.stdout if diff.stdout.strip() else "(the audited head and the current head are identical; the cumulative diff is empty)"
    return ClosureContextCapture(
        ReviewExecutionInput(
            mode=ReviewMode.ORDINARY_CLOSURE,
            round_id=strong_round.round_id,
            attempt_id=attempt.attempt_id,
            head_sha=inputs.head_sha,
            base_sha=inputs.base_sha,
            contract=inputs.contract,
            policy=inputs.policy,
            repository_evidence="Pinned initial source snapshot. Tracked paths:\n" + tracked.stdout,
            diff_evidence=cumulative_diff,
            repository=repo_name,
            pr_number=pr_number,
            open_epoch=snapshot.open_epoch,
            attempt_sequence=attempt.sequence,
            finding_set_revision=snapshot.finding_set_revision,
            findings=snapshot.open_findings,
            audited_head_sha=strong_round.head_sha,
        )
    )


def _capture_ordinary_correction_authority(repo_name: str, pr_number: int, inputs: TwoTierGateInputs, attempt: AdversarialValidationAttempt) -> OrdinaryCorrectionEvidence:
    """Capture applicable authority before the reviewer, even without a closure extension."""
    snapshot = inputs.gate.state.snapshot(pr_number)
    strong = snapshot.accepted_strong_round
    return OrdinaryCorrectionEvidence(
        repository=repo_name,
        pr_number=pr_number,
        head_sha=inputs.head_sha,
        base_sha=inputs.base_sha,
        contract_identity=inputs.contract.identity,
        policy_identity=inputs.policy.identity,
        open_epoch=snapshot.open_epoch,
        attempt_id=attempt.attempt_id,
        attempt_sequence=attempt.sequence,
        strong_round_id=strong.round_id if strong is not None else "",
        audited_head_sha=strong.head_sha if strong is not None else "",
        finding_set_revision=snapshot.finding_set_revision,
        requires_strong_policy=True,
    )


def _strict_pull_request_target(github_client: Any, repo_name: str, pr_number: int) -> Dict[str, Any]:
    """Current live PR metadata (head and base identity included), read past every cache; fails closed."""
    metadata = github_client.get_pull_request_metadata_strict(repo_name, pr_number)
    if not isinstance(metadata, dict):
        raise RuntimeError("GitHub returned malformed PR metadata")
    head = metadata.get("head")
    base = metadata.get("base")
    if not (isinstance(head, dict) and isinstance(head.get("sha"), str) and head["sha"] and isinstance(base, dict) and isinstance(base.get("sha"), str) and base["sha"]):
        raise RuntimeError(f"GitHub did not return the current head and base identity for PR #{pr_number}")
    if metadata.get("state") != "open":
        raise RuntimeError(f"PR #{pr_number} is no longer open")
    return metadata


def _review_correction_requirements_current(github_client: Any, repo_name: str, pr_number: int, basis_json: str) -> bool:
    """Reconfirm the reviewed head and every cited Requirement before accepting findings."""
    from .requirement_contract import parse_requirement_contract
    from .review_correction_policy import validate_review_correction_basis_json

    try:
        live = _strict_pull_request_target(github_client, repo_name, pr_number)
        if validate_review_correction_basis_json(basis_json, live["head"]["sha"]):
            return False
        basis = json.loads(basis_json)
        resolution = resolve_issue_oracles(github_client, repo_name, pr_data=live, bypass_cache=True)
        if resolution.error:
            return False
        if resolution.managed_contract is not None:
            from .adversarial_validator import managed_requirement_manifest_identity

            approved = managed_requirement_manifest_identity(resolution)
            if basis["contract_identity"] != approved:
                return False
        requirements: dict[str, str] = {}
        for issue in resolution.issues:
            parsed = parse_requirement_contract(issue.number, issue.body)
            if parsed.error:
                return False
            requirements.update((f"#{issue.number}/{requirement_id}", " ".join(text.split())) for requirement_id, text in parsed.entries)
        return all(requirements.get(requirement_id) == " ".join(text.split()) for blocker in basis["blockers"] for requirement_id, text in zip(blocker["requirement_ids"], blocker["requirement_texts"]))
    except Exception as exc:
        logger.debug("Could not reconfirm reviewer correction Requirements for PR #{}: {}", pr_number, type(exc).__name__)
        return False


def _pr_open_incarnation_token(github_client: Any, repo_name: str, pr_number: int, metadata: Dict[str, Any]) -> str:
    """Return stable evidence for the current opening, excluding ordinary activity."""
    timeline = github_client.get_issue_timeline_strict(repo_name, pr_number)
    reopened = [event for event in timeline if isinstance(event, dict) and event.get("event") == "reopened"]
    if reopened:
        latest = reopened[-1]
        identity = latest.get("id") or latest.get("node_id") or latest.get("created_at")
        if not identity:
            raise RuntimeError("the latest PR reopen event has no stable identity")
        return f"reopened:{identity}"
    created_at = metadata.get("created_at") or metadata.get("createdAt")
    if not created_at:
        raise RuntimeError("the PR opening identity is unavailable")
    return f"created:{created_at}"


class _OrdinaryDiscussionChanged(RuntimeError):
    """Complete current discussion differs from the producing ordinary input."""


def _assert_ordinary_discussion_current(github_client: Any, repo_name: str, pr_number: int, result: AdversarialValidationResult) -> None:
    addressed = [item for item in result.thread_dispositions if item.status == "ADDRESSED"]
    if not addressed:
        return
    threads = github_client.get_pr_review_threads_strict(repo_name, pr_number)
    login = controller_author_set_for_client(github_client, repo_name)
    by_id = {thread.id: thread for thread in threads}
    if len(by_id) != len(threads):
        raise ValueError("duplicate review-thread identity")
    for item in addressed:
        current = by_id.get(item.thread_id)
        if current is None:
            raise ValueError("Retained review thread is unavailable")
        if not item.discussion_evidence_digest:
            raise _OrdinaryDiscussionChanged("discussion-freshness: retained closure discussion is missing or changed")
        if not isinstance(current.is_resolved, bool) or not current.comments or current.comments_truncated:
            raise ValueError("review-thread observation is incomplete")
        if substantive_discussion_digest(current, login) != item.discussion_evidence_digest:
            raise _OrdinaryDiscussionChanged("discussion-freshness: retained closure discussion changed")


def _retained_closure_successor(repo_name: str, pr_number: int, inputs: TwoTierGateInputs, source: ClosureEvidenceRecord) -> Optional[RetainedDecision]:
    """Use a newer result only with its real retained target and exact-scope proof."""
    latest = inputs.gate.closure_evidence().attempts.latest_sequence(pr_number, source.head_sha)
    if latest <= source.attempt_sequence:
        return None
    retained = EffectiveDecisionStore(repo_name).load(pr_number)
    newer = retained.ordinary_correction if retained is not None else None
    if retained is None or retained.status != "PASS" or retained.publication != PUBLICATION_CONFIRMED or newer is None or newer.attempt_sequence != latest:
        return None
    if (newer.repository, newer.pr_number, newer.head_sha, newer.base_sha, newer.contract_identity, newer.policy_identity, newer.open_epoch, newer.strong_round_id, newer.audited_head_sha, newer.finding_set_revision) != (
        source.repository,
        source.pr_number,
        source.head_sha,
        source.base_sha,
        source.contract_identity,
        source.policy_identity,
        source.open_epoch,
        source.round_id,
        source.audited_head_sha,
        source.finding_set_revision,
    ):
        return None
    registered = inputs.gate.closure_evidence().attempts.get(newer.attempt_id)
    if registered is None or (registered.sequence, registered.pr_number, registered.head_sha, registered.status) != (newer.attempt_sequence, pr_number, source.head_sha, "PASS"):
        return None
    # A closure can include findings inherited from earlier Strong rounds.
    # Preserve each finding's accepted producer rather than assigning all of
    # them to the most recent round that owns this closure.
    snapshot = inputs.gate.state.snapshot(pr_number)
    expected_sources: Set[str] = set()
    for disposition in source.dispositions:
        findings = [finding for finding in snapshot.findings if finding.finding_id == disposition.finding_id]
        if len(findings) != 1:
            return None
        owners = [record for record in snapshot.strong_rounds if record.claim_id == findings[0].origin_round_id and disposition.finding_id in record.finding_ids]
        if len(owners) != 1:
            return None
        expected_sources.add(source_identity_for(owners[0].round_id, disposition.finding_id))
    if not expected_sources <= set(newer.accepted_sources):
        return None
    return retained


def _closure_discussion_binding(repo_name: str, pr_number: int, inputs: TwoTierGateInputs, source: ClosureEvidenceRecord) -> AdversarialValidationResult:
    return _select_discussion_binding(source, _retained_closure_successor(repo_name, pr_number, inputs, source))


def _select_discussion_binding(source: ClosureEvidenceRecord, retained: Optional[RetainedDecision]) -> AdversarialValidationResult:
    original = replace(restore_ordinary_result(source), attempt_sequence=source.attempt_sequence)
    if retained is None or retained.ordinary_correction is None:
        return original
    result = retained.ordinary_correction.restore()
    by_id = {item.thread_id: item for item in result.thread_dispositions}
    if len(by_id) != len(result.thread_dispositions) or not result.allows_auto_merge:
        return original
    for old in original.thread_dispositions:
        if old.status != "ADDRESSED":
            continue
        current = by_id.get(old.thread_id)
        if current is None or current.status != "ADDRESSED" or not current.evidence.strip() or not current.discussion_evidence_digest or (current.blocker_id, set(current.concern_ids)) != (old.blocker_id, set(old.concern_ids)):
            return original
    return result


def _verified_closure_recovery(client: Any, inputs: TwoTierGateInputs, source: ClosureEvidenceRecord) -> Optional[ClosureRecovery]:
    """Verify the current successor and reconstruct missing pre-upgrade evidence only from native reviews."""
    repo, pr, head = source.repository, source.pr_number, source.head_sha
    pair = inputs.gate.closure_evidence().attempts.recovery_candidate(pr, head, source.attempt_sequence)
    if pair is None:
        return None
    snapshot = inputs.gate.state.snapshot(pr)
    if snapshot.closed or snapshot.active_claim or snapshot.requires_new_strong_round or snapshot.open_epoch != source.open_epoch or snapshot.finding_set_revision != source.finding_set_revision:
        return None
    if snapshot.accepted_strong_round is None or snapshot.accepted_strong_round.round_id != source.round_id or snapshot.accepted_closure is None or snapshot.accepted_closure.source_identity != source.source_id:
        return None
    retained = _retained_closure_successor(repo, pr, inputs, source)
    if retained is None or retained.ordinary_correction is None:
        return None
    if (retained.repository, retained.pr_number, retained.head_sha, retained.base_sha, retained.reopen_epoch, retained.finding_set_revision, retained.attempt_id, retained.attempt_sequence) != (
        repo,
        pr,
        head,
        source.base_sha,
        source.open_epoch,
        source.finding_set_revision,
        pair.approval.attempt_id,
        pair.approval.sequence,
    ):
        return None
    if retained.next_action != "NONE" or retained.blocker_ids or retained.pending_closure_source_identities or retained.pending_reconciliation_source_identities or not retained.ordinary_correction.requires_strong_policy:
        return None
    result = retained.ordinary_correction.restore()
    if result.attempt_id != pair.approval.attempt_id or result.raw_model_result not in {"", "PASS"} or not result.allows_auto_merge or not clean_ordinary_pass(result, inputs.contract):
        return None
    identity = resolve_reviewer_app_identity(repo)
    if retained.publication_identity_version != 1 or not identity.app_id or retained.publication_publisher_app_id != identity.app_id:
        return None
    if pair.historical_error is None:
        return pair
    reviews = client.get_pr_reviews_strict(repo, pr, require_complete=True)
    # Only the controller-written header binds the attempt. A marker in model
    # prose, another publisher or a dismissed/duplicate review is not a receipt.
    bodies = {}
    for attempt in (pair.historical_error, *pair.prior_approvals, pair.approval):
        state = "COMMENTED" if attempt == pair.historical_error else "APPROVED"
        prefix = f"{adversarial_validation_comment_marker(head)}\n<!-- auto-coder-adversarial-validation-attempt:v1:{attempt.sequence}:{attempt.attempt_id} -->\n"
        matches = [r for r in reviews if identity.matches_login((r.get("user") or {}).get("login")) and (r.get("body") or "").startswith(prefix)]
        if len(matches) != 1 or matches[0].get("state") != state or matches[0].get("commit_id") != head:
            return None
        bodies[attempt] = matches[0]["body"]
    if bodies[pair.approval] != format_adversarial_review_summary(result, head):
        return None
    for earlier in pair.prior_approvals:
        # Only the latest decision retains its full payload. Earlier native
        # approvals must end in clean coverage without a blocker suffix.
        body = bodies[earlier]
        if body.splitlines()[2:5] != ["## ✅ Auto-Coder adversarial validation: PASS", "", f"Validated commit: `{head}`"]:
            return None
        coverage = re.search(r"\nIssue requirement coverage \((\d+) total\): (?:IRRELEVANT: (\d+)(?:, VERIFIED: (\d+))?|VERIFIED: (\d+))\.\Z", body)
        if not coverage or body.count("Issue requirement coverage (") != 1:
            return None
        total, *counts = (int(value or 0) for value in coverage.groups())
        if total != len(result.requirement_coverage) or sum(counts) != total:
            return None
    # The publisher appends every new or already-rooted finding, open gap
    # and unresolved disposition AFTER the diagnostic. Require its exact end.
    error = bodies[pair.historical_error]
    if error.splitlines()[2:5] != ["## ⚠️ Auto-Coder adversarial validation: ERROR", "", f"Validated commit: `{head}`"] or error.count("### Diagnostic") != 1:
        return None
    if not re.search(r"\n### Diagnostic\nCategory: `(?:requirement_observation_admission_failed|validation_execution_error)`\nReason: [^\r\n]+\Z", error):
        return None
    if any(marker in error for marker in ("VIOLATED:", "### Specification gaps", "Comment truncated by Auto-Coder", "Pending local corrections", "Dynamic check requested:")):
        return None
    if _retained_closure_successor(repo, pr, inputs, source) != retained:
        return None
    return pair


class _ClosureTargetObserver:
    """Authoritative current H/B/M/P observed at the moment of use.

    One strict read supplies the live head and base, and the Requirements and
    policy are resolved from that same refreshed metadata, never from the
    ``pr_data`` captured when processing began.
    """

    def __init__(self, github_client: Any, repo_name: str, pr_number: int, source: Optional[ClosureEvidenceRecord] = None) -> None:
        self._source = source
        self.discussion_changed = False
        self.discussion_unavailable = False
        self._github_client = github_client
        self._repo_name = repo_name
        self._pr_number = pr_number
        self.inputs: Optional[TwoTierGateInputs] = None

    def __call__(self) -> ObservedTarget:
        metadata = _strict_pull_request_target(self._github_client, self._repo_name, self._pr_number)
        inputs = _two_tier_gate_inputs(self._github_client, self._repo_name, metadata)
        if inputs is None:
            raise RuntimeError("the strong tier is not configured")
        self.inputs = inputs
        source = self._source
        if source is None:
            closure = inputs.gate.state.snapshot(self._pr_number).accepted_closure
            if closure is not None and closure.source_identity:
                view = inputs.gate.closure_evidence().inspect(closure.source_identity)
                if view.record is None:
                    raise RuntimeError("accepted closure source is unavailable")
                source = view.record
        if source is not None:
            # Superseded pending sources must reach the owning attempt rejection,
            # rather than permanently preventing a later fresh source's recovery.
            latest = inputs.gate.closure_evidence().attempts.latest_sequence(self._pr_number, metadata["head"]["sha"])
            committed = any(item.source_identity == source.source_id for item in inputs.gate.state.snapshot(self._pr_number).closures)
            if committed or latest <= source.attempt_sequence:
                try:
                    ordinary = _closure_discussion_binding(self._repo_name, self._pr_number, inputs, source)
                    _assert_ordinary_discussion_current(self._github_client, self._repo_name, self._pr_number, ordinary)
                except _OrdinaryDiscussionChanged:
                    self.discussion_changed = True
                    raise
                except Exception:
                    self.discussion_unavailable = True
                    raise
        recovery = None
        if source is not None and source.state is EvidenceState.ACCEPTED and (inputs.head_sha, inputs.base_sha, inputs.contract.identity, inputs.policy.identity) == (source.head_sha, source.base_sha, source.contract_identity, source.policy_identity):
            recovery = _verified_closure_recovery(self._github_client, inputs, source)
        return ObservedTarget(metadata["head"]["sha"], metadata["base"]["sha"], inputs.contract, inputs.policy, recovery)


class _OrdinaryCorrectionInputsChanged(RuntimeError):
    """Readable ordinary inputs require a fresh, bounded current-target decision."""


def _current_ordinary_correction_inputs(github_client: Any, repo_name: str, metadata: Dict[str, Any], config: AutomationConfig) -> AdversarialValidationContext:
    context = build_adversarial_validation_context(repo_name, metadata, config, github_client, bypass_cache=True)
    if context.requirement_manifest_error or context.evidence_retrieval_error or not context.validation_snapshot or not context.requirement_manifest_identity:
        raise RuntimeError("the current ordinary validation inputs could not be reconfirmed")
    return context


def _bind_managed_repair(pr_data: dict, resolution: IssueOracleResolution) -> None:
    from .adversarial_validator import managed_requirement_manifest_identity

    if resolution.managed_contract is None:
        raise RuntimeError("The managed repair contract is unavailable")
    pr_data["adopted_specification_id"] = resolution.managed_contract.adoption.adoption_id
    pr_data["requirement_manifest_revision"] = managed_requirement_manifest_identity(resolution)


def _ordinary_target_binding(github_client: Any, repo_name: str, pr_number: int, ordinary: OrdinaryCorrectionEvidence, config: AutomationConfig, *, repair_data: Optional[dict] = None) -> Tuple[str, str, str, str]:
    """Observe current target authority without enabling an optional Strong tier.

    Evidence captured with the Strong policy requires that policy to remain
    observable. Without that optional tier, the ordinary invocation's exact
    Requirements/diff snapshot supplies independent current-input authority.
    """
    metadata = _strict_pull_request_target(github_client, repo_name, pr_number)
    inputs = _two_tier_gate_inputs(github_client, repo_name, metadata)
    if inputs is None and ordinary.requires_strong_policy:
        raise RuntimeError("the captured Strong policy is no longer observable")
    if inputs is None:
        supplied = ordinary.restore().correction_reference_context
        current = _current_ordinary_correction_inputs(github_client, repo_name, metadata, config)
        if (
            supplied is None
            or (supplied.repository, supplied.pr_number, supplied.head_sha, supplied.base_sha) != (repo_name, pr_number, metadata["head"]["sha"], metadata["base"]["sha"])
            or (supplied.validation_snapshot, supplied.requirement_manifest_identity) != (current.validation_snapshot, current.requirement_manifest_identity)
        ):
            raise _OrdinaryCorrectionInputsChanged("the ordinary Requirements or validation snapshot changed or lacks a retained invocation binding")
        if repair_data is not None and current.adopted_specification_id:
            repair_data.update(adopted_specification_id=current.adopted_specification_id, requirement_manifest_revision=current.requirement_manifest_identity)
    elif repair_data is not None and inputs.resolution and (inputs.resolution.error or inputs.resolution.managed_unavailable):
        raise RuntimeError(inputs.resolution.error or "The managed repair contract is unavailable")
    elif repair_data is not None and (inputs.contract.adopted_identity or (inputs.resolution and inputs.resolution.managed_contract)):
        if inputs.resolution is None or (inputs.contract.adopted_identity and inputs.resolution.adopted_identity != inputs.contract.adopted_identity):
            raise RuntimeError("The managed repair contract is unavailable or changed")
        _bind_managed_repair(repair_data, inputs.resolution)
    return metadata["head"]["sha"], metadata["base"]["sha"], inputs.contract.identity if inputs is not None else ordinary.contract_identity, inputs.policy.identity if inputs is not None else ordinary.policy_identity


def _closure_attempt_spent(repo_name: str, pr_number: int, head_sha: str, finding_set_revision: int) -> bool:
    """Whether this corrective generation's closure-aware ordinary review already completed."""
    retained = EffectiveDecisionStore(repo_name).load(pr_number)
    if retained is None:
        return False
    return closure_attempt_key(head_sha, finding_set_revision, retained.handoff_generation) in retained.closure_attempts


def _closure_review_due(repo_name: str, pr_number: int, head_sha: str, projection: AcceptedFindingProjection, completion_marker: str = "") -> bool:
    """Whether a closure-aware ordinary review is applicable and this corrective generation has not spent it."""
    if not closure_ready(projection, head_sha, completion_marker):
        return False
    try:
        return not _closure_attempt_spent(repo_name, pr_number, head_sha, projection.finding_set_revision)
    except DecisionRetentionError:
        return False


def _record_closure_attempt_spent(repo_name: str, pr_number: int, head_sha: str, finding_set_revision: int) -> None:
    """Spend the single closure-aware ordinary review of this corrective generation."""
    store = EffectiveDecisionStore(repo_name)
    retained = store.load(pr_number)
    store.record_closure_attempt(pr_number, closure_attempt_key(head_sha, finding_set_revision, retained.handoff_generation if retained is not None else 0), head_sha)


def _apply_ordinary_closure_evidence(
    repo_name: str,
    pr_data: Dict[str, Any],
    result: AdversarialValidationResult,
    closure_input: ReviewExecutionInput,
    gate: TwoTierPrGate,
    github_client: Any,
    fence: AcceptanceFence,
) -> OrdinaryClosureOutcome:
    """Retain the ordinary result's closure assessment and apply it to the owning cycle (no model call).

    Retention precedes and survives any observation failure. Closure is
    reachable on the assessment's own evidence prerequisites, before any
    effective PASS exists; the durable owner decides, and a superseded or stale
    proposal is rejected there.
    """
    pr_number = int(pr_data["number"])
    head_sha = closure_input.head_sha
    try:
        evidence = gate.closure_evidence(attempts=fence.attempts)
        # The accepted findings under closure legitimately resurface as ordinary
        # gaps; settling them leaves only independent blockers, so the retained
        # semantic result is the ordinary review of everything else.
        projection = result.accepted_finding_projection
        view = evidence.retain(settle_accepted_gaps(result, projection) if projection is not None else result)
        if view.record is None:
            return OrdinaryClosureOutcome(reason=f"closure evidence is {view.state.value}: {view.reason}", attempt_id=closure_input.attempt_id, attempt_sequence=closure_input.attempt_sequence)
        record = view.record
        observer = _ClosureTargetObserver(github_client, repo_name, pr_number, record)
        applied = evidence.apply(record.source_id, observer)
        committed = applied.status is ApplicationStatus.ACCEPTED or applied.cycle_committed
        upheld = applied.status is ApplicationStatus.NON_AUTHORIZING and not record.diagnostic and any(item.status == "OPEN" for item in record.dispositions)
        if not record.diagnostic and not observer.discussion_changed:
            # Only a complete assessment spends the attempt; a malformed or
            # missing one stays eligible for a normally admitted combined retry.
            try:
                _record_closure_attempt_spent(repo_name, pr_number, head_sha, closure_input.finding_set_revision)
            except DecisionRetentionError as exc:
                logger.warning(f"Closure attempt for PR #{pr_number} could not be retained: {exc}")
        published = False
        publication_reason = "no accepted closure publication is pending"
        if committed and observer.inputs is not None:  # a committed application always observed the target
            published, publication_reason = _consume_pending_two_tier_publication(repo_name, pr_number, observer.inputs, observer, github_client=github_client)
        _record_pr_stage(
            pr_number,
            "pr.ordinary-closure",
            f"pr#{pr_number} ordinary closure",
            Outcome.COMPLETED if committed else Outcome.DEFERRED,
            {
                "backend": applied.reviewer_provenance,
                "head": head_sha,
                "reason": applied.reason,
                "closure_published": published,
                "publication_reason": publication_reason,
                "effect": "effective-decision-closure",
                "evidence_status": applied.status.value,
                "source_attempt_id": applied.attempt_id,
                "source_attempt_sequence": applied.attempt_sequence,
                "additional_model_execution": False,
                "renewed_strong_required": applied.requires_strong_audit,
            },
        )
        reason = applied.reason
        if committed and not applied.requires_strong_audit:
            reason = f"accepted bounded ordinary closure from ordinary attempt {applied.attempt_sequence} ({applied.reviewer_provenance}); publication remains pending; no additional model execution"
        return OrdinaryClosureOutcome(committed, reason, applied.reviewer_provenance, upheld, applied.attempt_id, applied.attempt_sequence)
    except Exception as exc:
        logger.warning(f"Ordinary closure evidence for PR #{pr_number} could not be applied: {exc}")
        return OrdinaryClosureOutcome(reason=f"ordinary closure evidence could not be applied: {exc}")


def _closure_completion_authority(inputs: TwoTierGateInputs, github_client: Any, repo_name: str, pr_number: int) -> Tuple[bool, str]:
    """Whether a completion that rests on a retained ordinary closure may still be reused or merged.

    The accepted closure itself is never reopened, but its dependent effects and
    merge authority need the closure source's current ordinary-attempt authority
    (no unresolved newer attempt and an unchanged authoritative target).
    A completion that does not rest on a retained source carries no such condition.
    """
    snapshot = inputs.gate.state.snapshot(pr_number)
    closure = snapshot.accepted_closure
    completion = snapshot.completion
    if completion is None or completion.basis != "ORDINARY_CLOSURE" or closure is None or not closure.source_identity:
        return True, ""
    return inputs.gate.closure_evidence().dependent_effects_allowed(closure.source_identity, _ClosureTargetObserver(github_client, repo_name, pr_number))


def _resume_retained_closure(repo_name: str, pr_number: int, head_sha: str, inputs: TwoTierGateInputs, github_client: Any) -> RetainedClosureResumption:
    """Finish outstanding closure work from retained evidence before any reviewer is admitted.

    Reconciles every retained source (certification/bookkeeping only), reports
    whether an accepted retained semantic PASS already covers this head, and
    decides whether a legacy ordinary PASS with no retained assessment needs its
    single closure-aware revalidation. No reviewer is ever invoked here.
    """
    evidence = inputs.gate.closure_evidence()
    unavailable: List[str] = []
    try:
        pending = evidence.evidence.pending_for_pr(pr_number)
        for record in pending:
            observer = _ClosureTargetObserver(github_client, repo_name, pr_number, record)
            outcome = evidence.apply(record.source_id, observer)
            if observer.discussion_changed:
                return RetainedClosureResumption(revalidate=True, discussion_changed=True, retained_record=record, reason=outcome.reason)
            if observer.discussion_unavailable:
                return RetainedClosureResumption(unavailable=True, discussion_unavailable=True, reason=outcome.reason)
            if outcome.status in {ApplicationStatus.UNAVAILABLE, ApplicationStatus.DEFERRED} and not outcome.cycle_committed:
                unavailable.append(outcome.reason)
    except Exception as exc:
        return RetainedClosureResumption(unavailable=True, reason=f"retained closure evidence is unavailable: {exc}")
    snapshot = inputs.gate.state.snapshot(pr_number)
    retained_pass = False
    retained_record: Optional[ClosureEvidenceRecord] = None
    closure = snapshot.accepted_closure
    if closure is None and snapshot.requires_new_strong_round:
        # Nonbounded convergence retains the ordinary PASS, but deliberately
        # creates no accepted bounded closure. Reuse that result while the
        # renewed Strong audit remains mandatory instead of reviewing it twice.
        closure = next((item for item in reversed(snapshot.closures) if item.source_identity and (item.head_sha, item.base_sha, item.contract_identity, item.policy_identity) == (head_sha, inputs.base_sha, inputs.contract.identity, inputs.policy.identity)), None)
    if closure is not None and closure.source_identity:
        view = evidence.inspect(closure.source_identity)
        if view.state is EvidenceState.UNAVAILABLE:
            unavailable.append(view.reason)
        elif view.record is not None:
            # The retained PASS speaks for this head only while its attempt is the newest one:
            # a later attempt's own verdict (even a failing one) supersedes it as the ordinary result.
            retained_pass = view.record.head_sha == head_sha and view.record.ordinary.is_semantic_pass and evidence.attempts.latest_sequence(pr_number, head_sha) == view.record.attempt_sequence
            retained_record = view.record if retained_pass else None
            # Accepted A still supplies dependent authority after a newer bare
            # PASS; only an actual scope-bound independent result can replace it.
            if view.record.head_sha == head_sha:
                try:
                    bound = _closure_discussion_binding(repo_name, pr_number, inputs, view.record)
                    _assert_ordinary_discussion_current(github_client, repo_name, pr_number, bound)
                except _OrdinaryDiscussionChanged as exc:
                    # A later published PASS can be the first source of these
                    # thread identities. The immutable closure may have none.
                    selected = tuple(item.thread_id for item in bound.thread_dispositions if item.status == "ADDRESSED")
                    return RetainedClosureResumption(revalidate=True, discussion_changed=True, retained_record=view.record, revalidate_thread_ids=selected, reason=str(exc))
                except Exception as exc:
                    return RetainedClosureResumption(unavailable=True, discussion_unavailable=True, reason=f"retained closure discussion could not be confirmed: {exc}")
    if unavailable:
        return RetainedClosureResumption(ordinary_pass_retained=retained_pass, retained_record=retained_record, unavailable=True, reason="; ".join(dict.fromkeys(unavailable)))
    strong_round, reason = _outstanding_strong_round(inputs, pr_number)
    if strong_round is None:
        return RetainedClosureResumption(ordinary_pass_retained=retained_pass, retained_record=retained_record, reason=reason)
    try:
        spent = _closure_attempt_spent(repo_name, pr_number, head_sha, snapshot.finding_set_revision)
    except DecisionRetentionError as exc:
        return RetainedClosureResumption(unavailable=True, reason=f"the closure attempt record is unavailable: {exc}")
    if strong_round.head_sha == head_sha and strong_round.verdict == VERDICT_FINDINGS:
        return RetainedClosureResumption(reason="no repair head exists yet; same-head reassessment follows a completed correction or rebuttal")
    if spent:
        return RetainedClosureResumption(reason="the closure-aware ordinary review for this corrective generation already completed")
    return RetainedClosureResumption(revalidate=True, reason="closure is outstanding and no retained ordinary assessment exists")


class _SavedReviewPorts:
    """Late-bound adapter preserving processor monkeypatch/test boundaries."""

    @staticmethod
    def resolve_two_tier(github_client: object, repository: str, pr_data: Mapping[str, object]) -> Optional[TwoTierGateInputs]:
        return _two_tier_gate_inputs(github_client, repository, cast(Dict[str, Any], pr_data))

    @staticmethod
    def resume_retained_closure(repository: str, pr_number: int, head_sha: str, inputs: TwoTierGateInputs, github_client: object) -> RetainedClosureResumption:
        return _resume_retained_closure(repository, pr_number, head_sha, inputs, github_client)

    @staticmethod
    def repair_strong_findings(request: SavedReviewRequest, inputs: object) -> bool:
        return _repair_strong_findings_before_validation(
            request.github_client,
            request.repository,
            cast(Dict[str, Any], request.pr_data),
            cast(TwoTierGateInputs, inputs),
            request.actions,
            request.processing_status,
            request.config,
        )

    @staticmethod
    def record_identity_deferral(pr_number: int, head_sha: str, reason: str) -> None:
        _record_pr_stage(pr_number, "pr.strong-audit-gate", f"pr#{pr_number} strong-audit gate", Outcome.DEFERRED, {"reason": reason, "phase": "identity-resolution"})

    @staticmethod
    def record_closure_deferral(pr_number: int, head_sha: str, reason: str) -> None:
        _record_pr_stage(pr_number, "pr.ordinary-closure", f"pr#{pr_number} ordinary closure", Outcome.DEFERRED, {"head": head_sha, "reason": reason, "evidence_status": "UNAVAILABLE", "additional_model_execution": False})

    @property
    def AdversarialValidationAttemptRepository(self) -> Any:
        return AdversarialValidationAttemptRepository

    @property
    def DecisionRetentionError(self) -> Any:
        return DecisionRetentionError

    @property
    def EffectiveDecisionStore(self) -> Any:
        return EffectiveDecisionStore

    @property
    def EffectiveNextAction(self) -> Any:
        return EffectiveNextAction

    @property
    def OrdinaryCorrectionEvidence(self) -> Any:
        return OrdinaryCorrectionEvidence

    @property
    def Outcome(self) -> Any:
        return Outcome

    @property
    def PRProcessingOutcome(self) -> Any:
        return PRProcessingOutcome

    @property
    def PRReviewCoordinationResult(self) -> Any:
        return PRReviewCoordinationResult

    @property
    def PUBLICATION_CONFIRMED(self) -> Any:
        return PUBLICATION_CONFIRMED

    @property
    def PrAdversarialReviewTarget(self) -> Any:
        return PrAdversarialReviewTarget

    @property
    def ReviewDisposition(self) -> Any:
        return ReviewDisposition

    @property
    def _OrdinaryCorrectionInputsChanged(self) -> Any:
        return _OrdinaryCorrectionInputsChanged

    @property
    def _accepted_state_inputs(self) -> Any:
        return _accepted_state_inputs

    @property
    def _adversarial_repair_outcome(self) -> Any:
        return _adversarial_repair_outcome

    @property
    def _authentic_root_threads(self) -> Any:
        return _authentic_root_threads

    @property
    def _closure_review_due(self) -> Any:
        return _closure_review_due

    @property
    def _corrective_completion_marker(self) -> Any:
        return _corrective_completion_marker

    @property
    def _derive_effective_application(self) -> Any:
        return _derive_effective_application

    @property
    def _dispatch_effective_correction(self) -> Any:
        return _dispatch_effective_correction

    @property
    def _get_claimed_review_thread_state(self) -> Any:
        return _get_claimed_review_thread_state

    @property
    def _get_published_adversarial_validation_status(self) -> Any:
        return _get_published_adversarial_validation_status

    @property
    def _ordinary_target_binding(self) -> Any:
        return _ordinary_target_binding

    @property
    def _pr_adversarial_policy_identity(self) -> Any:
        return _pr_adversarial_policy_identity

    @property
    def _publish_effective_review(self) -> Any:
        return _publish_effective_review

    @property
    def _reconcile_failed_adversarial_publication(self) -> Any:
        return _reconcile_failed_adversarial_publication

    @property
    def _record_pr_stage(self) -> Any:
        return _record_pr_stage

    @property
    def _record_review_wait(self) -> Any:
        return _record_review_wait

    @property
    def _retain_effective_decision(self) -> Any:
        return _retain_effective_decision

    @property
    def _pin_retained_review_publisher(self) -> Any:
        return _pin_retained_review_publisher

    @property
    def accepted_finding_dispositions(self) -> Any:
        return accepted_finding_dispositions

    @property
    def format_adversarial_finding_comment(self) -> Any:
        return format_adversarial_finding_comment

    @property
    def format_adversarial_review_summary(self) -> Any:
        return format_adversarial_review_summary

    @property
    def format_test_oracle_gap_comment(self) -> Any:
        return format_test_oracle_gap_comment

    @property
    def project_accepted_findings(self) -> Any:
        return project_accepted_findings

    @property
    def record_reused(self) -> Any:
        return record_reused

    @property
    def recover_pending_adversarial_publications(self) -> Any:
        return recover_pending_adversarial_publications

    @property
    def replace(self) -> Any:
        return replace

    @property
    def SAVED_REVIEW_REUSE(self) -> Any:
        return SAVED_REVIEW_REUSE

    @property
    def SAVED_REVIEW_REVALIDATE(self) -> Any:
        return SAVED_REVIEW_REVALIDATE

    @property
    def SAVED_REVIEW_WAIT(self) -> Any:
        return SAVED_REVIEW_WAIT

    @property
    def _current_ordinary_correction_inputs(self) -> Any:
        return _current_ordinary_correction_inputs

    @property
    def _strict_pull_request_target(self) -> Any:
        return _strict_pull_request_target

    @property
    def _two_tier_gate_inputs(self) -> Any:
        return _two_tier_gate_inputs

    @property
    def closure_attempt_key(self) -> Any:
        return closure_attempt_key

    @property
    def closure_projection_readable(self) -> Any:
        return closure_projection_readable

    @property
    def closure_ready(self) -> Any:
        return closure_ready

    @property
    def evidence_revision(self) -> Any:
        return evidence_revision

    @property
    def hashlib(self) -> Any:
        return hashlib

    @property
    def outstanding_records(self) -> Any:
        return outstanding_records

    @property
    def saved_pass_is_clearance(self) -> Any:
        return saved_pass_is_clearance

    @property
    def _ADVERSARIAL_THREAD_HEADINGS(self) -> Any:
        return _ADVERSARIAL_THREAD_HEADINGS

    @property
    def _adversarial_feedback_belongs_to_report(self) -> Any:
        return _adversarial_feedback_belongs_to_report

    @property
    def _compose_actionable_feedback(self) -> Any:
        return _compose_actionable_feedback

    @property
    def _record_handoff_state(self) -> Any:
        return _record_handoff_state

    @property
    def _send_adversarial_validation_feedback_to_cloud_task(self) -> Any:
        return _send_adversarial_validation_feedback_to_cloud_task

    @property
    def logger(self) -> Any:
        return logger

    @property
    def resolve_reviewer_app_identity(self) -> Any:
        return resolve_reviewer_app_identity


def _saved_review_service() -> SavedReviewResumptionService:
    """Construct late so patched production boundaries remain observable in tests."""
    return SavedReviewResumptionService(_SavedReviewPorts())


def _saved_review_request(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    head_sha: str,
    force: bool,
    actions: List[str],
    processing_status: Optional[ProcessedPRResult],
    config: AutomationConfig,
) -> SavedReviewRequest:
    return SavedReviewRequest(github_client, repo_name, pr_data, head_sha, force, config, actions, processing_status)


def _closure_discussion_scope(source: ClosureEvidenceRecord, thread: ReviewThread) -> str:
    """Bind a request to the accepted source and authenticated root, leaving replies open for reassessment."""
    if not thread.id or not thread.comments or thread.comments_truncated or not isinstance(thread.is_resolved, bool):
        raise DecisionRetentionError("Incomplete closure discussion")
    root = thread.comments[0]
    return hashlib.sha256(json.dumps([source.source_id, source.closure_id, thread.id, root.database_id, root.author_id, root.author_login, root.body]).encode()).hexdigest()


def _current_discussion_successor(inputs: TwoTierGateInputs, source: ClosureEvidenceRecord) -> Optional[RetainedDecision]:
    retained = _retained_closure_successor(source.repository, source.pr_number, inputs, source)
    if retained is None or retained.ordinary_correction is None or not retained.ordinary_correction.requires_strong_policy:
        return None
    ordinary = retained.ordinary_correction
    if (retained.repository, retained.pr_number, retained.head_sha, retained.base_sha, retained.reopen_epoch, retained.finding_set_revision, retained.attempt_id, retained.attempt_sequence) != (
        source.repository,
        source.pr_number,
        source.head_sha,
        source.base_sha,
        source.open_epoch,
        source.finding_set_revision,
        ordinary.attempt_id,
        ordinary.attempt_sequence,
    ):
        return None
    if retained.next_action != "NONE" or retained.blocker_ids or retained.pending_closure_source_identities or retained.pending_reconciliation_source_identities:
        return None
    if inputs.gate.closure_evidence().attempts.latest_published_sequence(source.pr_number, source.head_sha) != retained.attempt_sequence:
        return None
    return retained


def _discussion_admission_identity(owner: RetainedDecision, proposal: DeferredPRValidation) -> str:
    """Bind immutable proposal bytes to the exact decision after spending its key."""
    semantic = replace(proposal.semantic_identity(), discussion_admission="")
    return hashlib.sha256(json.dumps([asdict(owner), asdict(semantic)], sort_keys=True).encode()).hexdigest()


def _confirmed_marker_binding(client: Any, retained: RetainedDecision, *, restoring: bool = False) -> tuple[bool, tuple[str, ...]]:
    """A preserved marker can outlive its complete, accepted assessment."""
    ordinary = retained.ordinary_correction
    if not retained.discussion_revalidation_preserves_authority or ordinary is None or retained.status != "PASS" or not ordinary.requires_strong_policy:
        return False, ()
    repository, number = retained.repository, retained.pr_number
    observer = _ClosureTargetObserver(client, repository, number)
    try:
        observed = observer()
    except _OrdinaryDiscussionChanged:
        # A changed sibling needs reassessment too. Still validate the scoped
        # request against the live target before admitting either discussion.
        if not retained.closure_discussion_scopes or observer.inputs is None:
            raise
        live = observer.inputs
        observed = ObservedTarget(live.head_sha, live.base_sha, live.contract, live.policy)
    inputs = observer.inputs
    if inputs is None:
        raise DecisionRetentionError("Strong closure target unavailable")
    snapshot = inputs.gate.state.snapshot(number)
    closure = snapshot.accepted_closure
    if retained.closure_discussion_scopes and (snapshot.pending_effect != "CLOSURE_PUBLICATION" or closure is None or not closure.source_identity):
        raise DecisionRetentionError("Pending closure discussion lost its owning closure")
    if closure is None or not closure.source_identity:
        return False, ()
    evidence = inputs.gate.closure_evidence()
    view = evidence.inspect(closure.source_identity)
    if view.state is not EvidenceState.ACCEPTED or view.record is None:
        raise DecisionRetentionError("Accepted closure evidence unavailable")
    resolved: set[str] = set()
    if retained.closure_discussion_scopes:
        if restoring:
            # The proposal itself is the unresolved attempt. Check its owning
            # generation for input collection only, never for dependent effects.
            source = view.record
            strong = snapshot.accepted_strong_round
            if (
                snapshot.closed
                or snapshot.active_claim
                or snapshot.requires_new_strong_round
                or strong is None
                or (strong.round_id, snapshot.open_epoch, snapshot.finding_set_revision) != (source.round_id, source.open_epoch, source.finding_set_revision)
                or (observed.head_sha, observed.base_sha, observed.contract.identity, observed.policy.identity) != (source.head_sha, source.base_sha, source.contract_identity, source.policy_identity)
                or closure.closure_id != source.closure_id
                or evidence.attempts.latest_published_sequence(number, source.head_sha) != retained.attempt_sequence
            ):
                raise DecisionRetentionError("Deferred discussion target changed")
        else:
            allowed, reason = evidence.dependent_effects_allowed(closure.source_identity, lambda: observed)
            if not allowed or _current_discussion_successor(inputs, view.record) != retained:
                raise DecisionRetentionError(reason or "Closure discussion target changed")
        threads = client.get_pr_review_threads_strict(repository, number)
        resolved = {thread.id for thread in threads if thread.is_resolved is True}
        for thread_id, scope in retained.closure_discussion_scopes.items():
            matches = [thread for thread in threads if thread.id == thread_id]
            if len(matches) != 1 or _closure_discussion_scope(view.record, matches[0]) != scope:
                raise DecisionRetentionError("Closure discussion root changed")
    # Rebuild the same sibling inputs from the spent owner. The unpublished
    # proposal never supplies evidence to the closure binding selector.
    bound = _select_discussion_binding(view.record, retained) if restoring else _closure_discussion_binding(repository, number, inputs, view.record)
    addressed = {item.thread_id for item in bound.thread_dispositions if item.status == "ADDRESSED" and item.evidence.strip() and item.discussion_evidence_digest}
    pending = set(retained.discussion_revalidation_thread_ids)
    if restoring or observer.discussion_changed or not pending <= addressed:
        # A replacement must cover every previously addressed sibling. Supply
        # resolved siblings as review context without scheduling native effects.
        if retained.closure_discussion_scopes:
            return False, tuple(sorted((addressed - pending) & resolved))
        return False, ()
    registered = evidence.attempts.get(ordinary.attempt_id)
    if registered is None or (registered.pr_number, registered.head_sha, registered.sequence) != (number, ordinary.head_sha, ordinary.attempt_sequence):
        raise DecisionRetentionError("Producing ordinary attempt unavailable")
    if (ordinary.head_sha, ordinary.base_sha, ordinary.contract_identity, ordinary.policy_identity) != (inputs.head_sha, inputs.base_sha, inputs.contract.identity, inputs.policy.identity):
        return False, ()
    if (bound.attempt_id, bound.attempt_sequence) != (ordinary.attempt_id, ordinary.attempt_sequence) or evidence.attempts.latest_sequence(number, inputs.head_sha) != ordinary.attempt_sequence:
        return False, ()
    allowed, reason = evidence.dependent_effects_allowed(closure.source_identity, lambda: observed)
    if not allowed:
        raise DecisionRetentionError(reason)
    return True, ()


def _resume_closure_before_admission(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    head_sha: str,
    force: bool,
    actions: List[str],
    processing_status: Optional[ProcessedPRResult],
    config: AutomationConfig,
    deferred_owner: Optional[RetainedDecision] = None,
) -> Tuple[Optional[RetainedClosureResumption], bool]:
    pr_number = int(pr_data["number"])
    guard = _pr_automation_decision(github_client, repo_name, pr_number)
    if not guard.allowed:
        actions.append(guard.reason)
        if processing_status is not None:
            processing_status.outcome = PRProcessingOutcome.BLOCKED if guard.blocked else PRProcessingOutcome.DEFERRED
            processing_status.target_reason = guard.reason
        return None, True
    try:
        retained = EffectiveDecisionStore(repo_name).load(pr_number)
    except Exception as exc:
        reason = f"retained ordinary discussion is unavailable: {exc}"
        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, reason)
        return RetainedClosureResumption(unavailable=True, discussion_unavailable=True, reason=reason), True
    if deferred_owner is not None and retained != deferred_owner:
        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, "Deferred discussion owner changed")
        return None, True
    # Fresh validation has no retained settlement effect, but the established
    # resumption service must still run: it owns accepted-Strong-finding repair,
    # publication recovery, and the other pre-admission gates that are not
    # represented by an effective-decision record.
    if retained is None:
        result = _saved_review_service().resume_before_admission(_saved_review_request(github_client, repo_name, pr_data, head_sha, force, actions, processing_status, config))
        return result.retained_closure, result.stop_processing
    try:
        ordinary = retained.ordinary_correction
        if retained is not None and ordinary is not None and retained.requires_handoff:
            selected = _saved_correction_discussion_changes(github_client, repo_name, pr_number, retained, head_sha, str((pr_data.get("base") or {}).get("sha") or ""))
            if selected:
                _invalidate_retained_discussion_authority(repo_name, pr_number, selected, github_client=github_client)
                return RetainedClosureResumption(revalidate=True, discussion_changed=True, revalidate_thread_ids=selected, reason="the saved correction has new resolved-thread discussion evidence"), False
        bindings = list(retained.prior_discussion_bindings) if retained is not None else []
        if ordinary is not None and not ordinary.requires_strong_policy:
            bindings.append(ordinary)
        for binding in bindings:
            prior = binding.restore()
            try:
                _assert_ordinary_discussion_current(github_client, repo_name, pr_number, prior)
            except _OrdinaryDiscussionChanged:
                selected = tuple(item.thread_id for item in prior.thread_dispositions if item.status == "ADDRESSED")
                _invalidate_retained_discussion_authority(repo_name, pr_number, selected, github_client=github_client)
                return RetainedClosureResumption(revalidate=True, discussion_changed=True, revalidate_thread_ids=selected, reason="the retained ordinary discussion changed"), False
        needs_revalidation = retained.needs_discussion_revalidation
    except Exception as exc:
        reason = f"retained ordinary discussion is unavailable: {exc}"
        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, reason)
        return RetainedClosureResumption(unavailable=True, discussion_unavailable=True, reason=reason), True
    if needs_revalidation:
        try:
            verified, context_ids = _confirmed_marker_binding(github_client, retained, restoring=deferred_owner is not None)
            if verified:
                EffectiveDecisionStore(repo_name).clear_verified_discussion_markers(retained)
            else:
                return (
                    RetainedClosureResumption(
                        revalidate=True,
                        discussion_changed=True,
                        revalidate_thread_ids=tuple(retained.discussion_revalidation_thread_ids),
                        scoped_decision=retained if retained.closure_discussion_scopes else None,
                        discussion_context_ids=context_ids,
                        reason="an unfinished discussion reassessment remains",
                    ),
                    False,
                )
        except _OrdinaryDiscussionChanged as exc:
            return RetainedClosureResumption(revalidate=True, discussion_changed=True, revalidate_thread_ids=tuple(retained.discussion_revalidation_thread_ids), scoped_decision=retained if retained.closure_discussion_scopes else None, reason=str(exc)), False
        except Exception as exc:
            _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, f"Retained discussion verification pending: {exc}")
            return None, True
    # A semantic PASS is retained before its native thread effects.  Until all
    # required thread effects are authoritatively confirmed it is deliberately
    # not a published PASS, but the normalized assessment remains reusable.
    # Re-enter it through the existing retained-result path so duplicate
    # webhooks and restarts retry settlement rather than admit another model.
    settlement_pending = True
    if retained is not None and retained.ordinary_correction is not None:
        try:
            required_ids = {item.thread_id for item in retained.ordinary_correction.restore().thread_dispositions if item.status == "ADDRESSED"}
            observed_threads = github_client.get_pr_review_threads_strict(repo_name, pr_number)
            observed_by_id = {thread.id: thread for thread in observed_threads}
            settlement_pending = any(thread_id not in observed_by_id or not observed_by_id[thread_id].is_resolved for thread_id in required_ids)
        except Exception:
            # Unknown readback must retain the completed assessment and fail
            # closed rather than admit another reviewer.
            settlement_pending = True
    if (
        retained is not None
        and retained.head_sha == head_sha
        and retained.base_sha == str((pr_data.get("base") or {}).get("sha") or "")
        and retained.status == "PASS"
        and retained.next_action == EffectiveNextAction.NONE.value
        and retained.publication == PUBLICATION_PENDING
        and retained.ordinary_correction is not None
        # Strong closure records have a separate accepted-publication recovery
        # path once native settlement is confirmed. Ordinary-only assessments
        # must retain this carrier through publication as well: the Strong path
        # cannot recover them, and resolution does not require a new reviewer.
        and (settlement_pending or not retained.ordinary_correction.requires_strong_policy)
    ):
        ordinary = retained.ordinary_correction
        try:
            target_binding = _ordinary_target_binding(github_client, repo_name, pr_number, ordinary, config)
            if target_binding != (retained.head_sha, retained.base_sha, ordinary.contract_identity, ordinary.policy_identity):
                raise _OrdinaryCorrectionInputsChanged("the retained semantic assessment target changed")
            _assert_ordinary_discussion_current(github_client, repo_name, pr_number, ordinary.restore())
            attempts = AdversarialValidationAttemptRepository(repo_name)
            registered = attempts.get(ordinary.attempt_id)
            if registered is None or (registered.pr_number, registered.head_sha, registered.sequence) != (pr_number, head_sha, ordinary.attempt_sequence):
                raise DecisionRetentionError("the retained semantic assessment attempt is unavailable")
            if attempts.latest_sequence(pr_number, head_sha) != ordinary.attempt_sequence:
                raise _OrdinaryCorrectionInputsChanged("a newer independent assessment exists")
        except _OrdinaryDiscussionChanged:
            selected = tuple(item.thread_id for item in ordinary.restore().thread_dispositions if item.status == "ADDRESSED")
            _invalidate_retained_discussion_authority(repo_name, pr_number, selected, github_client=github_client)
            return RetainedClosureResumption(revalidate=True, discussion_changed=True, revalidate_thread_ids=selected, reason="the retained semantic assessment discussion changed"), False
        except _OrdinaryCorrectionInputsChanged:
            selected = tuple(item.thread_id for item in ordinary.restore().thread_dispositions if item.status == "ADDRESSED")
            _invalidate_retained_discussion_authority(repo_name, pr_number, selected, github_client=github_client)
            return RetainedClosureResumption(revalidate=True, discussion_changed=True, revalidate_thread_ids=selected, reason="the retained semantic assessment inputs changed"), False
        except Exception as exc:
            reason = f"retained semantic assessment authority is unavailable: {exc}"
            _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, reason)
            return RetainedClosureResumption(unavailable=True, reason=reason), True
        return (
            RetainedClosureResumption(
                ordinary_pass_retained=True,
                retained_record=ordinary,
                reason="semantic validation completed; required review-thread settlement or publication is pending",
            ),
            False,
        )
    result = _saved_review_service().resume_before_admission(_saved_review_request(github_client, repo_name, pr_data, head_sha, force, actions, processing_status, config))
    return result.retained_closure, result.stop_processing


def _saved_correction_discussion_changes(github_client: Any, repo_name: str, pr_number: int, retained: RetainedDecision, head_sha: str, base_sha: str) -> Tuple[str, ...]:
    """Select resolved owned correction inputs, never infer closure from resolution.

    Older ordinary corrections may predate a per-thread disposition. Give their
    exact canonical roots one independent assessment; a current bound disposition
    (including STILL_VALID) prevents repeated review of unchanged evidence.
    """
    if retained.ordinary_correction is None or retained.publication != PUBLICATION_CONFIRMED:
        return ()
    from .pr_finding_reconciliation import UnrecordedOrdinaryObservationError, ordinary_observation_owners

    snapshot = CanonicalPRBlockerLedger().get_snapshot("https://api.github.com", repo_name, pr_number, require_retained_state=True)
    result = retained.ordinary_correction.restore()
    blocker_ids = set(retained.blocker_ids)
    if result.findings or result.open_test_oracle_gaps:
        try:
            blocker_ids.update(ordinary_observation_owners(snapshot, repo_name, pr_number, retained.head_sha, retained.base_sha, result, include_closed=True))
        except UnrecordedOrdinaryObservationError:
            # Let the existing publication/legacy exact-root recovery establish
            # missing causal ownership. Ambiguous ownership still fails closed.
            if not blocker_ids:
                return ()
    roots: Set[int] = set()
    for blocker_id in blocker_ids:
        blocker = snapshot.get_blocker(blocker_id)
        if blocker is None:
            raise DecisionRetentionError("Saved correction owner is unavailable")
        if blocker in snapshot.get_open_blockers():
            roots.update(blocker.get_root_comment_ids())
    if not roots:
        return ()
    threads = github_client.get_pr_review_threads_strict(repo_name, pr_number)
    if len({thread.id for thread in threads}) != len(threads):
        raise ValueError("duplicate review-thread identity")
    reviewer = resolve_reviewer_app_identity(repo_name)
    login = controller_author_set_for_client(github_client, repo_name)
    prior = {item.thread_id: item.discussion_evidence_digest for item in result.thread_dispositions}
    selected = []
    for thread in threads:
        if not thread.comments or thread.comments[0].database_id not in roots:
            continue
        if not isinstance(thread.is_resolved, bool) or thread.comments_truncated:
            raise ValueError("saved correction discussion is incomplete")
        if not reviewer.matches_login(thread.comments[0].author_login):
            raise ValueError("saved correction root is not authenticated")
        if thread.is_resolved and ((retained.head_sha, retained.base_sha) != (head_sha, base_sha) or substantive_discussion_digest(thread, login) != prior.get(thread.id)):
            selected.append(thread.id)
    return tuple(sorted(selected))


def _invalidate_retained_discussion_authority(repo_name: str, pr_number: int, thread_ids: Sequence[str], *, github_client: Any = None) -> None:
    """Revoke stale reuse while retaining non-authorizing input identities."""
    store = EffectiveDecisionStore(repo_name)
    retained = store.load(pr_number)
    if retained is None:
        raise DecisionRetentionError("The producing ordinary decision is unavailable")
    if retained.has_uncertain_ordinary_publication:
        raise DecisionRetentionError("Retained ordinary publisher publication is pending; discussion revalidation cannot discard it")
    # Clearing the headline must not erase another thread's producing binding.
    # Convert every retained ADDRESSED source to a non-authorizing input obligation.
    bindings = list(retained.prior_discussion_bindings)
    if retained.ordinary_correction is not None:
        bindings.append(retained.ordinary_correction)
    pending = set(thread_ids).union(retained.discussion_revalidation_thread_ids)
    for binding in bindings:
        pending.update(item.thread_id for item in binding.restore().thread_dispositions if item.status == "ADDRESSED")
    roots: dict[str, int] = {}
    if github_client is not None:
        observed = github_client.get_pr_review_threads_strict(repo_name, pr_number)
        for thread in observed:
            if thread.id in pending:
                if thread.id in roots or not thread.comments or thread.comments_truncated:
                    raise DecisionRetentionError("Retained discussion root is unavailable")
                roots[thread.id] = thread.comments[0].database_id
        if set(roots) != pending:
            raise DecisionRetentionError("Retained discussion root is unavailable")
    ledger = CanonicalPRBlockerLedger()
    snapshot = ledger.get_snapshot("https://api.github.com", repo_name, pr_number, require_retained_state=True)
    for thread_id in sorted(pending):
        candidates = {blocker.blocker_id: blocker for blocker in snapshot.get_blockers_for_alias("github_thread", thread_id)}
        if thread_id in roots:
            candidates.update({blocker.blocker_id: blocker for blocker in snapshot.blockers if roots[thread_id] in blocker.get_root_comment_ids()})
        for blocker in candidates.values():
            if blocker.disposition is BlockerDisposition.VERIFIED_CORRECTION:
                snapshot = ledger.record_transition(
                    api_origin="https://api.github.com",
                    repository=repo_name,
                    pr_number=pr_number,
                    operation_id=f"discussion_stale_{blocker.blocker_id}_{snapshot.ledger_revision}",
                    expected_ledger_revision=snapshot.ledger_revision,
                    blocker_id=blocker.blocker_id,
                    target_disposition=BlockerDisposition.OPEN,
                    evidence="Retained discussion authority requires independent reevaluation",
                    transition_reason="Producing discussion binding was invalidated",
                    reviewed_head_sha=retained.head_sha,
                    reviewed_base_sha=retained.base_sha,
                    review_attempt_id=retained.attempt_id,
                    review_observation_identity=f"discussion_stale_{thread_id}",
                )
    store.update(
        pr_number,
        ordinary_correction=None,
        prior_discussion_bindings=[],
        pending_closure_source_identities=[],
        pending_reconciliation_source_identities=[],
        closure_discussion_scopes={},
        discussion_revalidation_thread_ids=sorted(pending),
        discussion_revalidation_preserves_authority=False,
        next_action=EffectiveNextAction.NONE.value,
    )


def _retain_pending_discussion_revalidation(repo_name: str, pr_number: int, thread_ids: Sequence[str], *, producer: AdversarialValidationAttempt) -> bool:
    """Record bounded follow-up inputs without revoking their producing binding."""
    store = EffectiveDecisionStore(repo_name)
    retained = store.load(pr_number)
    if retained is None:
        return False
    if not producer.attempt_id or (retained.attempt_id, retained.attempt_sequence) != (producer.attempt_id, producer.sequence):
        return False
    return store.add_pending_discussion_markers(retained, thread_ids)


def _repair_strong_findings_before_validation(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    inputs: TwoTierGateInputs,
    actions: List[str],
    processing_status: Optional[ProcessedPRResult],
    config: AutomationConfig,
) -> bool:
    """Deliver accepted exact-head Strong findings before admitting another reviewer."""
    pr_number = int(pr_data["number"])
    retry_not_before = time.time() + 60.0
    try:
        strong_round, _ = _outstanding_strong_round(inputs, pr_number)
        if strong_round is None or strong_round.verdict != VERDICT_FINDINGS or strong_round.head_sha != inputs.head_sha:
            return False
        if inputs.gate.state.snapshot(pr_number).pending_effect:
            published, reason = _consume_pending_two_tier_publication(repo_name, pr_number, inputs, _ClosureTargetObserver(github_client, repo_name, pr_number), github_client=github_client)
            if not published:
                raise RuntimeError(f"Strong finding publication is pending: {reason}")
        bridge, target = _accepted_state_inputs(repo_name, pr_data, inputs.head_sha)
        projection = project_accepted_findings(bridge, target, ())
        records = tuple(record for record in outstanding_records(projection) if record.round_id == strong_round.round_id)
        current_sources = {record.source_identity for record in records}
        # A historical correction awaiting lifecycle closure must not hide new,
        # independently accepted exact-head findings from their repair owner.
        current_identities_readable = projection.complete or (closure_projection_readable(projection) and all(diagnostic.source_identity not in current_sources for diagnostic in projection.diagnostics))
        if not current_identities_readable or not records or any(not record.canonical_blocker_id or record.target_binding != BINDING_CURRENT or record.association == AMBIGUOUS for record in records):
            raise RuntimeError("accepted Strong finding identities are unavailable")
        retained = EffectiveDecisionStore(repo_name).load(pr_number)
        if retained is not None and current_sources <= set(retained.source_identities + retained.pending_closure_source_identities + retained.pending_reconciliation_source_identities) and _corrective_completion_marker(repo_name, pr_data, inputs.head_sha, github_client):
            return False
        current_findings = tuple(finding for finding in inputs.gate.state.snapshot(pr_number).open_findings if finding.finding_id in strong_round.finding_ids)
        implementation_repair = any(not finding.is_regression_gap for finding in current_findings)
        # This is the accepted Strong result's corrective handoff, not a synthesized
        # ordinary verdict. No ordinary attempt or review publication is created.
        EffectiveDecisionStore(repo_name).retain(
            RetainedDecision(
                repository=repo_name,
                pr_number=pr_number,
                head_sha=inputs.head_sha,
                base_sha=inputs.base_sha,
                status="NEEDS_FIX" if implementation_repair else "NEEDS_TESTS",
                next_action=(EffectiveNextAction.IMPLEMENTATION_REPAIR if implementation_repair else EffectiveNextAction.FOCUSED_TEST_REPAIR).value,
                blocker_ids=sorted(record.canonical_blocker_id for record in records),
                source_identities=sorted(record.source_identity for record in records),
                source_revision=projection.source_revision,
                finding_set_revision=projection.finding_set_revision,
                association_revision=projection.ledger_revision,
                reopen_epoch=projection.open_epoch,
                evidence_revision=evidence_revision(projection),
                publication=PUBLICATION_CONFIRMED,
                handoff=HANDOFF_PENDING,
            )
        )
        bodies, blocker_ids = _compose_actionable_feedback(github_client, repo_name, pr_number, records)
        report = "\n\n".join(_render_two_tier_finding(finding) for finding in current_findings)
        result = _send_adversarial_validation_feedback_to_cloud_task(repo_name, pr_data, inputs.head_sha, report, github_client, bodies or (report,), config=config, canonical_blocker_ids=blocker_ids)
        actions.extend(result)
        handoff, wait_reason = _record_handoff_state(repo_name, pr_data, github_client, result)
        retry_not_before = getattr(result, "retry_not_before", None) or retry_not_before
        facts = {
            "effect": "strong-findings-before-validation",
            "examined_head": inputs.head_sha,
            "handoff": handoff,
            "wait_reason": wait_reason,
            "blocker_ids": list(blocker_ids),
            "ordinary_reviewer_admitted": False,
            "route_disposition": getattr(result, "route_disposition", "CLOUD"),
            "local_phase": getattr(result, "local_phase", ""),
            "review_disposition": (ReviewDisposition.CORRECTIVE_HANDOFF if handoff == HANDOFF_DISPATCHED else ReviewDisposition.CORRECTION_WAITING).value,
        }
        outcome = Outcome.ACCEPTED_HANDOFF if handoff == HANDOFF_DISPATCHED else Outcome.DEFERRED
    except Exception as exc:
        facts = {"effect": "strong-findings-before-validation", "examined_head": inputs.head_sha, "reason": str(exc), "ordinary_reviewer_admitted": False, "review_disposition": ReviewDisposition.CORRECTION_WAITING.value}
        outcome = Outcome.DEFERRED
        actions.append(f"Strong finding correction for PR #{pr_number} is deferred: {exc}")
    actions.append(f"Strong audit findings for PR #{pr_number} require completed correction before adversarial validation")
    _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", outcome, facts)
    actions.quota_deferred = True  # type: ignore[attr-defined]
    actions.retry_not_before = retry_not_before  # type: ignore[attr-defined]
    if processing_status is not None:
        processing_status.outcome = PRProcessingOutcome.DEFERRED
        processing_status.retry_not_before = actions.retry_not_before  # type: ignore[attr-defined]
    return True


TWO_TIER_REVIEW_DESTINATION = "github-reviewer-app:threads-v1"


def _strong_finding_marker(publication_identity: str, finding_id: str) -> str:
    return f"<!-- auto-coder-two-tier-finding:v1:{publication_identity}:{hashlib.sha256(finding_id.encode()).hexdigest()} -->"


def _render_two_tier_finding(finding: Finding) -> str:
    sections = []
    sections.append(
        f"### {finding.finding_id}\n\n"
        f"**Requirements:** {', '.join(finding.requirement_ids)}  \n"
        f"**Status:** {finding.status}  \n"
        f"**Affected boundary:** {finding.affected_boundary}\n\n"
        f"**Scenario:** {finding.counterexample}\n\n"
        f"**Expected:** {finding.expected_behavior}\n\n"
        f"**Actual:** {finding.actual_behavior}\n\n"
        f"**Evidence:** {finding.evidence}\n\n"
        f"**Impact:** {finding.material_consequence}\n\n"
        f"**Regression scenario:** {finding.focused_regression_scenario}\n\n"
    )
    if finding.is_regression_gap:
        sections.append(f"**Incorrect implementation admitted by tests:** {finding.plausible_incorrect_implementation}\n\n" f"**Why tests admit it:** {finding.why_tests_admit_it}\n\n")
    if finding.disposition_evidence:
        sections.append(f"**Disposition evidence:** {finding.disposition_evidence}\n\n")
    return "".join(sections)


def _render_two_tier_review(payload: AcceptedReviewPayload) -> str:
    """Render the review summary; strong findings are separate root threads."""
    title = "Strong audit" if payload.mode == "STRONG_AUDIT" else "Ordinary closure"
    marker = f"<!-- auto-coder-two-tier-review:v1:{payload.identity} -->"
    attempt = payload.ordinary_attempt_sequence or payload.attempt
    source = f"Source: retained ordinary attempt `{payload.ordinary_attempt_id}`; reviewer `{payload.ordinary_reviewer}`; " f"evaluated head `{payload.target_head}`; consumed without an additional model execution.  \n" if payload.ordinary_attempt_id else ""
    if payload.mode == "STRONG_AUDIT":
        readable_findings = f"{len(payload.findings)} actionable finding thread(s) are attached to this review.\n\n" if payload.findings else "No findings.\n\n"
    else:
        readable_findings = "".join(_render_two_tier_finding(finding) for finding in payload.findings)
    return (
        f"{marker}\n## {title} evidence (attempt {attempt})\n\n"
        f"Verdict: **{payload.verdict}**  \n"
        f"Target head: `{payload.target_head}`  \n"
        f"Round: `{payload.round_id}`  \n"
        f"{source}\n"
        f"{readable_findings}"
        "<details><summary>Exact accepted payload</summary>\n\n"
        f"```json\n{payload.canonical_json()}\n```\n\n</details>"
    )


class _GitHubReviewEffectTransport:
    """Authenticated GitHub adapter for one exact review publication."""

    def __init__(self, reviewer: GitHubAppReviewer, payload: AcceptedReviewPayload, authorize: Callable[[], bool]):
        self.reviewer = reviewer
        self.payload = payload
        self.authorize = authorize
        self.body = _render_two_tier_review(payload)
        self.comments = (
            tuple(
                ExactReviewComment(
                    body=_strong_finding_marker(payload.identity, finding.finding_id) + "\n" + _render_two_tier_finding(finding),
                    evidence=finding.evidence,
                )
                for finding in payload.findings
            )
            if payload.mode == "STRONG_AUDIT"
            else ()
        )

    def send(self, operation: EffectOperation) -> EffectAttempt:
        result = self.reviewer.publish_exact_pr_review(
            self.payload.repository,
            self.payload.pr_number,
            self.payload.target_head,
            self.body,
            self.authorize,
            comments=self.comments,
        )
        if result.success:
            return EffectAttempt(CONFIRMED, result.event)
        if result.reason == "Review authority is no longer current":
            return EffectAttempt(REJECTED, reason=result.reason)
        return EffectAttempt(UNCERTAIN, reason=result.reason)

    def reconcile(self, operation: EffectOperation) -> EffectAttempt:
        result = self.reviewer.find_exact_pr_review(
            self.payload.repository,
            self.payload.pr_number,
            self.payload.target_head,
            self.body,
            comments=self.comments,
        )
        if result.success:
            return EffectAttempt(CONFIRMED, result.event)
        # A completed authenticated listing positively establishes absence;
        # an unavailable listing remains uncertain and cannot authorize replay.
        if result.reason == "Exact authenticated review was not found":
            return EffectAttempt(REJECTED, reason=result.reason)
        return EffectAttempt(UNCERTAIN, reason=result.reason)


def _retain_accepted_finding_roots(repo_name: str, pr_number: int, inputs: TwoTierGateInputs, reviewer: GitHubAppReviewer, published_head_sha: str) -> None:
    """Best-effort retention of accepted-finding canonical identities and native roots.

    A failure leaves the accepted finding intact; the next ordinary review's
    bridge read reconstructs the association from the owning stores.
    """
    try:
        bridge = AcceptedFindingBridge(inputs.gate.state, CanonicalPRBlockerLedger())
        target = ProjectionTarget(repository=repo_name, pr_number=pr_number, head_sha=inputs.head_sha, base_sha=inputs.base_sha, contract_identity=inputs.contract.identity, policy_identity=inputs.policy.identity)
        projection = bridge.project(target, reviewer.observe_authenticated_review_roots(repo_name, pr_number, published_head_sha))
        if not projection.complete:
            logger.warning(f"Accepted-finding projection for PR #{pr_number} is incomplete after publication: {[d.code for d in projection.diagnostics]}")
    except Exception as exc:
        logger.warning(f"Accepted-finding association after publication failed for PR #{pr_number}: {exc}")


class _GitHubClosureThreadTransport:
    """Resolve an exact authenticated root using accepted closure evidence."""

    def __init__(self, client: GitHubClient, payload: AcceptedReviewPayload, thread: ReviewThread, finding: Finding, discussion_digest: str, authorize: Callable[[], bool], new_effect_authorizer: Optional[Callable[[], bool]] = None):
        self.client = client
        self.payload = payload
        self.thread = thread
        self.finding = finding
        self.discussion_digest = discussion_digest
        self.authorize = authorize
        self.new_effect_authorizer = new_effect_authorizer or (lambda: True)

    def _receipt_key(self, root_id: int) -> str:
        key_material = json.dumps(
            [self.payload.repository.casefold(), self.payload.pr_number, self.thread.id, root_id, self.payload.target_head, self.payload.base_sha, self.payload.contract_identity, self.finding.finding_id, self.payload.finding_set_revision],
            separators=(",", ":"),
        )
        return hashlib.sha256(key_material.encode()).hexdigest()

    def _discussion_refusal(self) -> Optional[EffectAttempt]:
        """Only a complete observation can establish missing or stale proof."""
        try:
            if self._discussion_is_current():
                return None
            changed = False
        except _OrdinaryDiscussionChanged:
            changed = True
        except Exception as exc:
            return EffectAttempt(UNCERTAIN, reason=f"Review-thread discussion authority unavailable: {exc}")
        try:
            if changed:
                _invalidate_retained_discussion_authority(self.payload.repository, self.payload.pr_number, (self.thread.id,))
            else:
                # An omitted root does not disprove its siblings' retained evidence.
                producer = AdversarialValidationAttempt(self.payload.ordinary_attempt_id, self.payload.ordinary_attempt_sequence)
                _retain_pending_discussion_revalidation(self.payload.repository, self.payload.pr_number, (self.thread.id,), producer=producer)
        except DecisionRetentionError as exc:
            return EffectAttempt(UNCERTAIN, reason=str(exc))
        return EffectAttempt(UNCERTAIN, reason="Validated review-thread discussion is missing or changed")

    def _discussion_is_current(self) -> bool:
        expected = self.discussion_digest
        threads = self.client.get_pr_review_threads_strict(self.payload.repository, self.payload.pr_number)
        matches = [thread for thread in threads if thread.id == self.thread.id]
        if len(matches) != 1 or not isinstance(matches[0].is_resolved, bool) or matches[0].comments_truncated or not matches[0].comments or matches[0].comments[0] != self.thread.comments[0]:
            raise ValueError("Exact finding discussion is unavailable")
        login = controller_author_set_for_client(self.client, self.payload.repository)
        actual = substantive_discussion_digest(matches[0], login)
        if expected and actual == expected:
            return True
        # Keep the immutable publication/effect identity. A later, actually
        # retained independent decision may refresh the dependency binding,
        # but a bare PASS or a newly computed digest cannot do so.
        metadata = _strict_pull_request_target(self.client, self.payload.repository, self.payload.pr_number)
        inputs = _two_tier_gate_inputs(self.client, self.payload.repository, metadata)
        if inputs is None or (inputs.head_sha, inputs.base_sha, inputs.contract.identity, inputs.policy.identity) != (self.payload.target_head, self.payload.base_sha, self.payload.contract_identity, self.payload.policy_identity):
            raise ValueError("Closure target or accepted evidence is unavailable")
        closure = inputs.gate.state.snapshot(self.payload.pr_number).accepted_closure
        if closure is None or closure.closure_id != self.payload.round_id or not closure.source_identity:
            raise ValueError("Closure target or accepted evidence is unavailable")
        view = inputs.gate.closure_evidence().inspect(closure.source_identity)
        if view.record is None or view.state is not EvidenceState.ACCEPTED:
            raise ValueError("Closure target or accepted evidence is unavailable")
        bound = _closure_discussion_binding(self.payload.repository, self.payload.pr_number, inputs, view.record)
        original = bound.attempt_sequence <= view.record.attempt_sequence
        if original and expected:
            raise _OrdinaryDiscussionChanged("The original finding discussion changed")
        _assert_ordinary_discussion_current(self.client, self.payload.repository, self.payload.pr_number, bound)
        if not expected:
            # A bare successor may omit a valid sibling. It cannot replace
            # that sibling's evidence, but it can carry a missing input.
            source = view.record
            retained = _current_discussion_successor(inputs, source)
            if retained is None or retained.ordinary_correction is None:
                if original:
                    return False
                raise ValueError("Current published discussion successor is unavailable")
            successor = retained.ordinary_correction.restore()
            if not original and successor != bound:
                raise ValueError("Current published discussion successor changed")
            # The immutable effect still belongs to its original producer. Only
            # attach input selection to the exact published successor we read.
            if (
                successor.allows_auto_merge
                and not any(item.thread_id == self.thread.id for item in successor.thread_dispositions)
                and (source.repository, source.pr_number, source.source_id, source.closure_id) == (self.payload.repository, self.payload.pr_number, closure.source_identity, self.payload.round_id)
                and (source.attempt_id, source.attempt_sequence) == (self.payload.ordinary_attempt_id, self.payload.ordinary_attempt_sequence)
                and [item.status for item in source.dispositions if item.finding_id == self.finding.finding_id] == [self.finding.status]
                and (not retained.discussion_revalidation_thread_ids or retained.discussion_revalidation_preserves_authority)
                and self.authorize()
                and self.new_effect_authorizer()
            ):
                EffectiveDecisionStore(source.repository).add_pending_discussion_markers(retained, (self.thread.id,), closure_scope=_closure_discussion_scope(source, matches[0]))
        return not original and any(item.thread_id == self.thread.id and item.status == "ADDRESSED" and item.evidence.strip() and item.discussion_evidence_digest == actual for item in bound.thread_dispositions)

    def reconcile(self, operation: EffectOperation) -> EffectAttempt:
        try:
            with controller_authority_scope(self.client, self.payload.repository):
                return self._reconcile(operation)
        except ControllerIdentityHistoryError as exc:
            return EffectAttempt(UNCERTAIN, reason=str(exc))

    def _reconcile(self, operation: EffectOperation) -> EffectAttempt:
        threads = self.client.get_pr_review_threads_strict(self.payload.repository, self.payload.pr_number)
        matches = [thread for thread in threads if thread.id == self.thread.id and thread.comments and thread.comments[0].database_id == self.thread.comments[0].database_id and thread.comments[0].body == self.thread.comments[0].body]
        if len(matches) != 1:
            return EffectAttempt(UNCERTAIN, reason="Exact finding thread could not be observed")
        if matches[0].is_resolved:
            refusal = self._discussion_refusal()
            if refusal is not None:
                return refusal
            root_id = self.thread.comments[0].database_id
            if root_id is None:
                return EffectAttempt(UNCERTAIN, reason="Finding root identity is unavailable")
            with closure_receipt_lock(self.payload.repository, self.payload.pr_number):
                observation = observe_closure_receipt(self.client, self.payload.repository, self.payload.pr_number, self.thread.id, root_id)
                receipt = observation.receipt
                if receipt is None:
                    return EffectAttempt(CONFIRMED, self.thread.id)
                prior_author = observation.author_set is not None and observation.author_set.classify(observation.publisher_account_id, observation.publisher_login, relevant=True) is ControllerAttribution.PRIOR
                if receipt.validated_head_sha != self.payload.target_head or (prior_author and receipt.operation_key != self._receipt_key(root_id)):
                    return EffectAttempt(UNCERTAIN, reason="Resolved receipt belongs to another head or historical operation")
                if receipt.phase == "PENDING" and receipt.operation_key == self._receipt_key(root_id) and self.authorize():
                    observation = put_receipt(self.client, observation, replace(receipt, phase="RESOLVED"))
                    receipt = observation.receipt
                if receipt is None or receipt.phase != "RESOLVED":
                    return EffectAttempt(UNCERTAIN, reason="Resolved thread receipt requires reconciliation")
                return EffectAttempt(CONFIRMED, self.thread.id)
        return EffectAttempt(REJECTED, reason="Exact finding thread remains unresolved")

    def send(self, operation: EffectOperation) -> EffectAttempt:
        try:
            with controller_authority_scope(self.client, self.payload.repository):
                return self._send(operation)
        except ControllerIdentityHistoryError as exc:
            return EffectAttempt(UNCERTAIN, reason=str(exc))

    def _send(self, operation: EffectOperation) -> EffectAttempt:
        observed = self.reconcile(operation)
        if observed.status != REJECTED:
            return observed
        if not self.authorize() or not self.new_effect_authorizer():
            return EffectAttempt(REJECTED, reason="Closure authority is no longer current")
        refusal = self._discussion_refusal()
        if refusal is not None:
            return refusal
        root_id = self.thread.comments[0].database_id
        if root_id is None:
            return EffectAttempt(REJECTED, reason="Finding root identity is unavailable")
        # Use the same authenticated, reusable receipt as ordinary thread
        # closure. A status-shaped comment is substantive discussion, not a
        # receipt, and must never be silently removed from the binding.
        receipt = ClosureReceipt(
            repository=self.payload.repository,
            pr_number=self.payload.pr_number,
            thread_id=self.thread.id,
            root_comment_database_id=root_id,
            operation_key=self._receipt_key(root_id),
            validated_head_sha=self.payload.target_head,
            rationale=f"Independently validated {self.finding.status}.",
            evidence=self.finding.disposition_evidence,
        )
        with closure_receipt_lock(self.payload.repository, self.payload.pr_number):
            registry = StaleReviewThreadRegistry()
            pending_recovery = set(registry.pending_for_pr(self.payload.repository, self.payload.pr_number)) | set(registry.marker_cleanup_pending_for_pr(self.payload.repository, self.payload.pr_number)) | set(registry.rollback_transitions_for_pr(self.payload.repository, self.payload.pr_number))
            if self.thread.id in pending_recovery:
                return EffectAttempt(REJECTED, reason="Prior rollback recovery must complete before another closure")
            observation = observe_closure_receipt(self.client, self.payload.repository, self.payload.pr_number, self.thread.id, root_id)
            prior = observation.receipt
            if prior is not None and prior.phase in {"PENDING", "ROLLBACK_REQUIRED"} and prior.operation_key != receipt.operation_key:
                return EffectAttempt(REJECTED, reason="A prior closure receipt requires reconciliation")
            if not self.new_effect_authorizer():
                return EffectAttempt(REJECTED, reason="PR automation is stopped or its authority is unavailable")
            observation = put_receipt(self.client, observation, receipt)
            if not self.authorize() or not self.new_effect_authorizer():
                return EffectAttempt(REJECTED, reason="Closure authority changed before resolution")
            refusal = self._discussion_refusal()
            if refusal is not None:
                put_receipt(self.client, observation, replace(receipt, phase="ROLLED_BACK"))
                return refusal
            self.client.resolve_review_thread(self.thread.id)
            if not self.authorize():
                registry = StaleReviewThreadRegistry()
                registry.record_rollback_transition(self.payload.repository, self.payload.pr_number, self.thread.id, root_id, receipt_operation_key=receipt.operation_key)
                self.client.unresolve_review_thread(self.thread.id)
                put_receipt(self.client, observation, replace(receipt, phase="ROLLED_BACK"))
                assert_active_controller_authority()
                registry.clear(self.payload.repository, self.thread.id)
                return EffectAttempt(REJECTED, reason="Closure authority changed during resolution; thread reopened")
            put_receipt(self.client, observation, replace(receipt, phase="RESOLVED"))
            return EffectAttempt(CONFIRMED, self.thread.id)


def _consume_closure_thread_resolutions(
    payload: AcceptedReviewPayload, addressed: dict[str, str], strong: StrongAuditRound, reviewer: GitHubAppReviewer, executor: ReviewEffectExecutor, authorize: Callable[[], bool], client: GitHubClient, new_effect_authorizer: Optional[Callable[[], bool]] = None
) -> Tuple[bool, str]:
    """Finish accepted FIXED/INVALID roots before acknowledging closure effects."""

    def unavailable(reason: str) -> Tuple[bool, str]:
        _record_pr_stage(payload.pr_number, "pr.review-thread-closure", f"pr#{payload.pr_number} review-thread closure", Outcome.BLOCKED, {"examined_head": payload.target_head, "effect": "accepted-ordinary-closure", "reason": reason})
        return False, reason

    publications = executor.repository.confirmed_strong_publications(payload.pr_number, strong.round_id)
    if len(publications) != 1:
        return unavailable("exact strong finding publication is unavailable")
    publication_identity = publications[0].payload_identity
    observation = reviewer.observe_authenticated_review_roots(payload.repository, payload.pr_number, strong.head_sha)
    if not observation.complete:
        return unavailable(observation.reason or "authenticated finding roots are unavailable")
    threads = client.get_pr_review_threads_strict(payload.repository, payload.pr_number)
    confirmed = 0
    unfinished = []
    for finding in payload.findings:
        if finding.origin_round_id != strong.claim_id:
            continue
        if finding.status not in {"FIXED", "INVALID"} or finding.disposition_head_sha != payload.target_head or not finding.disposition_evidence.strip():
            unfinished.append({"thread_id": "", "phase": "disposition", "reason": f"Accepted closure evidence for {finding.finding_id} is unavailable"})
            continue
        marker = _strong_finding_marker(publication_identity, finding.finding_id)
        roots = [root for root in observation.roots if root.authenticated and root.body.startswith(marker)]
        matches = [thread for thread in threads if thread.comments and any(thread.comments[0].database_id == root.comment_id and thread.comments[0].body == root.body for root in roots)]
        if len(roots) != 1 or len(matches) != 1 or matches[0].comments_truncated:
            unfinished.append({"thread_id": matches[0].id if len(matches) == 1 else "", "phase": "root-identity", "reason": f"Exact root for {finding.finding_id} is unavailable"})
            continue
        thread = matches[0]
        transport = _GitHubClosureThreadTransport(client, payload, thread, finding, addressed.get(thread.id, ""), authorize, new_effect_authorizer)
        try:
            with controller_authority_scope(client, payload.repository):
                operation = executor.apply(payload, "finding-thread-resolution", f"github-thread:{thread.id}", transport, authorize)
                observed = transport.reconcile(operation) if operation.status == CONFIRMED else None
        except ControllerIdentityHistoryError as exc:
            unfinished.append({"thread_id": thread.id, "phase": "controller-authority", "reason": str(exc)})
            continue
        if operation.status == CONFIRMED and observed is not None and observed.status == CONFIRMED:
            confirmed += 1
        else:
            unfinished.append({"thread_id": thread.id, "phase": "effect-confirmation", "reason": observed.reason if observed is not None else operation.reason or operation.status})
    _record_pr_stage(
        payload.pr_number,
        "pr.review-thread-closure",
        f"pr#{payload.pr_number} review-thread closure",
        Outcome.BLOCKED if unfinished else Outcome.COMPLETED,
        {"confirmed_count": confirmed, "unfinished_count": len(unfinished), "unfinished": unfinished, "examined_head": payload.target_head, "effect": "accepted-ordinary-closure"},
    )
    return not unfinished, "accepted finding thread resolution confirmed" if not unfinished else "accepted finding thread resolution remains unfinished"


def _consume_pending_two_tier_publication(repo_name: str, pr_number: int, inputs: TwoTierGateInputs, observe: Optional[Callable[[], ObservedTarget]] = None, *, github_client: Optional[GitHubClient] = None) -> Tuple[bool, str]:
    """Publish only a current, durably accepted two-tier result and acknowledge it.

    A closure publication also requires the closure source's ordinary-attempt
    authority (``observe`` supplies the authoritative current target; by default
    the processing pass's own target). A lapsed authority defers the effect
    before any transport work, leaving the accepted closure and any uncertain
    receipt intact for the same pending effect to resume.
    """
    snapshot = inputs.gate.state.snapshot(pr_number)
    strong = snapshot.accepted_strong_round
    if strong is None or not snapshot.pending_effect:
        return False, "no accepted review publication is pending"
    closure_sequence = None
    if snapshot.pending_effect == "CLOSURE_PUBLICATION":
        closure = snapshot.accepted_closure
        if closure is None:
            return False, "accepted closure payload is unavailable"
        ordinary_attempt_id, ordinary_attempt_sequence, ordinary_reviewer = "", 0, ""
        addressed: dict[str, str] = {}
        discussion_evidence: tuple[tuple[str, str], ...] = ()
        if closure.source_identity:
            # The publication is derived from the retained ordinary source and
            # names its real attempt and reviewer; it never implies a model run.
            view = inputs.gate.closure_evidence().inspect(closure.source_identity)
            if view.record is None:
                return False, "the retained ordinary source of the accepted closure is unavailable; publication was not started"
            ordinary_attempt_id, ordinary_attempt_sequence, ordinary_reviewer = view.record.attempt_id, view.record.attempt_sequence, view.record.reviewer_provenance
            retained_result = restore_ordinary_result(view.record)
            # Preserve the immutable payload identity even for older results
            # containing non-authorizing dispositions.
            discussion_evidence = tuple((item.thread_id, item.discussion_evidence_digest) for item in retained_result.thread_dispositions if item.thread_id and item.discussion_evidence_digest)
            addressed = {item.thread_id: item.discussion_evidence_digest for item in retained_result.thread_dispositions if item.status == "ADDRESSED" and item.evidence.strip() and item.discussion_evidence_digest}
            # Bind the transport's final authorization to the same attempt history.
            closure_sequence = inputs.gate.closure_evidence().attempts.latest_sequence(pr_number, inputs.head_sha)
            authorized, authority_reason = inputs.gate.closure_evidence().dependent_effects_allowed(closure.source_identity, observe or (lambda: ObservedTarget(inputs.head_sha, inputs.base_sha, inputs.contract, inputs.policy)))
            if not authorized:
                return False, f"closure publication is deferred until its ordinary-attempt authority is current: {authority_reason}"
        payload = AcceptedReviewPayload.closure(
            repo_name,
            pr_number,
            strong,
            closure,
            snapshot.findings,
            ordinary_attempt_id,
            ordinary_attempt_sequence,
            ordinary_reviewer,
            discussion_evidence,
        )
    else:
        payload = AcceptedReviewPayload.strong(repo_name, pr_number, strong, snapshot.findings)

    def is_current() -> bool:
        current = inputs.gate.state.snapshot(pr_number)
        return bool(
            not current.closed
            and current.open_epoch == payload.open_epoch
            and current.accepted_strong_round is not None
            and current.accepted_strong_round.round_id == strong.round_id
            and current.finding_set_revision == payload.finding_set_revision
            and current.pending_effect == snapshot.pending_effect
            and (payload.mode != "ORDINARY_CLOSURE" or (current.accepted_closure is not None and current.accepted_closure.closure_id == payload.round_id))
        )

    def authorize_new_effect() -> bool:
        client = github_client or GitHubClient.get_instance()
        if not is_current() or not _pr_automation_decision(client, repo_name, pr_number).allowed:
            return False
        return closure_sequence is None or inputs.gate.closure_evidence().attempts.latest_sequence(pr_number, inputs.head_sha) == closure_sequence

    try:
        reviewer = GitHubAppReviewer(load_reviewer_app_config(repo_name=repo_name))
    except Exception:
        return False, "configured reviewer identity is unavailable; publication was not started"
    executor = ReviewEffectExecutor(ReviewEffectRepository(repo_name))
    operation = executor.apply(
        payload,
        "review-publication",
        TWO_TIER_REVIEW_DESTINATION,
        _GitHubReviewEffectTransport(reviewer, payload, authorize_new_effect),
        is_current,
    )
    if operation.status != CONFIRMED:
        return False, f"publication {operation.status.lower()}: {operation.reason or 'awaiting the reservation owner'}"
    if payload.mode == "ORDINARY_CLOSURE":

        def authorize_closure() -> bool:
            if not is_current() or client.get_pull_request_head_sha_strict(repo_name, pr_number) != payload.target_head:
                return False
            current_closure = inputs.gate.state.snapshot(pr_number).accepted_closure
            if current_closure is not None and current_closure.source_identity:
                allowed, _ = inputs.gate.closure_evidence().dependent_effects_allowed(current_closure.source_identity, observe or (lambda: ObservedTarget(payload.target_head, inputs.base_sha, inputs.contract, inputs.policy)))
                return allowed
            return True

        try:
            client = github_client or GitHubClient.get_instance()
            resolved, reason = _consume_closure_thread_resolutions(payload, addressed, strong, reviewer, executor, authorize_closure, client, authorize_new_effect)
            if resolved and not authorize_closure():
                _record_pr_stage(pr_number, "pr.review-thread-closure", f"pr#{pr_number} review-thread closure", Outcome.BLOCKED, {"examined_head": payload.target_head, "effect": "accepted-ordinary-closure", "reason": "Closure authority changed before acknowledgement"})
                return False, "closure authority changed before acknowledgement"
        except Exception as exc:
            _record_pr_stage(pr_number, "pr.review-thread-closure", f"pr#{pr_number} review-thread closure", Outcome.BLOCKED, {"examined_head": payload.target_head, "effect": "accepted-ordinary-closure", "reason": f"Accepted finding thread resolution is unavailable: {exc}"})
            return False, f"accepted finding thread resolution is unavailable: {exc}"
        if not resolved:
            return False, reason
        inputs.gate.state.acknowledge_closure_publication(pr_number, payload.round_id)
    else:
        inputs.gate.state.acknowledge_publication(pr_number, payload.round_id)
        _retain_accepted_finding_roots(repo_name, pr_number, inputs, reviewer, strong.head_sha)
    return True, f"confirmed authenticated {payload.mode} publication receipt {operation.receipt}"


@dataclass(frozen=True)
class CodexReviewState:
    """State of the latest Codex GitHub review summary for a pull request."""

    present: bool = False
    completed: bool = False
    lookup_error: Optional[str] = None


@dataclass(frozen=True)
class CodexCloudFeedbackResult:
    """Outcome of requesting CI-failure repair from an existing cloud task."""

    delivered: bool = False
    retryable: bool = False
    actions: Tuple[str, ...] = ()
    deferred: bool = False


@dataclass(frozen=True)
class CloudConflictDelegationResult:
    """Outcome of routing a merge conflict to an existing cloud session."""

    delegated: bool = False
    reason: str = ""
    accepted_action: str = ""
    deferred: bool = False
    retry_not_before: Optional[float] = None
    provider: str = ""
    task_id: str = ""
    attempt_started: bool = False
    receipt_identity: str = ""

    def __bool__(self) -> bool:
        return self.delegated


def _repair_request(
    repo_name: str,
    pr_data: Dict[str, Any],
    kind: RepairKind,
    origin: RepairOrigin,
    *,
    owner_identity: str = "",
    local_origin: str = "",
) -> PRRepairRequest:
    """Capture the immutable repair target before entering an effect owner."""
    return PRRepairRequest(
        repository=repo_name,
        pr_number=int(pr_data["number"]),
        head_sha=str(pr_data.get("head", {}).get("sha") or pr_data.get("head_sha") or ""),
        kind=kind,
        origin=origin,
        owner_identity=owner_identity,
        local_origin=local_origin,
    )


def _dispatch_codex_ci_failure_repair(
    repo_name: str,
    pr_data: Dict[str, Any],
    failed_checks: List[Dict[str, Any]],
    config: AutomationConfig,
    github_client: Any,
    *,
    force: bool,
) -> PRRepairResult:
    resolution = _resolve_cloud_task_origin(repo_name, pr_data, github_client)
    task_id = resolution.origin.task_id if resolution.origin is not None else (_resolve_codex_cloud_task_id(repo_name, pr_data, github_client) or "")
    request = _repair_request(
        repo_name,
        pr_data,
        RepairKind.CI_FAILURE,
        RepairOrigin.CODEX_CLOUD if task_id else RepairOrigin.UNKNOWN,
        owner_identity=task_id,
    )

    def execute(_request: PRRepairRequest) -> PRRepairResult:
        produced = _send_codex_cloud_error_feedback(repo_name, pr_data, failed_checks, config, github_client, force=force)
        if produced.delivered:
            return PRRepairResult(
                RepairDisposition.ACCEPTED_OR_UNCERTAIN,
                produced.actions,
            )
        if produced.deferred:
            return PRRepairResult(RepairDisposition.DEFERRED, produced.actions, reason=produced.actions[-1] if produced.actions else "repair was deferred")
        disposition = RepairDisposition.FAILED if produced.retryable else RepairDisposition.REFUSED
        return PRRepairResult(disposition, produced.actions, reason=produced.actions[-1] if produced.actions else "repair was not started")

    return dispatch_pr_repair(request, execute)


def _dispatch_cloud_conflict_repair(
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Any,
    *,
    resolved_origin: Optional["CloudTaskOrigin"] = None,
) -> PRRepairResult:
    legacy_origin = None if resolved_origin is not None else _resolve_cloud_conflict_origin(repo_name, pr_data, github_client)
    if resolved_origin is None and legacy_origin is None:
        provider = ""
        request = _repair_request(repo_name, pr_data, RepairKind.MERGE_CONFLICT, RepairOrigin.UNKNOWN)
    else:
        if resolved_origin is not None:
            client, task_id = resolved_origin.client, resolved_origin.task_id
        else:
            assert legacy_origin is not None
            client, task_id = legacy_origin
        provider = resolved_origin.provider if resolved_origin is not None else str(getattr(client, "backend_name", "") or ("codex-cloud" if task_id.startswith("task_e_") else ""))
        request_origin = RepairOrigin.CODEX_CLOUD if provider == "codex-cloud" else RepairOrigin.CLAUDE_ROUTINE if provider == "claude-routine" else RepairOrigin.UNKNOWN
        request = _repair_request(repo_name, pr_data, RepairKind.MERGE_CONFLICT, request_origin, owner_identity=task_id)

    def execute(_request: PRRepairRequest) -> PRRepairResult:
        produced = _delegate_cloud_merge_conflict_repair_result(
            repo_name,
            pr_data,
            github_client,
            resolved_origin=(client, task_id) if resolved_origin is not None else legacy_origin,
            resolved_provider=provider,
        )
        actions = (produced.accepted_action,) if produced.accepted_action else ()
        if produced.deferred:
            return PRRepairResult(RepairDisposition.DEFERRED, actions, produced.reason, retry_not_before=produced.retry_not_before)
        if produced.delegated:
            return PRRepairResult(
                RepairDisposition.ACCEPTED_OR_UNCERTAIN,
                actions,
                produced.reason,
                attempt_started=produced.attempt_started,
                receipt_state=RepairFactState.AVAILABLE if produced.receipt_identity else RepairFactState.UNKNOWN,
                receipt=produced.receipt_identity,
            )
        if produced.receipt_identity or produced.task_id or produced.provider:
            return PRRepairResult(
                RepairDisposition.DEFERRED,
                actions,
                produced.reason,
                attempt_started=produced.attempt_started,
                receipt_state=RepairFactState.AVAILABLE if produced.receipt_identity else RepairFactState.UNKNOWN,
                receipt=produced.receipt_identity,
                retry_not_before=produced.retry_not_before,
            )
        return PRRepairResult(RepairDisposition.REFUSED, actions, produced.reason)

    base_ref = str(pr_data.get("base", {}).get("ref") or pr_data.get("base_branch") or "")
    execution_request = BaseUpdateExecutionRequest(
        repo_name,
        int(pr_data["number"]),
        str(pr_data.get("head", {}).get("sha") or pr_data.get("head_sha") or ""),
        base_ref,
        request.origin.value,
    )
    service = BaseUpdateConflictExecutionService()
    return service.execute_conflict_repair(execution_request, lambda: dispatch_pr_repair(request, execute))


def _dispatch_local_repair(
    request: PRRepairRequest,
    operation: Callable[[], PRRepairResult],
) -> PRRepairResult:
    """Run one existing synchronous local producer through the typed boundary."""
    return dispatch_pr_repair(request, lambda _request: operation())


def _dispatch_local_ci_failure_repair(
    repo_name: str,
    pr_data: Dict[str, Any],
    operation: Callable[[], LocalCIRepairResult],
) -> PRRepairResult:
    """Execute the selected local CI service and retain its typed evidence."""
    request = _repair_request(
        repo_name,
        pr_data,
        RepairKind.CI_FAILURE,
        RepairOrigin.LOCAL,
        local_origin="synchronous-local-ci-repair",
    )

    def execute() -> PRRepairResult:
        produced = operation()

        if produced.repair_result is not None:
            # Optional base update/conflict execution already classified the
            # effect.  Preserve that authority while replacing its partial
            # action stream with the enclosing CI executor's complete stream.
            return replace(
                produced.repair_result,
                actions=produced.actions,
                retry_not_before=(produced.retry_not_before if produced.retry_not_before is not None else produced.repair_result.retry_not_before),
            )

        def result(disposition: RepairDisposition, reason: str = "") -> PRRepairResult:
            return PRRepairResult(
                disposition=disposition,
                actions=produced.actions,
                reason=reason,
                attempt_started=produced.attempt_started,
                resulting_head_state=RepairFactState.AVAILABLE if produced.candidate_head else RepairFactState.UNKNOWN,
                resulting_head=produced.candidate_head,
                synchronization_state=RepairFactState.AVAILABLE if produced.synchronized is not None else RepairFactState.UNKNOWN,
                synchronized=produced.synchronized is True,
                retry_not_before=produced.retry_not_before,
                repository=repo_name,
                pr_number=int(pr_data["number"]),
                input_head=request.head_sha,
                base_ref=str(pr_data.get("base", {}).get("ref") or pr_data.get("base_branch") or ""),
            )

        if produced.close_for_quality:
            return result(RepairDisposition.QUALITY_REFUSED, "local correction would degrade code quality")
        if produced.quota_deferred:
            return result(RepairDisposition.DEFERRED, produced.failure_reason or "local CI repair was deferred")
        if produced.synchronized is True and produced.candidate_head:
            return result(RepairDisposition.APPLIED)
        if produced.synchronized is False:
            return result(RepairDisposition.FAILED, produced.failure_reason or "local CI repair was not synchronized")
        if produced.failure_reason:
            return result(RepairDisposition.FAILED, produced.failure_reason)
        return result(RepairDisposition.REFUSED, "local CI repair produced no synchronized result")

    return _dispatch_local_repair(request, execute)


def _selected_local_backend_name(repo_name: Optional[str] = None) -> str:
    """Select from the local repair policy without constructing an LLM client."""
    from .llm_backend_config import get_llm_config

    candidates = get_llm_config(repo_name=repo_name).get_local_pr_repair_backends()
    return candidates[0] if candidates else ""


def draft_pr_implementation_blocker(repo_name: str, pr_number: int, github_client: Any, issue_owner_number: Optional[int] = None, *, expected_head: Optional[tuple[str, str]] = None, evidence: Optional[DraftPRAdmissionEvidence] = None) -> Optional[str]:
    """Refuse a fresh autonomous draft reservation with no executable route.

    Existing reservations and explicit manual processing are handled by the
    caller. This is admission only: uncertainty cannot release retained work.
    """
    authority = DraftPRRepairAuthority(repo_name, pr_number, *(expected_head or ("", "")), (issue_owner_number,) if issue_owner_number is not None else ())
    try:
        if _selected_local_backend_name(repo_name):
            if evidence is not None:
                evidence.authority = authority
            return None
        current = github_client.get_pull_request_metadata_strict(repo_name, pr_number)
        if not isinstance(current, dict) or current.get("number") != pr_number or not isinstance(current.get("draft"), bool):
            return "Draft implementation admission deferred: current GitHub draft evidence is unavailable"
        if expected_head is not None:
            head = current.get("head") or {}
            if not all(expected_head) or (head.get("ref"), head.get("sha")) != expected_head:
                return "Draft implementation admission deferred: PR head changed or its version evidence is unavailable"
        if current.get("state") != "open":
            return "Draft implementation admission deferred: PR is no longer open"
        if current["draft"] is False:
            if evidence is not None:
                evidence.authority = authority
            return None
        origin = _resolve_cloud_task_origin(repo_name, current, github_client, source_issue_numbers=(issue_owner_number,) if issue_owner_number is not None else ())
        if origin.origin is not None:
            if evidence is not None:
                selected = origin.origin
                evidence.authority = replace(authority, provider=selected.provider, task_id=selected.task_id, attribution_token=selected.attribution_token)
            return None
        return f"No implementation backend for autonomous draft PR: no local PR repair backend is configured; {origin.reason}"
    except Exception as exc:
        return f"Draft implementation admission deferred: backend or provider evidence is unavailable ({type(exc).__name__}: {exc})"


def _local_pr_repair_operation_identity(
    store: LocalJobStore,
    repo_name: str,
    pr_number: int,
    job_kind: LocalJobKind,
    evidence_identity: str,
    *,
    forced_retry: bool,
    origin: str = "",
    head_ref: str = "",
    base_ref: str = "",
) -> tuple[str, Optional[LocalJobRecord]]:
    """Select the durable operation identity for one exact evidence observation.

    Ordinary observations replay the stable evidence identity, except for
    a released pre-entry route upgrade with a pinned successor. When that
    envelope already settled (for example after ``CANNOT_FIX``), only an
    explicit forced retry may admit a successor attempt; otherwise the settled
    prior is returned so the caller can report why admission is refused.
    Successor identities are derived deterministically so a later forced run
    after another settled attempt receives a further distinct identity.
    """
    prior = store.pr_repair_for_attempt(repo_name, pr_number, job_kind, evidence_identity)
    if prior is None or prior.state is not LocalJobState.SETTLED:
        return evidence_identity, None
    if job_kind is LocalJobKind.PR_CI_FAILURE and origin.startswith("cloud-publication:"):
        successor = store.released_ci_successor(prior, origin, head_ref, base_ref)
        if successor:
            replacement = store.pr_repair_for_attempt(repo_name, pr_number, job_kind, successor)
            if replacement is None or replacement.state is not LocalJobState.SETTLED:
                return successor, None
            prior = replacement
    if not forced_retry:
        return evidence_identity, prior
    retry = 1
    while True:
        candidate = hashlib.sha256(json.dumps([evidence_identity, "forced-retry", retry], separators=(",", ":")).encode("utf-8")).hexdigest()
        existing = store.pr_repair_for_attempt(repo_name, pr_number, job_kind, candidate)
        if existing is None or existing.state is not LocalJobState.SETTLED:
            return candidate, None
        retry += 1


def _offer_selected_local_pr_repair(
    repo_name: str,
    pr_data: Dict[str, Any],
    kind: RepairKind,
    github_client: Any,
    *,
    ci_authority: Any = None,
    conflict_eligible: bool = False,
    explicit_local_checkout: bool = False,
    store: Any = None,
    repair_store: Any = None,
    failed_checks: Sequence[object] = (),
    selected_publication: Optional["ReviewRepairRouteDecision"] = None,
) -> Optional[PRRepairResult]:
    """Stop a selected local route at its durable first-effect boundary."""
    from .local_pr_repair_job import LocalPRRepairAdmissionDiagnostic, LocalPRRepairOffer, local_pr_repair_evidence_identity, offer_local_pr_repair_job
    from .pr_repair_dispatch import LocalPRRepairHandoff

    publication = _select_recovered_review_repair_route(repo_name, pr_data, github_client, None, ci=True) if kind is RepairKind.CI_FAILURE else None
    if selected_publication is not None and publication != selected_publication:
        return PRRepairResult(RepairDisposition.DEFERRED, reason="Synchronous publication authority changed before CI admission")
    if publication and publication.disposition in (ReviewRepairRouteDisposition.CONFLICT, ReviewRepairRouteDisposition.UNAVAILABLE):
        return PRRepairResult(RepairDisposition.DEFERRED, reason=publication.reason)
    origin = publication.recovered_origin if publication else ""
    context = _local_pr_repair_context.get()
    if context is None or not context.implementation_execution_id:
        return PRRepairResult(RepairDisposition.DEFERRED, reason="Cloud correction requires durable PR admission") if origin else None
    if store is None:
        store = context.store

    # Some embedding callers supply a legacy authority adapter that predates
    # complete CI snapshots.  Such an adapter cannot produce a durable offer;
    # leave its established synchronous behavior intact.  The production
    # authority always supplies a snapshot and therefore cannot bypass durable
    # admission through this compatibility boundary.
    if kind is RepairKind.CI_FAILURE and getattr(ci_authority, "snapshot", None) is None:
        return PRRepairResult(RepairDisposition.DEFERRED, reason="Cloud correction requires current CI evidence") if origin else None

    head = pr_data.get("head") or {}
    base = pr_data.get("base") or {}
    head_sha = str(head.get("sha") or "")
    base_identity = str(base.get("sha") or "")
    failed = tuple(getattr(ci_authority, "failure_identities", ()) or ())
    provenance: dict[str, object] = {}
    if origin and publication and publication.evidence and ci_authority is not None:
        from .cloud_pr_followup import ci_evidence

        head_sha = publication.evidence.head_sha
        try:
            provenance = ci_evidence(repo_name, ci_authority.head_sha, failed)
        except ValueError as exc:
            return PRRepairResult(RepairDisposition.DEFERRED, reason=str(exc))
    # Observation cycle IDs identify one read, not one repair operation. Stable
    # workflow execution identities make independently repeated current-head
    # reads replay the same durable envelope across controller restarts.
    from .managed_implementation_contract import ManagedImplementationContracts

    try:
        managed = ManagedImplementationContracts(github_client).resolve_pr(repo_name, int(pr_data["number"]))
    except Exception as exc:
        return PRRepairResult(RepairDisposition.DEFERRED, reason=f"Local repair awaits the adopted specification: {exc}")
    adoption_id = managed.adoption.adoption_id if managed else ""
    evidence_identity = local_pr_repair_evidence_identity(adoption_id, head_sha, base_identity, kind, failed)
    backend_name = publication.backend_name if publication and origin else _selected_local_backend_name(repo_name)
    try:
        operation_identity, settled_prior = _local_pr_repair_operation_identity(
            store,
            repo_name,
            int(pr_data["number"]),
            LocalJobKind.PR_CI_FAILURE if kind is RepairKind.CI_FAILURE else LocalJobKind.PR_MERGE_CONFLICT,
            evidence_identity,
            forced_retry=context.forced_retry,
            origin=origin,
            head_ref=str(head.get("ref") or ""),
            base_ref=str(base.get("ref") or ""),
        )
        history_reason = ""
    except RuntimeError as exc:
        operation_identity, settled_prior = evidence_identity, None
        history_reason = f"Local PR repair admission deferred: local repair attempt history is unavailable ({exc})"
    if settled_prior is not None:
        outcome = settled_prior.invocation_outcome.value if settled_prior.invocation_outcome is not None else "settled"
        detail = f": {settled_prior.diagnostic}" if settled_prior.diagnostic else ""
        history_reason = f"Local PR repair admission deferred: local {kind.value} repair job {settled_prior.job_id} already settled " f"({outcome}{detail}) for the current head/base and failure evidence; " "push a new head or rerun with --only <PR> --force to retry"
    if history_reason:
        _record_pr_stage(
            int(pr_data["number"]),
            "pr.repair-delegation",
            f"pr#{pr_data['number']} local repair admission",
            Outcome.DEFERRED,
            {
                "effect": "local-pr-repair-admission",
                "repair_kind": kind.value,
                "backend": backend_name,
                "admission_status": "deferred",
                "job_id": settled_prior.job_id if settled_prior is not None else "",
                "reason": history_reason,
            },
        )
        return PRRepairResult(RepairDisposition.DEFERRED, reason=history_reason)
    request = LocalPRRepairOffer(
        repository=repo_name,
        pr_number=int(pr_data["number"]),
        head_repository=str((head.get("repo") or {}).get("full_name") or ""),
        head_ref=str(head.get("ref") or ""),
        head_sha=head_sha,
        base_repository=str((base.get("repo") or {}).get("full_name") or repo_name),
        base_ref=str(base.get("ref") or ""),
        base_identity=base_identity,
        kind=kind,
        backend_name=backend_name,
        recovered_origin=origin,
        upstream_attempt=operation_identity,
        upstream_incarnation=evidence_identity,
        source_evidence_identity=evidence_identity,
        adopted_specification_id=adoption_id,
        invocation_input=json.dumps(
            {
                **provenance,
                "failed_check_identities": failed,
                "failed_checks": list(failed_checks),
                "dependabot_compatibility_repair": _has_dependabot_repair_participation(repo_name, pr_data),
            },
            sort_keys=True,
            default=str,
        ),
        implementation_execution_id=context.implementation_execution_id,
        explicit_local_checkout=explicit_local_checkout,
    )

    try:
        controller_identity = github_client.get_authenticated_controller_identity(repo_name)
    except Exception:
        controller_identity = None

    def owner_allowed(_request: LocalPRRepairOffer, final_metadata: Dict[str, Any]) -> bool:
        # Re-evaluate the selected origin on the same strict metadata read used
        # for exact H/B admission. Cloud and dependency-bot ownership cannot be
        # converted into local ownership merely because H/B stayed unchanged.
        if kind is RepairKind.CI_FAILURE:
            if _select_recovered_review_repair_route(repo_name, {"number": _request.pr_number, **final_metadata}, github_client, None, ci=True) != publication:
                return False
            local_route = explicit_local_checkout or _is_local_llm_pr(final_metadata, controller_identity) or _has_dependabot_repair_participation(repo_name, final_metadata)
        else:
            local_route = explicit_local_checkout or _has_dependabot_repair_participation(repo_name, final_metadata) or not (_has_retired_provider_bot_origin(final_metadata) or _is_codex_or_claude_pr(final_metadata) or _is_dependabot_pr(final_metadata, controller_identity))
        if not local_route:
            return False
        exhaustion = check_pr_repair_exhaustion(
            repo_name,
            int(pr_data["number"]),
            require_authoritative_snapshot=True,
        )
        return exhaustion is None or not exhaustion.is_exhausted

    diagnostic = LocalPRRepairAdmissionDiagnostic()
    job = offer_local_pr_repair_job(
        request,
        github_client,
        owner_admission=owner_allowed,
        ci_authority=ci_authority,
        conflict_eligible=conflict_eligible,
        store=store,
        repair_store=repair_store,
        diagnostic=diagnostic,
    )
    reason = f"Durably admitted local {kind.value} repair job {job.job_id}" if job is not None else f"Local PR repair admission deferred: {diagnostic.reason}"
    _record_pr_stage(
        int(pr_data["number"]),
        "pr.repair-delegation",
        f"pr#{pr_data['number']} local repair admission",
        Outcome.DEFERRED,
        {"effect": "local-pr-repair-admission", "repair_kind": kind.value, "backend": backend_name, "admission_status": "admitted" if job is not None else "deferred", "job_id": job.job_id if job is not None else "", "reason": reason},
    )
    if job is None:
        return PRRepairResult(RepairDisposition.DEFERRED, reason=reason)
    return PRRepairResult(
        RepairDisposition.DEFERRED,
        reason=reason,
        attempt_started=False,
        receipt_state=RepairFactState.AVAILABLE,
        receipt=job.job_id,
        repository=repo_name,
        pr_number=int(pr_data["number"]),
        input_head=head_sha,
        base_ref=str(base.get("ref") or ""),
        local_handoff=LocalPRRepairHandoff(job.job_id, repo_name, int(pr_data["number"]), kind, head_sha, base_identity, context.implementation_execution_id),
    )


def _dispatch_local_conflict_repair(
    repo_name: str,
    pr_data: Dict[str, Any],
    operation: Callable[[], bool],
) -> PRRepairResult:
    request = _repair_request(
        repo_name,
        pr_data,
        RepairKind.MERGE_CONFLICT,
        RepairOrigin.LOCAL,
        local_origin="synchronous-local-conflict-repair",
    )

    def execute() -> PRRepairResult:
        applied = operation()
        head_result = cmd.run_command(["git", "rev-parse", "HEAD"])
        resulting_head = head_result.stdout.strip() if applied and head_result.success else ""
        return PRRepairResult(
            RepairDisposition.APPLIED if applied else RepairDisposition.FAILED,
            attempt_started=True,
            resulting_head_state=RepairFactState.AVAILABLE if resulting_head else RepairFactState.UNKNOWN,
            resulting_head=resulting_head,
            synchronization_state=RepairFactState.AVAILABLE,
            synchronized=applied,
            reason="" if applied else "local conflict repair did not synchronize a result",
        )

    return _dispatch_local_repair(request, execute)


@dataclass(frozen=True)
class CloudConflictDeliveryRecord:
    """Durable state for one non-idempotent cloud conflict follow-up."""

    task_id: str
    status: str
    logical_identity: str = ""


@dataclass
class UnsafeCodexCloudPRResult:
    """Outcome of rejecting a Codex Cloud PR with an unsafe remote head."""

    closed: bool = False
    reissue_delivered: bool = False
    metadata_error: Optional[str] = None
    authoritative_pr_data: Optional[Dict[str, Any]] = None
    actions: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class AdversarialValidationEligibility:
    """Verified Issue-oracle eligibility for adversarial validation."""

    issue_numbers: Tuple[int, ...] = ()
    lookup_error: Optional[str] = None

    @property
    def is_applicable(self) -> bool:
        return bool(self.issue_numbers)


class PRActionList(list[str]):
    """PR actions plus machine-readable failure state for caller propagation."""

    def __init__(self, values: Sequence[str] = (), adversarial_validation_error: Optional[str] = None) -> None:
        super().__init__(values)
        self.adversarial_validation_error = adversarial_validation_error
        self.quota_deferred = False
        self.retry_not_before: Optional[float] = None
        self.repair_attempt_started = False
        self.resulting_head = ""
        self.synchronized: Optional[bool] = None
        self.repair_result: Optional[PRRepairResult] = None
        self.final_gate: Optional[FinalGateEvidence] = None


@dataclass(frozen=True)
class CIRepairSubmission:
    actions: Tuple[str, ...]
    attempt_started: bool = False
    resulting_head: str = ""
    synchronized: Optional[bool] = None


class CloudReviewRepairResult(list[str]):
    """Actions plus fresh delivery confirmation or an explicit processing wait."""

    def __init__(
        self,
        values: Sequence[str] = (),
        delivered: bool = False,
        deferred: bool = False,
        retry_not_before: Optional[float] = None,
        route_disposition: str = "CLOUD",
        local_phase: str = "",
        wait_reason: str = "",
        diagnostic_reason: str = "",
        acknowledged_no_actionable_feedback: bool = False,
        completed_no_actionable_feedback: bool = False,
        settled_no_actionable_feedback: bool = False,
        no_pending_feedback: bool = False,
        cross_route_confirmed: int = 0,
    ) -> None:
        super().__init__(values)
        self.diagnostic_reason = diagnostic_reason
        self.acknowledged_no_actionable_feedback = acknowledged_no_actionable_feedback
        self.completed_no_actionable_feedback = completed_no_actionable_feedback
        self.settled_no_actionable_feedback = settled_no_actionable_feedback
        self.no_pending_feedback = no_pending_feedback
        self.cross_route_confirmed = cross_route_confirmed
        self.wait_reason = wait_reason
        self.delivered = delivered
        self.deferred = deferred
        self.retry_not_before = retry_not_before
        self.route_disposition = route_disposition
        self.local_phase = local_phase


def _adversarial_repair_outcome(actions: List[str], processing_status: Optional[ProcessedPRResult] = None) -> Outcome:
    """Distinguish local pending repair from confirmed cloud handoff."""
    if getattr(actions, "deferred", False) or getattr(actions, "quota_deferred", False):
        outcome = Outcome.DEFERRED
    elif getattr(actions, "delivered", False):
        outcome = Outcome.ACCEPTED_HANDOFF
    elif getattr(actions, "route_disposition", "CLOUD") != "CLOUD":
        outcome = Outcome.FAILED
    else:
        outcome = Outcome.ACCEPTED_HANDOFF if any("sent" in action.lower() or "Requested" in action for action in actions) else Outcome.UNKNOWN
    if processing_status is not None:
        processing_status.outcome = PRProcessingOutcome.FAILED if outcome is Outcome.FAILED else PRProcessingOutcome.DEFERRED
        if outcome is Outcome.FAILED:
            processing_status.error = actions[0] if actions else "Adversarial repair was not delivered"
    return outcome


class ReviewRepairRouteDisposition(Enum):
    CLOUD = "CLOUD"
    LOCAL_REQUIRED = "LOCAL_REQUIRED"
    RECOVERED_SYNCHRONOUS = "RECOVERED_SYNCHRONOUS"
    CONFLICT = "CONFLICT"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class ReviewRepairRouteDecision:
    disposition: ReviewRepairRouteDisposition
    reason: str
    evidence: Optional[PullRequestRoutingMetadata] = None
    recovered_origin: str = ""
    backend_name: str = ""
    base_ref: str = ""
    base_sha: str = ""
    source_role: Optional[WorkflowPrBinding] = None
    defer_correction: bool = False
    # A proven prior publication never makes the current head executable.
    verification_source_job: str = ""

    @property
    def synchronous(self) -> bool:
        return self.disposition in (ReviewRepairRouteDisposition.LOCAL_REQUIRED, ReviewRepairRouteDisposition.RECOVERED_SYNCHRONOUS)


def _retain_claude_quota_deferral(
    error: ClaudeFollowupUsageLimitError,
    pr_number: int,
    task_id: str,
    purpose: str,
    work_identity: str,
) -> float:
    """Commit a typed refusal before its caller releases delivery state."""
    wait = wait_from_error(error, pr_number, task_id, purpose, work_identity)
    get_claude_followup_wait_store().retain(wait, error.blocking_windows)
    logger.warning(
        "Claude follow-up deferred repository={} pr={} operation={} backend={} " "task={} reason={} certainty={} retry_not_before={}",
        wait.repository,
        pr_number,
        purpose,
        wait.backend_name,
        task_id,
        wait.reason,
        wait.certainty.value,
        wait.retry_not_before,
    )
    get_trace_logger().log(
        "Claude Follow-up Deferred",
        f"Deferred {purpose} for PR #{pr_number} until provider usage can be rechecked",
        item_type="pr",
        item_number=pr_number,
        details={
            "operation": purpose,
            "backend": wait.backend_name,
            "task_id": task_id,
            "reason": wait.reason,
            "certainty": wait.certainty.value,
            "retry_not_before": wait.retry_not_before,
        },
    )
    return wait.retry_not_before


@contextmanager
def _new_pr_correction_request(repository: str, pr_number: int, github_client: Any = None):
    """Other existing PR senders invalidate the old series, without registering one."""
    from .pr_no_commit_recovery import NoCommitRecovery, pr_correction_lock

    client = github_client or _controller_feedback_client.get() or GitHubClient.get_instance()
    _require_pr_automation(client, repository, pr_number)
    path = _cloud_review_repair_state_path(repository)
    with pr_correction_lock(path, pr_number):
        if path.exists():
            NoCommitRecovery(path).end_series(pr_number)
        yield


def _retire_closed_cloud_checkpoint(repository: str, pr_number: int) -> None:
    """Known closure must not revive the old series if the PR is reopened."""
    from .pr_no_commit_recovery import NoCommitRecovery

    path = _cloud_review_repair_state_path(repository)
    if path.exists():
        NoCommitRecovery(path).end_series(pr_number, "closed")


_controller_feedback_state_path: ContextVar[Optional[Path]] = ContextVar("controller_feedback_state_path", default=None)


@contextmanager
def _pr_automation_client_scope(github_client: Any):
    """Carry the current repository credential client to the final send gate."""
    if github_client is None:
        yield
        return
    token = _controller_feedback_client.set(github_client)
    try:
        yield
    finally:
        _controller_feedback_client.reset(token)


@contextmanager
def _controller_review_feedback_scope(github_client: Any, repo_name: str):
    """Pin the controller declaration while retaining accepted provider evidence."""
    with controller_authority_scope(github_client, repo_name):
        token = _controller_feedback_state_path.set(_cloud_review_repair_state_path(repo_name))
        client_token = _controller_feedback_client.set(github_client)
        try:
            yield
        finally:
            _controller_feedback_client.reset(client_token)
            _controller_feedback_state_path.reset(token)


def _observe_feedback_send_acceptance(accepted: bool, identities: tuple[str, ...]) -> bool:
    """Retain acceptance before authority-sensitive settlement can fail."""
    state_path = _controller_feedback_state_path.get()
    if accepted and state_path is not None and identities:
        try:
            _record_observed_review_feedback(state_path, set(identities))
        except OSError as exc:
            # The pre-send reservation remains uncertain even when durable
            # acceptance storage is unavailable. Never permit a blind replay.
            logger.warning("Could not retain observed feedback acceptance: {}", exc)
        assert_active_controller_authority()
    return accepted


class _NativeFollowupAuthority(TypedDict, total=False):
    final_authority_check: Callable[[], bool]
    strong_source: Optional[str]
    strong_revision: Optional[str]
    ordinary_review_no_send_proof: bool
    ordinary_request: OrdinaryRepairRequest
    ordinary_prepared: "OrdinaryPreparedClaim"


def _send_followup_with_quota_admission(
    client: Any,
    repository: str,
    task_id: str,
    message: str,
    identities: tuple[str, ...] = (),
    *,
    repair_target: Optional[ExistingPrRepairTarget] = None,
    recovery_provider: str = "",
    checkpoint: bool = False,
    final_authority_check: Optional[Callable[[], bool]] = None,
    strong_source: Optional[str] = None,
    strong_revision: Optional[str] = None,
    ordinary_review_no_send_proof: bool = False,
    ordinary_request: Optional[OrdinaryRepairRequest] = None,
    ordinary_prepared: Optional["OrdinaryPreparedClaim"] = None,
) -> bool:
    """Keep accepted PR correction checkpoints on the normal authenticated sender."""
    from .pr_no_commit_recovery import SUPPORTED_PROVIDERS

    authority: _NativeFollowupAuthority = {}
    if ordinary_prepared is not None:
        authority["ordinary_prepared"] = ordinary_prepared
    if ordinary_request is not None:
        authority["ordinary_request"] = ordinary_request
    if ordinary_review_no_send_proof:
        authority["ordinary_review_no_send_proof"] = True
    if final_authority_check is not None:
        authority["final_authority_check"] = final_authority_check
    if strong_source is not None:
        authority["strong_source"], authority["strong_revision"] = strong_source, strong_revision

    if repair_target is None or checkpoint:
        return _observe_feedback_send_acceptance(_send_followup_with_quota_admission_impl(client, repository, task_id, message, identities, repair_target=repair_target, **authority), identities)
    if recovery_provider not in SUPPORTED_PROVIDERS:
        with _new_pr_correction_request(repository, repair_target.pr_number):
            native_identities = identities if not recovery_provider else ()
            accepted = _send_followup_with_quota_admission_impl(
                client,
                repository,
                task_id,
                message,
                native_identities,
                repair_target=repair_target,
                **authority,
            )
            return _observe_feedback_send_acceptance(accepted, identities)
    from .pr_no_commit_recovery import NoCommitRecovery, pr_correction_lock

    path = _cloud_review_repair_state_path(repository)
    with pr_correction_lock(path, repair_target.pr_number):
        recovery = NoCommitRecovery(path)
        recovery.supersede_prior_request(recovery_provider, task_id, repair_target, identities, message)
        accepted = _send_followup_with_quota_admission_impl(
            client,
            repository,
            task_id,
            message,
            identities if recovery_provider == "codex-cloud" else (),
            repair_target=repair_target,
            **authority,
        )
        _observe_feedback_send_acceptance(accepted, identities)
        if accepted:
            try:
                recovery.record_acceptance(recovery_provider, task_id, repair_target, identities, message, time.time())
            except (OSError, ValueError, TypeError) as exc:
                # Receipt persistence must never turn a confirmed original send
                # into an apparent rejection that permits an original replay.
                logger.error(f"Accepted PR correction has no recovery clock: {exc}")
        return accepted


def _send_followup_with_quota_admission_impl(
    client: Any,
    repository: str,
    task_id: str,
    message: str,
    identities: tuple[str, ...] = (),
    *,
    repair_target: Optional[ExistingPrRepairTarget] = None,
    final_authority_check: Optional[Callable[[], bool]] = None,
    strong_source: Optional[str] = None,
    strong_revision: Optional[str] = None,
    ordinary_review_no_send_proof: bool = False,
    ordinary_request: Optional[OrdinaryRepairRequest] = None,
    ordinary_prepared: Optional["OrdinaryPreparedClaim"] = None,
) -> bool:
    """Serialize Claude usage rechecks and fence final provider assignment."""
    github = (_controller_feedback_client.get() or GitHubClient.get_instance()) if repair_target is not None else None
    if ordinary_prepared is not None:
        from .codex_cloud_client import CodexCloudClient

        if not isinstance(client, CodexCloudClient) or repair_target is None or final_authority_check is None or ordinary_request is None:
            raise ValueError("Prepared ordinary admission requires the existing bounded Codex sender")

    def guard_current() -> bool:
        if repair_target is None:
            return True
        return _pr_automation_decision(github, repository, repair_target.pr_number).allowed

    if not guard_current():
        return False
    context = getattr(type(client), "followup_quota_context", None)
    if not callable(context):
        bounded_sender = getattr(type(client), "send_existing_pr_followup", None)
        if repair_target is not None and callable(bounded_sender):
            from .codex_cloud_client import CodexCloudClient

            return bounded_sender(
                client,
                task_id,
                message,
                repair_target,
                identities,
                new_effect_authorizer=guard_current,
                **({"github": github} if isinstance(client, CodexCloudClient) else {}),
                **({"ordinary_review_no_send_proof": True} if ordinary_review_no_send_proof and isinstance(client, CodexCloudClient) else {}),
                **({"ordinary_request": ordinary_request} if ordinary_request is not None and isinstance(client, CodexCloudClient) else {}),
                **({"ordinary_prepared": ordinary_prepared} if ordinary_prepared is not None else {}),
                **({"final_authority_check": final_authority_check} if final_authority_check is not None else {}),
                **({"strong_source": strong_source, "strong_revision": strong_revision} if strong_source is not None else {}),
            )
        if final_authority_check is not None:
            raise ValueError("Scoped final authority requires the bounded native sender")
        return client.send_followup(task_id, message, identities) if identities else client.send_followup(task_id, message)
    if final_authority_check is not None:
        from .claude_routine_client import ClaudeRoutineClient

        if not isinstance(client, ClaudeRoutineClient):
            raise ValueError("Final authority requires a supported native sender")
    backend_name, credential_context = context(client)
    store = get_claude_followup_wait_store()
    with store.admission(repository, backend_name, credential_context) as claim:
        client._followup_admission = claim
        try:
            if not guard_current():
                return False
            if final_authority_check is not None:
                return client.send_followup(task_id, message, final_authority_check=final_authority_check)
            return client.send_followup(task_id, message)
        finally:
            client._followup_admission = None


@dataclass(frozen=True)
class CloudTaskOrigin:
    """Uniquely resolved durable cloud ownership and its transport client."""

    provider: str
    task_id: str
    client: Any
    attribution_token: str = ""
    source_authority: Optional[Callable[[], bool]] = None
    review_route: Optional[ReviewRepairRouteDecision] = None

    def same_owner(self, other: Optional["CloudTaskOrigin"]) -> bool:
        """A source projection cannot replace direct ownership even for the same task."""
        return other is not None and (self.provider, self.task_id, self.attribution_token) == (other.provider, other.task_id, other.attribution_token) and (self.source_authority is None) == (other.source_authority is None)


@dataclass(frozen=True)
class CloudTaskOriginResolution:
    """Result of resolving a PR's provider-aware durable association."""

    origin: Optional[CloudTaskOrigin] = None
    reason: str = ""


@dataclass(frozen=True)
class ReviewThreadGateState:
    """Tri-state review-thread result used by merge gates."""

    has_unresolved: bool = False
    lookup_error: Optional[str] = None


@dataclass(frozen=True)
class ClaimedReviewThreadGateState:
    """Unresolved-review-thread gate result that separates ordinary blockers
    from threads explicitly claimed as addressed by a supported automated
    reviewer's implementation agent (issue #1619, REQ-001/REQ-011)."""

    claimed: Tuple[Any, ...] = ()
    unresolved: Tuple[ReviewThread, ...] = ()
    blocking_unresolved: Tuple[ReviewThread, ...] = ()
    has_blocking_unresolved: bool = False
    lookup_error: Optional[str] = None
    authenticated_controller_login: str | ControllerAuthorSet = ""


def _enforce_unresolved_provenance_gate(
    result: AdversarialValidationResult,
    claimed_review_threads: Sequence[ClaimedReviewThread],
    resolved_thread_ids: Sequence[str],
) -> Set[str]:
    """Prevent PASS while preserving the validator's concrete provenance result."""
    unresolved_ids = {thread.thread_id for thread in claimed_review_threads if thread.is_change_provenance} - set(resolved_thread_ids)
    if unresolved_ids and result.is_pass:
        result.result = "INCONCLUSIVE"
        result.summary = f"{result.summary.rstrip()} Change-provenance clarification remains unresolved after independent validation.".strip()
        result.diagnostic_category = "change_provenance_clarification"
        result.diagnostic_reason = f"Unresolved clarification thread(s): {', '.join(sorted(unresolved_ids))}"
    return unresolved_ids


def _reconcile_failed_adversarial_publication(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    head_sha: str,
    result: AdversarialValidationResult,
) -> Tuple[bool, Optional[str]]:
    """Determine whether a failed client call nevertheless durably published."""
    status, status_error = _get_published_adversarial_validation_status(
        github_client,
        repo_name,
        pr_number,
        head_sha,
    )
    if status_error:
        return False, status_error
    expected_status = result.result.strip().upper()
    if expected_status == "PASS" and result.specification_gaps:
        expected_status = "PASS_WITH_SPECIFICATION_GAPS"
    if status != expected_status:
        return False, None
    if result.clarification_reply_fingerprint:
        report, report_error = _get_published_adversarial_validation_comment(
            github_client,
            repo_name,
            pr_number,
            head_sha,
        )
        if report_error:
            return False, report_error
        if not report or result.clarification_reply_fingerprint not in report:
            return False, None
    return True, None


def _resolve_eligible_review_thread_ids(repo_name: str) -> Set[int]:
    """Return configured stable identity IDs eligible for adjudication."""
    configured_ids = get_pr_review_allowlist_from_config(repo_name=repo_name)
    return set(configured_ids or [])


def _get_claimed_review_thread_state(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    config: Optional[AutomationConfig] = None,
    revalidate_resolved_thread_ids: Sequence[str] = (),
) -> ClaimedReviewThreadGateState:
    """Fetch review threads and separate ordinary blockers from claimed threads.

    Reuses the existing ``_get_review_thread_gate_state`` boolean/lookup-error
    result so every call site that has no unresolved threads (or a lookup
    failure) behaves exactly as before. Only when at least one thread is
    unresolved does this additionally fetch full thread detail (comments) to
    determine whether every unresolved thread is an eligible, explicitly
    claimed automated-review thread. Any failure in that additional lookup is
    returned as a structured lookup error so callers can distinguish an API
    failure from an ordinary unresolved-thread blocker.
    """
    try:
        retained = EffectiveDecisionStore(repo_name).load(pr_number)
        pending = retained.discussion_revalidation_thread_ids if retained is not None else []
        if not isinstance(pending, list) or any(not isinstance(item, str) or not item for item in pending):
            raise DecisionRetentionError("Retained discussion identities are malformed")
        # A definitive ordinary resolve refusal is also retained closure work.
        # If the exact native thread later becomes resolved, keep it in the
        # claimed closure path so the pending receipt can be settled rather
        # than silently bypassed by the ordinary "no unresolved threads" fast
        # path.  The closure executor still owns every identity/freshness check.
        refused = StaleReviewThreadRegistry().resolution_refusals_for_pr(repo_name, pr_number)
        revalidate_resolved_thread_ids = tuple(sorted(set(revalidate_resolved_thread_ids).union(pending, refused)))
    except Exception as exc:
        return ClaimedReviewThreadGateState(lookup_error=f"Retained discussion identities are unavailable: {exc}")
    gate = _get_review_thread_gate_state(github_client, repo_name, pr_number, config=config)
    if gate.lookup_error:
        return ClaimedReviewThreadGateState(lookup_error=gate.lookup_error)
    if not gate.has_unresolved and not revalidate_resolved_thread_ids:
        return ClaimedReviewThreadGateState()

    try:
        client = github_client or GitHubClient.get_instance()
        strict_getter = getattr(type(client), "get_pr_review_threads_strict", None)
        if not callable(strict_getter):
            # No detailed lookup available (e.g. a test double); fail closed
            # to the ordinary "unresolved threads block merge" behavior.
            return ClaimedReviewThreadGateState(has_blocking_unresolved=True)
        threads = client.get_pr_review_threads_strict(repo_name, pr_number)
        if not set(revalidate_resolved_thread_ids).issubset({thread.id for thread in threads}):
            return ClaimedReviewThreadGateState(lookup_error="A retained discussion thread is missing from the authoritative observation")
    except GitHubRequestError:
        raise
    except Exception as e:
        logger.error(f"Failed detailed review-thread lookup for PR #{pr_number}: {e}")
        return ClaimedReviewThreadGateState(lookup_error=str(e))

    # A previously validated thread may need a new independent input even after
    # external resolution. This is a local classification view, never a mutation.
    threads = tuple(replace(thread, is_resolved=False) if thread.id in revalidate_resolved_thread_ids else thread for thread in threads)
    eligible_author_ids = _resolve_eligible_review_thread_ids(repo_name)
    try:
        try:
            authenticated_controller_login: str | ControllerAuthorSet = controller_author_set_for_client(client, repo_name)
        except ControllerIdentityHistoryError as exc:
            if any((comment.body or "").lstrip().startswith(CLOSURE_RECEIPT_PREFIX) for thread in threads for comment in thread.comments):
                raise
            logger.warning(f"Could not authenticate discussion-housekeeping ownership for PR #{pr_number}: {exc}")
            authenticated_controller_login = ""
        classification = classify_review_threads(
            threads,
            eligible_author_ids,
            authenticated_controller_login=authenticated_controller_login,
        )
    except Exception as e:
        logger.error(f"Failed to bind complete review-thread discussion for PR #{pr_number}: {e}")
        return ClaimedReviewThreadGateState(lookup_error=str(e))
    claimed_thread_ids = {thread.thread_id for thread in classification.claimed}
    state = ClaimedReviewThreadGateState(
        claimed=tuple(classification.claimed),
        unresolved=tuple(thread for thread in threads if not thread.is_resolved),
        # Repair delegation must receive only ordinary blockers. Claimed-addressed
        # threads remain unresolved for independent validation, but asking the
        # implementation agent to repair them again violates that protocol.
        blocking_unresolved=tuple(thread for thread in threads if not thread.is_resolved and thread.id not in claimed_thread_ids),
        has_blocking_unresolved=classification.blocking_unresolved_count > 0,
        authenticated_controller_login=authenticated_controller_login,
    )
    if revalidate_resolved_thread_ids:
        selected = set(revalidate_resolved_thread_ids)
        reviewer_login = resolve_reviewer_app_identity(repo_name).login
        rebound = _allow_older_head_adversarial_threads(
            ClaimedReviewThreadGateState(blocking_unresolved=tuple(thread for thread in state.blocking_unresolved if thread.id in selected), authenticated_controller_login=authenticated_controller_login),
            reviewer_login,
            forced=True,
        )
        if rebound.blocking_unresolved:
            return ClaimedReviewThreadGateState(lookup_error="Retained discussion cannot be authenticated completely")
        recovered = tuple(replace(thread, revalidation_forced=False, revalidation_discussion=True) for thread in rebound.claimed)
        state = replace(state, claimed=state.claimed + recovered, blocking_unresolved=tuple(thread for thread in state.blocking_unresolved if thread.id not in selected))
        state = replace(state, has_blocking_unresolved=bool(state.blocking_unresolved))
    if config is not None and not _is_pr_adversarial_validation_enabled(config, repo_name):
        return _filter_unresolved_review_threads_for_disabled_validator(state, repo_name)
    return state


_ADVERSARIAL_THREAD_HEADINGS = (
    "### Auto-Coder adversarial finding",
    "### Auto-Coder material test-oracle gap",
    "<!-- auto-coder-two-tier-finding:v1:",
)


def _is_pr_adversarial_validation_enabled(
    config: Optional[AutomationConfig] = None,
    repo_name: Optional[str] = None,
) -> bool:
    """Return whether PR adversarial validation is enabled."""
    if config is not None and repo_name is not None and getattr(config, "repo_name", None) == repo_name:
        return bool(getattr(config, "pr_adversarial_validation", True)) and bool(getattr(config, "ENABLE_ADVERSARIAL_VALIDATION", True))
    if config is not None and (not getattr(config, "pr_adversarial_validation", True) or not getattr(config, "ENABLE_ADVERSARIAL_VALIDATION", True)):
        return False
    if repo_name is not None:
        from .llm_backend_config import get_pr_adversarial_validation_from_config

        return get_pr_adversarial_validation_from_config(repo_name=repo_name)
    if config is not None:
        return bool(getattr(config, "pr_adversarial_validation", True)) and bool(getattr(config, "ENABLE_ADVERSARIAL_VALIDATION", True))
    return True


def _pr_adversarial_review_target(repo_name: str, pr_data: Dict[str, Any]) -> PrAdversarialReviewTarget:
    """Build the exact repository/PR/head identity for durable review audit (REQ-002)."""
    head_sha = str((pr_data.get("head") or {}).get("sha") or pr_data.get("head_sha") or "")
    return PrAdversarialReviewTarget(repository=repo_name, pr_number=int(pr_data.get("number", 0)), head_sha=head_sha)


def _pr_adversarial_policy_identity(config: AutomationConfig, thread_gate_enabled: bool) -> str:
    """Return the same policy/cache identity used consistently at every PR
    adversarial-review audit boundary (BYPASSED, REUSED, EXECUTED), so a REUSED
    consumption can be correlated to its producing EXECUTED review (REQ-011)."""
    max_adv_reviews = config.MAX_ADVERSARIAL_VALIDATIONS if config.MAX_ADVERSARIAL_VALIDATIONS is not None else config.MAX_ADVERSARIAL_REVIEWS
    return compute_policy_identity(max_adversarial_reviews=max_adv_reviews, thread_gate_enabled=thread_gate_enabled)


def _pr_adversarial_linked_issue_membership(repo_name: str, pr_data: Dict[str, Any], verified_issue_numbers: Optional[Sequence[int]] = None) -> Optional[str]:
    """Issue-oracle reference for the durable review record (REQ-002).

    Prefers the exact verified Issue numbers the validation context actually
    used (``adversarial_eligibility.issue_numbers``) when available; falls
    back to a best-effort PR-body parse only when the caller has not already
    resolved eligibility (for example the BYPASSED site, reached before
    eligibility is ever checked). Returns None (explicitly unknown) rather
    than guessing when no linked Issue reference can be resolved.
    """
    if verified_issue_numbers is not None:
        return linked_issue_membership(tuple(verified_issue_numbers))
    try:
        linked_issue_numbers = extract_linked_issues_from_pr_body(pr_data.get("body") or "")
    except Exception:
        return None
    return linked_issue_membership(tuple(linked_issue_numbers))


def _record_pr_adversarial_review_bypassed(
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    thread_gate_enabled: bool,
) -> None:
    """Record a reached BYPASSED audit observation for explicit disablement (REQ-005)."""
    target = _pr_adversarial_review_target(repo_name, pr_data)
    policy_identity = _pr_adversarial_policy_identity(config, thread_gate_enabled)
    related_issue_membership = _pr_adversarial_linked_issue_membership(repo_name, pr_data)
    record_bypassed(target, policy_identity=policy_identity, related_issue_membership=related_issue_membership)


def _is_pr_review_thread_gate_enabled(
    config: Optional[AutomationConfig] = None,
    repo_name: Optional[str] = None,
) -> bool:
    """Return whether PR review thread gate is enabled."""
    if config is not None and repo_name is not None and getattr(config, "repo_name", None) == repo_name:
        return bool(getattr(config, "pr_review_thread_gate", True))
    if config is not None and not getattr(config, "pr_review_thread_gate", True):
        return False
    if repo_name is not None:
        from .llm_backend_config import get_pr_review_thread_gate_from_config

        return get_pr_review_thread_gate_from_config(repo_name=repo_name)
    if config is not None:
        return bool(getattr(config, "pr_review_thread_gate", True))
    return True


def _is_automatic_test_fix_enabled(
    config: Optional[AutomationConfig] = None,
    repo_name: Optional[str] = None,
) -> bool:
    """Return whether automatic test failure fix is enabled."""
    if config is not None and repo_name is not None and getattr(config, "repo_name", None) == repo_name:
        return bool(getattr(config, "automatic_test_fix", True))
    if config is not None and not getattr(config, "automatic_test_fix", True):
        return False
    if repo_name is not None:
        from .llm_backend_config import get_automatic_test_fix_from_config

        return get_automatic_test_fix_from_config(repo_name=repo_name)
    if config is not None:
        return bool(getattr(config, "automatic_test_fix", True))
    return True


def is_authoritative_adversarial_thread(
    thread: ReviewThread,
    repo_name: str,
    reviewer_identity: Optional[ReviewerAppIdentity] = None,
) -> bool:
    """Return whether a review thread authoritatively originates from Auto-Coder's adversarial validator."""
    if thread.is_resolved or thread.comments_truncated:
        return False
    comments = thread.comments or []
    if not comments:
        return False
    root = comments[0]
    if root is None or not any(root.body.startswith(heading) or root.body.lstrip().startswith(heading) for heading in _ADVERSARIAL_THREAD_HEADINGS):
        return False
    if reviewer_identity is None:
        try:
            reviewer_identity = resolve_reviewer_app_identity(repo_name)
        except Exception as exc:
            logger.error(f"Could not resolve reviewer App identity to authenticate thread: {exc}")
            return False
    return reviewer_identity.matches_login(root.author_login)


def _filter_unresolved_review_threads_for_disabled_validator(
    state: ClaimedReviewThreadGateState,
    repo_name: str,
) -> ClaimedReviewThreadGateState:
    """Exclude authoritatively identified adversarial validator threads from merge blocking.

    When adversarial validation is disabled, unresolved validator-owned threads
    must not remain internal merge blockers solely through the generic review-thread gate
    (REQ-004), while remaining unmodified and unresolved on GitHub (REQ-006).
    Non-adversarial review threads (such as human reviews) remain blocking (REQ-005).
    """
    try:
        reviewer_identity = resolve_reviewer_app_identity(repo_name)
    except Exception as exc:
        logger.error(f"Could not resolve reviewer identity to check validator review threads: {exc}")
        return state

    remaining_blocking: List[ReviewThread] = []
    for thread in state.blocking_unresolved:
        if is_authoritative_adversarial_thread(thread, repo_name, reviewer_identity):
            continue
        remaining_blocking.append(thread)

    remaining_claimed: List[ClaimedReviewThread] = []
    for thread in state.claimed:
        if any(thread.original_finding.startswith(heading) or thread.original_finding.lstrip().startswith(heading) for heading in _ADVERSARIAL_THREAD_HEADINGS) and reviewer_identity.matches_login(thread.root_author_login):
            continue
        remaining_claimed.append(thread)

    return ClaimedReviewThreadGateState(
        claimed=tuple(remaining_claimed),
        unresolved=state.unresolved,
        blocking_unresolved=tuple(remaining_blocking),
        has_blocking_unresolved=bool(remaining_blocking),
        lookup_error=state.lookup_error,
        authenticated_controller_login=state.authenticated_controller_login,
    )


def _allow_older_head_adversarial_threads(
    state: ClaimedReviewThreadGateState,
    reviewer_login: str,
    *,
    forced: bool = False,
    after_pass: bool = False,
) -> ClaimedReviewThreadGateState:
    """Make authentic validator findings eligible for independent rereview.

    This does not resolve or otherwise acknowledge a finding.  It only moves
    authentic Auto-Coder reviewer threads from the pre-validation merge gate
    into the validator's disposition input, either because the caller has
    established that the current head has no applicable verdict (the default,
    ``forced=False``), or because an explicit ``--force`` run is admitting a
    same-head revalidation despite a saved verdict (``forced=True``, issue
    #2106 REQ-001/REQ-003). The two cases are tagged with distinct
    ``ClaimedReviewThread`` flags so the validation prompt never misrepresents
    a forced same-head rereview as evidence that the head changed.
    ``after_pass=True`` instead identifies unfinished per-thread closure after
    a saved PASS, without implying an explicit force request or a head change.
    """
    promoted: List[ClaimedReviewThread] = []
    remaining: List[ReviewThread] = []
    for thread in state.blocking_unresolved:
        comments = thread.comments or []
        root = comments[0] if comments else None
        if root is None or thread.comments_truncated or not is_same_github_login(root.author_login, reviewer_login) or not any(root.body.startswith(heading) or root.body.lstrip().startswith(heading) for heading in _ADVERSARIAL_THREAD_HEADINGS):
            remaining.append(thread)
            continue
        promoted.append(
            ClaimedReviewThread(
                thread_id=thread.id,
                root_comment_database_id=root.database_id,
                root_author_login=root.author_login,
                original_finding=root.body,
                discussion="\n\n".join(f"{comment.author_login or '(unknown author)'}: {comment.body}" for comment in comments),
                discussion_evidence_digest=substantive_discussion_digest(thread, state.authenticated_controller_login),
                revalidation_after_head_change=not forced and not after_pass,
                revalidation_forced=forced and not after_pass,
                revalidation_after_pass=after_pass,
            )
        )
    if not promoted:
        return state
    return ClaimedReviewThreadGateState(
        claimed=tuple(state.claimed) + tuple(promoted),
        unresolved=state.unresolved,
        blocking_unresolved=tuple(remaining),
        has_blocking_unresolved=bool(remaining),
        lookup_error=state.lookup_error,
        authenticated_controller_login=state.authenticated_controller_login,
    )


def _include_resolved_strong_threads(client: Any, bridge: AcceptedFindingBridge, target: ProjectionTarget, claimed: Sequence[ClaimedReviewThread]) -> tuple[tuple[ClaimedReviewThread, ...], set[str]]:
    """Bind resolved native roots of outstanding findings in the same ordinary review."""
    repo_name, pr_number = target.repository, target.pr_number
    projection = project_accepted_findings(bridge, target, claimed)
    supplied = {thread.root_comment_database_id for thread in claimed}
    # The Strong lifecycle can lag behind local verification. Keep its
    # finding in closure review without creating a second native obligation.
    records = []
    for record in outstanding_records(projection):
        if record.ledger_disposition not in (BlockerDisposition.OPEN.value, BlockerDisposition.RECURRENCE.value, BlockerDisposition.VERIFIED_CORRECTION.value):
            continue
        if record.association == ASSOCIATED and record.target_binding == BINDING_CURRENT and any(root not in supplied for root in record.root_comment_ids):
            records.append(record)
    if not records:
        return tuple(claimed), set()

    # A canonical blocker may also have ordinary aliases. Only select the
    # authenticated publication of the finding's actual originating round.
    effects = ReviewEffectRepository(repo_name)
    publications = {owner: effects.confirmed_strong_publications(pr_number, owner) for owner in {record.round_id for record in records}}
    markers: set[tuple[int, str]] = set()
    for record in records:
        owners = publications[record.round_id]
        if len(owners) == 1:
            marker = _strong_finding_marker(owners[0].payload_identity, record.finding_id)
            markers.update((root, marker) for root in record.root_comment_ids if root not in supplied)
    if not markers:
        return tuple(claimed), set()
    threads = client.get_pr_review_threads_strict(repo_name, pr_number)
    selected = tuple(thread for thread in threads if thread.comments and thread.is_resolved is True and (thread.comments[0].database_id, thread.comments[0].body.split("\n", 1)[0]) in markers)
    if not selected:
        return tuple(claimed), set()
    if len({thread.id for thread in threads}) != len(threads) or len({thread.comments[0].database_id for thread in selected}) != len(selected):
        raise ValueError("Ambiguous Strong finding discussion")
    state = _allow_older_head_adversarial_threads(
        ClaimedReviewThreadGateState(blocking_unresolved=selected, authenticated_controller_login=controller_author_set_for_client(client, repo_name)),
        resolve_reviewer_app_identity(repo_name).login,
    )
    if state.blocking_unresolved:
        raise ValueError("Incomplete or unauthenticated Strong finding discussion")
    recovered = tuple(replace(thread, revalidation_after_head_change=False, revalidation_discussion=True) for thread in state.claimed)
    # Verified roots need a discussion binding for the Strong effect only.
    # They do not create another ordinary resolve or rollback obligation.
    verified = {root for record in records if record.ledger_disposition == BlockerDisposition.VERIFIED_CORRECTION.value for root in record.root_comment_ids}
    return tuple(claimed) + recovered, {thread.thread_id for thread in recovered if thread.root_comment_database_id in verified}


def _include_pending_local_repair_threads(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    reviewer_login: str,
    claimed: Sequence[ClaimedReviewThread],
    *,
    allow_incomplete: bool = False,
    allow_ordinary_roots: bool = False,
) -> Tuple[ClaimedReviewThread, ...]:
    """Keep completed repair roots in independent validation after UI resolution."""
    from .durable_repair_allowance import GenerationLifecycleState, RepairAllowanceLedger

    snapshot = RepairAllowanceLedger().get_snapshot("https://api.github.com", repo_name, pr_number)
    generation = snapshot.get_outstanding_generation()
    if generation is None or generation.owning_identity != "local-review-repair" or generation.lifecycle_state != GenerationLifecycleState.PENDING_REVALIDATION:
        return tuple(claimed)
    settled = {item.blocker_id for item in generation.settlements}
    pending = set(generation.covered_blocker_ids) - settled
    threads = github_client.get_pr_review_threads_strict(repo_name, pr_number)
    try:
        authenticated_controller_login: str | ControllerAuthorSet = controller_author_set_for_client(github_client, repo_name)
    except ControllerIdentityHistoryError as exc:
        if any((comment.body or "").lstrip().startswith(CLOSURE_RECEIPT_PREFIX) for thread in threads for comment in thread.comments):
            raise
        logger.warning(f"Could not authenticate local-repair housekeeping ownership for PR #{pr_number}: {exc}")
        authenticated_controller_login = ""
    existing = {thread.thread_id: thread for thread in claimed}
    selected_existing = []
    retained = []
    found = set()
    for thread in threads:
        if not thread.comments:
            continue
        identity = _review_feedback_identity(f"{repo_name}#{pr_number}:local:", thread, 0)
        if identity not in pending:
            continue
        found.add(identity)
        current = existing.get(thread.id)
        if current is not None and not thread.comments_truncated and current.root_comment_database_id == thread.comments[0].database_id:
            # Already-classified claims retain their supported reviewer authority.
            selected_existing.append(current)
            continue
        root = thread.comments[0]
        if allow_ordinary_roots and not thread.comments_truncated and root.database_id is not None and not any(root.body.lstrip().startswith(heading) for heading in _ADVERSARIAL_THREAD_HEADINGS):
            # The durable generation owns this exact ordinary root for scoped
            # verification, without granting automatic thread-closure authority.
            selected_existing.append(
                ClaimedReviewThread(
                    thread_id=thread.id,
                    root_comment_database_id=root.database_id,
                    root_author_login=root.author_login,
                    original_finding=root.body,
                    discussion="\n\n".join(f"{comment.author_login or '(unknown author)'}: {comment.body}" for comment in thread.comments),
                    discussion_evidence_digest=substantive_discussion_digest(thread, authenticated_controller_login),
                )
            )
            continue
        # Resolution is presentation state, never independent correctness evidence.
        retained.append(replace(thread, is_resolved=False))
    promoted = _allow_older_head_adversarial_threads(
        ClaimedReviewThreadGateState(
            blocking_unresolved=tuple(retained),
            authenticated_controller_login=authenticated_controller_login,
        ),
        reviewer_login,
        forced=True,
    )
    if not allow_incomplete and (found != pending or promoted.blocking_unresolved):
        raise RuntimeError("pending local repair roots are missing, incomplete, or unauthenticated")
    return tuple(selected_existing) + tuple(promoted.claimed)


def _verify_pending_local_correction(
    github_client: Any,
    repo_name: str,
    pr_data: dict,
    config: AutomationConfig,
    actions: List[str],
    processing_status: Optional[Any],
    *,
    retry_failed: bool = False,
) -> None:
    """Verify the pending generation once, without starting a full PR review."""
    from .local_review_validation import run_pending_local_repair_verification

    pr_number = int(pr_data["number"])
    head_sha = str((pr_data.get("head") or {}).get("sha") or "")
    try:
        if github_client.get_pull_request_head_sha_strict(repo_name, pr_number) != head_sha:
            actions.append(f"Deferred local correction verification for PR #{pr_number}: the published repair changed the head; refresh the PR before verification")
            _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.DEFERRED, {"route_disposition": "LOCAL_EXECUTION", "local_phase": "awaiting_validation", "effect": "local-validation-head-refresh", "examined_head": head_sha})
            if processing_status is not None:
                processing_status.outcome = PRProcessingOutcome.DEFERRED
            return
        reviewer_identity = resolve_reviewer_app_identity(repo_name)

        def publish(result: AdversarialValidationResult, may_send: bool, require_current_binding: Callable[[], None]) -> bool:
            if github_client.get_pull_request_head_sha_strict(repo_name, pr_number) != head_sha:
                return False
            expected = format_adversarial_review_summary(result, head_sha)
            for review in github_client.get_pr_reviews_strict(repo_name, pr_number):
                login = _comment_value(_comment_value(review, "user") or {}, "login", "")
                if reviewer_identity.matches_login(login) and _comment_value(review, "body", "") == expected and _comment_value(review, "commit_id", "") == head_sha:
                    return True
            if not may_send:
                return False

            def new_effect_refusal() -> str:
                refusal = _pr_automation_new_effect_refusal(github_client, repo_name, pr_number)
                if refusal:
                    return refusal
                # The writer can spend time gathering history and checking the contract.
                # Recheck external evidence last on every authorization, including pre-POST.
                require_current_binding()
                return ""

            return publish_adversarial_review(repo_name, pr_number, head_sha, result, new_effect_authorizer=new_effect_refusal).success

        observed_targets: dict[str, ClaimedReviewThread] = {}

        def select_threads() -> Tuple[ClaimedReviewThread, ...]:
            state = _get_claimed_review_thread_state(github_client, repo_name, pr_number, config=config)
            if state.lookup_error:
                raise RuntimeError(state.lookup_error)
            selected = _include_pending_local_repair_threads(github_client, repo_name, pr_number, reviewer_identity.login, state.claimed, allow_incomplete=True, allow_ordinary_roots=True)
            claimed_ids = {thread.thread_id for thread in state.claimed}
            observed_targets.update((thread.thread_id, thread) for thread in selected if thread.thread_id in claimed_ids or (reviewer_identity.matches_login(thread.root_author_login) and any(thread.original_finding.lstrip().startswith(heading) for heading in _ADVERSARIAL_THREAD_HEADINGS)))
            return selected

        with contextlib.ExitStack() as sources:
            result = run_pending_local_repair_verification(
                repo_name,
                pr_number,
                head_sha,
                select_threads=select_threads,
                linked_issue_contract=lambda: get_linked_issues_context(github_client, repo_name, pr_data.get("body", ""), pr_data),
                worktree=lambda: isolated_pr_head_worktree(repo_name, pr_number, head_sha),
                external_source=lambda: Path(sources.enter_context(isolated_pr_head_worktree(repo_name, pr_number, head_sha))),
                publish=publish,
                head_is_current=lambda: github_client.get_pull_request_head_sha_strict(repo_name, pr_number) == head_sha,
                retry_failed=retry_failed,
                github_client=github_client,
            )
        pending_count = len(result.unverified_local_repairs)
        # External verification settles only the allowance generation. Ordinary review owns finding closure.
        if not result.external_correction_request_id and any(item.status == "ADDRESSED" and item.thread_id in observed_targets for item in result.thread_dispositions):
            closure = resolve_addressed_review_threads(github_client, repo_name, pr_number, head_sha, tuple(observed_targets.values()), result.thread_dispositions, ledger=CanonicalPRBlockerLedger(), base_sha=str((pr_data.get("base") or {}).get("sha") or ""))
            unfinished = tuple(getattr(closure, "unfinished_outcomes", ()))
            actions.append(f"Scoped local correction thread closure for PR #{pr_number}: {len(closure)} confirmed, {len(unfinished)} unfinished")
            _record_pr_stage(pr_number, "pr.review-thread-closure", f"pr#{pr_number} review-thread closure", Outcome.BLOCKED if unfinished else Outcome.COMPLETED, {"confirmed_count": len(closure), "unfinished_count": len(unfinished), "effect": "local-validation-scoped", "examined_head": head_sha})
        outcome = Outcome.BLOCKED if pending_count else Outcome.COMPLETED
        actions.append(f"Scoped local correction verification for PR #{pr_number}: {len(result.thread_dispositions)} disposition(s), {pending_count} target(s) NOT verified; no full PR validation was started")
        reasons = list(dict.fromkeys(item.reason for item in result.unverified_local_repairs))
        for reason in reasons:
            actions.append(f"Local correction verification pending for PR #{pr_number}: {reason}")
        _record_pr_stage(
            pr_number,
            "pr.repair-delegation",
            f"pr#{pr_number} repair delegation",
            outcome,
            {
                "route_disposition": "LOCAL_EXECUTION",
                "local_phase": "awaiting_validation" if pending_count else "validation_complete",
                "effect": "local-validation-scoped",
                "explicit_retry_requested": retry_failed,
                "external_correction_request_id": result.external_correction_request_id,
                "external_correction_source_job": result.external_correction_source_job,
                "generation_id": result.local_repair_generation_id,
                "examined_head": head_sha,
                "unverified_count": pending_count,
                "unverified_targets": [asdict(item) for item in result.unverified_local_repairs],
            },
        )
        if processing_status is not None:
            processing_status.outcome = PRProcessingOutcome.DEFERRED
            processing_status.target_reason = "; ".join(reasons) if reasons else "Scoped local correction verification completed; full PR validation is still required"
    except Exception as exc:
        reason = redact_string(str(exc))[:2000]
        actions.append(f"Local repair verification failed for PR #{pr_number}: {reason}; no full PR validation was started")
        _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.FAILED, {"route_disposition": "LOCAL_EXECUTION", "local_phase": "awaiting_validation", "effect": "local-validation-scoped", "reason": reason})
        if processing_status is not None:
            processing_status.error = reason
            processing_status.outcome = PRProcessingOutcome.FAILED


def _comment_value(comment: Any, key: str, default: Any = None) -> Any:
    """Read a field from either a REST dictionary or a GhApi object."""
    return comment.get(key, default) if isinstance(comment, dict) else getattr(comment, key, default)


def _add_unique_pr_comment(github_client: Any, repo_name: str, pr_number: int, body: str) -> bool:
    """Post an informational comment only when the same body is not present."""
    comments = github_client.get_pr_comments(repo_name, pr_number)
    if isinstance(comments, list):
        normalized_body = body.strip()
        for comment in comments:
            existing_body = _comment_value(comment, "body", "")
            if isinstance(existing_body, str) and existing_body.strip() == normalized_body:
                logger.info(f"Skipped duplicate informational comment on PR #{pr_number}")
                return False
    github_client.add_comment_to_pr(repo_name, pr_number, body)
    return True


def _get_codex_review_state(github_client: Any, repo_name: str, pr_number: int) -> CodexReviewState:
    """Return Codex review presence/completion without tying it to a reviewed SHA."""
    try:
        strict_getter = getattr(type(github_client), "get_pr_comments_strict", None)
        if callable(strict_getter):
            comments = github_client.get_pr_comments_strict(repo_name, pr_number)
        else:
            comments = github_client.get_pr_comments(repo_name, pr_number)
    except Exception as e:
        logger.error(f"Failed to inspect Codex review state for PR #{pr_number}: {e}")
        return CodexReviewState(lookup_error=str(e))

    for comment in reversed(comments):
        body = _comment_value(comment, "body", "")
        user = _comment_value(comment, "user") or {}
        login = _comment_value(user, "login", "")
        if login != CODEX_REVIEW_BOT_LOGIN or not isinstance(body, str) or CODEX_REVIEW_SUMMARY_MARKER not in body:
            continue

        code_review_row = next((line for line in body.splitlines() if "Code Review" in line and line.lstrip().startswith("|")), "")
        columns = [column.strip() for column in code_review_row.split("|")]
        status_column = columns[2] if len(columns) > 2 else ""
        return CodexReviewState(present=True, completed=bool(re.search(r"\bCompleted\b", status_column, re.IGNORECASE)))

    return CodexReviewState()


def _get_adversarial_validation_eligibility(github_client: Any, repo_name: str, pr_data: Dict[str, Any]) -> AdversarialValidationEligibility:
    """Use the same verified Issue-oracle resolver as validation context."""
    resolution = resolve_issue_oracles(github_client, repo_name, pr_data=pr_data)
    if resolution.error:
        logger.error(f"Failed to verify adversarial-validation eligibility: {resolution.error}")
        return AdversarialValidationEligibility(lookup_error=resolution.error)
    return AdversarialValidationEligibility(issue_numbers=tuple(issue.number for issue in resolution.issues))


def has_unresolved_review_threads(
    github_client: Any,
    repo_name: str,
    pr_number: int,
) -> bool:
    """Check if a pull request has unresolved review threads.

    Args:
        github_client: GitHub client instance or None
        repo_name: Repository name (owner/repo)
        pr_number: Pull request number

    Returns:
        True if at least one review thread is unresolved, False otherwise.
    """
    try:
        client = github_client or GitHubClient.get_instance()
        if hasattr(client, "has_unresolved_review_threads"):
            res = client.has_unresolved_review_threads(repo_name, pr_number)
            if isinstance(res, bool):
                return res
            if isinstance(res, (list, tuple)):
                return any(not getattr(t, "is_resolved", False) for t in res)
            if res is True:
                return True
            return False
        elif hasattr(client, "get_pr_review_threads"):
            threads = client.get_pr_review_threads(repo_name, pr_number)
            if isinstance(threads, (list, tuple)):
                return any(not getattr(t, "is_resolved", False) for t in threads)
            return False
        return False
    except Exception as e:
        logger.error(f"Error checking unresolved review threads for PR #{pr_number}: {e}")
        return False


def _get_review_thread_gate_state(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    config: Optional[AutomationConfig] = None,
) -> ReviewThreadGateState:
    """Fetch review threads strictly in production so lookup errors fail closed."""
    try:
        client = github_client or GitHubClient.get_instance()
        strict_getter = getattr(type(client), "get_pr_review_threads_strict", None)
        if callable(strict_getter):
            threads = client.get_pr_review_threads_strict(repo_name, pr_number)
            unresolved = [thread for thread in threads if not thread.is_resolved]
            if config is not None and not _is_pr_adversarial_validation_enabled(config, repo_name):
                try:
                    reviewer_identity = resolve_reviewer_app_identity(repo_name)
                    unresolved = [thread for thread in unresolved if not is_authoritative_adversarial_thread(thread, repo_name, reviewer_identity)]
                except Exception as exc:
                    logger.error(f"Could not resolve reviewer identity in review thread gate: {exc}")
            return ReviewThreadGateState(has_unresolved=bool(unresolved))
        return ReviewThreadGateState(has_unresolved=has_unresolved_review_threads(client, repo_name, pr_number))
    except Exception as e:
        logger.error(f"Failed strict review-thread lookup for PR #{pr_number}: {e}")
        return ReviewThreadGateState(lookup_error=str(e))


def _record_non_jules_pr_attribution(repo_name: str, pr_data: Dict[str, Any], github_client: Optional[Any] = None) -> AttributionResult | None:
    """Reestablish durable non-Jules ownership without provider effects."""
    # Never accept a marker supplied by a caller or a stale metadata object.
    # Only the durable resolver below may establish unrelated ownership.
    pr_data.pop("_verified_codex_pr_origin", None)
    pr_data.pop("_verified_non_jules_pr_origin", None)
    try:
        from .issue_publication_recovery import resolve_recovered_publication_origin

        recovered_origin = resolve_recovered_publication_origin(repo_name, pr_data, github_client)
        if recovered_origin:
            pr_data["_verified_non_jules_pr_origin"] = recovered_origin
            return None
    except Exception as exc:
        # A retained recovery is independent operator authority, never native
        # Codex publication proof or permission to erase historical Jules data.
        return AttributionResult(AttributionDisposition.UNAVAILABLE, boundary=f"Manual publication provenance unavailable: {exc}", managed_revalidation=True)
    try:
        from .cloud_run import CloudRunRepository
        from .codex_pr_attribution import CodexPrAttributionRepository, resolve_codex_pr_origin

        runs = CloudRunRepository(repo_name)
        result = resolve_codex_pr_origin(
            repo_name,
            pr_data,
            runs,
            CodexPrAttributionRepository(repo_name),
            github_client=github_client,
        )
        if result.managed_revalidation:
            pr_data["_codex_pr_attribution_required"] = True
            return result
        linked_issues = _resolve_pr_issue_numbers(repo_name, pr_data, None)
        has_accepted_codex_work = any(run.provider == "codex-cloud" and run.submission_outcome == "accepted" for issue_number in linked_issues for run in runs.list_for_issue(issue_number))
        if _is_codex_pr(pr_data) or has_accepted_codex_work or result.origin is not None:
            pr_data["_codex_pr_attribution_required"] = True
        if result.disposition is AttributionDisposition.CONFLICT:
            return result
        if result.disposition is AttributionDisposition.VERIFIED and result.origin is not None:
            pr_data["_verified_codex_pr_origin"] = result.origin.task_id
            pr_data["_verified_non_jules_pr_origin"] = f"codex-cloud:{result.origin.task_id}"
        logger.debug(f"Codex PR attribution for #{pr_data.get('number')}: {result.disposition.value} ({result.boundary})")
    except Exception as exc:
        # An unclassified bookkeeping error supplies no Codex origin or retry evidence.
        logger.warning(f"Codex PR attribution unavailable for #{pr_data.get('number')}: {type(exc).__name__}")

    if pr_data.get("_verified_non_jules_pr_origin"):
        return None
    try:
        from .cloud_manager import CloudManager

        bindings = CloudManager(repo_name).read_bindings_strict()
        # Cloud bindings are keyed by Issue, not PR number.
        sessions = {session for _, session in _extract_session_id_candidates(str(pr_data.get("body") or ""))}
        for issue_number in _resolve_pr_issue_numbers(repo_name, pr_data, None):
            binding = bindings.get(str(issue_number))
            if binding is not None and binding.provider == "claude-routine" and binding.task_id in sessions:
                pr_data["_verified_non_jules_pr_origin"] = f"{binding.provider}:{binding.task_id}"
                return None
    except Exception as exc:
        logger.warning(f"Cloud PR attribution unavailable for #{pr_data.get('number')}: {type(exc).__name__}")

    # These established publication identities combine author and branch/body
    # evidence; bot authorship or a PR number by itself never authorizes the
    # bypass.  The caller supplies a current production PR observation.
    author = (get_pr_author_login(pr_data) or "").casefold()
    raw_head = pr_data.get("head")
    head = raw_head if isinstance(raw_head, dict) else {}
    head_ref = str(head.get("ref") or pr_data.get("headRefName") or pr_data.get("head_branch") or "")
    if author == "dependabot[bot]" and head_ref.startswith("dependabot/"):
        pr_data["_verified_non_jules_pr_origin"] = f"dependabot:{head_ref}"
    elif any(marker in str(pr_data.get("body") or "") for marker in ("<!-- auto-coder:local-llm -->", "<!-- auto-coder:local -->")):
        controller_identity = None
        if author.endswith("[bot]") and github_client is not None:
            try:
                controller_identity = github_client.get_authenticated_controller_identity(repo_name)
            except Exception as exc:
                logger.warning(f"Controller identity unavailable for local PR #{pr_data.get('number')}: {type(exc).__name__}")
        if _is_local_llm_pr(pr_data, controller_identity):
            pr_data["_verified_non_jules_pr_origin"] = f"local:{head_ref or 'publication-marker'}"
    return None


def _record_codex_pr_attribution(repo_name: str, pr_data: Dict[str, Any]) -> None:
    """Compatibility entry point for callers that request Codex attribution."""
    _record_non_jules_pr_attribution(repo_name, pr_data)


def evaluate_retired_jules_ingress(github_client: Any, repo_name: str, pr_data: Dict[str, Any], *, refresh_metadata: bool = True) -> LifecycleDecision:
    """Apply the same read-only origin fence before every PR ingress effect."""
    # Reduced queue/list snapshots are not enough to prove publication origin.
    # Reuse the existing uncached safety read before any policy may mutate the PR.
    head = pr_data.get("head")
    reduced_snapshot = "body" not in pr_data or not isinstance(head, dict) or not isinstance(head.get("ref"), str)
    if (refresh_metadata or reduced_snapshot) and callable(getattr(type(github_client), "get_pull_request_metadata_strict", None)):
        refreshed, metadata_error = _resolve_pr_safety_metadata(github_client, repo_name, pr_data)
        if metadata_error or refreshed.get("number") != pr_data.get("number"):
            reason = metadata_error or "GitHub returned a different PR identity"
            decision = LifecycleDecision(ArtifactClassification.UNKNOWN, False, False, f"authoritative PR origin lookup failed: {reason}")
            _record_pr_stage(
                pr_data["number"],
                "pr.speculative-jules-authority",
                f"pr#{pr_data['number']} speculative Jules authority",
                Outcome.DEFERRED,
                {"classification": decision.classification.value, "reason": decision.reason},
            )
            return decision
        if refreshed is not pr_data:
            pr_data.clear()
            pr_data.update(refreshed)
    attribution = _record_non_jules_pr_attribution(repo_name, pr_data, github_client)
    return _evaluate_pr_origin_authority(github_client, repo_name, pr_data, attribution)


def _evaluate_pr_origin_authority(github_client: Any, repo_name: str, pr_data: Dict[str, Any], attribution: AttributionResult | None) -> LifecycleDecision:
    lifecycle = get_speculative_jules_lifecycle(
        github_client,
        possible_retired_ownership=_has_retired_provider_bot_origin(pr_data),
    )
    decision = LifecycleDecision()
    if lifecycle is not None:
        issue_numbers = _resolve_pr_issue_numbers(repo_name, pr_data, github_client)
        decision = lifecycle.evaluate_pr(repo_name, pr_data["number"], tuple(issue_numbers), pr_data)
    if attribution is not None and (decision.classification is ArtifactClassification.LEGACY or decision.empty_unassociated_history):
        retry = attribution.source_read_retry
        if retry is not None:
            retry_at = max(time.time() + max(PROCESSING_FAILURE_BACKOFF_SECONDS, retry.retry_after_seconds), retry.rate_limit_reset)
            _record_pr_stage(
                pr_data["number"],
                "pr.codex-origin-revalidation",
                f"pr#{pr_data['number']} Codex origin revalidation",
                Outcome.DEFERRED,
                {"reason": attribution.boundary, "http_status": retry.status, "retry_not_before": retry_at},
            )
            return LifecycleDecision(ArtifactClassification.UNKNOWN, False, False, attribution.boundary, retry_at)
        if attribution.managed_revalidation or not decision.allow_ordinary_processing:
            decision = LifecycleDecision(ArtifactClassification.UNKNOWN, False, False, attribution.boundary)
    if not decision.allow_ordinary_processing:
        _record_pr_stage(
            pr_data["number"],
            "pr.speculative-jules-authority",
            f"pr#{pr_data['number']} speculative Jules authority",
            Outcome.DEFERRED,
            {"classification": decision.classification.value, "cleanup_pending": decision.cleanup_pending, "reason": decision.reason},
        )
    return decision


def _pr_automation_decision(github_client: Any, repo_name: str, pr_number: int):
    from .pr_automation_guard import assess_pr_automation

    decision = assess_pr_automation(github_client, repo_name, pr_number)
    if decision.allowed:
        from .managed_implementation_contract import ManagedImplementationContracts
        from .pr_automation_guard import PRGuardDecision

        try:
            ManagedImplementationContracts(github_client).resolve_pr(repo_name, pr_number)
        except Exception as exc:
            decision = PRGuardDecision("deferred", f"Managed product PR authority is unavailable: {exc}", decision.head_sha, decision.observed_commits)
    if not decision.allowed:
        _record_pr_stage(
            pr_number,
            "pr.automation-pause" if decision.paused else "pr.automation-stop",
            f"pr#{pr_number} {decision.reason}" if decision.paused else f"pr#{pr_number} automation stop",
            Outcome.BLOCKED if decision.blocked else Outcome.DEFERRED,
            {"reason": decision.reason, "head_sha": decision.head_sha, "observed_commits": decision.observed_commits, "commit_limit": decision.commit_limit, "revert_sha": decision.revert_sha},
        )
    return decision


def _require_pr_automation(github_client: Any, repo_name: str, pr_number: int) -> None:
    decision = _pr_automation_decision(github_client, repo_name, pr_number)
    if not decision.allowed:
        raise PRAutomationRefused(decision)


def process_pull_request(
    github_client: Any,
    config: AutomationConfig,
    repo_name: str,
    pr_data: Dict[str, Any],
    *,
    force_adversarial_validation: bool = False,
    adversarial_validation_scheduler: Optional[AdversarialValidationScheduler] = None,
    stage_routing: Optional[IssueStageRoutingStore] = None,
    implementation_slots: Optional[ImplementationSlotRepository] = None,
    local_repair_context: Optional[LocalPRRepairContext] = None,
) -> ProcessedPRResult:
    """Process a single pull request through ordinary provider-neutral gates."""
    with _local_pr_repair_scope(local_repair_context):
        return _process_pull_request_impl(
            github_client,
            config,
            repo_name,
            pr_data,
            force_adversarial_validation=force_adversarial_validation,
            adversarial_validation_scheduler=adversarial_validation_scheduler,
        )


def _defer_pr_at_ingress(result: ProcessedPRResult, decision: LifecycleDecision) -> ProcessedPRResult:
    result.priority = "cleanup" if decision.cleanup_pending else "defer"
    result.outcome = PRProcessingOutcome.DEFERRED
    result.actions_taken = [decision.fenced_action]
    if decision.retry_not_before is not None:
        result.retry_not_before = decision.retry_not_before
        result.target_reason = decision.reason
    return result


def _process_pull_request_impl(
    github_client: Any,
    config: AutomationConfig,
    repo_name: str,
    pr_data: Dict[str, Any],
    *,
    force_adversarial_validation: bool = False,
    adversarial_validation_scheduler: Optional[AdversarialValidationScheduler] = None,
) -> ProcessedPRResult:
    try:
        processed_pr = ProcessedPRResult(
            pr_data=pr_data,
            actions_taken=[],
            priority=None,
            analysis=None,
        )

        pr_number = pr_data["number"]
        _require_pr_automation(github_client, repo_name, pr_number)

        # All public ingress origins use the same pre-effect authority.
        decision = evaluate_retired_jules_ingress(github_client, repo_name, pr_data)
        if not decision.allow_ordinary_processing:
            return _defer_pr_at_ingress(processed_pr, decision)

        try:
            from .durable_repair_allowance import reconcile_unfulfilled_grant_reevaluations

            reconcile_unfulfilled_grant_reevaluations(repo_name)
        except Exception as exc:
            logger.debug(f"Could not reconcile unfulfilled grant reevaluations: {exc}")

        # Resolve the execution origin before any diff, CI, merge, or checkout
        # behavior. ``work`` is Codex Cloud's shared/transient branch identity,
        # not a safe identity for an independently managed task.
        unsafe_branch_result = _reject_unsafe_codex_cloud_pr(github_client, repo_name, pr_data, config, refresh_metadata=False)
        if unsafe_branch_result.metadata_error:
            processed_pr.actions_taken = list(unsafe_branch_result.actions)
            processed_pr.priority = "defer"
            processed_pr.outcome = PRProcessingOutcome.DEFERRED
            _record_pr_stage(pr_number, "pr.unsafe-branch-recovery", f"pr#{pr_number} unsafe-branch recovery", Outcome.DEFERRED, {"reason": unsafe_branch_result.metadata_error})
            return processed_pr
        pr_data = unsafe_branch_result.authoritative_pr_data or pr_data
        processed_pr.pr_data = pr_data
        if unsafe_branch_result.closed:
            processed_pr.actions_taken = unsafe_branch_result.actions
            processed_pr.priority = "close"
            _record_pr_stage(pr_number, "pr.unsafe-branch-recovery", f"pr#{pr_number} unsafe-branch recovery", Outcome.COMPLETED, {"effect": "closed", "reissue_delivered": unsafe_branch_result.reissue_delivered})
            return processed_pr

        attribution = _record_non_jules_pr_attribution(repo_name, pr_data, github_client)
        if isinstance(attribution, AttributionResult) and attribution.managed_revalidation:
            decision = _evaluate_pr_origin_authority(github_client, repo_name, pr_data, attribution)
            if not decision.allow_ordinary_processing:
                return _defer_pr_at_ingress(processed_pr, decision)

        # Attribution just cleared caller-supplied markers and verified this
        # exact PR. A recovered local publication has no Cloud link to write.
        # Skip only that optional projection, never a later authority gate.
        recovered = str(pr_data.get("_verified_non_jules_pr_origin", "")).startswith(("operator-recovery:", "operator-recovery-continuation:"))
        projection_action = "" if recovered else _codex_projection_action(_link_codex_cloud_pr_to_issue(repo_name, pr_data, github_client))

        # Claude Routine still uses its durable task binding to recover the
        # source Issue. Retired Jules URLs are no longer parsed by the shared
        # candidate extractor and therefore cannot enter this boundary.
        _link_supported_provider_pr_to_issue(repo_name, pr_data, github_client)

        # Close PRs with zero effective diff before any further processing.
        # This runs before the @auto-coder label check so empty PRs left from earlier
        # runs are closed and their source issues retried immediately.
        empty_pr_result = _close_empty_pr(github_client, repo_name, pr_data, config)
        if empty_pr_result.closed:
            processed_pr.actions_taken = [*([projection_action] if projection_action else []), *empty_pr_result.actions]
            processed_pr.priority = "close"
            _record_pr_stage(pr_number, "pr.empty-pr-recovery", f"pr#{pr_number} empty-PR recovery", Outcome.COMPLETED, {"effect": "closed", "issue_numbers": list(empty_pr_result.issue_numbers)})
            return processed_pr

        # Skip immediately if PR already has @auto-coder label
        with LabelManager(
            github_client,
            repo_name,
            pr_number,
            item_type="pr",
            skip_label_add=not force_adversarial_validation,
            known_labels=pr_data.get("labels"),
        ) as should_process:
            if not should_process:
                logger.info(f"Skipping PR #{pr_number} - already has @auto-coder label")
                get_trace_logger().log("PR Processing", f"Skipping PR #{pr_number} - already processed", item_type="pr", item_number=pr_number, details={"skip_reason": "already_processed"})
                _record_pr_stage(pr_number, "pr.admission", f"pr#{pr_number} admission", Outcome.SKIPPED, {"reason": "already_processed"})
                processed_pr.actions_taken = [*([projection_action] if projection_action else []), "Skipped - already being processed (@auto-coder label present)"]
                return processed_pr

        # Extract PR information
        branch_name = pr_data.get("head", {}).get("ref")
        pr_body = pr_data.get("body", "")
        related_issues = []
        if pr_body:
            # Extract linked issues from PR body
            related_issues = extract_linked_issues_from_pr_body(pr_body)

        with ProgressStage(
            "PR",
            pr_number,
            "Processing",
            related_issues=related_issues,
            branch_name=branch_name,
        ):
            try:
                get_trace_logger().log("PR Processing", f"Processing PR #{pr_number}", item_type="pr", item_number=pr_number, details={"branch": branch_name})

                mergeable = pr_data.get("mergeable", True)
                get_trace_logger().log("Merge Check", f"Mergeable status for PR #{pr_number}: {mergeable}", item_type="pr", item_number=pr_number, details={"mergeable": mergeable})

                # Always use _take_pr_actions for unified processing
                # This ensures tests that mock _take_pr_actions continue to work
                logger.info(f"PR #{pr_number}: Processing for issue resolution and merge")
                processed_pr.priority = "fix"

                # Process using _take_pr_actions
                processed_pr_result = _process_pr_for_fixes(
                    github_client,
                    repo_name,
                    pr_data,
                    config,
                    force_adversarial_validation=force_adversarial_validation,
                    adversarial_validation_scheduler=adversarial_validation_scheduler,
                    project_codex_task=False,
                )
                processed_pr.actions_taken = [*([projection_action] if projection_action else []), *processed_pr_result.actions_taken]
                processed_pr.priority = processed_pr_result.priority
                processed_pr.analysis = processed_pr_result.analysis
                processed_pr.outcome = processed_pr_result.outcome
                processed_pr.retry_not_before = processed_pr_result.retry_not_before
                processed_pr.repair_result = processed_pr_result.repair_result
                processed_pr.final_gate = processed_pr_result.final_gate
                processed_pr.target_reason = processed_pr_result.target_reason
                # Copy error if it was set
                if processed_pr_result.error:
                    processed_pr.error = processed_pr_result.error

                get_trace_logger().log("Decision", f"Finished processing PR #{pr_number}", item_type="pr", item_number=pr_number, details={"actions_taken": processed_pr.actions_taken, "error": processed_pr.error})

            finally:
                # Clear progress header after processing
                newline_progress()

        return processed_pr

    except PRAutomationRefused as exc:
        refusal = exc.decision
        return ProcessedPRResult(pr_data=pr_data, actions_taken=[refusal.reason], priority="blocked" if refusal.blocked else "defer", outcome=PRProcessingOutcome.BLOCKED if refusal.blocked else PRProcessingOutcome.DEFERRED, target_reason=refusal.reason)
    except GitHubRequestError as e:
        pr_number = pr_data.get("number", "unknown")
        revision = str(pr_data.get("head", {}).get("sha") or "")
        obligation = get_pending_work_store(repo_name).defer(
            WorkIdentity(repo_name, f"pr:{pr_number}", PR_PROCESSING_STAGE, revision),
            e,
            (PR_PROCESSING_REFRESH_EFFECT, PR_PROCESSING_STAGE),
        )
        logger.warning(
            "Deferred PR #{} after GitHub operational failure {}; next eligible at {}",
            pr_number,
            obligation.reason.value,
            obligation.not_before,
        )
        _record_pr_stage(pr_number, "pr.strict-refresh", f"pr#{pr_number} strict refresh", Outcome.DEFERRED, {"reason": obligation.reason.value})
        return ProcessedPRResult(
            pr_data=pr_data,
            actions_taken=[f"Deferred GitHub-dependent work: {obligation.reason.value}"],
            priority="defer",
            analysis=None,
            error=str(e),
            outcome=PRProcessingOutcome.DEFERRED,
        )
    except DevelopmentAdmissionRefused as e:
        return ProcessedPRResult(pr_data=pr_data, actions_taken=[str(e)], priority="defer", outcome=PRProcessingOutcome.DEFERRED)
    except Exception as e:
        pr_number = pr_data.get("number", "unknown")
        logger.error(f"Failed to process PR #{pr_number}: {e}")
        get_trace_logger().log("Error", f"Exception processing PR #{pr_number}: {e}", item_type="pr", item_number=pr_number, details={"error": str(e)})  # type: ignore
        _record_pr_stage(pr_number, "pr.execution", f"pr#{pr_number} execution", Outcome.FAILED, {"error": str(e)})
        return ProcessedPRResult(
            pr_data=pr_data,
            actions_taken=[f"Error processing PR: {str(e)}"],
            priority="error",
            analysis=None,
            error=str(e),
            outcome=PRProcessingOutcome.FAILED,
        )


def _is_feature_slotless_dependabot_pr(pr_obj: Any) -> bool:
    """Only the actual GitHub Dependabot author is exempt from feature slots."""
    if (get_pr_author_login(pr_obj) or "").lower() != "dependabot[bot]":
        return False
    if isinstance(pr_obj, dict) and isinstance(pr_obj.get("user"), dict):
        return str(pr_obj["user"].get("login") or "").lower() == "dependabot[bot]"
    return True


def _has_local_implementation_origin(pr_obj: Any) -> bool:
    """Apply the established local publication signals without actor recursion."""
    if not isinstance(pr_obj, dict):
        return False
    body = str(pr_obj.get("body") or "")
    if any(marker in body for marker in ("<!-- auto-coder:local-llm -->", "<!-- auto-coder:local -->")):
        return True
    head_branch = pr_obj.get("head_branch") or (pr_obj.get("head") or {}).get("ref") or ""
    if re.match(r"^issue-\d+(?:[_/]attempt-\d+)?$", str(head_branch)):
        return True
    return bool(re.search(r"\bThis PR addresses issue #\d+", body) or "Auto-Coder: Address issue #" in body)


def _has_retired_provider_bot_origin(pr_obj: Any) -> bool:
    """Return durable negative provenance for the retired provider bot.

    This is deliberately author-only. Legacy URLs, titles, branch names and
    Auto-Coder prose are not ownership evidence and cannot grant local repair.
    """
    return (get_pr_author_login(pr_obj) or "").casefold().startswith("google-labs-jules")


def _is_dependency_bot_login(login: str) -> bool:
    """Identify dependency services that cannot use the controller exception."""
    return "dependabot" in login or "renovate" in login


def _is_dependabot_pr(pr_obj: Any, controller_identity: Optional[Any] = None) -> bool:
    """Return True if the PR is authored by a dependency bot.

    Dependency bots include Dependabot, Renovate, and accounts whose login
    ends with '[bot]' when IGNORE_DEPENDABOT_PRS is enabled.
    """
    try:
        login = get_pr_author_login(pr_obj)
        if not login:
            return False
        login_lower = login.lower()
        if _is_dependency_bot_login(login_lower):
            return True
        # Only the proven repository controller may combine its App identity
        # with local-origin evidence to retain the ordinary local route.  Text
        # alone must never let an unrelated bot escape dependency-bot policy.
        identity_login = str(getattr(controller_identity, "login", "") or "").casefold()
        identity_id = getattr(controller_identity, "account_id", None)
        author = pr_obj.get("user", {}) if isinstance(pr_obj, dict) else getattr(pr_obj, "user", {})
        author_id = author.get("id") if isinstance(author, dict) else getattr(author, "id", None)
        if author_id is None and isinstance(pr_obj, dict):
            author_id = pr_obj.get("author_id")
        proven_controller = login_lower.casefold() == identity_login and (identity_id is None or author_id == identity_id)
        if proven_controller and _has_local_implementation_origin(pr_obj):
            return False
        if login_lower.endswith("[bot]"):
            return True
    except Exception:
        # Best-effort detection only; never fail hard here
        return False
    return False


@dataclass(frozen=True)
class DependencyBotAdmissionDecision:
    """Outcome of the common dependency-bot processing-policy gate (Issue #1995).

    ``allowed`` is False exactly when the evaluated PR must not acquire an
    implementation reservation; ``outcome``/``reason`` then describe the
    refusal so the caller can produce a specific ``SKIPPED``/``DEFERRED``
    result instead of success or a capacity-limit explanation.
    """

    allowed: bool
    outcome: Optional[ExplicitTargetOutcome] = None
    reason: str = ""


def _dependency_bot_flag_decision(
    is_dependency_bot: bool,
    ignore_dependabot_prs: bool,
    auto_merge_dependabot_prs: bool,
) -> Optional[DependencyBotAdmissionDecision]:
    """Classification/configuration portion of the dependency-bot gate.

    Shared by ``evaluate_dependency_bot_admission`` (the mandatory common
    admission gate) and the optional collector prefilter in
    ``AutomationEngine._get_candidates`` (Issue #1995, REQ-008). Returns a
    final decision for a positively identified non-bot PR, an
    ``IGNORE_DEPENDABOT_PRS``-excluded dependency-bot PR, or a dependency-bot
    PR under neither restrictive flag (ordinary processing, including normal
    repair of failing CI). Returns ``None`` when the dependency-bot PR
    additionally requires the readiness confirmation gated by
    ``AUTO_MERGE_DEPENDABOT_PRS``.
    """
    if not is_dependency_bot:
        return DependencyBotAdmissionDecision(allowed=True)
    if ignore_dependabot_prs:
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.SKIPPED,
            reason="dependency-bot PR excluded by IGNORE_DEPENDABOT_PRS",
        )
    if not auto_merge_dependabot_prs:
        return DependencyBotAdmissionDecision(allowed=True)
    return None


def _dependency_bot_readiness_decision(
    *,
    is_open: Optional[bool],
    mergeable: Any,
    ci_error: Optional[str],
    ci_pending: bool,
    ci_success: bool,
) -> DependencyBotAdmissionDecision:
    """Readiness portion of the dependency-bot gate for ``AUTO_MERGE_DEPENDABOT_PRS``.

    Pure function shared by ``evaluate_dependency_bot_admission`` (which
    supplies fresh, same-HEAD facts) and the optional ``_get_candidates``
    prefilter (which supplies facts it already collected for priority
    calculation), so both apply identical readiness semantics (Issue #1995,
    REQ-002, REQ-003, REQ-006, REQ-008). ``is_open=None`` and a non-boolean
    ``mergeable`` are treated as not-yet-known rather than failing, so
    unavailable evidence defers instead of skipping.
    """
    if is_open is False:
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.SKIPPED,
            reason="dependency-bot PR is no longer open",
        )
    if is_open is None:
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.DEFERRED,
            reason="dependency-bot PR open state is not yet known",
        )
    if not isinstance(mergeable, bool):
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.DEFERRED,
            reason="dependency-bot PR mergeability is not yet known",
        )
    if mergeable is not True:
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.SKIPPED,
            reason="dependency-bot PR is not mergeable",
        )
    if ci_error is not None:
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.DEFERRED,
            reason=f"dependency-bot PR CI observation is unavailable ({ci_error})",
        )
    if ci_pending or not ci_success:
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.SKIPPED,
            reason="dependency-bot PR CI is not passing",
        )
    return DependencyBotAdmissionDecision(allowed=True)


def _fetch_authoritative_dependency_bot_pr(
    client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    pr_number: int,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Fetch cache-bypassing PR metadata when the client supports it (REQ-005).

    A client without ``get_pull_request_metadata_strict`` (e.g. a lightweight
    test double) falls back to the caller-supplied ``pr_data`` unchanged;
    production ``GitHubClient`` always implements strict retrieval.
    """
    getter = getattr(type(client), "get_pull_request_metadata_strict", None)
    if not callable(getter):
        return pr_data, None
    try:
        refreshed = client.get_pull_request_metadata_strict(repo_name, pr_number)
    except Exception as exc:
        return None, str(exc)
    if not isinstance(refreshed, dict):
        return None, "GitHub returned malformed PR metadata"
    return refreshed, None


def evaluate_dependency_bot_admission(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    local_job_store: Optional[LocalJobStore] = None,
) -> DependencyBotAdmissionDecision:
    """Common dependency-bot processing-policy gate.

    This is the mandatory common admission boundary in
    ``AutomationEngine._process_single_candidate_unified_impl`` (Issue #1995,
    REQ-004). It must run before any logical implementation reservation, new
    execution, or admission-related PR membership is created for a PR
    candidate, and it always obtains fresh, same-HEAD facts rather than
    reusing whatever the caller's candidate data already carries (REQ-005).
    """
    client = github_client or GitHubClient.get_instance()
    try:
        controller_identity = client.get_authenticated_controller_identity(repo_name)
    except Exception:
        controller_identity = None
    is_actual_dependabot = _is_feature_slotless_dependabot_pr(pr_data)
    flag_decision = _dependency_bot_flag_decision(_is_dependabot_pr(pr_data, controller_identity), config.IGNORE_DEPENDABOT_PRS, config.AUTO_MERGE_DEPENDABOT_PRS)
    if is_actual_dependabot and config.IGNORE_DEPENDABOT_PRS:
        return flag_decision or DependencyBotAdmissionDecision(False, ExplicitTargetOutcome.SKIPPED, "dependency-bot PR excluded by IGNORE_DEPENDABOT_PRS")
    participation = None
    if is_actual_dependabot and local_job_store is not None:
        try:
            participation = local_job_store.get_dependabot_repair_participation_strict(repo_name, int(pr_data.get("number") or 0))
        except (LocalJobStoreUnavailable, ValueError) as exc:
            return DependencyBotAdmissionDecision(False, ExplicitTargetOutcome.DEFERRED, str(exc))

    # Actual Dependabot PRs still need the serialized participation decision
    # when auto-merge is disabled: that flag selects ordinary processing, but
    # must not bypass adoption of an authoritative terminal failure.
    if flag_decision is not None and (not is_actual_dependabot or not flag_decision.allowed or local_job_store is None):
        return flag_decision

    pr_number = pr_data.get("number")
    if not isinstance(pr_number, int) or isinstance(pr_number, bool):
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.DEFERRED,
            reason="dependency-bot PR number is unavailable for readiness evaluation",
        )

    def _fetch() -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        return _fetch_authoritative_dependency_bot_pr(client, repo_name, pr_data, pr_number)

    refreshed, fetch_error = _fetch()
    if fetch_error is not None or refreshed is None:
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.DEFERRED,
            reason=f"authoritative dependency-bot PR metadata is unavailable ({fetch_error})",
        )

    if is_actual_dependabot and local_job_store is not None:
        if refreshed.get("number") != pr_number or not get_pr_author_login(refreshed):
            return DependencyBotAdmissionDecision(False, ExplicitTargetOutcome.DEFERRED, "Dependabot target identity unavailable")
        if not _is_feature_slotless_dependabot_pr(refreshed):
            return DependencyBotAdmissionDecision(False, ExplicitTargetOutcome.SKIPPED, "Dependabot author changed")
        if refreshed.get("state") == "closed" or refreshed.get("merged") or refreshed.get("merged_at"):
            return DependencyBotAdmissionDecision(False, ExplicitTargetOutcome.SKIPPED, "Dependabot PR is closed")
        if participation is not None:
            if refreshed.get("state") != "open":
                return DependencyBotAdmissionDecision(False, ExplicitTargetOutcome.DEFERRED, "Dependabot PR state unavailable")
            return DependencyBotAdmissionDecision(True, reason="Dependabot compatibility-repair participation recorded")

    def _is_open(pr: Dict[str, Any]) -> Optional[bool]:
        state = pr.get("state")
        return None if state is None else state == "open"

    pre_ci_decision = _dependency_bot_readiness_decision(
        is_open=_is_open(refreshed),
        mergeable=refreshed.get("mergeable"),
        ci_error=None,
        ci_pending=False,
        ci_success=True,
    )
    # A known unmergeable state may coexist with an actionable CI failure.
    # It cannot establish participation by itself, but it must not prevent the
    # current CI authority from deciding whether compatibility repair applies.
    if not pre_ci_decision.allowed and refreshed.get("mergeable") is not False:
        return pre_ci_decision

    head = refreshed.get("head")
    head_sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(head_sha, str) or not head_sha:
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.DEFERRED,
            reason="dependency-bot PR head SHA is unavailable",
        )

    ci_result = _check_github_actions_status(repo_name, refreshed, config, client)
    ci_error = ci_result.error if (not ci_result.success and not ci_result.in_progress) else None
    readiness_decision = _dependency_bot_readiness_decision(
        is_open=_is_open(refreshed),
        mergeable=refreshed.get("mergeable"),
        ci_error=ci_error,
        ci_pending=ci_result.in_progress,
        ci_success=ci_result.success,
    )
    if not readiness_decision.allowed:
        # A current terminal failure is the only state that can establish the
        # durable ordinary-repair route. Pending/empty/unavailable evidence
        # retains the dependency-only decision.
        if is_actual_dependabot and local_job_store is not None and readiness_decision.outcome is ExplicitTargetOutcome.SKIPPED and _is_automatic_test_fix_enabled(config, repo_name):
            from .ci_repair_authority import current_ci_failure_authority
            from .local_job_handoff import DependabotRepairParticipation

            with current_ci_failure_authority(client, repo_name, pr_number, head_sha, recovery_policies=config.CI_CANCELLATION_RECOVERY) as authority:
                if authority.allowed:
                    head = refreshed.get("head") or {}
                    base = refreshed.get("base") or {}
                    head_repo = head.get("repo") or {}
                    base_repo = base.get("repo") or {}
                    if str(head_repo.get("full_name") or "") != repo_name:
                        return DependencyBotAdmissionDecision(
                            False,
                            ExplicitTargetOutcome.SKIPPED,
                            "Dependabot compatibility repair requires a same-repository head",
                        )
                    try:
                        local_job_store.record_dependabot_repair_participation(
                            DependabotRepairParticipation(
                                repository=repo_name,
                                pr_number=pr_number,
                                head_repository=str(head_repo.get("full_name") or repo_name),
                                head_ref=str(head.get("ref") or ""),
                                admitted_head_sha=head_sha,
                                base_repository=str(base_repo.get("full_name") or repo_name),
                                base_ref=str(base.get("ref") or ""),
                                admitted_base_identity=str(base.get("sha") or base.get("ref") or ""),
                                source_evidence_identity="|".join(authority.failure_identities),
                            )
                        )
                    except (LocalJobStoreUnavailable, ValueError) as exc:
                        return DependencyBotAdmissionDecision(False, ExplicitTargetOutcome.DEFERRED, str(exc))
                    _record_pr_stage(
                        pr_number,
                        "pr.dependabot-repair-participation",
                        f"pr#{pr_number} Dependabot compatibility repair participation",
                        Outcome.COMPLETED,
                        {"repository": repo_name, "head_sha": head_sha, "reason": authority.reason},
                    )
                    return DependencyBotAdmissionDecision(True, reason="Dependabot compatibility-repair participation recorded")
        return readiness_decision

    # Re-confirm the same-HEAD open/mergeable facts after the CI read
    # completes: a change accepted during the read must fence this older
    # evidence rather than let it authorize admission (REQ-005 of Issue #1995).
    reconfirmed, reconfirm_error = _fetch()
    if reconfirm_error is not None or reconfirmed is None:
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.DEFERRED,
            reason=f"authoritative dependency-bot PR metadata is unavailable ({reconfirm_error})",
        )
    reconfirmed_head = reconfirmed.get("head")
    reconfirmed_sha = reconfirmed_head.get("sha") if isinstance(reconfirmed_head, dict) else None
    if _is_open(reconfirmed) is not True or reconfirmed.get("mergeable") is not True or reconfirmed_sha != head_sha:
        return DependencyBotAdmissionDecision(
            allowed=False,
            outcome=ExplicitTargetOutcome.DEFERRED,
            reason="dependency-bot PR state changed during readiness evaluation",
        )

    return DependencyBotAdmissionDecision(allowed=True)


def _is_empty_pr(
    pr_data: Dict[str, Any],
    repo_name: Optional[str] = None,
    github_client: Optional[Any] = None,
) -> bool:
    """Check if a pull request has no effective diff against its base branch.

    Do not use commit count as the emptiness check, as an empty PR may still contain commits.

    Args:
        pr_data: Pull request data dictionary
        repo_name: Optional repository name for fetching diff if changed_files not in pr_data
        github_client: Optional GitHub client for fetching diff if changed_files not in pr_data

    Returns:
        True if the PR has zero effective diff, False otherwise
    """
    changed_files = pr_data.get("changed_files")
    if changed_files is not None and isinstance(changed_files, int):
        return changed_files == 0

    additions = pr_data.get("additions")
    deletions = pr_data.get("deletions")
    if isinstance(additions, int) and isinstance(deletions, int):
        if additions > 0 or deletions > 0:
            return False
        if additions == 0 and deletions == 0:
            return True

    if repo_name and github_client:
        pr_number = pr_data.get("number")
        if pr_number is not None:
            try:
                diff = github_client.get_pr_diff(repo_name, pr_number)
                if isinstance(diff, str):
                    return len(diff.strip()) == 0
            except Exception as e:
                logger.debug(f"Failed to fetch PR diff for empty check on #{pr_number}: {e}")

    return False


def _resolve_pr_issue_numbers(
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Any,
    *,
    include_body_links: bool = True,
    include_session_history: bool = True,
) -> List[int]:
    """Resolve associated source issue numbers for a PR using body, session ID, branch, or title.

    Args:
        repo_name: Repository name (owner/repo)
        pr_data: PR data dictionary
        github_client: GitHub client instance

    Returns:
        List of unique issue numbers associated with the PR
    """
    body = pr_data.get("body", "") or ""
    if include_body_links:
        issue_numbers = extract_linked_issues_from_pr_body(body)
        if issue_numbers:
            return issue_numbers

    if include_session_history:
        resolved_issue = _resolve_supported_provider_issue_number(repo_name, pr_data, github_client)
        if resolved_issue:
            return [resolved_issue]

    # Additional generic fallback: check branch name for patterns like "issue-123" or "fix-123"
    branch_name = ""
    if isinstance(pr_data.get("head"), dict):
        branch_name = pr_data.get("head", {}).get("ref", "")
    if not branch_name:
        branch_name = pr_data.get("head_branch", "") or ""
    if branch_name:
        match = re.search(r"\b(?:issue|fix)[-_](\d+)\b", branch_name, re.IGNORECASE)
        if match:
            return [int(match.group(1))]

    # Additional generic fallback: check PR title
    pr_title = pr_data.get("title", "") or ""
    if pr_title:
        match = re.search(r"(?:issue|fix|close|resolve)s?\s*#(\d+)", pr_title, re.IGNORECASE)
        if match:
            return [int(match.group(1))]

    return []


def _is_cloud_run_retry_blocked(
    repo_name: str,
    issue_number: int,
    pr_number: int,
    reason: str,
) -> bool:
    """Return True if a durable `CloudRun` policy forbids a new attempt.

    Looks up the `CloudRun` (if any) persisted for the issue's current
    attempt and, when one exists, associates `pr_number` with it and asks
    its provider policy whether `reason` authorizes a new attempt. Issues
    with no persisted `CloudRun` (e.g. Jules, or any other path not yet
    migrated to this lifecycle) are unaffected and always return False so
    their existing behavior is preserved (see issue #1607, REQ-006/REQ-007).

    Centralizing this lookup keeps provider-name branching out of PR
    processing call sites (REQ-008): the actual retry decision comes from
    `cloud_run_policies.get_policy_for_provider()`.
    """
    try:
        from .cloud_run import CloudRunEvent, CloudRunRepository
        from .cloud_run_policies import get_policy_for_provider

        attempt = get_current_attempt(repo_name, issue_number)
        cloud_run_repo = CloudRunRepository(repo_name)
        run = cloud_run_repo.get(issue_number, attempt)
        if run is None:
            return False

        policy = get_policy_for_provider(run.provider)
        if policy is None:
            return False

        # Preserve this PR's association with the run without disturbing any
        # other PR already associated with it.
        cloud_run_repo.add_pull_request(issue_number, attempt, pr_number)

        event = CloudRunEvent(run=run, reason=reason, proposed_attempt=attempt + 1)
        return not policy.allow_new_attempt(event)
    except Exception as e:
        logger.error(f"Failed to evaluate CloudRun retry policy for issue #{issue_number}: {e}")
        return False


def _retry_linked_issue_after_cloud_reissue_failure(
    github_client: Any,
    repo_name: str,
    issue_number: int,
    pr_number: int,
    config: AutomationConfig,
    actions: List[str],
) -> None:
    """Release a linked issue to the ordinary attempt policy after failed delivery."""
    try:
        issue_obj = github_client.get_issue(repo_name, issue_number)
        state = issue_obj.get("state") if isinstance(issue_obj, dict) else getattr(issue_obj, "state", None)
        if state == "closed":
            github_client.reopen_issue(
                repo_name,
                issue_number,
                f"Auto-Coder: Reopening issue #{issue_number} because Codex Cloud could not reissue PR #{pr_number}.",
            )
            actions.append(f"Reopened closed issue #{issue_number}")
    except Exception as exc:
        logger.error(f"Failed to check/reopen issue #{issue_number}: {exc}")

    try:
        new_attempt = increment_attempt(repo_name, issue_number)
        actions.append(f"Incremented attempt for issue #{issue_number} to {new_attempt}")
    except Exception as exc:
        logger.error(f"Failed to increment attempt for issue #{issue_number}: {exc}")
        actions.append(f"Failed to increment attempt for issue #{issue_number}: {exc}")


def _reject_unsafe_codex_cloud_pr(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    *,
    refresh_metadata: bool = True,
) -> UnsafeCodexCloudPRResult:
    """Close a Codex Cloud PR published from the shared remote ``work`` branch.

    The originating task, rather than Auto-Coder's local checkout, must create
    the replacement branch and PR. Successful delivery deliberately retains
    each issue's processing label and attempt so no competing implementation is
    started. Failed task resolution or delivery releases the issue to the
    existing retry path.
    """
    result = UnsafeCodexCloudPRResult()
    if config.development_pr_admission is not None:
        try:
            config.development_pr_admission.require(repo_name, pr_data.get("number"), pr_data)
            config.development_pr_admission.require(repo_name, pr_data.get("number"), github_client.get_pull_request_metadata_strict(repo_name, pr_data["number"]))
        except Exception:
            result.metadata_error = "Development PR admission changed or scope is unavailable"
            result.actions = [result.metadata_error]
            return result
    authoritative_pr_data, metadata_error = _resolve_pr_safety_metadata(github_client, repo_name, pr_data, refresh=refresh_metadata)
    if config.development_pr_admission is not None and not metadata_error:
        try:
            config.development_pr_admission.require(repo_name, pr_data.get("number"), authoritative_pr_data)
        except DevelopmentAdmissionRefused as exc:
            metadata_error = str(exc)
    result.authoritative_pr_data = authoritative_pr_data
    if metadata_error:
        result.metadata_error = metadata_error
        result.actions.append(f"Skipping PR #{pr_data['number']}: authoritative branch safety could not be established ({metadata_error})")
        return result
    pr_data = authoritative_pr_data
    if not _is_unsafe_codex_cloud_branch(pr_data):
        return result

    if pr_data.get("state") == "closed":
        result.closed = True
        result.actions.append(f"Unsafe Codex Cloud PR #{pr_data['number']} on shared remote branch 'work' is already closed")
        return result

    pr_number = int(pr_data["number"])
    if config.review_without_merge_pr_url:
        result.metadata_error = "Unsafe branch recovery requires PR closure, prohibited by --review-without-merge"
        result.actions.append(result.metadata_error)
        return result
    exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
    if exhaustion_info and exhaustion_info.is_exhausted:
        result.actions.append(f"Skipping unsafe branch recovery for PR #{pr_number}: repair allowance exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}")
        publish_exhaustion_comment_deduped(github_client, repo_name, pr_number, exhaustion_info)
        return result

    issue_numbers = _resolve_pr_issue_numbers(repo_name, pr_data, github_client)
    client = github_client or GitHubClient.get_instance()
    _require_pr_automation(client, repo_name, pr_number)
    client.close_pr(
        repo_name,
        pr_number,
        "Auto-Coder: Closing this Codex Cloud PR because its remote head branch `work` is a shared, transient identity. A replacement PR must be published from a task-specific branch.",
    )
    _remove_reviewer_sessions_for_closed_pr(repo_name, pr_number)
    result.closed = True
    result.actions.append(f"Closed unsafe Codex Cloud PR #{pr_number} on shared remote branch 'work'")

    task_id = _resolve_codex_cloud_task_id(repo_name, pr_data, github_client)
    delivered = False
    if task_id:
        prompt = Template(get_prompt_template("codex_cloud.unsafe_work_branch_reissue")).safe_substitute(
            pr_number=pr_number,
            issue_numbers=", ".join(f"#{number}" for number in issue_numbers) or "the linked issue",
        )
        try:
            from .codex_cloud_client import CodexCloudClient

            delivered = CodexCloudClient(repo_name=repo_name).send_followup(task_id, prompt)
        except Exception as exc:
            logger.warning(f"Could not request Codex Cloud reissue for PR #{pr_number}: {exc}")
            result.actions.append(f"Failed to request Codex Cloud reissue for PR #{pr_number}: {exc}")
    else:
        result.actions.append(f"Cannot request Codex Cloud reissue for PR #{pr_number}: no originating task found")

    if delivered:
        result.reissue_delivered = True
        result.actions.append(f"Requested Codex Cloud task '{task_id}' to publish a replacement PR from a task-specific branch")
        for issue_number in issue_numbers:
            result.actions.append(f"Preserved issue #{issue_number} in the in-flight Codex Cloud reissue flow")
    else:
        for issue_number in issue_numbers:
            _retry_linked_issue_after_cloud_reissue_failure(client, repo_name, issue_number, pr_number, config, result.actions)
    return result


def _close_empty_pr(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
) -> EmptyPRResult:
    """Close a PR that has no effective diff against the base branch and requeue its source issue.

    When an empty PR is detected:
    1. Skip normal review/merge/LLM processing for that PR.
    2. Close the empty PR on GitHub.
    3. Resolve the source issue(s) using existing PR-to-Issue association logic.
    4. Reopen the source issue(s) if closed.
    5. Increment the source issue's attempt counter.
    6. Remove the @auto-coder label so the issue can be processed again.

    Args:
        github_client: GitHub client instance
        repo_name: Repository name (owner/repo)
        pr_data: PR data dictionary
        config: Automation configuration

    Returns:
        EmptyPRResult; ``closed`` is True if the PR was closed due to having no diff.
    """
    result = EmptyPRResult()
    pr_number = pr_data.get("number")
    if pr_number is None:
        return result
    pr_number = int(pr_number)

    try:
        if pr_data.get("state") == "closed":
            _remove_reviewer_sessions_for_closed_pr(repo_name, pr_number)
            logger.debug(f"PR #{pr_number} is already closed, skipping empty PR check")
            return result

        exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
        if exhaustion_info and exhaustion_info.is_exhausted:
            result.actions.append(f"Skipping empty PR recovery for PR #{pr_number}: repair allowance exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}")
            publish_exhaustion_comment_deduped(github_client, repo_name, pr_number, exhaustion_info)
            return result

        # The Codex Cloud branch-safety recovery owns these PRs, including
        # empty ones. AutomationEngine calls this helper while collecting and
        # dispatching candidates before process_pull_request reaches its safety
        # gate, so closing here would bypass the originating-task follow-up and
        # incorrectly release the linked issue for a competing implementation.
        if _is_unsafe_codex_cloud_branch(pr_data):
            logger.debug(f"Deferring empty PR #{pr_number} to Codex Cloud unsafe-branch recovery")
            return result

        if not _is_empty_pr(pr_data, repo_name=repo_name, github_client=github_client):
            return result

        if config.review_without_merge_pr_url:
            from .pr_automation_guard import PRGuardDecision

            raise PRAutomationRefused(PRGuardDecision("deferred", "Empty PR closure prohibited by --review-without-merge"))

        logger.info(f"PR #{pr_number} has zero effective diff against base branch. Closing it.")

        issue_numbers = _resolve_pr_issue_numbers(repo_name, pr_data, github_client)

        close_comment = f"Auto-Coder: Closing PR #{pr_number} because it has no effective diff against the base branch."
        if issue_numbers:
            close_comment += " Eligible linked issue(s) will be retried with an incremented attempt count."
        client = github_client or GitHubClient.get_instance()
        _require_pr_automation(client, repo_name, pr_number)
        client.close_pr(repo_name, pr_number, close_comment)
        _remove_reviewer_sessions_for_closed_pr(repo_name, pr_number)
        result.closed = True
        result.actions.append(f"Closed empty PR #{pr_number} (zero effective diff)")
        get_trace_logger().log(
            "Empty PR",
            f"Closed empty PR #{pr_number}",
            item_type="pr",
            item_number=pr_number,
            details={"linked_issues": issue_numbers},
        )

        if not issue_numbers:
            logger.warning(f"No linked issue found for closed empty PR #{pr_number}, cannot increment attempt")
            result.actions.append(f"No linked issue found for empty PR #{pr_number} to increment attempt")
            return result

        for issue_number in issue_numbers:
            if _is_cloud_run_retry_blocked(repo_name, issue_number, pr_number, reason="empty_pr"):
                # The PR belongs to a durable CloudRun (e.g. Codex Cloud) whose
                # policy does not authorize an automatic new attempt from an
                # empty PR alone. Closing the PR must stay a PR-local action:
                # the Issue attempt is not incremented, the @auto-coder label
                # is not released, and no replacement task is enqueued (see
                # issue #1607).
                result.actions.append(f"Preserved issue #{issue_number} at its current attempt (CloudRun manual-only retry policy; empty PR #{pr_number} closed)")
                continue

            # Reopen the source issue if it was closed
            try:
                issue_obj = client.get_issue(repo_name, issue_number)
                if issue_obj:
                    state = issue_obj.get("state") if isinstance(issue_obj, dict) else getattr(issue_obj, "state", None)
                    if state == "closed":
                        logger.info(f"Reopening closed issue #{issue_number} due to empty PR #{pr_number}")
                        reopen_comment = f"Auto-Coder: Reopening issue #{issue_number} because PR #{pr_number} had no effective diff."
                        client.reopen_issue(repo_name, issue_number, reopen_comment)
                        result.actions.append(f"Reopened closed issue #{issue_number}")
            except Exception as e:
                logger.error(f"Failed to check/reopen issue #{issue_number}: {e}")

            try:
                new_attempt = increment_attempt(repo_name, issue_number)
                result.actions.append(f"Incremented attempt for issue #{issue_number} to {new_attempt}")
            except Exception as e:
                logger.error(f"Failed to increment attempt for issue #{issue_number}: {e}")
                result.actions.append(f"Failed to increment attempt for issue #{issue_number}: {e}")

            result.issue_numbers.append(issue_number)

    except PRAutomationRefused:
        raise
    except Exception as e:
        logger.error(f"Error handling empty PR #{pr_number}: {e}")

    return result


def _resolve_current_implementation_generation(
    stage_routing: IssueStageRoutingStore,
    implementation_slots: Optional[ImplementationSlotRepository],
    repo_name: str,
    issue_number: int,
) -> Optional[str]:
    """Best-effort read of the Issue's current Implementation generation (G).

    Prefers the freshly reconciled pending Implementation lane item (set by
    ordinary per-cycle routing); falls back to the generation already bound
    to a durable production owner when the Issue's implementation already
    started once. Returns ``None`` when neither is available -- callers must
    treat this as "cannot establish G right now", never guess one (Issue
    #2286 REQ-001).
    """
    lane_item = stage_routing.get(repo_name, IMPLEMENTATION_STAGE, issue_number)
    if lane_item is not None:
        return lane_item.generation
    if implementation_slots is not None:
        try:
            return implementation_slots.implementation_generation(ImplementationOwner("issue", issue_number))
        except Exception as exc:
            logger.debug(f"Cannot read implementation generation for issue #{issue_number}: {exc}")
    return None


def _get_mergeable_state(
    repo_name: str,
    pr_data: Dict[str, Any],
    _config: AutomationConfig,
    github_client: Optional[GitHubClient] = None,
) -> Dict[str, Optional[Any]]:
    """Get latest mergeable state using existing data with optional refresh."""
    from auto_coder.util.gh_cache import GitHubClient as SharedGitHubClient

    mergeable = pr_data.get("mergeable")
    merge_state_status = pr_data.get("mergeStateStatus")

    # Refresh mergeability only when value is unknown
    if mergeable is None:
        try:
            client = github_client or GitHubClient.get_instance()
            if isinstance(client, SharedGitHubClient):
                api = client.api_for(repo_name, required_permissions={"pull_requests": "read"})
            else:
                api = get_ghapi_client(client.token)
            owner, repo = repo_name.split("/")

            # API: api.pulls.get(owner, repo, pull_number)
            pr_details = api.pulls.get(owner, repo, pull_number=pr_data.get("number"))
            mergeable = pr_details.get("mergeable", mergeable)
            merge_state_status = pr_details.get("mergeStateStatus", merge_state_status)
        except Exception as e:
            logger.debug(f"Unable to refresh mergeable state for PR #{pr_data.get('number')}: {e}")

    return {"mergeable": mergeable, "merge_state_status": merge_state_status}


def _admit_ordinary_cloud_conflict_handoff(
    repo_name: str,
    pr_number: int,
    admitted: Dict[str, Any],
    github_client: Any,
) -> Optional[PRRepairResult]:
    """Route an exact, freshly confirmed conflict before checkout preparation."""
    if any(marker in str(admitted.get("body") or "") for marker in _LOCAL_REPAIR_MARKERS) or _has_retired_provider_bot_origin(admitted):
        return None
    resolution = _resolve_cloud_task_origin(repo_name, admitted, github_client)
    origin = resolution.origin
    if origin is None or origin.provider not in {"codex-cloud", "claude-routine"}:
        return None

    try:
        live = github_client.get_pull_request_metadata_strict(repo_name, pr_number)
    except Exception as exc:
        return PRRepairResult(RepairDisposition.DEFERRED, reason=f"authoritative conflict evidence is unavailable: {exc}")

    admitted_head = admitted.get("head") or {}
    admitted_base = admitted.get("base") or {}
    live_head = live.get("head") if isinstance(live, dict) else None
    live_base = live.get("base") if isinstance(live, dict) else None
    expected = (
        admitted_head.get("ref"),
        admitted_head.get("sha"),
        admitted_base.get("ref"),
        admitted_base.get("sha"),
    )
    observed = (
        live_head.get("ref") if isinstance(live_head, dict) else None,
        live_head.get("sha") if isinstance(live_head, dict) else None,
        live_base.get("ref") if isinstance(live_base, dict) else None,
        live_base.get("sha") if isinstance(live_base, dict) else None,
    )
    conflict_state = str(live.get("mergeable_state") or live.get("mergeStateStatus") or "").lower() if isinstance(live, dict) else ""
    exact_conflict = all(isinstance(value, str) and value for value in expected) and observed == expected and live.get("state") == "open" and live.get("merged") is False and live.get("mergeable") is False and conflict_state == "dirty"
    if not exact_conflict:
        return PRRepairResult(RepairDisposition.DEFERRED, reason="authoritative PR metadata did not confirm the admitted open conflict tuple")

    return _dispatch_cloud_conflict_repair(
        repo_name,
        {**live, "number": pr_number},
        github_client,
        resolved_origin=origin,
    )


def _start_mergeability_remediation(
    pr_number: int,
    merge_state_status: Optional[str],
    repo_name: str = "",
    github_client: Optional[GitHubClient] = None,
    *,
    review_without_merge: bool = False,
) -> PRActionList:
    """Implement mergeability remediation flow for non-mergeable PRs.

    This function handles the end-to-end flow for non-mergeable PRs:
    1. Get PR details and determine the base branch
    2. Checkout the PR branch
    3. Update from the base branch
    4. Resolve conflicts using existing helpers (including package-lock handling)
    5. Push the updated branch
    6. Mark PR as processed once push succeeds (via ACTION_FLAG:SKIP_ANALYSIS)

    Args:
        pr_number: PR number
        merge_state_status: Current merge state status from GitHub
        repo_name: Repository containing the pull request
        github_client: Repository-bound client from the ordinary PR handler

    Returns:
        List of action strings describing what was done
    """
    actions = PRActionList()
    state_text = merge_state_status or "unknown"

    if repo_name:
        exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
        if exhaustion_info and exhaustion_info.is_exhausted:
            actions.append(f"Mergeability remediation stopped for PR #{pr_number}: repair allowance exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}")
            client = github_client
            if client is None:
                try:
                    client = GitHubClient.get_instance()
                except Exception:
                    pass
            publish_exhaustion_comment_deduped(client, repo_name, pr_number, exhaustion_info)
            return actions

    try:
        log_action(f"Starting mergeability remediation for PR #{pr_number} (state: {state_text})")
        actions.append(f"Starting mergeability remediation for PR #{pr_number} (state: {state_text})")
        get_trace_logger().log("Remediation", f"Starting remediation for PR #{pr_number}", item_type="pr", item_number=pr_number, details={"state": state_text})

        # Step 1: Get PR details to determine the base branch and head branch
        try:
            client = github_client or GitHubClient.get_instance()
            api = (
                client.api_for(
                    repo_name,
                    required_permissions={"pull_requests": "read"},
                )
                if github_client is not None
                else get_ghapi_client(client.token)
            )
            owner, repo = repo_name.split("/")

            pr_details = api.pulls.get(owner, repo, pull_number=pr_number)
            base_branch = pr_details.get("base", {}).get("ref", "main")
            head_branch = pr_details.get("head", {}).get("ref")

            if not head_branch:
                error_msg = f"Failed to determine head branch for PR #{pr_number} (head.ref is missing)"
                actions.append(error_msg)
                log_action(error_msg, False)
                return actions

            # Resolve durable cloud ownership before local admission and before
            # any implicit-cwd Git operation. Only a strict uncached read of the
            # same open H/B tuple with an affirmative conflict can authorize the
            # existing typed cloud dispatcher.
            cloud_repair = _admit_ordinary_cloud_conflict_handoff(repo_name, pr_number, {**pr_details, "number": pr_number}, client)
            if cloud_repair is not None:
                actions.repair_result = cloud_repair
                actions.quota_deferred = bool(cloud_repair.retry_not_before)
                actions.retry_not_before = cloud_repair.retry_not_before
                actions.extend(cloud_repair.actions)
                actions.append(cloud_repair.reason)
                if cloud_repair.disposition is RepairDisposition.ACCEPTED_OR_UNCERTAIN:
                    actions.append(f"Mergeability remediation delegated for PR #{pr_number}; deferring until a later pass observes a new head")
                    actions.append("ACTION_FLAG:SKIP_ANALYSIS")
                elif cloud_repair.disposition is RepairDisposition.DEFERRED:
                    actions.append("ACTION_FLAG:SKIP_ANALYSIS")
                return actions

            # A complete authoritative H/B snapshot can be handed directly to
            # the durable local conflict runner.  Do this before any checkout
            # so normal mergeability remediation cannot mutate the controller
            # repository while preparing an admitted local repair.
            head = pr_details.get("head") or {}
            base = pr_details.get("base") or {}
            durable_snapshot = bool(head.get("sha") and head.get("ref") and (head.get("repo") or {}).get("full_name") and base.get("sha") and base.get("ref") and (base.get("repo") or {}).get("full_name"))
            controller_identity = client.get_authenticated_controller_identity(repo_name)
            retired_provider_origin = _has_retired_provider_bot_origin(pr_details)
            selected_local = not (retired_provider_origin or _is_codex_or_claude_pr(pr_details)) and (not _is_dependabot_pr(pr_details, controller_identity) or _has_dependabot_repair_participation(repo_name, {**pr_details, "number": pr_number}))
            if durable_snapshot and selected_local:
                admission = _offer_selected_local_pr_repair(
                    repo_name,
                    {**pr_details, "number": pr_number},
                    RepairKind.MERGE_CONFLICT,
                    client,
                    conflict_eligible=True,
                )
                if admission is not None:
                    actions.repair_result = admission
                    actions.append(admission.reason)
                    return actions
            if retired_provider_origin:
                actions.append(f"Skipped local mergeability remediation for retired-provider PR #{pr_number}")
                return actions

        except Exception as e:
            error_msg = f"Failed to get PR #{pr_number} details via GhApi: {e}"
            actions.append(error_msg)
            log_action(error_msg, False)
            return actions

        actions.append(f"Determined base branch: {base_branch}, head branch: {head_branch} for PR #{pr_number}")

        # Step 2: Ensure PR branch exists and is up to date, then use BranchManager
        # Create minimal PR data for checkout function
        pr_branch_name = head_branch
        pr_data_for_checkout = {"number": pr_number, "head": {"ref": pr_branch_name}}
        remediation_config = AutomationConfig()
        if review_without_merge:
            remediation_config.review_without_merge_pr_url = f"https://github.com/{repo_name}/pull/{pr_number}"
            remediation_config.AUTO_MERGE = False

        # Ensure branch exists and is fetched, but don't switch yet
        prepare_success = _checkout_pr_branch("", pr_data_for_checkout, remediation_config, perform_checkout=False)

        if not prepare_success:
            error_msg = f"Failed to prepare PR #{pr_number} branch ({pr_branch_name})"
            actions.append(error_msg)
            log_action(error_msg, False)
            return actions

        with BranchManager(pr_branch_name) as manager:
            actions.append(f"Checked out PR #{pr_number} branch")

            # Step 3: Update from base branch with conflict resolution
            # The _update_with_base_branch function includes:
            # - Fetching latest changes
            # - Merging base branch
            # - Using _perform_base_branch_merge_and_conflict_resolution for conflicts
            # - Pushing updated branch with retry
            get_trace_logger().log("Remediation", f"Updating base branch for PR #{pr_number}", item_type="pr", item_number=pr_number, details={"step": "update_base"})
            # Preserve the authoritative GitHub PR metadata.  In particular,
            # cloud ownership is carried by the body/author and the exact
            # head/base SHAs are required for conflict-request deduplication.
            remediation_pr_data = dict(pr_details)
            remediation_pr_data["number"] = pr_number
            remediation_pr_data["base_branch"] = base_branch
            update_actions = _update_with_base_branch(repo_name, remediation_pr_data, remediation_config, github_client=client)
            actions.extend(update_actions)
            actions.repair_result = update_actions.repair_result
            actions.quota_deferred = update_actions.quota_deferred
            actions.retry_not_before = update_actions.retry_not_before

            # Step 4: Check for degrading merge detection
        if update_actions.repair_result is not None and update_actions.repair_result.disposition is RepairDisposition.QUALITY_REFUSED and not review_without_merge:
            # LLM determined merge would degrade code quality
            # The _trigger_fallback_for_conflict_failure has already been called in conflict_resolver
            # The linked issues have been reopened and attempt incremented
            # Now we need to close the PR
            _require_pr_automation(client, repo_name, pr_number)
            try:
                get_trace_logger().log("Remediation", f"Degrading merge detected for PR #{pr_number}", item_type="pr", item_number=pr_number, details={"result": "degrading"})
                _record_pr_stage(pr_number, "pr.mergeability-remediation", f"pr#{pr_number} mergeability remediation", Outcome.BLOCKED, {"result": "degrading", "state": state_text})
                client = GitHubClient.get_instance()
                close_comment = "Auto-Coder: Closing PR because LLM determined merge would degrade code quality. The linked issue(s) have been reopened with incremented attempt count."
                client.close_pr(repo_name, pr_number, close_comment)
                _remove_reviewer_sessions_for_closed_pr(repo_name, pr_number)
                actions.append(f"Closed PR #{pr_number} without merging due to quality degradation risk")

                # Checkout main branch after closing PR
                main_branch = AutomationConfig().MAIN_BRANCH
                with checkout_lock():
                    checkout_result = cmd.run_command(["git", "checkout", main_branch])
                if checkout_result.success:
                    actions.append(f"Checked out {main_branch} branch")
                else:
                    logger.warning(f"Failed to checkout {main_branch} branch: {checkout_result.stderr}")
                    actions.append(f"Warning: Failed to checkout {main_branch} branch")
            except Exception as e:
                logger.error(f"Failed to close PR #{pr_number}: {e}")
                actions.append(f"Error closing PR #{pr_number}: {e}")
            return actions

        # Step 5: Verify successful remediation
        # If push succeeded, the action flag will be set
        repair_result = update_actions.repair_result
        if repair_result is not None and repair_result.disposition in {RepairDisposition.NO_UPDATE_NEEDED, RepairDisposition.FAILED}:
            actions[:] = [action for action in actions if action != "ACTION_FLAG:SKIP_ANALYSIS"]
        if repair_result is not None and repair_result.disposition is RepairDisposition.ACCEPTED_OR_UNCERTAIN:
            actions.append(f"Mergeability remediation delegated for PR #{pr_number}; deferring until a later pass observes a new head")
            actions.append("ACTION_FLAG:SKIP_ANALYSIS")
            get_trace_logger().log("Remediation", f"Remediation delegated for PR #{pr_number}", item_type="pr", item_number=pr_number, details={"result": "delegated"})
            _record_pr_stage(pr_number, "pr.mergeability-remediation", f"pr#{pr_number} mergeability remediation", Outcome.ACCEPTED_HANDOFF, {"result": "delegated", "state": state_text})
        elif repair_result is not None and repair_result.disposition is RepairDisposition.APPLIED:
            actions.append(f"Mergeability remediation completed for PR #{pr_number}")
            actions.append("ACTION_FLAG:SKIP_ANALYSIS")
            get_trace_logger().log("Remediation", f"Remediation success for PR #{pr_number}", item_type="pr", item_number=pr_number, details={"result": "success"})
            _record_pr_stage(pr_number, "pr.mergeability-remediation", f"pr#{pr_number} mergeability remediation", Outcome.COMPLETED, {"result": "success", "state": state_text})
        elif repair_result is not None and repair_result.disposition is RepairDisposition.NO_UPDATE_NEEDED:
            actions.append(f"Mergeability remediation found no base update needed for PR #{pr_number}")
            _record_pr_stage(pr_number, "pr.mergeability-remediation", f"pr#{pr_number} mergeability remediation", Outcome.COMPLETED, {"result": "no-update-needed", "state": state_text})
        elif repair_result is not None and repair_result.disposition in {RepairDisposition.DEFERRED, RepairDisposition.REFUSED}:
            actions.append(f"Mergeability remediation deferred for PR #{pr_number}; no repair was confirmed")
            actions.append("ACTION_FLAG:SKIP_ANALYSIS")
            _record_pr_stage(pr_number, "pr.mergeability-remediation", f"pr#{pr_number} mergeability remediation", Outcome.DEFERRED, {"result": "unconfirmed", "state": state_text})
        elif repair_result is None or repair_result.disposition is RepairDisposition.FAILED:
            # Remediation attempted but failed
            actions.append(f"Mergeability remediation failed for PR #{pr_number}")
            get_trace_logger().log("Remediation", f"Remediation failed for PR #{pr_number}", item_type="pr", item_number=pr_number, details={"result": "failed"})
            _record_pr_stage(pr_number, "pr.mergeability-remediation", f"pr#{pr_number} mergeability remediation", Outcome.FAILED, {"result": "failed", "state": state_text})

    except PRAutomationRefused:
        raise
    except Exception as e:
        error_msg = f"Error during mergeability remediation for PR #{pr_number}: {str(e)}"
        logger.error(error_msg)
        actions.append(error_msg)
        log_action(error_msg, False)
        _record_pr_stage(pr_number, "pr.mergeability-remediation", f"pr#{pr_number} mergeability remediation", Outcome.FAILED, {"result": "exception", "state": state_text, "error": str(e)})

    return actions


def _process_pr_for_merge(
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
) -> ProcessedPRResult:
    """Process a passing PR through the shared merge transition workflow.

    This entry point intentionally delegates the decision to ``_handle_pr_merge``
    instead of maintaining a second unresolved-thread gate. In particular, a
    claimed-addressed thread must enter independent adversarial validation here
    exactly as it does during batch processing.
    """
    processed_pr = ProcessedPRResult(
        pr_data=pr_data,
        actions_taken=[],
        priority="merge",
        analysis=None,
    )
    github_client = GitHubClient.get_instance()

    unsafe_branch_result = _reject_unsafe_codex_cloud_pr(github_client, repo_name, pr_data, config)
    if unsafe_branch_result.metadata_error:
        processed_pr.actions_taken = list(unsafe_branch_result.actions)
        processed_pr.outcome = PRProcessingOutcome.DEFERRED
        return processed_pr
    pr_data = unsafe_branch_result.authoritative_pr_data or pr_data
    processed_pr.pr_data = pr_data
    if unsafe_branch_result.closed:
        processed_pr.actions_taken = list(unsafe_branch_result.actions)
        processed_pr.priority = "close"
        return processed_pr

    projection_action = _codex_projection_action(_link_codex_cloud_pr_to_issue(repo_name, pr_data, github_client))

    # Use LabelManager context manager to handle @auto-coder label automatically
    with LabelManager(
        github_client,
        repo_name,
        pr_data["number"],
        item_type="pr",
        config=config,
        known_labels=pr_data.get("labels"),
    ) as should_process:
        if not should_process:
            processed_pr.actions_taken = [*([projection_action] if projection_action else []), "Skipped - already being processed (@auto-coder label present)"]
            return processed_pr

        merge_actions = _handle_pr_merge(github_client, repo_name, pr_data, config, {}, processed_pr)
        processed_pr.actions_taken = [*([projection_action] if projection_action else []), *merge_actions]
        processed_pr.retry_not_before = merge_actions.retry_not_before
        processed_pr.repair_result = merge_actions.repair_result
        processed_pr.final_gate = merge_actions.final_gate
        if any("Successfully merged" in action for action in processed_pr.actions_taken):
            should_process.keep_label()
        return processed_pr


def _process_pr_for_fixes(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    *,
    force_adversarial_validation: bool = False,
    adversarial_validation_scheduler: Optional[AdversarialValidationScheduler] = None,
    project_codex_task: bool = True,
) -> ProcessedPRResult:
    """Process a PR for issue resolution when GitHub Actions are failing or pending."""
    processed_pr = ProcessedPRResult(
        pr_data=pr_data,
        actions_taken=[],
        priority="fix",
        analysis=None,
    )

    unsafe_branch_result = _reject_unsafe_codex_cloud_pr(github_client, repo_name, pr_data, config)
    if unsafe_branch_result.metadata_error:
        processed_pr.actions_taken = list(unsafe_branch_result.actions)
        processed_pr.outcome = PRProcessingOutcome.DEFERRED
        return processed_pr
    pr_data = unsafe_branch_result.authoritative_pr_data or pr_data
    processed_pr.pr_data = pr_data
    if unsafe_branch_result.closed:
        processed_pr.actions_taken = list(unsafe_branch_result.actions)
        processed_pr.priority = "close"
        return processed_pr

    projection_action = _codex_projection_action(_link_codex_cloud_pr_to_issue(repo_name, pr_data, github_client)) if project_codex_task else ""

    # Use LabelManager context manager to handle @auto-coder label automatically
    with LabelManager(github_client, repo_name, pr_data["number"], item_type="pr", config=config) as should_process:
        if not should_process:
            processed_pr.actions_taken = [action for action in (projection_action, "Skipped - already being processed (@auto-coder label present)") if action]
            return processed_pr

        # Use the existing PR actions logic for fixing issues
        with ProgressStage("Fixing issues"):
            try:
                processing_status = ProcessedPRResult(pr_data=pr_data)
                actions = _take_pr_actions(
                    github_client,
                    repo_name,
                    pr_data,
                    config,
                    processing_status,
                    force_adversarial_validation=force_adversarial_validation,
                    adversarial_validation_scheduler=adversarial_validation_scheduler,
                )
                processed_pr.actions_taken = [*([projection_action] if projection_action else []), *actions]
                processed_pr.error = processing_status.error
                processed_pr.outcome = processing_status.outcome
                processed_pr.retry_not_before = processing_status.retry_not_before
                processed_pr.repair_result = processing_status.repair_result
                processed_pr.final_gate = processing_status.final_gate
                processed_pr.target_reason = processing_status.target_reason
                # Retain label on successful merge
                if any("Successfully merged" in action for action in actions):
                    should_process.keep_label()
            except AutoCoderRetryableBackendError as e:
                diagnostic = str(e)
                processed_pr.error = diagnostic
                processed_pr.actions_taken.append(f"Deferred: {diagnostic}")
                processed_pr.outcome = PRProcessingOutcome.DEFERRED
            except Exception as e:
                processed_pr.error = f"Processing failed: {str(e)}"
                processed_pr.actions_taken.append(processed_pr.error)
                processed_pr.outcome = PRProcessingOutcome.FAILED

    return processed_pr


def _take_pr_actions(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    processing_status: Optional[ProcessedPRResult] = None,
    *,
    force_adversarial_validation: bool = False,
    adversarial_validation_scheduler: Optional[AdversarialValidationScheduler] = None,
) -> PRActionList:
    """Take actions on a PR including merge handling and analysis."""
    actions = PRActionList()
    pr_number = pr_data["number"]

    try:
        # First, handle the merge process (GitHub Actions, testing, etc.)
        # This doesn't depend on Gemini analysis
        merge_actions = _handle_pr_merge(
            github_client,
            repo_name,
            pr_data,
            config,
            {},
            processing_status,
            force_adversarial_validation=force_adversarial_validation,
            adversarial_validation_scheduler=adversarial_validation_scheduler,
        )
        actions.extend(merge_actions)
        actions.adversarial_validation_error = getattr(merge_actions, "adversarial_validation_error", None)
        actions.quota_deferred = getattr(merge_actions, "quota_deferred", False)
        actions.retry_not_before = getattr(merge_actions, "retry_not_before", None)
        actions.repair_attempt_started = getattr(merge_actions, "repair_attempt_started", False)
        actions.resulting_head = getattr(merge_actions, "resulting_head", "")
        actions.synchronized = getattr(merge_actions, "synchronized", None)
        actions.repair_result = getattr(merge_actions, "repair_result", None)
        actions.final_gate = getattr(merge_actions, "final_gate", None)
        if processing_status is not None:
            processing_status.retry_not_before = actions.retry_not_before
            processing_status.repair_result = actions.repair_result
            processing_status.final_gate = actions.final_gate
        if actions.quota_deferred and processing_status is not None:
            processing_status.error = None
            processing_status.outcome = PRProcessingOutcome.DEFERRED

        # If merge process completed successfully (PR was merged), skip analysis
        if any("Successfully merged" in action for action in merge_actions):
            actions.append(f"PR #{pr_number} was merged.")
        elif (processing_status is None or processing_status.outcome is not PRProcessingOutcome.FAILED) and ("ACTION_FLAG:SKIP_ANALYSIS" in merge_actions or any("skipping to next PR" in action for action in merge_actions) or any("Skipping merge" in action for action in merge_actions)):
            actions.append(f"PR #{pr_number} processing deferred.")

    except AutoCoderRetryableBackendError:
        raise
    except Exception as e:
        actions.append(f"Error taking PR actions for PR #{pr_number}: {e}")
        if processing_status is not None:
            processing_status.error = str(e)
            processing_status.outcome = PRProcessingOutcome.FAILED

    return actions


def _trigger_fallback_for_pr_failure(
    repo_name: str,
    pr_data: Dict[str, Any],
    failure_reason: str,
) -> None:
    """Trigger fallback by incrementing attempts for linked issues when PR processing fails.

    Args:
        repo_name: Repository name in format 'owner/repo'
        pr_data: PR data dictionary
        failure_reason: Reason for the failure
    """
    try:
        # Extract linked issues from PR body
        pr_body = pr_data.get("body", "")
        if not pr_body:
            logger.debug(f"No PR body found for PR #{pr_data['number']}, cannot extract linked issues")
            return

        linked_issues = extract_linked_issues_from_pr_body(pr_body)

        if not linked_issues:
            logger.debug(f"No linked issues found in PR #{pr_data['number']} body")
            return

        # Identify this failure by the PR state it was observed on, so that a PR that
        # keeps failing without receiving new commits only bumps the attempt once.
        trigger = build_pr_attempt_trigger(pr_data["number"], pr_data.get("head_sha") or (pr_data.get("head") or {}).get("sha"))

        # Increment attempt for each linked issue
        for issue_number in linked_issues:
            try:
                logger.info(f"Incrementing attempt for issue #{issue_number} due to PR #{pr_data['number']} failure: {failure_reason}")
                increment_attempt(repo_name, issue_number, trigger=trigger)
            except Exception as e:
                logger.error(f"Failed to increment attempt for issue #{issue_number}: {e}")
                # Continue with other issues even if one fails
                continue

        logger.info(f"Triggered fallback for {len(linked_issues)} linked issue(s) from PR #{pr_data['number']}")

    except Exception as e:
        logger.error(f"Error triggering fallback for PR #{pr_data['number']}: {e}")


def _apply_pr_actions_directly(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
) -> List[str]:
    """Ask LLM CLI to apply PR fixes directly; avoid posting PR comments.

    Expected LLM output formats:
    - "ACTION_SUMMARY: ..." single line when actions were taken
    - "CANNOT_FIX" when it cannot deterministically fix
    """
    actions = []
    pr_number = pr_data["number"]

    try:
        # Get PR diff for analysis
        with ProgressStage("Getting PR diff"):
            pr_diff = _get_pr_diff(repo_name, pr_number, config)

        # Create action-oriented prompt (no comments)
        with ProgressStage("Creating prompt"):
            # Create analysis prompt
            try:
                prompt = _create_pr_analysis_prompt(repo_name, pr_data, pr_diff, config, github_client)
            except Exception:
                # Fallback for old signature if needed (though we are updating it)
                prompt = _create_pr_analysis_prompt(repo_name, pr_data, pr_diff, config)
            logger.debug(
                "Prepared PR action prompt for #%s (preview: %s)",
                pr_data.get("number", "unknown"),
                prompt[:160].replace("\n", " "),
            )

        # Use LLM CLI to analyze and take actions
        log_action(f"Applying PR actions directly for PR #{pr_number}")

        # Call LLM client
        with ProgressStage("Running LLM"):
            response = get_llm_backend_manager()._run_llm_cli(prompt)

        # Process the response
        if response and len(response.strip()) > 0:
            resp = response.strip()
            # Prefer ACTION_SUMMARY line if present
            summary_line = None
            for line in resp.splitlines():
                if line.startswith("ACTION_SUMMARY:"):
                    summary_line = line
                    break
            if summary_line:
                actions.append(summary_line[: config.MAX_RESPONSE_SIZE])
            elif "CANNOT_FIX" in resp:
                actions.append(f"LLM reported CANNOT_FIX for PR #{pr_data['number']}")
                # Trigger fallback due to LLM failure
                _trigger_fallback_for_pr_failure(repo_name, pr_data, "LLM merge risky/failed (CANNOT_FIX)")
            else:
                # Fallback: record truncated raw response without posting comments
                actions.append(f"LLM response: {resp[: config.MAX_RESPONSE_SIZE]}...")
                # Trigger fallback due to unclear LLM response
                _trigger_fallback_for_pr_failure(repo_name, pr_data, "LLM merge risky/failed (unclear response)")

            # Detect self-merged indication in summary/response
            lower = resp.lower()
            if "merged" in lower or "auto-merge" in lower:
                actions.append(f"Auto-merged PR #{pr_number} based on LLM action")
            else:
                # Stage, commit, and push via helpers (LLM must not commit directly)
                with ProgressStage("Staging changes"):
                    add_res = cmd.run_command(["git", "add", "."])
                    if not add_res.success:
                        actions.append(f"Failed to stage changes: {add_res.stderr}")
                        return actions

                # Commit using centralized helper with dprint retry logic
                with ProgressStage("Committing changes"):
                    commit_msg = f"Auto-Coder: Apply fix for PR #{pr_number}"
                    commit_res = git_commit_with_retry(commit_msg)

                if commit_res.success:
                    actions.append(f"Committed changes for PR #{pr_number}")

                    # Push changes to remote with retry
                    with ProgressStage("Pushing changes"):
                        push_res = git_push()
                        if push_res.success:
                            actions.append(f"Pushed changes for PR #{pr_number}")
                        else:
                            # Push failed - try one more time after a brief pause
                            logger.warning(f"First push attempt failed: {push_res.stderr}, retrying...")

                    if not push_res.success:
                        with ProgressStage("Retrying push"):
                            import time

                            time.sleep(2)
                            retry_push_res = git_push()
                            if retry_push_res.success:
                                actions.append(f"Pushed changes for PR #{pr_number} (after retry)")
                            else:
                                logger.error(f"Failed to push changes after retry: {retry_push_res.stderr}")
                                actions.append(f"CRITICAL: Committed but failed to push changes: {retry_push_res.stderr}")
                                # Trigger fallback due to push failure
                                _trigger_fallback_for_pr_failure(repo_name, pr_data, "Failed to push changes after retry")
                else:
                    # Check if it's a "nothing to commit" case
                    if "nothing to commit" in (commit_res.stdout or ""):
                        actions.append("No changes to commit")
                    else:
                        # Save history and exit immediately
                        context = {
                            "type": "pr",
                            "pr_number": pr_number,
                            "commit_message": commit_msg,
                        }
                        save_commit_failure_history(commit_res.stderr, context, repo_name=None)
                        # This line will never be reached due to sys.exit in save_commit_failure_history
                        actions.append(f"Failed to commit changes: {commit_res.stderr or commit_res.stdout}")
                        # Trigger fallback due to commit failure
                        _trigger_fallback_for_pr_failure(repo_name, pr_data, "Failed to commit changes")
        else:
            actions.append("LLM CLI did not provide a clear response for PR actions")
            # Trigger fallback due to no LLM response
            _trigger_fallback_for_pr_failure(repo_name, pr_data, "LLM merge risky/failed (no response)")

    except AutoCoderRetryableBackendError:
        raise
    except Exception as e:
        actions.append(f"Error applying PR actions directly: {e}")
        # Trigger fallback due to exception
        _trigger_fallback_for_pr_failure(repo_name, pr_data, f"Exception during LLM processing: {str(e)}")

    return actions


def _get_pr_diff(repo_name: str, pr_number: int, config: AutomationConfig) -> str:
    """Get PR diff for analysis."""
    try:
        return GitHubClient.get_instance().get_pr_diff(repo_name, pr_number)[: config.MAX_PR_DIFF_SIZE]

    except Exception as e:
        logger.error(f"Failed to get PR diff via GhApi: {e}")
        return "Could not retrieve PR diff"


def _create_pr_analysis_prompt(repo_name: str, pr_data: Dict[str, Any], pr_diff: str, config: AutomationConfig, github_client: Optional[Any] = None) -> str:
    """Create a PR prompt that prioritizes direct code changes over comments with label-based selection."""
    pr_body = pr_data.get("body") or ""

    # Extract linked issues context
    linked_issues_context = get_linked_issues_context(github_client, repo_name, pr_body, pr_data)

    # Get commit log since branch creation
    commit_log = get_commit_log(base_branch=config.MAIN_BRANCH)

    body_text = pr_body[: config.MAX_PROMPT_SIZE]
    # Extract PR labels for label-based prompt selection, excluding the
    # retired "@auto-coder" legacy label (FTR-1792).
    pr_labels_list = filter_legacy_auto_coder_label(pr_data.get("labels", []) or [])

    result: str = render_prompt(
        "pr.action",
        repo_name=repo_name,
        pr_number=pr_data.get("number", "unknown"),
        pr_title=pr_data.get("title", "Unknown"),
        pr_body=body_text,
        pr_author=pr_data.get("user", {}).get("login", "unknown"),
        pr_state=pr_data.get("state", "open"),
        pr_draft=pr_data.get("draft", False),
        pr_mergeable=pr_data.get("mergeable", False),
        diff_limit=config.MAX_PR_DIFF_SIZE,
        pr_diff=pr_diff,
        commit_log=commit_log or "(No commit history)",
        linked_issues_context=linked_issues_context,
        labels=pr_labels_list,
        label_prompt_mappings=config.pr_label_prompt_mappings,
        label_priorities=config.label_priorities,
    )
    return result


def _find_authoritative_adversarial_review(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    head_sha: str,
    *,
    require_current_nonpass: bool = False,
    reviewer_identity: Optional[ReviewerAppIdentity] = None,
    expected_review_id: Optional[int] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Find the dedicated reviewer App's native review body for an exact head SHA.

    Persisted adversarial-validation state now lives in a native PR review
    authored through the dedicated `auto-coder-reviewer` GitHub App instead of
    a regular user-authenticated PR comment. A review only counts as
    authoritative when it was authored by that exact App identity (resolved
    from the App's own credentials, not a configurable string) and carries
    the marker for this exact head SHA; a lookalike review from anyone else
    is ignored. Any failure to resolve the App identity or read PR reviews is
    reported as an error rather than treated as "no review", because this
    lookup gates merge decisions and must fail closed.
    """
    marker = adversarial_validation_comment_marker(head_sha)
    try:
        identity = reviewer_identity or resolve_reviewer_app_identity(repo_name)
    except Exception as e:
        logger.error(f"Failed to resolve dedicated reviewer App identity for PR #{pr_number}: {e}")
        return None, str(e)

    try:
        if require_current_nonpass:
            reviews = github_client.get_pr_reviews_strict(repo_name, pr_number, require_complete=True)
        else:
            reviews = github_client.get_pr_reviews_strict(repo_name, pr_number)
    except Exception as e:
        logger.error(f"Failed to read PR reviews for PR #{pr_number}: {e}")
        return None, str(e)

    matching_bodies: List[str] = []
    for review in reviews:
        login = _comment_value(_comment_value(review, "user") or {}, "login", "")
        body = _comment_value(review, "body", "")
        if identity.matches_login(login) and isinstance(body, str) and body.startswith(marker):
            matching_bodies.append(body)

    if matching_bodies:
        # Completion order is not authority order when forced attempts overlap.
        # Attempt sequence is allocated at start, so a late V1 cannot replace V2.
        selected = max(enumerate(matching_bodies), key=lambda item: (_adversarial_validation_attempt_sequence(item[1]), item[0]))[1]
        if require_current_nonpass:
            exact_reviews = [review for review in reviews if _comment_value(review, "body", "") == selected and identity.matches_login(_comment_value(_comment_value(review, "user") or {}, "login", ""))]
            if (
                len(exact_reviews) != 1
                or (expected_review_id is not None and _comment_value(exact_reviews[0], "id") != expected_review_id)
                or _comment_value(exact_reviews[0], "commit_id", "") != head_sha
                or _comment_value(exact_reviews[0], "state", "") != "CHANGES_REQUESTED"
                or _parse_adversarial_validation_status(selected) not in ADVERSARIAL_REVIEW_BLOCKING_STATUSES
            ):
                return None, "Repair-only delivery requires an exact current native REQUEST_CHANGES verdict"
        return selected, None

    return None, None


def _adversarial_validation_attempt_sequence(body: str) -> int:
    """Return start order from a verdict, treating historical verdicts as zero."""
    match = re.search(r"<!-- auto-coder-adversarial-validation-attempt:v1:(\d+):[0-9a-f]+ -->", body)
    return int(match.group(1)) if match else 0


def _get_legacy_adversarial_validation_comment(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    head_sha: str,
) -> Tuple[Optional[str], Optional[str]]:
    """Return a pre-migration validation comment for one PR head SHA, if any.

    Legacy comments were produced by the previous user-authenticated
    publication path. They are only ever read here for backward-compatible
    same-SHA deduplication; this path never creates or updates them.
    """
    marker = adversarial_validation_comment_marker(head_sha)
    try:
        comments = github_client.get_pr_comments_strict(repo_name, pr_number)
    except Exception as e:
        logger.error(f"Failed to read legacy adversarial validation comments for PR #{pr_number}: {e}")
        return None, str(e)

    matching_bodies: List[str] = []
    for comment in comments:
        body = _comment_value(comment, "body", "")
        if isinstance(body, str) and body.startswith(marker):
            matching_bodies.append(body)
    return (max(enumerate(matching_bodies), key=lambda item: (_adversarial_validation_attempt_sequence(item[1]), item[0]))[1], None) if matching_bodies else (None, None)


def _parse_adversarial_validation_status(body: str) -> str:
    """Extract the verdict recorded in a validation marker body."""
    match = re.search(r"^## .*adversarial validation: (PASS|NEEDS_FIX|NEEDS_TESTS|BLOCKED|INCONCLUSIVE|ERROR|EXHAUSTED)\s*$", body, re.MULTILINE)
    if not match:
        return "ERROR"
    if match.group(1) == "PASS" and "### Specification gaps (" in body:
        return "PASS_WITH_SPECIFICATION_GAPS"
    return match.group(1)


def _parse_adversarial_validation_retry_not_before(body: str) -> Optional[float]:
    """Extract the durable retry-not-before epoch from an EXHAUSTED marker body."""
    match = re.search(r"<!--\s*auto-coder-adversarial-validation-retry-not-before:v1:([0-9.]+)\s*-->", body)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _adversarial_validation_exhaustion_retry_due(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    head_sha: str,
    published_status: Optional[str],
) -> Tuple[bool, Optional[str]]:
    """Return whether a currently applicable published EXHAUSTED result is due for retry.

    Implements REQ-005/REQ-006/REQ-007: a deferred retry is bound to the exact
    HEAD SHA that published EXHAUSTED (a status for a different or newer HEAD
    never reaches this helper) and is re-derived fresh from the durable
    GitHub-published state on every call rather than from cached local state,
    so it survives restart (REQ-007) without a bespoke store (AS-005). A
    missing or malformed retry marker is treated as due immediately so a
    still-applicable EXHAUSTED state can never get stuck (AS-005).
    """
    if published_status != "EXHAUSTED":
        return False, None
    body, error = _get_published_adversarial_validation_comment(github_client, repo_name, pr_number, head_sha)
    if error:
        return False, error
    retry_not_before = _parse_adversarial_validation_retry_not_before(body or "")
    if retry_not_before is None:
        return True, None
    return time.time() >= retry_not_before, None


def _get_published_adversarial_validation_status(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    head_sha: str,
) -> Tuple[Optional[str], Optional[str]]:
    """Read the immutable validation status already published for a head SHA.

    The dedicated reviewer App's native review is the authoritative source.
    A legacy user-authenticated comment is only consulted when no native
    review exists yet, so PR heads validated before this change keep their
    persisted state without being re-validated or re-published.
    """
    native_body, native_error = _find_authoritative_adversarial_review(github_client, repo_name, pr_number, head_sha)
    if native_error:
        return None, native_error
    if native_body is not None:
        return _parse_adversarial_validation_status(native_body), None

    legacy_body, legacy_error = _get_legacy_adversarial_validation_comment(github_client, repo_name, pr_number, head_sha)
    if legacy_error:
        return None, legacy_error
    if legacy_body is not None:
        return _parse_adversarial_validation_status(legacy_body), None

    return None, None


# The two verdicts that carry material specification violations requiring
# corrective changes (event=REQUEST_CHANGES in github_app_reviewer.publish).
# ERROR/BLOCKED/INCONCLUSIVE are validator-side non-results, not actionable
# corrective verdicts. Saved same-head results still require a supported
# revalidation trigger; exclusion here never makes them self-retrying.
ADVERSARIAL_REVIEW_BLOCKING_STATUSES = frozenset({"NEEDS_FIX", "NEEDS_TESTS"})


def is_current_head_adversarial_review_blocked(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    local_job_store: Optional[LocalJobStore] = None,
) -> bool:
    """Return whether Auto-Coder's own adversarial review blocks the current HEAD.

    True only when the dedicated reviewer App's authoritative review for the
    exact current ``head.sha`` recorded ``NEEDS_FIX`` or ``NEEDS_TESTS`` --
    the two verdicts that carry material specification violations requiring
    corrective changes and for which Auto-Coder has no further normal action
    to perform until the PR author/backend supplies a new commit.

    The status is re-read fresh for the current head SHA on every call, from
    the same authoritative same-SHA lookup the merge gate itself uses, so a
    verdict recorded against an older SHA can never keep a newer head
    classified as blocked (REQ-002). A validator error/timeout/indeterminate
    result (ERROR, BLOCKED, INCONCLUSIVE), a missing linked-Issue oracle, or
    any lookup failure all resolve to "not blocked" rather than being
    conflated with an actionable verdict (REQ-003). This intentionally never
    consults generic GitHub review state or human review threads (REQ-004):
    only the dedicated reviewer App's own marker-scoped verdict counts.
    """
    if not _is_pr_adversarial_validation_enabled(config, repo_name):
        return False
    controller_identity = github_client.get_authenticated_controller_identity(repo_name)
    if _is_dependabot_pr(pr_data, controller_identity) and not _has_dependabot_repair_participation(repo_name, pr_data, local_job_store):
        return False
    pr_number = pr_data.get("number")
    if not isinstance(pr_number, int):
        return False
    head_sha = pr_data.get("head", {}).get("sha", "")
    if not head_sha:
        return False
    eligibility = _get_adversarial_validation_eligibility(github_client, repo_name, pr_data)
    if eligibility.lookup_error or not eligibility.is_applicable:
        return False
    status, lookup_error = _get_published_adversarial_validation_status(
        github_client,
        repo_name,
        pr_number,
        head_sha,
    )
    if lookup_error or status is None:
        return False
    if status in ADVERSARIAL_REVIEW_BLOCKING_STATUSES:
        from .managed_implementation_contract import ManagedImplementationContracts

        try:
            managed = ManagedImplementationContracts(github_client).resolve_pr(repo_name, pr_number)
            if managed is not None:
                from .specification_product_verification import product_verifier

                return status == product_verifier(github_client).ordinary_verdict(managed, pr_number, head_sha, str((pr_data.get("base") or {}).get("sha") or ""))
        except Exception:
            # The coordinator owns the deferred disposition when identity is unavailable.
            return False
        return True
    return False


def _get_published_adversarial_validation_comment(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    head_sha: str,
) -> Tuple[Optional[str], Optional[str]]:
    """Return the durable validation report for one PR head SHA."""
    native_body, native_error = _find_authoritative_adversarial_review(github_client, repo_name, pr_number, head_sha)
    if native_error:
        return None, native_error
    if native_body is not None:
        return native_body, None

    return _get_legacy_adversarial_validation_comment(github_client, repo_name, pr_number, head_sha)


def _pr_validation_repository_cwd(repo_name: str) -> str:
    """Select the worker checkout without discovering a repository from service cwd."""
    configured = os.environ.get("AUTO_CODER_WORKSPACE_ROOT")
    selected = configured if configured is not None else (_COMMAND_EXECUTION_CWD.get() or os.getcwd())
    if not selected or (configured is not None and not Path(selected).is_absolute()):
        raise RuntimeError("AUTO_CODER_WORKSPACE_ROOT must name an absolute repository checkout")
    if any(name in os.environ for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")):
        raise RuntimeError("Git directory overrides make the PR validation repository ambiguous")
    if any(name in os.environ for name in ("GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")) or any(name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")) for name in os.environ):
        raise RuntimeError("Git configuration overrides make the PR validation repository ambiguous")
    root = cmd.run_command(["git", "rev-parse", "--show-toplevel"], cwd=selected)
    if not root.success or not root.stdout.strip():
        raise RuntimeError("Cannot identify the target repository checkout for PR validation")
    repository_cwd = str(Path(root.stdout.strip()).resolve())

    # A matching inherited origin is not evidence owned by this checkout.
    # Linked worktrees share local config and can additionally own worktree config.
    def owned_config(*arguments: str) -> str:
        result = cmd.run_command(["git", "config", *arguments], cwd=repository_cwd)
        if not result.success and result.returncode != 1:
            raise RuntimeError("Cannot read checkout-owned PR validation Git configuration")
        return result.stdout.strip() if result.success else ""

    origins = owned_config("--local", "--no-includes", "--get-all", "remote.origin.url").splitlines()
    if owned_config("--local", "--no-includes", "--bool", "--get", "extensions.worktreeConfig") == "true":
        origins.extend(owned_config("--worktree", "--no-includes", "--get-all", "remote.origin.url").splitlines())
    remote = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([^/\s]+/[^/\s]+?)(?:\.git)?/?", origins[0]) if len(origins) == 1 else None
    if remote is None or remote.group(1).casefold() != repo_name.casefold():
        raise RuntimeError("PR validation checkout origin does not uniquely match the target repository")
    effective_origin = cmd.run_command(["git", "config", "--includes", "--get-all", "remote.origin.url"], cwd=repository_cwd)
    if not effective_origin.success or effective_origin.stdout.strip().splitlines() != origins:
        raise RuntimeError("Effective Git origin conflicts with the checkout-owned PR validation origin")
    return repository_cwd


@contextlib.contextmanager
def isolated_pr_head_worktree(repo_name: str, pr_number: int, head_sha: Optional[str] = None):
    """Context manager that creates an isolated, detached git worktree at head_sha for side-effect-free validation.

    Ensures that:
    1. Static repository inspection and dynamic test checks run against the exact CI-green head_sha.
    2. The caller's workspace, current branch, index, and untracked files remain completely untouched.
    3. No branch switching, pulling, pushing, resetting, or cleaning occurs on the main workspace during validation.
    """
    if not head_sha:
        raise ValueError(f"head_sha is required for isolated worktree validation of PR #{pr_number}")

    worktree_dir = None
    repository_cwd = _pr_validation_repository_cwd(repo_name)
    execution_token = None
    registered = False
    try:
        worktree_dir = tempfile.mkdtemp(prefix=f"auto_coder_val_pr{pr_number}_")

        # Git exposes an initializing registry entry before commondir has
        # content. A concurrent add/remove can read that incomplete entry.
        with worktree_registry_lock(repository_cwd):
            # Fetch also enumerates linked-worktree metadata. Disable detached
            # maintenance so no background registry reader outlives this lease.
            cmd.run_command(["git", "fetch", "--no-write-fetch-head", "--no-auto-maintenance", "origin", f"pull/{pr_number}/head"], cwd=repository_cwd)
            add_res = cmd.run_command(["git", "worktree", "add", "--detach", worktree_dir, head_sha], cwd=repository_cwd)
            if not add_res.success:
                logger.warning(f"Failed to create isolated git worktree at {head_sha[:8]}: {add_res.stderr}")
                raise RuntimeError(f"Failed to create isolated git worktree at {head_sha[:8]}: {add_res.stderr}")
            registered = True
            verified = cmd.run_command(["git", "rev-parse", "HEAD"], cwd=worktree_dir)
            if not verified.success or verified.stdout.strip().lower() != head_sha.strip().lower():
                actual = verified.stdout.strip() or verified.stderr.strip() or "unavailable"
                raise RuntimeError(f"Isolated validation target mismatch: expected {head_sha}, found {actual}")
        execution_token = bind_command_execution_cwd(worktree_dir)
        logger.info(f"Bound isolated detached worktree at {head_sha[:8]} ({worktree_dir}) for validation")
        yield worktree_dir
    finally:
        if execution_token is not None:
            reset_command_execution_cwd(execution_token)

        if worktree_dir and os.path.exists(worktree_dir):
            try:
                with worktree_registry_lock(repository_cwd):
                    removed = cmd.run_command(["git", "worktree", "remove", "--force", worktree_dir], cwd=repository_cwd)
                    if removed.success:
                        shutil.rmtree(worktree_dir, ignore_errors=True)
                        logger.debug(f"Cleaned up isolated worktree at {worktree_dir}")
                    elif not registered and not any(Path(worktree_dir).iterdir()):
                        Path(worktree_dir).rmdir()
                    else:
                        logger.warning(f"Isolated worktree cleanup was not confirmed; retaining owned path {worktree_dir}")
            except Exception as e:
                logger.warning(f"Failed to clean up worktree dir {worktree_dir}: {e}")


def _refresh_adversarial_ci_status(
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    github_client: Any,
) -> GitHubActionsStatusResult:
    """Fence the carried read and obtain current authority after reviewer work."""
    end_ci_read_phase("adversarial reviewer round trip")
    return _check_github_actions_status(repo_name, pr_data, config, github_client)


SAVED_REVIEW_REUSE = "REUSE"
SAVED_REVIEW_REVALIDATE = "REVALIDATE"
SAVED_REVIEW_WAIT = "WAIT"


def _accepted_state_inputs(repo_name: str, pr_data: Dict[str, Any], head_sha: str) -> Tuple[AcceptedFindingBridge, ProjectionTarget]:
    """The authoritative accepted-finding reader and the current target it is read against."""
    target = ProjectionTarget(repository=repo_name, pr_number=int(pr_data["number"]), head_sha=head_sha, base_sha=str((pr_data.get("base") or {}).get("sha") or ""))
    return default_accepted_finding_bridge(repo_name), target


def _assess_saved_review_state(
    repo_name: str,
    pr_data: Dict[str, Any],
    head_sha: str,
    saved_status: Optional[str],
    claimed_review_threads: Sequence[Any],
    force: bool,
    github_client: Any = None,
    config: Optional[AutomationConfig] = None,
) -> SavedReviewAssessment:
    request = _saved_review_request(
        github_client,
        repo_name,
        pr_data,
        head_sha,
        force,
        PRActionList(),
        None,
        config or AutomationConfig(),
    )
    return _saved_review_service().assess(request, saved_status=saved_status, claimed_review_threads=claimed_review_threads)


def _record_review_wait(
    repo_name: str,
    pr_number: int,
    head_sha: str,
    actions: List[str],
    processing_status: Optional[ProcessedPRResult],
    reason: str,
) -> None:
    """Report a reconciliation/evidence wait as pending work, never as completion."""
    actions.append(f"Review of PR #{pr_number} is waiting for reconciliation evidence: {reason}; no repair or approval was issued")
    if isinstance(actions, PRReviewCoordinationResult):
        actions.record_disposition(ReviewDisposition.RECONCILIATION_WAIT)
    _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.DEFERRED, {"examined_head": head_sha, "reason": reason, "review_disposition": ReviewDisposition.RECONCILIATION_WAIT.value})
    if processing_status is not None:
        processing_status.error = None
        processing_status.outcome = PRProcessingOutcome.DEFERRED


def _record_reviewer_correction(
    repo_name: str,
    pr_number: int,
    head_sha: str,
    actions: List[str],
    processing_status: Optional[ProcessedPRResult],
    correction: LocalReviewRepairOutcome,
) -> None:
    """Record reconciliation of a reviewer patch created before verification-only reviews."""
    reason = correction.reason
    if correction.published:
        reason += "; fresh independent review and CI are required"
    retry_at = time.time() + 60.0
    actions.append(f"Reviewer source changes for PR #{pr_number}: {reason}")
    if isinstance(actions, PRActionList):
        actions.retry_not_before = retry_at
    disposition = ReviewDisposition.CORRECTIVE_HANDOFF if correction.published else ReviewDisposition.RECONCILIATION_WAIT
    if isinstance(actions, PRReviewCoordinationResult):
        actions.record_disposition(disposition)
    _record_pr_stage(
        pr_number,
        "pr.adversarial-validation",
        f"pr#{pr_number} adversarial validation",
        Outcome.DEFERRED,
        {
            "effect": "legacy-reviewer-publication-readback",
            "examined_head": head_sha,
            "local_phase": correction.phase,
            "published": correction.published,
            "reason": reason,
            "review_disposition": disposition.value,
            "retry_not_before": retry_at,
        },
    )
    if processing_status is not None:
        processing_status.error = None
        processing_status.outcome = PRProcessingOutcome.DEFERRED
        processing_status.retry_not_before = retry_at


def _compose_actionable_feedback(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    records: Sequence[AcceptedFindingRecord],
    findings: Sequence[Any] = (),
    gaps: Sequence[Any] = (),
    canonical_blocker_ids: Sequence[str] = (),
    resolved_repair_roots: Sequence[int] = (),
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Exact root bodies of the already-associated corrections plus any not yet rooted.

    Accepted findings are referenced through their existing root thread rather
    than restated, so repair identity and allowance stay with the original
    blocker. Findings or gaps without an associated root keep their normal
    rendering.
    """
    bodies: List[str] = []
    covered: Set[str] = set()
    root_bodies: Dict[int, str] = {}
    if (records or canonical_blocker_ids) and github_client is not None:
        try:
            reviewer_identity = resolve_reviewer_app_identity(repo_name)
            for thread in github_client.get_pr_review_threads_strict(repo_name, pr_number):
                if thread.comments and (not thread.is_resolved or thread.comments[0].database_id in resolved_repair_roots) and thread.comments[0].database_id is not None and reviewer_identity.matches_login(thread.comments[0].author_login):
                    root_bodies[int(thread.comments[0].database_id)] = thread.comments[0].body
        except Exception as exc:
            logger.warning(f"Associated review roots for PR #{pr_number} could not be read: {exc}")
    for record in records:
        rooted = [root_bodies[comment_id] for comment_id in record.root_comment_ids if comment_id in root_bodies]
        if rooted:
            bodies.extend(rooted)
            covered.update({record.source_identity, record.known_gap_id})
    if canonical_blocker_ids:
        snapshot = CanonicalPRBlockerLedger().get_snapshot("https://api.github.com", repo_name, pr_number, require_retained_state=True)
        for blocker_id in canonical_blocker_ids:
            blocker = snapshot.get_blocker(blocker_id)
            if blocker is None or blocker not in snapshot.get_open_blockers():
                raise RuntimeError("selected ordinary correction owner is unavailable or closed")
            rooted = [root_bodies[root] for root in blocker.get_root_comment_ids() if root in root_bodies]
            if not rooted:
                raise RuntimeError("selected ordinary correction has no observable authenticated unresolved root")
            bodies.extend(rooted)
    bodies.extend(format_adversarial_finding_comment(finding) for finding in findings if finding.finding_identity not in covered)
    bodies.extend(format_test_oracle_gap_comment(gap) for gap in gaps if gap.gap_id not in covered)
    return tuple(dict.fromkeys(bodies)), tuple(dict.fromkeys([record.canonical_blocker_id for record in records if record.canonical_blocker_id] + list(canonical_blocker_ids)))


def _resolved_ordinary_repair_roots(github_client: Any, repo_name: str, pr_number: int, head_sha: str, result: AdversarialValidationResult, owner_ids: Sequence[str], config: AutomationConfig) -> Tuple[int, ...]:
    """Read-only repair authority; native resolution supplies no authority itself.

    Only an accepted current ordinary observation and its exact live App verdict
    can retain an original resolved root as a transport identity. This grants no
    thread, lifecycle, approval or local-worker authority.
    """
    from .pr_finding_reconciliation import ordinary_observation_owners

    if not owner_ids:
        return ()
    ledger = CanonicalPRBlockerLedger()
    snapshot = ledger.get_snapshot("https://api.github.com", repo_name, pr_number, require_retained_state=True)
    threads = github_client.get_pr_review_threads_strict(repo_name, pr_number)
    roots = {root for owner_id in owner_ids if (owner := snapshot.get_blocker(owner_id)) is not None for root in owner.get_root_comment_ids()}
    if any(type(thread.is_resolved) is not bool for thread in threads if thread.comments and thread.comments[0].database_id in roots):
        raise RuntimeError("ordinary repair root state is unknown")
    selected = [thread for thread in threads if thread.comments and thread.comments[0].database_id in roots and thread.is_resolved]
    if not selected:
        return ()
    retained = EffectiveDecisionStore(repo_name).load(pr_number)
    if retained is None or retained.ordinary_correction is None or retained.publication != PUBLICATION_CONFIRMED or not retained.requires_handoff:
        raise RuntimeError("resolved-root repair has no confirmed retained ordinary decision")
    ordinary = retained.ordinary_correction
    attempts = AdversarialValidationAttemptRepository(repo_name)
    registered = attempts.get(ordinary.attempt_id)
    if (
        (result.attempt_id, result.attempt_sequence) != (ordinary.attempt_id, ordinary.attempt_sequence)
        or registered is None
        or (registered.pr_number, registered.head_sha, registered.sequence) != (pr_number, head_sha, ordinary.attempt_sequence)
        or attempts.latest_sequence(pr_number, head_sha) != ordinary.attempt_sequence
        or attempts.latest_published_sequence(pr_number, head_sha) != ordinary.attempt_sequence
    ):
        raise RuntimeError("resolved-root repair ordinary attempt is not current")
    if _ordinary_target_binding(github_client, repo_name, pr_number, ordinary, config) != (head_sha, ordinary.base_sha, ordinary.contract_identity, ordinary.policy_identity):
        raise RuntimeError("resolved-root repair target or contract changed")
    accepted_owners = ordinary_observation_owners(snapshot, repo_name, pr_number, head_sha, ordinary.base_sha, ordinary.restore())
    if not set(owner_ids).issubset(accepted_owners):
        raise RuntimeError("resolved-root repair lacks accepted ordinary ownership")
    identity = resolve_reviewer_app_identity(repo_name)
    if type(retained.publication_identity_version) is not int or retained.publication_identity_version != 1 or type(retained.publication_publisher_app_id) is not int or retained.publication_publisher_app_id != identity.app_id:
        raise RuntimeError("resolved-root repair publisher binding changed")
    expected = format_adversarial_review_summary(result, head_sha, attached_finding_count=0, attached_test_oracle_gap_count=0)
    expected_review_id: Optional[int] = None
    reviews = github_client.get_pr_reviews_strict(repo_name, pr_number, require_complete=True)
    # Preserve the established exact zero-inline proof. A differently rendered
    # review requires the publisher's independent completed receipt, never prose
    # inferred from the native review itself.
    publication_ids = () if any(_comment_value(review, "body") == expected for review in reviews) else ledger.get_publication_intent_ids_for_attempt("https://api.github.com", repo_name, pr_number, ordinary.attempt_id)
    if publication_ids:
        if len(publication_ids) != 1:
            raise RuntimeError("resolved-root repair publication receipt is ambiguous")
        publication = ledger.get_publication_intent("https://api.github.com", repo_name, pr_number, publication_ids[0])
        event, body, comments_json, accepted_review_id = ledger.get_publication_recovery_payload("https://api.github.com", repo_name, pr_number, publication_ids[0])
        submitted_comments = json.loads(comments_json)
        marker = f"<!-- auto-coder-adversarial-validation-attempt:v1:{ordinary.attempt_sequence}:{ordinary.attempt_id} -->"
        if (
            publication is None
            or publication.status != "CONFIRMED"
            or (publication.destination_repo, publication.destination_pr, publication.reviewed_head_sha, publication.review_attempt_id) != (repo_name, pr_number, head_sha, ordinary.attempt_id)
            or publication.reviewed_base_sha not in ("", ordinary.base_sha)
            or not publication.blocker_ids
            or set(publication.blocker_ids) != {blocker_id for blocker_id, _root_id in publication.confirmed_roots}
            or len(publication.confirmed_roots) != len(publication.blocker_ids)
            or not set(publication.blocker_ids).issubset(accepted_owners)
            or any((blocker := snapshot.get_blocker(blocker_id)) is None or root_id not in blocker.get_root_comment_ids() for blocker_id, root_id in publication.confirmed_roots)
            or event != "REQUEST_CHANGES"
            or not body
            or not isinstance(submitted_comments, list)
            or not submitted_comments
            or type(accepted_review_id) is not int
            or accepted_review_id <= 0
            or re.findall(r"<!-- auto-coder-adversarial-validation-attempt:v1:[^\r\n]+ -->", body) != [marker]
        ):
            raise RuntimeError("resolved-root repair lacks a completed exact publication receipt")
        # The publisher verified these exact bytes and root associations before
        # confirming the receipt. Never reconstruct decoration or inline counts.
        expected, expected_review_id = body, accepted_review_id
    matches = [review for review in reviews if _comment_value(review, "body") == expected or (identity.matches_login(_comment_value(_comment_value(review, "user") or {}, "login")) and _adversarial_validation_attempt_sequence(str(_comment_value(review, "body", ""))) >= ordinary.attempt_sequence)]
    if len(matches) != 1:
        raise RuntimeError("resolved-root repair exact native verdict is missing or ambiguous")
    review = matches[0]
    review_id = _comment_value(review, "id")
    if (
        type(review_id) is not int
        or review_id <= 0
        or (expected_review_id is not None and review_id != expected_review_id)
        or _comment_value(review, "body") != expected
        or _comment_value(review, "commit_id") != head_sha
        or _comment_value(review, "state") != "CHANGES_REQUESTED"
        or not identity.matches_login(_comment_value(_comment_value(review, "user") or {}, "login"))
    ):
        raise RuntimeError("resolved-root repair native verdict is not current authenticated REQUEST_CHANGES")
    if len({thread.id for thread in threads}) != len(threads) or len({thread.comments[0].database_id for thread in selected}) != len(selected):
        raise RuntimeError("resolved-root repair discussion is ambiguous")
    authorized: List[int] = []
    for thread in selected:
        root = thread.comments[0]
        owners = snapshot.get_blockers_for_alias("github_root_comment", str(root.database_id))
        dispositions = [item for item in ordinary.restore().thread_dispositions if item.thread_id == thread.id]
        if (
            thread.comments_truncated
            or type(thread.is_resolved) is not bool
            or not identity.matches_login(root.author_login)
            or len(owners) != 1
            or owners[0].blocker_id not in owner_ids
            or owners[0] not in snapshot.get_open_blockers()
            or len(dispositions) != 1
            or dispositions[0].status != "STILL_VALID"
            or not dispositions[0].rationale.strip()
            or not dispositions[0].evidence.strip()
        ):
            raise RuntimeError("resolved-root repair provenance or independent current disposition is unavailable")
        authorized.append(int(root.database_id))
    return tuple(sorted(authorized))


def _provider_activity_digest(repo_name: str, pr_data: Dict[str, Any], github_client: Any) -> Optional[str]:
    """Provider-neutral identity of the owning task's corrective activity (None when unobservable).

    Codex Cloud reports completed follow-up turns; every other supported cloud
    origin is observed through its own task record, whose completion token only
    exists once the task has completed.
    """
    snapshot = _observe_codex_cloud_remediation_activity(repo_name, pr_data, github_client)
    if snapshot is not None:
        return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()[:16]
    resolution = _resolve_cloud_task_origin(repo_name, pr_data, github_client)
    if resolution.origin is None:
        return None
    return "task:" + _cloud_task_remediation_token(resolution.origin.client, resolution.origin.task_id)[:16]


def _provider_observation_digest(repo_name: str, pr_data: Dict[str, Any], github_client: Any, result: Sequence[str]) -> str:
    """Identity of the provider-side activity when a corrective request was confirmed."""
    if getattr(result, "local_phase", "") == "completed_no_change":
        return "local:completed_no_change"
    return _provider_activity_digest(repo_name, pr_data, github_client) or ""


def _record_handoff_state(repo_name: str, pr_data: Dict[str, Any], github_client: Any, feedback_actions: Sequence[str]) -> Tuple[str, str]:
    """Durably retain whether the corrective request was delivered or why it is waiting.

    Only a PR with a retained effective decision that requires a handoff is
    tracked; the provider observation is taken only for a confirmed delivery.
    """
    pr_number = int(pr_data["number"])
    handoff, wait_reason = classify_repair_handoff(feedback_actions)
    try:
        store = EffectiveDecisionStore(repo_name)
        retained = store.load(pr_number)
        if retained is not None and retained.requires_handoff:
            newly_dispatched = handoff == HANDOFF_DISPATCHED and retained.handoff != HANDOFF_DISPATCHED
            observation = _provider_observation_digest(repo_name, pr_data, github_client, feedback_actions) if newly_dispatched or (handoff == HANDOFF_DISPATCHED and not retained.handoff_observation) else retained.handoff_observation
            if getattr(feedback_actions, "local_phase", "") == "completed_no_change":
                observation = "local:completed_no_change"
            store.save(replace(retained, handoff=handoff, wait_reason=wait_reason, handoff_generation=retained.handoff_generation + (1 if newly_dispatched else 0), handoff_observation=observation))
    except DecisionRetentionError as exc:
        logger.warning(f"Corrective handoff state for PR #{pr_number} could not be retained: {exc}")
    return handoff, wait_reason


def _corrective_completion_marker(repo_name: str, pr_data: Dict[str, Any], head_sha: str, github_client: Any, local_phase: str = "") -> str:
    """Evidence that a delivered corrective request has completed (empty when none exists).

    A new head, a supported local no-change completion, or a changed provider
    observation each identify completion without trusting an implementer claim.
    """
    try:
        retained = EffectiveDecisionStore(repo_name).load(int(pr_data["number"]))
    except DecisionRetentionError:
        return ""
    if retained is None or retained.handoff_generation == 0:
        return ""  # no corrective request was ever delivered, so none can have completed
    if retained.head_sha != head_sha:
        return f"head:{head_sha}"
    if local_phase in {"completed_no_change", "awaiting_validation"}:
        return f"local:{local_phase}"
    if retained.handoff_observation.startswith("local:"):
        return retained.handoff_observation
    digest = _provider_activity_digest(repo_name, pr_data, github_client)
    if digest is not None and retained.handoff_observation and digest != retained.handoff_observation and digest != "task:":
        return f"provider:{digest}"
    return ""


def _derive_effective_application(
    repo_name: str,
    pr_data: Dict[str, Any],
    head_sha: str,
    raw_result: AdversarialValidationResult,
    claimed_review_threads: Sequence[Any],
    github_client: Any,
    closure: Optional[OrdinaryClosureOutcome] = None,
    ordinary_authority: Optional[OrdinaryCorrectionEvidence] = None,
) -> Optional[DecisionApplication]:
    """Derive the effective decision from this attempt's parsed result and the accepted state.

    ``closure`` is what the same attempt's retained assessment achieved. Closure
    acceptance is independent of the effective decision, so it is applied before
    this derivation; the projection is then re-read and the decision re-derived,
    so only the consistent outcome is ever published. A complete assessment that
    retains the finding is independent evidence that it is still upheld.
    """
    projection = raw_result.accepted_finding_projection
    if projection is None or raw_result.result.strip().upper() in {"ERROR", "EXHAUSTED"}:
        return None
    if ordinary_authority is not None:
        projection = replace(projection, target=replace(projection.target, contract_identity=ordinary_authority.contract_identity, policy_identity=ordinary_authority.policy_identity))
    application = derive_application(raw_result, projection)
    if closure is None and raw_result.closure_assessment is None:
        return application
    bridge, _ = _accepted_state_inputs(repo_name, pr_data, head_sha)
    target = projection.target
    dispositions = accepted_finding_dispositions(raw_result, claimed_review_threads, projection, head_sha)
    proposals = _ordinary_proposal_dispositions(raw_result, projection, bridge)
    if proposals:
        proposed_sources = {item.source_identity for item in proposals}
        proposed_roots = {root for record in projection.records if record.source_identity in proposed_sources for root in record.root_comment_ids}
        dispositions = [item for item in dispositions if item.source_identity not in proposed_sources and item.root_comment_id not in proposed_roots]
        dispositions.extend(proposals)
    elif closure is not None and closure.upheld:
        # The independent review supersedes the session's closure proposal for these findings.
        upheld_roots = {root for record in outstanding_records(projection) for root in record.root_comment_ids}
        dispositions = [item for item in dispositions if item.root_comment_id not in upheld_roots]
        dispositions.extend(OrdinaryDisposition(status="STILL_VALID", rationale="An independent ordinary closure review retained this finding.", evidence=closure.reason, head_sha=head_sha, source_identity=record.source_identity) for record in outstanding_records(projection))
    refreshed = project_accepted_findings(bridge, target, claimed_review_threads, dispositions)
    return derive_application(raw_result, refreshed)


def _ordinary_proposal_dispositions(result: AdversarialValidationResult, projection: AcceptedFindingProjection, bridge: AcceptedFindingBridge) -> List[OrdinaryDisposition]:
    """Keep exact per-finding proposals without converting them into accepted closure.

    A complete closure assessment can describe fixed historical findings while
    an independent ordinary violation prevents whole-cycle acceptance. Native
    thread resolution and summary prose are never inputs to this projection.
    """
    assessment = result.closure_assessment
    if assessment is None or not assessment.is_complete or assessment.mode is not ReviewMode.ORDINARY_CLOSURE or assessment.verdict not in {"PASS", "FINDINGS", "INCONCLUSIVE"}:
        return []
    target = projection.target
    attempts = AdversarialValidationAttemptRepository(target.repository)
    registered = attempts.get(result.attempt_id)
    if registered is None or (registered.sequence, registered.pr_number, registered.head_sha) != (result.attempt_sequence, target.pr_number, target.head_sha) or attempts.latest_sequence(target.pr_number, target.head_sha) > result.attempt_sequence:
        return []
    snapshot = bridge.cycle.snapshot(target.pr_number)
    strong = snapshot.accepted_strong_round
    if strong is None or snapshot.closed or snapshot.active_claim is not None:
        return []
    if (assessment.repository, assessment.pr_number, assessment.head_sha, assessment.base_sha, assessment.attempt_id, assessment.attempt_sequence, assessment.open_epoch, assessment.round_id, assessment.audited_head_sha, assessment.finding_set_revision) != (
        target.repository,
        target.pr_number,
        target.head_sha,
        target.base_sha,
        result.attempt_id,
        result.attempt_sequence,
        snapshot.open_epoch,
        strong.round_id,
        strong.head_sha,
        snapshot.finding_set_revision,
    ):
        return []
    if (assessment.contract_identity, assessment.policy_identity) != (strong.contract_identity, strong.policy_identity):
        return []
    if target.contract_identity and target.contract_identity != assessment.contract_identity or target.policy_identity and target.policy_identity != assessment.policy_identity:
        return []
    expected = {finding.finding_id for finding in snapshot.open_findings}
    if len(assessment.dispositions) != len(expected) or {item.finding_id for item in assessment.dispositions} != expected:
        return []
    if any(item.status not in {"FIXED", "INVALID", "OPEN", "INCONCLUSIVE"} or not item.evidence.strip() for item in assessment.dispositions):
        return []
    by_finding = {record.finding_id: record for record in projection.records if record.accepted_state == "OPEN"}
    return [
        OrdinaryDisposition(
            status="ADDRESSED" if item.status in {"FIXED", "INVALID"} else "STILL_VALID", rationale="The current ordinary closure assessment independently evaluated this accepted finding.", evidence=item.evidence, head_sha=target.head_sha, source_identity=by_finding[item.finding_id].source_identity
        )
        for item in assessment.dispositions
        if item.finding_id in by_finding and item.status != "INCONCLUSIVE"
    ]


def _rederive_after_refusal(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    head_sha: str,
    raw_result: AdversarialValidationResult,
    claimed_review_threads: Sequence[Any],
    previous: DecisionApplication,
    attempts: AdversarialValidationAttemptRepository,
    attempt_sequence: int,
    config: AutomationConfig,
) -> Optional[Tuple[DecisionApplication, Sequence[Any]]]:
    """One fresh read and derivation after a pre-send refusal (nothing was transmitted).

    The authoritative review threads are re-read so a root published since the
    first read is observed. Returns None when this participant no longer owns
    the applicable attempt: a fresh read cannot restore a superseded attempt's
    authority, so outstanding work stays with the current attempt's consumer.
    """
    pr_number = int(pr_data["number"])
    if attempts.latest_sequence(pr_number, head_sha) > attempt_sequence:
        return None
    refreshed_threads = tuple(claimed_review_threads)
    try:
        state = _get_claimed_review_thread_state(github_client, repo_name, pr_number, config=config)
        if not state.lookup_error:
            seen = {thread.thread_id for thread in refreshed_threads}
            refreshed_threads += tuple(thread for thread in _authentic_root_threads(repo_name, state) if thread.thread_id not in seen)
    except Exception as exc:
        logger.warning(f"Review threads for PR #{pr_number} could not be re-read after an approval refusal: {exc}")
    bridge, target = _accepted_state_inputs(repo_name, pr_data, head_sha)
    refreshed = project_accepted_findings(bridge, target, refreshed_threads, accepted_finding_dispositions(raw_result, refreshed_threads, previous.projection, head_sha))
    return derive_application(raw_result, refreshed), refreshed_threads


def _replay_saved_nonpass_review(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    head_sha: str,
    report: str,
    projection: Optional[AcceptedFindingProjection],
    config: AutomationConfig,
) -> Tuple[Any, bool]:
    request = _saved_review_request(github_client, repo_name, pr_data, head_sha, False, PRActionList(), None, config)
    result = _saved_review_service().replay_nonpass(request, report=report, projection=projection)
    return result.feedback, result.requires_reassessment


def _retain_effective_decision(
    repo_name: str,
    pr_data: Dict[str, Any],
    head_sha: str,
    application: DecisionApplication,
    closure_input: Optional[ReviewExecutionInput] = None,
    ordinary_evidence: Optional[OrdinaryCorrectionEvidence] = None,
    ordinary_authority: Optional[OrdinaryCorrectionEvidence] = None,
    expected: Optional[RetainedDecision] = None,
) -> None:
    """Durably retain the accepted decision and its outstanding work before any dependent effect."""
    base_sha = str((pr_data.get("base") or {}).get("sha") or "")
    ordinary = ordinary_evidence or retain_ordinary_correction(application.ordinary_result or application.result, application.projection, closure_input, ordinary_authority)
    EffectiveDecisionStore(repo_name).retain(build_retained_record(application.decision, application.projection, head_sha, base_sha, ordinary), expected=expected)


def _approval_authority_for(
    repo_name: str,
    pr_data: Dict[str, Any],
    head_sha: str,
    application: Optional[DecisionApplication],
    raw_result: AdversarialValidationResult,
    claimed_review_threads: Sequence[Any],
    attempts: AdversarialValidationAttemptRepository,
    attempt_sequence: int,
) -> Optional[ApprovalAuthority]:
    """The last pre-send approval check for this decision (none when no decision was derived)."""
    if application is None:
        return None
    bridge, target = _accepted_state_inputs(repo_name, pr_data, head_sha)
    return ApprovalAuthority(
        bridge=bridge,
        target=target,
        observe_roots=lambda: observed_roots_from_claimed_threads(claimed_review_threads),
        raw_result=raw_result,
        decision=application.decision,
        attempts=attempts,
        attempt_sequence=attempt_sequence,
        head_sha=head_sha,
    )


def _dispatch_effective_correction(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    head_sha: str,
    report: str,
    val_result: AdversarialValidationResult,
    application: Optional[DecisionApplication],
    config: AutomationConfig,
    default_feedback: Sequence[str],
    *,
    authority_fenced: bool = False,
    repair_only_thread_ids: Optional[Tuple[str, ...]] = None,
) -> Tuple[List[str], Dict[str, str]]:
    """Reacquire producing authority and hold its fences through corrective dispatch."""
    if repair_only_thread_ids is None and (application is None or authority_fenced):
        return _dispatch_confirmed_effective_correction(github_client, repo_name, pr_data, head_sha, report, val_result, application, config, default_feedback)
    pr_number = int(pr_data["number"])
    try:
        bridge, target = _accepted_state_inputs(repo_name, pr_data, head_sha)
        attempts = AdversarialValidationAttemptRepository(repo_name)
        with attempts.serialized_transition(), bridge.cycle.serialized_transition():
            retained = EffectiveDecisionStore(repo_name).load(pr_number)
            if retained is None or retained.ordinary_correction is None:
                raise DecisionRetentionError("the effective correction has no retained producing evidence")
            ordinary = retained.ordinary_correction
            if repair_only_thread_ids is not None:
                native_report, native_error = _find_authoritative_adversarial_review(github_client, repo_name, pr_number, head_sha, require_current_nonpass=True)
                expected_marker = f"<!-- auto-coder-adversarial-validation-attempt:v1:{ordinary.attempt_sequence}:{ordinary.attempt_id} -->"
                markers = re.findall(r"<!-- auto-coder-adversarial-validation-attempt:v1:[^\r\n]+ -->", report)
                if native_error or native_report != report or markers != [expected_marker] or _parse_adversarial_validation_status(report) not in ADVERSARIAL_REVIEW_BLOCKING_STATUSES:
                    raise RuntimeError("repair-only delivery requires the exact native producing verdict")
            if (ordinary.attempt_id, ordinary.attempt_sequence) != (val_result.attempt_id, val_result.attempt_sequence) or retained.publication != PUBLICATION_CONFIRMED or attempts.latest_published_sequence(pr_number, head_sha) != ordinary.attempt_sequence:
                raise RuntimeError("the caller's ordinary correction is superseded or its publication is unconfirmed")
            registered = attempts.get(ordinary.attempt_id)
            if registered is None or (registered.sequence, registered.pr_number, registered.head_sha) != (ordinary.attempt_sequence, pr_number, head_sha) or attempts.latest_sequence(pr_number, head_sha) != ordinary.attempt_sequence:
                raise RuntimeError("the producing ordinary attempt no longer has current handoff authority")
            if repair_only_thread_ids is not None:
                # Stale intake bypasses the coordinator. Reuse the fenced target
                # read and discard any caller-supplied contract metadata.
                pr_data = {**pr_data, "adopted_specification_id": "", "requirement_manifest_revision": ""}
            current_head, current_base, current_contract, current_policy = _ordinary_target_binding(github_client, repo_name, pr_number, ordinary, config, repair_data=pr_data if repair_only_thread_ids is not None else None)
            snapshot = bridge.cycle.snapshot(pr_number)
            strong = snapshot.accepted_strong_round
            if (
                snapshot.closed
                or snapshot.active_claim is not None
                or snapshot.requires_new_strong_round
                or (
                    ordinary.repository,
                    ordinary.pr_number,
                    ordinary.head_sha,
                    ordinary.base_sha,
                    ordinary.contract_identity,
                    ordinary.policy_identity,
                    ordinary.open_epoch,
                    ordinary.strong_round_id,
                    ordinary.audited_head_sha,
                    ordinary.finding_set_revision,
                )
                != (
                    repo_name,
                    pr_number,
                    current_head,
                    current_base,
                    current_contract,
                    current_policy,
                    snapshot.open_epoch,
                    strong.round_id if strong is not None else "",
                    strong.head_sha if strong is not None else "",
                    snapshot.finding_set_revision,
                )
            ):
                raise RuntimeError("the target, contract or accepted finding set changed before corrective handoff")
            target = replace(target, contract_identity=ordinary.contract_identity, policy_identity=ordinary.policy_identity)
            state = _get_claimed_review_thread_state(github_client, repo_name, pr_number, config=config)
            if state.lookup_error:
                raise RuntimeError(state.lookup_error)
            threads = _authentic_root_threads(repo_name, state)
            projection = project_accepted_findings(bridge, target, threads)
            if ordinary.accepted_sources != tuple(sorted(item.source_identity for item in projection.records)):
                raise RuntimeError("the accepted-source set changed before corrective handoff")
            raw = ordinary.restore()
            raw.accepted_finding_projection = project_accepted_findings(bridge, target, threads, accepted_finding_dispositions(raw, threads, projection, head_sha))
            current = _derive_effective_application(repo_name, pr_data, head_sha, raw, threads, github_client, ordinary_authority=ordinary)
            if current is None or current.decision.next_action not in {EffectiveNextAction.IMPLEMENTATION_REPAIR, EffectiveNextAction.FOCUSED_TEST_REPAIR}:
                raise RuntimeError("the current accepted evidence no longer authorizes this corrective handoff")
            if repair_only_thread_ids is not None and _parse_adversarial_validation_status(report) != current.result.result:
                raise RuntimeError("the native verdict differs from the current retained correction")
            return _dispatch_confirmed_effective_correction(github_client, repo_name, pr_data, head_sha, report, current.result, current, config, default_feedback, repair_only_thread_ids=repair_only_thread_ids)
    except Exception as exc:
        return _correction_dispatch_wait(pr_number, exc)


def _correction_dispatch_wait(pr_number: int, error: Exception) -> Tuple[List[str], Dict[str, str]]:
    """Retain the distinction between unavailable authority and a failed durable write."""
    waiting = CloudReviewRepairResult([f"Corrective handoff for PR #{pr_number} is waiting for current retained authority: {error}"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE)
    return waiting, {
        "review_disposition": (ReviewDisposition.OPERATIONAL_FAILURE if isinstance(error, DecisionRetentionError) else ReviewDisposition.RECONCILIATION_WAIT).value,
        "handoff": HANDOFF_WAITING,
        "wait_reason": WAIT_ASSOCIATION_EVIDENCE,
        "blocker_ids": "",
    }


def _legacy_ordinary_observation_owners(github_client: Any, repo_name: str, pr_number: int, snapshot: BlockerLedgerSnapshot, result: AdversarialValidationResult, records: Sequence[AcceptedFindingRecord]) -> Tuple[str, ...]:
    """Recover pre-alias publication only through exact authenticated roots or source identities."""
    observations = [(format_adversarial_finding_comment(finding), {finding.finding_identity, finding.correction_identity}) for finding in result.findings]
    observations.extend((format_test_oracle_gap_comment(gap), {gap.gap_id, gap.correction_identity}) for gap in result.open_test_oracle_gaps)
    if any(identity.startswith("canonical:") for _body, identities in observations for identity in identities):
        raise RuntimeError("canonical references require their accepted causal observation mapping")
    identity = resolve_reviewer_app_identity(repo_name)
    roots = tuple(thread.comments[0] for thread in github_client.get_pr_review_threads_strict(repo_name, pr_number) if not thread.is_resolved and thread.comments and identity.matches_login(thread.comments[0].author_login))
    owners: Set[str] = set()
    for body, identities in observations:
        known = {record.canonical_blocker_id for record in records if (identities - {""}).intersection((record.source_identity, record.known_gap_id))}
        if not known:
            exact_roots = {root.database_id for root in roots if _adversarial_feedback_matches_request(root.body, {body})}
            known = {blocker.blocker_id for blocker in snapshot.get_open_blockers() if exact_roots.intersection(blocker.get_root_comment_ids())}
        if len(known) != 1:
            raise RuntimeError("legacy ordinary observation has no unique authenticated canonical root")
        owners.update(known)
    return tuple(sorted(owners))


def _dispatch_confirmed_effective_correction(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    head_sha: str,
    report: str,
    val_result: AdversarialValidationResult,
    application: Optional[DecisionApplication],
    config: AutomationConfig,
    default_feedback: Sequence[str],
    *,
    repair_only_thread_ids: Optional[Tuple[str, ...]] = None,
) -> Tuple[List[str], Dict[str, str]]:
    """Advance a published nonapproving decision to the originating route's corrective handoff.

    Accepted corrections are referenced through their existing roots and canonical
    identities; anything else keeps its normal rendering. The outcome is retained
    as delivered or as a distinct waiting reason and reported, never as completion.
    """
    pr_number = int(pr_data["number"])
    has_original_id = any(f.original_native_finding_id is not None for f in val_result.findings) or any(gap.original_native_finding_id is not None for gap in val_result.open_test_oracle_gaps)
    accepted_review = val_result if has_original_id and (val_result.needs_fix or val_result.needs_tests) else None
    blocker_ids: Tuple[str, ...] = ()
    feedback: Sequence[str] = default_feedback
    resolved_root_authority: Optional[Callable[[], Tuple[int, ...]]] = None
    resolved_roots: Tuple[int, ...] = ()
    confirmed_gaps: tuple[TestOracleGap, ...] = ()
    if application is not None:
        from .pr_finding_reconciliation import UnrecordedOrdinaryObservationError, ordinary_observation_owners

        try:
            by_source = {record.source_identity: record for record in application.projection.records}
            records = tuple(by_source[item.source_identity] for item in application.decision.corrections if item.source_identity in by_source)
            snapshot = CanonicalPRBlockerLedger().get_snapshot("https://api.github.com", repo_name, pr_number, require_retained_state=True)
            context = val_result.correction_reference_context
            try:
                ordinary_ids = ordinary_observation_owners(snapshot, repo_name, pr_number, head_sha, context.base_sha if context is not None else "", val_result)
            except UnrecordedOrdinaryObservationError:
                if repair_only_thread_ids is not None:
                    raise
                ordinary_ids = _legacy_ordinary_observation_owners(github_client, repo_name, pr_number, snapshot, val_result, records)
            else:
                # Only the producing attempt's causal ownership can authorize a
                # test correction independently of implementation progress.
                if not application.decision.corrections and application.decision.next_action == EffectiveNextAction.FOCUSED_TEST_REPAIR:
                    established = {item.requirement_id for item in val_result.requirement_observations if item.outcome == "ESTABLISHED"}
                    eligible = {entry.requirement_id for entry in val_result.requirement_coverage if entry.status == "UNVERIFIED" or (entry.status == "VERIFIED" and entry.requirement_id in established)}
                    confirmed_gaps = tuple(gap for gap in application.decision.ordinary_gaps if gap.requirement_id in eligible)
            if repair_only_thread_ids is not None:
                selected_ids = tuple(dict.fromkeys([record.canonical_blocker_id for record in records] + list(ordinary_ids)))
                if not selected_ids or any(not identity for identity in selected_ids):
                    raise RuntimeError("repair-only delivery has no exact canonical correction owners")
                native = github_client.get_pr_review_threads_strict(repo_name, pr_number)
                reviewer = resolve_reviewer_app_identity(repo_name)
                selected_threads = []
                for blocker_id in selected_ids:
                    blocker = snapshot.get_blocker(blocker_id)
                    candidates = [
                        thread
                        for thread in native
                        if thread.id in repair_only_thread_ids
                        and thread.is_resolved is False
                        and not thread.is_outdated
                        and not thread.comments_truncated
                        and thread.comments
                        and reviewer.matches_login(thread.comments[0].author_login)
                        and blocker is not None
                        and thread.comments[0].database_id in blocker.get_root_comment_ids()
                    ]
                    if len(candidates) != 1:
                        raise RuntimeError("repair-only correction has no unambiguous current native root")
                    thread = candidates[0]
                    selected_native_ids = {
                        item.thread_id for item in val_result.thread_dispositions if item.status == "STILL_VALID" and any(observed.id == item.thread_id and observed.comments and blocker is not None and observed.comments[0].database_id in blocker.get_root_comment_ids() for observed in native)
                    }
                    if (selected_native_ids and selected_native_ids != {thread.id}) or (blocker_id not in ordinary_ids and selected_native_ids != {thread.id}):
                        raise RuntimeError("the current ordinary verdict does not select this exact accepted root")
                    selected_threads.append(thread.id)
                repair_only_thread_ids = tuple(sorted(set(selected_threads)))
            else:
                # Only causal ordinary ownership (never the legacy text fallback)
                # can authorize transport of an independently re-confirmed root.
                def observe_resolved_root_authority() -> Tuple[int, ...]:
                    return _resolved_ordinary_repair_roots(github_client, repo_name, pr_number, head_sha, val_result, ordinary_ids, config)

                resolved_root_authority = observe_resolved_root_authority
                resolved_roots = resolved_root_authority()
            feedback, blocker_ids = _compose_actionable_feedback(github_client, repo_name, pr_number, records, val_result.findings, val_result.open_test_oracle_gaps, ordinary_ids, resolved_roots)
            store = EffectiveDecisionStore(repo_name)
            retained = store.load(pr_number)
            if retained is None:
                raise DecisionRetentionError("the effective correction has no retained producing decision")
            # Resolved-root generations need exact receipt readback: older code
            # could checkpoint DISPATCHED after suppressing a new generation.
            # Do not clear the checkpoint or any transport history; the normal
            # sender reconciles that history under the current authority.
            if retained.handoff == HANDOFF_DISPATCHED and set(retained.blocker_ids) == set(blocker_ids) and not resolved_roots and accepted_review is None:
                if repair_only_thread_ids is None:
                    _checkpoint_delivered_cloud_correction(repo_name, pr_data, github_client)
                return CloudReviewRepairResult([f"The current corrective generation for PR #{pr_number} was already delivered; no duplicate request was sent"], delivered=repair_only_thread_ids is None, deferred=repair_only_thread_ids is not None), {
                    "review_disposition": ReviewDisposition.CORRECTIVE_HANDOFF.value,
                    "handoff": HANDOFF_DISPATCHED,
                    "wait_reason": "",
                    "blocker_ids": ",".join(blocker_ids),
                    "resolved_ordinary_root_count": str(len(resolved_roots)),
                }
            store.update(pr_number, blocker_ids=sorted(blocker_ids), handoff=retained.handoff if set(retained.blocker_ids) == set(blocker_ids) else HANDOFF_PENDING)
        except Exception as exc:
            return _correction_dispatch_wait(pr_number, exc)
    result = _send_adversarial_validation_feedback_to_cloud_task(
        repo_name,
        pr_data,
        head_sha,
        report,
        github_client,
        feedback,
        config=config,
        canonical_blocker_ids=blocker_ids,
        repair_only_thread_ids=repair_only_thread_ids,
        resolved_root_authority=resolved_root_authority,
        requirement_observations=val_result.requirement_observations,
        confirmed_gaps=confirmed_gaps,
        accepted_review=accepted_review,
    )
    handoff, wait_reason = _record_handoff_state(repo_name, pr_data, github_client, result)
    facts = {
        "review_disposition": (ReviewDisposition.CORRECTIVE_HANDOFF if handoff == HANDOFF_DISPATCHED else ReviewDisposition.CORRECTION_WAITING).value,
        "handoff": handoff,
        "wait_reason": wait_reason,
        "blocker_ids": ",".join(blocker_ids),
        "resolved_ordinary_root_count": str(len(resolved_roots)),
    }
    if isinstance(result, CloudReviewRepairResult) and result.cross_route_confirmed:
        facts["cross_route_confirmed"] = str(result.cross_route_confirmed)
    return result, facts


def _pin_retained_review_publisher(repo_name: str, pr_number: int, head_sha: str, result: Optional[AdversarialValidationResult] = None, *, bind: bool = True) -> Optional[ReviewerAppIdentity]:
    """Keep an ordinary pending review bound to its producing App."""
    store = EffectiveDecisionStore(repo_name)
    retained = store.load(pr_number)
    if retained is None or retained.ordinary_correction is None or retained.publication != PUBLICATION_PENDING:
        return None
    if retained.head_sha != head_sha:
        # Version 1 with no binding proves that this producer never reached send.
        if type(retained.publication_identity_version) is int and retained.publication_identity_version == 1 and type(retained.publication_publisher_app_id) is int and retained.publication_publisher_app_id == 0:
            return None
        raise DecisionRetentionError("Retained ordinary publisher publication belongs to another target")
    if result is not None and (result.attempt_id, result.attempt_sequence) != (retained.attempt_id, retained.attempt_sequence):
        raise DecisionRetentionError("Retained ordinary publisher target changed")
    if type(retained.publication_identity_version) is not int or retained.publication_identity_version != 1:
        raise DecisionRetentionError("Retained ordinary publisher identity is unknown")
    try:
        identity = resolve_reviewer_app_identity(repo_name)
    except Exception as exc:
        raise DecisionRetentionError("Retained ordinary publisher identity is unavailable") from exc
    if type(identity.app_id) is not int or identity.app_id <= 0 or not isinstance(identity.login, str) or not identity.login.strip():
        raise DecisionRetentionError("Retained ordinary publisher identity is unavailable")
    if bind:
        store.pin_publication_publisher(retained, identity.app_id)
    elif type(retained.publication_publisher_app_id) is not int or retained.publication_publisher_app_id not in (0, identity.app_id):
        raise DecisionRetentionError("Retained ordinary publisher identity changed")
    return identity


def _pr_automation_new_effect_refusal(github_client: Any, repo_name: str, pr_number: int) -> str:
    decision = _pr_automation_decision(github_client, repo_name, pr_number)
    return "" if decision.allowed else decision.reason


def _publish_effective_review(repo_name: str, pr_number: int, head_sha: str, result: AdversarialValidationResult, authority: Optional[ApprovalAuthority], *, github_client: Any = None) -> Any:
    """Publish the review and retain uncertainty only after a possible send."""
    store = EffectiveDecisionStore(repo_name)
    before = store.load(pr_number)
    publisher = _pin_retained_review_publisher(repo_name, pr_number, head_sha, result)
    pinned = store.load(pr_number) if publisher is not None else None
    fresh_binding = (
        before is not None
        and pinned is not None
        and before.publication_producer == pinned.publication_producer
        and type(before.publication_identity_version) is int
        and before.publication_identity_version == 1
        and type(before.publication_publisher_app_id) is int
        and before.publication_publisher_app_id == 0
    )
    client = github_client or _controller_feedback_client.get() or GitHubClient.get_instance()

    def new_effect_authorizer() -> str:
        return _pr_automation_new_effect_refusal(client, repo_name, pr_number)

    with contextlib.ExitStack() as ordering:
        if authority is not None and result.allows_auto_merge:
            # Keep accepted-state transitions ordered with the final APPROVE check.
            ordering.enter_context(authority.transition_fence())
        if authority is None:
            if publisher is None:
                publication = publish_adversarial_review(repo_name, pr_number, head_sha, result, new_effect_authorizer=new_effect_authorizer)
            else:
                publication = publish_adversarial_review(repo_name, pr_number, head_sha, result, expected_publisher=publisher, new_effect_authorizer=new_effect_authorizer)
        elif publisher is None:
            publication = publish_adversarial_review(repo_name, pr_number, head_sha, result, approval_authority=authority, new_effect_authorizer=new_effect_authorizer)
        else:
            publication = publish_adversarial_review(repo_name, pr_number, head_sha, result, approval_authority=authority, expected_publisher=publisher, new_effect_authorizer=new_effect_authorizer)
        if fresh_binding and publication.success is False and publication.definitely_not_sent is True:
            assert pinned is not None
            store.release_untransmitted_publisher(pinned)
            logger.bind(repository=repo_name, target=str(pr_number), attempt_id=result.attempt_id, head_sha=head_sha).info("Released a fresh ordinary publisher binding after a confirmed pre-send failure")
        return publication


def _authentic_root_threads(repo_name: str, state: ClaimedReviewThreadGateState) -> Sequence[ClaimedReviewThread]:
    """Claimed threads plus the authentic reviewer roots still unresolved.

    This is the same observation set revalidation reads the accepted state with,
    so a gate-time projection and the validation's projection share one evidence
    revision.
    """
    try:
        login = resolve_reviewer_app_identity(repo_name).login
    except Exception:
        return tuple(state.claimed)
    return _allow_older_head_adversarial_threads(state, login, forced=True).claimed


def _dispositions_gated_on_accepted_lifecycle(
    dispositions: Sequence[Any],
    claimed_review_threads: Sequence[Any],
    application: Optional[DecisionApplication],
) -> List[Any]:
    """A thread tied to a still-open accepted finding is not resolved on a model's say-so.

    The accepted lifecycle owns FIXED/INVALID; until it has accepted the closure
    (confirmed durably in the projection) an ADDRESSED disposition for such a
    thread is treated as not-yet-accepted, so neither the ledger nor GitHub
    records the finding as closed.
    """
    if application is None:
        return list(dispositions)
    open_roots = {root for record in outstanding_records(application.projection) for root in record.root_comment_ids}
    open_threads = {thread.thread_id for thread in claimed_review_threads if thread.root_comment_database_id in open_roots}
    gated = []
    for disposition in dispositions:
        if disposition.thread_id in open_threads and disposition.status == "ADDRESSED":
            gated.append(replace(disposition, status="STILL_VALID", rationale=f"{disposition.rationale}\n\nThe accepted finding lifecycle has not accepted this closure.".strip()))
        else:
            gated.append(disposition)
    return gated


@dataclass(frozen=True)
class PRReviewScope:
    """Stable identity selected by pre-review progress for one green-CI run."""

    repository: str
    pr_number: int
    head_sha: str
    base_sha: str


def _published_closure_review(
    authority: Optional[OrdinaryCorrectionEvidence],
    inputs: Optional[TwoTierGateInputs],
    raw: AdversarialValidationResult,
    application: Optional[DecisionApplication],
    event: str,
) -> Optional[ClosureReviewTarget]:
    """Bind only reviewed, nonblocking outcomes to the inputs captured before execution."""
    if authority is None or inputs is None or not authority.strong_round_id or (raw.attempt_id, raw.attempt_sequence) != (authority.attempt_id, authority.attempt_sequence):
        return None
    if raw.closure_assessment or raw.closure_assessment_diagnostic or raw.native_recovery_request or raw.verification_probe or raw.dynamic_check_requested:
        return None
    projection = raw.accepted_finding_projection
    if projection is not None and (not projection.complete or projection.unresolved or projection.open_epoch != authority.open_epoch or projection.finding_set_revision != authority.finding_set_revision):
        return None
    if raw.result == "PASS":
        if event != "APPROVE" or projection is None or application is None or not application.decision.approval_eligible or not clean_ordinary_pass(raw, inputs.contract):
            return None
    elif raw.result == "ERROR":
        if event != "COMMENT" or raw.diagnostic_category not in {"requirement_observation_admission_failed", "validation_execution_error"}:
            return None
        if raw.findings or raw.open_test_oracle_gaps or raw.current_test_oracle_gaps or raw.specification_gaps or raw.decision_critical_evidence_gaps or raw.unexplained_changes or raw.local_repair_verification_pending or raw.unverified_local_repairs:
            return None
        if any(entry.status == "VIOLATED" for entry in raw.requirement_coverage) or any(entry.status != "ADDRESSED" for entry in raw.thread_dispositions):
            return None
        if raw.diagnostic_category == "requirement_observation_admission_failed" and (projection is None or not raw.nonblocking_observation_failure):
            return None
    else:
        return None
    return ClosureReviewTarget(authority.repository, authority.pr_number, authority.open_epoch, authority.head_sha, authority.base_sha, authority.contract_identity, authority.policy_identity, authority.strong_round_id, authority.finding_set_revision)


@dataclass
class PRReviewRuntime:
    """Caller-owned guard state kept alive through the final merge boundary."""

    admission: contextlib.ExitStack = field(default_factory=contextlib.ExitStack)
    decision_attempt_repository: Optional[AdversarialValidationAttemptRepository] = None
    decision_attempt_sequence: int = 0
    active_attempt_id: str = ""
    active_attempt_status: str = "ERROR"
    closure_review: Optional[ClosureReviewTarget] = None


class PRReviewCoordinationResult(PRActionList):
    """Typed disposition plus the legacy action transcript for one review run."""

    def __init__(self, values: Sequence[str], scope: PRReviewScope) -> None:
        super().__init__(values)
        self.scope = scope
        self.disposition = ReviewDisposition.CORRECTION_WAITING
        self.saved_validation_wait = False

    def record_disposition(self, disposition: ReviewDisposition | str) -> None:
        """Record the same typed outcome emitted by the authoritative producer."""
        self.disposition = disposition if isinstance(disposition, ReviewDisposition) else ReviewDisposition(disposition)


class _NativeRecoverySuperseded(RuntimeError):
    """Positive current evidence replaced the interrupted native request."""


class _NativeRecoveryArguments(TypedDict, total=False):
    native_recovery_continuation: NativeRecoveryContinuation


def _native_recovery_inputs_current(github_client: Any, identity: NativeRecoveryIdentity, config: AutomationConfig) -> bool:
    """Read the original opening and full inputs without treating outages as drift."""
    request = identity.request
    live = github_client.get_pull_request_metadata_strict(request.repo_name, request.pr_number)
    if not isinstance(live, dict):
        raise RuntimeError("Native recovery PR metadata is unavailable")
    if live.get("state") == "closed":
        return False
    head, base = live.get("head"), live.get("base")
    if live.get("state") != "open" or not isinstance(head, dict) or not isinstance(base, dict) or not head.get("sha") or not base.get("sha"):
        raise RuntimeError("Native recovery head, base or open state is unavailable")
    if (head["sha"], base["sha"]) != (request.head_sha, request.base_sha):
        return False
    if _pr_open_incarnation_token(github_client, request.repo_name, request.pr_number, live) != identity.opening_token:
        return False
    try:
        profiles = effective_validation_runner_profiles(config)
    except ValueError:
        return False
    if validation_runner_configuration_digest(profiles) != request.configuration_digest:
        return False
    current = build_adversarial_validation_context(request.repo_name, live, config, github_client, bypass_cache=True, strict_issue_context=True)
    if current.evidence_retrieval_error or current.requirement_manifest_error or not current.pr_diff or not current.issue_context:
        raise RuntimeError("Native recovery contract or validation evidence is unavailable")
    return native_recovery_context_matches(request, current, live)


def _native_recovery_publication(github_client: Any, identity: NativeRecoveryIdentity) -> NativeRecoveryPublication:
    """Observe the exact native review; saved headlines and legacy comments cannot qualify."""
    request = identity.request
    publisher = resolve_reviewer_app_identity(request.repo_name)
    retained = EffectiveDecisionStore(request.repo_name).load(request.pr_number)
    if retained is None or (retained.attempt_id, retained.attempt_sequence, retained.head_sha, retained.base_sha) != (identity.attempt_id, identity.attempt_sequence, request.head_sha, request.base_sha):
        raise _NativeRecoverySuperseded("The native recovery origin no longer owns the effective decision")
    if retained.status != "INCONCLUSIVE":
        raise _NativeRecoverySuperseded("An independent effective decision superseded native recovery")
    if retained.publication_identity_version != 1 or not retained.publication_publisher_app_id:
        raise RuntimeError("The original native recovery publisher is not confirmed")
    if retained.publication_publisher_app_id != publisher.app_id:
        raise _NativeRecoverySuperseded("The native recovery publisher changed")
    head_marker = adversarial_validation_comment_marker(request.head_sha)
    attempt_marker = f"<!-- auto-coder-adversarial-validation-attempt:v1:{identity.attempt_sequence}:{identity.attempt_id} -->"
    observed: Optional[NativeRecoveryPublication] = None
    for review in github_client.get_pr_reviews_strict(request.repo_name, request.pr_number):
        body = _comment_value(review, "body", "")
        login = _comment_value(_comment_value(review, "user") or {}, "login", "")
        if not publisher.matches_login(login) or not isinstance(body, str) or not body.startswith(head_marker) or attempt_marker not in body.splitlines():
            continue
        if _comment_value(review, "commit_id", "") != request.head_sha or _comment_value(review, "state", "") != "COMMENTED" or _parse_adversarial_validation_status(body) != "INCONCLUSIVE":
            raise _NativeRecoverySuperseded("The native recovery publication conflicts with its original verdict")
        review_id = _comment_value(review, "id", 0)
        if type(review_id) is not int or review_id <= 0:
            raise RuntimeError("The native recovery review has no stable native identity")
        publication = NativeRecoveryPublication(review_id, publisher.app_id, request.head_sha, identity.attempt_id, identity.attempt_sequence, "INCONCLUSIVE")
        if observed is not None and observed != publication:
            raise _NativeRecoverySuperseded("The native recovery origin has conflicting publication identities")
        observed = publication
    if observed is None:
        raise RuntimeError("The exact native INCONCLUSIVE publication is not observable")
    return observed


def _confirm_native_recovery(
    github_client: Any,
    attempts: AdversarialValidationAttemptRepository,
    record: NativeRecoveryRecord,
    config: AutomationConfig,
    *,
    transition_locked: bool = False,
) -> Optional[NativeRecoveryRecord]:
    """Reconcile publication and current identity without refreshing the original timer."""
    try:
        if not _native_recovery_inputs_current(github_client, record.identity, config):
            raise _NativeRecoverySuperseded("Native recovery inputs or PR opening changed")
        publication = _native_recovery_publication(github_client, record.identity)
        if record.publication is not None and record.publication != publication:
            raise _NativeRecoverySuperseded("The original native recovery review was replaced")
        confirmed = attempts.activate_native_recovery(record.identity, publication, publication.reviewer_app_id, transition_locked=transition_locked)
        return confirmed if confirmed is not None and confirmed.phase != "invalidated" else None
    except _NativeRecoverySuperseded as exc:
        attempts.invalidate_native_recovery(record.identity.attempt_id, str(exc), transition_locked=transition_locked)
        return None


def _record_native_recovery_wait(
    record: NativeRecoveryRecord,
    actions: PRReviewCoordinationResult,
    processing_status: Optional[ProcessedPRResult],
    reason: str,
    *,
    retry_at: Optional[float] = None,
    effect: str = "native-environment-recovery-wait",
    verification_result: Optional[AdversarialValidationResult] = None,
) -> None:
    """Expose a bounded nonpassing hold, assigning a wake only when one is owed."""
    identity = record.identity
    pr_number = identity.request.pr_number
    reason = redact_string(reason)[:1500]
    actions.append(f"Native environment recovery for PR #{pr_number} from attempt {identity.attempt_sequence}: {reason}")
    actions.retry_not_before = retry_at
    actions.record_disposition(ReviewDisposition.RECONCILIATION_WAIT)
    if processing_status is not None:
        processing_status.error = None
        processing_status.outcome = PRProcessingOutcome.DEFERRED
        processing_status.retry_not_before = retry_at
        processing_status.target_reason = reason
    _record_pr_stage(
        pr_number,
        "pr.adversarial-validation",
        f"pr#{pr_number} adversarial validation",
        Outcome.DEFERRED,
        {
            "effect": effect,
            "reason": reason,
            "examined_head": identity.request.head_sha,
            "origin_attempt_id": identity.attempt_id,
            "origin_attempt_sequence": identity.attempt_sequence,
            "environment_recovery_phase": record.phase,
            "environment_recheck_deadline": record.retry_not_before,
            "environment_recheck_outcome": record.recheck_outcome,
            "successor_attempt_id": record.successor_attempt_id,
            "successor_attempt_sequence": record.successor_sequence,
            "retry_not_before": retry_at,
            **(verification_trace_facts(verification_result) if verification_result is not None else {}),
        },
    )


def _deferred_validation_context_identity(
    repo_name: str,
    pr_data: dict,
    opening_token: str,
    inputs: Optional[TwoTierGateInputs],
) -> str:
    """Bind the proposal to the original PR opening and optional Strong context."""
    CanonicalPRBlockerLedger().initialize_namespace("https://api.github.com", repo_name, int(pr_data["number"]))
    payload: dict = {
        "title": pr_data.get("title") or "",
        "body": pr_data.get("body") or "",
        "opening": opening_token,
    }
    if inputs is not None:
        snapshot = inputs.gate.state.snapshot(int(pr_data["number"]))
        strong = snapshot.accepted_strong_round
        payload["strong"] = {
            "contract": inputs.contract.identity,
            "policy": inputs.policy.identity,
            "open_epoch": snapshot.open_epoch,
            "round": strong.round_id if strong is not None else "",
            "finding_set_revision": snapshot.finding_set_revision,
            "findings": [asdict(item) for item in snapshot.open_findings],
        }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _defer_validation_result(
    store: DeferredPRValidationStore,
    pending: DeferredPRValidation,
    actions: PRReviewCoordinationResult,
    processing_status: Optional[ProcessedPRResult],
    runtime: PRReviewRuntime,
    error: Optional[Exception] = None,
    *,
    phase: str = "gap-state-acceptance",
    unavailable_reason: str = "head_observation_unavailable",
) -> None:
    """Keep the completed result pending and expose the real retry obligation."""
    if error is None:
        reason, retry_at = pending.reason or "head_observation_unavailable", pending.retry_not_before
        if reason.startswith("publisher_publication_pending"):
            phase = "publication-reconciliation"
    else:
        reason = error.reason if isinstance(error, GitHubRequestDeferred) else unavailable_reason
        if not isinstance(error, GitHubRequestDeferred) and unavailable_reason != "head_observation_unavailable":
            reason = f"{reason}: {redact_string(str(error))[:2000]}"
        retry_at = error.retry_at if isinstance(error, GitHubRequestDeferred) else time.time() + 60.0
        pending = store.defer(pending.attempt_id, reason, retry_at)
        retry_at = pending.retry_not_before
        record_effect(
            PrAdversarialReviewTarget(repository=pending.repository, pr_number=pending.pr_number, head_sha=pending.head_sha),
            pending.review_id,
            "pending",
            {"phase": phase, "attempt_id": pending.attempt_id, "attempt_sequence": pending.attempt_sequence, "examined_head": pending.head_sha, "reason": reason, "retry_not_before": retry_at},
        )
    actions.retry_not_before = retry_at
    actions.record_disposition(ReviewDisposition.RECONCILIATION_WAIT)
    runtime.active_attempt_status = "AWAITING_ACCEPTANCE"
    actions.append(f"Retained adversarial-validation result for PR #{pending.pr_number} from attempt {pending.attempt_sequence}; current inputs await confirmation ({reason}); retry_not_before={retry_at}")
    if processing_status is not None:
        processing_status.error = None
        processing_status.outcome = PRProcessingOutcome.DEFERRED
        processing_status.retry_not_before = retry_at
    _record_pr_stage(
        pending.pr_number,
        "pr.adversarial-validation",
        f"pr#{pending.pr_number} adversarial validation",
        Outcome.DEFERRED,
        {"effect": "validation-result-retained", "phase": phase, "attempt_id": pending.attempt_id, "attempt_sequence": pending.attempt_sequence, "examined_head": pending.head_sha, "reason": reason, "retry_not_before": retry_at, **verification_trace_facts(pending.restore_result())},
    )


def _discard_deferred_validation(store: DeferredPRValidationStore, pending: DeferredPRValidation, reason: str, *, observed_head: str = "") -> None:
    """Retire only the stale proposal while preserving its diagnostic history."""
    store.remove(pending.attempt_id)
    facts = {"effect": "validation-result-superseded", "phase": "gap-state-acceptance", "attempt_id": pending.attempt_id, "attempt_sequence": pending.attempt_sequence, "examined_head": pending.head_sha, "reason": reason}
    if observed_head:
        facts["observed_head"] = observed_head
    _record_pr_stage(pending.pr_number, "pr.adversarial-validation", f"pr#{pending.pr_number} adversarial validation", Outcome.SUPERSEDED, facts)
    record_effect(PrAdversarialReviewTarget(repository=pending.repository, pr_number=pending.pr_number, head_sha=pending.head_sha), pending.review_id, "superseded", facts)


def _deferred_validation_inputs_current(pending: DeferredPRValidation, pr_data: dict, config: AutomationConfig, github_client: Any) -> bool:
    """Distinguish changed review inputs from unavailable authoritative evidence."""
    head = github_client.get_pull_request_head_sha_strict(pending.repository, pending.pr_number)
    if head != pending.head_sha:
        return False
    live = _strict_pull_request_target(github_client, pending.repository, pending.pr_number)
    if (str(live["head"]["sha"]), str(live["base"]["sha"])) != (pending.head_sha, pending.base_sha):
        return False
    original = pending.restore_result()
    if original.native_recovery_request is not None and original.native_recovery_opening_token:
        identity = NativeRecoveryIdentity(original.native_recovery_request, original.native_recovery_opening_token, pending.attempt_id, pending.attempt_sequence)
        if not _native_recovery_inputs_current(github_client, identity, config):
            return False
    recovery = AdversarialValidationAttemptRepository(pending.repository).get_native_recovery(pending.pr_number)
    if recovery is not None and recovery.phase == "consumed" and recovery.successor_attempt_id == pending.attempt_id and not _native_recovery_inputs_current(github_client, recovery.identity, config):
        return False
    current = build_adversarial_validation_context(pending.repository, live, config, github_client, bypass_cache=True, strict_issue_context=True)
    if current.evidence_retrieval_error or current.requirement_manifest_error or not current.pr_diff or not current.issue_context:
        raise RuntimeError("Current validation evidence could not be completely observed")
    return current.validation_snapshot == pending.validation_snapshot and validation_input_identity(current) == pending.input_snapshot


def _deferred_validation_canonical_context_current(
    pending: DeferredPRValidation,
    pr_data: dict,
    claimed_review_threads: Sequence[ClaimedReviewThread],
) -> bool:
    """Compare the canonical obligations actually supplied to the original reviewer."""
    original = pending.restore_result().correction_reference_context
    if original is None:
        return False
    bridge, target = _accepted_state_inputs(pending.repository, pr_data, pending.head_sha)
    projection = project_accepted_findings(bridge, target, claimed_review_threads)
    if not projection.complete:
        raise RuntimeError("Current canonical correction context is unavailable")
    snapshot = bridge.ledger.get_snapshot(target.api_origin, pending.repository, pending.pr_number, require_retained_state=True)
    current = build_correction_reference_context(snapshot, pending.head_sha, pending.base_sha, original.validation_snapshot, original.requirement_manifest_identity)
    return current.fingerprint == original.fingerprint


def _reconcile_deferred_validation_publication(
    github_client: Any,
    pending: DeferredPRValidation,
    attempts: AdversarialValidationAttemptRepository,
    config: Optional[AutomationConfig] = None,
) -> bool:
    """Recognize an exact completed publication before attempting to send it again."""
    effective_store = EffectiveDecisionStore(pending.repository)
    retained = effective_store.load(pending.pr_number)
    matching_decision = retained is not None and (retained.repository, retained.pr_number, retained.head_sha, retained.base_sha, retained.attempt_id, retained.attempt_sequence) == (
        pending.repository,
        pending.pr_number,
        pending.head_sha,
        pending.base_sha,
        pending.attempt_id,
        pending.attempt_sequence,
    )
    if matching_decision:
        assert retained is not None
        if retained.publication_identity_version != 1:
            raise DecisionRetentionError("The original review publisher binding is unavailable")
        if retained.publication_publisher_app_id == 0:
            return False  # The publisher has not reached the send boundary.
    identity = resolve_reviewer_app_identity(pending.repository)
    if matching_decision and retained is not None and retained.publication_publisher_app_id != identity.app_id:
        raise DecisionRetentionError("The original review publisher is unavailable")
    original = pending.restore_result()
    expected_status = retained.status if matching_decision and retained is not None else original.result.strip().upper()
    if expected_status == "PASS" and original.specification_gaps:
        expected_status = "PASS_WITH_SPECIFICATION_GAPS"
    expected_state = "APPROVED" if expected_status == "PASS" else "CHANGES_REQUESTED" if expected_status in {"NEEDS_FIX", "NEEDS_TESTS"} else "COMMENTED"
    head_marker = adversarial_validation_comment_marker(pending.head_sha)
    attempt_marker = f"<!-- auto-coder-adversarial-validation-attempt:v1:{pending.attempt_sequence}:{pending.attempt_id} -->"
    for review in github_client.get_pr_reviews_strict(pending.repository, pending.pr_number):
        login = _comment_value(_comment_value(review, "user") or {}, "login", "")
        body = _comment_value(review, "body", "")
        if not identity.matches_login(login) or not isinstance(body, str) or not body.startswith(head_marker) or attempt_marker not in body.splitlines():
            continue
        if _comment_value(review, "commit_id", "") != pending.head_sha or _comment_value(review, "state", "") != expected_state or _parse_adversarial_validation_status(body) != expected_status:
            raise DecisionRetentionError("The original review publication has conflicting target or verdict evidence")
        recovery = recover_pending_adversarial_publications(pending.repository, pending.pr_number)
        if not recovery.success:
            raise DecisionRetentionError(recovery.reason or "The original review roots remain unconfirmed")
        with attempts.serialized_transition():
            if matching_decision:
                current = effective_store.load(pending.pr_number)
                if current != retained:
                    raise DecisionRetentionError("The retained review decision changed during publication reconciliation")
                effective_store.update(pending.pr_number, publication=PUBLICATION_CONFIRMED)
            recovery_record = attempts.get_native_recovery(pending.pr_number, pending.head_sha)
            if recovery_record is not None and recovery_record.identity.attempt_id == pending.attempt_id and recovery_record.phase == "staged":
                if config is None:
                    raise RuntimeError("Native recovery reconciliation requires current runner configuration")
                _confirm_native_recovery(github_client, attempts, recovery_record, config, transition_locked=True)
            attempts.mark_published(pending.attempt_id)
        record_effect(PrAdversarialReviewTarget(repository=pending.repository, pr_number=pending.pr_number, head_sha=pending.head_sha), pending.review_id, "confirmed", {"phase": "publication-reconciliation", "attempt_id": pending.attempt_id, "attempt_sequence": pending.attempt_sequence})
        return True
    return False


def _published_reviewer_correction_applies(github_client: Any, repo_name: str, pr_data: dict) -> bool:
    """Bind a confirmed correction to this live candidate for review admission only."""
    pr_number = int(pr_data["number"])
    expected_head = pr_data.get("head") or {}
    expected_base = pr_data.get("base") or {}
    # Ordinary receipt waits without our own publication need no additional
    # GitHub observation and must preserve their existing routing diagnostics.
    record = published_review_correction_for_head(
        repository=repo_name,
        pr_number=pr_number,
        head_ref=expected_head.get("ref", ""),
        head_sha=expected_head.get("sha", ""),
        root=lambda: _pr_validation_repository_cwd(repo_name),
    )
    if record is None:
        return False
    current = _strict_pull_request_target(github_client, repo_name, pr_number)
    head = current["head"]
    return current.get("number") == pr_number and (head.get("repo") or {}).get("full_name") == repo_name and (head.get("sha"), head.get("ref"), current["base"].get("sha")) == (expected_head.get("sha"), expected_head.get("ref"), expected_base.get("sha"))


def _recovered_ci_ready(github_client: Any, repo_name: str, pr_data: dict, config: AutomationConfig) -> bool:
    """Revalidate native recovery and the whole ordinary CI gate without effects."""
    from .development_review_supervisor import GitHub, fresh_recovery, recovery_receipt

    if not config.review_after_ci_recovery:
        return False
    reserved = recovery_receipt(config.review_recovery_receipt, int(pr_data["number"]), config.review_after_ci_recovery)
    if reserved is None or fresh_recovery(GitHub(github_client), int(pr_data["number"]), config.review_after_ci_recovery) != reserved:
        return False
    with ci_read_phase("ci-recovered-review-effect"):
        checks = _check_github_actions_status(repo_name, pr_data, config, github_client)
        decision = select_pr_progress(PRProgressInputs(scope=PRProgressScope(repo_name, int(pr_data["number"]), str(pr_data["head"]["sha"])), phase=ProgressPhase.IN_HANDLER, ci=checks.observation, mergeable=None, remediation_enabled=False, ci_success=checks.success, ci_pending=checks.in_progress))
    return decision.route is ProgressRoute.ENTER_REVIEW


def _coordinate_pr_review(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    analysis: Dict[str, Any],
    github_checks: Any,
    processing_status: Optional[ProcessedPRResult],
    *,
    force_adversarial_validation: bool,
    adversarial_validation_scheduler: Optional[AdversarialValidationScheduler],
    adjudication_forces_revalidation: bool,
    runtime: PRReviewRuntime,
    prior_actions: Sequence[str],
) -> PRReviewCoordinationResult:
    """Compose ordinary/two-tier review and retain final authority at its effect boundary."""
    pr_number = int(pr_data["number"])
    try:
        controller_identity = github_client.get_authenticated_controller_identity(repo_name)
    except Exception:
        controller_identity = None
    scope = PRReviewScope(
        repository=repo_name,
        pr_number=pr_number,
        head_sha=str((pr_data.get("head") or {}).get("sha") or ""),
        base_sha=str((pr_data.get("base") or {}).get("sha") or ""),
    )
    actions = PRReviewCoordinationResult(prior_actions, scope)
    if config.review_after_ci_recovery:
        from .development_review_supervisor import independent_review_absent

        # This capability can open only the first ordinary review. Existing
        # attempts (including interrupted/unknown publication) retain ownership.
        if not independent_review_absent(pr_number, scope.head_sha) or not _recovered_ci_ready(github_client, repo_name, pr_data, config):
            _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, "CI recovery cannot repeat an attempted independent review")
            return actions
    from .pr_processing_evidence import record_independent_review

    record_independent_review(repo_name, pr_number, scope.head_sha, "entered")
    validation_admission = runtime.admission
    gate_decision: Optional[RetainedDecision] = None
    actions.append(f"All GitHub Actions checks passed for PR #{pr_number}")

    # Check if AUTO_MERGE is enabled before attempting merge
    review_without_merge = config.review_without_merge_pr_url == f"https://github.com/{repo_name}/pull/{pr_number}"
    if not config.AUTO_MERGE and not review_without_merge:
        actions.append(f"Skipping merge for PR #{pr_number} due to configuration (AUTO_MERGE=False)")
        return actions

    # Check for disable-auto-merge label
    labels = pr_data.get("labels", [])
    if any((isinstance(label, dict) and label.get("name") == "disable-auto-merge") or (isinstance(label, str) and label == "disable-auto-merge") for label in labels):
        actions.append(f"Skipping merge for PR #{pr_number} due to 'disable-auto-merge' label")
        return actions

    from .managed_implementation_contract import ManagedImplementationContracts

    try:
        managed = ManagedImplementationContracts(github_client).resolve_pr(repo_name, pr_number)
        managed_verdict = None
        if managed is not None:
            from .specification_product_verification import product_verifier

            pr_data = dict(pr_data)
            _bind_managed_repair(pr_data, IssueOracleResolution(managed_contract=managed))
            verifier = product_verifier(github_client, config=config)
            managed_verdict = verifier.ordinary_verdict(managed, pr_number, scope.head_sha, scope.base_sha)
            if not _is_pr_adversarial_validation_enabled(config, repo_name):
                _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, "The managed implementation requires per-REQ verification; ordinary review is disabled")
                return actions
    except Exception as exc:
        _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, str(exc))
        return actions

    def record_managed_review(result: AdversarialValidationResult, *, resuming_deferred: bool = False) -> bool:
        if managed is None:
            return True
        try:
            live = _strict_pull_request_target(github_client, repo_name, pr_number)
            current = build_adversarial_validation_context(repo_name, live, config, github_client, bypass_cache=True)
            if current.adopted_specification_id != managed.adoption.adoption_id or (current.product_head_sha, current.product_base_sha) != (scope.head_sha, scope.base_sha):
                raise ValueError("The adopted specification or implementation head/base changed during review")
            if not result.review_input_context_identity or validation_input_identity(current) != result.review_input_context_identity:
                raise ValueError("The review does not identify the current adopted specification and product revision")
            observation = verifier.record_pr(managed, pr_number, current, result, resuming_deferred=resuming_deferred)
            if result.allows_auto_merge and observation.status != "pass":
                raise ValueError(observation.reason or "Product requirements were not verified on the adopted specification and product revision")
            return True
        except Exception as exc:
            _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, str(exc))
            return False

    # Reconcile legacy reviewer output before reusing a saved result.
    try:
        retained_correction = resume_pending_review_publication(
            repository=repo_name,
            pr_number=pr_number,
            root=lambda: _pr_validation_repository_cwd(repo_name),
        )
    except Exception as exc:
        _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, f"reviewer publication recovery unavailable: {exc}")
        return actions
    if retained_correction is not None and retained_correction.phase == "review_output_retired":
        actions.append(f"Retired unsent legacy reviewer edits for PR #{pr_number}; reviewing the current head")
    elif retained_correction is not None:
        _record_reviewer_correction(repo_name, pr_number, scope.head_sha, actions, processing_status, retained_correction)
        return actions

    # Check for unresolved review threads. A thread explicitly claimed as
    # addressed by a supported automated reviewer's implementation agent
    # (REQ-001, REQ-011) does not block merge outright; it is instead
    # carried into a fresh adversarial validation run so an independent
    # disposition can decide whether to resolve it.
    thread_gate_enabled = _is_pr_review_thread_gate_enabled(config, repo_name)
    adv_enabled = _is_pr_adversarial_validation_enabled(config, repo_name)
    deferred_store = DeferredPRValidationStore(repo_name)
    deferred_result: Optional[DeferredPRValidation] = None
    deferred_owner: Optional[RetainedDecision] = None
    if adv_enabled:
        try:
            deferred_result = deferred_store.load(pr_number)
            if deferred_result is not None:
                pending_attempts = AdversarialValidationAttemptRepository(repo_name)
                registered = pending_attempts.get(deferred_result.attempt_id)
                changed = (
                    force_adversarial_validation
                    or adjudication_forces_revalidation
                    or (scope.head_sha, scope.base_sha) != (deferred_result.head_sha, deferred_result.base_sha)
                    or deferred_result.policy_identity != deferred_validation_policy_identity(config, thread_gate_enabled, repo_name=repo_name)
                    or registered is None
                    or (registered.pr_number, registered.head_sha, registered.sequence) != (pr_number, deferred_result.head_sha, deferred_result.attempt_sequence)
                    or pending_attempts.latest_sequence(pr_number, deferred_result.head_sha) != deferred_result.attempt_sequence
                )
                already_published = pending_attempts.latest_published_sequence(pr_number, deferred_result.head_sha) >= deferred_result.attempt_sequence
                if already_published:
                    deferred_store.remove(deferred_result.attempt_id)
                    deferred_result = None
                elif changed:
                    _discard_deferred_validation(deferred_store, deferred_result, "review target, policy, or owning attempt changed")
                    deferred_result = None
                elif deferred_result.retry_not_before > time.time():
                    _defer_validation_result(deferred_store, deferred_result, actions, processing_status, runtime)
                    return actions
                else:
                    try:
                        if deferred_result.discussion_admission:
                            saved = EffectiveDecisionStore(repo_name).load(pr_number)
                            if saved is None or (saved.attempt_id, saved.attempt_sequence) != (deferred_result.attempt_id, deferred_result.attempt_sequence):
                                if (
                                    saved is None
                                    or not saved.closure_discussion_scopes
                                    or registered is None
                                    or registered.status != "AWAITING_ACCEPTANCE"
                                    or deferred_result.attempt_sequence <= saved.attempt_sequence
                                    or deferred_result.discussion_admission != _discussion_admission_identity(saved, deferred_result)
                                ):
                                    _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, "Deferred discussion admission changed")
                                    return actions
                                deferred_owner = saved
                        if deferred_owner is None and _reconcile_deferred_validation_publication(github_client, deferred_result, pending_attempts, config):
                            actions.append(f"Reconciled the already-published adversarial review for PR #{pr_number} from attempt {deferred_result.attempt_sequence}; no review was resubmitted")
                            deferred_store.remove(deferred_result.attempt_id)
                            deferred_result = None
                    except Exception as exc:
                        assert deferred_result is not None
                        _defer_validation_result(deferred_store, deferred_result, actions, processing_status, runtime, exc, phase="publication-reconciliation", unavailable_reason="publisher_publication_pending")
                        return actions
        except DeferredPRValidationStateError as exc:
            _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, str(exc))
            return actions
    revalidating_older_head_threads = False
    forced_same_head_revalidation = False
    saved_review_revalidation = False
    gate_retained_resume = False
    acknowledged_repair_threads: Tuple[ReviewThread, ...] = ()
    completed_repair_threads: Tuple[ReviewThread, ...] = ()
    settled_repair_threads: Tuple[ReviewThread, ...] = ()
    published_reviewer_repair_threads: Tuple[ReviewThread, ...] = ()
    current_head_unreviewed = False
    reviewer_login = ""
    claimed_review_threads: Sequence[Any] = ()

    if adv_enabled:
        from .durable_repair_allowance import GenerationLifecycleState, RepairAllowanceLedger
        from .local_review_repair import external_correction_generations

        try:
            explicit_local = any(marker in str(pr_data.get("body") or "") for marker in _LOCAL_REPAIR_MARKERS)
            bound = () if explicit_local else external_correction_generations(repo_name, pr_number)
            generation = None
            if explicit_local or bound:
                ledger = RepairAllowanceLedger()
                read = ledger.initialize_namespace if explicit_local else ledger.get_snapshot
                generation = read("https://api.github.com", repo_name, pr_number).get_outstanding_generation()
                if generation and not explicit_local and generation.generation_id not in bound:
                    generation = None
        except Exception as exc:
            actions.append(f"Local repair allowance could not be read for PR #{pr_number}: {exc}")
            _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.FAILED, {"route_disposition": "LOCAL_EXECUTION", "effect": "local-validation-scoped", "reason": str(exc)})
            if processing_status is not None:
                processing_status.error = str(exc)
                processing_status.outcome = PRProcessingOutcome.FAILED
            return actions
        if generation is not None and generation.owning_identity == "local-review-repair" and generation.lifecycle_state == GenerationLifecycleState.PENDING_REVALIDATION:
            if config.review_after_ci_recovery:
                _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, "CI recovery retains pending local correction ownership")
                return actions
            _verify_pending_local_correction(github_client, repo_name, pr_data, config, actions, processing_status, retry_failed=force_adversarial_validation)
            return actions

    if thread_gate_enabled:
        claimed_thread_state = _get_claimed_review_thread_state(github_client, repo_name, pr_number, config=config)
        if claimed_thread_state.lookup_error:
            actions.append(f"Skipping merge for PR #{pr_number} because review threads could not be checked: {claimed_thread_state.lookup_error}")
            if processing_status is not None:
                processing_status.error = claimed_thread_state.lookup_error
                processing_status.outcome = PRProcessingOutcome.FAILED
            _record_pr_stage(pr_number, "pr.review-thread-gate", f"pr#{pr_number} review-thread gate", Outcome.FAILED, {"reason": claimed_thread_state.lookup_error})
            return actions
        if config.review_after_ci_recovery and (claimed_thread_state.has_blocking_unresolved or claimed_thread_state.blocking_unresolved):
            _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, "CI recovery retains the existing review-thread gate; no repair requested")
            return actions
        force_admission_eligible = False
        if adv_enabled:
            if (claimed_thread_state.has_blocking_unresolved or any(not thread.is_change_provenance for thread in claimed_thread_state.claimed) or any(not is_change_provenance_thread(thread) for thread in claimed_thread_state.unresolved)) and (
                not _is_dependabot_pr(pr_data, controller_identity) or _has_dependabot_repair_participation(repo_name, pr_data)
            ):
                # An authentic validator finding remains a merge blocker, but it
                # must not prevent validation of a newer head, nor prevent an
                # explicit --force run from reaching a fresh current-head
                # validation attempt (issue #2106 REQ-001).  Same-head non-PASS
                # results otherwise take the ordinary blocking/dedup path.
                head_sha_for_gate = pr_data.get("head", {}).get("sha", "")
                gate_eligibility = _get_adversarial_validation_eligibility(github_client, repo_name, pr_data)
                if head_sha_for_gate and gate_eligibility.is_applicable and not gate_eligibility.lookup_error:
                    current_status, current_status_error = _get_published_adversarial_validation_status(github_client, repo_name, pr_number, head_sha_for_gate)
                    if current_status_error:
                        actions.append(f"Could not check prior adversarial validation for PR #{pr_number}: {current_status_error}; review-thread processing not started")
                        actions.record_disposition(ReviewDisposition.OPERATIONAL_FAILURE)
                        if processing_status is not None:
                            processing_status.error = current_status_error
                            processing_status.outcome = PRProcessingOutcome.FAILED
                        _record_pr_stage(pr_number, "pr.review-thread-gate", f"pr#{pr_number} review-thread gate", Outcome.FAILED, {"examined_head": head_sha_for_gate, "phase": "saved-result-lookup", "reason": current_status_error})
                        return actions
                    else:
                        # A historical nonpass may identify retained work that needs
                        # bounded reassessment. Only a current receipt permits replay.
                        recovery_status = current_status if current_status in {"BLOCKED", "NEEDS_FIX", "NEEDS_TESTS"} else None
                        if managed is not None and current_status != managed_verdict:
                            current_status = None
                        current_head_unreviewed = current_status is None
                        _gate_resumption, gate_resume_stop = _resume_closure_before_admission(github_client, repo_name, pr_data, head_sha_for_gate, force_adversarial_validation, actions, processing_status, config, deferred_owner)
                        gate_decision = _gate_resumption.scoped_decision if _gate_resumption is not None else None
                        if gate_resume_stop:
                            return actions
                        if _gate_resumption is not None and (_gate_resumption.discussion_changed or (_gate_resumption.ordinary_pass_retained and any(thread.revalidation_discussion for thread in claimed_thread_state.claimed))):
                            claimed_thread_state = _get_claimed_review_thread_state(github_client, repo_name, pr_number, config=config, revalidate_resolved_thread_ids=_gate_resumption.revalidate_thread_ids)
                            if claimed_thread_state.lookup_error:
                                _record_review_wait(repo_name, pr_number, head_sha_for_gate, actions, processing_status, claimed_thread_state.lookup_error)
                                return actions
                        # A retained ordinary PASS whose closure was accepted completes its own
                        # outstanding publication/thread effects below; its accepted finding is
                        # closed, so no repair is replayed or requested for it.
                        gate_retained_resume = _gate_resumption is not None and _gate_resumption.ordinary_pass_retained and current_status != "PASS"
                        gate_assessment = _assess_saved_review_state(repo_name, pr_data, head_sha_for_gate, current_status or recovery_status, _authentic_root_threads(repo_name, claimed_thread_state), force_adversarial_validation, github_client, config)
                        if gate_assessment.action == SAVED_REVIEW_WAIT and deferred_result is None:
                            _record_review_wait(repo_name, pr_number, head_sha_for_gate, actions, processing_status, gate_assessment.reason)
                            return actions
                        saved_review_revalidation = deferred_result is not None or gate_assessment.action == SAVED_REVIEW_REVALIDATE or gate_retained_resume or bool(_gate_resumption and _gate_resumption.discussion_changed)
                        if saved_review_revalidation:
                            revalidation_reason = _gate_resumption.reason if _gate_resumption and _gate_resumption.discussion_changed else gate_assessment.reason or "its closure was accepted from the retained ordinary result"
                            actions.append(f"Saved {current_status} review for PR #{pr_number} is not clearance: {revalidation_reason}")
                            if current_status == "PASS":
                                _record_pr_stage(pr_number, "pr.review-thread-gate", f"pr#{pr_number} review-thread gate", Outcome.DEFERRED, {"examined_head": head_sha_for_gate, "reason": "saved PASS requires independent thread closure", "blocking_count": len(claimed_thread_state.unresolved)})
                        if current_status in ADVERSARIAL_REVIEW_BLOCKING_STATUSES and not adjudication_forces_revalidation and not saved_review_revalidation:
                            report, report_error = _get_published_adversarial_validation_comment(github_client, repo_name, pr_number, head_sha_for_gate)
                            if report_error or not report:
                                actions.append(f"Cannot replay current-head adversarial feedback for PR #{pr_number}: {report_error or 'published report is unavailable'}")
                                _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.FAILED, {"effect": "adversarial-feedback-replay", "examined_head": head_sha_for_gate, "reason": report_error or "published report is unavailable"})
                                return actions
                            repair_result, requires_reassessment = _replay_saved_nonpass_review(github_client, repo_name, pr_data, head_sha_for_gate, report, gate_assessment.projection, config)
                            actions.extend(repair_result)
                            if requires_reassessment:
                                saved_review_revalidation = True
                            else:
                                replay_handoff, _ = classify_repair_handoff(repair_result)
                                actions.record_disposition(ReviewDisposition.CORRECTIVE_HANDOFF if replay_handoff == HANDOFF_DISPATCHED else ReviewDisposition.CORRECTION_WAITING)
                                actions.append(f"Reused unresolved {current_status} validation for PR #{pr_number} at unchanged commit {head_sha_for_gate[:8]}; repair takes priority over another full validation")
                                _record_pr_stage(
                                    pr_number,
                                    "pr.repair-delegation",
                                    f"pr#{pr_number} repair delegation",
                                    _adversarial_repair_outcome(repair_result, processing_status),
                                    {
                                        "effect": "adversarial-feedback-replay",
                                        "examined_head": head_sha_for_gate,
                                        "route_disposition": getattr(repair_result, "route_disposition", "CLOUD"),
                                        "local_phase": getattr(repair_result, "local_phase", ""),
                                        "review_disposition": ReviewDisposition.CORRECTIVE_HANDOFF.value if classify_repair_handoff(repair_result)[0] == HANDOFF_DISPATCHED else ReviewDisposition.CORRECTION_WAITING.value,
                                    },
                                )
                                if getattr(repair_result, "local_phase", "") in {"completed_no_change", "awaiting_validation"}:
                                    _verify_pending_local_correction(github_client, repo_name, pr_data, config, actions, processing_status, retry_failed=force_adversarial_validation)
                                elif processing_status is not None and getattr(repair_result, "deferred", False):
                                    processing_status.outcome = PRProcessingOutcome.DEFERRED
                                return actions
                        if current_status is None or force_adversarial_validation or adjudication_forces_revalidation or saved_review_revalidation:
                            try:
                                reviewer_login = resolve_reviewer_app_identity(repo_name).login
                            except Exception as exc:
                                logger.error(f"Could not authenticate unresolved adversarial threads for PR #{pr_number}: {exc}")
                            else:
                                forced_same_head_revalidation = current_status is not None and (force_adversarial_validation or adjudication_forces_revalidation or saved_review_revalidation)
                                claimed_thread_state = _allow_older_head_adversarial_threads(claimed_thread_state, reviewer_login, forced=forced_same_head_revalidation, after_pass=current_status == "PASS" and not force_adversarial_validation)
                                revalidating_older_head_threads = any(thread.revalidation_after_head_change for thread in claimed_thread_state.claimed)
                                if revalidating_older_head_threads:
                                    actions.append(f"Allowing adversarial validation of new head {head_sha_for_gate[:8]} with older-head review findings still unresolved")
                                if (force_adversarial_validation or adjudication_forces_revalidation) and any(thread.revalidation_forced for thread in claimed_thread_state.claimed):
                                    actions.append(f"Forcing adversarial validation for PR #{pr_number} at head {head_sha_for_gate[:8]} with unresolved review findings via explicit --force")
                        if force_adversarial_validation or saved_review_revalidation:
                            force_admission_eligible = True
        else:
            claimed_thread_state = _filter_unresolved_review_threads_for_disabled_validator(claimed_thread_state, repo_name)
        if claimed_thread_state.has_blocking_unresolved:
            actions.append(f"Skipping merge for PR #{pr_number} due to unresolved review threads")
            _record_pr_stage(pr_number, "pr.review-thread-gate", f"pr#{pr_number} review-thread gate", Outcome.BLOCKED, {"blocking_count": len(claimed_thread_state.blocking_unresolved)})
            pending_provenance = tuple(thread for thread in claimed_thread_state.blocking_unresolved if is_change_provenance_thread(thread))
            repair_threads = tuple(thread for thread in claimed_thread_state.blocking_unresolved if not is_change_provenance_thread(thread))
            if pending_provenance:
                actions.append(f"Awaiting implementer provenance clarification on {len(pending_provenance)} review thread(s); no code change was requested")
            if repair_threads and not gate_retained_resume:
                exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
                if exhaustion_info and exhaustion_info.is_exhausted:
                    actions.append(f"Review repair stopped for PR #{pr_number}: repair allowance exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}")
                    publish_exhaustion_comment_deduped(github_client, repo_name, pr_number, exhaustion_info)
                    _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.BLOCKED, {"effect": "review-thread-repair", "reason": "repair allowance exhausted", "blocker_ids": list(exhaustion_info.exhausted_blocker_ids)})
                else:
                    repair_kwargs = {
                        "github_client": github_client,
                        "unresolved_threads": repair_threads,
                    }
                    repair_kwargs["config"] = config
                    if current_head_unreviewed and not force_admission_eligible and not pending_provenance:
                        repair_kwargs["allow_current_head_reassessment"] = True
                    repair_result = _delegate_cloud_review_thread_repair(repo_name, pr_data, **repair_kwargs)
                    actions.extend(repair_result)
                    if (revalidating_older_head_threads or current_head_unreviewed) and not force_admission_eligible and not pending_provenance and repair_result.deferred and not repair_result.delivered and repair_result.acknowledged_no_actionable_feedback:
                        # Acknowledged ordinary corrections can admit the first
                        # current-head review without an older authentic finding.
                        # These ordinary roots retain their merge/closure gates.
                        acknowledged_repair_threads = repair_threads
                    if current_head_unreviewed and not force_admission_eligible and not pending_provenance and repair_result.deferred and not repair_result.delivered and repair_result.completed_no_actionable_feedback:
                        # Completed provider work admits an independent first review,
                        # even when the implementer honestly reports incomplete work.
                        completed_repair_threads = repair_threads
                    if current_head_unreviewed and not force_admission_eligible and not pending_provenance and repair_result.deferred and not repair_result.delivered and repair_result.settled_no_actionable_feedback:
                        # Current native task settlement permits examination of this
                        # head without claiming discarded historical work completed.
                        settled_repair_threads = repair_threads
                    if (
                        current_head_unreviewed
                        and not force_admission_eligible
                        and not pending_provenance
                        and not (acknowledged_repair_threads or completed_repair_threads or settled_repair_threads)
                        and repair_result.deferred
                        and not repair_result.delivered
                        and not repair_result.wait_reason
                        and repair_result.no_pending_feedback
                        and all(not thread.is_resolved and not thread.comments_truncated and thread.comments for thread in repair_threads)
                    ):
                        try:
                            if _published_reviewer_correction_applies(github_client, repo_name, pr_data):
                                published_reviewer_repair_threads = repair_threads
                        except Exception as exc:
                            _record_review_wait(repo_name, pr_number, head_sha_for_gate, actions, processing_status, f"published reviewer correction evidence is unavailable: {exc}")
                            return actions
                    if repair_result.deferred and processing_status is not None:
                        processing_status.error = None
                        processing_status.outcome = PRProcessingOutcome.DEFERRED
                    elif not repair_result.delivered and processing_status is not None and not force_admission_eligible:
                        processing_status.error = repair_result[0] if repair_result else "Unresolved review repair was not delivered"
                        processing_status.outcome = PRProcessingOutcome.FAILED
                    _record_pr_stage(
                        pr_number,
                        "pr.repair-delegation",
                        f"pr#{pr_number} repair delegation",
                        Outcome.ACCEPTED_HANDOFF if repair_result.delivered else (Outcome.DEFERRED if repair_result.deferred else Outcome.FAILED),
                        {"effect": "review-thread-repair", "thread_count": len(repair_threads), "route_disposition": repair_result.route_disposition, "local_phase": repair_result.local_phase, "reason": repair_result.diagnostic_reason, "head_sha": str(pr_data.get("head", {}).get("sha") or "")},
                    )
                    if repair_result.local_phase in {"completed_no_change", "awaiting_validation"} and adv_enabled:
                        _verify_pending_local_correction(github_client, repo_name, pr_data, config, actions, processing_status, retry_failed=force_adversarial_validation)
                        return actions
            if not force_admission_eligible and not acknowledged_repair_threads and not completed_repair_threads and not settled_repair_threads and not published_reviewer_repair_threads:
                return actions
            if completed_repair_threads:
                actions.append(f"Continuing to first current-head adversarial validation for PR #{pr_number} after completed cloud review repairs; ordinary unresolved threads remain merge blockers")
                _record_pr_stage(
                    pr_number,
                    "pr.review-thread-gate",
                    f"pr#{pr_number} review-thread gate",
                    Outcome.DEFERRED,
                    {
                        "effect": "completed-cloud-review-reassessment",
                        "examined_head": head_sha_for_gate,
                        "blocking_thread_ids": [thread.id for thread in completed_repair_threads],
                    },
                )
            elif settled_repair_threads:
                actions.append(f"Continuing to first current-head adversarial validation for PR #{pr_number} after observing a settled current Codex task with retained historical feedback; historical completion remains unproven")
                _record_pr_stage(
                    pr_number,
                    "pr.review-thread-gate",
                    f"pr#{pr_number} review-thread gate",
                    Outcome.DEFERRED,
                    {
                        "effect": "settled-cloud-task-reassessment",
                        "examined_head": head_sha_for_gate,
                        "blocking_thread_ids": [thread.id for thread in settled_repair_threads],
                    },
                )
            elif published_reviewer_repair_threads:
                actions.append(f"Continuing to independent current-head validation for PR #{pr_number} after a published reviewer correction; ordinary unresolved threads remain merge blockers")
                _record_pr_stage(
                    pr_number,
                    "pr.review-thread-gate",
                    f"pr#{pr_number} review-thread gate",
                    Outcome.DEFERRED,
                    {
                        "effect": "published-reviewer-correction-reassessment",
                        "examined_head": head_sha_for_gate,
                        "blocking_thread_ids": [thread.id for thread in published_reviewer_repair_threads],
                    },
                )
            elif acknowledged_repair_threads:
                actions.append(f"Continuing to current-head adversarial validation for PR #{pr_number} after acknowledged cloud review repairs; ordinary unresolved threads remain merge blockers")
                _record_pr_stage(
                    pr_number,
                    "pr.review-thread-gate",
                    f"pr#{pr_number} review-thread gate",
                    Outcome.DEFERRED,
                    {
                        "effect": "acknowledged-review-reassessment",
                        "examined_head": head_sha_for_gate,
                        "blocking_thread_ids": [thread.id for thread in acknowledged_repair_threads],
                        "revalidation_thread_ids": [thread.thread_id for thread in claimed_thread_state.claimed if thread.revalidation_after_head_change],
                    },
                )
            else:
                # Explicit force and saved-result admission retain their existing
                # authority; unresolved roots are checked again before merge.
                actions.append(f"Continuing to forced adversarial validation for PR #{pr_number} despite unresolved review threads (explicit --force); merge remains blocked while they are unresolved")

        claimed_review_threads = claimed_thread_state.claimed
        if claimed_review_threads:
            actions.append(f"PR #{pr_number} has {len(claimed_review_threads)} claimed-addressed review thread(s) pending independent validation")

    # Strong-model adversarial validation step. Issue-less PRs have no
    # independent specification oracle, so validation is not applicable.
    # Dependabot PRs have automated provenance and are not subject to
    # adversarial validation.
    adversarial_validation_enabled = adv_enabled and (managed is not None or not _is_dependabot_pr(pr_data, controller_identity) or _has_dependabot_repair_participation(repo_name, pr_data))
    adversarial_validation_applicable = False
    if not adversarial_validation_enabled:
        _record_pr_stage(
            pr_number,
            "pr.adversarial-validation",
            f"pr#{pr_number} adversarial validation",
            Outcome.SKIPPED,
            {"reason": "disabled" if not adv_enabled else "dependabot PR is not subject to adversarial validation"},
        )
        if not adv_enabled:
            # REQ-005/REQ-011: explicit disablement is a reached BYPASSED
            # observation, never a new review or verdict.
            _record_pr_adversarial_review_bypassed(repo_name, pr_data, config, thread_gate_enabled)
    if adversarial_validation_enabled:
        adversarial_eligibility = _get_adversarial_validation_eligibility(github_client, repo_name, pr_data)
        if adversarial_eligibility.lookup_error:
            actions.append(f"Could not verify adversarial-validation eligibility for PR #{pr_number}: {adversarial_eligibility.lookup_error}; merge not attempted")
            if processing_status is not None:
                processing_status.error = adversarial_eligibility.lookup_error
                processing_status.outcome = PRProcessingOutcome.FAILED
            _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.FAILED, {"reason": adversarial_eligibility.lookup_error, "phase": "eligibility"})
            return actions

        adversarial_validation_applicable = adversarial_eligibility.is_applicable
        if not adversarial_validation_applicable:
            actions.append(f"Skipped adversarial validation for PR #{pr_number}: no linked Issue specification oracle")
            logger.info(f"PR #{pr_number} has no linked Issue; adversarial validation is not applicable")
            _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.SKIPPED, {"reason": "no linked Issue specification oracle"})
        elif not thread_gate_enabled:
            # When thread gate is disabled, adversarial validation may still read
            # claimed threads for independent validation (REQ-004), but lookup errors
            # do not fail or defer the PR (REQ-003).
            adv_thread_state = _get_claimed_review_thread_state(github_client, repo_name, pr_number, config=config)
            if adv_thread_state.lookup_error:
                logger.warning(f"Failed to check review threads for adversarial validation of PR #{pr_number}: {adv_thread_state.lookup_error}")
            else:
                claimed_review_threads = adv_thread_state.claimed
                if claimed_review_threads:
                    actions.append(f"PR #{pr_number} has {len(claimed_review_threads)} claimed-addressed review thread(s) pending independent validation")

    ordinary_opening_token = ""
    ordinary_opening_error = ""
    native_recovery: Optional[NativeRecoveryRecord] = None
    native_recovery_requested = False
    native_continuation: Optional[NativeRecoveryContinuation] = None
    native_recovery_worktree: Optional[str] = None
    native_recovery_snapshot: Optional[ReviewWorkspaceSnapshot] = None
    fresh_ordinary_result = False
    ordinary_review_verified = False
    if adversarial_validation_enabled and adversarial_validation_applicable:
        # Bind any ordinary result to the opening in which its authority is
        # produced.  Capturing this after publication would allow a same-head
        # close/reopen in that interval to relabel the old result as current.
        try:
            pre_ordinary_target = _strict_pull_request_target(github_client, repo_name, pr_number)
            pre_ordinary_strong_inputs = _two_tier_gate_inputs(github_client, repo_name, pre_ordinary_target)
            if pre_ordinary_strong_inputs is not None or any(profile.prepare_argv is not None for profile in effective_validation_runner_profiles(config)):
                ordinary_opening_token = _pr_open_incarnation_token(github_client, repo_name, pr_number, pre_ordinary_target)
        except Exception as exc:
            ordinary_opening_error = str(exc)

        # A staged publication survives independently of the deferred proposal.
        # This closes the crash window after GitHub accepted the native review.
        recovery_attempts = AdversarialValidationAttemptRepository(repo_name)
        try:
            native_recovery = recovery_attempts.get_native_recovery(pr_number)
            if native_recovery is not None:
                if native_recovery.phase == "invalidated":
                    native_recovery = None
                elif (native_recovery.identity.request.head_sha, native_recovery.identity.request.base_sha) != (scope.head_sha, scope.base_sha):
                    recovery_attempts.invalidate_native_recovery(native_recovery.identity.attempt_id, "PR head or base changed")
                    native_recovery = None
                elif force_adversarial_validation or adjudication_forces_revalidation:
                    native_recovery = None
                elif deferred_result is None:
                    if native_recovery.phase == "consumed":
                        registered_successor = recovery_attempts.get(native_recovery.successor_attempt_id)
                        successor_published = recovery_attempts.latest_published_sequence(pr_number, scope.head_sha) == native_recovery.successor_sequence
                        successor_decision = EffectiveDecisionStore(repo_name).load(pr_number)
                        accepted_successor_pass = (
                            registered_successor is not None
                            and successor_published
                            and successor_decision is not None
                            and (successor_decision.attempt_id, successor_decision.attempt_sequence, successor_decision.head_sha, successor_decision.base_sha) == (native_recovery.successor_attempt_id, native_recovery.successor_sequence, scope.head_sha, scope.base_sha)
                            and successor_decision.status == "PASS"
                            and successor_decision.publication == PUBLICATION_CONFIRMED
                        )
                        if recovery_attempts.latest_sequence(pr_number, scope.head_sha) > native_recovery.successor_sequence or accepted_successor_pass:
                            native_recovery = None
                    else:
                        native_recovery = _confirm_native_recovery(github_client, recovery_attempts, native_recovery, config)
        except Exception as exc:
            if native_recovery is not None:
                retry_at = (exc.retry_at if isinstance(exc, GitHubRequestDeferred) else time.time() + 60.0) if native_recovery.phase in {"staged", "pending"} else None
                _record_native_recovery_wait(native_recovery, actions, processing_status, f"Current recovery evidence is unavailable: {exc}", retry_at=retry_at)
            else:
                _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, f"Native recovery ownership could not be read: {exc}")
                actions.retry_not_before = exc.retry_at if isinstance(exc, GitHubRequestDeferred) else time.time() + 60.0
                if processing_status is not None:
                    processing_status.retry_not_before = actions.retry_not_before
            return actions

        max_adv_reviews = config.MAX_ADVERSARIAL_VALIDATIONS if config.MAX_ADVERSARIAL_VALIDATIONS is not None else config.MAX_ADVERSARIAL_REVIEWS
        if max_adv_reviews is not None and max_adv_reviews >= 0:
            try:
                existing_pr_comments = github_client.get_pr_comments(repo_name, pr_number) if github_client else []
                existing_reviews = github_client.get_pr_reviews_strict(repo_name, pr_number) if github_client else []
                reviewer_identity = resolve_reviewer_app_identity(repo_name)
                authoritative_reviews = [review for review in existing_reviews if reviewer_identity.matches_login(_comment_value(_comment_value(review, "user") or {}, "login", ""))]
                adv_review_count = count_adversarial_validation_comments(existing_pr_comments) + count_adversarial_validation_comments(authoritative_reviews)
            except Exception as e:
                logger.error(f"Failed to check adversarial validation count for PR #{pr_number}: {e}")
                actions.append(f"Could not check prior adversarial validation count for PR #{pr_number}: {e}; validation not started")
                if processing_status is not None:
                    processing_status.error = str(e)
                    processing_status.outcome = PRProcessingOutcome.FAILED
                return actions

            provenance_fingerprint = change_provenance_reply_fingerprint(claimed_review_threads)
            current_head_sha = pr_data.get("head", {}).get("sha", "")
            saved_status, saved_status_error = _get_published_adversarial_validation_status(
                github_client,
                repo_name,
                pr_number,
                current_head_sha,
            )
            if saved_status_error:
                actions.append(f"Could not check unresolved specification gaps for PR #{pr_number}: {saved_status_error}; merge not attempted")
                if processing_status is not None:
                    processing_status.error = saved_status_error
                    processing_status.outcome = PRProcessingOutcome.FAILED
                return actions
            # A currently applicable published EXHAUSTED result establishes
            # a deferred retry obligation that bypasses the review-count
            # limit once due, without needing --force (REQ-005, REQ-006).
            exhaustion_retry_due, exhaustion_retry_error = _adversarial_validation_exhaustion_retry_due(github_client, repo_name, pr_number, current_head_sha, saved_status)
            if exhaustion_retry_error:
                actions.append(f"Could not check deferred adversarial-validation retry state for PR #{pr_number}: {exhaustion_retry_error}; validation not started")
                if processing_status is not None:
                    processing_status.error = exhaustion_retry_error
                    processing_status.outcome = PRProcessingOutcome.FAILED
                return actions
            # An applicable saved ERROR must reach the normal same-head
            # trigger/reuse decision below. A review-count limit cannot turn
            # that non-result into merge clearance (#2770/REQ-001).
            if native_recovery is not None and adv_review_count >= max_adv_reviews and deferred_result is None and not provenance_fingerprint and not force_adversarial_validation and not revalidating_older_head_threads and not saved_review_revalidation and not exhaustion_retry_due:
                _record_native_recovery_wait(native_recovery, actions, processing_status, "The review limit blocks environment recovery; the interrupted review remains non-passing")
                return actions
            if (
                (managed is None or managed_verdict == "PASS")
                and adv_review_count >= max_adv_reviews
                and deferred_result is None
                and saved_status != "ERROR"
                and not provenance_fingerprint
                and not force_adversarial_validation
                and not revalidating_older_head_threads
                and not saved_review_revalidation
                and not exhaustion_retry_due
            ):
                exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
                if exhaustion_info and exhaustion_info.is_exhausted:
                    actions.append(f"Automatic merge disabled for PR #{pr_number}: repair allowance exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}")
                    publish_exhaustion_comment_deduped(github_client, repo_name, pr_number, exhaustion_info)
                    _record_pr_stage(
                        pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.BLOCKED, {"reason": "repair allowance exhausted", "blocker_ids": list(exhaustion_info.exhausted_blocker_ids), "machine_readable_reason": exhaustion_info.machine_readable_reason}
                    )
                    return actions

                actions.append(f"Skipped adversarial validation for PR #{pr_number}: reached maximum adversarial review limit ({max_adv_reviews})")
                logger.info(f"PR #{pr_number} reached maximum adversarial review limit ({adv_review_count}/{max_adv_reviews})")
                if saved_status == "PASS_WITH_SPECIFICATION_GAPS":
                    actions.append(f"Automatic merge disabled for PR #{pr_number}: unresolved specification gaps require human policy review")
                    _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.BLOCKED, {"reason": "unresolved specification gaps", "saved_status": saved_status})
                    return actions
                if saved_status == "NEEDS_TESTS":
                    actions.append(f"Automatic merge disabled for PR #{pr_number}: unresolved material test-oracle gaps require focused regression tests")
                    _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.BLOCKED, {"reason": "unresolved test-oracle gaps", "saved_status": saved_status})
                    return actions
                should_run_validation = False
                _record_pr_stage(
                    pr_number,
                    "pr.adversarial-validation",
                    f"pr#{pr_number} adversarial validation",
                    Outcome.DEFERRED if saved_status == "EXHAUSTED" else Outcome.SKIPPED,
                    {"reason": "reached maximum adversarial review limit", "max_adv_reviews": max_adv_reviews, "saved_status": saved_status},
                )
            else:
                if adv_review_count >= max_adv_reviews and force_adversarial_validation:
                    actions.append(f"Forcing adversarial validation for PR #{pr_number} beyond the normal review limit")
                elif adv_review_count >= max_adv_reviews and revalidating_older_head_threads:
                    actions.append(f"Revalidating PR #{pr_number} beyond the review limit because unresolved findings have not been adjudicated on the current head")
                elif adv_review_count >= max_adv_reviews and exhaustion_retry_due:
                    actions.append(f"Retrying adversarial validation for PR #{pr_number} beyond the review limit: prior backend quota/usage exhaustion is due for automatic retry")
                elif adv_review_count >= max_adv_reviews and saved_review_revalidation:
                    actions.append(f"Revalidating PR #{pr_number} beyond the review limit because the saved review requires independent closure")
                elif adv_review_count >= max_adv_reviews and saved_status == "ERROR" and not provenance_fingerprint:
                    actions.append(f"Checking the saved ERROR for PR #{pr_number} despite the review limit; the limit does not authorize merge")
                elif adv_review_count >= max_adv_reviews:
                    actions.append(f"Revalidating PR #{pr_number} beyond the review limit because new change-provenance evidence was supplied")
                should_run_validation = True
        else:
            should_run_validation = True

        if should_run_validation:
            codex_review = _get_codex_review_state(github_client, repo_name, pr_number)
            if codex_review.lookup_error:
                actions.append(f"Could not determine Codex review state for PR #{pr_number}: {codex_review.lookup_error}; validation not started")
                if processing_status is not None:
                    processing_status.error = codex_review.lookup_error
                    processing_status.outcome = PRProcessingOutcome.FAILED
                return actions
            if codex_review.present and not codex_review.completed:
                actions.append(f"Waiting for Codex GitHub review to complete for PR #{pr_number}; adversarial validation not started")
                _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.DEFERRED, {"reason": "waiting for Codex GitHub review"})
                return actions
            if codex_review.completed:
                post_codex_thread_state = _get_claimed_review_thread_state(github_client, repo_name, pr_number)
                if post_codex_thread_state.lookup_error:
                    if thread_gate_enabled:
                        actions.append(f"Codex review completed for PR #{pr_number}, but review threads could not be rechecked: {post_codex_thread_state.lookup_error}; validation not started")
                        if processing_status is not None:
                            processing_status.error = post_codex_thread_state.lookup_error
                            processing_status.outcome = PRProcessingOutcome.FAILED
                        return actions
                    else:
                        logger.warning(f"Codex review completed for PR #{pr_number}, but review threads could not be rechecked: {post_codex_thread_state.lookup_error}")
                else:
                    if revalidating_older_head_threads:
                        post_codex_thread_state = _allow_older_head_adversarial_threads(post_codex_thread_state, reviewer_login)
                    elif any(thread.revalidation_after_pass for thread in claimed_review_threads):
                        post_codex_thread_state = _allow_older_head_adversarial_threads(post_codex_thread_state, reviewer_login, after_pass=True)
                    # REQ-001/REQ-002: the recheck is a second pre-validation
                    # gate, so an explicit --force run must not be blocked here
                    # either, even for a thread that only became visible after
                    # the Codex review completed.
                    if thread_gate_enabled and force_adversarial_validation and post_codex_thread_state.has_blocking_unresolved and (not _is_dependabot_pr(pr_data, controller_identity) or _has_dependabot_repair_participation(repo_name, pr_data)):
                        try:
                            post_codex_reviewer_login = reviewer_login or resolve_reviewer_app_identity(repo_name).login
                        except Exception as exc:
                            logger.error(f"Could not authenticate unresolved adversarial threads after Codex review for PR #{pr_number}: {exc}")
                        else:
                            post_codex_thread_state = _allow_older_head_adversarial_threads(post_codex_thread_state, post_codex_reviewer_login, forced=True)
                            if any(thread.revalidation_forced for thread in post_codex_thread_state.claimed):
                                actions.append(f"Forcing adversarial validation for PR #{pr_number} with unresolved review findings observed after Codex review completion (explicit --force)")
                if post_codex_thread_state.has_blocking_unresolved and thread_gate_enabled:
                    if force_adversarial_validation:
                        actions.append(f"Continuing to forced adversarial validation for PR #{pr_number} despite unresolved review threads observed after Codex review completion (explicit --force); merge remains blocked while they are unresolved")
                    elif completed_repair_threads and post_codex_thread_state.blocking_unresolved == completed_repair_threads:
                        actions.append(f"Continuing to current-head adversarial validation for PR #{pr_number} after Codex review confirmed unchanged completed repairs; ordinary unresolved threads remain merge blockers")
                    elif settled_repair_threads and post_codex_thread_state.blocking_unresolved == settled_repair_threads:
                        actions.append(f"Continuing to current-head adversarial validation for PR #{pr_number} after Codex review confirmed unchanged retained historical feedback; ordinary unresolved threads remain merge blockers")
                    elif published_reviewer_repair_threads and post_codex_thread_state.blocking_unresolved == published_reviewer_repair_threads:
                        actions.append(f"Continuing to independent current-head validation for PR #{pr_number} after Codex review confirmed unchanged discussion of a published reviewer correction; ordinary unresolved threads remain merge blockers")
                    elif acknowledged_repair_threads and post_codex_thread_state.blocking_unresolved == acknowledged_repair_threads:
                        actions.append(f"Continuing to current-head adversarial validation for PR #{pr_number} after Codex review confirmed unchanged acknowledged repairs; ordinary unresolved threads remain merge blockers")
                    else:
                        actions.append(f"Codex review completed for PR #{pr_number} with unresolved review threads; adversarial validation not started")
                        return actions
                # Codex may have just posted its own review threads; use the
                # freshest claimed-thread set for this validation run.
                if not post_codex_thread_state.lookup_error:
                    claimed_review_threads = post_codex_thread_state.claimed

            head_sha = pr_data.get("head", {}).get("sha", "")

            if not head_sha:
                actions.append(f"Adversarial validation blocked PR #{pr_number}: Missing head.sha in PR data")
                logger.warning(f"Adversarial validation blocked PR #{pr_number}: Missing head.sha in PR data")
                return actions

            # Recover older accepted reviews before invoking another LLM:
            # pending roots otherwise block every new publication too.
            publication_recovery = recover_pending_adversarial_publications(repo_name, pr_number)
            if not publication_recovery.success:
                reason = publication_recovery.reason or "review-root association remains incomplete"
                actions.append(f"Adversarial review publication incomplete for PR #{pr_number}: {reason}")
                pending_receipt = publication_recovery.pending_receipt
                actions.record_disposition(ReviewDisposition.CORRECTION_WAITING if pending_receipt else ReviewDisposition.OPERATIONAL_FAILURE)
                _record_pr_stage(
                    pr_number,
                    "pr.adversarial-validation",
                    f"pr#{pr_number} adversarial validation",
                    Outcome.DEFERRED if pending_receipt else Outcome.FAILED,
                    {"examined_head": head_sha, "reason": reason, "phase": "publication-recovery", "review_disposition": actions.disposition.value, "wait_reason": WAIT_INDETERMINATE if pending_receipt else ""},
                )
                if processing_status is not None:
                    processing_status.error = None if pending_receipt else reason
                    processing_status.outcome = PRProcessingOutcome.DEFERRED if pending_receipt else PRProcessingOutcome.FAILED
                return actions

            published_status, lookup_error = _get_published_adversarial_validation_status(
                github_client,
                repo_name,
                pr_number,
                head_sha,
            )
            recovery_status = published_status if published_status in {"BLOCKED", "NEEDS_FIX", "NEEDS_TESTS"} else None
            if managed is not None and published_status != managed_verdict:
                published_status = None
                saved_review_revalidation = True
            unfinished_closure_outcomes: tuple[Any, ...] = ()
            if lookup_error:
                actions.append(f"Could not check prior adversarial validation for PR #{pr_number}: {lookup_error}; validation not started")
                if processing_status is not None:
                    processing_status.error = lookup_error
                    processing_status.outcome = PRProcessingOutcome.FAILED
                return actions
            # Retained closure evidence is consumed before any same-head shortcut
            # or new reviewer admission: outstanding certification, bookkeeping
            # and publication work resume from the durable sources with no model
            # call, and a legacy PASS with closure still outstanding is routed to
            # one combined (closure-aware) ordinary revalidation.
            resumption, resume_stop = _resume_closure_before_admission(github_client, repo_name, pr_data, head_sha, force_adversarial_validation, actions, processing_status, config, deferred_owner)
            if resume_stop:
                return actions
            if gate_decision is not None and (resumption is None or resumption.scoped_decision != gate_decision):
                _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, "Scoped discussion decision changed during admission")
                return actions
            retained_reuse: Optional[ClosureEvidenceRecord | OrdinaryCorrectionEvidence] = None
            if resumption is not None:
                if resumption.ordinary_pass_retained and published_status != "PASS" and (managed is None or managed_verdict == "PASS"):
                    retained_reuse = resumption.retained_record
                    saved_review_revalidation = True
                    actions.append(f"Resuming PR #{pr_number} at commit {head_sha[:8]} from the retained ordinary result of attempt {retained_reuse.attempt_sequence if retained_reuse else '?'}: its closure was accepted; outstanding publication and thread effects complete without another reviewer")
                elif resumption.revalidate and (published_status == "PASS" or resumption.discussion_changed):
                    saved_review_revalidation = True
                    actions.append(f"Revalidating PR #{pr_number} at unchanged commit {head_sha[:8]}: {resumption.reason}")
            if resumption is not None and resumption.discussion_changed:
                selected = resumption.revalidate_thread_ids
                if resumption.retained_record is not None:
                    prior = resumption.retained_record.restore() if isinstance(resumption.retained_record, OrdinaryCorrectionEvidence) else restore_ordinary_result(resumption.retained_record)
                    selected = tuple(sorted(set(selected).union(item.thread_id for item in prior.thread_dispositions if item.status == "ADDRESSED")))
                rebound = _get_claimed_review_thread_state(github_client, repo_name, pr_number, config=config, revalidate_resolved_thread_ids=selected + resumption.discussion_context_ids)
                if rebound.lookup_error:
                    actions.append(f"Current discussion could not be collected for independent validation: {rebound.lookup_error}")
                    return actions
                claimed_review_threads = rebound.claimed
                _record_pr_stage(
                    pr_number,
                    "pr.adversarial-validation",
                    f"pr#{pr_number} adversarial validation",
                    Outcome.DEFERRED,
                    {"effect": "saved-discussion-reassessment", "examined_head": head_sha, "saved_verdict": published_status, "requires_reassessment": True, "thread_ids": list(selected), "reason": resumption.reason},
                )
            provenance_fingerprint = change_provenance_reply_fingerprint(claimed_review_threads)
            has_new_provenance_evidence = False
            saved_pass_has_unresolved_provenance = published_status == "PASS" and bool(provenance_fingerprint)
            if published_status and provenance_fingerprint:
                published_report, report_error = _get_published_adversarial_validation_comment(
                    github_client,
                    repo_name,
                    pr_number,
                    head_sha,
                )
                if report_error:
                    actions.append(f"Could not compare prior provenance evidence for PR #{pr_number}: {report_error}; validation not started")
                    if processing_status is not None:
                        processing_status.error = report_error
                        processing_status.outcome = PRProcessingOutcome.FAILED
                    return actions
                has_new_provenance_evidence = bool(published_report and provenance_fingerprint not in published_report) or saved_pass_has_unresolved_provenance

            # A currently applicable published EXHAUSTED result must not
            # be a terminal same-HEAD deduplication result: once its
            # deferred retry is due, revalidation proceeds without a new
            # commit, manual activity, or --force (REQ-005, REQ-006,
            # REQ-007). BLOCKED/ERROR/INCONCLUSIVE deliberately have no
            # equivalent bypass (REQ-008).
            exhaustion_retry_due, exhaustion_retry_error = _adversarial_validation_exhaustion_retry_due(github_client, repo_name, pr_number, head_sha, published_status)
            if exhaustion_retry_error:
                actions.append(f"Could not check deferred adversarial-validation retry state for PR #{pr_number}: {exhaustion_retry_error}; validation not started")
                if processing_status is not None:
                    processing_status.error = exhaustion_retry_error
                    processing_status.outcome = PRProcessingOutcome.FAILED
                return actions

            # A saved same-head headline is consumed only after the accepted
            # state is re-acquired: a saved PASS is not clearance while an
            # accepted correction is open, retained reconciliation resumes on
            # new evidence, and unchanged evidence waits without repeating work.
            from .reviewer_ci_repeat import repeat_continuation_due

            repeat_evidence_changed = repeat_continuation_due(github_client, repo_name, pr_number, head_sha)
            saved_review_revalidation = saved_review_revalidation or repeat_evidence_changed
            reuse_assessment = _assess_saved_review_state(repo_name, pr_data, head_sha, published_status or recovery_status, claimed_review_threads, force_adversarial_validation, github_client, config)
            scoped_decision = resumption.scoped_decision if resumption is not None else None
            if scoped_decision is not None and deferred_owner is None and not reuse_assessment.recovery_key.startswith("discussion-revalidation-v1:"):
                _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, reuse_assessment.reason or "Scoped discussion admission is no longer current")
                return actions
            if reuse_assessment.action == SAVED_REVIEW_WAIT and deferred_result is None and not repeat_evidence_changed:
                _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, reuse_assessment.reason)
                return actions
            saved_review_revalidation = saved_review_revalidation or deferred_result is not None or reuse_assessment.action == SAVED_REVIEW_REVALIDATE
            if published_status == "PASS" and not saved_review_revalidation:
                # A same-head native review is not enough to prove ordinary
                # convergence after a close/reopen.  The durable ordinary PASS
                # records the opening in which that published result was
                # produced; never relabel it with the opening of this later
                # evaluation.  Missing provenance is likewise non-authorizing.
                cached_inputs = _two_tier_gate_inputs(github_client, repo_name, pr_data)
                if cached_inputs is not None:
                    cached_snapshot = cached_inputs.gate.state.snapshot(pr_number)
                    cached_opening = cached_snapshot.ordinary_pass_opening_token
                    # Scheduling may live only in the durable invalidation queue
                    # after a non-quota refusal, so a positive cycle deadline is
                    # not a reliable marker for unaccepted strong work. Protect
                    # every such admission while leaving accepted closure and
                    # publication effects on their independent resumption path.
                    unaccepted_strong_work = cached_snapshot.phase == PHASE_STRONG_PENDING and cached_snapshot.accepted_strong_round is None and not cached_snapshot.pending_effect
                    if unaccepted_strong_work and (not cached_opening or not ordinary_opening_token or cached_opening != ordinary_opening_token):
                        saved_review_revalidation = True
                        actions.append(f"Revalidating PR #{pr_number} at unchanged commit {head_sha[:8]}: " "the saved ordinary PASS is not bound to the current PR opening")
            if published_status in ADVERSARIAL_REVIEW_BLOCKING_STATUSES and not saved_review_revalidation and reuse_assessment.projection is not None and outstanding_records(reuse_assessment.projection):
                completion_marker = _corrective_completion_marker(repo_name, pr_data, head_sha, github_client)
                if completion_marker and _closure_review_due(repo_name, pr_number, head_sha, reuse_assessment.projection, completion_marker):
                    saved_review_revalidation = True
            if saved_review_revalidation and published_status:
                actions.append(f"Re-deriving the effective decision for PR #{pr_number} at unchanged commit {head_sha[:8]}: the saved {published_status} review is not current clearance")

            independent_review_trigger = force_adversarial_validation or adjudication_forces_revalidation or has_new_provenance_evidence or exhaustion_retry_due or saved_review_revalidation or retained_reuse is not None or deferred_result is not None
            if native_recovery is not None and not independent_review_trigger:
                if native_recovery.phase == "pending" and native_recovery.retry_not_before is not None:
                    if time.time() < native_recovery.retry_not_before:
                        _record_native_recovery_wait(native_recovery, actions, processing_status, "Waiting for the original environment recheck deadline", retry_at=native_recovery.retry_not_before)
                        return actions
                    native_recovery_requested = True
                else:
                    _record_native_recovery_wait(native_recovery, actions, processing_status, native_recovery.reason or "The environment recovery opportunity is already spent or owned")
                    return actions

            reuse_published_review = bool(published_status and not native_recovery_requested and not has_new_provenance_evidence and not exhaustion_retry_due and not saved_review_revalidation and (not force_adversarial_validation or published_status in ADVERSARIAL_REVIEW_BLOCKING_STATUSES))
            if reuse_published_review:
                assert published_status is not None
                if published_status == "ERROR":
                    # Reusing a durable error completes this evaluation, not a
                    # new failed execution. Keep the verdict merge-blocking
                    # without creating an operational failure retry obligation.
                    actions.append(f"Saved adversarial-validation ERROR for PR #{pr_number} at SHA {head_sha[:8]} awaits a supported revalidation trigger")
                    _record_pr_stage(
                        pr_number,
                        "pr.adversarial-validation",
                        f"pr#{pr_number} adversarial validation",
                        Outcome.DEFERRED,
                        {"effect": "saved-validation-wait", "examined_head": head_sha, "saved_verdict": published_status, "reason": "saved_error_requires_revalidation_trigger"},
                    )
                    if processing_status is not None:
                        processing_status.outcome = PRProcessingOutcome.DEFERRED
                if published_status != "PASS":
                    actions.append(f"Adversarial validation remains non-pass for PR #{pr_number}: {published_status}")
                    if published_status in {"NEEDS_FIX", "NEEDS_TESTS"}:
                        published_report, report_error = _get_published_adversarial_validation_comment(
                            github_client,
                            repo_name,
                            pr_number,
                            head_sha,
                        )
                        if report_error:
                            actions.append(f"Could not read the published adversarial report for Codex Cloud: {report_error}")
                            if processing_status is not None:
                                processing_status.error = report_error
                                processing_status.outcome = PRProcessingOutcome.FAILED
                        elif published_report:
                            exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
                            if exhaustion_info and exhaustion_info.is_exhausted:
                                actions.append(f"Cached non-pass report replay stopped for PR #{pr_number}: repair allowance exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}")
                                publish_exhaustion_comment_deduped(github_client, repo_name, pr_number, exhaustion_info)
                                _record_pr_stage(
                                    pr_number,
                                    "pr.repair-delegation",
                                    f"pr#{pr_number} repair delegation",
                                    Outcome.BLOCKED,
                                    {"effect": "adversarial-feedback-replay", "reason": "repair allowance exhausted", "blocker_ids": list(exhaustion_info.exhausted_blocker_ids), "review_disposition": ReviewDisposition.CORRECTION_WAITING.value},
                                )
                            else:
                                feedback_actions, requires_reassessment = _replay_saved_nonpass_review(github_client, repo_name, pr_data, head_sha, published_report, reuse_assessment.projection, config)
                                actions.extend(feedback_actions)
                                if requires_reassessment:
                                    saved_review_revalidation = True
                                    _record_pr_stage(
                                        pr_number,
                                        "pr.adversarial-validation",
                                        f"pr#{pr_number} adversarial validation",
                                        Outcome.DEFERRED,
                                        {"effect": "saved-review-reassessment", "examined_head": head_sha, "saved_verdict": published_status, "requires_reassessment": True},
                                    )
                                else:
                                    _record_pr_stage(
                                        pr_number,
                                        "pr.repair-delegation",
                                        f"pr#{pr_number} repair delegation",
                                        _adversarial_repair_outcome(feedback_actions, processing_status),
                                        {"effect": "adversarial-feedback-replay", "examined_head": head_sha, "route_disposition": getattr(feedback_actions, "route_disposition", "CLOUD"), "local_phase": getattr(feedback_actions, "local_phase", "")},
                                    )
                                    if getattr(feedback_actions, "deferred", False) and processing_status is not None:
                                        processing_status.error = None
                                        processing_status.outcome = PRProcessingOutcome.DEFERRED
                                    if getattr(feedback_actions, "local_phase", "") in {"completed_no_change", "awaiting_validation"}:
                                        _verify_pending_local_correction(github_client, repo_name, pr_data, config, actions, processing_status, retry_failed=force_adversarial_validation)
                if not saved_review_revalidation:
                    # REQ-005/REQ-011: an authoritative same-head result is
                    # consumed without a new reviewer-backend invocation.
                    # Provenance for the producing review may be genuinely
                    # unavailable (legacy pre-instrumentation result).
                    reuse_target = PrAdversarialReviewTarget(repository=repo_name, pr_number=pr_number, head_sha=head_sha)
                    reuse_policy_identity = _pr_adversarial_policy_identity(config, thread_gate_enabled)
                    reuse_source_review_id = find_reusable_source_review_id(reuse_target, policy_identity=reuse_policy_identity)
                    record_reused(
                        reuse_target,
                        policy_identity=reuse_policy_identity,
                        source_review_id=reuse_source_review_id,
                        native_verdict=published_status,
                        related_issue_membership=_pr_adversarial_linked_issue_membership(repo_name, pr_data, adversarial_eligibility.issue_numbers),
                    )
                    actions.append(f"Skipped adversarial validation for PR #{pr_number}: commit {head_sha[:8]} was already validated as {published_status}")
                    if published_status != "PASS":
                        # Repair, exhaustion and native recovery have independent obligations.
                        actions.saved_validation_wait = published_status in {"INCONCLUSIVE", "BLOCKED", "ERROR"} and not independent_review_trigger and native_recovery is None
                        return actions
            if not reuse_published_review or saved_review_revalidation:
                if force_adversarial_validation:
                    actions.append(f"Forcing a new adversarial-validation attempt for PR #{pr_number} at unchanged commit {head_sha[:8]}")
                elif has_new_provenance_evidence:
                    if saved_pass_has_unresolved_provenance:
                        actions.append(f"Revalidating PR #{pr_number} at unchanged commit {head_sha[:8]} because a saved PASS still has an unresolved provenance thread")
                    else:
                        actions.append(f"Revalidating PR #{pr_number} at unchanged commit {head_sha[:8]} using new implementer provenance evidence")
                elif exhaustion_retry_due:
                    actions.append(f"Retrying adversarial validation for PR #{pr_number} at unchanged commit {head_sha[:8]}: prior backend quota/usage exhaustion is due for automatic retry")
                # From here onward only this attempt's validated result may
                # drive the decision; a saved same-head verdict is history.
                published_status = None
                discussion_only = set(resumption.discussion_context_ids) if resumption is not None else set()
                if resumption is not None and resumption.revalidate and not resumption.discussion_changed and retained_reuse is None:
                    try:
                        bridge, target = _accepted_state_inputs(repo_name, pr_data, head_sha)
                        claimed_review_threads, discussion_only = _include_resolved_strong_threads(github_client, bridge, target, claimed_review_threads)
                    except Exception as exc:
                        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, f"Strong finding discussion is unavailable: {exc}")
                        return actions
                closure_snapshot = None
                if claimed_review_threads:
                    try:
                        closure_snapshot = CanonicalPRBlockerLedger().initialize_namespace("https://api.github.com", repo_name, pr_number)
                    except Exception as exc:
                        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, f"canonical thread-closure scope is unavailable: {exc}")
                        return actions
                claimed_review_threads_section = render_claimed_review_threads_section(claimed_review_threads, snapshot=closure_snapshot)
                _require_pr_automation(github_client, repo_name, pr_number)
                if adversarial_validation_scheduler is not None:
                    lease = validation_admission.enter_context(adversarial_validation_scheduler.admit(repo_name, pr_number))
                    if not lease.acquired:
                        actions.append(f"Skipped duplicate local adversarial-validation trigger for PR #{pr_number}")
                        return actions
                attempt_repository = AdversarialValidationAttemptRepository(repo_name)
                deferred_context = None
                deferred_context_identity = ""
                thread_snapshot = hashlib.sha256(claimed_review_threads_section.encode()).hexdigest()
                if deferred_result is not None and retained_reuse is None:
                    pending_candidate = deferred_result
                    try:
                        if not _deferred_validation_inputs_current(deferred_result, pr_data, config, github_client):
                            _discard_deferred_validation(deferred_store, deferred_result, "reviewed inputs changed")
                            deferred_result = None
                        else:
                            deferred_context = _two_tier_gate_inputs(github_client, repo_name, pr_data)
                            deferred_context_identity = _deferred_validation_context_identity(repo_name, pr_data, ordinary_opening_token, deferred_context)
                            if deferred_result.thread_snapshot != thread_snapshot or deferred_result.context_identity != deferred_context_identity or not _deferred_validation_canonical_context_current(deferred_result, pr_data, claimed_review_threads):
                                _discard_deferred_validation(deferred_store, deferred_result, "review discussion or canonical context changed")
                                deferred_result = None
                    except Exception as exc:
                        _defer_validation_result(deferred_store, pending_candidate, actions, processing_status, runtime, exc)
                        return actions
                    if deferred_owner is not None and (deferred_result is None or deferred_store.load(pr_number) != deferred_result or EffectiveDecisionStore(repo_name).load(pr_number) != deferred_owner):
                        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, "Deferred discussion inputs or owner changed")
                        return actions
                    # Dropping a deferred result does not grant a new admission.
                    # Its saved assessment may already have spent this discussion.
                    if deferred_result is None and reuse_assessment.action == SAVED_REVIEW_WAIT and not repeat_evidence_changed:
                        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, reuse_assessment.reason)
                        return actions
                if retained_reuse is not None and attempt_repository.latest_sequence(pr_number, head_sha) != retained_reuse.attempt_sequence:
                    retained_reuse = None  # a newer attempt exists: its own verdict governs, never the older retained result
                # Reusing the retained result consumes its existing attempt; no new attempt is registered.
                if retained_reuse is None and deferred_result is None and reuse_assessment.recovery_key:
                    try:
                        recovery_admitted = EffectiveDecisionStore(repo_name).spend_reconciliation(pr_number, reuse_assessment.recovery_key, head_sha, str((pr_data.get("base") or {}).get("sha") or ""), expected=scoped_decision)
                    except DecisionRetentionError as exc:
                        actions.record_disposition(ReviewDisposition.OPERATIONAL_FAILURE)
                        actions.append(f"Legacy ordinary recovery for PR #{pr_number} could not be retained: {exc}; no reviewer was invoked")
                        _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.FAILED, {"examined_head": head_sha, "reason": str(exc), "review_disposition": ReviewDisposition.OPERATIONAL_FAILURE.value})
                        if processing_status is not None:
                            processing_status.error = str(exc)
                            processing_status.outcome = PRProcessingOutcome.FAILED
                        return actions
                    if not recovery_admitted:
                        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, "the recovery was already admitted or its saved decision changed")
                        return actions
                    if scoped_decision is not None:
                        scoped_decision = recovery_admitted
                    if reuse_assessment.recovery_key.startswith("discussion-binding-recovery-v1:"):
                        retained_discussion = EffectiveDecisionStore(repo_name).load(pr_number)
                        _record_pr_stage(
                            pr_number,
                            "pr.adversarial-validation",
                            f"pr#{pr_number} adversarial validation",
                            Outcome.DEFERRED,
                            {
                                "effect": "saved-discussion-binding-recovery",
                                "examined_head": head_sha,
                                "thread_ids": retained_discussion.discussion_revalidation_thread_ids if retained_discussion is not None else [],
                                "requires_reassessment": True,
                                "reason": reuse_assessment.reason,
                            },
                        )
                if deferred_result is not None and retained_reuse is None:
                    attempt = AdversarialValidationAttempt(deferred_result.attempt_id, deferred_result.attempt_sequence)
                elif native_recovery_requested:
                    assert native_recovery is not None
                    reservation = None
                    try:
                        confirmed_recovery = _confirm_native_recovery(github_client, attempt_repository, native_recovery, config)
                        if confirmed_recovery is None:
                            _record_native_recovery_wait(native_recovery, actions, processing_status, "The interrupted request was superseded before reservation")
                            return actions
                        native_recovery = confirmed_recovery
                        reservation = attempt_repository.reserve_native_recovery(native_recovery.identity)
                        if reservation is None:
                            held = attempt_repository.get_native_recovery(pr_number, head_sha) or native_recovery
                            _record_native_recovery_wait(held, actions, processing_status, "Another operation owns or has spent the environment recovery opportunity")
                            return actions
                        native_recovery_worktree = validation_admission.enter_context(isolated_pr_head_worktree(repo_name, pr_number, head_sha))
                        native_recovery_snapshot = capture_review_workspace(native_recovery_worktree, head_sha)
                        validation_admission.enter_context(bind_editable_review(native_recovery_snapshot))
                        with bind_pr_review_designation():
                            preparation = prepare_native_recovery(native_recovery.identity.request, config, native_recovery_worktree)
                        if preparation.readiness is None:
                            preparation_receipt = preparation.execution.preparation
                            outcome = preparation_receipt.status if preparation_receipt is not None else "unknown"
                            reason = preparation_receipt.diagnostic if preparation_receipt is not None else "No confirmed preparation result was produced"
                            held = attempt_repository.spend_native_recovery(reservation, reason, outcome=outcome) or native_recovery
                            _record_native_recovery_wait(held, actions, processing_status, f"The single environment recheck did not establish readiness: {reason}", effect="native-environment-recheck-failed")
                            return actions
                        _require_pr_automation(github_client, repo_name, pr_number)
                        if _confirm_native_recovery(github_client, attempt_repository, native_recovery, config) is None:
                            _record_native_recovery_wait(native_recovery, actions, processing_status, "The original review changed during environment preparation")
                            return actions
                        successor = attempt_repository.consume_native_recovery(reservation, native_recovery.identity, preparation.readiness)
                        if successor is None:
                            held = attempt_repository.spend_native_recovery(reservation, "Readiness no longer owns the current origin", outcome="superseded") or native_recovery
                            _record_native_recovery_wait(held, actions, processing_status, "No current successor was durably allocated")
                            return actions
                        attempt = successor
                        native_continuation = NativeRecoveryContinuation(native_recovery.identity.request, preparation.readiness)
                        native_recovery = attempt_repository.get_native_recovery(pr_number, head_sha) or native_recovery
                        _record_native_recovery_wait(native_recovery, actions, processing_status, "Confirmed live readiness allocated one successor for the interrupted native test", effect="native-environment-recovery-admitted")
                    except PRAutomationRefused:
                        if reservation is not None:
                            attempt_repository.spend_native_recovery(reservation, "Current automation admission refused recovery", outcome="admission_refused")
                        raise
                    except Exception as exc:
                        held = native_recovery
                        observation_retry: Optional[float] = None
                        if reservation is not None:
                            try:
                                held = attempt_repository.spend_native_recovery(reservation, str(exc), outcome="unknown") or held
                            except Exception:
                                pass  # A persisted reservation remains non-reclaimable if its final write fails.
                        else:
                            # A failed read before reservation has performed no
                            # setup. Preserve its wake, unless readback proves
                            # an uncertain reservation write already committed.
                            try:
                                held = attempt_repository.get_native_recovery(pr_number, head_sha) or held
                                if held.phase in {"staged", "pending"}:
                                    observation_retry = exc.retry_at if isinstance(exc, GitHubRequestDeferred) else time.time() + 60.0
                            except Exception:
                                observation_retry = time.time() + 60.0
                        _record_native_recovery_wait(held, actions, processing_status, f"Environment recovery admission could not be confirmed: {exc}", retry_at=observation_retry, effect="native-environment-recovery-wait" if reservation is None else "native-environment-recheck-failed")
                        return actions
                else:
                    if config.review_after_ci_recovery and not independent_review_absent(pr_number, head_sha):
                        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, "CI recovery evidence changed before review reservation")
                        return actions
                    attempt = AdversarialValidationAttempt(retained_reuse.attempt_id, retained_reuse.attempt_sequence) if retained_reuse is not None else attempt_repository.start(pr_number, head_sha, **({"require_unattempted": True} if config.review_after_ci_recovery else {}))
                runtime.active_attempt_id = attempt.attempt_id
                runtime.decision_attempt_repository = attempt_repository
                runtime.decision_attempt_sequence = attempt.sequence
                # A restored result cannot acquire pre-validation provenance
                # from activity observed during its later replay. Only a fresh
                # backend execution may capture a new snapshot for this attempt.
                if retained_reuse is None and deferred_result is None:
                    codex_remediation_snapshot = _observe_codex_cloud_remediation_activity(repo_name, pr_data, github_client, include_review_source_baseline=True)
                    if codex_remediation_snapshot is not None:
                        try:
                            _record_review_validation_snapshot(
                                _cloud_review_repair_state_path(repo_name),
                                f"<!-- auto-coder-adversarial-validation-attempt:v1:{attempt.sequence}:{attempt.attempt_id} -->",
                                codex_remediation_snapshot,
                            )
                        except (OSError, ValueError) as exc:
                            reason = f"Adversarial validation blocked PR #{pr_number}: pre-validation remediation snapshot could not be persisted: {exc}"
                            actions.append(reason)
                            actions.record_disposition(ReviewDisposition.OPERATIONAL_FAILURE)
                            _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.FAILED, {"attempt_id": attempt.attempt_id, "examined_head": head_sha, "phase": "remediation-snapshot", "reason": reason})
                            if processing_status is not None:
                                processing_status.error = reason
                                processing_status.outcome = PRProcessingOutcome.FAILED
                            return actions
                # REQ-001/REQ-002/REQ-004: one review_id covers every backend
                # invocation (initial round, dynamic-check follow-up, session
                # continuation) belonging to this one logical validation job.
                review_target = PrAdversarialReviewTarget(repository=repo_name, pr_number=pr_number, head_sha=head_sha, base_sha=str((pr_data.get("base") or {}).get("sha") or "") or None)
                review_policy_identity = _pr_adversarial_policy_identity(config, thread_gate_enabled)
                review_related_issue_membership = _pr_adversarial_linked_issue_membership(repo_name, pr_data, adversarial_eligibility.issue_numbers)
                active_review_id: Optional[str] = None
                observed_validation_result: Optional[AdversarialValidationResult] = None
                closure_input: Optional[ReviewExecutionInput] = None
                closure_inputs: Optional[TwoTierGateInputs] = None
                closure_gate: Optional[TwoTierPrGate] = None
                ordinary_authority: Optional[OrdinaryCorrectionEvidence] = None
                proposal_context_identity = ""
                proposal_policy_identity = ""
                resuming_deferred = deferred_result is not None and retained_reuse is None
                try:
                    if resuming_deferred:
                        assert deferred_result is not None
                        val_result = deferred_result.restore_result()
                        active_review_id = deferred_result.review_id or None
                        closure_inputs = deferred_context
                        if closure_inputs is not None:
                            closure_gate = closure_inputs.gate
                            ordinary_authority = _capture_ordinary_correction_authority(repo_name, pr_number, closure_inputs, attempt)
                            with isolated_pr_head_worktree(repo_name, pr_number, head_sha) as validation_worktree:
                                closure_input = _capture_ordinary_closure_input(repo_name, pr_number, closure_inputs, attempt, validation_worktree).review_input
                        bridge, projection_target = _accepted_state_inputs(repo_name, pr_data, head_sha)
                        projection = project_accepted_findings(bridge, projection_target, claimed_review_threads)
                        if not projection.complete:
                            raise RuntimeError("Current accepted finding projection is unavailable")
                        val_result.accepted_finding_projection = project_accepted_findings(bridge, projection_target, claimed_review_threads, accepted_finding_dispositions(val_result, claimed_review_threads, projection, head_sha)) if projection.records else projection
                        if not val_result.accepted_finding_projection.complete:
                            raise RuntimeError("Current accepted finding dispositions could not be confirmed")
                        fresh_ordinary_result = True
                        proposal_context_identity = deferred_result.context_identity
                        actions.append(f"Resuming retained adversarial-validation attempt {attempt.sequence} for PR #{pr_number} without another reviewer")
                        _record_pr_stage(
                            pr_number,
                            "pr.adversarial-validation",
                            f"pr#{pr_number} adversarial validation",
                            Outcome.DEFERRED,
                            {"effect": "validation-result-resumed", "attempt_id": attempt.attempt_id, "attempt_sequence": attempt.sequence, "examined_head": head_sha, **verification_trace_facts(val_result)},
                        )
                    elif retained_reuse is not None:
                        # The accepted closure's own ordinary result is consumed without a reviewer.
                        val_result = retained_reuse.restore() if isinstance(retained_reuse, OrdinaryCorrectionEvidence) else restore_ordinary_result(retained_reuse)
                        active_review_id = record_reused(
                            review_target,
                            policy_identity=review_policy_identity,
                            source_review_id=None,
                            native_verdict=val_result.result,
                            related_issue_membership=review_related_issue_membership,
                            attempt_id=attempt.attempt_id,
                            attempt_sequence=attempt.sequence,
                        )
                        bridge, projection_target = _accepted_state_inputs(repo_name, pr_data, head_sha)
                        base_projection = project_accepted_findings(bridge, projection_target, claimed_review_threads)
                        val_result.accepted_finding_projection = project_accepted_findings(bridge, projection_target, claimed_review_threads, accepted_finding_dispositions(val_result, claimed_review_threads, base_projection, head_sha)) if base_projection.records else base_projection
                    else:
                        with begin_executed_review(
                            review_target,
                            policy_identity=review_policy_identity,
                            related_issue_membership=review_related_issue_membership,
                            attempt_id=attempt.attempt_id,
                            attempt_sequence=attempt.sequence,
                        ) as active_review_id:
                            with contextlib.nullcontext(native_recovery_worktree) if native_recovery_worktree is not None else isolated_pr_head_worktree(repo_name, pr_number, head_sha) as validation_worktree:
                                actions.append(f"Validated PR #{pr_number} in isolated worktree pinned to SHA {head_sha[:8]}")
                                # The authoritative closure context is captured before the
                                # ordinary invocation and rides with that same invocation, so
                                # one review yields both ordinary validation and closure evidence.
                                try:
                                    closure_inputs = _two_tier_gate_inputs(github_client, repo_name, pr_data)
                                    if closure_inputs is not None:
                                        closure_gate = closure_inputs.gate
                                        ordinary_authority = _capture_ordinary_correction_authority(repo_name, pr_number, closure_inputs, attempt)
                                        closure_capture = _capture_ordinary_closure_input(repo_name, pr_number, closure_inputs, attempt, validation_worktree)
                                        closure_input = closure_capture.review_input
                                        if closure_input is not None:
                                            actions.append(f"Supplying {len(closure_input.findings)} outstanding strong finding(s) and the cumulative {closure_input.audited_head_sha[:8]}..{head_sha[:8]} diff to the ordinary validation of PR #{pr_number}")
                                except Exception as closure_exc:
                                    logger.warning(f"Closure context for PR #{pr_number} could not be captured: {closure_exc}")
                                    actions.append(f"Closure context for PR #{pr_number} could not be captured: {closure_exc}; outstanding strong findings remain blocking")
                                proposal_policy_identity = deferred_validation_policy_identity(config, thread_gate_enabled, repo_name=repo_name)
                                proposal_context_identity = _deferred_validation_context_identity(repo_name, pr_data, ordinary_opening_token, closure_inputs)
                                source_snapshot = native_recovery_snapshot or capture_review_workspace(validation_worktree, head_sha)
                                _require_pr_automation(github_client, repo_name, pr_number)
                                native_arguments: _NativeRecoveryArguments = {"native_recovery_continuation": native_continuation} if native_continuation is not None else {}
                                if config.review_after_ci_recovery and not _recovered_ci_ready(github_client, repo_name, pr_data, config):
                                    runtime.active_attempt_status = "DEFERRED"
                                    _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, "CI recovery evidence changed immediately before reviewer invocation")
                                    return actions
                                try:
                                    with bind_editable_review(source_snapshot), bind_pr_review_designation():
                                        val_result = run_adversarial_validation(
                                            repo_name,
                                            pr_data,
                                            config,
                                            github_client=github_client,
                                            claimed_review_threads_section=claimed_review_threads_section,
                                            claimed_review_threads=claimed_review_threads,
                                            execution_cwd=validation_worktree,
                                            defer_session_persistence=True,
                                            ci_status=github_checks,
                                            read_initial_ci_status=lambda: _check_github_actions_status(repo_name, pr_data, config, github_client),
                                            refresh_ci_status=lambda: _refresh_adversarial_ci_status(repo_name, pr_data, config, github_client),
                                            closure_input=closure_input,
                                            followup=ReviewerFollowup(attempt_repository, attempt.attempt_id),
                                            **native_arguments,
                                        )
                                        observed_validation_result = val_result
                                        assert_review_workspace_unchanged()
                                except ReviewChangesProduced as changes:
                                    ReviewerSessionRegistry().invalidate_transport_for_pr(repo_name, pr_number)
                                    receipt = verification_metadata_from_exception(changes)
                                    if receipt is None and observed_validation_result is not None:
                                        receipt = observed_validation_result.verification_execution
                                    original_blockers = changes.ordinary_blockers
                                    reason = changes.refusal_reason or "Source changes in the review workspace left no demonstrated blocker on the original PR head"
                                    if receipt is not None and receipt.error_stage == "source_after":
                                        reason = "The review workspace changed during verification, so the result cannot establish behavior on the original PR head"
                                    if original_blockers is not None and (changes.correction_basis is None or not _review_correction_requirements_current(github_client, repo_name, pr_number, changes.correction_basis.to_json())):
                                        original_blockers = None
                                        reason = "The reviewed head or Requirements changed before the findings could be accepted"
                                    val_result = original_blockers or AdversarialValidationResult(result="INCONCLUSIVE", summary=reason, diagnostic_category="review_workspace_changed", diagnostic_reason=reason)
                                    if receipt is not None:
                                        val_result.verification_execution = replace(receipt, verification_phase="evidence_verification")
                                    val_result.ci_review_evidence_history = getattr(changes, "ci_review_evidence_history", ()) or (observed_validation_result.ci_review_evidence_history if observed_validation_result is not None else ())
                                    observed_validation_result = val_result
                                fresh_ordinary_result = True
                except PRAutomationRefused as exc:
                    runtime.active_attempt_status = "BLOCKED" if exc.decision.blocked else "DEFERRED"
                    if active_review_id:
                        finish_executed_review(active_review_id, review_target, AdversarialValidationResult(result="INCONCLUSIVE", summary=exc.decision.reason, diagnostic_category="review_admission_refused"))
                    raise
                except Exception as e:
                    if resuming_deferred and deferred_result is not None:
                        _defer_validation_result(deferred_store, deferred_result, actions, processing_status, runtime, e)
                        return actions
                    exception_preview = redact_string(str(e))[:2000]
                    logger.error(f"Adversarial validation execution failed for PR #{pr_number} " f"({type(e).__name__}): {exception_preview}")
                    if processing_status is not None:
                        processing_status.error = str(e)
                        processing_status.outcome = PRProcessingOutcome.FAILED
                    receipt = verification_metadata_from_exception(e)
                    if receipt is None and observed_validation_result is not None:
                        receipt = observed_validation_result.verification_execution
                        if receipt is not None:
                            receipt = replace(receipt, verification_phase="evidence_verification" if isinstance(e, (WorkspaceHandoffError, ReviewChangesProduced)) else "controller")
                    val_result = AdversarialValidationResult(
                        result="ERROR",
                        summary="Adversarial validation failed after verification; observed process facts are retained" if receipt is not None else "Adversarial validation execution failed; see the structured interaction log for details",
                        diagnostic_category="verification_evidence_rejected" if receipt is not None and receipt.verification_phase == "evidence_verification" else "validation_execution_error",
                        diagnostic_reason=type(e).__name__,
                        verification_execution=receipt,
                        ci_review_evidence_history=getattr(e, "ci_review_evidence_history", ()) or (observed_validation_result.ci_review_evidence_history if observed_validation_result is not None else ()),
                    )

                val_result.attempt_id = attempt.attempt_id
                val_result.attempt_sequence = attempt.sequence
                if val_result.native_recovery_request is not None and not val_result.native_recovery_opening_token:
                    val_result.native_recovery_opening_token = ordinary_opening_token
                if active_review_id and retained_reuse is None and not resuming_deferred:
                    finish_executed_review(active_review_id, review_target, val_result)
                runtime.active_attempt_status = val_result.result.strip().upper() or "ERROR"
                checkpoint = val_result.reviewer_session_checkpoint
                if not resuming_deferred and retained_reuse is None and checkpoint is not None and checkpoint.evidence_validation_snapshot and val_result.review_input_context_identity:
                    try:
                        proposal = DeferredPRValidation.from_result(
                            repository=repo_name,
                            pr_number=pr_number,
                            head_sha=head_sha,
                            base_sha=str((pr_data.get("base") or {}).get("sha") or ""),
                            attempt_id=attempt.attempt_id,
                            attempt_sequence=attempt.sequence,
                            review_id=active_review_id or "",
                            policy_identity=proposal_policy_identity,
                            thread_snapshot=thread_snapshot,
                            validation_snapshot=checkpoint.evidence_validation_snapshot,
                            context_identity=proposal_context_identity,
                            input_snapshot=val_result.review_input_context_identity,
                            result=val_result,
                        )
                        if scoped_decision is not None:
                            proposal = replace(proposal, discussion_admission=_discussion_admission_identity(scoped_decision, proposal))
                        deferred_result = deferred_store.retain(proposal)
                    except DeferredPRValidationStateError as exc:
                        if native_continuation is not None:
                            runtime.active_attempt_status = "AWAITING_ACCEPTANCE"
                        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, str(exc))
                        return actions

                val_result.clarification_reply_fingerprint = provenance_fingerprint
                if val_result.result.strip().upper() == "ERROR":
                    actions.adversarial_validation_error = val_result.summary
                if provenance_fingerprint:
                    # The existing aggregated clarification thread remains
                    # authoritative until independently resolved.
                    val_result.publish_clarification_thread = False
                val_result.provenance_thread_comment_ids = {thread.thread_id: thread.root_comment_database_id for thread in claimed_review_threads if thread.is_change_provenance and thread.root_comment_database_id is not None}

                # Derive the effective decision from this attempt's parsed result and
                # the authoritative accepted-finding state. Bounded closure may run
                # here (it needs the ordinary session's coverage, not an effective
                # PASS) and is fenced against newer attempts at its own acceptance.
                raw_val_result = val_result
                if closure_input is None and closure_inputs is not None and _renew_stale_strong_round(github_client, repo_name, pr_number, closure_inputs, val_result, actions, processing_status):
                    return actions
                closure_outcome: Optional[OrdinaryClosureOutcome] = None
                if closure_input is not None and closure_gate is not None:
                    if val_result.closure_assessment is not None:
                        closure_outcome = _apply_ordinary_closure_evidence(
                            repo_name,
                            pr_data,
                            val_result,
                            closure_input,
                            closure_gate,
                            github_client,
                            AcceptanceFence(attempt_repository, pr_number, head_sha, attempt.sequence, lambda: github_client.get_pull_request_head_sha_strict(repo_name, pr_number)),
                        )
                        actions.append(f"Ordinary closure evidence for PR #{pr_number} from ordinary attempt {attempt.sequence}: {closure_outcome.reason}")
                    else:
                        actions.append(f"Ordinary closure evidence for PR #{pr_number} is unavailable: {val_result.closure_assessment_diagnostic or 'no assessment was returned'}; the outstanding strong findings remain blocking")
                effective_application: Optional[DecisionApplication] = None
                try:
                    effective_application = _derive_effective_application(
                        repo_name,
                        pr_data,
                        head_sha,
                        val_result,
                        claimed_review_threads,
                        github_client,
                        closure_outcome,
                        ordinary_authority,
                    )
                except Exception as e:
                    if deferred_result is not None:
                        _defer_validation_result(deferred_store, deferred_result, actions, processing_status, runtime, e)
                        return actions
                    logger.error(f"Effective review decision for PR #{pr_number} could not be derived: {e}")
                    val_result = replace(
                        val_result,
                        result="ERROR",
                        summary="The effective review decision could not be derived; no approval or repair was issued",
                        diagnostic_category="effective_decision_failure",
                        diagnostic_reason=type(e).__name__,
                        raw_model_result=val_result.result,
                    )
                    runtime.active_attempt_status = "ERROR"
                    actions.adversarial_validation_error = val_result.summary
                    if processing_status is not None:
                        processing_status.error = str(e)
                        processing_status.outcome = PRProcessingOutcome.FAILED

                # Retry the producing closure outside the publication lock.
                # Its authority check acquires the same attempt fence.
                pending_closure = False
                closure_wait_reason = "Accepted finding settlement remains pending"
                if isinstance(retained_reuse, ClosureEvidenceRecord):
                    closure_inputs = _two_tier_gate_inputs(github_client, repo_name, pr_data)
                    if closure_inputs is None:
                        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, "Retained Strong closure authority is unavailable")
                        return actions
                    if closure_inputs.gate.state.snapshot(pr_number).pending_effect == "CLOSURE_PUBLICATION":
                        published, publication_reason = _consume_pending_two_tier_publication(repo_name, pr_number, closure_inputs, _ClosureTargetObserver(github_client, repo_name, pr_number), github_client=github_client)
                        if not published:
                            closure_wait_reason += f": {publication_reason}"
                # A publication lookup can fail after durable acceptance. The
                # pending effect still holds approval even if the call failed.
                if (isinstance(retained_reuse, ClosureEvidenceRecord) or closure_outcome is not None) and closure_inputs is not None and closure_inputs.gate.state.snapshot(pr_number).pending_effect == "CLOSURE_PUBLICATION":
                    pending_closure = True
                    if closure_outcome is not None and not closure_outcome.accepted:
                        closure_wait_reason += f": {closure_outcome.reason}"

                # Keep closure effects, review publication, and any rollback in
                # one receipt ownership interval. Nested helper locks reenter;
                # startup recovery must not interleave while we publish.
                with attempt_repository.serialized_transition(), closure_receipt_lock(repo_name, pr_number):
                    if config.review_after_ci_recovery and not _recovered_ci_ready(github_client, repo_name, pr_data, config):
                        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, "CI recovery evidence changed before review publication")
                        return actions
                    attempt_is_superseded = attempt_repository.latest_sequence(pr_number, head_sha) > attempt.sequence
                    if attempt_is_superseded:
                        actions.append(f"Ignored late adversarial-validation attempt {attempt.attempt_id}: a newer attempt is already applicable")
                        _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.SUPERSEDED, {"attempt_id": attempt.attempt_id, "examined_head": head_sha, "phase": "pre-publication"})
                        # REQ-006: this review's own result stays historical
                        # evidence for its head; it is superseded, not erased.
                        record_effect(review_target, active_review_id, "superseded", {"phase": "pre-publication", "attempt_id": attempt.attempt_id})
                        return actions
                    if native_continuation is not None and native_recovery is not None:
                        try:
                            recovery_inputs_current = _native_recovery_inputs_current(github_client, native_recovery.identity, config)
                        except Exception as exc:
                            if deferred_result is not None:
                                _defer_validation_result(deferred_store, deferred_result, actions, processing_status, runtime, exc)
                            else:
                                _record_native_recovery_wait(native_recovery, actions, processing_status, f"Recovered review inputs could not be reconfirmed: {exc}")
                            return actions
                        if not recovery_inputs_current:
                            runtime.active_attempt_status = "SUPERSEDED"
                            if deferred_result is not None:
                                _discard_deferred_validation(deferred_store, deferred_result, "recovered native request inputs changed before acceptance")
                            _record_native_recovery_wait(native_recovery, actions, processing_status, "Recovered review inputs changed before acceptance")
                            return actions
                    if val_result.reviewer_session_checkpoint is not None:
                        try:
                            observed_head = github_client.get_pull_request_head_sha_strict(repo_name, pr_number)
                        except Exception as e:
                            if deferred_result is not None:
                                _defer_validation_result(deferred_store, deferred_result, actions, processing_status, runtime, e)
                                return actions
                            actions.append(f"Rejected adversarial-validation result for PR #{pr_number}: authoritative head could not be confirmed ({e})")
                            _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.FAILED, {"attempt_id": attempt.attempt_id, "examined_head": head_sha, "phase": "gap-state-acceptance", "reason": "head observation unavailable"})
                            # REQ-006: the authoritative head check itself
                            # failed, so acceptance/refusal could not be
                            # observed; record that failure as its own
                            # effect rather than leaving the retained
                            # review with no observation at all.
                            record_effect(review_target, active_review_id, "failed", {"phase": "gap-state-acceptance", "reason": "head observation unavailable"})
                            return actions
                        if observed_head != head_sha:
                            if deferred_result is not None:
                                _discard_deferred_validation(deferred_store, deferred_result, "current head changed before acceptance", observed_head=observed_head)
                            actions.append(f"Ignored adversarial-validation attempt {attempt.attempt_id}: current head changed before durable acceptance")
                            if deferred_result is None:
                                _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.SUPERSEDED, {"attempt_id": attempt.attempt_id, "examined_head": head_sha, "observed_head": observed_head, "phase": "gap-state-acceptance"})
                                record_effect(review_target, active_review_id, "superseded", {"phase": "gap-state-acceptance", "observed_head": observed_head})
                            return actions
                        checkpoint = val_result.reviewer_session_checkpoint
                        try:
                            snapshot_current = (
                                _deferred_validation_inputs_current(deferred_result, pr_data, config, github_client)
                                if deferred_result is not None
                                else not checkpoint.evidence_validation_snapshot or validation_snapshot_is_current(repo_name, pr_data, config, github_client, checkpoint.evidence_validation_snapshot)
                            )
                        except Exception as exc:
                            assert deferred_result is not None
                            _defer_validation_result(deferred_store, deferred_result, actions, processing_status, runtime, exc)
                            return actions
                        if not snapshot_current:
                            if deferred_result is not None:
                                _discard_deferred_validation(deferred_store, deferred_result, "validation inputs changed before acceptance")
                            actions.append(f"Ignored adversarial-validation attempt {attempt.attempt_id}: validation snapshot changed before durable acceptance")
                            if deferred_result is None:
                                _record_pr_stage(
                                    pr_number,
                                    "pr.adversarial-validation",
                                    f"pr#{pr_number} adversarial validation",
                                    Outcome.SUPERSEDED,
                                    {
                                        "attempt_id": attempt.attempt_id,
                                        "examined_head": head_sha,
                                        "phase": "gap-state-acceptance",
                                        "reason": "validation snapshot changed or could not be confirmed",
                                    },
                                )
                                record_effect(review_target, active_review_id, "superseded", {"phase": "gap-state-acceptance", "reason": "validation snapshot changed or could not be confirmed"})
                            return actions
                        try:
                            registry = val_result.reviewer_session_registry or ReviewerSessionRegistry()
                            registry.save(val_result.reviewer_session_checkpoint)
                        except Exception as e:
                            if deferred_result is not None:
                                _defer_validation_result(deferred_store, deferred_result, actions, processing_status, runtime, e)
                                return actions
                            logger.error(f"Failed to commit reviewer-gap state for PR #{pr_number}: {e}")
                            val_result.reviewer_session_checkpoint = None
                            val_result.result = "ERROR"
                            val_result.summary = "Reviewer-gap state could not be committed; independent closure effects were suppressed"
                            val_result.diagnostic_category = "reviewer_gap_persistence_failure"
                            val_result.diagnostic_reason = str(e)
                            val_result.thread_dispositions = []
                            runtime.active_attempt_status = "ERROR"
                            actions.record_disposition(ReviewDisposition.OPERATIONAL_FAILURE)
                            effective_application = None  # an unconfirmed checkpoint write must not be overwritten by the precomputed decision
                    if effective_application is not None:
                        try:
                            if deferred_owner is not None and (deferred_store.load(pr_number) != deferred_result or attempt_repository.get(attempt.attempt_id) != registered):
                                raise DecisionRetentionError("Deferred discussion proposal changed before acceptance")
                            _retain_effective_decision(repo_name, pr_data, head_sha, effective_application, closure_input=closure_input, ordinary_authority=ordinary_authority, expected=scoped_decision)
                        except DecisionRetentionError as exc:
                            actions.record_disposition(ReviewDisposition.OPERATIONAL_FAILURE)
                            actions.append(f"Effective review decision for PR #{pr_number} could not be retained: {exc}; no dependent review effect was emitted")
                            _record_pr_stage(
                                pr_number,
                                "pr.adversarial-validation",
                                f"pr#{pr_number} adversarial validation",
                                Outcome.FAILED,
                                {"attempt_id": attempt.attempt_id, "examined_head": head_sha, "phase": "decision-retention", "reason": str(exc), "review_disposition": ReviewDisposition.OPERATIONAL_FAILURE.value},
                            )
                            record_effect(review_target, active_review_id, "failed", {"phase": "decision-retention", "reason": str(exc)})
                            if processing_status is not None:
                                processing_status.error = str(exc)
                                processing_status.outcome = PRProcessingOutcome.FAILED
                            return actions
                        val_result = effective_application.result
                        # The first closure effect runs before its decision is retained.
                        # Record omissions on that producer, never on its predecessor.
                        if pending_closure and discussion_only:
                            omitted = discussion_only.difference(item.thread_id for item in val_result.thread_dispositions if item.status == "ADDRESSED" and item.evidence.strip() and item.discussion_evidence_digest)
                            if omitted:
                                _retain_pending_discussion_revalidation(repo_name, pr_number, sorted(omitted), producer=attempt)
                    # Keep the full observed scope for approval and provenance checks.
                    settlement_threads = tuple(thread for thread in claimed_review_threads if thread.thread_id not in discussion_only)
                    resolved_thread_ids: List[str] = []
                    # Independent thread-completion validation (REQ-001..REQ-010): this
                    # runs whenever the authoritative fresh validation produced
                    # dispositions, regardless of the PR-level verdict.
                    if settlement_threads:
                        try:
                            blocker_ledger = CanonicalPRBlockerLedger()
                            base_sha_for_closure = str((pr_data.get("base") or {}).get("sha") or "")
                            closure_report = resolve_addressed_review_threads(
                                github_client,
                                repo_name,
                                pr_number,
                                head_sha,
                                settlement_threads,
                                _dispositions_gated_on_accepted_lifecycle(val_result.thread_dispositions, settlement_threads, effective_application),
                                ledger=blocker_ledger,
                                base_sha=base_sha_for_closure,
                                review_attempt_id=runtime.active_attempt_id or "",
                                new_effect_authorizer=lambda: _pr_automation_new_effect_refusal(github_client, repo_name, pr_number),
                            )
                            resolved_thread_ids = list(closure_report)
                            unfinished_closure_outcomes = tuple(getattr(closure_report, "unfinished_outcomes", ()))
                            if resolved_thread_ids:
                                retained_discussion = EffectiveDecisionStore(repo_name).load(pr_number)
                                if retained_discussion is not None and set(retained_discussion.discussion_revalidation_thread_ids).intersection(resolved_thread_ids):
                                    remaining_revalidation_ids = sorted(set(retained_discussion.discussion_revalidation_thread_ids).difference(resolved_thread_ids))
                                    EffectiveDecisionStore(repo_name).update(
                                        pr_number,
                                        discussion_revalidation_thread_ids=remaining_revalidation_ids,
                                        discussion_revalidation_preserves_authority=bool(remaining_revalidation_ids) and retained_discussion.discussion_revalidation_preserves_authority,
                                    )
                                actions.append(f"Resolved {len(resolved_thread_ids)} claimed review thread(s) for PR #{pr_number} after independent validation")
                            if unfinished_closure_outcomes:
                                if any(outcome.phase == "discussion-freshness" for outcome in unfinished_closure_outcomes):
                                    # The retained ordinary payload produced the stale disposition.
                                    # Remove its reuse authority so the next admitted lifecycle invokes
                                    # independent validation with the freshly collected discussion.
                                    _invalidate_retained_discussion_authority(repo_name, pr_number, tuple(outcome.thread_id for outcome in unfinished_closure_outcomes if outcome.phase == "discussion-freshness"))
                                details = "; ".join(f"{outcome.thread_id} [{outcome.phase}]: {outcome.reason}" for outcome in unfinished_closure_outcomes)
                                actions.append(f"Review-thread closure incomplete for PR #{pr_number}: " f"{len(resolved_thread_ids)} confirmed, {len(unfinished_closure_outcomes)} unfinished; {details}")
                                _record_pr_stage(
                                    pr_number,
                                    "pr.review-thread-closure",
                                    f"pr#{pr_number} review-thread closure",
                                    Outcome.BLOCKED,
                                    {
                                        "confirmed_count": len(resolved_thread_ids),
                                        "unfinished_count": len(unfinished_closure_outcomes),
                                        "unfinished": [
                                            {
                                                "thread_id": outcome.thread_id,
                                                "phase": outcome.phase,
                                                "reason": outcome.reason,
                                                "decision": outcome.decision,
                                                "acceptance_state": outcome.acceptance_state,
                                                "effect_state": outcome.effect_state,
                                            }
                                            for outcome in unfinished_closure_outcomes
                                        ],
                                    },
                                )
                        except StaleReviewThreadResolutionError as e:
                            # A thread is durably resolved against a stale head and
                            # could not be rolled back: GitHub's authoritative
                            # unresolved-thread gate can no longer be trusted for
                            # this PR, so merge must not proceed this run even if
                            # every other gate would otherwise allow it.
                            logger.error(f"Stale review-thread resolution could not be rolled back for PR #{pr_number}: {e}")
                            actions.append(f"Skipping merge for PR #{pr_number}: review thread {e.thread_id} was resolved against a stale head and could not be reverted")
                            return actions
                        except Exception as e:
                            logger.error(f"Failed to process claimed review thread dispositions for PR #{pr_number}: {e}")
                            reason = f"Review-thread closure processing failed before completion: {e}"
                            actions.append(f"Skipping merge for PR #{pr_number}: {reason}")
                            _record_pr_stage(
                                pr_number,
                                "pr.review-thread-closure",
                                f"pr#{pr_number} review-thread closure",
                                Outcome.FAILED,
                                {
                                    "confirmed_count": len(resolved_thread_ids),
                                    "unfinished_count": len(settlement_threads),
                                    "unfinished": [
                                        {
                                            "thread_id": thread.thread_id,
                                            "phase": "closure-processing",
                                            "reason": str(e),
                                        }
                                        for thread in settlement_threads
                                    ],
                                },
                            )
                            if processing_status is not None:
                                processing_status.error = reason
                                processing_status.outcome = PRProcessingOutcome.FAILED
                            return actions

                    _enforce_unresolved_provenance_gate(val_result, claimed_review_threads, resolved_thread_ids)

                    settlement_only = bool(unfinished_closure_outcomes) and all(outcome.acceptance_state == "CONFIRMED" for outcome in unfinished_closure_outcomes)
                    # A fresh semantic assessment and the new retained ordinary
                    # carrier both own settlement deferral.  Legacy accepted
                    # closure records keep their established publication and
                    # binding-recovery lifecycle.
                    correction_remains = bool(unfinished_closure_outcomes) and all(outcome.decision == "STILL_VALID" and not outcome.reason.startswith("Partial correction:") for outcome in unfinished_closure_outcomes)
                    retained_semantic_assessment = isinstance(retained_reuse, OrdinaryCorrectionEvidence) or (retained_reuse is None and (settlement_only or correction_remains))
                    if retained_semantic_assessment and unfinished_closure_outcomes and not settlement_only and val_result.is_pass:
                        # STILL_VALID is a completed semantic determination that
                        # the correction remains required.  Publish that
                        # correction-required result as a COMMENT so its durable
                        # discussion binding can be revalidated when the thread
                        # changes.  Missing, mismatched, or otherwise rejected
                        # dispositions are not completed assessments and must not
                        # publish any result from the PR-level PASS.
                        if correction_remains:
                            # Keep the retained semantic assessment immutable;
                            # this derived result controls only the publication
                            # event and the current run's merge disposition.
                            val_result = replace(val_result)
                            val_result.result = "NEEDS_FIX"
                            val_result.summary = f"{val_result.summary.rstrip()} Review-thread correction remains required after independent reassessment.".strip()
                            val_result.diagnostic_category = "review_thread_correction_still_valid"
                            val_result.diagnostic_reason = f"Correction remains required for thread(s): {', '.join(outcome.thread_id for outcome in unfinished_closure_outcomes)}"
                        else:
                            if processing_status is not None:
                                processing_status.error = f"Review-thread closure remains unfinished for {len(unfinished_closure_outcomes)} thread(s): {', '.join(outcome.thread_id for outcome in unfinished_closure_outcomes)}"
                                processing_status.outcome = PRProcessingOutcome.FAILED
                            return actions
                    if retained_semantic_assessment and settlement_only and val_result.is_pass:
                        reason = f"Review-thread closure remains unfinished for {len(unfinished_closure_outcomes)} " f"thread(s): {', '.join(outcome.thread_id for outcome in unfinished_closure_outcomes)}"
                        actions.record_disposition(ReviewDisposition.THREAD_RESOLUTION_PENDING)
                        actions.append(f"VALIDATED — THREAD RESOLUTION PENDING for PR #{pr_number}: {reason}")
                        _record_pr_stage(
                            pr_number,
                            "pr.adversarial-validation",
                            f"pr#{pr_number} adversarial validation",
                            Outcome.DEFERRED,
                            {
                                "attempt_id": attempt.attempt_id,
                                "examined_head": head_sha,
                                "phase": "thread-settlement",
                                "reason": reason,
                                "review_disposition": ReviewDisposition.THREAD_RESOLUTION_PENDING.value,
                            },
                        )
                        if processing_status is not None:
                            processing_status.error = None
                            processing_status.outcome = PRProcessingOutcome.DEFERRED
                        # The retained ordinary payload is the durable semantic
                        # assessment.  Publication and mark_published happen only
                        # after a later authoritative read confirms settlement.
                        return actions

                    if retained_reuse is None and unfinished_closure_outcomes and val_result.is_pass:
                        # A fresh PR-level PASS cannot be published when any
                        # required per-thread disposition is missing, rejected,
                        # or otherwise cannot be matched to the current PR.
                        # Publication is irreversible; the merge-only guard
                        # below is therefore too late for this case.  A spent
                        # recovery key authorizes one bounded reassessment, not
                        # publication of an assessment that still omitted or
                        # rejected required thread settlement.  Withholding the
                        # result preserves that recovery bookkeeping and its
                        # prior bindings for the next authoritative readback.
                        reason = f"Review-thread closure remains unfinished for {len(unfinished_closure_outcomes)} " f"thread(s): {', '.join(outcome.thread_id for outcome in unfinished_closure_outcomes)}"
                        reported_thread_ids = {item.thread_id for item in val_result.thread_dispositions}
                        missing_thread_ids = tuple(outcome.thread_id for outcome in unfinished_closure_outcomes if outcome.thread_id and outcome.thread_id not in reported_thread_ids)
                        if missing_thread_ids:
                            # An omission withholds this publication, but does
                            # not prove that the producing discussion binding is
                            # stale.  Preserve it while retaining the inputs for
                            # the existing one-shot reconciliation admission.
                            _retain_pending_discussion_revalidation(repo_name, pr_number, missing_thread_ids, producer=attempt)
                        if processing_status is not None:
                            processing_status.error = reason
                            processing_status.outcome = PRProcessingOutcome.FAILED
                        actions.append(f"Withholding final PASS publication for PR #{pr_number}: {reason}")
                        return actions

                    if pending_closure and val_result.is_pass:
                        _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, closure_wait_reason)
                        return actions

                    recovery_for_publication: Optional[NativeRecoveryRecord] = None
                    if val_result.native_recovery_request is not None and val_result.native_recovery_opening_token and val_result.result.strip().upper() == "INCONCLUSIVE" and val_result.reviewer_session_checkpoint is not None:
                        recovery_identity = NativeRecoveryIdentity(val_result.native_recovery_request, val_result.native_recovery_opening_token, attempt.attempt_id, attempt.sequence)
                        try:
                            if not _native_recovery_inputs_current(github_client, recovery_identity, config):
                                if deferred_result is not None:
                                    _discard_deferred_validation(deferred_store, deferred_result, "native setup refusal inputs changed before publication")
                                return actions
                            recovery_for_publication = attempt_repository.stage_native_recovery(recovery_identity, transition_locked=True)
                        except Exception as exc:
                            if deferred_result is not None:
                                _defer_validation_result(deferred_store, deferred_result, actions, processing_status, runtime, exc, phase="native-environment-recovery-retention", unavailable_reason="native_environment_recovery_retention_pending")
                            else:
                                _record_review_wait(repo_name, pr_number, head_sha, actions, processing_status, f"Native recovery could not be retained: {exc}")
                            return actions

                    if not record_managed_review(val_result, resuming_deferred=resuming_deferred):
                        return actions
                    publication = _publish_effective_review(repo_name, pr_number, head_sha, val_result, _approval_authority_for(repo_name, pr_data, head_sha, effective_application, raw_val_result, claimed_review_threads, attempt_repository, attempt.sequence), github_client=github_client)
                    if publication.policy_refusal is True:
                        # Nothing was transmitted (not a transport failure and not an
                        # ambiguously sent request): re-read and re-derive once while
                        # this participant still owns the applicable attempt.
                        actions.append(f"Approval for PR #{pr_number} was refused before transmission: {publication.reason}")
                        rederived = _rederive_after_refusal(github_client, repo_name, pr_data, head_sha, raw_val_result, claimed_review_threads, effective_application, attempt_repository, attempt.sequence, config) if effective_application is not None else None
                        if rederived is None:
                            actions.append(f"Ignored adversarial-validation attempt {attempt.attempt_id}: it no longer holds current application authority; outstanding work stays with the current attempt")
                            _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.SUPERSEDED, {"attempt_id": attempt.attempt_id, "examined_head": head_sha, "phase": "approval-refusal", "reason": publication.reason})
                            record_effect(review_target, active_review_id, "superseded", {"phase": "approval-refusal", "reason": publication.reason})
                            return actions
                        replacement, claimed_review_threads = rederived
                        try:
                            _retain_effective_decision(repo_name, pr_data, head_sha, replacement, closure_input=closure_input, ordinary_authority=ordinary_authority)
                        except DecisionRetentionError as exc:
                            actions.append(f"Replacement review decision for PR #{pr_number} could not be retained: {exc}; no dependent review effect was emitted")
                            record_effect(review_target, active_review_id, "failed", {"phase": "decision-retention", "reason": str(exc)})
                            if processing_status is not None:
                                processing_status.error = str(exc)
                                processing_status.outcome = PRProcessingOutcome.FAILED
                            return actions
                        effective_application = replacement
                        val_result = replacement.result
                        if not record_managed_review(val_result):
                            return actions
                        publication = _publish_effective_review(repo_name, pr_number, head_sha, val_result, _approval_authority_for(repo_name, pr_data, head_sha, effective_application, raw_val_result, claimed_review_threads, attempt_repository, attempt.sequence), github_client=github_client)
                        if publication.policy_refusal is True:
                            actions.append(f"Approval for PR #{pr_number} was refused again before transmission: {publication.reason}; the outstanding work is retained for the next processing run")
                            _record_pr_stage(
                                pr_number,
                                "pr.adversarial-validation",
                                f"pr#{pr_number} adversarial validation",
                                Outcome.DEFERRED,
                                {"attempt_id": attempt.attempt_id, "examined_head": head_sha, "phase": "approval-refusal", "reason": publication.reason, "review_disposition": ReviewDisposition.RECONCILIATION_WAIT.value},
                            )
                            record_effect(review_target, active_review_id, "pending", {"phase": "approval-refusal", "reason": publication.reason})
                            if processing_status is not None:
                                processing_status.error = None
                                processing_status.outcome = PRProcessingOutcome.DEFERRED
                            return actions
                    if not publication.success:
                        # REQ-006: publication returning unsuccessful covers both a
                        # genuine failure and an accepted write whose response was
                        # lost; record it as pending until reconciliation (below)
                        # observes the actual durable outcome, rather than
                        # asserting a confirmed publication that may not exist.
                        record_effect(review_target, active_review_id, "pending", {"phase": "publication", "reason": publication.reason, "definitely_not_sent": publication.definitely_not_sent is True})
                        publication_confirmed, reconciliation_error = _reconcile_failed_adversarial_publication(
                            github_client,
                            repo_name,
                            pr_number,
                            head_sha,
                            val_result,
                        )
                        if publication_confirmed:
                            root_recovery = recover_pending_adversarial_publications(repo_name, pr_number)
                            if root_recovery.success:
                                published_status = _parse_adversarial_validation_status(format_adversarial_validation_comment(val_result, head_sha))
                                actions.append(f"Reconciled adversarial review publication for PR #{pr_number}: the expected verdict and root associations were durable")
                                record_effect(review_target, active_review_id, "confirmed", {"phase": "reconciliation"})
                            else:
                                publication_confirmed = False
                                reconciliation_error = root_recovery.reason or "review-root association remains incomplete"
                        elif resolved_thread_ids:
                            reopened_thread_ids = reopen_review_threads_after_publication_failure(
                                github_client,
                                repo_name,
                                pr_number,
                                claimed_review_threads,
                                resolved_thread_ids,
                            )
                            if reopened_thread_ids:
                                actions.append(f"Reopened {len(reopened_thread_ids)} review thread(s) after adversarial review publication failed")
                            if len(reopened_thread_ids) != len(resolved_thread_ids):
                                actions.append("Some review-thread publication rollbacks remain pending and will be retried before later merge processing")
                        if not publication_confirmed:
                            reconciliation_suffix = f"; reconciliation failed: {reconciliation_error}" if reconciliation_error else ""
                            actions.append(f"Adversarial review publication blocked PR #{pr_number}: {publication.reason}{reconciliation_suffix}")
                            logger.warning(f"Adversarial review publication blocked PR #{pr_number}: {publication.reason}{reconciliation_suffix}")
                            _record_pr_stage(
                                pr_number,
                                "pr.adversarial-validation",
                                f"pr#{pr_number} adversarial validation",
                                Outcome.FAILED,
                                {"attempt_id": attempt.attempt_id, "examined_head": head_sha, "reason": publication.reason, "phase": "publication", "definitely_not_sent": publication.definitely_not_sent is True, **verification_trace_facts(val_result)},
                            )
                            # An ordinary publication failure must not erase the
                            # already-retained semantic review report (REQ-006).
                            record_effect(
                                review_target,
                                active_review_id,
                                "unknown" if reconciliation_error else "failed",
                                {"phase": "reconciliation", "reason": publication.reason, "reconciliation_error": reconciliation_error, "definitely_not_sent": publication.definitely_not_sent is True},
                            )
                            return actions
                    else:
                        if val_result.result.strip().upper() == "ERROR":
                            actions.append(f"Published {publication.event} adversarial validation error diagnostic for PR #{pr_number} at SHA {head_sha[:8]}")
                        else:
                            actions.append(f"Published {publication.event} adversarial review for PR #{pr_number} at SHA {head_sha[:8]}")
                        record_effect(review_target, active_review_id, "confirmed", {"phase": "publication", "event": publication.event})

                    if recovery_for_publication is not None and recovery_for_publication.phase != "invalidated":
                        try:
                            native_recovery = _confirm_native_recovery(github_client, attempt_repository, recovery_for_publication, config, transition_locked=True)
                        except Exception as exc:
                            if deferred_result is not None:
                                _defer_validation_result(deferred_store, deferred_result, actions, processing_status, runtime, exc, phase="publication-reconciliation", unavailable_reason="publisher_publication_pending")
                            else:
                                _record_native_recovery_wait(recovery_for_publication, actions, processing_status, f"Native publication confirmation is unavailable: {exc}", retry_at=time.time() + 60.0)
                            return actions
                    settled_gap = effective_application is not None and val_result.is_pass and runtime.active_attempt_status == "NEEDS_TESTS"
                    if settled_gap or (native_recovery is not None and native_recovery.successor_attempt_id == attempt.attempt_id):
                        # Accepted regression gaps can be the only raw NEEDS_TESTS
                        # obligation. Finish the attempt with the confirmed verdict.
                        runtime.active_attempt_status = val_result.result.strip().upper() or "ERROR"
                    attempt_repository.mark_published(attempt.attempt_id)
                    if deferred_result is not None:
                        deferred_store.remove(deferred_result.attempt_id)
                    if effective_application is not None:
                        try:
                            EffectiveDecisionStore(repo_name).update(pr_number, publication=PUBLICATION_CONFIRMED)
                        except DecisionRetentionError as exc:
                            actions.append(f"Publication of the effective decision for PR #{pr_number} could not be recorded: {exc}; the corrective handoff was not started")
                            if processing_status is not None:
                                processing_status.error = str(exc)
                                processing_status.outcome = PRProcessingOutcome.FAILED
                            return actions
                    if attempt_repository.latest_published_sequence(pr_number, head_sha) > attempt.sequence:
                        actions.append(f"Ignored late adversarial-validation attempt {attempt.attempt_id}: a newer attempt is already applicable")
                        _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.SUPERSEDED, {"attempt_id": attempt.attempt_id, "examined_head": head_sha, "phase": "post-publication"})
                        record_effect(review_target, active_review_id, "superseded", {"phase": "post-publication"})
                        return actions
                    if publication.success and not unfinished_closure_outcomes and retained_reuse is None and not resuming_deferred and (observed_validation_result is None or observed_validation_result is raw_val_result):
                        runtime.closure_review = _published_closure_review(ordinary_authority, closure_inputs, raw_val_result, effective_application, publication.event)
            if config.review_after_ci_recovery:
                actions.append(f"CI recovery review evaluated for PR #{pr_number}; merge and corrective handoff prohibited")
                _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.COMPLETED, {"effect": "ci-recovered-review", "examined_head": head_sha, "review_status": val_result.result, "repair_requested": False, "merge_allowed": False})
                if processing_status is not None:
                    processing_status.outcome = PRProcessingOutcome.DEFERRED
                return actions
            if unfinished_closure_outcomes and val_result.is_pass:
                reason = f"Review-thread closure remains unfinished for {len(unfinished_closure_outcomes)} " f"thread(s): {', '.join(outcome.thread_id for outcome in unfinished_closure_outcomes)}"
                if processing_status is not None:
                    processing_status.error = reason
                    processing_status.outcome = PRProcessingOutcome.FAILED
                actions.append(f"Skipping merge for PR #{pr_number}: {reason}")
                return actions
            if published_status == "PASS":
                pass
            elif val_result.needs_fix:
                actions.append(f"Adversarial validation failed for PR #{pr_number}: {len(val_result.findings)} specification violation(s) found")
                logger.warning(f"PR #{pr_number} failed adversarial validation: {val_result.summary}")
                _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.BLOCKED, {"examined_head": head_sha, "findings": len(val_result.findings), "reason": "needs_fix", **verification_trace_facts(val_result)})
                if not new_work_allowed():
                    actions.append(f"Deferred adversarial correction feedback for PR #{pr_number}: graceful shutdown is draining")
                    _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.DEFERRED, {"effect": "adversarial-fix-feedback", "reason": "graceful shutdown is draining"})
                    return actions
                feedback_actions, handoff_facts = _dispatch_effective_correction(
                    github_client,
                    repo_name,
                    pr_data,
                    head_sha,
                    format_adversarial_validation_comment(val_result, head_sha),
                    val_result,
                    effective_application,
                    config,
                    [format_adversarial_finding_comment(finding) for finding in val_result.findings] + [format_test_oracle_gap_comment(gap) for gap in val_result.open_test_oracle_gaps],
                )
                actions.extend(feedback_actions)
                actions.record_disposition(handoff_facts["review_disposition"])
                if (getattr(feedback_actions, "quota_deferred", False) or getattr(feedback_actions, "deferred", False)) and processing_status is not None:
                    processing_status.error = None
                    processing_status.outcome = PRProcessingOutcome.DEFERRED
                _record_pr_stage(
                    pr_number,
                    "pr.repair-delegation",
                    f"pr#{pr_number} repair delegation",
                    _adversarial_repair_outcome(feedback_actions, processing_status),
                    {"effect": "adversarial-fix-feedback", "examined_head": head_sha, "route_disposition": getattr(feedback_actions, "route_disposition", "CLOUD"), "local_phase": getattr(feedback_actions, "local_phase", ""), **handoff_facts},
                )
                if getattr(feedback_actions, "route_disposition", "CLOUD") == "CLOUD":
                    actions.append(f"Awaiting PR author or originating cloud-provider changes for PR #{pr_number}; no local automatic adversarial fix was attempted")
                return actions

            elif val_result.needs_tests:
                actions.append(f"Adversarial validation requested focused regression protection for PR #{pr_number}: {len(val_result.open_test_oracle_gaps)} material test-oracle gap(s)")
                logger.warning(f"PR #{pr_number} has material test-oracle gaps: {val_result.summary}")
                _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.BLOCKED, {"examined_head": head_sha, "test_oracle_gaps": len(val_result.open_test_oracle_gaps), "reason": "needs_tests", **verification_trace_facts(val_result)})
                if not new_work_allowed():
                    actions.append(f"Deferred adversarial test feedback for PR #{pr_number}: graceful shutdown is draining")
                    _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.DEFERRED, {"effect": "adversarial-test-feedback", "reason": "graceful shutdown is draining"})
                    return actions
                feedback_actions, handoff_facts = _dispatch_effective_correction(
                    github_client,
                    repo_name,
                    pr_data,
                    head_sha,
                    format_adversarial_validation_comment(val_result, head_sha),
                    val_result,
                    effective_application,
                    config,
                    [format_test_oracle_gap_comment(gap) for gap in val_result.open_test_oracle_gaps],
                )
                actions.extend(feedback_actions)
                actions.record_disposition(handoff_facts["review_disposition"])
                if (getattr(feedback_actions, "quota_deferred", False) or getattr(feedback_actions, "deferred", False)) and processing_status is not None:
                    processing_status.error = None
                    processing_status.outcome = PRProcessingOutcome.DEFERRED
                _record_pr_stage(
                    pr_number,
                    "pr.repair-delegation",
                    f"pr#{pr_number} repair delegation",
                    _adversarial_repair_outcome(feedback_actions, processing_status),
                    {"effect": "adversarial-test-feedback", "examined_head": head_sha, "route_disposition": getattr(feedback_actions, "route_disposition", "CLOUD"), "local_phase": getattr(feedback_actions, "local_phase", ""), **handoff_facts},
                )
                actions.append(f"Awaiting focused regression tests for PR #{pr_number}; production-code changes were not requested by test-oracle gaps")
                return actions

            elif not val_result.is_pass:
                if native_recovery is not None and native_recovery.phase == "pending" and native_recovery.identity.attempt_id == val_result.attempt_id:
                    _record_native_recovery_wait(native_recovery, actions, processing_status, "A confirmed native interruption retains one delayed environment recheck", retry_at=native_recovery.retry_not_before, effect="native-environment-recheck-scheduled", verification_result=val_result)
                    return actions
                # Non-pass result (BLOCKED, INCONCLUSIVE, ERROR, EXHAUSTED) - fail-closed: do not merge!
                # EXHAUSTED is never an actionable corrective verdict (REQ-010);
                # its retry-not-before marker (already durably published above)
                # is what makes it self-recovering, not this stage's outcome.
                is_error = val_result.result.strip().upper() == "ERROR"
                is_exhausted = val_result.is_exhausted
                ci_evidence_wait = val_result.diagnostic_category in {"reviewer_ci_evidence_pending", "reviewer_ci_evidence_environment_block"}
                if is_error:
                    actions.append(f"ERROR: Adversarial validation failed for PR #{pr_number}: {val_result.summary}")
                elif is_exhausted:
                    actions.append(f"Adversarial validation deferred for PR #{pr_number}: {val_result.summary}")
                else:
                    actions.append(f"Adversarial validation blocked PR #{pr_number}: {val_result.summary}")
                logger.warning(f"Adversarial validation blocked PR #{pr_number}: {val_result.summary}")
                _record_pr_stage(
                    pr_number,
                    "pr.adversarial-validation",
                    f"pr#{pr_number} adversarial validation",
                    Outcome.FAILED if is_error else Outcome.DEFERRED if is_exhausted or ci_evidence_wait else Outcome.BLOCKED,
                    {
                        "examined_head": head_sha,
                        "result": val_result.result,
                        "summary": val_result.summary,
                        "diagnostic_category": val_result.diagnostic_category,
                        "diagnostic_reason": val_result.diagnostic_reason,
                        **({"effect": "reviewer-ci-evidence", "evidence_only": True} if ci_evidence_wait else {}),
                        "review_disposition": (
                            ReviewDisposition.RECONCILIATION_WAIT if ci_evidence_wait or (effective_application is not None and effective_application.decision.next_action in {EffectiveNextAction.RECONCILIATION, EffectiveNextAction.CLOSURE_ACCEPTANCE}) else ReviewDisposition.OPERATIONAL_FAILURE
                        ).value,
                        **({"retry_not_before_epoch": val_result.retry_not_before_epoch} if is_exhausted else {}),
                        **verification_trace_facts(val_result),
                    },
                )
                return actions
            elif not val_result.allows_auto_merge:
                actions.append(f"Automatic merge disabled for PR #{pr_number}: {len(val_result.specification_gaps)} unresolved specification gap(s) require human policy review")
                _record_pr_stage(
                    pr_number,
                    "pr.adversarial-validation",
                    f"pr#{pr_number} adversarial validation",
                    Outcome.BLOCKED,
                    {"examined_head": head_sha, "reason": "unresolved specification gaps require human policy review", "specification_gaps": len(val_result.specification_gaps), **verification_trace_facts(val_result)},
                )
                return actions
            else:
                actions.append(f"Adversarial validation passed for PR #{pr_number}: {val_result.summary}")
                _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} adversarial validation", Outcome.COMPLETED, {"examined_head": head_sha, "result": val_result.result, "review_disposition": ReviewDisposition.REVIEW_VERIFIED.value, **verification_trace_facts(val_result)})
                actions.disposition = ReviewDisposition.REVIEW_VERIFIED

            # Both native publication and verified same-head reuse converge here.
            ordinary_review_verified = True

    if config.development_pr_admission is not None and not ordinary_review_verified:
        _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, "Development auto-merge requires a verified ordinary review of the admitted head")
        return actions

    # An ordinary PASS is convergence, not merge authority, when the
    # optional strong tier applies. Persist it before entering the final
    # boundary so every caller (--only/--force, daemon, local/cloud, and
    # cached ordinary results) observes the same durable pending phase.
    if adversarial_validation_enabled and adversarial_validation_applicable:
        try:
            two_tier_inputs = _two_tier_gate_inputs(github_client, repo_name, pr_data)
        except Exception as exc:
            actions.append(f"Skipping merge for PR #{pr_number}: strong-audit identity could not be resolved: {exc}")
            _record_pr_stage(
                pr_number,
                "pr.strong-audit-gate",
                f"pr#{pr_number} strong-audit gate",
                Outcome.DEFERRED,
                {"reason": str(exc), "phase": "identity-resolution"},
            )
            return actions
        if two_tier_inputs is not None:

            def current_strong_target() -> Tuple[TwoTierGateInputs, str]:
                metadata = _strict_pull_request_target(github_client, repo_name, pr_number)
                refreshed = _two_tier_gate_inputs(github_client, repo_name, metadata)
                if refreshed is None:
                    raise RuntimeError("the strong tier is no longer configured")
                return refreshed, _pr_open_incarnation_token(github_client, repo_name, pr_number, metadata)

            preliminary_snapshot = two_tier_inputs.gate.state.snapshot(pr_number)
            preliminary_completion = two_tier_inputs.gate.reusable_completion(
                pr_number,
                current_head_sha=two_tier_inputs.head_sha,
                current_base_sha=two_tier_inputs.base_sha,
                current_contract=two_tier_inputs.contract,
                current_policy=two_tier_inputs.policy,
            )
            needs_strong_admission = preliminary_completion is None and not preliminary_snapshot.pending_effect and not (preliminary_snapshot.phase == PHASE_ORDINARY_CLOSURE and preliminary_snapshot.open_findings)
            initial_lifecycle_token = ordinary_opening_token
            unaccepted_strong_work = preliminary_snapshot.phase == PHASE_STRONG_PENDING and preliminary_snapshot.accepted_strong_round is None and not preliminary_snapshot.pending_effect
            if needs_strong_admission and unaccepted_strong_work and not fresh_ordinary_result and not ordinary_opening_error and initial_lifecycle_token and (not preliminary_snapshot.ordinary_pass_opening_token or preliminary_snapshot.ordinary_pass_opening_token != initial_lifecycle_token):
                reason = "the retained ordinary PASS does not apply to the current PR opening"
                actions.append(f"Skipping merge for PR #{pr_number}: {reason}")
                actions.quota_deferred = True
                actions.retry_not_before = time.time() + 60.0
                if processing_status is not None:
                    processing_status.outcome = PRProcessingOutcome.DEFERRED
                    processing_status.retry_not_before = actions.retry_not_before
                _record_pr_stage(
                    pr_number,
                    "pr.strong-audit-gate",
                    f"pr#{pr_number} strong-audit gate",
                    Outcome.DEFERRED,
                    {
                        "reason": reason,
                        "phase": "ordinary-opening-applicability",
                        "retry_not_before": actions.retry_not_before,
                    },
                )
                return actions
            if needs_strong_admission:
                try:
                    if ordinary_opening_error:
                        raise RuntimeError(ordinary_opening_error)
                    if not initial_lifecycle_token:
                        raise RuntimeError("the ordinary result has no verified PR opening identity")
                    opening_inputs, current_lifecycle_token = current_strong_target()
                    if current_lifecycle_token != initial_lifecycle_token:
                        raise RuntimeError("the PR open incarnation changed after ordinary authority was captured")
                except Exception as exc:
                    # A competing controller may have completed this exact target
                    # after the preliminary read. Reobserve durable authority before
                    # treating missing opening evidence as an admission failure.
                    preliminary_completion = two_tier_inputs.gate.reusable_completion(
                        pr_number,
                        current_head_sha=two_tier_inputs.head_sha,
                        current_base_sha=two_tier_inputs.base_sha,
                        current_contract=two_tier_inputs.contract,
                        current_policy=two_tier_inputs.policy,
                    )
                    if preliminary_completion is None:
                        reason = f"strong-audit opening could not be confirmed: {exc}"
                        actions.append(f"Skipping merge for PR #{pr_number}: {reason}")
                        # Opening evidence is an availability prerequisite, not
                        # completion of the pending audit.  In particular, a due
                        # durable invalidation must retain a bounded successor when
                        # the timeline transport fails transiently; otherwise the
                        # worker acknowledges its only wake and the saved cycle is
                        # never reconsidered.  Use the existing non-quota retry
                        # bound without changing or consuming the selected wait.
                        actions.quota_deferred = True
                        now = time.time()
                        retained_deadline = preliminary_snapshot.retry_not_before
                        # An applicable selected wait already has authoritative
                        # scheduling evidence.  A transient opening lookup must
                        # not postpone that earlier wake; use the 60-second
                        # non-quota fallback only after it is due or absent.
                        deadline_applies = bool(preliminary_snapshot.wait_policy_identity) and preliminary_snapshot.wait_policy_identity == two_tier_inputs.policy.identity
                        actions.retry_not_before = retained_deadline if deadline_applies and retained_deadline > now else now + 60.0
                        if processing_status is not None:
                            processing_status.outcome = PRProcessingOutcome.DEFERRED
                            processing_status.retry_not_before = actions.retry_not_before
                        _record_pr_stage(
                            pr_number,
                            "pr.strong-audit-gate",
                            f"pr#{pr_number} strong-audit gate",
                            Outcome.DEFERRED,
                            {
                                "reason": reason,
                                "phase": "opening-resolution",
                                "retry_not_before": actions.retry_not_before,
                            },
                        )
                        return actions
                    opening_inputs = two_tier_inputs
                if (
                    opening_inputs.head_sha,
                    opening_inputs.base_sha,
                    opening_inputs.contract.identity,
                    opening_inputs.policy.identity,
                ) != (
                    two_tier_inputs.head_sha,
                    two_tier_inputs.base_sha,
                    two_tier_inputs.contract.identity,
                    two_tier_inputs.policy.identity,
                ):
                    actions.append(f"Skipping merge for PR #{pr_number}: strong-audit target changed before ordinary convergence")
                    return actions
            two_tier_inputs.gate.ordinary_pass(
                pr_number,
                two_tier_inputs.head_sha,
                two_tier_inputs.base_sha,
                two_tier_inputs.contract,
                opening_token=initial_lifecycle_token,
            )
            closure_resumption = _resume_retained_closure(repo_name, pr_number, two_tier_inputs.head_sha, two_tier_inputs, github_client)
            pending_snapshot = two_tier_inputs.gate.state.snapshot(pr_number)
            # A saved approval starts no attempt. Carry its start-order boundary
            # through the existing final merge lock just like a fresh decision.
            if runtime.decision_attempt_repository is None and pending_snapshot.accepted_closure is not None and pending_snapshot.accepted_closure.source_identity:
                runtime.decision_attempt_repository = two_tier_inputs.gate.closure_evidence().attempts
                runtime.decision_attempt_sequence = runtime.decision_attempt_repository.latest_sequence(pr_number, two_tier_inputs.head_sha)
            reusable_completion = two_tier_inputs.gate.reusable_completion(
                pr_number,
                current_head_sha=two_tier_inputs.head_sha,
                current_base_sha=two_tier_inputs.base_sha,
                current_contract=two_tier_inputs.contract,
                current_policy=two_tier_inputs.policy,
            )
            closure_authority_reason = ""
            if reusable_completion is not None:
                closure_authorized, closure_authority_reason = _closure_completion_authority(two_tier_inputs, github_client, repo_name, pr_number)
                if not closure_authorized:
                    reusable_completion = None
            if reusable_completion is not None:
                accepted = True
                reason = f"reused existing {reusable_completion.basis} completion"
                reviewer_backend = two_tier_inputs.policy.strong_route
                stage_id = "pr.strong-audit"
                stage_label = f"pr#{pr_number} strong audit"
            elif closure_authority_reason:
                accepted = False
                reason = f"the accepted closure remains intact but its dependent effects and merge wait for current ordinary-attempt authority: {closure_authority_reason}"
                reviewer_backend = ""
                stage_id = "pr.ordinary-closure"
                stage_label = f"pr#{pr_number} ordinary closure"
            elif pending_snapshot.pending_effect:
                accepted = False
                reason = "resuming accepted review publication without model execution"
                reviewer_backend = two_tier_inputs.policy.strong_route
                stage_id = "pr.strong-audit"
                stage_label = f"pr#{pr_number} strong audit"
            elif pending_snapshot.phase == PHASE_ORDINARY_CLOSURE and pending_snapshot.open_findings:
                # Closure is accepted only from the retained assessment of an ordinary
                # attempt; a separate closure-only reviewer is never invoked here.
                accepted = False
                if closure_resumption.unavailable:
                    reason = f"retained closure evidence is pending; the same evidence will be resumed when it is observable again: {closure_resumption.reason}"
                elif closure_resumption.revalidate:
                    reason = "closure remains outstanding; a closure-aware ordinary validation must be admitted for this head"
                else:
                    reason = f"closure remains outstanding: {closure_resumption.reason}"
                reviewer_backend = ""
                stage_id = "pr.ordinary-closure"
                stage_label = f"pr#{pr_number} ordinary closure"
            else:

                try:
                    _current_inputs, current_lifecycle_token = current_strong_target()
                    if current_lifecycle_token != initial_lifecycle_token:
                        raise RuntimeError("the PR open incarnation changed after ordinary convergence")
                except Exception as exc:
                    accepted = False
                    reason = f"strong-audit target could not be confirmed before admission: {exc}"
                    reviewer_backend = two_tier_inputs.policy.strong_route
                    stage_id = "pr.strong-audit"
                    stage_label = f"pr#{pr_number} strong audit"
                else:
                    accepted, reason = _execute_pending_strong_audit(
                        repo_name,
                        pr_number,
                        two_tier_inputs,
                        allow_retry_override=force_adversarial_validation,
                        expected_version=pending_snapshot.transition_version,
                        current_target=current_strong_target,
                        admit_review=lambda: _require_pr_automation(github_client, repo_name, pr_number),
                        expected_lifecycle_token=initial_lifecycle_token,
                    )
                    reviewer_backend = two_tier_inputs.policy.strong_route
                    stage_id = "pr.strong-audit"
                    stage_label = f"pr#{pr_number} strong audit"

                # A competing controller can complete the exact target
                # after our preliminary snapshot but before durable
                # claim admission. Observe that fenced rejection as
                # reuse, not as a newly deferred audit.
                reusable_completion = two_tier_inputs.gate.reusable_completion(
                    pr_number,
                    current_head_sha=two_tier_inputs.head_sha,
                    current_base_sha=two_tier_inputs.base_sha,
                    current_contract=two_tier_inputs.contract,
                    current_policy=two_tier_inputs.policy,
                )
                if reusable_completion is not None:
                    accepted = True
                    reason = f"reused existing {reusable_completion.basis} completion"
            published, publication_reason = _consume_pending_two_tier_publication(repo_name, pr_number, two_tier_inputs, _ClosureTargetObserver(github_client, repo_name, pr_number), github_client=github_client)
            if reusable_completion is not None:
                published = True
                publication_reason = f"no publication required; reused {reusable_completion.basis} completion"
            if published and reusable_completion is None:
                published_snapshot = two_tier_inputs.gate.state.snapshot(pr_number)
                published_round = published_snapshot.accepted_strong_round
                if published_round is not None and published_round.verdict == VERDICT_PASS:
                    two_tier_inputs.gate.state.accept_strong_pass_completion(pr_number, published_round.round_id)
            strong_diagnostic = two_tier_inputs.gate.diagnostic(
                pr_number,
                current_head_sha=two_tier_inputs.head_sha,
                backend=two_tier_inputs.policy.strong_route,
            )
            superseded_waits = [
                {
                    "reason": redact_string(item.reason),
                    "retry_not_before": item.retry_not_before,
                    "superseded_at": item.superseded_at,
                    "superseded_by": item.superseded_by,
                    "superseding_observation": redact_string(item.superseding_observation),
                }
                for item in strong_diagnostic.superseded_waits
            ]
            actions.append(f"Two-tier review for PR #{pr_number}: {reason} " f"(phase={strong_diagnostic.phase}, head={two_tier_inputs.head_sha[:8]}, " f"contract={two_tier_inputs.contract.identity[:12]}, " f"policy={two_tier_inputs.policy.identity[:12]})")
            actions.append(f"Two-tier review effect for PR #{pr_number}: {publication_reason}")
            _record_pr_stage(
                pr_number,
                stage_id,
                stage_label,
                Outcome.COMPLETED if accepted else Outcome.DEFERRED,
                {
                    "phase": strong_diagnostic.phase,
                    "backend": reviewer_backend,
                    "head": two_tier_inputs.head_sha,
                    "base": two_tier_inputs.base_sha,
                    "contract_identity": two_tier_inputs.contract.identity,
                    "policy_identity": two_tier_inputs.policy.identity,
                    "reason": reason,
                    "latest_outcome": redact_string(strong_diagnostic.latest_outcome),
                    "superseded_waits": superseded_waits,
                    "finding_revision": pending_snapshot.finding_set_revision,
                    "finding_ids": [item.finding_id for item in pending_snapshot.open_findings],
                },
            )
            _record_pr_stage(
                pr_number,
                "pr.two-tier-review-effect",
                f"pr#{pr_number} two-tier review effect",
                Outcome.COMPLETED if published else Outcome.DEFERRED,
                {
                    "phase": strong_diagnostic.phase,
                    "effect": "review-publication",
                    "reason": publication_reason,
                },
            )
            # Acceptance by itself is never merge authority. A confirmed
            # exact strong PASS may continue to the ordinary final gate;
            # findings and unresolved effects remain blocked here.
            if (
                closure_authority_reason
                or not _closure_completion_authority(two_tier_inputs, github_client, repo_name, pr_number)[0]
                or not two_tier_inputs.gate.authorize_merge(
                    pr_number,
                    current_head_sha=two_tier_inputs.head_sha,
                    current_base_sha=two_tier_inputs.base_sha,
                    current_contract=two_tier_inputs.contract,
                    current_policy=two_tier_inputs.policy,
                )
            ):
                # Retain an authoritative due wake for the daemon. A
                # quota deadline is preserved exactly; contention and
                # pending effects receive a bounded retry so progress
                # does not require a new webhook, commit, or restart.
                actions.quota_deferred = True
                current_pending_snapshot = two_tier_inputs.gate.state.snapshot(pr_number)
                retained_deadline = current_pending_snapshot.retry_not_before
                deadline_applies = bool(current_pending_snapshot.wait_policy_identity) and current_pending_snapshot.wait_policy_identity == two_tier_inputs.policy.identity
                actions.retry_not_before = retained_deadline if retained_deadline and deadline_applies else (time.time() + 60.0)
                if processing_status is not None:
                    processing_status.outcome = PRProcessingOutcome.DEFERRED
                    processing_status.retry_not_before = actions.retry_not_before
                return actions

    if config.review_without_merge_pr_url:
        reason = "Review/repair evaluation reached the merge boundary; merge prohibited by --review-without-merge"
        actions.append(f"PR #{pr_number}: {reason}")
        if processing_status is not None:
            processing_status.outcome = PRProcessingOutcome.DEFERRED
        _record_pr_stage(pr_number, "pr.merge-gate", f"pr#{pr_number} merge gate", Outcome.BLOCKED, {"reason": reason, "review_without_merge": True, "head_sha": scope.head_sha})
        return actions

    # Own the final read phase even when invoked outside candidate selection.
    with ci_read_phase("pr-final-merge-eligibility"):
        # Reviewer work can accept a newer complete CI observation than the
        # one that originally admitted validation. Reapply the production
        # gate after validation so that older green evidence cannot retain
        # merge authority after a pending or failing replacement.
        post_validation_checks = _refresh_adversarial_ci_status(repo_name, pr_data, config, github_client)
        if not post_validation_checks.success:
            reason = post_validation_checks.error or ("checks are pending" if post_validation_checks.in_progress else "checks are not passing")
            actions.append(f"Skipping merge for PR #{pr_number}: post-validation CI refresh {reason}")
            _record_pr_stage(
                pr_number,
                "pr.ci-eligibility",
                f"pr#{pr_number} post-validation CI eligibility",
                Outcome.DEFERRED if post_validation_checks.in_progress else Outcome.BLOCKED,
                {"phase": "post-adversarial-validation", "reason": reason},
            )
            return actions

        # Fresh authoritative thread observations at the merge boundary
        # decide whether any blocking thread remains (issue #2106
        # REQ-006). This re-read is independent of whatever thread state
        # admitted validation above: a thread newly opened during
        # validation, or one that force bypassed at admission but was
        # never independently resolved, must still block merge here.
        if thread_gate_enabled:
            final_thread_state = _get_claimed_review_thread_state(github_client, repo_name, pr_number, config=config)
            if final_thread_state.lookup_error:
                actions.append(f"Skipping merge for PR #{pr_number}: review threads could not be rechecked at the merge boundary: {final_thread_state.lookup_error}")
                _record_pr_stage(
                    pr_number,
                    "pr.review-thread-gate",
                    f"pr#{pr_number} final review-thread gate",
                    Outcome.FAILED,
                    {"reason": final_thread_state.lookup_error, "phase": "merge-boundary"},
                )
                return actions
            if final_thread_state.has_blocking_unresolved:
                actions.append(f"Skipping merge for PR #{pr_number}: unresolved review threads remain at the merge boundary")
                _record_pr_stage(
                    pr_number,
                    "pr.review-thread-gate",
                    f"pr#{pr_number} final review-thread gate",
                    Outcome.BLOCKED,
                    {"blocking_count": len(final_thread_state.blocking_unresolved), "phase": "merge-boundary"},
                )
                return actions

        # Verify remote PR head SHA hasn't changed since CI check and validation before merging (fail-closed)
        head_sha = pr_data.get("head", {}).get("sha", "")
        if not github_client:
            actions.append(f"Cannot verify remote head SHA for PR #{pr_number} without github_client; merge aborted.")
            logger.warning(f"No github_client available to verify PR #{pr_number} head SHA; aborting merge.")
            return actions

        exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
        if exhaustion_info and exhaustion_info.is_exhausted:
            actions.append(f"Skipping merge for PR #{pr_number}: repair allowance exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}")
            publish_exhaustion_comment_deduped(github_client, repo_name, pr_number, exhaustion_info)
            _record_pr_stage(pr_number, "pr.merge-gate", f"pr#{pr_number} merge gate", Outcome.BLOCKED, {"reason": "repair allowance exhausted", "blocker_ids": list(exhaustion_info.exhausted_blocker_ids)})
            return actions

        merge_transition = runtime.decision_attempt_repository.serialized_transition() if runtime.decision_attempt_repository is not None else contextlib.nullcontext()
        with merge_transition:
            if runtime.decision_attempt_repository is not None and runtime.decision_attempt_repository.latest_sequence(pr_number, head_sha) > runtime.decision_attempt_sequence:
                actions.append("Skipping merge because a newer adversarial-validation attempt is applicable")
                return actions
            try:
                current_pr = github_client.get_pull_request_metadata_strict(repo_name, pr_number) if config.development_pr_admission is not None else github_client.get_pull_request(repo_name, pr_number)
                if config.development_pr_admission is not None:
                    config.development_pr_admission.require(repo_name, pr_number, current_pr)
                current_head_sha = current_pr.get("head", {}).get("sha") if isinstance(current_pr, dict) else getattr(getattr(current_pr, "head", None), "sha", None)
                if not current_head_sha:
                    actions.append(f"Could not determine current remote head SHA for PR #{pr_number}; merge aborted.")
                    logger.warning(f"Could not determine remote head SHA for PR #{pr_number}; aborting merge.")
                    return actions

                if head_sha and current_head_sha != head_sha:
                    actions.append(f"PR #{pr_number} head SHA changed from {head_sha[:8]} to {current_head_sha[:8]} during validation; merge aborted.")
                    logger.warning(f"PR #{pr_number} head SHA changed during validation; skipping merge.")
                    _record_pr_stage(pr_number, "pr.head-refresh", f"pr#{pr_number} head refresh", Outcome.SUPERSEDED, {"examined_head": head_sha, "current_head": current_head_sha})
                    return actions
            except DevelopmentAdmissionRefused as e:
                actions.append(str(e))
                if processing_status is not None:
                    processing_status.outcome = PRProcessingOutcome.DEFERRED
                return actions
            except Exception as e:
                actions.append(f"Failed to verify remote head SHA for PR #{pr_number}: {e}; merge aborted.")
                logger.warning(f"Failed to verify remote head SHA for PR #{pr_number}: {e}; skipping merge.")
                if processing_status is not None:
                    processing_status.error = str(e)
                    processing_status.outcome = PRProcessingOutcome.FAILED
                _record_pr_stage(pr_number, "pr.head-refresh", f"pr#{pr_number} head refresh", Outcome.FAILED, {"reason": str(e)})
                return actions

            merge_disposition = MergeRouteDisposition()

            def merge_current_head() -> bool:
                if managed is not None:
                    try:
                        proof_id = verifier.ordinary_verification_id(managed, pr_number, scope.head_sha, scope.base_sha)
                        if not proof_id or verifier.current_pass(proof_id) is None:
                            raise ValueError("No current per-REQ product verification for the adopted specification and exact head/base")
                    except Exception as exc:
                        _record_review_wait(repo_name, pr_number, scope.head_sha, actions, processing_status, str(exc))
                        return False
                # Resolve H/B/M/P again inside the lowest merge mutation
                # closure. This prevents any automatic origin from using a
                # stale pre-validation snapshot or bypassing pending strong
                # work through a cached ordinary PASS/review-budget shortcut.
                if adversarial_validation_enabled and adversarial_validation_applicable:
                    try:
                        current_two_tier = _two_tier_gate_inputs(github_client, repo_name, current_pr)
                    except Exception as exc:
                        actions.append(f"Skipping merge for PR #{pr_number}: final strong-audit identity could not be resolved: {exc}")
                        return False
                    if current_two_tier is not None and not current_two_tier.gate.authorize_merge(
                        pr_number,
                        current_head_sha=current_two_tier.head_sha,
                        current_base_sha=current_two_tier.base_sha,
                        current_contract=current_two_tier.contract,
                        current_policy=current_two_tier.policy,
                    ):
                        diagnostic = current_two_tier.gate.diagnostic(
                            pr_number,
                            current_head_sha=current_two_tier.head_sha,
                            backend=current_two_tier.policy.strong_route,
                        )
                        actions.append(f"Skipping merge for PR #{pr_number}: required strong-audit phase " f"{diagnostic.phase} is not complete ({diagnostic.waiting_reason})")
                        _record_pr_stage(
                            pr_number,
                            "pr.strong-audit-gate",
                            f"pr#{pr_number} strong-audit gate",
                            Outcome.BLOCKED,
                            {
                                "phase": diagnostic.phase,
                                "backend": diagnostic.backend,
                                "audited_head": diagnostic.audited_head,
                                "current_head": diagnostic.current_head,
                                "waiting_reason": diagnostic.waiting_reason,
                                "outstanding_finding_ids": list(diagnostic.outstanding_finding_ids),
                                "completion_basis": diagnostic.completion_basis,
                            },
                        )
                        return False
                return _merge_pr(
                    repo_name,
                    pr_number,
                    analysis,
                    config,
                    github_client=github_client,
                    expected_head_sha=current_head_sha or head_sha or None,
                    route_disposition=merge_disposition,
                )

            merge_result = False
            observation = post_validation_checks.observation
            if observation is None:
                # Compatibility for callers whose status adapter predates
                # snapshots; production GitHub reads always carry one.
                merge_result = merge_current_head()
            else:
                with ci_observation_merge_authority(observation) as current_authority:
                    if current_authority:
                        merge_result = merge_current_head()
                if not current_authority:
                    post_validation_checks = _refresh_adversarial_ci_status(repo_name, pr_data, config, github_client)
                    observation = post_validation_checks.observation
                    if not post_validation_checks.success or observation is None:
                        reason = post_validation_checks.error or ("checks are pending" if post_validation_checks.in_progress else "checks are not passing")
                        actions.append(f"Skipping merge for PR #{pr_number}: final CI authority refresh {reason}")
                        _record_pr_stage(
                            pr_number,
                            "pr.ci-eligibility",
                            f"pr#{pr_number} final CI authority refresh",
                            Outcome.DEFERRED if post_validation_checks.in_progress else Outcome.BLOCKED,
                            {"phase": "pre-merge-authority", "reason": reason},
                        )
                        return actions
                    with ci_observation_merge_authority(observation) as refreshed_authority:
                        if refreshed_authority:
                            merge_result = merge_current_head()
                    if not refreshed_authority:
                        actions.append(f"Skipping merge for PR #{pr_number}: CI authority was invalidated repeatedly at the merge boundary")
                        return actions
    if merge_result:
        actions.append(f"Successfully merged PR #{pr_number}")
        if processing_status is not None:
            processing_status.outcome = PRProcessingOutcome.SUCCESS
        _record_pr_stage(pr_number, "pr.merge-completion", f"pr#{pr_number} merge completion", Outcome.COMPLETED, {"review_disposition": ReviewDisposition.MERGE_COMPLETED.value})
        actions.disposition = ReviewDisposition.MERGE_COMPLETED
        actions.final_gate = FinalGateEvidence(
            disposition=ReviewDisposition.MERGE_COMPLETED.value,
            repository=repo_name,
            pr_number=pr_number,
            evaluated_head=actions.scope.head_sha,
            evaluated_base=actions.scope.base_sha,
        )
        _remove_reviewer_sessions_for_closed_pr(repo_name, pr_number)

        _record_pr_stage(pr_number, "pr.cleanup", f"pr#{pr_number} cleanup", Outcome.COMPLETED, {"note": "best-effort; internal failures are swallowed and logged separately"})

        return actions
    else:
        # A false merge result after green CI is not CI-failure
        # evidence. It also represents retryable strong-audit and
        # durable merge-delivery states, so leave recovery to their
        # existing owners instead of entering a CI repair route.
        reason = next(
            (action for action in reversed(actions) if action.startswith("Skipping merge for PR #")),
            merge_disposition.reason,
        )
        actions.append(reason if reason not in actions else f"PR #{pr_number} remains {merge_disposition.outcome.value} at the merge boundary")
        if processing_status is not None:
            processing_status.error = reason if merge_disposition.outcome is PRProcessingOutcome.FAILED else None
            processing_status.outcome = merge_disposition.outcome
        _record_pr_stage(
            pr_number,
            "pr.merge-route",
            f"pr#{pr_number} merge route",
            Outcome.FAILED if merge_disposition.outcome is PRProcessingOutcome.FAILED else Outcome.BLOCKED if merge_disposition.outcome is PRProcessingOutcome.BLOCKED else Outcome.DEFERRED,
            {"reason": reason, "ci_failure": False},
        )
        return actions


@dataclass
class MergeRouteDisposition:
    """Structured result retained alongside the legacy boolean merge API."""

    outcome: PRProcessingOutcome = PRProcessingOutcome.DEFERRED
    reason: str = "Merge was not confirmed"
    retry_not_before: Optional[float] = None


def _repair_current_review_while_stale_blocked(
    github_client: Any,
    repo_name: str,
    pr_data: dict,
    config: AutomationConfig,
    stale_thread_ids: Sequence[str],
) -> CloudReviewRepairResult:
    """Deliver existing current review evidence without entering review effects.

    The caller always returns at the stale gate, even after accepted delivery.
    In particular, projected resolved threads are never a repair request here.
    """
    pr_number = int(pr_data["number"])
    head = str(pr_data.get("head", {}).get("sha") or "")
    if not head or not _is_pr_adversarial_validation_enabled(config, repo_name):
        return CloudReviewRepairResult()
    retained = EffectiveDecisionStore(repo_name).load(pr_number)
    if retained is None or retained.ordinary_correction is None or retained.publication != PUBLICATION_CONFIRMED:
        return CloudReviewRepairResult()
    ordinary = retained.ordinary_correction
    if (ordinary.repository, ordinary.pr_number, ordinary.head_sha, ordinary.base_sha) != (repo_name, pr_number, head, pr_data.get("base", {}).get("sha")):
        return CloudReviewRepairResult()
    result = ordinary.restore()
    reviewer_identity = resolve_reviewer_app_identity(repo_name)
    report, error = _find_authoritative_adversarial_review(github_client, repo_name, pr_number, head, require_current_nonpass=True, reviewer_identity=reviewer_identity)
    if error or not report or _parse_adversarial_validation_status(report) not in ADVERSARIAL_REVIEW_BLOCKING_STATUSES:
        return CloudReviewRepairResult()
    checks = _check_github_actions_status(repo_name, pr_data, config, github_client)
    progress = select_pr_progress(
        PRProgressInputs(
            scope=PRProgressScope(repo_name, pr_number, head),
            phase=ProgressPhase.IN_HANDLER,
            ci=checks.observation,
            mergeable=None,
            remediation_enabled=False,
            ci_success=checks.success,
            ci_pending=checks.in_progress,
        )
    )
    if progress.route not in {ProgressRoute.ENTER_REVIEW, ProgressRoute.REPAIR_FAILED_CI}:
        return CloudReviewRepairResult()
    native = github_client.get_pr_review_threads_strict(repo_name, pr_number)
    thread_ids = tuple(
        thread.id
        for thread in native
        if thread.id not in stale_thread_ids and thread.is_resolved is False and not thread.is_outdated and not thread.comments_truncated and thread.comments and not is_change_provenance_thread(thread) and is_authoritative_adversarial_thread(thread, repo_name, reviewer_identity)
    )
    if not thread_ids:
        return CloudReviewRepairResult()
    feedback, _facts = _dispatch_effective_correction(github_client, repo_name, pr_data, head, report, result, None, config, (), repair_only_thread_ids=thread_ids)
    _record_pr_stage(
        pr_number,
        "pr.repair-delegation",
        f"pr#{pr_number} repair delegation",
        Outcome.ACCEPTED_HANDOFF if getattr(feedback, "delivered", False) else Outcome.DEFERRED,
        {"effect": "adversarial-feedback-replay", "phase": "stale-blocked-review-intake", "head_sha": head, **_facts},
    )
    return CloudReviewRepairResult(feedback, delivered=getattr(feedback, "delivered", False), deferred=getattr(feedback, "deferred", False))


def _continue_requested_ci_evidence_before_terminal_routes(github_client: Any, repo_name: str, pr_data: dict, config: AutomationConfig, actions: PRActionList, processing_status: Optional[ProcessedPRResult]) -> bool:
    """One evidence-only delivery; no verdict publication or terminal effects."""
    from .reviewer_ci_repeat import configured_repeat_service, repeat_continuation_due

    pr_number = int(pr_data["number"])
    head = str((pr_data.get("head") or {}).get("sha") or "")
    if not head:
        return False
    due = repeat_continuation_due(github_client, repo_name, pr_number, head)
    service = configured_repeat_service(github_client, repo_name, pr_number, head, "", ())
    packets = service.packets() if service.jobs and service.path.exists() else []
    waiting_states = {"accepted_pending", "pending", "send_unknown", "repeat_needed"}
    waiting = bool(packets) and all(packet["status"] in waiting_states for packet in packets)
    if waiting:
        reason = "Requested CI repetition pending; retained intent awaits exact native evidence without another reviewer turn"
        if any(packet["status"] == "repeat_needed" for packet in packets):
            try:
                _require_pr_automation(github_client, repo_name, pr_number)
                if not _is_pr_adversarial_validation_enabled(config, repo_name):
                    raise ValueError("Ordinary review is disabled")
                live = github_client.get_pull_request_metadata_strict(repo_name, pr_number)
                current = build_adversarial_validation_context(repo_name, live, config, github_client, bypass_cache=True)
                if current.product_head_sha != head or current.requirement_manifest_error or current.evidence_retrieval_error or not current.validation_snapshot:
                    raise ValueError("Current review target or adopted contract is unavailable")
                scoped = configured_repeat_service(github_client, repo_name, pr_number, head, current.validation_snapshot, tuple(item.requirement_id for item in current.issue_requirements))
                if scoped.retained_reviewer() is None:
                    raise ValueError("Original reviewer identity unavailable")
                scoped.restore_review_context(current.adopted_specification_id, current.requirement_manifest_identity)
                # This is the remainder of the same authenticated request, not
                # a new request or an extra reviewer turn. The ledger admits
                # each native attempt at most once.
                refreshed = scoped.resume(allow_send=True)
                if refreshed and all(packet["status"] in waiting_states for packet in refreshed):
                    reason = "Next requested CI repetition reconciled; awaiting exact native evidence"
                else:
                    reason = "Requested CI repetition changed during reconciliation; exact evidence will be delivered on the next pass"
            except (ValueError, TypeError, OSError, sqlite3.Error, GitHubRequestError, PRAutomationRefused) as exc:
                reason = f"Requested CI repetition cannot continue without the original current review context: {type(exc).__name__}"
        actions.append(reason)
        if processing_status is not None:
            processing_status.outcome = PRProcessingOutcome.DEFERRED
            processing_status.error = None
        _record_pr_stage(pr_number, "pr.adversarial-validation", f"pr#{pr_number} CI evidence pending", Outcome.DEFERRED, {"effect": "reviewer-ci-evidence-pending", "evidence_only": True, "examined_head": head, "reason": reason})
        return True
    if not due:
        return False
    try:
        checks = _check_github_actions_status(repo_name, pr_data, config, github_client)
    except Exception as exc:
        checks = GitHubActionsStatusResult(success=False, error=f"Native CI observation unavailable: {type(exc).__name__}")
    delivered = False
    delivery_facts: dict = {}
    reason = "Original reviewer continuation unavailable"
    try:
        _require_pr_automation(github_client, repo_name, pr_number)
        if not _is_pr_adversarial_validation_enabled(config, repo_name):
            raise RuntimeError("Ordinary review is disabled")
        resolve_reviewer_app_identity(repo_name)
        with isolated_pr_head_worktree(repo_name, pr_number, head) as worktree:
            snapshot = capture_review_workspace(worktree, head)
            with bind_editable_review(snapshot):
                result = run_adversarial_validation(repo_name, pr_data, config, github_client=github_client, execution_cwd=worktree, ci_status=checks, ci_repeat_evidence_only=True)
                assert_review_workspace_unchanged()
            delivered = result.diagnostic_category == "reviewer_ci_evidence_delivered"
            reason = result.summary
            if delivered:
                receipts = json.loads(result.diagnostic_reason or "[]")
                delivery_facts = {"delivery_modes": sorted({item["delivery_mode"] for item in receipts}), "logical_review_ids": [item["logical_review_id"] for item in receipts]}
    except Exception as exc:
        reason = f"CI evidence continuation unavailable: {type(exc).__name__}"
    actions.append(reason)
    if processing_status is not None:
        processing_status.outcome = PRProcessingOutcome.DEFERRED
        processing_status.error = None
    _record_pr_stage(
        pr_number,
        "pr.adversarial-validation",
        f"pr#{pr_number} CI evidence continuation",
        Outcome.DEFERRED,
        {"effect": "reviewer-ci-evidence-continuation", "evidence_only": True, "delivered": delivered, "examined_head": head, "reason": reason, "review_disposition": ReviewDisposition.RECONCILIATION_WAIT.value, **delivery_facts},
    )
    return True


def _handle_pr_merge(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    analysis: Dict[str, Any],
    processing_status: Optional[ProcessedPRResult] = None,
    *,
    force_adversarial_validation: bool = False,
    adversarial_validation_scheduler: Optional[AdversarialValidationScheduler] = None,
) -> PRActionList:
    """Handle PR merge process following the intended flow."""
    actions = PRActionList()
    pr_number = pr_data["number"]
    review_runtime = PRReviewRuntime()

    try:
        # This is the lowest shared boundary for CI, review, adversarial,
        # conflict, checkout, and merge work.  Do not trust reduced caller data:
        # refresh it before deciding that a ``work`` head is not Codex Cloud.
        if config.review_after_ci_recovery:
            from .development_review_supervisor import REPO as RECOVERY_REPO
            from .development_review_supervisor import GitHub, fresh_recovery, independent_review_absent, recovery_baseline, recovery_receipt

            recovery_head = recovery_baseline(config.review_after_ci_recovery)[0]
            reserved = recovery_receipt(config.review_recovery_receipt, pr_number, config.review_after_ci_recovery)
            if (
                repo_name != RECOVERY_REPO
                or config.review_without_merge_pr_url != f"https://github.com/{repo_name}/pull/{pr_number}"
                or config.AUTO_MERGE
                or pr_data.get("head", {}).get("sha") != recovery_head
                or not independent_review_absent(pr_number, recovery_head)
                or reserved is None
                or fresh_recovery(GitHub(github_client), pr_number, config.review_after_ci_recovery) != reserved
            ):
                _record_review_wait(repo_name, pr_number, recovery_head, actions, processing_status, "CI recovery requires unchanged supervisor provenance, fresh native success and an unattempted exact-head review")
                return actions
        unsafe_branch_result = _reject_unsafe_codex_cloud_pr(github_client, repo_name, pr_data, config)
        if unsafe_branch_result.metadata_error:
            actions.extend(unsafe_branch_result.actions)
            if processing_status is not None:
                processing_status.outcome = PRProcessingOutcome.DEFERRED
            _record_pr_stage(pr_number, "pr.unsafe-branch-recovery", f"pr#{pr_number} unsafe-branch recovery", Outcome.DEFERRED, {"reason": unsafe_branch_result.metadata_error})
            return actions
        pr_data = unsafe_branch_result.authoritative_pr_data or pr_data
        if unsafe_branch_result.closed:
            actions.extend(unsafe_branch_result.actions)
            _record_pr_stage(pr_number, "pr.unsafe-branch-recovery", f"pr#{pr_number} unsafe-branch recovery", Outcome.COMPLETED, {"effect": "closed"})
            return actions

        watched_head = str(pr_data.get("head", {}).get("sha") or "")
        if config.review_after_ci_recovery and watched_head != recovery_head:
            _record_review_wait(repo_name, pr_number, watched_head, actions, processing_status, "CI recovery head changed during native refresh")
            return actions
        if watched_head:
            try:
                ci_watch_store = DurableInvalidationQueue(Path(os.environ.get("AUTO_CODER_INVALIDATION_DB", "~/.auto-coder/entity-invalidations.sqlite3")).expanduser())
                if ci_ready_enabled() and ci_watch_store.readiness is not None:
                    ci_watch_store.readiness.observe(repo_name, pr_number, pr_data)
                ci_watch_store.retire_ci_watches(repo_name, pr_number, watched_head)
                if not ci_watch_store.ensure_ci_watch(repo_name, pr_number, watched_head):
                    raise RuntimeError("invalid CI watch identity")
            except Exception as exc:
                logger.error(f"Durable CI watch unavailable repository={repo_name} pr={pr_number}: {exc}")
                actions.append(f"Skipping merge for PR #{pr_number}: durable CI watch unavailable")
                if processing_status is not None:
                    processing_status.outcome = PRProcessingOutcome.DEFERRED
                _record_pr_stage(pr_number, "pr.ci-watch-registration", f"pr#{pr_number} CI watch registration", Outcome.DEFERRED, {"reason": str(exc)})
                return actions

        if _continue_requested_ci_evidence_before_terminal_routes(github_client, repo_name, pr_data, config, actions, processing_status):
            return actions

        # Recovery owns only a selective CI effect. Its receipt is never a
        # successful test/merge verdict, and ordinary review/check gates still
        # decide every later action from freshly observed native results.
        recovery_policies = () if config.review_after_ci_recovery else getattr(config, "CI_CANCELLATION_RECOVERY", ())
        if watched_head and recovery_policies:
            from .ci_cancellation_recovery import RecoveryResult, recover_cancelled_jobs

            try:
                webhooks_verified, cancellation_signal = ci_watch_store.ci_recovery_signal_state(repo_name, watched_head)
                recovery = recover_cancelled_jobs(github_client, repo_name, pr_number, watched_head, recovery_policies) if webhooks_verified else RecoveryResult("deferred", "webhook_delivery_unverified")
            except Exception as exc:
                logger.warning(f"CI cancellation recovery deferred repository={repo_name} pr={pr_number} error={type(exc).__name__}")
                cancellation_signal = False
                recovery = RecoveryResult("deferred", "recovery_observation_unavailable")
            if recovery.status == "paused":
                reason = PENDING_LABEL_REASON
                actions.append(reason)
                if processing_status is not None:
                    processing_status.outcome = PRProcessingOutcome.BLOCKED
                    processing_status.target_reason = reason
                _record_pr_stage(pr_number, "pr.automation-pause", f"pr#{pr_number} {reason}", Outcome.BLOCKED, {"reason": reason, "head_sha": watched_head})
                return actions
            if recovery.status not in {"disabled", "no_candidate"}:
                actions.append(f"CI cancellation recovery for PR #{pr_number}: {recovery.status} ({recovery.reason})")
                _record_pr_stage(
                    pr_number,
                    "pr.ci-cancellation-recovery",
                    f"pr#{pr_number} cancelled CI recovery",
                    Outcome.ACCEPTED_HANDOFF if recovery.status == "accepted" else Outcome.DEFERRED,
                    {
                        "effect": "selective-job-rerun",
                        "status": recovery.status,
                        "reason": recovery.reason,
                        "run_id": recovery.run_id,
                        "attempt": recovery.attempt,
                        "job_id": recovery.job_id,
                        "logical_job": recovery.logical_job,
                        "claim_id": recovery.claim_id,
                        "cancellation_signal": cancellation_signal,
                        "ci_success": False,
                    },
                )
            if recovery.status in {"accepted", "indeterminate"}:
                if processing_status is not None:
                    processing_status.outcome = PRProcessingOutcome.DEFERRED
                return actions
            # A rejected/exhausted/unsafe recovery does not suppress repair of
            # an independently demonstrated test failure. The ordinary repair
            # authority below excludes interruptions and their aggregates.

        # A stale review-thread resolution (issue #1619) that could not be
        # rolled back in an earlier run is a persistent integrity failure:
        # retry it on every processing run, and refuse to merge while any
        # thread remains blocked, regardless of what CI/validation would
        # otherwise decide this run (REQ-006, REQ-008).
        if _is_pr_review_thread_gate_enabled(config, repo_name):
            stale_client = github_client or GitHubClient.get_instance()
            try:
                pending_stale_threads = retry_pending_stale_review_thread_rollbacks(stale_client, repo_name, pr_number)
            except StaleReviewThreadRegistryError as e:
                # The registry's storage cannot be trusted (corrupt, unreadable):
                # it may be hiding a real stale-resolution blocker, so this must
                # never be treated as "no blockers exist" (REQ-006, REQ-008).
                logger.error(f"Stale-review-thread registry is unreadable for PR #{pr_number}: {e}")
                actions.append(f"Skipping merge for PR #{pr_number}: stale-review-thread registry could not be read ({e})")
                _record_pr_stage(pr_number, "pr.review-thread-gate", f"pr#{pr_number} review-thread gate", Outcome.FAILED, {"reason": str(e), "phase": "stale-rollback-registry"})
                return actions
            if pending_stale_threads:
                refusals = StaleReviewThreadRegistry().refusals_for_pr(repo_name, pr_number)
                refusal_reason = "GitHub authorization refused; retry requires a verified sender change; native unresolved readback and marker settlement remain required" if refusals else ""
                if refusal_reason:
                    actions.append(refusal_reason)
                actions.append(f"Skipping merge for PR #{pr_number}: review thread(s) {', '.join(pending_stale_threads)} were resolved against a stale head and could not be reverted")
                _record_pr_stage(
                    pr_number, "pr.review-thread-gate", f"pr#{pr_number} review-thread gate", Outcome.BLOCKED, {"phase": "stale-rollback-pending", "thread_ids": list(pending_stale_threads), **({"reason": refusal_reason, "authorization_refused_thread_ids": sorted(refusals)} if refusals else {})}
                )
                try:
                    if not config.review_after_ci_recovery:
                        actions.extend(_repair_current_review_while_stale_blocked(stale_client, repo_name, pr_data, config, pending_stale_threads))
                except Exception as exc:
                    logger.warning(f"Current review repair remains blocked for PR #{pr_number}: {exc}")
                if processing_status is not None:
                    processing_status.outcome = PRProcessingOutcome.BLOCKED
                return actions

        # Apply every authorized review adjudication's owned effect (bounded
        # repair delivery for UPHOLD, scoped finding retirement for OVERRULE,
        # reconciliation of a superseded/revoked decision) unconditionally,
        # like the stale-thread rollback above, regardless of what CI or
        # adversarial validation would otherwise decide this run (Issue #2019).
        try:
            if config.review_after_ci_recovery:
                if _current_adjudication_ledger_snapshots(repo_name, pr_number, github_client):
                    _record_review_wait(repo_name, pr_number, watched_head, actions, processing_status, "CI recovery retains existing adjudication ownership; no effects requested")
                    return actions
                adjudication_actions, adjudication_forces_revalidation = PRActionList(), False
            else:
                adjudication_actions, adjudication_forces_revalidation = _apply_review_adjudication_effects(repo_name, pr_number, pr_data, github_client)
        except Exception as exc:
            if config.review_after_ci_recovery:
                _record_review_wait(repo_name, pr_number, watched_head, actions, processing_status, f"CI recovery adjudication evidence unavailable: {exc}")
                return actions
            logger.warning(f"Could not apply review adjudication effects for PR #{pr_number}: {exc}")
            adjudication_actions, adjudication_forces_revalidation = PRActionList(), False
        actions.extend(adjudication_actions)

        # Keep observation-side deployment approval with its existing owner.
        # Its legacy Boolean is deliberately not decision authority.
        if not config.review_after_ci_recovery:
            check_github_actions_and_exit_if_in_progress(  # type: ignore[arg-type]
                repo_name=repo_name,
                pr_data=pr_data,
                config=config,  # type: ignore[arg-type]
                github_client=github_client,
                switch_branch_on_in_progress=False,
                item_number=pr_number,
                item_type="PR",
            )

        mergeability = _get_mergeable_state(repo_name, pr_data, config, github_client)
        mergeable_flag = mergeability.get("mergeable")
        merge_state_status = mergeability.get("merge_state_status")
        exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number) if mergeable_flag is False else None
        progress = select_pr_progress(
            PRProgressInputs(
                scope=PRProgressScope(repo_name, pr_number, watched_head),
                phase=ProgressPhase.IN_HANDLER,
                ci=None,
                mergeable=mergeable_flag if isinstance(mergeable_flag, bool) else None,
                remediation_enabled=config.ENABLE_MERGEABILITY_REMEDIATION,
                remediation_exhausted=bool(exhaustion_info and exhaustion_info.is_exhausted),
            )
        )

        if mergeable_flag is False:
            state_text = merge_state_status or "unknown"
            actions.append(f"PR #{pr_number} is not mergeable (state: {state_text})")
            if config.review_after_ci_recovery:
                _record_review_wait(repo_name, pr_number, watched_head, actions, processing_status, "CI recovery retains the conflict gate; no repair requested")
                return actions

        if progress.route is ProgressRoute.BLOCK_EXHAUSTED_CONFLICT:
            assert exhaustion_info is not None
            actions.append(f"Mergeability remediation stopped for PR #{pr_number}: repair allowance exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}")
            publish_exhaustion_comment_deduped(github_client, repo_name, pr_number, exhaustion_info)
            _record_pr_stage(pr_number, "pr.mergeability-remediation", f"pr#{pr_number} mergeability remediation", Outcome.BLOCKED, {"merge_state_status": merge_state_status or "unknown", "reason": "repair allowance exhausted", "blocker_ids": list(exhaustion_info.exhausted_blocker_ids)})
            return actions

        if progress.route is ProgressRoute.REMEDIATE_CONFLICT:
            remediation = _start_mergeability_remediation(pr_number, merge_state_status, repo_name, github_client, **({"review_without_merge": True} if config.review_without_merge_pr_url else {}))
            actions.extend(remediation)
            actions.repair_result = remediation.repair_result
            actions.quota_deferred = remediation.quota_deferred
            actions.retry_not_before = remediation.retry_not_before
            if processing_status is not None and remediation.repair_result is not None:
                if remediation.repair_result.disposition is RepairDisposition.FAILED:
                    processing_status.outcome = PRProcessingOutcome.FAILED
                    processing_status.error = remediation.repair_result.reason or f"Mergeability remediation failed for PR #{pr_number}"
                elif remediation.repair_result.disposition is RepairDisposition.DEFERRED:
                    processing_status.outcome = PRProcessingOutcome.DEFERRED
                    processing_status.error = None
                    processing_status.retry_not_before = remediation.repair_result.retry_not_before
            return actions

        if mergeable_flag is False and not config.ENABLE_MERGEABILITY_REMEDIATION:
            _record_pr_stage(pr_number, "pr.mergeability-remediation", f"pr#{pr_number} mergeability remediation", Outcome.SKIPPED, {"merge_state_status": merge_state_status or "unknown", "reason": "mergeability remediation is disabled"})

        github_checks = _check_github_actions_status(repo_name, pr_data, config, github_client)
        progress = select_pr_progress(
            PRProgressInputs(
                scope=PRProgressScope(repo_name, pr_number, watched_head),
                phase=ProgressPhase.IN_HANDLER,
                ci=github_checks.observation,
                mergeable=mergeable_flag if isinstance(mergeable_flag, bool) else None,
                remediation_enabled=config.ENABLE_MERGEABILITY_REMEDIATION,
                ci_success=github_checks.success,
                ci_pending=github_checks.in_progress,
            )
        )

        readiness = observe_readiness(github_client, repo_name, pr_data, progress, github_checks.observation)
        if readiness is not None:
            outcome = Outcome.COMPLETED if readiness.event else Outcome.UNKNOWN if readiness.status == "unavailable" else Outcome.SKIPPED
            facts = {"examined_head": watched_head, "status": readiness.status}
            if readiness.event:
                facts["event_id"] = readiness.event.event_id
            _record_pr_stage(pr_number, "pr.ci-readiness", f"pr#{pr_number} required CI readiness", outcome, facts)

        if config.review_after_ci_recovery and progress.route is not ProgressRoute.ENTER_REVIEW:
            _record_review_wait(repo_name, pr_number, watched_head, actions, processing_status, "CI recovery is review only; current ordinary CI gate is not passing")
            return actions

        if progress.route is ProgressRoute.WAIT_FOR_CI:
            if progress.ci_state is CIEvidenceState.KNOWN_EMPTY:
                actions.append(f"No current CI observations are available for PR #{pr_number}; waiting for CI evidence and skipping to next PR")
            else:
                actions.append(f"GitHub Actions checks are still in progress for PR #{pr_number}, skipping to next PR")
            if processing_status is not None:
                processing_status.outcome = PRProcessingOutcome.DEFERRED
            # Keep the queue's durable fallback from the last reconciliation;
            # relevant webhooks and explicit retries own earlier wake-ups.
            return actions

        if progress.route is ProgressRoute.REPORT_CI_UNAVAILABLE:
            reason = github_checks.error or progress.reason
            actions.append(f"Could not determine CI status for PR #{pr_number}: {reason}")
            logger.error(f"Could not determine CI status for PR #{pr_number}: {reason}")
            if processing_status is not None:
                processing_status.error = reason
                processing_status.outcome = PRProcessingOutcome.FAILED
            _record_pr_stage(pr_number, "pr.ci-eligibility", f"pr#{pr_number} CI eligibility", Outcome.FAILED, {"reason": reason})
            return actions

        if progress.route is ProgressRoute.DISPATCH_CI:
            # No checks found for the current head SHA. The selected route only
            # enters the existing claim/watch/dispatch effect owner below.
            logger.info(f"No GitHub Actions found for PR #{pr_number} (SHA: {watched_head[:8]}). Triggering ci.yml...")

            with LabelManager(github_client, repo_name, pr_number, item_type="pr", config=config, known_labels=pr_data.get("labels")) as lm:
                from auto_coder.util.github_action import trigger_workflow_dispatch

                head_branch = pr_data.get("head", {}).get("ref")
                head_sha = pr_data.get("head", {}).get("sha")
                workflow_id = "ci.yml"
                dispatch_identity = DispatchIdentity(repo_name=repo_name, pr_number=pr_number, head_sha=head_sha or "", workflow_id=workflow_id)
                claim_store = get_dispatch_claim_store()
                claim = claim_store.try_acquire_claim(dispatch_identity)
                if not claim.acquired:
                    logger.info(f"Dispatch claim not acquired for PR #{pr_number} ({dispatch_identity.key()}): {claim.reason}")
                    actions.append(f"Skipped triggering {workflow_id} for PR #{pr_number}: dispatch already claimed ({claim.reason})")
                    _record_pr_stage(pr_number, "pr.manual-ci-dispatch", f"pr#{pr_number} manual CI dispatch", Outcome.SKIPPED, {"workflow": workflow_id, "reason": claim.reason})
                    return actions
                invalidation_path = Path(os.environ.get("AUTO_CODER_INVALIDATION_DB", "~/.auto-coder/entity-invalidations.sqlite3")).expanduser()
                try:
                    watch_store = DurableInvalidationQueue(invalidation_path)
                    watch_created = watch_store.ensure_ci_watch(repo_name, pr_number, head_sha or "", workflow_id)
                except Exception as exc:
                    logger.error(f"CI watch persistence blocked dispatch {dispatch_identity.key()}: {exc}")
                    actions.append(f"Blocked triggering {workflow_id} for PR #{pr_number}: durable CI watch unavailable")
                    _record_pr_stage(pr_number, "pr.manual-ci-dispatch", f"pr#{pr_number} manual CI dispatch", Outcome.DEFERRED, {"workflow": workflow_id, "reason": str(exc)})
                    return actions
                if not watch_created:
                    actions.append(f"Blocked triggering {workflow_id} for PR #{pr_number}: durable CI watch unavailable")
                    _record_pr_stage(pr_number, "pr.manual-ci-dispatch", f"pr#{pr_number} manual CI dispatch", Outcome.DEFERRED, {"workflow": workflow_id, "reason": "invalid CI watch identity"})
                    return actions
                dispatch_result = trigger_workflow_dispatch(repo_name, workflow_id, head_branch, github_client, new_effect_guard=lambda: _pr_automation_decision(github_client, repo_name, pr_number))
                recorded = claim_store.record_outcome(dispatch_identity, dispatch_result.outcome, holder_id=claim.holder_id, workflow_run_id=dispatch_result.workflow_run_id)
                if not recorded:
                    logger.error(f"Failed to durably record dispatch outcome {dispatch_result.outcome.value} for {dispatch_identity.key()}; claim remains suppressing")
                if dispatch_result.refusal is not None:
                    raise PRAutomationRefused(dispatch_result.refusal)
                if dispatch_result:
                    actions.extend([f"Triggered {workflow_id} for PR #{pr_number}", f"Created durable CI watch for {workflow_id}"])
                    _record_pr_stage(pr_number, "pr.manual-ci-dispatch", f"pr#{pr_number} manual CI dispatch", Outcome.ACCEPTED_HANDOFF, {"workflow": workflow_id})
                    lm.keep_label()
                    return actions
                actions.append(f"Failed to trigger {workflow_id} for PR #{pr_number} (outcome={dispatch_result.outcome.value})")
                _record_pr_stage(pr_number, "pr.manual-ci-dispatch", f"pr#{pr_number} manual CI dispatch", Outcome.FAILED, {"workflow": workflow_id, "outcome": dispatch_result.outcome.value})
            return actions

        # Step 4: If GitHub Actions passed, merge directly
        if progress.route is ProgressRoute.ENTER_REVIEW:
            actions = _coordinate_pr_review(
                github_client,
                repo_name,
                pr_data,
                config,
                analysis,
                github_checks,
                processing_status,
                force_adversarial_validation=force_adversarial_validation,
                adversarial_validation_scheduler=adversarial_validation_scheduler,
                adjudication_forces_revalidation=adjudication_forces_revalidation,
                runtime=review_runtime,
                prior_actions=actions,
            )
            retry_pending = processing_status and (processing_status.error or processing_status.retry_not_before is not None or processing_status.repair_result is not None)
            if isinstance(actions, PRReviewCoordinationResult) and actions.saved_validation_wait and watched_head and not retry_pending:
                fingerprint = ci_watch_fingerprint(repo_name, pr_data, github_checks)
                if fingerprint:
                    ci_watch_store.record_ci_wait(repo_name, pr_number, watched_head, fingerprint, dispatch_complete=settled_ci_dispatch(github_checks))
            return actions

        # Step 4: GitHub Actions failed - handle Jules PR feedback loop
        from .pr_processing_evidence import record_independent_review

        record_independent_review(repo_name, pr_number, watched_head, "not_started")
        # Fetch detailed checks only when needed to save API calls
        detailed_checks = get_detailed_checks_from_history(github_checks, repo_name, github_client=github_client)
        failed_checks = detailed_checks.failed_checks
        actions.append(f"GitHub Actions checks failed for PR #{pr_number}: {len(failed_checks)} failed")

        exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
        if exhaustion_info and exhaustion_info.is_exhausted:
            actions.append(f"Automatic repair stopped for PR #{pr_number}: repair allowance exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}")
            publish_exhaustion_comment_deduped(github_client, repo_name, pr_number, exhaustion_info)
            _record_pr_stage(pr_number, "pr.repair-exhaustion", f"pr#{pr_number} repair exhaustion", Outcome.BLOCKED, {"reason": "repair allowance exhausted", "blocker_ids": list(exhaustion_info.exhausted_blocker_ids), "machine_readable_reason": exhaustion_info.machine_readable_reason})
            return actions

        # Resolve controller publication before body hints and checkout state.
        publication = _select_recovered_review_repair_route(repo_name, pr_data, github_client, None, ci=True)
        if publication.disposition in (ReviewRepairRouteDisposition.CONFLICT, ReviewRepairRouteDisposition.UNAVAILABLE):
            actions.append(f"Deferred CI repair: {publication.reason}")
            actions.repair_result = PRRepairResult(RepairDisposition.DEFERRED, reason=publication.reason)
            _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.DEFERRED, {"effect": "ci-failure-repair", "reason": publication.reason})
            return actions
        if not publication.recovered_origin and _is_codex_pr(pr_data):
            if _is_pr_review_thread_gate_enabled(config, repo_name):
                thread_state = _get_claimed_review_thread_state(github_client, repo_name, pr_number, config=config)
                if thread_state.lookup_error:
                    actions.append(f"Deferred Codex Cloud CI repair for PR #{pr_number}: review feedback could not be checked: {thread_state.lookup_error}")
                    if processing_status is not None:
                        processing_status.outcome = PRProcessingOutcome.DEFERRED
                        processing_status.error = None
                    _record_pr_stage(pr_number, "pr.review-thread-gate", f"pr#{pr_number} review-thread gate", Outcome.DEFERRED, {"reason": thread_state.lookup_error, "phase": "failed-ci-review-intake", "ci_failure": True, "head_sha": watched_head})
                    return actions
                if not _is_pr_adversarial_validation_enabled(config, repo_name):
                    thread_state = _filter_unresolved_review_threads_for_disabled_validator(thread_state, repo_name)
                repair_threads = tuple(thread for thread in thread_state.blocking_unresolved if not is_change_provenance_thread(thread))
                if repair_threads:
                    # New guidance must reach the owner even when the same CI
                    # failure keeps the ordinary review coordinator closed.
                    # Only receipt-only waits may fall through to CI repair;
                    # that path must not also send a no-commit checkpoint.
                    review_repair = _delegate_cloud_review_thread_repair(
                        repo_name,
                        pr_data,
                        github_client=github_client,
                        unresolved_threads=repair_threads,
                        allow_no_commit_checkpoint=False,
                    )
                    actions.extend(review_repair)
                    _record_pr_stage(
                        pr_number,
                        "pr.repair-delegation",
                        f"pr#{pr_number} repair delegation",
                        Outcome.ACCEPTED_HANDOFF if review_repair.delivered else Outcome.DEFERRED if review_repair.deferred else Outcome.FAILED,
                        {
                            "effect": "review-thread-repair",
                            "phase": "failed-ci-review-intake",
                            "thread_count": len(repair_threads),
                            "route_disposition": review_repair.route_disposition,
                            "local_phase": review_repair.local_phase,
                            "reason": review_repair.diagnostic_reason,
                            "head_sha": watched_head,
                            "ci_failure": True,
                        },
                    )
                    receipt_only = not review_repair.delivered and review_repair.deferred and review_repair.diagnostic_reason in {"actionable_feedback_already_delivered", "unclassified_same_author_reply"}
                    if not receipt_only:
                        actions.retry_not_before = review_repair.retry_not_before
                        if processing_status is not None:
                            if review_repair.delivered or review_repair.deferred:
                                processing_status.outcome = PRProcessingOutcome.DEFERRED
                                processing_status.error = None
                            else:
                                processing_status.outcome = PRProcessingOutcome.FAILED
                                processing_status.error = review_repair[0] if review_repair else "Unresolved review repair was not delivered"
                        return actions
            actions.append(f"PR #{pr_number} is a Codex-created PR, sending continuation request to Codex Cloud")
            codex_dispatch_result = _dispatch_codex_ci_failure_repair(
                repo_name,
                pr_data,
                failed_checks,
                config,
                github_client,
                force=force_adversarial_validation,
            )
            actions.extend(codex_dispatch_result.actions)
            actions.repair_result = codex_dispatch_result
            actions.retry_not_before = codex_dispatch_result.retry_not_before
            if codex_dispatch_result.disposition is RepairDisposition.ACCEPTED_OR_UNCERTAIN:
                actions.append(f"Codex Cloud will handle fixing PR #{pr_number}, skipping local fixes")
            else:
                actions.append(f"Codex Cloud repair request for PR #{pr_number} was not delivered; retry is required and local fixes remain disabled")
                if codex_dispatch_result.disposition is RepairDisposition.FAILED and processing_status is not None:
                    processing_status.outcome = PRProcessingOutcome.FAILED
                    processing_status.error = codex_dispatch_result.reason or f"Codex Cloud CI repair failed for PR #{pr_number}"
                elif codex_dispatch_result.disposition is RepairDisposition.DEFERRED and processing_status is not None:
                    processing_status.outcome = PRProcessingOutcome.DEFERRED
                    processing_status.error = None
            _record_pr_stage(
                pr_number,
                "pr.repair-delegation",
                f"pr#{pr_number} repair delegation",
                Outcome.ACCEPTED_HANDOFF if codex_dispatch_result.disposition is RepairDisposition.ACCEPTED_OR_UNCERTAIN else Outcome.DEFERRED if codex_dispatch_result.disposition is RepairDisposition.DEFERRED else Outcome.FAILED,
                {"effect": "ci-failure-repair", "backend": "codex-cloud", "disposition": codex_dispatch_result.disposition.value},
            )
            return actions

        # Check if we are already on the PR branch before checkout.
        #
        pr_branch_name = pr_data.get("head", {}).get("ref", "")
        current_branch_res = cmd.run_command(
            ["git", "branch", "--show-current"],
            timeout=60,
            stream_output=False,
        )
        current_branch = current_branch_res.stdout.strip() if current_branch_res.success else ""
        already_on_pr_branch = (current_branch == pr_branch_name) and (current_branch != "")

        # Step 5: Skip to process PR if it is dependabot PR
        try:
            controller_identity = github_client.get_authenticated_controller_identity(repo_name)
        except Exception:
            controller_identity = None
        if _is_dependabot_pr(pr_data, controller_identity) and not _has_dependabot_repair_participation(repo_name, pr_data):
            actions.append(f"PR #{pr_number} is a dependabot PR, skipping fixes")
            _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.SKIPPED, {"effect": "ci-failure-repair", "reason": "dependabot PR"})
            return actions

        # Step 6: Only PRs created by local LLM execution (or explicit local checkout) are fixed by local LLM
        if not _is_local_llm_pr(pr_data, controller_identity) and not already_on_pr_branch and not _has_dependabot_repair_participation(repo_name, pr_data):
            actions.append(f"PR #{pr_number} was not created by local LLM, skipping local LLM fixes")
            _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.SKIPPED, {"effect": "ci-failure-repair", "reason": "not created by local LLM"})
            return actions

        expected_head = str(pr_data.get("head", {}).get("sha") or "")

        def trace_base_update(result: str) -> None:
            descriptions = {
                "skipped": f"Skipped base branch update for PR #{pr_number}",
                "pushed": f"Pushed updated branch for PR #{pr_number}",
                "up_to_date": f"PR #{pr_number} is up to date",
                "applied_unconfirmed": f"Applied base update for PR #{pr_number}; publication evidence is incomplete",
                "delegated": f"Delegated base update for PR #{pr_number}; evidence is pending",
                "deferred": f"Deferred base update for PR #{pr_number}",
                "refused": f"Base update was refused for PR #{pr_number}",
                "quality_refused": f"Base update failed quality checks for PR #{pr_number}",
                "failed": f"Base update failed for PR #{pr_number}",
            }
            get_trace_logger().log(
                "Update Base",
                descriptions[result],
                item_type="pr",
                item_number=pr_number,
                details={"result": result},
            )

        # A previously observed failure is evidence for the original thread.
        # Ordinary checks and all other providers retain exact-head authority.
        def repair_authority(client: Any, repository: str, number: int, head: str):
            if publication.recovered_origin and publication.evidence and publication.evidence.head_sha != watched_head and github_checks.observation:
                from .ci_repair_authority import CIRepairAuthority, evaluate_ci_repair_snapshot

                allowed, reason = evaluate_ci_repair_snapshot(github_checks.observation)
                return contextlib.nullcontext(CIRepairAuthority(allowed, reason, watched_head, github_checks.observation))
            return current_ci_failure_authority(client, repository, number, head, recovery_policies=getattr(config, "CI_CANCELLATION_RECOVERY", ()))

        if publication.recovered_origin and publication.evidence:
            expected_head = publication.evidence.head_sha
            pr_data = {**pr_data, "head": {**pr_data["head"], "sha": expected_head}}
        local_request = LocalCIRepairRequest(
            repository=repo_name,
            pr_number=pr_number,
            expected_head=expected_head,
            branch_name=pr_branch_name,
            already_checked_out=already_on_pr_branch,
            failed_checks=tuple(failed_checks),
            config=config,
            github_client=github_client,
        )
        local_ports = LocalCIRepairPorts(
            authority=repair_authority,
            prepare_branch=lambda: _checkout_pr_branch(repo_name, pr_data, config, perform_checkout=False),
            branch_context=BranchManager,
            automatic_fix_enabled=lambda: _is_automatic_test_fix_enabled(config, repo_name),
            update_base=lambda: _update_with_base_branch(repo_name, pr_data, config, github_client=github_client),
            summarize_checks=lambda checks: _create_github_action_log_summary(repo_name, config, list(checks), github_client=github_client),
            read_logs=lambda checks: _get_github_actions_logs(repo_name, config, list(checks), pr_data, github_client=github_client),
            correction=_local_ci_correction_ports(repo_name, pr_data, config, github_client=github_client),
            extract_failed_tests=extract_all_failed_tests,
            trace_base_update=trace_base_update,
            admit=lambda authority: _offer_selected_local_pr_repair(
                repo_name,
                pr_data,
                RepairKind.CI_FAILURE,
                github_client,
                ci_authority=authority,
                selected_publication=publication,
                explicit_local_checkout=already_on_pr_branch,
                failed_checks=tuple(failed_checks),
            ),
        )
        repair_result = _dispatch_local_ci_failure_repair(
            repo_name,
            pr_data,
            lambda: execute_local_ci_repair(local_request, local_ports),
        )
        actions.extend(repair_result.actions)
        actions.repair_result = repair_result
        actions.repair_attempt_started = repair_result.attempt_started is True
        actions.resulting_head = repair_result.resulting_head
        actions.synchronized = repair_result.synchronized if repair_result.synchronization_state is RepairFactState.AVAILABLE else None
        actions.quota_deferred = repair_result.disposition is RepairDisposition.DEFERRED
        actions.retry_not_before = repair_result.retry_not_before

        if repair_result.disposition is RepairDisposition.QUALITY_REFUSED and not config.review_without_merge_pr_url:
            _require_pr_automation(github_client, repo_name, pr_number)
            actions.append(f"LLM determined merge would degrade code quality for PR #{pr_number}, closing PR without merge")
            try:
                client = GitHubClient.get_instance()
                close_comment = "Auto-Coder: Closing PR because LLM determined merge would degrade code quality. The linked issue(s) have been reopened with incremented attempt count."
                client.close_pr(repo_name, pr_number, close_comment)
                _remove_reviewer_sessions_for_closed_pr(repo_name, pr_number)
                actions.append(f"Closed PR #{pr_number} without merging")
            except Exception as e:
                logger.error(f"Failed to close PR #{pr_number}: {e}")
                actions.append(f"Error closing PR #{pr_number}: {e}")
            return actions
        if repair_result.disposition is RepairDisposition.FAILED and processing_status is not None:
            processing_status.outcome = PRProcessingOutcome.FAILED
            processing_status.error = repair_result.reason
        elif repair_result.disposition is RepairDisposition.DEFERRED and processing_status is not None:
            processing_status.outcome = PRProcessingOutcome.DEFERRED
            processing_status.error = None
            processing_status.retry_not_before = repair_result.retry_not_before
        return actions

    except PRAutomationRefused as exc:
        decision = exc.decision
        actions.append(decision.reason)
        if not decision.blocked:
            actions.retry_not_before = time.time() + 60
        if processing_status is not None:
            processing_status.outcome = PRProcessingOutcome.BLOCKED if decision.blocked else PRProcessingOutcome.DEFERRED
            processing_status.target_reason = decision.reason
            processing_status.retry_not_before = actions.retry_not_before
    except Exception as e:
        diagnostic = f"Error handling PR merge for PR #{pr_number}: {e}"
        actions.append(diagnostic)
        if processing_status is not None:
            processing_status.error = str(e)
            processing_status.outcome = PRProcessingOutcome.FAILED

    finally:
        # Finalize only this attempt after publication/merge decisions and all
        # owned worktree cleanup, while its admission lease is still held.
        if review_runtime.decision_attempt_repository is not None and review_runtime.active_attempt_id:
            try:
                finish = review_runtime.decision_attempt_repository.finish
                if review_runtime.closure_review is None:
                    finish(review_runtime.active_attempt_id, review_runtime.active_attempt_status)
                else:
                    finish(review_runtime.active_attempt_id, review_runtime.active_attempt_status, closure_review=review_runtime.closure_review)
            except Exception as e:
                logger.error(f"Failed to finalize adversarial-validation attempt {review_runtime.active_attempt_id}: {e}")
                if processing_status is not None:
                    processing_status.error = str(e)
                    processing_status.outcome = PRProcessingOutcome.FAILED
            finally:
                review_runtime.admission.close()
        else:
            review_runtime.admission.close()

    return actions


@serialize_checkout
def _checkout_pr_branch(repo_name: str, pr_data: Dict[str, Any], config: AutomationConfig, perform_checkout: bool = True) -> bool:
    """Checkout the PR branch for local testing.

    If config.FORCE_CLEAN_BEFORE_CHECKOUT is True, forcefully discard any local changes
    before checkout (git reset --hard + git clean -fd).
    """
    pr_number = pr_data["number"]

    try:
        # Step 1: Optionally reset any local changes and clean untracked files
        if config.FORCE_CLEAN_BEFORE_CHECKOUT:
            log_action(f"Forcefully cleaning workspace before checkout PR #{pr_number}")

            # Reset any staged/unstaged changes
            reset_result = cmd.run_command(["git", "reset", "--hard", "HEAD"])
            if not reset_result.success:
                log_action(
                    f"Warning: git reset failed for PR #{pr_number}",
                    False,
                    reset_result.stderr,
                )

            # Clean untracked files and directories
            clean_result = cmd.run_command(["git", "clean", "-fd"])
            if not clean_result.success:
                log_action(
                    f"Warning: git clean failed for PR #{pr_number}",
                    False,
                    clean_result.stderr,
                )

        # Step 2: Try manual fetch and checkout (fallback is redundant now but keeps logic similar)
        log_action(f"Direct checkout failed for PR #{pr_number}, trying alternative approach", False)
        return _force_checkout_pr_manually(repo_name, pr_data, config, perform_checkout)

    except Exception as e:
        logger.error(f"Error checking out PR #{pr_number}: {e}")
        return False


@serialize_checkout
def _force_checkout_pr_manually(repo_name: str, pr_data: Dict[str, Any], config: AutomationConfig, perform_checkout: bool = True) -> bool:
    """Manually fetch and checkout PR branch as fallback."""
    pr_number = pr_data["number"]

    try:
        # Get PR branch information from PR data
        branch_name = pr_data.get("head_branch") or pr_data.get("head", {}).get("ref")
        if not branch_name:
            log_action(f"Cannot determine branch name for PR #{pr_number}", False, "No head.ref in PR data")
            return False

        log_action(f"Attempting manual checkout of branch '{branch_name}' for PR #{pr_number}")

        # Clean up any existing merge conflicts before checkout
        log_action(f"Cleaning up workspace before checkout PR #{pr_number}")

        # Abort any ongoing merge
        abort_result = cmd.run_command(["git", "merge", "--abort"])
        # Ignore errors - there might not be a merge in progress

        # Reset any staged/unstaged changes
        reset_result = cmd.run_command(["git", "reset", "--hard", "HEAD"])
        if not reset_result.success:
            log_action(f"Warning: git reset failed for PR #{pr_number}", False, reset_result.stderr)

        # Clean untracked files and directories
        clean_result = cmd.run_command(["git", "clean", "-fd"])
        if not clean_result.success:
            log_action(f"Warning: git clean failed for PR #{pr_number}", False, clean_result.stderr)

        # Fetch the PR branch directly
        fetch_result = cmd.run_command(["git", "fetch", "origin", f"{branch_name}:{branch_name}"])
        if not fetch_result.success:
            # Try fetching from pull request ref
            fetch_result = cmd.run_command(["git", "fetch", "origin", f"pull/{pr_number}/head"])
            if not fetch_result.success:
                log_action(f"Failed to fetch PR #{pr_number} branch", False, fetch_result.stderr)
                return False

        # Checkout the branch
        if perform_checkout:
            checkout_result = cmd.run_command(["git", "checkout", branch_name])
            if not checkout_result.success:
                # If branch doesn't exist locally, checkout from fetched ref
                checkout_result = cmd.run_command(["git", "checkout", "-b", branch_name, "FETCH_HEAD"])

                if not checkout_result.success:
                    log_action(
                        f"Failed to checkout branch '{branch_name}' for PR #{pr_number}",
                        False,
                        checkout_result.stderr,
                    )
                    return False
        else:
            # If not checking out, ensure the branch exists/updates from the fetched head
            # If we fetched to branch_name:branch_name, it's already updated.
            # If we fetched to FETCH_HEAD (fallback), we need to update/create the local branch.
            if not fetch_result.success and "FETCH_HEAD" in str(fetch_result.stdout or ""):
                # This logic is tricky because we rely on previous fetch_result variable which might be from branch:branch attempt.
                pass

            # The structure above tries branch:branch first.
            # checks: fetch_result = ... branch:branch
            # if not fetch_result.success: fetch_result = ... pull/N/head

            # Re-evaluating fetch logic to account for perform_checkout=False
            pass

        # NOTE: The block above was complex. Re-implementing clearer logic for finish.

        if not perform_checkout:
            # Logic to ensure branch ref exists if we fetched to FETCH_HEAD
            # If branch:branch succeeded, the branch ref is updated.
            # If pull/N/head succeeded, we need to create/update local branch ptr.

            # We can't easily know which path succeeded without checking return codes or logic flow.
            # But we know at least one Fetch Succeeded if we reached here (wait, we didn't check success properly in original code flow?
            # Original code: if not fetch (branch:branch): if not fetch (pull): return False.
            # So if we are here, we fetched successfully.

            # If branch:branch failed, we used pull/N/head.
            # So we verify if branch exists?

            verify = cmd.run_command(["git", "rev-parse", "--verify", branch_name])
            if not verify.success:
                # It must have been the FETCH_HEAD case or branch didn't exist before.
                # Create/Update it.
                cmd.run_command(["git", "branch", "-f", branch_name, "FETCH_HEAD"])
            return True

        checkout_result = cmd.run_command(["git", "checkout", branch_name])
        if not checkout_result.success:
            # If branch doesn't exist locally, checkout from fetched ref
            checkout_result = cmd.run_command(["git", "checkout", "-b", branch_name, "FETCH_HEAD"])

            if not checkout_result.success:
                log_action(
                    f"Failed to checkout branch '{branch_name}' for PR #{pr_number}",
                    False,
                    checkout_result.stderr,
                )
                return False

        log_action(f"Successfully manually checked out PR #{pr_number}")
        return True

    except Exception as e:
        logger.error(f"Error manually checking out PR #{pr_number}: {e}")
        return False


def _update_with_base_branch(
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    github_client: Optional[Any] = None,
) -> PRActionList:
    """Run the selected base update through the bounded execution service."""
    base_ref = pr_data.get("base_branch") or pr_data.get("base", {}).get("ref") or config.MAIN_BRANCH
    request = BaseUpdateExecutionRequest(
        repository=repo_name,
        pr_number=int(pr_data["number"]),
        expected_head=str(pr_data.get("head", {}).get("sha") or pr_data.get("head_sha") or ""),
        base_ref=str(base_ref),
        origin="optional-base-update",
    )
    service = BaseUpdateConflictExecutionService()

    result = service.execute_base_update(request, pr_data, config, github_client)
    actions = PRActionList(result.actions)
    actions.repair_result = result.repair
    actions.quota_deferred = result.quota_deferred
    actions.retry_not_before = result.retry_not_before
    return actions


_CODEX_TASK_URL_PATTERN = re.compile(
    r"(?:chatgpt\.com|chat\.openai\.com|[^\s/]+)/(?:remote|codex/(?:cloud/)?tasks)/(task_[a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)


def _extract_session_id_candidates(pr_body: str) -> List[Tuple[str, str]]:
    """Extract candidate (pattern_name, session_id) pairs in order of priority.

    Looks for patterns like:
    - Pattern 1: Session ID: abc123 / Session: abc123
    - Pattern 2: URLs with session parameters (?session=abc123)
    - Pattern 3a: Claude Routine session URLs (claude.ai/code/...)
    - Pattern 3b: GitHub PR URLs (github.com/.../pull/...)
    - Pattern 3c: Codex Cloud task URLs (chatgpt.com/remote/... and historical routes)
    - Pattern 6: Standalone session IDs starting with session_
    - Pattern 7: Standalone Codex task IDs (task_e_...)

    Args:
        pr_body: PR description/body text

    Returns:
        List of (pattern_name, session_id) tuples in priority order
    """
    if not pr_body:
        return []

    # Retired URLs must not yield generic session or task tokens either.
    pr_body = re.sub(r"(?:https?://)?jules\.google\.com/(?:session|task)/[^\s)\]>]+", "", pr_body, flags=re.IGNORECASE)
    candidates: List[Tuple[str, str]] = []
    seen: set = set()

    def _add(p_name: str, sid: Optional[str]) -> None:
        if sid and sid not in seen:
            seen.add(sid)
            candidates.append((p_name, sid))

    # Pattern 1: Look for "Session ID:" or "Session:" followed by the session ID
    session_pattern = r"(?:session\s*id:|session:)\s*(.+?)(?:\n|$)"
    match = re.search(session_pattern, pr_body, re.IGNORECASE)
    if match:
        session_id = match.group(1).strip()
        github_url_in_session = re.search(r"https?://github\.com/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+/pull/\d+", session_id)
        if github_url_in_session:
            _add("Pattern 1 (URL)", github_url_in_session.group(0))
        else:
            _add("Pattern 1", session_id)

    # Pattern 2: Look for URLs that might contain session IDs
    url_session_pattern = r"(?:session(?:_id)?=)([a-zA-Z0-9-_]+)"
    match = re.search(url_session_pattern, pr_body, re.IGNORECASE)
    if match:
        _add("Pattern 2", match.group(1).strip())

    # Pattern 3a: Look for Claude Routine session URLs (e.g., https://claude.ai/code/session_01HJKLMNOPQRSTUVWXYZ)
    claude_session_url_pattern = r"claude\.ai/code/([a-zA-Z0-9-_]+)"
    match = re.search(claude_session_url_pattern, pr_body)
    if match:
        _add("Pattern 3a (Claude Session URL)", match.group(1).strip())

    # Pattern 3b: Look for GitHub PR URLs (e.g., https://github.com/owner/repo/pull/123)
    github_url_pattern = r"https?://github\.com/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+/pull/\d+"
    match = re.search(github_url_pattern, pr_body)
    if match:
        _add("Pattern 3b (GitHub PR URL)", match.group(0).strip())

    # Pattern 3c: Look for current and historical Codex Cloud task URLs.
    match = _CODEX_TASK_URL_PATTERN.search(pr_body)
    if match:
        _add("Pattern 3c (Codex Task URL)", match.group(1).strip())

    # Pattern 6: Look for standalone session IDs starting with "session_"
    session_prefix_pattern = r"\b(session_(?!id\b)[a-zA-Z0-9-_]+)\b"
    match = re.search(session_prefix_pattern, pr_body)
    if match:
        _add("Pattern 6 (session_ prefix)", match.group(1).strip())

    # Pattern 7: Look for standalone Codex task IDs (e.g., task_e_...)
    codex_task_pattern = r"\b(task_[a-zA-Z0-9_-]+)\b"
    match = re.search(codex_task_pattern, pr_body)
    if match:
        _add("Pattern 7 (Codex task_ prefix)", match.group(1).strip())

    return candidates


def _extract_session_id_from_pr_body(pr_body: str) -> Optional[str]:
    """Extract Session ID from PR body by looking for session links.

    Looks for patterns like:
    - Session ID: abc123
    - Session: abc123
    - GitHub PR URL: https://github.com/owner/repo/pull/123
    - URLs with session parameters

    Args:
        pr_body: PR description/body text

    Returns:
        Session ID if found, None otherwise
    """
    candidates = _extract_session_id_candidates(pr_body)
    if candidates:
        logger.debug(f"Found session ID {candidates[0][0]}: {candidates[0][1]}")
        return candidates[0][1]
    logger.debug("No session ID found in PR body")
    return None


def _get_attr(obj: Any, attr: str) -> Any:
    """Read `attr` from a dict or an object (GhApi returns AttrDict usually)."""
    return getattr(obj, attr, None) or (obj.get(attr) if isinstance(obj, dict) else None)


def _session_id_token_pattern(token: str) -> re.Pattern[str]:
    """Compile a whole-token matcher for `token` (no adjoining identifier chars)."""
    return re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(token) + r"(?![A-Za-z0-9_-])")


@dataclass(frozen=True)
class SessionAliasLookup:
    """Outcome of the GitHub-search alias fallback for a Claude session ID.

    `issue_number` is set only when exactly one distinct Issue verified.
    `ambiguous` distinguishes "multiple distinct Issues verified" from a
    clean "no Issue verified" (both otherwise collapse to `issue_number is
    None`): callers that publish a link from this lookup, or fall back to a
    weaker heuristic (branch name, PR title) when it comes up empty, must
    not treat an ambiguous result as a plain empty one -- REQ-003 of Issue
    #2270 forbids guessing a link for an evaluation the alias search found
    ambiguous.
    """

    issue_number: Optional[int] = None
    ambiguous: bool = False


def _find_issue_by_session_id_in_comments(repo_name: str, session_id: str, github_client: Any) -> Optional[int]:
    """Find the ordinary Issue that recorded `session_id`, via GitHub Issue search.

    Thin wrapper over `_find_issue_by_session_id_in_comments_detailed` for
    callers that don't need to distinguish "not found" from "ambiguous"
    (both collapse to None here).
    """
    return _find_issue_by_session_id_in_comments_detailed(repo_name, session_id, github_client).issue_number


def _find_issue_by_session_id_in_comments_detailed(repo_name: str, session_id: str, github_client: Any) -> SessionAliasLookup:
    """Find the ordinary Issue that recorded `session_id`, via GitHub Issue search.

    For a Claude Routine session ID, `session_<S>` and `cse_<S>` are
    lookup-equivalent (see `cloud_manager.claude_session_alias`). GitHub's
    search index can surface the Issue under only one of the two spellings
    even though they name the same session, so both spellings are searched
    (each bounded to its own first-5-results budget, so one spelling's loose
    hits cannot starve the other) and every candidate is verified against a
    fresh, authoritative Issue read before being trusted -- a search hit's
    title/snippet is not by itself qualifying evidence. See Issue #2270.

    A search or verification-read failure leaves recovery unavailable
    (`SessionAliasLookup()`, not ambiguous) rather than declaring a match
    from partial observations. Multiple distinct verified Issues make the
    lookup ambiguous (`SessionAliasLookup(ambiguous=True)`) rather than
    guessing.
    """
    spellings = [session_id]
    alt_spelling = claude_session_alias(session_id)
    if alt_spelling:
        spellings.append(alt_spelling)

    token_patterns = [_session_id_token_pattern(spelling) for spelling in spellings]

    def matches_session(text: Optional[str]) -> bool:
        if not text:
            return False
        # A token appearing only inside a retired provider URL is not
        # evidence that the Issue owns a supported Claude session.
        text = re.sub(r"(?:https?://)?jules\.google\.com/(?:session|task)/[^\s)\]>]+", "", text, flags=re.IGNORECASE)
        return any(pattern.search(text) for pattern in token_patterns)

    # Step 1: discover candidate issue numbers, each spelling bounded to its
    # own first-5-results budget, deduplicated by issue number.
    ordered_candidates: List[int] = []
    seen_numbers: Set[int] = set()
    for spelling in spellings:
        query = f"repo:{repo_name} {spelling} type:issue"
        logger.info(f"Searching for session ID '{spelling}' with query: '{query}'")
        try:
            search_results = github_client.search_issues_strict(query)
        except Exception as e:
            logger.error(f"Session ID search for '{spelling}' failed; alias recovery unavailable this run: {e}")
            return SessionAliasLookup()

        count = 0
        for issue in search_results:
            if count >= 5:
                break
            count += 1
            issue_number = _get_attr(issue, "number")
            if issue_number is None:
                continue
            issue_number = int(issue_number)
            if issue_number not in seen_numbers:
                seen_numbers.add(issue_number)
                ordered_candidates.append(issue_number)

    # Step 2: verify each candidate against a fresh, authoritative Issue read.
    qualifying: Set[int] = set()
    for issue_number in ordered_candidates:
        try:
            issue = github_client.get_issue_strict(repo_name, issue_number)
        except Exception as e:
            logger.error(f"Failed to read issue #{issue_number} from {repo_name} while verifying session alias; alias recovery unavailable this run: {e}")
            return SessionAliasLookup()

        if _get_attr(issue, "pull_request") is not None:
            # Search should already have excluded PRs (type:issue); skip defensively.
            continue

        if matches_session(_get_attr(issue, "body")):
            logger.info(f"Found session ID '{session_id}' in body of issue #{issue_number}")
            qualifying.add(issue_number)
            continue

        try:
            comments = github_client.get_issue_comments_strict(repo_name, issue_number)
        except Exception as e:
            logger.error(f"Failed to read comments for issue #{issue_number} from {repo_name} while verifying session alias; alias recovery unavailable this run: {e}")
            return SessionAliasLookup()

        for comment in comments:
            comment_body = comment.get("body") if isinstance(comment, dict) else _get_attr(comment, "body")
            if matches_session(comment_body):
                logger.info(f"Found session ID '{session_id}' in comment of issue #{issue_number}")
                qualifying.add(issue_number)
                break

    if not qualifying:
        logger.warning(f"Session ID '{session_id}' not found via search query")
        return SessionAliasLookup()
    if len(qualifying) > 1:
        logger.warning(f"Session ID '{session_id}' matched multiple distinct issues {sorted(qualifying)}; refusing ambiguous alias recovery")
        return SessionAliasLookup(ambiguous=True)

    return SessionAliasLookup(issue_number=next(iter(qualifying)))


def _is_codex_pr(pr_data: Dict[str, Any]) -> bool:
    """Check if a PR is created by Codex based on session/task URL in PR body."""
    if pr_data.get("_verified_codex_pr_origin"):
        return True
    pr_author = get_pr_author_login(pr_data) or ""
    normalized_author = pr_author.casefold()
    if normalized_author == CODEX_REVIEW_BOT_LOGIN.casefold() or normalized_author.startswith("codex"):
        return True

    pr_body = pr_data.get("body", "") or ""
    if not pr_body:
        return False

    # Check for Codex task / session URLs
    if task_ids_from_text(pr_body):
        return True
    if re.search(r"https?://(?:chatgpt\.com|chat\.openai\.com|[^\s/]+)/codex/(?:cloud/)?tasks/[a-zA-Z0-9_-]+", pr_body, re.IGNORECASE):
        return True
    if "/codex/tasks/" in pr_body or "/codex/cloud/tasks/" in pr_body:
        return True

    return False


def _is_unsafe_codex_cloud_branch(pr_data: Dict[str, Any]) -> bool:
    """Return whether a Codex Cloud PR uses a forbidden remote head identity."""
    head = pr_data.get("head") or {}
    remote_head = head.get("ref") or pr_data.get("head_branch") or ""
    return remote_head == "work" and _is_codex_pr(pr_data)


def _resolve_pr_safety_metadata(
    github_client: Any,
    repo_name: str,
    pr_data: Dict[str, Any],
    *,
    refresh: bool = True,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Return metadata sufficient for the Codex Cloud branch safety decision.

    Production clients always refresh through an uncached endpoint, even when
    caller data looks complete, because list responses can be stale. Absence or
    malformed data fails this processing pass closed. The local validation path
    exists only for lightweight clients that do not implement strict retrieval.
    """
    client = github_client or GitHubClient.get_instance()
    getter = getattr(type(client), "get_pull_request_metadata_strict", None)
    if refresh and callable(getter):
        try:
            refreshed = client.get_pull_request_metadata_strict(repo_name, int(pr_data["number"]))
            require_admitted_pr_read(repo_name, int(pr_data["number"]), refreshed)
        except Exception as exc:
            return pr_data, str(exc)
        if not isinstance(refreshed, dict):
            return pr_data, "GitHub returned malformed PR metadata"
        refreshed_head = refreshed.get("head")
        refreshed_author = refreshed.get("author", refreshed.get("user"))
        if (
            not isinstance(refreshed_head, dict)
            or not isinstance(refreshed_head.get("ref"), str)
            or "body" not in refreshed
            or not (refreshed.get("body") is None or isinstance(refreshed.get("body"), str))
            or not (isinstance(refreshed_author, str) or (isinstance(refreshed_author, dict) and isinstance(refreshed_author.get("login"), str)))
            or not isinstance(refreshed.get("state"), str)
        ):
            return pr_data, "GitHub returned incomplete PR safety metadata"
        return refreshed, None

    head = pr_data.get("head")
    head_ref = head.get("ref") if isinstance(head, dict) else None
    has_head = isinstance(head_ref, str) and bool(head_ref)
    author = pr_data.get("author", pr_data.get("user"))
    has_author = isinstance(author, str) or (isinstance(author, dict) and isinstance(author.get("login"), str))
    # Origin is irrelevant once an authoritative, non-``work`` remote head is
    # present. For ``work``, both origin-bearing REST fields must be available:
    # the task URL can identify owner-authored Cloud PRs while the author can
    # identify connector-authored PRs whose body has no URL.
    if has_head and (head_ref != "work" or ("body" in pr_data and has_author)):
        return pr_data, None

    return pr_data, "GitHub client does not support strict PR metadata lookup"


def _is_claude_pr(pr_data: Dict[str, Any]) -> bool:
    """Check if a PR is created by Claude based on session URL in PR body."""
    pr_author = get_pr_author_login(pr_data) or ""
    if pr_author.lower().startswith("claude"):
        return True

    pr_body = pr_data.get("body", "") or ""
    if not pr_body:
        return False

    # Check for Claude Routine / Code session URLs
    if re.search(r"https?://claude\.ai/code/[a-zA-Z0-9_-]+", pr_body, re.IGNORECASE) or "claude.ai/code/" in pr_body:
        return True
    if re.search(r"\bClaude session\b", pr_body, re.IGNORECASE):
        return True

    return False


def _is_codex_or_claude_pr(pr_data: Dict[str, Any]) -> bool:
    """Check if a PR is created by Codex or Claude based on session URL in PR body."""
    return _is_codex_pr(pr_data) or _is_claude_pr(pr_data)


def _find_codex_cloud_task_for_issue(
    repo_name: str,
    issue_number: int,
    github_client: Optional[Any] = None,
) -> Optional[str]:
    """Find the Codex Cloud task URL for an issue if it was processed by Codex Cloud.

    Args:
        repo_name: Repository name (owner/repo)
        issue_number: GitHub issue number
        github_client: Optional GitHub client instance

    Returns:
        Codex Cloud task URL if found, None otherwise
    """
    try:
        # 1. Check CloudManager
        cloud_manager = CloudManager(repo_name)
        session_id = cloud_manager.get_session_id(issue_number)
        if session_id:
            task_id = extract_codex_cloud_task_id(session_id)
            if task_id:
                return canonical_codex_cloud_task_url(task_id)

        # 2. Check comments on the issue if github_client is available
        if github_client:
            try:
                comments = github_client.get_issue_comments(repo_name, issue_number)
                for comment in comments:
                    comment_body = comment.get("body", "") or ""
                    # Check for direct URL in comment
                    url_match = re.search(r"(https?://[^\s]+/(?:remote|codex/(?:cloud/)?tasks)/[a-zA-Z0-9_-]+)", comment_body)
                    if url_match:
                        task_id = extract_codex_cloud_task_id(url_match.group(1))
                        if task_id:
                            return canonical_codex_cloud_task_url(task_id)

                    # Check for "Codex Cloud task ... Task ID: <id>"
                    task_match = re.search(r"Codex Cloud task.*?Task ID:\s*(task_[a-zA-Z0-9_-]+)", comment_body, re.IGNORECASE | re.DOTALL)
                    if task_match and is_valid_codex_cloud_task_id(task_match.group(1)):
                        return canonical_codex_cloud_task_url(task_match.group(1))
            except Exception as e:
                logger.debug(f"Failed to fetch comments for issue #{issue_number}: {e}")

        return None
    except Exception as e:
        logger.error(f"Error finding Codex Cloud task for issue #{issue_number}: {e}")
        return None


@dataclass(frozen=True)
class CodexTaskProjectionResult:
    """Observed outcome of projecting a durable Codex origin into a PR body."""

    status: str
    diagnostic: str
    confirmed_body: Optional[str] = None

    @property
    def confirmed(self) -> bool:
        return self.status in {"present", "updated"}


def _codex_projection_action(result: object) -> str:
    """Expose only applicable projection outcomes in general PR actions."""
    if isinstance(result, CodexTaskProjectionResult) and result.status in {
        "present",
        "updated",
        "failed",
    }:
        return result.diagnostic
    return ""


def _link_codex_cloud_pr_to_issue(
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Any,
) -> CodexTaskProjectionResult:
    """Project a verified PR-specific Codex origin into the live GitHub body.

    Args:
        repo_name: Repository name (owner/repo)
        pr_data: PR data dictionary
        github_client: GitHub client instance

    Returns:
        A result that distinguishes confirmed publication from deferral/failure.
    """
    pr_number = pr_data.get("number")
    if not isinstance(pr_number, int):
        return CodexTaskProjectionResult("deferred", "Codex task projection deferred: PR number is unavailable")

    try:
        strict_getter = getattr(type(github_client), "get_pull_request_metadata_strict", None)
        if not callable(strict_getter):
            return CodexTaskProjectionResult("unavailable", "Codex task projection unavailable: authoritative PR body reader is not supported")
        authoritative = github_client.get_pull_request_metadata_strict(repo_name, pr_number)
        require_admitted_pr_read(repo_name, pr_number, authoritative)
        if not isinstance(authoritative, dict) or authoritative.get("number") != pr_number or not isinstance(authoritative.get("body"), (str, type(None))):
            return CodexTaskProjectionResult("unavailable", "Codex task projection unavailable: authoritative PR body is malformed")

        from .issue_publication_recovery import resolve_recovered_publication_origin

        if resolve_recovered_publication_origin(repo_name, authoritative, github_client):
            return CodexTaskProjectionResult("not_applicable", "Operator-recovered local publication is not native Codex task publication")

        from .cloud_run import CloudRunRepository

        bindings = CodexPrAttributionRepository(repo_name)
        attribution = resolve_codex_pr_origin(repo_name, authoritative, CloudRunRepository(repo_name), bindings, github_client=github_client)
        origin = attribution.origin
        if attribution.disposition is not AttributionDisposition.VERIFIED or origin is None or origin.repository != repo_name or origin.pr_number != pr_number or origin.provider != "codex-cloud":
            return CodexTaskProjectionResult(
                "deferred",
                f"Codex task projection deferred: attribution is {attribution.disposition.value} ({attribution.boundary})",
            )

        pr_body = authoritative.get("body") or ""
        if origin.task_id in task_ids_from_text(pr_body):
            pr_data.update(authoritative)
            return CodexTaskProjectionResult("present", f"Confirmed Codex task link for PR #{pr_number} is already present", pr_body)

        # Re-read the durable binding at update admission. This prevents a
        # locally observed conflict or revision change from being ignored after
        # the authoritative body read above.
        admitted = bindings.get(pr_number)
        if admitted != attribution:
            return CodexTaskProjectionResult("deferred", "Codex task projection deferred: attribution changed before update admission")

        codex_url = canonical_codex_cloud_task_url(origin.task_id)
        if codex_url is None:
            return CodexTaskProjectionResult("deferred", "Codex task projection deferred: verified task ID is invalid")
        separator = "\n\n" if pr_body and not pr_body.endswith("\n") else "\n"
        new_body = f"{pr_body}{separator}{codex_url}"

        # Update PR body on GitHub
        try:
            token = getattr(github_client, "token", None)
            if vars(github_client).get("_auth_provider") is not None:
                api = github_client.api_for(repo_name, required_permissions={"pull_requests": "write"})
                owner, repo_split = repo_name.split("/")
                validate_issue_references(new_body, github_client, repo_name)
                api.pulls.update(owner, repo_split, pr_number, body=new_body)
            elif isinstance(token, str):
                api = get_ghapi_client(token)
                owner, repo_split = repo_name.split("/")
                validate_issue_references(new_body, github_client, repo_name)
                api.pulls.update(owner, repo_split, pr_number, body=new_body)
            elif hasattr(github_client, "get_repository"):
                repo = github_client.get_repository(repo_name)
                pr = repo.get_pull(pr_number)
                validate_issue_references(new_body, github_client, repo_name)
                pr.edit(body=new_body)
            else:
                token = GitHubClient.get_instance().token
                api = get_ghapi_client(token)
                owner, repo_split = repo_name.split("/")
                validate_issue_references(new_body, github_client, repo_name)
                api.pulls.update(owner, repo_split, pr_number, body=new_body)

            pr_data.update(authoritative)
            pr_data["body"] = new_body
            logger.info(f"Updated PR #{pr_number} body to include verified Codex Cloud URL: {codex_url}")
            log_action(f"Updated PR #{pr_number} body with verified Codex Cloud URL")
            return CodexTaskProjectionResult("updated", f"Confirmed Codex task link update for PR #{pr_number}", new_body)
        except Exception as e:
            logger.error(f"Failed to update PR #{pr_number} body with Codex Cloud URL: {e}")
            return CodexTaskProjectionResult("failed", f"Codex task projection failed: {type(e).__name__}: {e}")

    except DevelopmentAdmissionRefused:
        # Projection is optional in ordinary mode, but a changed scheduler
        # target must stop its caller before labels, repair or review effects.
        raise
    except Exception as e:
        logger.error(f"Error linking Codex Cloud PR #{pr_data.get('number')}: {e}")
        return CodexTaskProjectionResult("unavailable", f"Codex task projection unavailable: {type(e).__name__}: {e}")


def _is_local_llm_pr(pr_data: Dict[str, Any], controller_identity: Optional[Any] = None) -> bool:
    """Check if a PR was created by local LLM execution.

    Returns True if:
    1. The PR is not from Jules, Codex Cloud, Claude Routine, or Dependabot/bots.
    2. And either:
       - PR body contains the explicit local marker `<!-- auto-coder:local-llm -->` or `<!-- auto-coder:local -->`.
       - PR head branch matches the Auto-Coder work branch pattern (e.g. `issue-<number>`, `issue-<number>_attempt-<attempt>`, `issue-<number>/attempt-<attempt>`).
       - PR body contains standard Auto-Coder text like `This PR addresses issue #` or `Auto-Coder: Address issue #`.
    """
    if not pr_data:
        return False

    # Exclude cloud LLM PRs and dependency bots. Explicit local origin markers
    # are evaluated by the dependency classifier without recursing here.
    if _has_retired_provider_bot_origin(pr_data) or _is_codex_or_claude_pr(pr_data):
        return False
    if _is_dependabot_pr(pr_data, controller_identity):
        return False

    return _has_local_implementation_origin(pr_data)


is_local_llm_pr = _is_local_llm_pr


def _resolve_supported_provider_issue_number(repo_name: str, pr_data: Dict[str, Any], github_client: Any) -> Optional[int]:
    """Resolve a supported provider's source Issue without retired URL inference."""
    candidates = _extract_session_id_candidates(str(pr_data.get("body") or ""))
    manager = CloudManager(repo_name)
    ambiguous = False
    foreign_provider_tasks: set[str] = set()
    for pattern_name, task_id in candidates:
        if (
            pattern_name in {"Pattern 3c (Codex Task URL)", "Pattern 7 (Codex task_ prefix)"}
            or extract_codex_cloud_task_id(task_id) is not None
            or _CODEX_TASK_URL_PATTERN.search(task_id) is not None
            or re.fullmatch(r"(?:https?://[^\s/]+/(?:remote|codex/(?:cloud/)?tasks)/)?task_[a-zA-Z0-9_-]+", task_id, re.IGNORECASE)
        ):
            # The shared extractor serves multiple providers.  Preserve its
            # explicit Codex provenance instead of allowing a Claude-authored
            # PR to reinterpret an unrelated Codex token through Issue prose.
            foreign_provider_tasks.add(task_id)
            continue
        issues = manager.get_issues_by_session(task_id)
        supported_issues = tuple(issue_number for issue_number in issues if (binding := manager.get_binding(issue_number)) is not None and binding.provider == "claude-routine")
        if len(issues) > 1 and supported_issues:
            ambiguous = True
            continue
        if issues and not supported_issues:
            # A durable binding owned by a retired or different provider is
            # negative provenance.  Do not let a later prose search reinterpret
            # that same token as Claude ownership.
            foreign_provider_tasks.add(task_id)
            continue
        if supported_issues:
            issue_number = supported_issues[0]
            pr_data["_provider_task_id"] = task_id
            return issue_number
    if ambiguous:
        return None
    for _, task_id in candidates:
        if task_id in foreign_provider_tasks:
            continue
        if task_id.casefold() in {"true", "false", "none", "null"} or len(task_id) < 4:
            continue
        lookup = _find_issue_by_session_id_in_comments_detailed(repo_name, task_id, github_client)
        if lookup.ambiguous:
            return None
        if lookup.issue_number:
            pr_data["_provider_task_id"] = task_id
            return lookup.issue_number
    return None


def _update_supported_provider_pr_body(repo_name: str, pr_data: Dict[str, Any], issue_number: int, github_client: Any) -> bool:
    """Add a source-Issue closing reference for a verified supported binding."""
    pr_number = int(pr_data["number"])
    body = str(pr_data.get("body") or "")
    if issue_number in extract_linked_issues_from_pr_body(body):
        return True
    separator = "\n\n" if body and not body.endswith("\n") else "\n"
    new_body = f"{body}{separator}close #{issue_number}\n\nRelated issue: https://github.com/{repo_name}/issues/{issue_number}"
    try:
        validate_issue_references(new_body, github_client, repo_name)
        if getattr(github_client, "_auth_provider", None) is not None:
            api = github_client.api_for(repo_name, required_permissions={"pull_requests": "write"})
            owner, repository = repo_name.split("/")
            api.pulls.update(owner, repository, pr_number, body=new_body)
        elif hasattr(github_client, "get_repository"):
            github_client.get_repository(repo_name).get_pull(pr_number).edit(body=new_body)
        else:
            token = getattr(github_client, "token", None) or GitHubClient.get_instance().token
            owner, repository = repo_name.split("/")
            get_ghapi_client(token).pulls.update(owner, repository, pr_number, body=new_body)
    except Exception as exc:
        logger.error(f"Failed to update supported-provider PR #{pr_number} body: {exc}")
        return False
    pr_data["body"] = new_body
    return True


def _link_supported_provider_pr_to_issue(repo_name: str, pr_data: Dict[str, Any], github_client: Any) -> bool:
    """Recover Claude Routine Issue attribution without accepting Jules prose."""
    if not _is_claude_pr(pr_data):
        return True
    issue_number = _resolve_supported_provider_issue_number(repo_name, pr_data, github_client)
    if issue_number is None:
        return False
    return _update_supported_provider_pr_body(repo_name, pr_data, issue_number, github_client)


def _confirmed_merge_commit_sha(repo_name: str, pr_number: int) -> str:
    """Return only the merge result correlated by the durable operation receipt."""
    from .merge_operation_state import EffectName, EffectState, MergeOperationIdentity, OperationStatus, get_merge_operation_store

    operation = get_merge_operation_store().get(MergeOperationIdentity("https://api.github.com", repo_name, pr_number))
    if operation is None or operation.status is not OperationStatus.MERGE_CONFIRMED:
        return ""
    effect = operation.effect(EffectName.MERGE)
    if effect.state is not EffectState.CONFIRMED_COMPLETE or effect.receipt is None:
        return ""
    return effect.receipt.merge_commit_sha


def _close_linked_issues(
    repo_name: str,
    pr_number: int,
    github_client: Optional[Any] = None,
    *,
    confirmed_merge_commit_sha: Optional[str] = None,
    resume_only: bool = False,
) -> None:
    """Finish linked-Issue closure through a durable notification fence."""
    from .linked_issue_closure import CloseState, LinkedIssueClosureStore, NotificationState, native_comment_receipt

    try:
        client = github_client or GitHubClient.get_instance()
        owner, repo = repo_name.split("/")
        read_api = client.api_for(repo_name, required_permissions={"pull_requests": "read"}, extra_headers={"Cache-Control": "no-cache"})
        write_api = client.api_for(repo_name, required_permissions={"issues": "write"})
        try:
            pr_info = read_api.pulls.get(owner, repo, pr_number)
            pr_body = pr_info.get("body", "") or ""
            observed_merge_sha = str(pr_info.get("merge_commit_sha") or "")
        except Exception as e:
            logger.debug(f"Could not retrieve PR #{pr_number} body for issue linking: {e}")
            return
        merge_commit_sha = confirmed_merge_commit_sha or _confirmed_merge_commit_sha(repo_name, pr_number)
        if not merge_commit_sha:
            logger.warning(f"Confirmed merge receipt for PR #{pr_number} has no merge commit SHA; skipping linked-Issue effects")
            return
        if pr_info.get("merged") is not True or observed_merge_sha != merge_commit_sha:
            logger.warning(f"Fresh PR state for #{pr_number} does not corroborate confirmed merge {merge_commit_sha}; skipping linked-Issue effects")
            return

        linked_issues = extract_linked_issues_from_pr_body(pr_body)
        binding_result = WorkflowPrBindingRepository(repo_name).get_by_pr(pr_number)
        if binding_result.disposition is WorkflowBindingDisposition.CONFIRMED and binding_result.binding is not None:
            from .issue_destination import require_pr_destination

            role = binding_result.binding
            for issue in role.closing_members:
                require_pr_destination(client, repo_name, issue, pr_number, role.target_branch, head_ref=role.head_ref, head_repository=role.head_repository, observed=pr_info, role=role)
            linked_issues = [issue for issue in linked_issues if issue in set(binding_result.binding.closing_members)]
        elif binding_result.disposition is not WorkflowBindingDisposition.NOT_FOUND:
            logger.warning(f"Managed binding for PR #{pr_number} is not authoritatively readable; skipping Issue closure")
            return

        store = LinkedIssueClosureStore()
        if resume_only:
            pending = store.pending(repo_name).get((pr_number, merge_commit_sha), set())
            linked_issues = [issue for issue in linked_issues if issue in pending]
        identity = getattr(client, "get_authenticated_controller_identity", lambda: None)()
        sender_login = str(getattr(identity, "login", "") or "")
        for issue_num in linked_issues:
            body = f"Closed by PR #{pr_number}"
            try:
                record = store.get(repo_name, pr_number, merge_commit_sha, issue_num)
                if record.state is NotificationState.DELIVERY_UNKNOWN and sender_login:
                    try:
                        comments = client.get_issue_comments_strict(repo_name, issue_num)
                        receipt = native_comment_receipt(comments, body, sender_login, repo_name, issue_num, getattr(identity, "account_id", None))
                        if receipt:
                            store.record_delivery(repo_name, pr_number, merge_commit_sha, issue_num, receipt)
                            record = store.get(repo_name, pr_number, merge_commit_sha, issue_num)
                    except Exception as exc:
                        logger.warning(f"Could not reconcile closure notification for issue #{issue_num}: {exc}")
                if not resume_only and record.state is NotificationState.NOT_ATTEMPTED and store.reserve_notification(repo_name, pr_number, merge_commit_sha, issue_num):
                    try:
                        response = write_api.issues.create_comment(owner, repo, issue_num, body=body)
                        receipt = str(response.get("id") or "") if isinstance(response, dict) else ""
                        if receipt:
                            store.record_delivery(repo_name, pr_number, merge_commit_sha, issue_num, receipt)
                    except Exception as exc:
                        logger.warning(f"Closure notification for issue #{issue_num} has uncertain delivery: {exc}")
                record = store.get(repo_name, pr_number, merge_commit_sha, issue_num)
                if record.close_state is CloseState.DELIVERY_UNKNOWN:
                    try:
                        issue = write_api.issues.get(owner, repo, issue_num)
                        if isinstance(issue, dict) and issue.get("state") == "closed":
                            store.record_closed(repo_name, pr_number, merge_commit_sha, issue_num)
                        elif isinstance(issue, dict) and issue.get("state") == "open":
                            store.release_close(repo_name, pr_number, merge_commit_sha, issue_num)
                    except Exception as exc:
                        logger.warning(f"Could not reconcile Issue #{issue_num} close delivery: {exc}")
                record = store.get(repo_name, pr_number, merge_commit_sha, issue_num)
                if record.close_state is CloseState.OUTSTANDING and store.reserve_close(repo_name, pr_number, merge_commit_sha, issue_num):
                    try:
                        write_api.issues.update(owner, repo, issue_num, state="closed")
                        store.record_closed(repo_name, pr_number, merge_commit_sha, issue_num)
                    except Exception as exc:
                        logger.warning(f"Issue #{issue_num} close delivery is uncertain: {exc}")
                record = store.get(repo_name, pr_number, merge_commit_sha, issue_num)
                if record.issue_closed:
                    logger.info(f"Closed issue #{issue_num} linked from PR #{pr_number}")
                    log_action(f"Closed issue #{issue_num} (linked from PR #{pr_number})")
                else:
                    logger.warning(f"Issue #{issue_num} linked from PR #{pr_number} still has unfinished close delivery")
            except Exception as exc:
                logger.warning(f"Error closing issue #{issue_num}: {exc}")
    except Exception as exc:
        logger.warning(f"Error processing linked issues for PR #{pr_number}: {exc}")


def _resolve_codex_cloud_task_id(
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Optional[Any] = None,
) -> Optional[str]:
    """Resolve the Codex Cloud task associated with a pull request."""
    pr_body = pr_data.get("body", "") or ""

    task_id = extract_codex_cloud_task_id(pr_data.get("_codex_task_id"))

    if not task_id:
        task_id = extract_codex_cloud_task_id(pr_body)

    if not task_id:
        for issue_num in extract_linked_issues_from_pr_body(pr_body):
            found_url = _find_codex_cloud_task_for_issue(repo_name, issue_num, github_client)
            if found_url:
                task_id = extract_codex_cloud_task_id(found_url)
                if task_id:
                    break

    return task_id


def _resolve_cloud_conflict_origin(
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Optional[Any] = None,
) -> Optional[Tuple[Any, str]]:
    """Return the capable client and existing task ID that originated a PR."""
    guarded = _resolve_cloud_task_origin(repo_name, pr_data, github_client)
    if _draft_pr_repair_authority.get() is not None:
        if guarded.origin is not None and guarded.origin.provider in {"codex-cloud", "claude-routine"}:
            return guarded.origin.client, guarded.origin.task_id
        return None
    if guarded.origin is not None and guarded.origin.attribution_token:
        return guarded.origin.client, guarded.origin.task_id
    if "Codex PR attribution is" in guarded.reason:
        logger.warning(f"Conflict repair blocked for PR #{pr_data.get('number')}: {guarded.reason}")
        return None
    issue_numbers = _resolve_pr_issue_numbers(repo_name, pr_data, github_client)
    explicitly_linked_issue_numbers = extract_linked_issues_from_pr_body(pr_data.get("body", "") or "")
    manager = CloudManager(repo_name)

    def claude_client(task_id: str) -> Optional[Any]:
        """Reconstruct a Claude transport from durable task ownership."""
        # Only explicit PR-to-issue links are authoritative here. ``issue_numbers``
        # can also contain a first-match reverse lookup from a session URL, which
        # must not break a tie between duplicate provider task identifiers.
        bindings = [manager.get_binding(number) for number in explicitly_linked_issue_numbers]
        matching = {binding for binding in bindings if binding is not None and binding.provider == "claude-routine" and binding.task_id == task_id}
        if len(matching) > 1:
            return None
        persisted = manager.get_bindings_for_task("claude-routine", task_id)
        if not matching and len(persisted) > 1:
            return None
        binding = matching.pop() if matching else (persisted[0] if persisted else None)
        backend_name = binding.backend_name if binding else "claude-routine"

        from .cloud_task_engine import CloudTaskEngine

        return CloudTaskEngine().get_client_for_provider("claude-routine", repo_name, backend_name=backend_name)

    # CloudRun is the lifecycle's authoritative implementation association.
    # Consult it before heuristics based on an author name or PR body, because
    # provider-created PRs do not consistently retain those presentation cues.
    try:
        from .cloud_run import CloudRunRepository

        pr_number = int(pr_data["number"])
        repository = CloudRunRepository(repo_name)
        associated_runs = [run for issue_number in issue_numbers for run in repository.list_for_issue(issue_number) if pr_number in run.pull_request_numbers]
        if associated_runs:
            run = max(associated_runs, key=lambda candidate: candidate.attempt)
            if run.provider == "codex-cloud":
                from .codex_cloud_client import CodexCloudClient

                return CodexCloudClient(repo_name=repo_name), run.task_id
            if run.provider == "claude-routine":
                client = claude_client(run.task_id)
                return (client, run.task_id) if client else None
            logger.warning(f"Cloud run provider '{run.provider}' does not support PR conflict follow-up")
            return None
    except (KeyError, TypeError, ValueError, OSError) as exc:
        logger.warning(f"Could not resolve authoritative cloud run for PR #{pr_data.get('number')}: {exc}")

    if _is_codex_pr(pr_data):
        task_id = _resolve_codex_cloud_task_id(repo_name, pr_data, github_client)
        if task_id:
            from .codex_cloud_client import CodexCloudClient

            return CodexCloudClient(repo_name=repo_name), task_id

    if _is_claude_pr(pr_data):
        task_id = pr_data.get("_jules_session_id") or _extract_session_id_from_pr_body(pr_data.get("body", "") or "")
        if not task_id:
            for issue_number in extract_linked_issues_from_pr_body(pr_data.get("body", "") or ""):
                binding = manager.get_binding(issue_number)
                if binding and binding.provider == "claude-routine":
                    task_id = binding.task_id
                    break
        if task_id and not task_id.startswith("http"):
            client = claude_client(task_id)
            return (client, task_id) if client else None

    return None


def _cloud_conflict_state_path(repo_name: str) -> Path:
    """Return the durable deduplication state path for cloud conflict work."""
    return Path.home() / ".auto-coder" / repo_name / "cloud_conflict_repairs.json"


def _record_cloud_conflict_deliveries(state_path: Path, delivered: dict[str, CloudConflictDeliveryRecord]) -> None:
    """Atomically persist conflict delivery reservations and receipts."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = state_path.with_suffix(f"{state_path.suffix}.{os.getpid()}.tmp")
    serialized = {fingerprint: {"task_id": record.task_id, "status": record.status, **({"logical_identity": record.logical_identity} if record.logical_identity else {})} for fingerprint, record in delivered.items()}
    temporary.write_text(json.dumps(serialized, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temporary, state_path)


def _load_cloud_conflict_deliveries(state_path: Path) -> dict[str, CloudConflictDeliveryRecord]:
    """Load and validate durable cloud conflict delivery state."""
    if not state_path.exists():
        return {}
    loaded = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("delivery state is not a JSON object")

    records: dict[str, CloudConflictDeliveryRecord] = {}
    for fingerprint, value in loaded.items():
        if not isinstance(fingerprint, str) or not isinstance(value, dict):
            raise ValueError("delivery state contains an invalid record")
        task_id = value.get("task_id")
        status = value.get("status")
        logical_identity = value.get("logical_identity", "")
        if not isinstance(task_id, str) or status not in {"pending", "confirmed"} or not isinstance(logical_identity, str):
            raise ValueError("delivery state contains an invalid record")
        records[fingerprint] = CloudConflictDeliveryRecord(task_id=task_id, status=status, logical_identity=logical_identity)
    return records


def _report_cloud_conflict_followup(
    github_client: Optional[Any],
    repo_name: str,
    pr_number: int,
    task_id: str,
    head_sha: str,
    base_state: str,
) -> bool:
    """Publish one durable, delivery-specific receipt without affecting delivery state."""
    if github_client is None:
        return False
    identity = f"{repo_name}#{pr_number}:{task_id}:{head_sha}:{base_state}:merge-conflict-repair"
    marker = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    body = "\n".join(
        (
            f"<!-- {CLOUD_CONFLICT_FOLLOWUP_MARKER_PREFIX}{marker} -->",
            "🤖 Auto-Coder: Codex Cloud accepted a merge-conflict-repair follow-up " f"for PR #{pr_number} at head `{head_sha}` (base revision `{base_state}`) " f"on task `{task_id}`.",
        )
    )
    return _add_unique_pr_comment(github_client, repo_name, pr_number, body)


def _cloud_review_repair_state_path(repo_name: str) -> Path:
    """Return the durable deduplication state path for Codex review work."""
    return Path.home() / ".auto-coder" / repo_name / "cloud_review_repairs.json"


def _review_feedback_identity(prefix: str, thread: ReviewThread, comment_index: int) -> str:
    """Identify one review finding independently of its wording and PR head."""
    comment = thread.comments[comment_index]
    anchor = f"comment:{comment.database_id}" if comment.database_id is not None else f"thread:{thread.id}:comment:{comment_index}"
    return prefix + hashlib.sha256(anchor.encode("utf-8")).hexdigest()


def _cloud_task_remediation_token(client: Any, task_id: str, feedback_identity: str = "") -> str:
    """Return durable evidence that the owning task completed later activity."""
    from .cloud_task_client_base import CloudTask, CloudTaskState

    completed_turn_observer = getattr(type(client), "get_completed_followup_remediation_turn", None)
    if feedback_identity and callable(completed_turn_observer):
        try:
            completed_turn = completed_turn_observer(client, task_id, feedback_identity)
        except Exception as exc:
            logger.warning(f"Could not inspect cloud task '{task_id}' completed follow-up turn: {exc}")
            return ""
        if not isinstance(completed_turn, str) or not completed_turn:
            return ""
        return hashlib.sha256(f"{task_id}\ncompleted_assistant_turn:{completed_turn}".encode("utf-8")).hexdigest()

    try:
        task = client.get_task(task_id)
    except Exception as exc:
        logger.warning(f"Could not inspect cloud task '{task_id}' remediation activity: {exc}")
        return ""
    if not isinstance(task, CloudTask) or task.state not in {CloudTaskState.COMPLETED, CloudTaskState.FAILED, CloudTaskState.PAUSED}:
        return ""
    activity = task.updated_at.isoformat() if task.updated_at is not None else ""
    if not activity and isinstance(task.raw_data, dict):
        for key in ("updated_at", "updatedAt", "completed_at", "completedAt", "latest_turn_id", "latestTurnId"):
            value = task.raw_data.get(key)
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                activity = f"{key}:{value}"
                break
    if not activity:
        return ""
    return hashlib.sha256(f"{task.task_id}\n{activity}".encode("utf-8")).hexdigest()


def _observe_codex_cloud_remediation_activity(repo_name: str, pr_data: Dict[str, Any], github_client: Optional[Any], *, include_review_source_baseline: bool = False) -> Optional[dict[str, str]]:
    """Snapshot completed Codex repair turns before a new validation runs."""
    resolution = _resolve_cloud_task_origin(repo_name, pr_data, github_client)
    if resolution.origin is None or resolution.origin.provider != "codex-cloud":
        return None
    observer = getattr(type(resolution.origin.client), "observe_completed_followup_remediation_turns", None)
    if not callable(observer):
        return {}
    try:
        observed = observer(resolution.origin.client, resolution.origin.task_id)
        if not isinstance(observed, dict) or not all(isinstance(key, str) and isinstance(value, str) for key, value in observed.items()):
            return {}
        snapshot = {feedback_identity: hashlib.sha256(f"{resolution.origin.task_id}\ncompleted_assistant_turn:{turn_id}".encode("utf-8")).hexdigest() if turn_id else "" for feedback_identity, turn_id in observed.items()}
        if include_review_source_baseline:
            source_observer = getattr(type(resolution.origin.client), "observe_review_source_baselines", None)
            if callable(source_observer):
                prefix = f"{repo_name}#{pr_data['number']}:codex-cloud:{resolution.origin.task_id}:"
                try:
                    baselines = source_observer(resolution.origin.client, resolution.origin.task_id, prefix)
                    snapshot.update({f"{identity}:source-baseline": baseline for identity, baseline in baselines.items()})
                except Exception as exc:
                    logger.warning(f"Could not snapshot native review source baseline: {exc}")
        return snapshot
    except Exception as exc:
        logger.warning(f"Could not snapshot Codex Cloud remediation activity before adversarial validation: {exc}")
        return {}


def _adversarial_feedback_generation_identity(feedback_identity: str, remediation_token: str, validation_report: str) -> str:
    """Identify one finding delivery within a durable remediation generation.

    Only observed terminal activity by the owning implementation task, or new
    implementer provenance evidence, advances this token. A head SHA is not
    evidence of remediation because unrelated commits can change it. Keeping
    the stable finding identity separate preserves cross-path deduplication.
    """
    provenance_match = re.search(r"<!-- auto-coder-change-provenance-evidence:v1:[a-f0-9]+ -->", validation_report)
    lifecycle_token = f"{remediation_token}\n{provenance_match.group(0) if provenance_match else ''}"
    generation = hashlib.sha256(lifecycle_token.encode("utf-8")).hexdigest()
    return f"{feedback_identity}:remediation:{generation}"


def _has_adversarial_remediation_evidence(remediation_token: str, validation_report: str) -> bool:
    """Return whether this observation proves that remediation advanced."""
    return bool(remediation_token) or bool(re.search(r"<!-- auto-coder-change-provenance-evidence:v1:[a-f0-9]+ -->", validation_report))


def _adversarial_validation_delivery_identity(feedback_identity: str, validation_report: str) -> str:
    """Identify the independent validation result authorizing a delivery."""
    marker = re.search(r"<!-- auto-coder-adversarial-validation-attempt:v1:\d+:[0-9a-f]+ -->", validation_report)
    source = marker.group(0) if marker else validation_report
    return f"{feedback_identity}:validation:{hashlib.sha256(source.encode('utf-8')).hexdigest()}"


def _adversarial_feedback_belongs_to_report(body: str, validation_report: str, thread_id: str = "") -> bool:
    """Return whether a standalone adversarial finding is represented in a report."""
    if thread_id:
        dispositions = re.findall(rf"^#### `{re.escape(thread_id)}`: (\w+)\s*$", validation_report, re.MULTILINE)
        if dispositions:
            return set(dispositions) == {"STILL_VALID"}
    blocks = [block.strip() for block in re.split(r"\n\s*\n", body) if block.strip()]
    substantive = [block for block in blocks if not block.startswith(("#", "**", "Gap identity:")) and len(block) >= 12]
    return bool(substantive) and any(block in validation_report for block in substantive)


def _adversarial_feedback_matches_request(body: str, requested_bodies: Set[str]) -> bool:
    """Match exact feedback before or after the reviewer appends its canonical identity."""
    original_body = re.sub(r"\n\nBlocker identity: `blk_[a-zA-Z0-9_-]+`$", "", body)
    return body in requested_bodies or original_body in requested_bodies or strip_review_attachment_note(original_body) in requested_bodies


def _load_delivered_review_feedback(state_path: Path) -> set[str]:
    if not state_path.exists():
        return set()
    loaded = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("delivery state is not a JSON object")
    values = loaded.get("delivered_feedback", [])
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError("delivered_feedback is not a string list")
    return set(values)


def _load_pending_review_feedback(state_path: Path) -> set[str]:
    if not state_path.exists():
        return set()
    loaded = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("delivery state is not a JSON object")
    values = loaded.get("pending_feedback", [])
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError("pending_feedback is not a string list")
    return set(values)


def _load_observed_review_feedback(state_path: Path) -> set[str]:
    """Read accepted effects that have not settled under a valid authority snapshot."""
    if not state_path.exists():
        return set()
    loaded = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("delivery state is not a JSON object")
    values = loaded.get("observed_feedback", [])
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError("observed_feedback is not a string list")
    return set(values)


def _load_review_validation_generations(state_path: Path) -> dict[str, str]:
    """Return immutable validation-to-remediation-generation associations."""
    if not state_path.exists():
        return {}
    loaded = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("delivery state is not a JSON object")
    values = loaded.get("validation_generations", {})
    if not isinstance(values, dict) or not all(isinstance(key, str) and isinstance(value, str) for key, value in values.items()):
        raise ValueError("validation_generations is not a string mapping")
    return values


def _load_review_validation_snapshots(state_path: Path) -> dict[str, dict[str, str]]:
    """Return pre-validation generation snapshots keyed by validation attempt."""
    if not state_path.exists():
        return {}
    loaded = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("delivery state is not a JSON object")
    values = loaded.get("validation_snapshots", {})
    if not isinstance(values, dict):
        raise ValueError("validation_snapshots is not an object mapping")
    snapshots: dict[str, dict[str, str]] = {}
    for identity, snapshot in values.items():
        if not isinstance(identity, str) or not isinstance(snapshot, dict) or not all(isinstance(key, str) and isinstance(value, str) for key, value in snapshot.items()):
            raise ValueError("validation_snapshots contains an invalid generation mapping")
        snapshots[identity] = snapshot
    return snapshots


def _record_review_feedback_state(
    state_path: Path,
    delivered: set[str],
    pending_additions: set[str],
    validation_generations: Optional[dict[str, str]] = None,
    validation_snapshots: Optional[dict[str, dict[str, str]]] = None,
    *,
    remove_pending: Optional[set[str]] = None,
    observed_additions: Optional[set[str]] = None,
    require_current_authority: bool = False,
) -> None:
    """Merge receipts and reservations without settling under changed authority.

    An exact ordinary no-send claim release opts into both in-lock authority
    checks even when it adds no delivery receipt.
    """
    from .pr_no_commit_recovery import review_repair_state_lock

    with review_repair_state_lock(state_path):
        # A caller's snapshot can predate another PR's confirmed POST. Receipt
        # identities are monotonic; a stale write cannot erase or re-pend them.
        previous_delivered = _load_delivered_review_feedback(state_path)
        if require_current_authority or delivered - previous_delivered:
            assert_active_controller_authority()
        delivered = delivered | previous_delivered
        observed = (_load_observed_review_feedback(state_path) | (observed_additions or set())) - delivered
        # Unseen reservations belong to other in-flight writers. Only confirmed
        # receipts or an explicit release by the owning sender may clear an ID.
        pending = (pending_additions | _load_pending_review_feedback(state_path)) - delivered - (remove_pending or set())
        state_path.parent.mkdir(parents=True, exist_ok=True)
        previous_document = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        temporary = state_path.with_suffix(f"{state_path.suffix}.{os.getpid()}.tmp")
        temporary.write_text(
            json.dumps(
                {
                    **({"scoped_review_followups": previous_document["scoped_review_followups"]} if "scoped_review_followups" in previous_document else {}),
                    "no_commit_series": previous_document.get("no_commit_series", {}),
                    "delivered_feedback": sorted(delivered),
                    "pending_feedback": sorted(pending),
                    "observed_feedback": sorted(observed),
                    "validation_generations": validation_generations if validation_generations is not None else _load_review_validation_generations(state_path),
                    "validation_snapshots": validation_snapshots if validation_snapshots is not None else _load_review_validation_snapshots(state_path),
                },
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        if require_current_authority or delivered - previous_delivered:
            assert_active_controller_authority()
        os.replace(temporary, state_path)


def _adversarial_validation_snapshot_identity(validation_report: str) -> str:
    marker = re.search(r"<!-- auto-coder-adversarial-validation-attempt:v1:\d+:[0-9a-f]+ -->", validation_report)
    return hashlib.sha256((marker.group(0) if marker else validation_report).encode("utf-8")).hexdigest()


def _record_review_validation_snapshot(state_path: Path, validation_report: str, snapshot: dict[str, str]) -> None:
    """Durably freeze observed generations under the fresh attempt before execution."""
    with _cloud_review_delivery_lock:
        snapshots = _load_review_validation_snapshots(state_path)
        snapshots.setdefault(_adversarial_validation_snapshot_identity(validation_report), snapshot)
        _record_review_feedback_state(
            state_path,
            _load_delivered_review_feedback(state_path),
            set(),
            validation_snapshots=snapshots,
        )


def _record_observed_review_feedback(state_path: Path, feedback: set[str]) -> None:
    """Retain the original provider acceptance without reporting settlement."""
    _record_review_feedback_state(state_path, set(), feedback, observed_additions=feedback)


def _record_delivered_review_feedback(state_path: Path, feedback: set[str]) -> None:
    """Atomically persist confirmed feedback deliveries."""
    _record_review_feedback_state(state_path, feedback, set())


def _cloud_review_feedback_markers(feedback: Sequence[str]) -> str:
    """Render durable PR-side receipts for confirmed cloud deliveries."""
    return "\n".join(f"<!-- {CLOUD_REVIEW_FEEDBACK_MARKER_PREFIX}{hashlib.sha256(identity.encode('utf-8')).hexdigest()} -->" for identity in sorted(feedback))


def _load_pr_delivered_review_feedback(github_client: Optional[Any], repo_name: str, pr_number: int, feedback: Sequence[str]) -> set[str]:
    """Recover only exact, unquoted requested receipts from a complete fresh scan."""
    if not feedback:
        return set()
    if github_client is None:
        raise ValueError("authoritative PR conversation reader is unavailable")
    from .controller_identity_history import ControllerAttribution, controller_author_set_for_client

    strict_reader = getattr(github_client, "get_pr_comments_strict", None)
    if not callable(strict_reader):
        raise ValueError("authoritative PR conversation reader is unavailable")
    comments = strict_reader(repo_name, pr_number)
    if not isinstance(comments, list) or any(not isinstance(comment, dict) or not isinstance(comment.get("body"), str) for comment in comments):
        raise ValueError("authoritative PR conversation scan is invalid or incomplete")
    requested = {hashlib.sha256(identity.encode("utf-8")).hexdigest(): identity for identity in feedback}
    marker = re.compile(rf"<!-- {re.escape(CLOUD_REVIEW_FEEDBACK_MARKER_PREFIX)}([0-9a-f]{{64}}) -->")
    candidates: list[tuple[dict, set[str]]] = []
    for comment in comments:
        # Native publications start with their marker block; prose, quotations
        # and fenced examples cannot manufacture an operational receipt.
        body = comment["body"].strip("\r\n")
        lines = body.splitlines()
        if lines and re.fullmatch(r"<!-- auto-coder-adversarial-validation-codex-feedback:v[0-9]+:[^ \t\r\n]+ -->", lines[0]):
            lines = lines[1:]
        if not lines or not marker.fullmatch(lines[0]):
            continue
        digests: set[str] = set()
        for line in lines:
            matched = marker.fullmatch(line)
            if matched is None:
                break
            digests.add(matched.group(1))
        relevant = digests.intersection(requested)
        if relevant:
            candidates.append((comment, relevant))
    if not candidates:
        assert_active_controller_authority()
        return set()
    author_set = controller_author_set_for_client(github_client, repo_name)
    delivered: set[str] = set()
    for comment, digests in candidates:
        user = comment.get("user")
        if not isinstance(user, dict) or not isinstance(user.get("login"), str):
            raise ValueError("GitHub receipt author evidence is malformed")
        attribution = author_set.classify(user.get("id"), user["login"], relevant=True)
        if attribution is ControllerAttribution.UNATTRIBUTED_RELEVANT:
            raise ValueError("historical GitHub receipt author association is unavailable")
        if attribution in (ControllerAttribution.CURRENT, ControllerAttribution.PRIOR):
            delivered.update(requested[digest] for digest in digests)
    assert_active_controller_authority()
    return delivered


def _record_pr_delivered_review_feedback(github_client: Optional[Any], repo_name: str, pr_number: int, feedback: Sequence[str], message: str) -> bool:
    """Persist confirmed delivery receipts in GitHub independently of local state."""
    if github_client is None or not feedback:
        return False
    with controller_authority_scope(github_client, repo_name):
        assert_active_controller_authority()
        github_client.add_comment_to_pr(repo_name, pr_number, f"{_cloud_review_feedback_markers(feedback)}\n{message}")
        assert_active_controller_authority()
    return True


def _consume_review_feedback_rejection(client: Any, provider: str, task_id: str, identities: tuple[str, ...]) -> bool:
    """Release a reservation only from an explicit native no-send observation."""
    reader = getattr(client, "consume_followup_rejection", None)
    if provider != "codex-cloud" or not callable(reader):
        return False
    try:
        return reader(task_id, identities) is True
    except Exception:
        return False


def _reconcile_codex_review_feedback(client: Any, provider: str, task_id: str, feedback: Sequence[str], *, uncertain: Optional[set[str]] = None) -> set[str]:
    """Return stable feedback identities confirmed by Codex reconciliation."""
    if provider != "codex-cloud" or not hasattr(client, "get_followup_delivery"):
        return set()
    from .codex_wham_client import FollowUpDeliveryOutcome

    delivered: set[str] = set()
    for identity in feedback:
        outcome = client.get_followup_delivery(task_id, identity)
        if outcome is FollowUpDeliveryOutcome.DELIVERED:
            delivered.add(identity)
        elif outcome is not FollowUpDeliveryOutcome.NOT_DELIVERED and uncertain is not None:
            uncertain.add(identity)
    return delivered


_LOCAL_REPAIR_MARKERS = ("<!-- auto-coder:local-llm -->", "<!-- auto-coder:local -->")


def _read_review_repair_routing_metadata(repo_name: str, pr_number: int, pr_data: Dict[str, Any], github_client: Optional[Any]) -> Optional[PullRequestRoutingMetadata]:
    """Read uncached routing evidence; tolerate old test doubles outside local scope."""
    reader = getattr(github_client, "get_pull_request_routing_metadata_strict", None)
    # MagicMock invents attributes. Existing cloud-only callers do not need this
    # boundary unless their queued snapshot declares the PR local.
    explicitly_supported = github_client is not None and (isinstance(github_client, GitHubClient) or "get_pull_request_routing_metadata_strict" in getattr(github_client, "__dict__", {}) or "get_pull_request_routing_metadata_strict" in getattr(type(github_client), "__dict__", {}))
    queued_body = str(pr_data.get("body") or "")
    if not explicitly_supported and not any(marker in queued_body for marker in _LOCAL_REPAIR_MARKERS):
        return None
    if not callable(reader):
        raise RuntimeError("authoritative current PR routing lookup is unavailable")
    metadata = reader(repo_name, pr_number)
    if not isinstance(metadata, PullRequestRoutingMetadata):
        raise RuntimeError("authoritative current PR routing lookup returned invalid metadata")
    return metadata


def _select_recovered_review_repair_route(repo_name: str, pr_data: dict, github_client: Any, evidence: Optional[PullRequestRoutingMetadata], *, ci: bool = False, verification_request: Optional[LocalReviewRepairRequest] = None) -> ReviewRepairRouteDecision:
    """Authenticate synchronous recovery independently of markers and task history."""
    from .cloud_run import CloudRunRepository
    from .issue_dispatch import IssueAttemptIdentity, IssueDispatchGuard
    from .issue_publication_recovery import is_local_job_publication_key, resolve_recovered_publication_origin
    from .llm_backend_config import get_llm_config
    from .local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobState, LocalJobStore, default_local_job_db_path
    from .workflow_pr_binding import WorkflowPrPurpose

    cloud = ReviewRepairRouteDecision(ReviewRepairRouteDisposition.CLOUD, "no authoritative explicit local declaration", evidence)
    ordinary = False
    try:
        # The role is only a locator; unrelated provider/external PRs never
        # acquire synchronous authority from absent Cloud association evidence.
        located = WorkflowPrBindingRepository(repo_name).get_by_pr(int(pr_data["number"]))
        role = located.binding
        # A prior canonical observation can veto fallback if the store disappears
        # during this pass. It can never authorize execution.
        ingress = str(pr_data.get("_verified_non_jules_pr_origin", ""))
        recovered_at_ingress = ingress.startswith(("operator-recovery:", "operator-recovery-continuation:"))
        if located.disposition is WorkflowBindingDisposition.CONFLICT:
            return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.CONFLICT, "conflicting workflow PR bindings", evidence)
        if located.disposition is WorkflowBindingDisposition.NOT_FOUND and role is None:
            if recovered_at_ingress:
                raise ValueError("recovered publication ownership disappeared after ingress")
            if default_local_job_db_path().is_file():
                from .cloud_pr_followup import has_unbound_publication

                if has_unbound_publication(repo_name, int(pr_data["number"])):
                    raise ValueError("retained Issue publication lacks its confirmed product role")
            # A direct PR owner can still qualify. A later Issue lookup cannot
            # acquire a publication role that was absent from this decision.
            return cloud
        if located.disposition is not WorkflowBindingDisposition.CONFIRMED or role is None:
            raise ValueError("workflow PR ownership is unavailable")
        if role.purpose != WorkflowPrPurpose.IMPLEMENTATION.value or not is_local_job_publication_key(role.publication_attempt):
            if recovered_at_ingress:
                raise ValueError("recovered publication ownership changed after ingress")
            return replace(cloud, source_role=role) if role.purpose == WorkflowPrPurpose.IMPLEMENTATION.value else cloud
        # The exact product role survives loss of the job database. Its local
        # publication key requires reconciliation even on a fresh process.
        # Neither missing evidence nor a source Issue task can transfer ownership.
        if not default_local_job_db_path().is_file():
            raise ValueError("local publication store is unavailable")
        store = LocalJobStore()
        record = store.get(role.publication_attempt)
        if record is None or (record.repository, record.kind, record.diagnostic) != (repo_name, LocalJobKind.ISSUE_IMPLEMENTATION, f"pr:{pr_data['number']}"):
            raise ValueError("local publication job is unavailable or contradictory")
        # Classify the original implementation by its durable dispatch, not by
        # today's alias. Configuration drift cannot transfer its PR to an Issue task.
        owner, name = repo_name.split("/", 1)
        admission = IssueDispatchGuard().inspect(IssueAttemptIdentity(owner, name, record.target_number, record.upstream_attempt), import_legacy=False)
        if not admission or not admission.provider or (admission.backend_name, admission.claim_incarnation) != (record.backend_name, record.upstream_incarnation) or admission.provider_reference not in {"", record.job_id}:
            raise ValueError("published implementation admission is unavailable or contradictory")
        config = get_llm_config(repo_name=repo_name)
        current_type = config.resolve_backend_type(record.backend_name)
        if current_type != admission.provider.casefold():
            raise ValueError("published implementation backend type changed")
        if current_type != "codex-exec-cloud":
            return cloud
        operator = store.get_effect_strict(record.job_id, record.execution_incarnation, "operator_recovery")
        dispatch = store.get_effect_strict(record.job_id, record.execution_incarnation, "pr_dispatch")
        ordinary = operator is None and dispatch is not None and dispatch.state == "completed"
        backend = config.get_backend_config(record.backend_name)
        if backend is None or not backend.enabled:
            raise ValueError("published implementation backend is unavailable")
        # The exact published local job identifies this target independently of
        # its operator receipt. Loss of correction permission cannot turn that
        # publication into ownership by an older task on the source Issue.
        if located.disposition is not WorkflowBindingDisposition.CONFIRMED or (role.repository, role.pr_number, role.purpose, role.publication_attempt, role.members, role.head_repository, role.head_ref, role.target_branch) != (
            repo_name,
            pr_data["number"],
            WorkflowPrPurpose.IMPLEMENTATION.value,
            record.job_id,
            (record.target_number,),
            repo_name,
            record.work_branch,
            record.implementation_target_branch,
        ):
            raise ValueError("identified synchronous publication role is stale or contradictory")
        if (record.state, record.invocation_outcome, record.provider_entered) != (LocalJobState.SETTLED, InvocationOutcome.COMPLETED, True):
            raise ValueError("identified synchronous publication result is no longer settled")
        for name in ("pr", "association"):
            effect = store.get_effect_strict(record.job_id, record.execution_incarnation, name)
            if effect is None or effect.state != "completed" or effect.evidence != str(pr_data["number"]):
                raise ValueError("identified synchronous publication PR association is unavailable")
        # Independently attributable provider PRs without this local publication
        # keep the existing lane. Competing ownership of this exact publication
        # is a conflict, never permission to use a linked-Issue projection.
        if CloudManager(repo_name).read_bindings_strict().get(str(pr_data["number"])) is not None:
            return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.CONFLICT, "identified synchronous publication conflicts with exact-PR provider ownership", evidence)
        if CodexPrAttributionRepository(repo_name).get(int(pr_data["number"])).disposition is AttributionDisposition.VERIFIED:
            return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.CONFLICT, "identified synchronous publication conflicts with exact-PR Codex attribution", evidence)
        if operator and dispatch and dispatch.state == "completed":
            raise ValueError("controller and operator publication evidence conflict")
        if not ordinary and operator is None:
            raise ValueError("identified synchronous publication lacks controller or operator receipts")
        if operator and (ci or (evidence and any(marker in evidence.body for marker in _LOCAL_REPAIR_MARKERS))):
            return cloud
        if ci:
            evidence = _read_review_repair_routing_metadata(repo_name, int(pr_data["number"]), pr_data, github_client)
            if ordinary and evidence:
                pr_data = {**pr_data, "head": {**pr_data["head"], "sha": evidence.head_sha}}
        from .cloud_pr_followup import ControllerHistoryBoundary, publication_origin

        boundary = None
        try:
            origin = resolve_recovered_publication_origin(repo_name, pr_data, github_client, ordinary_cloud=True, ci=ci) if ordinary else resolve_recovered_publication_origin(repo_name, pr_data, github_client)
        except ControllerHistoryBoundary as gap:
            # Only the external verifier can ask for the prior receipt chain.
            # Keep the ordinary refusal and repeat every remaining owner check.
            if (
                not ordinary
                or ci
                or verification_request is None
                or verification_request.recovered_origin
                or gap.source != record
                or gap.head != pr_data["head"]["sha"]
                or not record.adopted_specification_id
                or (verification_request.repository, verification_request.pr_number, verification_request.head_repository, verification_request.head_ref, verification_request.head_sha, verification_request.adopted_specification_id)
                != (repo_name, pr_data["number"], repo_name, record.work_branch, gap.tip, record.adopted_specification_id)
            ):
                raise
            boundary = gap
            origin = publication_origin(store, record)
        if origin is None:
            raise ValueError("identified synchronous publication recovery authority is unavailable")
        if store.get(record.job_id) != record or origin.split(":", 2 if ordinary else 1)[-1] != record.job_id:
            raise ValueError("recovered implementation changed")
        if evidence is None or (evidence.repository, evidence.number, evidence.state, evidence.head_repository, evidence.head_ref, evidence.head_sha) != (repo_name, pr_data["number"], "open", repo_name, record.work_branch, pr_data["head"]["sha"]):
            raise ValueError("recovered routing observation is absent or stale")
        binding = CloudManager(repo_name).read_bindings_strict().get(str(evidence.number))
        attribution = resolve_codex_pr_origin(repo_name, pr_data, CloudRunRepository(repo_name), CodexPrAttributionRepository(repo_name), github_client=github_client)
        if binding is not None:
            if not binding.provider or not binding.task_id:
                raise ValueError("exact-PR provider ownership is incomplete")
            return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.CONFLICT, "identified synchronous publication provider ownership changed during validation", evidence)
        if attribution.disposition is AttributionDisposition.VERIFIED:
            return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.CONFLICT, "identified synchronous publication Codex attribution changed during validation", evidence)
        if attribution.disposition is not AttributionDisposition.UNRESOLVED:
            raise ValueError(f"exact-PR provider ownership is {attribution.disposition.value}")
        base = pr_data["base"]
        if not base.get("ref") or not re.fullmatch(r"[0-9a-f]{40}", str(base.get("sha", ""))):
            raise ValueError("exact recovered base is unavailable")
        if boundary is not None:
            return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.UNAVAILABLE, str(boundary), evidence, base_ref=base["ref"], base_sha=base["sha"], defer_correction=True, verification_source_job=record.job_id)
        return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.RECOVERED_SYNCHRONOUS, "authenticated recovered synchronous correction", evidence, origin, record.backend_name, base["ref"], base["sha"])
    except Exception as exc:
        return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.UNAVAILABLE, f"recovered synchronous authority is unavailable: {exc}", evidence, defer_correction=ordinary)


def _select_review_repair_route(
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Optional[Any],
    local_job_store: Optional[LocalJobStore] = None,
    *,
    verification_request: Optional[LocalReviewRepairRequest] = None,
) -> ReviewRepairRouteDecision:
    """Select a declared local lane or independently authenticated recovery."""
    pr_number = int(pr_data["number"])
    try:
        evidence = _read_review_repair_routing_metadata(repo_name, pr_number, pr_data, github_client)
    except Exception as exc:
        return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.UNAVAILABLE, f"authoritative PR routing evidence is unavailable: {exc}")
    try:
        participating = _has_dependabot_repair_participation(repo_name, pr_data, local_job_store)
    except LocalJobStoreUnavailable as exc:
        return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.UNAVAILABLE, str(exc), evidence)
    explicit_local = evidence is not None and any(marker in evidence.body for marker in _LOCAL_REPAIR_MARKERS)
    publication = _select_recovered_review_repair_route(repo_name, pr_data, github_client, evidence, verification_request=verification_request)
    if publication.disposition is not ReviewRepairRouteDisposition.CLOUD or evidence is None or (not explicit_local and not participating):
        return publication
    if evidence.repository != repo_name or evidence.number != pr_number or evidence.state.lower() != "open":
        return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.UNAVAILABLE, "authoritative PR routing evidence does not identify the open target PR", evidence)

    try:
        direct_binding = CloudManager(repo_name).read_bindings_strict().get(str(pr_number))
        if direct_binding is not None and (not direct_binding.provider or not direct_binding.task_id):
            raise ValueError("exact-PR cloud association is incomplete")
        from .cloud_run import CloudRunRepository

        attribution = resolve_codex_pr_origin(
            repo_name,
            {**pr_data, "body": evidence.body, "head": {"ref": evidence.head_ref, "sha": evidence.head_sha, "repo": {"full_name": evidence.head_repository}}},
            CloudRunRepository(repo_name),
            CodexPrAttributionRepository(repo_name),
            github_client=github_client,
        )
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.UNAVAILABLE, f"exact-PR cloud association evidence is unavailable: {type(exc).__name__}: {exc}", evidence)
    if direct_binding is not None or (attribution.disposition is AttributionDisposition.VERIFIED and attribution.origin is not None):
        return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.CONFLICT, "explicit local declaration conflicts with a durable exact-PR cloud association", evidence)
    if attribution.disposition in (AttributionDisposition.CONFLICT, AttributionDisposition.UNAVAILABLE):
        return ReviewRepairRouteDecision(ReviewRepairRouteDisposition(attribution.disposition.value), f"exact-PR Codex attribution is {attribution.disposition.value}: {attribution.boundary}", evidence)
    return ReviewRepairRouteDecision(
        ReviewRepairRouteDisposition.LOCAL_REQUIRED,
        f"{'participating Dependabot' if participating else 'explicit local'} review repair is required for {evidence.api_origin} {evidence.repository} PR #{evidence.number} at {evidence.head_repository}:{evidence.head_ref}@{evidence.head_sha}",
        evidence,
    )


def _revalidate_local_review_repair_route(
    decision: ReviewRepairRouteDecision,
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Optional[Any],
    local_job_store: Optional[LocalJobStore] = None,
) -> ReviewRepairRouteDecision:
    """Invalidate a selected local route when its target evidence has changed."""
    if not decision.synchronous:
        return decision
    changed_reason = "authoritative recovered correction target or provenance changed after route selection" if decision.recovered_origin else "authoritative PR target or local declaration changed after route selection"
    current = _select_review_repair_route(repo_name, pr_data, github_client, local_job_store)
    if current.disposition is not decision.disposition:
        if current.synchronous or current.disposition is ReviewRepairRouteDisposition.CLOUD:
            return ReviewRepairRouteDecision(
                ReviewRepairRouteDisposition.CONFLICT,
                changed_reason,
                current.evidence,
            )
        return current
    if (current.evidence, current.recovered_origin, current.backend_name, current.base_ref, current.base_sha) != (decision.evidence, decision.recovered_origin, decision.backend_name, decision.base_ref, decision.base_sha):
        return ReviewRepairRouteDecision(ReviewRepairRouteDisposition.CONFLICT, changed_reason, current.evidence)
    return current


def _resolve_cloud_task_origin(
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Optional[Any] = None,
    *,
    source_issue_numbers: Optional[Sequence[int]] = None,
    review_route: Optional[ReviewRepairRouteDecision] = None,
) -> CloudTaskOriginResolution:
    authority = _draft_pr_repair_authority.get()
    if authority is None:
        return _resolve_cloud_task_origin_from_sources(repo_name, pr_data, github_client, source_issue_numbers=source_issue_numbers, review_route=review_route)
    head = pr_data.get("head") or {}
    if (repo_name, pr_data.get("number"), head.get("ref"), head.get("sha")) != (authority.repository, authority.pr_number, authority.head_ref, authority.head_sha):
        return CloudTaskOriginResolution(reason="draft admission target/head authority changed")
    resolution = _resolve_cloud_task_origin_from_sources(repo_name, pr_data, github_client, source_issue_numbers=authority.issue_numbers, review_route=review_route)
    if authority.provider and resolution.origin is not None and (resolution.origin.provider, resolution.origin.task_id, resolution.origin.attribution_token) != (authority.provider, authority.task_id, authority.attribution_token):
        return CloudTaskOriginResolution(reason="draft admission provider/task authority changed")
    return resolution


def _resolve_cloud_task_origin_from_sources(
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Optional[Any] = None,
    *,
    source_issue_numbers: Optional[Sequence[int]] = None,
    review_route: Optional[ReviewRepairRouteDecision] = None,
) -> CloudTaskOriginResolution:
    """Resolve exactly one durable provider/session association for a PR."""
    pr_number = int(pr_data["number"])
    manager = CloudManager(repo_name)
    direct_binding = manager.get_binding(pr_number)
    if direct_binding is not None and direct_binding.provider != "codex-cloud":
        from .cloud_task_engine import CloudTaskEngine

        try:
            engine = CloudTaskEngine()
            if direct_binding.provider == "claude-routine":
                client = engine.get_client_for_provider(
                    direct_binding.provider,
                    repo_name,
                    backend_name=direct_binding.backend_name or "claude-routine",
                )
            else:
                client = engine.get_client_for_provider(direct_binding.provider, repo_name)
        except Exception as exc:
            logger.error(f"Failed to initialize direct PR cloud provider '{direct_binding.provider}' for PR #{pr_number}: {exc}")
            return CloudTaskOriginResolution(reason=f"cloud provider '{direct_binding.provider}' is unavailable: {exc}")
        if client is None:
            return CloudTaskOriginResolution(reason=f"cloud provider '{direct_binding.provider}' is unavailable")
        return CloudTaskOriginResolution(
            origin=CloudTaskOrigin(
                provider=direct_binding.provider,
                task_id=direct_binding.task_id,
                client=client,
                review_route=review_route,
            )
        )
    # Codex-associated PRs are exceptional: an Issue's current cloud binding is
    # only a projection and can point at an older Jules session or a later retry.
    # Resolve the publication-owned PR binding before consulting that projection.
    try:
        from .cloud_run import CloudRunRepository
        from .codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository, resolve_codex_pr_origin

        runs = CloudRunRepository(repo_name)
        attribution_registry = CodexPrAttributionRepository(repo_name)
        attribution = resolve_codex_pr_origin(repo_name, pr_data, runs, attribution_registry, github_client=github_client)
        in_scope = bool(attribution.origin or pr_data.get("_codex_pr_attribution_required"))
        if in_scope:
            if attribution.disposition is not AttributionDisposition.VERIFIED or attribution.origin is None:
                boundary = attribution.boundary or "positive PR publication attribution is missing"
                return CloudTaskOriginResolution(reason=f"Codex PR attribution is {attribution.disposition.value}: {boundary}")
            from .codex_cloud_client import CodexCloudClient

            origin = attribution.origin
            selected_client: Any = CodexCloudClient(backend_name=origin.backend_name or None, repo_name=repo_name)
            return CloudTaskOriginResolution(
                origin=CloudTaskOrigin(
                    provider=origin.provider,
                    task_id=origin.task_id,
                    client=selected_client,
                    attribution_token=attribution.consistency_token,
                    review_route=review_route,
                )
            )
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        if pr_data.get("_codex_pr_attribution_required"):
            return CloudTaskOriginResolution(reason=f"Codex PR attribution is UNAVAILABLE: {type(exc).__name__}")

    source_authority = None
    bindings = []
    if direct_binding:
        bindings.append(direct_binding)
    else:
        # Intake supplies only lifecycle-validated Issue ownership. Review
        # context's broader prose references cannot authorize a new draft slot.
        from .managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts

        if review_route is not None and review_route.source_role is None:
            return CloudTaskOriginResolution(reason="no provider-owned cloud task association was found")
        try:
            contract = ManagedImplementationContracts(github_client).resolve_pr(repo_name, pr_number)
        except ManagedContractUnavailable as exc:
            return CloudTaskOriginResolution(reason=f"Product PR ownership is unavailable: {exc}")
        if review_route is not None and (contract is None or contract.binding != review_route.source_role):
            return CloudTaskOriginResolution(reason="product ownership changed since review routing")
        issue_numbers = [contract.adoption.issue_number] if contract is not None and (source_issue_numbers is None or contract.adoption.issue_number in source_issue_numbers) else []
        # An editable session marker can identify a task, but cannot prove that
        # an unrelated Issue's durable task belongs to this PR. Restricted
        # callers use only independently validated lifecycle owners; direct
        # durable PR bindings and Codex publication attribution are handled above.
        for issue_number in issue_numbers:
            if review_route is None:
                binding = manager.get_binding(issue_number)
            else:
                try:
                    snapshot = manager.read_bindings_strict()
                except (OSError, ValueError) as exc:
                    return CloudTaskOriginResolution(reason=f"review source bindings unavailable: {exc}")
                if str(pr_number) in snapshot:
                    return CloudTaskOriginResolution(reason="direct PR ownership changed during review routing")
                binding = snapshot.get(str(issue_number))
            if binding and binding.provider and binding.task_id:
                bindings.append(binding)
        if review_route is not None and contract is not None and bindings:
            # Only a source-derived recipient needs this proof. Direct PR
            # bindings and verified native publications retain their own gates.
            expected_binding = bindings[0]
            expected_contract = contract

            def source_current() -> bool:
                try:
                    current = ManagedImplementationContracts(github_client).resolve_pr(repo_name, pr_number, require_managed=True)
                    if current != expected_contract:
                        return False
                    if _select_review_repair_route(repo_name, pr_data, github_client) != review_route:
                        return False
                    if CodexPrAttributionRepository(repo_name).get(pr_number).disposition is not AttributionDisposition.UNRESOLVED:
                        return False
                    current_bindings = manager.read_bindings_strict()
                    return str(pr_number) not in current_bindings and current_bindings.get(str(expected_contract.adoption.issue_number)) == expected_binding
                except Exception as exc:
                    logger.warning("Review source authority unavailable for PR #{}: {}", pr_number, exc)
                    return False

            source_authority = source_current
    unique_bindings = {(binding.provider, binding.task_id, binding.backend_name) for binding in bindings}
    if len(unique_bindings) != 1:
        reason = "no provider-owned cloud task association was found" if not unique_bindings else "multiple conflicting cloud task associations were found"
        return CloudTaskOriginResolution(reason=reason)
    provider, task_id, backend_name = unique_bindings.pop()

    from .cloud_task_engine import CloudTaskEngine

    try:
        engine = CloudTaskEngine()
        if provider == "claude-routine":
            client = engine.get_client_for_provider(provider, repo_name, backend_name=backend_name or "claude-routine")
        else:
            client = engine.get_client_for_provider(provider, repo_name)
    except Exception as exc:
        logger.error(f"Failed to initialize cloud provider '{provider}' for PR #{pr_number}: {exc}")
        return CloudTaskOriginResolution(reason=f"cloud provider '{provider}' is unavailable: {exc}")
    if client is None:
        return CloudTaskOriginResolution(reason=f"cloud provider '{provider}' is unavailable")
    return CloudTaskOriginResolution(origin=CloudTaskOrigin(provider=provider, task_id=task_id, client=client, source_authority=source_authority, review_route=review_route))


def _revalidate_cloud_origin(repo_name: str, pr_number: int, origin: CloudTaskOrigin, *, github_client: Optional[Any] = None) -> Optional[str]:
    """Reconfirm a bound draft route and existing Codex publication authority."""
    if _draft_pr_repair_authority.get() is not None:
        try:
            if github_client is None:
                return "draft repair authority cannot be revalidated without GitHub evidence"
            current = github_client.get_pull_request_metadata_strict(repo_name, pr_number)
            resolution = _resolve_cloud_task_origin(repo_name, current, github_client, review_route=origin.review_route)
            if resolution.origin is None:
                return resolution.reason
            if not origin.same_owner(resolution.origin):
                return "draft repair provider/task changed after selection"
        except Exception as exc:
            return f"draft repair authority is unavailable: {type(exc).__name__}: {exc}"
    if origin.source_authority is not None and not origin.source_authority():
        return "review source ownership changed before assignment"
    if not origin.attribution_token:
        return None
    from .codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository

    current = CodexPrAttributionRepository(repo_name).get(pr_number)
    if current.disposition is AttributionDisposition.VERIFIED and current.origin is not None and current.consistency_token == origin.attribution_token and current.origin.provider == origin.provider and current.origin.task_id == origin.task_id:
        return None
    boundary = current.boundary or "the PR attribution consistency token or recipient changed"
    return f"Codex PR attribution is {current.disposition.value}: {boundary}"


def _render_canonical_correction_scope(repo_name: str, pr_number: int, canonical_blocker_ids: Sequence[str], target: Any) -> str:
    """Render the original canonical identities, qualified requirements and scope for a local repair."""
    if not canonical_blocker_ids:
        return ""
    try:
        ledger = CanonicalPRBlockerLedger()
        snapshot = ledger.get_snapshot("https://api.github.com", repo_name, pr_number, require_retained_state=True)
        known = sorted(str(bid) for bid in canonical_blocker_ids if snapshot.get_blocker(str(bid)))
        if not known:
            return ""
        bundle = build_repair_handoff_bundle(
            snapshot=snapshot,
            repo_name=repo_name,
            pr_number=pr_number,
            head_branch=target.head_branch,
            base_branch=target.base_branch,
            reviewed_head_sha=target.head_sha,
            requirement_manifest_revision="",
            target_blocker_ids=known,
        )
        return render_bounded_repair_payload(bundle)
    except Exception as exc:
        logger.warning(f"Canonical correction scope for PR #{pr_number} is unavailable: {exc}")
        return ""


def _checkpoint_delivered_cloud_correction(repo_name: str, pr_data: Dict[str, Any], github_client: Any) -> None:
    """The retained current correction can bypass the ordinary feedback sender."""
    from .pr_no_commit_recovery import NoCommitRecovery

    path = _cloud_review_repair_state_path(repo_name)
    try:
        if not path.exists() or not NoCommitRecovery(path).has_due_request(int(pr_data["number"]), time.time()):
            return
        route = _select_review_repair_route(repo_name, pr_data, github_client)
        if route.disposition is not ReviewRepairRouteDisposition.CLOUD:
            return
        resolution = _resolve_cloud_task_origin(repo_name, pr_data, github_client, review_route=route)
        if resolution.origin is not None:
            _checkpoint_cloud_review_repair(repo_name, pr_data, github_client, resolution.origin)
    except (OSError, ValueError, TypeError) as exc:
        logger.warning(f"Retained cloud correction checkpoint is unavailable: {exc}")


def _checkpoint_cloud_review_repair(repo_name: str, pr_data: Dict[str, Any], github_client: Optional[Any], origin: CloudTaskOrigin, acknowledged: bool = False) -> None:
    """Revisit an accepted correction only from its ordinary duplicate-wait path."""
    from .pr_no_commit_recovery import SUPPORTED_PROVIDERS, NoCommitRecovery

    if origin.provider not in SUPPORTED_PROVIDERS:
        return
    target = resolve_existing_pr_repair_target(repo_name, pr_data)
    if target is None or github_client is None:
        return
    state_path = _cloud_review_repair_state_path(repo_name)
    # Legacy deliveries have no frozen acceptance clock. Never invent one from
    # observation time or perform new provider/GitHub reads for such records.
    if not state_path.exists():
        return
    sender_origin = origin

    def current() -> str:
        nonlocal sender_origin
        if acknowledged:
            return "acknowledged_outcome"
        if not new_work_allowed():
            return "draining"
        pending = _load_pending_review_feedback(state_path) - _load_delivered_review_feedback(state_path)
        if any(identity.startswith(f"{repo_name}#{target.pr_number}:") for identity in pending):
            return "pending_delivery"
        exhaustion = check_pr_repair_exhaustion(repo_name, target.pr_number)
        if exhaustion and exhaustion.is_exhausted:
            return "allowance_exhausted"
        live = github_client.get_pull_request_metadata_strict(repo_name, target.pr_number)
        if not isinstance(live, dict) or live.get("number") != target.pr_number:
            return "target_unavailable"
        if live.get("state") == "closed" or live.get("merged") is True:
            return "closed"
        if live.get("state") != "open":
            return "target_unavailable"
        fresh_target = resolve_existing_pr_repair_target(repo_name, live)
        if fresh_target is None:
            return "target_unavailable"
        if fresh_target != target:
            return "baseline_changed"
        route = _select_review_repair_route(repo_name, live, github_client)
        if route.disposition is not ReviewRepairRouteDisposition.CLOUD:
            return "ownership_unavailable"
        fresh = _resolve_cloud_task_origin(repo_name, live, github_client, review_route=route)
        if fresh.origin is None:
            return "ownership_unavailable"
        if (fresh.origin.provider, fresh.origin.task_id) != (origin.provider, origin.task_id):
            return "owner_changed"
        if (origin.source_authority is None) != (fresh.origin.source_authority is None) or (origin.source_authority is not None and not origin.source_authority()):
            return "owner_changed"
        if _revalidate_cloud_origin(repo_name, target.pr_number, fresh.origin, github_client=github_client):
            return "ownership_unavailable"
        sender_origin = fresh.origin
        return "eligible"

    def send(logical_identity: str, bounded_target: ExistingPrRepairTarget) -> bool:
        details = render_prompt("pr.no_commit_checkpoint")
        message = build_existing_pr_repair_prompt(bounded_target, details, github_client=github_client)
        try:
            with _pr_automation_client_scope(github_client):
                accepted = _send_followup_with_quota_admission(
                    sender_origin.client,
                    repo_name,
                    origin.task_id,
                    message,
                    SUPPORTED_PROVIDERS[origin.provider].identities(logical_identity),
                    repair_target=bounded_target,
                    checkpoint=True,
                    final_authority_check=sender_origin.source_authority,
                )
        except ClaudeFollowupUsageLimitError as exc:
            _retain_claude_quota_deferral(exc, target.pr_number, origin.task_id, "no-commit-checkpoint", logical_identity)
            raise
        if accepted:
            get_claude_followup_wait_store().retire(repo_name, origin.task_id, "no-commit-checkpoint", logical_identity)
        return accepted

    try:
        result = NoCommitRecovery(state_path).checkpoint(origin.provider, origin.task_id, target, time.time, current, send)
        if result.reason != "no_accepted_request":
            logger.info("PR no-commit checkpoint repository={} pr={} provider={} task={} ordinal={} reason={}", repo_name, target.pr_number, origin.provider, origin.task_id, result.ordinal, result.reason)
            _record_pr_stage(
                target.pr_number,
                "pr.no-commit-recovery",
                f"pr#{target.pr_number} no-commit recovery",
                Outcome.ACCEPTED_HANDOFF if result.reason == "accepted" else Outcome.SKIPPED if result.reason in {"limit_reached", "baseline_changed", "owner_changed", "closed", "acknowledged_outcome", "unsupported_provider"} else Outcome.DEFERRED,
                {"provider": origin.provider, "task_id": origin.task_id, "ordinal": result.ordinal, "reason": result.reason, "head_sha": target.head_sha, "next_check_at": result.next_check_at},
            )
    except Exception as exc:
        # The original receipt and normal review/merge decision stay unchanged.
        # The reserved logical send remains unknown if transport was entered.
        logger.warning(f"PR no-commit checkpoint retained without another send for {repo_name}#{target.pr_number}: {exc}")
        _record_pr_stage(target.pr_number, "pr.no-commit-recovery", f"pr#{target.pr_number} no-commit recovery", Outcome.DEFERRED, {"provider": origin.provider, "task_id": origin.task_id, "reason": "observation_or_delivery_unavailable", "error_type": type(exc).__name__, "head_sha": target.head_sha})


def _observe_cloud_review_feedback(repo_name: str, pr_data: dict, github_client: Optional[GitHubClient], origin: CloudTaskOrigin, identities: Tuple[str, ...]) -> str:
    """Observe review readiness without granting delivery or closure authority."""
    from .codex_cloud_client import CodexReviewFeedbackReadiness

    observer = getattr(type(origin.client), "observe_review_feedback_readiness", None)
    target = resolve_existing_pr_repair_target(repo_name, pr_data)
    waiting = CodexReviewFeedbackReadiness.WAITING.value
    if origin.provider != "codex-cloud" or not callable(observer) or target is None or github_client is None or not identities:
        return waiting
    try:
        readiness = observer(origin.client, origin.task_id, identities, target)
        if not isinstance(readiness, CodexReviewFeedbackReadiness) or readiness is CodexReviewFeedbackReadiness.WAITING:
            return waiting
        live = github_client.get_pull_request_metadata_strict(repo_name, target.pr_number)
        if not isinstance(live, dict) or live.get("number") != target.pr_number or live.get("state") != "open" or live.get("merged") is True or resolve_existing_pr_repair_target(repo_name, live) != target:
            return waiting
        fresh = _resolve_cloud_task_origin(repo_name, live, github_client)
        if fresh.origin is None or (fresh.origin.provider, fresh.origin.task_id, fresh.origin.attribution_token) != (origin.provider, origin.task_id, origin.attribution_token):
            return waiting
        if _revalidate_cloud_origin(repo_name, target.pr_number, fresh.origin, github_client=github_client) is not None:
            return waiting
        return readiness.value
    except Exception as exc:
        logger.warning("Cloud review readiness observation unavailable for PR #{}: {}", target.pr_number, type(exc).__name__)
        return waiting


def _delegate_cloud_review_thread_repair(
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Optional[Any] = None,
    unresolved_threads: Tuple[ReviewThread, ...] = (),
    config: Optional[AutomationConfig] = None,
    validated_feedback: Sequence[str] = (),
    validated_head_sha: str = "",
    canonical_blocker_ids: Sequence[str] = (),
    canonical_owner_roots: Optional[Mapping[str, Set[int]]] = None,
    validated_feedback_carries_canonical_scope: bool = False,
    allow_current_head_reassessment: bool = False,
    allow_no_commit_checkpoint: bool = True,
) -> CloudReviewRepairResult:
    """Assign unresolved review feedback to its authenticated correction lane.

    Delivery is durable and keyed to actionable root findings. Implementation
    commits and replies therefore cannot make an old finding eligible again.
    Provider ownership comes from its durable association; recovered synchronous
    producers instead use the exact-head durable correction runner. Neither
    route creates a new branch or pull request.
    """
    pr_number = int(pr_data["number"])
    route = _select_review_repair_route(repo_name, pr_data, github_client)
    if validated_head_sha and route.disposition is ReviewRepairRouteDisposition.CLOUD:
        return CloudReviewRepairResult([f"Local review repair was not admitted for PR #{pr_number}: explicit-local route has changed"], route_disposition="CONFLICT")
    if route.synchronous:
        route = _revalidate_local_review_repair_route(route, repo_name, pr_data, github_client)
        if route.synchronous and config is not None:
            from .local_review_repair import LocalRepairValidationRequired, LocalReviewRepairRequest, admit_local_repair_allowance, select_local_review_repair_candidates
            from .pr_correction_job import offer_pr_correction_job

            evidence = route.evidence
            if evidence is None:
                return CloudReviewRepairResult([f"Local review repair was not admitted for PR #{pr_number}: authoritative target evidence is absent"], route_disposition="LOCAL_REQUIRED")
            if evidence.head_repository != repo_name:
                return CloudReviewRepairResult(
                    [f"Local review repair was not admitted for PR #{pr_number}: foreign-head pull requests are not eligible"],
                    route_disposition="LOCAL_REQUIRED",
                    local_phase="not_admitted",
                )
            if validated_head_sha and evidence.head_sha != validated_head_sha:
                return CloudReviewRepairResult([f"Local review repair was not admitted for PR #{pr_number}: validated head has changed"], route_disposition="CONFLICT")
            implementer = (get_pr_author_login(pr_data) or "").lower()
            feedback_entries = []
            from .review_adjudication_orchestrator import extract_test_oracle_gap_id

            for thread in unresolved_threads:
                if validated_feedback:
                    if not thread.is_resolved and thread.comments:
                        root_body = thread.comments[0].body
                        gap_id = extract_test_oracle_gap_id(root_body)
                        root_id = thread.comments[0].database_id
                        canonical_owners = {blocker_id for blocker_id, root_ids in (canonical_owner_roots or {}).items() if root_id in root_ids}
                        canonical_payloads = [body for body in validated_feedback if canonical_owners and (len(validated_feedback) == 1 or any(f"`{blocker_id}`" in body for blocker_id in canonical_owners))]
                        current_feedback = next(
                            (body for body in validated_feedback if _adversarial_feedback_matches_request(root_body, {body}) or (gap_id and extract_test_oracle_gap_id(body) == gap_id)),
                            canonical_payloads[0] if len(canonical_payloads) == 1 else None,
                        )
                        if current_feedback is None:
                            continue
                        # Independent validation overrides an implementer's addressed
                        # claim. Keep the root identity stable for durable deduplication.
                        identity = _review_feedback_identity(f"{repo_name}#{pr_number}:local:", thread, 0)
                        feedback_entries.append((thread.id, current_feedback, identity))
                    continue
                addressed_through = max(
                    (index for index, comment in enumerate(thread.comments) if "<!-- auto-coder-review-addressed:v1 -->" in comment.body),
                    default=-1,
                )
                for index, comment in enumerate(thread.comments):
                    if index <= addressed_through:
                        continue
                    if index and implementer and is_same_github_login(comment.author_login, implementer) and not reply_requests_review_correction(comment.body):
                        continue
                    if is_adjudication_feedback(comment.body) or is_change_provenance_thread(thread):
                        continue
                    identity = _review_feedback_identity(f"{repo_name}#{pr_number}:local:", thread, index)
                    feedback_entries.append((thread.id, comment.body, identity))
            if not feedback_entries:
                return CloudReviewRepairResult([f"Awaiting independent validation for PR #{pr_number}: no unclaimed corrective feedback remains"], deferred=True, route_disposition="LOCAL_REQUIRED")
            target = resolve_existing_pr_repair_target(repo_name, {"number": pr_number, "head": {"ref": evidence.head_ref, "sha": evidence.head_sha}, "base": pr_data.get("base", {})})
            if target is None:
                return CloudReviewRepairResult([f"Local review repair was not admitted for PR #{pr_number}: exact head/base target is unavailable"], route_disposition="LOCAL_REQUIRED")
            external_ids: set[str] = set()
            try:
                ledger = CanonicalPRBlockerLedger()
                selected_identities = {identity for _thread_id, _body, identity in feedback_entries}
                for thread in unresolved_threads:
                    for index, comment in enumerate(thread.comments):
                        identity = _review_feedback_identity(f"{repo_name}#{pr_number}:local:", thread, index)
                        if not canonical_blocker_ids and identity in selected_identities:
                            external_ids.update(retain_external_review_feedback(ledger, repo_name, pr_number, thread, comment, target.head_sha))
            except Exception as exc:
                return CloudReviewRepairResult([f"Local review repair was not admitted for PR #{pr_number}: external feedback identity is unavailable: {exc}"], route_disposition="LOCAL_REQUIRED")
            feedback = "\n\n".join(f"Thread `{thread_id}`:\n{body}" for thread_id, body, _identity in feedback_entries)
            scope_blocker_ids = tuple(sorted(external_ids))
            if not validated_feedback_carries_canonical_scope:
                scope_blocker_ids = tuple(canonical_blocker_ids) + scope_blocker_ids
            bounded_scope = _render_canonical_correction_scope(repo_name, pr_number, scope_blocker_ids, target)
            if external_ids and not bounded_scope:
                return CloudReviewRepairResult([f"Local review repair was not admitted for PR #{pr_number}: external feedback scope is unavailable"], route_disposition="LOCAL_REQUIRED")
            if bounded_scope:
                feedback = f"{bounded_scope}\n\n{feedback}"
            from .managed_implementation_contract import ManagedImplementationContracts

            managed = ManagedImplementationContracts(github_client).resolve_pr(repo_name, pr_number)
            contract = managed.render() if managed is not None else get_linked_issues_context(github_client, repo_name, pr_data.get("body", ""), pr_data)
            details = render_prompt("pr.local_review_correction", actionable_feedback=feedback, linked_issue_contract=contract)
            prompt = build_existing_pr_repair_prompt(target, details, github_client=github_client)
            request = LocalReviewRepairRequest(
                repository=repo_name,
                pr_number=pr_number,
                head_repository=evidence.head_repository,
                head_ref=evidence.head_ref,
                head_sha=evidence.head_sha,
                feedback_identities=tuple(identity for _thread_id, _body, identity in feedback_entries),
                prompt=prompt,
                adopted_specification_id=managed.adoption.adoption_id if managed else "",
                recovered_origin=route.recovered_origin,
                base_ref=route.base_ref,
                base_sha=route.base_sha,
            )
            if route.recovered_origin:
                fresh_route = _revalidate_local_review_repair_route(route, repo_name, pr_data, github_client)
                if fresh_route != route:
                    return CloudReviewRepairResult([f"Review correction authority changed for PR #{pr_number}: {fresh_route.reason}"], route_disposition=fresh_route.disposition.value)
            try:
                allowance_authority, allowance_reason = admit_local_repair_allowance(request)
            except LocalRepairValidationRequired as exc:
                return CloudReviewRepairResult(
                    [f"Local review correction for PR #{pr_number} awaits independent validation: {exc}"],
                    deferred=True,
                    route_disposition="LOCAL_EXECUTION",
                    local_phase="awaiting_validation",
                )
            except Exception as exc:
                return CloudReviewRepairResult(
                    [f"Local review repair was not admitted for PR #{pr_number}: repair allowance authority is unavailable: {exc}"],
                    route_disposition="LOCAL_EXECUTION",
                    local_phase="not_admitted",
                )
            if allowance_authority is None:
                return CloudReviewRepairResult(
                    [f"Local review repair was not admitted for PR #{pr_number}: {allowance_reason}"],
                    route_disposition="LOCAL_EXECUTION",
                    local_phase="not_admitted",
                )
            candidates = [route.backend_name] if route.disposition is ReviewRepairRouteDisposition.RECOVERED_SYNCHRONOUS else select_local_review_repair_candidates(repo_name)
            if not candidates:
                return CloudReviewRepairResult(
                    [f"Local review repair was not admitted for PR #{pr_number}: no configured synchronous local backend is available"],
                    route_disposition="LOCAL_EXECUTION",
                    local_phase="backend_unavailable",
                )
            job = offer_pr_correction_job(request, candidates[0])
            if job is None:
                return CloudReviewRepairResult(
                    [f"Local review repair was not admitted for PR #{pr_number}: durable local job acceptance failed"],
                    route_disposition="LOCAL_EXECUTION",
                    local_phase="not_admitted",
                )
            return CloudReviewRepairResult(
                [f"Local review correction for PR #{pr_number} is pending: durable job {job.job_id} was accepted"],
                deferred=True,
                route_disposition=route.disposition.value if route.recovered_origin else "LOCAL_EXECUTION",
                local_phase="pending",
            )
    if route.disposition is not ReviewRepairRouteDisposition.CLOUD:
        if route.disposition is ReviewRepairRouteDisposition.LOCAL_REQUIRED:
            message = f"LOCAL_REQUIRED for PR #{pr_number}: {route.reason}; local review repair has not been executed"
        else:
            message = f"Review repair routing {route.disposition.value} for PR #{pr_number}: {route.reason}"
        return CloudReviewRepairResult([message], deferred=route.defer_correction, route_disposition=route.disposition.value)
    exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
    if exhaustion_info and exhaustion_info.is_exhausted:
        publish_exhaustion_comment_deduped(github_client, repo_name, pr_number, exhaustion_info)
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: automatic repair allowance is exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}"])

    resolution = _resolve_cloud_task_origin(repo_name, pr_data, github_client, review_route=route)
    if resolution.origin is None:
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: {resolution.reason}"], deferred=_draft_pr_repair_authority.get() is not None)
    provider, task_id, client = resolution.origin.provider, resolution.origin.task_id, resolution.origin.client
    selected_origin = resolution.origin
    from .cloud_task_client_base import CloudTaskClientBase

    if getattr(type(client), "send_followup", None) is CloudTaskClientBase.send_followup:
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: cloud provider '{provider}' does not support follow-up delivery"])

    try:
        with _controller_review_feedback_scope(github_client, repo_name):
            return _deliver_cloud_review_thread_feedback(repo_name, pr_data, github_client, unresolved_threads, selected_origin, allow_current_head_reassessment, allow_no_commit_checkpoint)
    except ControllerIdentityHistoryError as exc:
        logger.warning("Controller authority unavailable for review feedback on PR #{}: {}", pr_number, exc)
        return CloudReviewRepairResult([f"Review repair remains unresolved for PR #{pr_number}: {exc}"], deferred=True, wait_reason=WAIT_INDETERMINATE, diagnostic_reason="controller_authority_unavailable")


def _deliver_cloud_review_thread_feedback(
    repo_name: str,
    pr_data: dict,
    github_client: Any,
    unresolved_threads: Tuple[ReviewThread, ...],
    selected_origin: CloudTaskOrigin,
    allow_current_head_reassessment: bool,
    allow_no_commit_checkpoint: bool = True,
) -> CloudReviewRepairResult:
    """Observe, dispatch and settle one ordinary feedback authority snapshot."""
    from .pr_no_commit_recovery import SUPPORTED_PROVIDERS

    pr_number = int(pr_data["number"])

    provider, task_id, client = selected_origin.provider, selected_origin.task_id, selected_origin.client
    provider_label = {"codex-cloud": "Codex Cloud", "jules": "Jules", "claude-routine": "Claude Routine"}.get(provider, provider)
    state_path = _cloud_review_repair_state_path(repo_name)
    prefix = f"{repo_name}#{pr_number}:{provider}:{task_id}:"
    implementer_login = (get_pr_author_login(pr_data) or "").lower()

    def _latest_addressed_reply_index(thread: ReviewThread) -> int:
        if not implementer_login:
            return -1
        latest = -1
        for idx, comment in enumerate(thread.comments):
            if idx > 0 and is_same_github_login(comment.author_login, implementer_login) and reply_claims_review_addressed(comment.body) and not is_adjudication_feedback(comment.body):
                latest = idx
        return latest

    addressed_through_by_thread = {thread.id: _latest_addressed_reply_index(thread) for thread in unresolved_threads}
    all_finding_identities = {
        _review_feedback_identity(prefix, thread, index)
        for thread in unresolved_threads
        for index, comment in enumerate(thread.comments)
        if (index == 0 or not implementer_login or not is_same_github_login(comment.author_login, implementer_login) or reply_requests_review_correction(comment.body)) and not is_adjudication_feedback(comment.body)
    }
    findings = [
        (thread, comment, _review_feedback_identity(prefix, thread, index))
        for thread in unresolved_threads
        for index, comment in enumerate(thread.comments)
        # A root is reviewer feedback by definition. A shared reviewer/implementer
        # account must explicitly declare corrective guidance; unmarked replies
        # remain ambiguous. Addressed claims cannot declare corrective guidance,
        # and comments at or before the latest implementer addressed reply are
        # already superseded unless newer actionable feedback follows.
        # A structural adjudication envelope (REQ-009) is a machine-readable
        # decision, not free-form reviewer prose; review_adjudication_orchestrator
        # owns routing its effect, so it must never be forwarded here verbatim,
        # authorized or not.
        if index > addressed_through_by_thread[thread.id] and (index == 0 or not implementer_login or not is_same_github_login(comment.author_login, implementer_login) or reply_requests_review_correction(comment.body)) and not is_adjudication_feedback(comment.body)
    ]
    diagnostic_candidates = {
        _review_feedback_identity(prefix, thread, index)
        for thread in unresolved_threads
        for index, comment in enumerate(thread.comments)
        if index > addressed_through_by_thread[thread.id]
        and index > 0
        and implementer_login
        and is_same_github_login(comment.author_login, implementer_login)
        and not reply_claims_review_addressed(comment.body)
        and not reply_requests_review_correction(comment.body)
        and not is_adjudication_feedback(comment.body)
    }
    with _cloud_review_delivery_lock:
        try:
            from .strong_correction_scope import has_registered_task, strict_native_evidence

            if provider == "codex-cloud" and has_registered_task(repo_name, task_id):
                strict_native_evidence(repo_name)  # Before reconciliation can rewrite filtered legacy rows.
            delivered = _load_delivered_review_feedback(state_path)
            remote_delivered = _load_pr_delivered_review_feedback(github_client, repo_name, pr_number, sorted(all_finding_identities | diagnostic_candidates))
            # Excluded receipts are diagnostic evidence only: never reconcile
            # or persist these identities through the actionable delivery state.
            delivered.update(remote_delivered & all_finding_identities)
            native_uncertain: set[str] = set()
            reconciled = _reconcile_codex_review_feedback(client, provider, task_id, [identity for _thread, _comment, identity in findings if identity not in delivered], uncertain=native_uncertain)
            reconciled.update(_load_observed_review_feedback(state_path) & all_finding_identities)
            if reconciled:
                delivered.update(reconciled)
                _record_delivered_review_feedback(state_path, delivered)
                _record_pr_delivered_review_feedback(github_client, repo_name, pr_number, sorted(reconciled), f"🤖 Auto-Coder: I reconciled previously submitted review feedback with the existing {provider} task.")
            retained_pending = _load_pending_review_feedback(state_path)
            if native_uncertain - delivered - retained_pending:
                # Retain the observed unknown claim before isolating new work.
                # Later native key loss must not turn it into unsent feedback.
                _record_review_feedback_state(state_path, delivered, native_uncertain - delivered)
            indeterminate = (retained_pending | native_uncertain) - delivered
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            logger.warning(f"Could not read cloud review repair state: {exc}")
            return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: prior delivery state could not be read: {exc}"])
        pending = [(thread, comment, identity) for thread, comment, identity in findings if identity not in delivered]
    if not pending:
        acknowledged = bool(unresolved_threads) and all(len(thread.comments) > 1 and is_same_github_login(thread.comments[-1].author_login, implementer_login) and reply_claims_review_addressed(thread.comments[-1].body) for thread in unresolved_threads)
        logger.info(f"All actionable review feedback for PR #{pr_number} was already delegated")
        # Observation only: ordinary implementer replies can be acknowledgments
        # or guidance. Never infer their role, expose their prose, or override
        # an existing confirmed/pending delivery identity for this diagnostic.
        has_unclassified_reply = bool(diagnostic_candidates - delivered - indeterminate - remote_delivered)
        reason = "unclassified_same_author_reply" if has_unclassified_reply else "actionable_feedback_already_delivered"
        acknowledged_no_actionable_feedback = (
            bool(implementer_login)
            and acknowledged
            and not findings
            and all(not thread.is_resolved and not thread.comments_truncated and addressed_through_by_thread[thread.id] == len(thread.comments) - 1 for thread in unresolved_threads)
            and not any(identity.startswith(prefix) for identity in indeterminate)
        )
        readiness = "waiting"
        if allow_current_head_reassessment and bool(findings) and all(not thread.is_resolved and not thread.comments_truncated and thread.comments for thread in unresolved_threads) and not any(identity.startswith(prefix) for identity in indeterminate):
            readiness = _observe_cloud_review_feedback(repo_name, pr_data, github_client, selected_origin, tuple(sorted(identity for _thread, _comment, identity in findings)))
        completed_no_actionable_feedback = readiness == "completed"
        settled_no_actionable_feedback = readiness == "current_task_settled"
        if allow_no_commit_checkpoint and not completed_no_actionable_feedback and not settled_no_actionable_feedback:
            _checkpoint_cloud_review_repair(repo_name, pr_data, github_client, selected_origin, acknowledged=acknowledged)
        return CloudReviewRepairResult(
            [f"{provider_label} review repair was already requested for PR #{pr_number} for all current actionable feedback"],
            deferred=True,
            diagnostic_reason=reason,
            acknowledged_no_actionable_feedback=acknowledged_no_actionable_feedback,
            completed_no_actionable_feedback=completed_no_actionable_feedback,
            settled_no_actionable_feedback=settled_no_actionable_feedback,
            no_pending_feedback=bool(unresolved_threads) and all(not thread.is_resolved and not thread.comments_truncated and thread.comments for thread in unresolved_threads) and not any(identity.startswith(prefix) for identity in indeterminate),
        )

    blocked = [(thread, comment, identity) for thread, comment, identity in pending if identity in indeterminate]
    pending = [(thread, comment, identity) for thread, comment, identity in pending if identity not in indeterminate]
    if not pending:
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: a prior follow-up has unconfirmed durable receipt status; duplicate delivery was suppressed"], wait_reason=WAIT_INDETERMINATE, diagnostic_reason="unconfirmed_delivery_receipt")

    from .strong_correction_scope import deliver_ordinary

    strong_delivery = deliver_ordinary(repo_name, pr_data, github_client, selected_origin, pending, state_path, delivered)
    if strong_delivery is not None:
        return strong_delivery

    if provider == "codex-cloud" and any(identity.startswith(prefix) for identity in indeterminate):
        from .ordinary_repair_proposal import stage_ordinary_proposal

        try:
            # Preparation is observational: it neither claims feedback nor
            # supplies independent authority to bypass this existing hold.
            stage_ordinary_proposal(repo_name, pr_data, github_client, selected_origin, pending, indeterminate)
        except Exception as exc:
            # Preparation is optional evidence; any unavailable source retains
            # the pre-existing no-wire outcome without claiming feedback.
            logger.debug("Ordinary prepared proposal unavailable: {}", type(exc).__name__)
        from .ordinary_pair_admission import deliver_prepared_ordinary

        ordinary_delivery = deliver_prepared_ordinary(repo_name, pr_data, github_client, selected_origin, pending, state_path, delivered)
        if ordinary_delivery is not None:
            return ordinary_delivery
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: local duplicate guard held mixed feedback for independent scope resolution; no provider request was made"], wait_reason=WAIT_INDETERMINATE, diagnostic_reason="unconfirmed_delivery_receipt")

    pending_identities = {identity for _thread, _comment, identity in pending}
    work_identity = hashlib.sha256("\n".join(sorted(pending_identities)).encode()).hexdigest()
    retained_wait = get_claude_followup_wait_store().get(repo_name, task_id, "review-thread-repair", work_identity)
    if retained_wait and (retained_wait.certainty is DeliveryCertainty.INDETERMINATE or retained_wait.retry_not_before > time.time()):
        return CloudReviewRepairResult(
            [f"DEFERRED Claude review repair for PR #{pr_number} until {retained_wait.retry_not_before}"],
            deferred=True,
            retry_not_before=retained_wait.retry_not_before,
        )
    if github_client is None:
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: an authoritative current PR lookup is unavailable"])
    try:
        live_metadata = github_client.get_pull_request_repair_metadata_strict(repo_name, pr_number)
    except Exception as exc:
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: current PR head/branch could not be verified: {exc}"])
    live_pr_data = dict(pr_data)
    live_pr_data["head"] = {"ref": live_metadata.head_ref, "sha": live_metadata.head_sha}
    live_pr_data["base"] = {"ref": live_metadata.base_ref}
    target = resolve_existing_pr_repair_target(repo_name, live_pr_data)
    if not target:
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: current PR head/base branch metadata is unavailable"])

    canonical_pending = [(thread, comment, identity) for thread, comment, identity in pending if comment.body.startswith(("### Auto-Coder adversarial finding", "### Auto-Coder material test-oracle gap"))]
    has_canonical_marker = any(_BLOCKER_ID_RE.search(comment.body) for _thread, comment, _identity in canonical_pending)
    bundle_to_bind = None
    ledger = CanonicalPRBlockerLedger()
    snapshot = None
    try:
        snapshot = ledger.get_snapshot("https://api.github.com", repo_name, pr_number, require_retained_state=True)
    except Exception:
        pass

    matched_bids: set[str] = set()
    managed_bids: set[str] = set()
    try:
        for thread, comment, _identity in pending:
            matched_bids.update(retain_external_review_feedback(ledger, repo_name, pr_number, thread, comment, target.head_sha))
        if matched_bids:
            snapshot = ledger.get_snapshot("https://api.github.com", repo_name, pr_number, require_retained_state=True)
    except Exception as exc:
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: external feedback identity is unavailable: {exc}"])
    if snapshot is not None:
        for _thread, comment, _identity in canonical_pending:
            m = _BLOCKER_ID_RE.search(comment.body)
            if m and snapshot.get_blocker(m.group(1) or m.group(2)):
                managed_bids.add(m.group(1) or m.group(2))
            gm = _GAP_ID_RE.search(comment.body)
            if gm and snapshot.get_blocker(gm.group(1) or gm.group(2) or gm.group(3)):
                managed_bids.add(gm.group(1) or gm.group(2) or gm.group(3))

    if has_canonical_marker and not managed_bids:
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: canonical blocker bundle data is absent"])
    matched_bids.update(managed_bids)

    from contextlib import nullcontext

    from .managed_implementation_contract import reuse_verified_implementation_artifacts

    # Reuse verified immutable source bytes only within this canonical render;
    # the existing native target and provider admission rechecks remain fresh.
    try:
        with reuse_verified_implementation_artifacts() if provider == "codex-cloud" and canonical_pending and matched_bids and snapshot is not None else nullcontext():
            if matched_bids and snapshot is not None:
                from .ordinary_repair_proposal import ordinary_requirement_texts

                bundle_to_bind = build_repair_handoff_bundle(
                    snapshot=snapshot,
                    repo_name=repo_name,
                    pr_number=pr_number,
                    head_branch=target.head_branch,
                    base_branch=target.base_branch,
                    reviewed_head_sha=target.head_sha,
                    requirement_manifest_revision=pr_data.get("requirement_manifest_revision", ""),
                    target_blocker_ids=sorted(matched_bids),
                    requirement_texts=ordinary_requirement_texts(repo_name, pr_number, github_client, target) if provider == "codex-cloud" and canonical_pending else None,
                )
                val_res = validate_repair_handoff_bundle(bundle_to_bind, target.head_sha, pr_data.get("requirement_manifest_revision", ""), snapshot)
                if not val_res.is_valid:
                    return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: bundle {bundle_to_bind.bundle_id} is stale ({val_res.reason})"])

            from .ordinary_repair_proposal import render_ordinary_repair

            rendered = render_ordinary_repair(target, pending, bundle_to_bind, github_client)
    except Exception as exc:
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: cannot prepare review feedback: {exc}"])

    # Claim only validated work. A failed render must not leave a pending
    # receipt or release another invocation's unconfirmed delivery.
    with _cloud_review_delivery_lock:
        try:
            from .pr_no_commit_recovery import review_repair_state_lock

            with review_repair_state_lock(state_path):
                # Recheck under the same cross-process lock as reservation. A
                # concurrent invocation may have claimed these IDs since observation.
                if pending_identities & (_load_pending_review_feedback(state_path) | _load_delivered_review_feedback(state_path)):
                    return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: a concurrent follow-up holds the delivery reservation"], wait_reason=WAIT_INDETERMINATE, diagnostic_reason="unconfirmed_delivery_receipt")
                _record_review_feedback_state(state_path, delivered, pending_identities)
        except OSError as exc:
            return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: a durable delivery reservation could not be recorded: {exc}"])

    try:
        if bundle_to_bind is not None:
            ledger.record_repair_bundle(bundle_to_bind, rendered_payload=rendered.rendered_scope)
        prompt = rendered.message
        if provider == "codex-cloud":
            # An admission failure before entering the native sender must not consume
            # a one-use receipt left by an earlier invocation of the same request.
            client.consume_followup_rejection(task_id, tuple(sorted(pending_identities)))
        ordinary_request = capture_ordinary_request(repo_name, target, pending, prompt, bundle_to_bind, ledger, pr_data, task_id, snapshot) if provider == "codex-cloud" else None
        attribution_error = _revalidate_cloud_origin(repo_name, pr_number, selected_origin, github_client=github_client)
    except ControllerIdentityHistoryError:
        raise
    except Exception as exc:
        attribution_error = f"review preparation failed before transport: {exc}"
    if attribution_error:
        with _cloud_review_delivery_lock:
            _record_review_feedback_state(state_path, delivered, set(), remove_pending=pending_identities, require_current_authority=True)
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: {attribution_error}"], deferred=_draft_pr_repair_authority.get() is not None)

    from .codex_cloud_client import CodexFollowupFenceNotSent

    try:
        with _pr_automation_client_scope(github_client):
            accepted = _send_followup_with_quota_admission(
                client, repo_name, task_id, prompt, tuple(sorted(pending_identities)), repair_target=target, recovery_provider=provider, final_authority_check=selected_origin.source_authority, ordinary_review_no_send_proof=provider == "codex-cloud", ordinary_request=ordinary_request
            )
    except CodexFollowupFenceNotSent as exc:
        if provider != "codex-cloud" or exc.task_id != task_id or exc.identities != tuple(sorted(pending_identities)):
            raise
        # Only this invocation's freshly acquired claim is releasable. Failed
        # authentication leaves it untouched for reconciliation by its owner.
        with _cloud_review_delivery_lock:
            assert_active_controller_authority()
            _record_review_feedback_state(state_path, delivered, set(), remove_pending=pending_identities, require_current_authority=True)
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: Codex retirement fence construction stopped before transport: {exc}"])
    except ClaudeFollowupHoldActive as exc:
        with _cloud_review_delivery_lock:
            _record_review_feedback_state(state_path, delivered, set(), remove_pending=pending_identities)
        return CloudReviewRepairResult(
            [f"DEFERRED Claude review repair for PR #{pr_number} until {exc.retry_not_before}"],
            deferred=True,
            retry_not_before=exc.retry_not_before,
        )
    except ClaudeFollowupUsageLimitError as exc:
        retry_at = _retain_claude_quota_deferral(exc, pr_number, task_id, "review-thread-repair", work_identity)
        if exc.delivery_certainty is DeliveryCertainty.NOT_SENT:
            with _cloud_review_delivery_lock:
                _record_review_feedback_state(state_path, delivered, set(), remove_pending=pending_identities)
        return CloudReviewRepairResult(
            [f"DEFERRED Claude review repair for PR #{pr_number} until {retry_at}"],
            deferred=True,
            retry_not_before=retry_at,
        )
    except ControllerIdentityHistoryError:
        # Accepted effects have already been retained separately from success.
        # Keep the original reservation for reconciliation under valid authority.
        raise
    except Exception as exc:
        logger.warning(f"Cloud review repair delegation failed for PR #{pr_number}: {exc}")
        with _cloud_review_delivery_lock:
            # Native transport persists definite rejection before accounting its
            # result. A later bookkeeping exception does not erase that proof.
            definitely_rejected = provider not in SUPPORTED_PROVIDERS
            if provider == "codex-cloud":
                definitely_rejected = client.consume_followup_rejection(task_id, tuple(sorted(pending_identities))) is True
            try:
                _record_review_feedback_state(state_path, delivered, set(), remove_pending=pending_identities if definitely_rejected else None)
            except OSError:
                pass
        if provider == "codex-cloud" and definitely_rejected:
            return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: {provider} task '{task_id}' rejected follow-up delivery; bookkeeping failed: {exc}"])
        return CloudReviewRepairResult([f"Review repair was not delivered to {provider} for PR #{pr_number}: {exc}"])
    if not accepted:
        definitely_rejected = provider not in SUPPORTED_PROVIDERS
        if provider == "codex-cloud":
            # Only positive evidence from this exact send can release the
            # shared claim. Missing native journal keys may be lost writes.
            definitely_rejected = client.consume_followup_rejection(task_id, tuple(sorted(pending_identities)))
        with _cloud_review_delivery_lock:
            try:
                _record_review_feedback_state(state_path, delivered, set(), remove_pending=pending_identities if definitely_rejected else None)
            except OSError:
                pass
        if provider == "codex-cloud" and client.consume_followup_duplicate_guard(task_id, tuple(sorted(pending_identities))):
            return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: local duplicate guard suppressed the follow-up before any provider request"], wait_reason=WAIT_INDETERMINATE, diagnostic_reason="unconfirmed_delivery_receipt")
        detail = "rejected follow-up delivery" if definitely_rejected else "has unconfirmed follow-up delivery"
        return CloudReviewRepairResult([f"Review repair was not delivered for PR #{pr_number}: {provider} task '{task_id}' {detail}"])

    get_claude_followup_wait_store().retire(repo_name, task_id, "review-thread-repair", work_identity)

    local_receipt = False
    try:
        with _cloud_review_delivery_lock:
            delivered = _load_delivered_review_feedback(state_path)
            local_receipt = pending_identities.issubset(delivered)
            delivered.update(identity for _thread, _comment, identity in pending)
            _record_delivered_review_feedback(state_path, delivered)
            local_receipt = True
    except OSError as exc:
        logger.warning(f"Could not persist cloud review repair state: {exc}")
    try:
        remote_receipt = _record_pr_delivered_review_feedback(
            github_client,
            repo_name,
            pr_number,
            [identity for _thread, _comment, identity in pending],
            f"🤖 Auto-Coder: I sent newly actionable review feedback to the existing {provider} task.",
        )
    except Exception as exc:
        remote_receipt = False
        logger.warning(f"Could not persist cloud review repair receipt on PR #{pr_number}: {exc}")
    if not local_receipt and not remote_receipt:
        logger.error(f"Confirmed cloud review repair delivery for PR #{pr_number} has no durable receipt")
        return CloudReviewRepairResult(
            [f"Review repair follow-up was accepted for PR #{pr_number}, but durable delivery confirmation failed; duplicate delivery is suppressed"],
        )

    assert_active_controller_authority()
    get_trace_logger().log(
        "Cloud Review Repair",
        f"Assigned unresolved review threads to {provider} task '{task_id}' for PR #{pr_number}",
        item_type="pr",
        item_number=pr_number,
        details={"provider": provider, "task_id": task_id, "head_sha": target.head_sha},
    )
    actions = [f"Requested {provider_label} task '{task_id}' to address unresolved review threads for PR #{pr_number}"]
    if blocked:
        actions.insert(0, f"Suppressed duplicate delivery of {len(blocked)} finding(s) with unconfirmed durable receipt status for PR #{pr_number}")
    return CloudReviewRepairResult(actions, delivered=True)


def _adjudication_context_store_path() -> Path:
    return Path(os.environ.get(ADJUDICATION_DB_ENV, DEFAULT_ADJUDICATION_DB_PATH)).expanduser()


def _adjudication_effects_store_path() -> Path:
    return Path(os.environ.get(ADJUDICATION_EFFECTS_DB_ENV, DEFAULT_ADJUDICATION_EFFECTS_DB_PATH)).expanduser()


_adjudication_effect_store_cache: Dict[str, AdjudicationEffectStore] = {}
_adjudication_effect_store_cache_lock = threading.Lock()


def _get_adjudication_effect_store() -> AdjudicationEffectStore:
    path = str(_adjudication_effects_store_path())
    with _adjudication_effect_store_cache_lock:
        store = _adjudication_effect_store_cache.get(path)
        if store is None:
            store = AdjudicationEffectStore(Path(path))
            _adjudication_effect_store_cache[path] = store
        return store


def _current_adjudication_ledger_snapshots(repo_name: str, pr_number: int, github_client: Any) -> Tuple[AdjudicationSnapshot, ...]:
    """Re-prove applicability against current authority before any effect.

    A merely-persisted tip is not evidence: a revoked allowlist, an edited or
    deleted accepted source, a new conflicting reply, or a moved head/base
    since the last observation must all be caught here, immediately before
    the caller trusts the result, not only during an earlier same-pass
    ``AutomationEngine.refresh_review_adjudications`` (REQ-001, REQ-002,
    REQ-011, REQ-014). This performs the identical authorization-policy,
    revision-binding, and thread-reconciliation steps that production
    refresh already performs, reusing that same code rather than a lighter
    read-only shortcut.
    """
    store = AdjudicationContextStore(_adjudication_context_store_path())
    if not store.ledgers_for_pr(repo_name, pr_number):
        return ()
    try:
        authoritative = github_client.get_pull_request_metadata_strict(repo_name, pr_number)
        threads = github_client.get_pr_review_threads_strict(repo_name, pr_number)
    except Exception as exc:
        logger.warning(f"Could not re-read authoritative PR state to apply adjudication effects for PR #{pr_number}: {exc}")
        return ()
    reviewer_ids = get_pr_review_allowlist_from_config(repo_name=repo_name) or ()
    adjudicator_ids = get_review_adjudicator_allowlist_from_config(repo_name=repo_name) or ()
    service = ReviewAdjudicationService(github_client, store)
    service.apply_authorization_policy(repo_name, pr_number, reviewer_ids, adjudicator_ids)
    try:
        binding = ReviewAdjudicationService._binding(repo_name, pr_number, authoritative)
    except ValueError as exc:
        logger.warning(f"Could not verify authoritative PR revision binding to apply adjudication effects for PR #{pr_number}: {exc}")
        return ()
    service.apply_revision_binding(binding)

    threads_by_root = {thread.comments[0].database_id: thread for thread in threads if thread.comments}
    snapshots = []
    for ledger in store.ledgers_for_pr(repo_name, pr_number):
        thread = threads_by_root.get(ledger.context.root_comment_id)
        proof_context = None
        if ledger.context.retired_reason is None:
            if thread is None:
                ledger.retire("registered review root was confirmed absent")
                store.save(ledger, "orchestrator-root-check")
            else:
                proof_context = reconcile_pair_thread(store, ledger, thread, adjudicator_ids, reviewer_ids)
                reconcile_thread(ledger, thread, adjudicator_ids, reviewer_ids, proof_context)
                observation = hashlib.sha256("\0".join(f"{item.database_id}:{item.updated_at}" for item in thread.comments).encode("utf-8")).hexdigest()
                store.save(ledger, observation)
        raw_finding = thread.comments[0].body if thread is not None else ""
        result = ledger.current(None, None, "orchestrator read")
        snapshots.append(
            AdjudicationSnapshot(
                context=ledger.context,
                raw_finding=raw_finding,
                contributing_issues=tuple(item.issue_number for item in ledger.context.contracts),
                root_author_id=ledger.context.root_author_id,
                source_comment_id=result.source_comment_id,
                result=result,
                observation_revision="orchestrator-read",
                proof_context=proof_context,
            )
        )
    return tuple(snapshots)


def _mark_test_oracle_gap_invalid(repo_name: str, pr_number: int, gap_id: str, decision_id: str, rationale: str, head_sha: str) -> bool:
    """Retire a persisted material test-oracle gap as adjudicated-invalid.

    Never downgrades an independently established ``RESOLVED`` gap; only an
    ``OPEN`` gap is retired, so a gap already proven fixed by a real
    regression test is left alone (REQ-004).
    """
    registry = ReviewerSessionRegistry()
    updated = False
    for session in registry.sessions_for_pr(repo_name, pr_number):
        changed = False
        for gap in session.test_oracle_gaps:
            if gap.gap_id == gap_id and gap.status == "OPEN":
                gap.status = "INVALID"
                gap.resolution_evidence = f"Overruled by authorized adjudication decision `{decision_id}`: {rationale}"
                gap.resolution_head_sha = head_sha
                changed = True
                updated = True
        if changed:
            registry.save(session)
    return updated


def _reopen_test_oracle_gap(repo_name: str, pr_number: int, gap_id: str) -> bool:
    """Reverse a gap this adjudication effect previously retired as invalid."""
    registry = ReviewerSessionRegistry()
    reopened = False
    for session in registry.sessions_for_pr(repo_name, pr_number):
        changed = False
        for gap in session.test_oracle_gaps:
            if gap.gap_id == gap_id and gap.status == "INVALID":
                gap.status = "OPEN"
                gap.resolution_evidence = ""
                gap.resolution_head_sha = ""
                changed = True
                reopened = True
        if changed:
            registry.save(session)
    return reopened


_ADJUDICATION_EFFECT_OUTCOMES = {
    "delivered": Outcome.COMPLETED,
    "retired": Outcome.COMPLETED,
    "reconciled": Outcome.COMPLETED,
    "pending": Outcome.DEFERRED,
    "unknown": Outcome.UNKNOWN,
    "reconciliation-required": Outcome.BLOCKED,
}


def _record_adjudication_effect_stage(pr_number: int, effect_kind: str, context_id: str, decision_id: str, status: str, gap_id: str = "") -> None:
    """Record one applied (or attempted) adjudication effect for the dashboard.

    A distinct outcome per REQ-010's processing-status distinctions: repair
    delivery pending/confirmed/unknown, scoped retirement pending/applied,
    and reconciliation-required for a reversed overrule that could not be
    confirmed reversed on GitHub.
    """
    facts: Dict[str, Any] = {"effect_kind": effect_kind, "context_id": context_id, "decision_id": decision_id, "status": status}
    if gap_id:
        facts["gap_id"] = gap_id
    outcome = _ADJUDICATION_EFFECT_OUTCOMES.get(status, Outcome.UNKNOWN)
    if effect_kind == "SCOPED_FIX":
        outcome = Outcome.ACCEPTED_HANDOFF if status == "accepted" else Outcome.FAILED if status == "remote_rejected" else Outcome.DEFERRED if status.startswith("held_") or status == "already_accepted" else Outcome.UNKNOWN
    _record_pr_stage(pr_number, "pr.review-adjudication-effect", f"pr#{pr_number} review adjudication effect ({effect_kind})", outcome, facts)


def _apply_review_adjudication_effects(repo_name: str, pr_number: int, pr_data: Dict[str, Any], github_client: Any) -> Tuple[PRActionList, bool]:
    """Apply every authorized adjudication decision's owned effect for this PR.

    Returns the actions taken plus whether ordinary same-head validation
    suppression must be bypassed this pass because a real adjudication
    effect is newly effective or still unconfirmed (REQ-002, REQ-003,
    REQ-004, REQ-007).
    """
    actions = PRActionList()
    try:
        snapshots = _current_adjudication_ledger_snapshots(repo_name, pr_number, github_client)
    except Exception as exc:
        logger.warning(f"Could not evaluate review adjudication effects for PR #{pr_number}: {exc}")
        return actions, False
    if not snapshots:
        return actions, False
    effect_store = _get_adjudication_effect_store()
    plan = plan_adjudication_effects(snapshots, effect_store)
    if not plan:
        return actions, effect_store.force_revalidation_needed(repo_name, pr_number)

    # Reconcile a reversed OVERRULE before applying whatever the new current
    # disposition is: both can target the same context_id journal row in this
    # same pass (e.g. a fresh UPHOLD superseding a retired OVERRULE), and the
    # row must end this pass reflecting the current disposition's own
    # delivery/retirement status, not the stale reconciliation outcome.
    for reopen in plan.reopens:
        try:
            effect_store.begin(reopen.context_id, repo_name, pr_number, reopen.decision_id, reopen.head_sha, reopen.contract_digest, reopen.verdict, gap_id=reopen.gap_id)
        except Exception as exc:
            logger.error(f"Could not durably record adjudication reconciliation for PR #{pr_number}: {exc}")
            continue
        reopened_gap = bool(reopen.gap_id) and _reopen_test_oracle_gap(repo_name, pr_number, reopen.gap_id)
        try:
            github_client.unresolve_review_thread(reopen.thread_id)
            note = f" and reopened material test-oracle gap `{reopen.gap_id}`" if reopened_gap else ""
            actions.append(f"Reversed a superseded or revoked adjudication overrule on PR #{pr_number}{note}")
            effect_store.finish(reopen.context_id, "reconciled", gap_id=reopen.gap_id)
            _record_adjudication_effect_stage(pr_number, "REOPEN", reopen.context_id, reopen.decision_id, "reconciled", gap_id=reopen.gap_id)
        except Exception as exc:
            logger.warning(f"Could not reverse a superseded adjudication overrule for PR #{pr_number}: {exc}")
            actions.append(f"A superseded adjudication overrule on PR #{pr_number} could not be reversed on GitHub and remains a merge blocker until it is: {exc}")
            effect_store.finish(reopen.context_id, "reconciliation-required", gap_id=reopen.gap_id)
            _record_adjudication_effect_stage(pr_number, "REOPEN", reopen.context_id, reopen.decision_id, "reconciliation-required", gap_id=reopen.gap_id)

    scoped_pass = any(item.scoped_followup is not None for item in plan.upholds)
    for upheld in plan.upholds:
        if scoped_pass and upheld.scoped_followup is None:
            actions.append(f"Unscoped adjudicated correction remains held during scoped admission for PR #{pr_number}")
            continue
        if upheld.scoped_followup is not None:
            status = "held_source"
            try:
                from .scoped_review_followup import deliver_scoped_followup

                origin = _resolve_cloud_task_origin(repo_name, pr_data, github_client).origin
                scoped = upheld.scoped_followup
                metadata = github_client.get_pull_request_repair_metadata_strict(repo_name, pr_number)
                target = resolve_existing_pr_repair_target(repo_name, {**pr_data, "head": {"sha": metadata.head_sha, "ref": metadata.head_ref}, "base": {"ref": metadata.base_ref}})

                def current_source() -> bool:
                    if origin is None or origin.provider != "codex-cloud" or not origin.attribution_token or origin.task_id != scoped.task_id or _revalidate_cloud_origin(repo_name, pr_number, origin, github_client=github_client):
                        return False
                    live = github_client.get_pull_request_metadata_strict(repo_name, pr_number)
                    if not isinstance(live, dict) or live.get("number") != pr_number or live.get("state") != "open" or live.get("merged") is True:
                        return False
                    fresh = github_client.get_pull_request_repair_metadata_strict(repo_name, pr_number)
                    if fresh != metadata or fresh.head_sha != upheld.head_sha or not new_work_allowed():
                        return False
                    if effect_store.force_revalidation_needed(repo_name, pr_number):
                        return False
                    exhaustion = check_pr_repair_exhaustion(repo_name, pr_number)
                    if exhaustion and exhaustion.is_exhausted:
                        return False
                    latest = _current_adjudication_ledger_snapshots(repo_name, pr_number, github_client)
                    return any(item.context is not None and item.context.context_id == upheld.context_id and item.result.status is AdjudicationStatus.APPLICABLE and item.result.decision_id == upheld.decision_id and item.source_comment_id == upheld.source_comment_id for item in latest)

                def send_scoped(prompt: str, identity: str, final_authority_check: Callable[[], bool]) -> str:
                    if origin is None:
                        return "held_owner"
                    try:
                        with _pr_automation_client_scope(github_client):
                            accepted = _send_followup_with_quota_admission(origin.client, repo_name, scoped.task_id, prompt, (identity,), repair_target=target, final_authority_check=final_authority_check)
                    except Exception:
                        if origin.client.consume_followup_rejection(scoped.task_id, (identity,)):
                            return "remote_rejected"
                        raise
                    if accepted:
                        return "accepted"
                    if origin.client.consume_followup_duplicate_guard(scoped.task_id, (identity,)):
                        return "held_native_duplicate"
                    if origin.client.consume_followup_rejection(scoped.task_id, (identity,)):
                        return "remote_rejected"
                    return "delivery_unknown"

                if target is not None and origin is not None:
                    with _pr_automation_client_scope(github_client):
                        status = deliver_scoped_followup(
                            _cloud_review_repair_state_path(repo_name),
                            target,
                            upheld,
                            current_source,
                            send_scoped,
                        )
            except Exception as exc:
                logger.warning(f"Scoped adjudicated correction remains fenced for PR #{pr_number}: {exc}")
                status = "delivery_unknown"
            actions.append(f"Scoped adjudicated correction for PR #{pr_number}: {status}")
            _record_adjudication_effect_stage(pr_number, "SCOPED_FIX", upheld.context_id, upheld.decision_id, status)
            continue
        try:
            effect_store.begin(upheld.context_id, repo_name, pr_number, upheld.decision_id, upheld.head_sha, upheld.contract_digest, "UPHOLD")
        except Exception as exc:
            logger.error(f"Could not durably record adjudication effect for PR #{pr_number}: {exc}")
            continue
        status = "unknown"
        try:
            route = _select_review_repair_route(repo_name, pr_data, github_client)
            resolution = _resolve_cloud_task_origin(repo_name, pr_data, github_client, review_route=route) if route.disposition is ReviewRepairRouteDisposition.CLOUD else CloudTaskOriginResolution(reason=route.reason)
            if resolution.origin is None:
                actions.append(f"Adjudicated repair for PR #{pr_number} was not delivered: {resolution.reason}")
                status = "pending"
            else:
                provider, task_id, client = resolution.origin.provider, resolution.origin.task_id, resolution.origin.client
                from .cloud_task_client_base import CloudTaskClientBase

                if getattr(type(client), "send_followup", None) is CloudTaskClientBase.send_followup:
                    actions.append(f"Adjudicated repair for PR #{pr_number} was not delivered: cloud provider '{provider}' does not support follow-up delivery")
                    status = "pending"
                else:
                    live_metadata = github_client.get_pull_request_repair_metadata_strict(repo_name, pr_number)
                    live_pr_data = dict(pr_data)
                    live_pr_data["head"] = {"ref": live_metadata.head_ref, "sha": live_metadata.head_sha}
                    live_pr_data["base"] = {"ref": live_metadata.base_ref}
                    target = resolve_existing_pr_repair_target(repo_name, live_pr_data)
                    if not target:
                        actions.append(f"Adjudicated repair for PR #{pr_number} was not delivered: current PR head/base branch metadata is unavailable")
                        status = "pending"
                    else:
                        details = Template(get_prompt_template("codex_cloud.adjudication_upheld_repair_details")).safe_substitute(rationale=upheld.rationale, raw_finding=upheld.raw_finding)
                        prompt = build_existing_pr_repair_prompt(target, details, github_client=github_client)
                        attribution_error = _revalidate_cloud_origin(repo_name, pr_number, resolution.origin, github_client=github_client)
                        if attribution_error:
                            actions.append(f"Adjudicated repair for PR #{pr_number} was not delivered: {attribution_error}")
                            status = "pending"
                            continue
                        with _pr_automation_client_scope(github_client):
                            accepted = _send_followup_with_quota_admission(client, repo_name, task_id, prompt, (upheld.decision_id,) if provider == "codex-cloud" else (), repair_target=target, final_authority_check=resolution.origin.source_authority)
                        if accepted:
                            actions.append(f"Requested {provider} task '{task_id}' to apply an authorized bounded correction for PR #{pr_number}")
                            status = "delivered"
                        else:
                            actions.append(f"Adjudicated repair for PR #{pr_number} was not delivered: {provider} task '{task_id}' rejected follow-up delivery")
                            status = "pending"
        except Exception as exc:
            logger.warning(f"Adjudicated repair delivery failed for PR #{pr_number}: {exc}")
            actions.append(f"Adjudicated repair for PR #{pr_number} was not confirmed delivered: {exc}")
            status = "unknown"
        effect_store.finish(upheld.context_id, status)
        _record_adjudication_effect_stage(pr_number, "UPHOLD", upheld.context_id, upheld.decision_id, status)

    for overrule in plan.overrules:
        refusal = _pr_automation_new_effect_refusal(github_client, repo_name, pr_number)
        if refusal:
            actions.append(refusal)
            break
        try:
            effect_store.begin(overrule.context_id, repo_name, pr_number, overrule.decision_id, overrule.head_sha, overrule.contract_digest, "OVERRULE", gap_id=overrule.gap_id or "")
        except Exception as exc:
            logger.error(f"Could not durably record adjudication effect for PR #{pr_number}: {exc}")
            continue
        gap_note = ""
        if overrule.gap_id and not overrule.gap_still_contributed_elsewhere:
            refusal = _pr_automation_new_effect_refusal(github_client, repo_name, pr_number)
            if refusal:
                actions.append(refusal)
                effect_store.finish(overrule.context_id, "pending", gap_id=overrule.gap_id or "")
                break
            if _mark_test_oracle_gap_invalid(repo_name, pr_number, overrule.gap_id, overrule.decision_id, overrule.rationale, overrule.head_sha):
                gap_note = f" and retired material test-oracle gap `{overrule.gap_id}`"
        elif overrule.gap_id:
            gap_note = f" (material test-oracle gap `{overrule.gap_id}` remains open: another live finding still contributes to it)"

        status = "unknown"
        try:
            explanation = format_overrule_explanation(overrule.decision_id, overrule.rationale)
            refusal = _pr_automation_new_effect_refusal(github_client, repo_name, pr_number)
            if refusal:
                actions.append(refusal)
                effect_store.finish(overrule.context_id, "pending", gap_id=overrule.gap_id or "")
                break
            github_client.reply_to_review_thread(repo_name, pr_number, overrule.root_comment_id, explanation)
            # Re-check immediately before the resolve mutation: a concurrent
            # writer (e.g. the Dashboard write boundary) may have superseded
            # or revoked this exact decision since the plan was computed.
            fresh = _current_adjudication_ledger_snapshots(repo_name, pr_number, github_client)
            fresh_result = next((snap.result for snap in fresh if snap.context is not None and snap.context.context_id == overrule.context_id), None)
            if fresh_result is None or fresh_result.status != AdjudicationStatus.APPLICABLE or fresh_result.verdict != "OVERRULE" or fresh_result.decision_id != overrule.decision_id:
                actions.append(f"Overruled finding on PR #{pr_number} was not resolved on GitHub: the decision is no longer current")
                status = "pending"
            else:
                refusal = _pr_automation_new_effect_refusal(github_client, repo_name, pr_number)
                if refusal:
                    actions.append(refusal)
                    effect_store.finish(overrule.context_id, "pending", gap_id=overrule.gap_id or "")
                    break
                github_client.resolve_review_thread(overrule.thread_id)
                actions.append(f"Retired an overruled finding on PR #{pr_number}{gap_note}")
                status = "retired"
        except Exception as exc:
            logger.warning(f"Could not resolve overruled review thread for PR #{pr_number}: {exc}")
            actions.append(f"Overruled finding on PR #{pr_number} was not confirmed resolved on GitHub: {exc}")
            status = "unknown"
        effect_store.finish(overrule.context_id, status, gap_id=overrule.gap_id or "")
        _record_adjudication_effect_stage(pr_number, "OVERRULE", overrule.context_id, overrule.decision_id, status, gap_id=overrule.gap_id or "")

    return actions, effect_store.force_revalidation_needed(repo_name, pr_number)


def _delegate_cloud_merge_conflict_repair_result(
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Optional[Any] = None,
    *,
    resolved_origin: Optional[Tuple[Any, str]] = None,
    resolved_provider: str = "",
) -> CloudConflictDelegationResult:
    """Fence journal reconciliation and transport against overlapping senders."""
    state_path = _cloud_conflict_state_path(repo_name)
    delivery_lock = lock_path(repo_name, state_path, "cloud-conflict-delivery")
    try:
        ensure_lock_directory(delivery_lock)
        # Do not wait while an existing sender may hold an implementation lock.
        # This order avoids a journal/implementation-owner lock inversion.
        with file_lock(delivery_lock, timeout=0.0, reentrant=False):
            return _delegate_cloud_merge_conflict_repair_locked(
                repo_name,
                pr_data,
                github_client,
                resolved_origin=resolved_origin,
                resolved_provider=resolved_provider,
            )
    except LockAcquisitionTimeout as exc:
        retry_not_before = time.time() + 1.0
        reason = f"cloud conflict delivery coordination is unavailable: {exc}"
        logger.warning(reason)
        return CloudConflictDelegationResult(reason=reason, deferred=True, retry_not_before=retry_not_before)
    except (OSError, RuntimeError) as exc:
        reason = f"cloud conflict delivery coordination is unavailable: {exc}"
        logger.warning(reason)
        return CloudConflictDelegationResult(reason=reason)


def _delegate_cloud_merge_conflict_repair_locked(
    repo_name: str,
    pr_data: dict,
    github_client: Optional[Any] = None,
    *,
    resolved_origin: Optional[Tuple[Any, str]] = None,
    resolved_provider: str = "",
) -> CloudConflictDelegationResult:
    """Delegate a current conflict to its originating cloud session when possible.

    ``True`` means this conflict state was either just delegated or was already
    delegated, so local repair must stop for this processing pass. ``False``
    preserves the caller's existing fallback path.
    """
    origin = resolved_origin if resolved_origin is not None else _resolve_cloud_conflict_origin(repo_name, pr_data, github_client)
    if origin is None:
        return CloudConflictDelegationResult(reason="no originating cloud implementation session could be resolved")
    client, task_id = origin
    provider = resolved_provider or str(getattr(client, "backend_name", "") or ("codex-cloud" if task_id.startswith("task_e_") else "unknown"))

    # An inherited default method means that the provider does not opt in to
    # follow-up work. Do not use continue_if_paused as a substitute.
    from .cloud_task_client_base import CloudTaskClientBase

    if type(client).send_followup is CloudTaskClientBase.send_followup:
        return CloudConflictDelegationResult(reason=f"cloud provider for session '{task_id}' does not support repair follow-up")

    raw_pr_number = pr_data.get("number")
    if not isinstance(raw_pr_number, int) or isinstance(raw_pr_number, bool):
        return CloudConflictDelegationResult(reason="the PR number required for repair is unavailable")
    pr_number = raw_pr_number
    base = pr_data.get("base") or {}
    base_state = base.get("sha") or pr_data.get("base_sha") or pr_data.get("base_branch") or base.get("ref")
    base_ref = base.get("ref") or pr_data.get("base_branch")
    target = resolve_existing_pr_repair_target(repo_name, pr_data)
    if not target or not base_state or not base_ref:
        logger.warning(f"PR #{pr_number} lacks complete head/base metadata; cannot delegate conflict repair")
        return CloudConflictDelegationResult(reason="the PR head/base metadata required for repair is unavailable")

    fingerprint = f"{repo_name}#{pr_number}:{target.head_sha}:{base_ref}:{base_state}:{task_id}"
    delivery_reader = getattr(type(client), "get_followup_delivery", None)
    logical_identity = "merge-conflict-repair:" + hashlib.sha256(fingerprint.encode("utf-8")).hexdigest() if callable(delivery_reader) else ""
    retained_wait = get_claude_followup_wait_store().get(repo_name, task_id, "merge-conflict-repair", fingerprint)
    if retained_wait and (retained_wait.certainty is DeliveryCertainty.INDETERMINATE or retained_wait.retry_not_before > time.time()):
        return CloudConflictDelegationResult(
            reason=f"Claude quota wait is active until {retained_wait.retry_not_before}",
            deferred=True,
            retry_not_before=retained_wait.retry_not_before,
            provider=provider,
            task_id=task_id,
            receipt_identity=logical_identity,
        )
    provider_label = "Codex Cloud" if provider == "codex-cloud" else provider
    accepted_action = f"{provider_label} task '{task_id}' accepted merge-conflict-repair follow-up for " f"PR #{pr_number} at head {target.head_sha}"
    state_path = _cloud_conflict_state_path(repo_name)
    with _cloud_conflict_delivery_lock:
        delivered: dict[str, CloudConflictDeliveryRecord] = {}
        try:
            delivered = _load_cloud_conflict_deliveries(state_path)
        except (OSError, ValueError) as exc:
            logger.warning(f"Could not read cloud conflict repair state: {exc}")
            return CloudConflictDelegationResult(reason=f"prior repair delivery state could not be read: {exc}")

        existing = delivered.get(fingerprint)
        if existing is None:
            # Refs were added to the identity after the original journal had
            # already shipped. A legacy pending send has unknown delivery and
            # therefore still fences replay for the same H/B SHA and owner. A
            # legacy confirmed receipt cannot establish acceptance for this
            # ref-specific identity, so it deliberately does not match here.
            legacy_fingerprints = (
                f"{repo_name}#{pr_number}:{target.head_sha}:{base_state}:{task_id}",
                f"{repo_name}#{pr_number}:{target.head_sha}:{base_state}",
            )
            existing = next(
                (record for key in legacy_fingerprints if (record := delivered.get(key)) is not None and record.status == "pending" and record.task_id == task_id),
                None,
            )
        if existing and existing.status == "pending" and existing.logical_identity and existing.logical_identity == logical_identity and callable(delivery_reader):
            from .codex_wham_client import FollowUpDeliveryOutcome

            try:
                delivery = delivery_reader(client, task_id, logical_identity)
            except Exception as exc:
                return CloudConflictDelegationResult(reason=f"prior conflict delivery could not be reconciled: {exc}", provider=provider, task_id=task_id, receipt_identity=logical_identity, attempt_started=True)
            if delivery is FollowUpDeliveryOutcome.DELIVERED:
                existing = CloudConflictDeliveryRecord(task_id, "confirmed", logical_identity)
                delivered[fingerprint] = existing
                _record_cloud_conflict_deliveries(state_path, delivered)
            elif delivery is FollowUpDeliveryOutcome.NOT_DELIVERED:
                # The journal lock proves no cooperating sender is still between
                # reservation and transport. The provider journal proves this
                # exact operation never reached its non-idempotent POST boundary.
                delivered.pop(fingerprint)
                existing = None
        if existing and existing.status == "confirmed":
            logger.info(f"Conflict repair for PR #{pr_number} at the current head/base state was already delegated")
            try:
                _report_cloud_conflict_followup(github_client, repo_name, pr_number, existing.task_id, target.head_sha, str(base_state))
            except Exception as exc:
                logger.warning(f"Could not publish accepted cloud conflict follow-up receipt on PR #{pr_number}: {exc}")
            return CloudConflictDelegationResult(
                delegated=True,
                reason="an equivalent repair request was already delegated",
                accepted_action=accepted_action,
                provider=provider,
                task_id=task_id,
                receipt_identity=existing.logical_identity,
            )
        if existing:
            return CloudConflictDelegationResult(
                reason=(f"delivery to originating cloud session '{existing.task_id}' has unconfirmed status; " "not resending a potentially accepted request"),
                provider=provider,
                task_id=existing.task_id,
                receipt_identity=existing.logical_identity,
                attempt_started=True,
            )

        # Reserve the conflict identity before the non-idempotent follow-up call.
        # Pending state prevents speculative redelivery but is never evidence
        # that the cloud session accepted the request. If this write fails, do not send.
        delivered[fingerprint] = CloudConflictDeliveryRecord(task_id=task_id, status="pending", logical_identity=logical_identity)
        try:
            _record_cloud_conflict_deliveries(state_path, delivered)
        except OSError as exc:
            logger.warning(f"Could not reserve cloud conflict repair delivery: {exc}")
            return CloudConflictDelegationResult(reason=f"a durable repair delivery receipt could not be reserved: {exc}")

    details = Template(get_prompt_template("pr.cloud_merge_conflict_repair_details")).safe_substitute(base_branch=target.base_branch)
    message = build_existing_pr_repair_prompt(target, details, github_client=github_client)
    failure_reason: Optional[str] = None
    try:
        final_origin = _resolve_cloud_task_origin(repo_name, pr_data, github_client)
        if _draft_pr_repair_authority.get() is not None or (final_origin.origin is not None and final_origin.origin.attribution_token):
            attribution_error = final_origin.reason if final_origin.origin is None else _revalidate_cloud_origin(repo_name, pr_number, final_origin.origin, github_client=github_client)
            if attribution_error or final_origin.origin is None or final_origin.origin.task_id != task_id:
                with _cloud_conflict_delivery_lock:
                    delivered.pop(fingerprint, None)
                    _record_cloud_conflict_deliveries(state_path, delivered)
                return CloudConflictDelegationResult(reason=attribution_error or "verified PR origin changed before send", deferred=_draft_pr_repair_authority.get() is not None)
        elif "Codex PR attribution is" in final_origin.reason:
            with _cloud_conflict_delivery_lock:
                delivered.pop(fingerprint, None)
                _record_cloud_conflict_deliveries(state_path, delivered)
            return CloudConflictDelegationResult(reason=final_origin.reason)
        with _pr_automation_client_scope(github_client):
            accepted = _send_followup_with_quota_admission(client, repo_name, task_id, message, (logical_identity,) if logical_identity else (), repair_target=target)
    except ClaudeFollowupHoldActive as exc:
        # This hold is raised before provider invocation. Remove only this
        # attempt's exact new reservation; an older ambiguous reservation was
        # returned above and can never reach this handler.
        with _cloud_conflict_delivery_lock:
            current = delivered.get(fingerprint)
            if current == CloudConflictDeliveryRecord(task_id=task_id, status="pending", logical_identity=logical_identity):
                delivered.pop(fingerprint)
                _record_cloud_conflict_deliveries(state_path, delivered)
        return CloudConflictDelegationResult(reason=str(exc), deferred=True, retry_not_before=exc.retry_not_before)
    except ClaudeFollowupUsageLimitError as exc:
        retry_at = _retain_claude_quota_deferral(exc, pr_number, task_id, "merge-conflict-repair", fingerprint)
        if exc.delivery_certainty is DeliveryCertainty.NOT_SENT:
            with _cloud_conflict_delivery_lock:
                delivered.pop(fingerprint, None)
                _record_cloud_conflict_deliveries(state_path, delivered)
        return CloudConflictDelegationResult(
            reason=f"Claude quota wait is active until {retry_at}",
            deferred=True,
            retry_not_before=retry_at,
        )
    except Exception as exc:
        logger.warning(f"Cloud conflict repair delegation failed for PR #{pr_number}: {exc}")
        accepted = False
        failure_reason = f"delivery to originating cloud session '{task_id}' failed: {exc}"
    if not accepted:
        if provider == "codex-cloud" and callable(delivery_reader):
            from .codex_wham_client import FollowUpDeliveryOutcome

            try:
                delivery = delivery_reader(client, task_id, logical_identity)
            except Exception:
                delivery = FollowUpDeliveryOutcome.INDETERMINATE
            if delivery is FollowUpDeliveryOutcome.DELIVERED:
                accepted = True
            elif delivery is not FollowUpDeliveryOutcome.NOT_DELIVERED:
                return CloudConflictDelegationResult(
                    reason=f"delivery to originating cloud session '{task_id}' is indeterminate; not resending a potentially accepted request",
                    provider=provider,
                    task_id=task_id,
                    receipt_identity=logical_identity,
                    attempt_started=True,
                )
    if not accepted:
        if provider == "claude-routine":
            # Claude Routine has no authoritative acknowledgement reader. Once
            # transport may have started, a false result is an indeterminate
            # provider-owned send, not permission to replay or repair locally.
            return CloudConflictDelegationResult(
                reason=f"delivery to originating cloud session '{task_id}' is indeterminate; not resending a potentially accepted request",
                provider=provider,
                task_id=task_id,
                attempt_started=True,
            )
        if failure_reason is None:
            failure_reason = f"delivery to originating cloud session '{task_id}' was rejected"
        with _cloud_conflict_delivery_lock:
            delivered.pop(fingerprint, None)
            try:
                _record_cloud_conflict_deliveries(state_path, delivered)
            except OSError as exc:
                logger.warning(f"Could not clear rejected cloud conflict repair reservation: {exc}")
                failure_reason += f"; its delivery reservation could not be cleared: {exc}"
        return CloudConflictDelegationResult(reason=failure_reason)

    get_claude_followup_wait_store().retire(repo_name, task_id, "merge-conflict-repair", fingerprint)

    with _cloud_conflict_delivery_lock:
        delivered[fingerprint] = CloudConflictDeliveryRecord(task_id=task_id, status="confirmed", logical_identity=logical_identity)
        try:
            _record_cloud_conflict_deliveries(state_path, delivered)
        except OSError as exc:
            # The request was accepted, but the pending reservation must not be
            # interpreted as confirmed on a later pass or resent speculatively.
            logger.warning(f"Could not confirm cloud conflict repair delivery: {exc}")
    logger.info(f"Delegated merge-conflict repair for PR #{pr_number} to existing cloud task {task_id}")
    try:
        _report_cloud_conflict_followup(github_client, repo_name, pr_number, task_id, target.head_sha, str(base_state))
    except Exception as exc:
        # Cloud acceptance is authoritative and must remain independent of the
        # best-effort GitHub publication. A later pass retries only this receipt.
        logger.warning(f"Could not publish accepted cloud conflict follow-up receipt on PR #{pr_number}: {exc}")
    return CloudConflictDelegationResult(
        delegated=True,
        reason=f"repair was delivered to cloud session '{task_id}'",
        accepted_action=accepted_action,
        provider=provider,
        task_id=task_id,
        attempt_started=True,
        receipt_identity=logical_identity,
    )


def _delegate_cloud_merge_conflict_repair(
    repo_name: str,
    pr_data: Dict[str, Any],
    github_client: Optional[Any] = None,
) -> bool:
    """Return whether cloud conflict repair was delegated or deduplicated."""
    return bool(_delegate_cloud_merge_conflict_repair_result(repo_name, pr_data, github_client))


def _report_codex_ci_delivery(github_client: Any, repo_name: str, pr_number: int, task_id: str, native_identity: str) -> str:
    """Keep a definite notice refusal separate from the accepted native request."""
    identity = None
    store = None
    authority_reader = getattr(github_client, "authority_key_for", None)
    if native_identity and callable(authority_reader):
        authority = authority_reader(repo_name, required_permissions={"issues": "write"})
        if not isinstance(authority, str) or not authority:
            raise RuntimeError("CI notification reporting authority is unavailable")
        revision = hashlib.sha256(json.dumps([task_id, native_identity, authority], separators=(",", ":")).encode()).hexdigest()
        identity = WorkIdentity(repo_name, f"pr:{pr_number}", "codex-ci-status-notification", revision)
        store = get_pending_work_store(repo_name)
        retained = store.get(identity)
        if retained is not None and retained.reason is PendingReason.FORBIDDEN:
            _record_pr_stage(pr_number, "pr.ci-repair-notification", f"pr#{pr_number} CI repair notice refused", Outcome.BLOCKED, {"native_request_identity": native_identity, "delivery_confirmed": True, "notification_outcome": "forbidden", "retained": True})
            return f"Codex Cloud delivery accepted; status comment on PR #{pr_number} remains forbidden for this delivery and reporting authority; no comment attempted"

    comment_body = "🤖 Auto-Coder: CI checks failed. I've requested continuation from Codex Cloud to resolve the failures. Please wait for updates."
    try:
        posted = _add_unique_pr_comment(github_client, repo_name, pr_number, comment_body)
    except GitHubRequestError as exc:
        outcome = exc.outcome
        context = outcome.context
        # Only the exact comment POST's received ordinary denial is durable.
        # Read failures, quota 403s and ambiguous writes retain their old path.
        if (
            identity is not None
            and store is not None
            and outcome.classification is GitHubApiOutcome.FORBIDDEN
            and outcome.status == 403
            and outcome.delivery is GitHubDeliveryCertainty.HTTP_RESPONSE_RECEIVED
            and outcome.provenance is RequestProvenance.NETWORK
            and context.api_origin == "https://api.github.com"
            and context.method == "POST"
            and context.kind == "mutation"
            and context.repository == repo_name
            and context.item == str(pr_number)
            and context.endpoint_template == f"/repos/{repo_name}/issues/{{id}}/comments"
        ):
            store.defer(identity, exc, ("publish-status-comment",))
            _record_pr_stage(pr_number, "pr.ci-repair-notification", f"pr#{pr_number} CI repair notice refused", Outcome.BLOCKED, {"native_request_identity": native_identity, "delivery_confirmed": True, "notification_outcome": "forbidden", "retained": False})
            return f"Codex Cloud delivery accepted; status comment on PR #{pr_number} refused by GitHub (forbidden); retained for this delivery and reporting authority"
        raise
    if posted:
        return f"Posted comment on PR #{pr_number} stating that a fix has been requested from Codex Cloud"
    return f"Skipped duplicate Codex Cloud fix-request comment on PR #{pr_number}"


def _send_codex_cloud_error_feedback(
    repo_name: str,
    pr_data: Dict[str, Any],
    failed_checks: List[Dict[str, Any]],
    config: AutomationConfig,
    github_client: Optional[Any] = None,
    force: bool = False,
) -> CodexCloudFeedbackResult:
    """Send continuation request via continue_if_paused to Codex Cloud for Codex-created PRs.

    Args:
        repo_name: Repository name (owner/repo)
        pr_data: PR data dictionary
        failed_checks: List of failed GitHub Actions checks
        config: AutomationConfig instance
        github_client: Optional GitHub client instance
        force: If True, bypass cooldown and duplicate/indeterminate checks

    Returns:
        Structured delivery status and action strings describing what was done.
    """
    actions = []
    pr_number = pr_data["number"]

    exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
    if exhaustion_info and exhaustion_info.is_exhausted:
        publish_exhaustion_comment_deduped(github_client, repo_name, pr_number, exhaustion_info)
        return CodexCloudFeedbackResult(
            delivered=False,
            retryable=False,
            actions=(f"Codex Cloud continuation not delivered for PR #{pr_number}: automatic repair allowance is exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}",),
        )

    try:
        resolution = _resolve_cloud_task_origin(repo_name, pr_data, github_client)
        if resolution.origin is None:
            if pr_data.get("_codex_pr_attribution_required") or _draft_pr_repair_authority.get() is not None:
                actions.append(f"Cannot resume Codex Cloud task for PR #{pr_number}: {resolution.reason}")
                return CodexCloudFeedbackResult(retryable=True, actions=tuple(actions), deferred=_draft_pr_repair_authority.get() is not None)
            task_id = _resolve_codex_cloud_task_id(repo_name, pr_data, github_client)
            if not task_id:
                actions.append(f"Cannot resume Codex Cloud task for PR #{pr_number}: no valid Codex task ID found")
                return CodexCloudFeedbackResult(retryable=True, actions=tuple(actions))
            from .codex_cloud_client import CodexCloudClient

            selected_origin = CloudTaskOrigin("codex-cloud", task_id, CodexCloudClient(repo_name=repo_name))
        else:
            selected_origin = resolution.origin
        if selected_origin.provider != "codex-cloud":
            actions.append(f"Cannot resume Codex Cloud task for PR #{pr_number}: verified provider is '{selected_origin.provider}'")
            return CodexCloudFeedbackResult(retryable=True, actions=tuple(actions))
        task_id = selected_origin.task_id

        logger.info(f"Triggering continue_if_paused for Codex Cloud task '{task_id}' on PR #{pr_number}")
        client = selected_origin.client

        target = resolve_existing_pr_repair_target(repo_name, pr_data)
        if not new_work_allowed():
            actions.append(f"Deferred Codex Cloud continuation for PR #{pr_number}: graceful shutdown is draining")
            return CodexCloudFeedbackResult(retryable=True, actions=tuple(actions), deferred=True)
        expected_head = str(pr_data.get("head", {}).get("sha") or "")
        with _pr_automation_client_scope(github_client), current_ci_failure_authority(github_client, repo_name, pr_number, expected_head, recovery_policies=getattr(config, "CI_CANCELLATION_RECOVERY", ())) as authority:
            if not authority.allowed:
                actions.append(f"Deferred Codex Cloud continuation for PR #{pr_number}: {authority.reason}")
                return CodexCloudFeedbackResult(retryable=True, actions=tuple(actions), deferred=True)
            logger.info(f"Initiating Codex Cloud CI repair for PR #{pr_number}; " f"head={expected_head} failures={authority.failure_identities}")
            attribution_error = _revalidate_cloud_origin(repo_name, pr_number, selected_origin, github_client=github_client)
            if attribution_error:
                actions.append(f"Deferred Codex Cloud continuation for PR #{pr_number}: {attribution_error}")
                return CodexCloudFeedbackResult(retryable=True, actions=tuple(actions), deferred=True)
            # The caller's failed_checks can predate final admission. Only the
            # current immutable observation supplies request identity and evidence.
            feedback = build_ci_repair_feedback(authority)
            details = render_prompt("codex_cloud.ci_review_repair_details", include_header=target is None, current_ci_evidence=feedback.evidence_json)
            prompt = build_existing_pr_repair_prompt(target, details, github_client=github_client) if target else details
            kwargs: dict[str, Any] = {"prompt": prompt, "logical_identities": (feedback.logical_identity,)}
            if callable(getattr(type(client), "send_existing_pr_followup", None)):
                kwargs["new_effect_authorizer"] = lambda: _pr_automation_decision(github_client, repo_name, pr_number).allowed
                if target is not None:
                    kwargs["repair_target"] = target
            if force:
                kwargs["force"] = True
            guard = _pr_automation_decision(github_client, repo_name, pr_number)
            if not guard.allowed:
                actions.append(guard.reason)
                return CodexCloudFeedbackResult(retryable=not guard.blocked, actions=tuple(actions), deferred=True)
            continuation = None
            with _new_pr_correction_request(repo_name, pr_number, github_client):
                if callable(getattr(type(client), "continue_ci_repair", None)):

                    def authorize_ci_recovery() -> bool:
                        decision = _pr_automation_decision(github_client, repo_name, pr_number)
                        if not decision.allowed or decision.head_sha != expected_head or target is None or github_client is None:
                            return False
                        current_pr = github_client.get_pull_request_metadata_strict(repo_name, pr_number)
                        if not isinstance(current_pr, dict) or current_pr.get("state") != "open" or current_pr.get("merged") is True or current_pr.get("merged_at") is not None:
                            return False
                        if resolve_existing_pr_repair_target(repo_name, current_pr) != target:
                            return False
                        return not _revalidate_cloud_origin(repo_name, pr_number, selected_origin, github_client=github_client)

                    continuation = client.continue_ci_repair(task_id, github=github_client, recovery_effect_authorizer=authorize_ci_recovery, **kwargs)
                    resumed = continuation.delivered
                else:
                    resumed = client.continue_if_paused(task_id, **kwargs)
            if continuation is not None and continuation.reason:
                actions.append(continuation.reason)

        if resumed:
            delivery_facts = {
                "task_id": task_id,
                "head_sha": expected_head,
                "ci_request_identity": feedback.logical_identity,
                "ci_failure_identities": sorted(set(authority.failure_identities)),
                "delivery_confirmed": True,
                "attempt_started": None,
                "ci_success": False,
            }
            label = "CI repair delivery"
            if continuation is not None:
                delivery_facts.update(
                    native_request_identity=continuation.logical_identity,
                    new_request_sent=continuation.new_request_sent,
                    recovery_of=continuation.recovery_of,
                    failed_turn_id=continuation.failed_turn_id,
                )
                if continuation.recovery_of:
                    delivery_facts["effect"] = "failed-execution-recovery"
                    label = "CI failed-execution recovery"
            _record_pr_stage(pr_number, "pr.ci-repair-request", f"pr#{pr_number} {label}", Outcome.ACCEPTED_HANDOFF, delivery_facts)
            get_trace_logger().log(
                "Codex Cloud Feedback",
                f"Confirmed continuation delivery to Codex Cloud task '{task_id}' for PR #{pr_number}",
                item_type="pr",
                item_number=pr_number,
                details=delivery_facts,
            )
            actions.append(f"Confirmed continuation delivery to Codex Cloud task '{task_id}' for PR #{pr_number} (new or previously accepted)")

            # Post a comment on the PR if github_client is available
            if github_client:
                try:
                    actions.append(_report_codex_ci_delivery(github_client, repo_name, pr_number, task_id, continuation.logical_identity if continuation is not None else ""))
                except Exception as e:
                    error_msg = f"Failed to post comment on PR #{pr_number}: {e}"
                    logger.error(error_msg)
                    actions.append(error_msg)
            else:
                actions.append(f"Skipped posting comment on PR #{pr_number}: no GitHub client available")
        else:
            guard = _pr_automation_decision(github_client, repo_name, pr_number)
            if not guard.allowed:
                actions.append(guard.reason)
                return CodexCloudFeedbackResult(retryable=not guard.blocked, actions=tuple(actions), deferred=True)
            actions.append(f"Codex Cloud task '{task_id}' could not be resumed for PR #{pr_number}")
            return CodexCloudFeedbackResult(retryable=True, actions=tuple(actions))

    except PRAutomationRefused as exc:
        actions.append(exc.decision.reason)
        return CodexCloudFeedbackResult(retryable=not exc.decision.blocked, actions=tuple(actions), deferred=True)
    except Exception as e:
        error_msg = f"Error resuming Codex Cloud task for PR #{pr_number}: {e}"
        logger.error(error_msg)
        actions.append(error_msg)
        return CodexCloudFeedbackResult(retryable=True, actions=tuple(actions))

    return CodexCloudFeedbackResult(delivered=True, actions=tuple(actions))


def _send_adversarial_validation_feedback_to_cloud_task(
    repo_name: str,
    pr_data: Dict[str, Any],
    head_sha: str,
    validation_report: str,
    github_client: Optional[Any] = None,
    actionable_feedback: Sequence[str] = (),
    config: Optional[AutomationConfig] = None,
    canonical_blocker_ids: Sequence[str] = (),
    repair_only_thread_ids: Optional[Tuple[str, ...]] = None,
    resolved_root_authority: Optional[Callable[[], Tuple[int, ...]]] = None,
    requirement_observations: Sequence[Any] = (),
    confirmed_gaps: Sequence[TestOracleGap] = (),
    accepted_review: Optional[AdversarialValidationResult] = None,
) -> List[str]:
    """Route validated findings to explicit-local repair or the owning task.

    ``canonical_blocker_ids`` name the already-associated blockers the feedback
    corrects, so the bounded bundle carries their original identity and scope
    instead of being reconstructed from rendered text.
    """
    pr_number = pr_data["number"]
    if repair_only_thread_ids is not None and resolved_root_authority is not None:
        return CloudReviewRepairResult([f"Repair-only delivery for PR #{pr_number} cannot use ordinary resolved-root authority"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE)
    exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
    if exhaustion_info and exhaustion_info.is_exhausted:
        if repair_only_thread_ids is None:
            publish_exhaustion_comment_deduped(github_client, repo_name, pr_number, exhaustion_info)
        return CloudReviewRepairResult([f"Adversarial feedback was not delivered for PR #{pr_number}: automatic repair allowance is exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}"], wait_reason=WAIT_ALLOWANCE_EXHAUSTED)

    if not new_work_allowed():
        return [f"Deferred adversarial correction feedback for PR #{pr_number}: graceful shutdown is draining"]
    canonical_roots: Optional[Set[int]] = None
    canonical_owner_roots: Dict[str, Set[int]] = {}
    if canonical_blocker_ids:
        try:
            selected_snapshot = CanonicalPRBlockerLedger().get_snapshot("https://api.github.com", repo_name, pr_number, require_retained_state=True)
            selected_blockers = [selected_snapshot.get_blocker(blocker_id) for blocker_id in canonical_blocker_ids]
            if any(blocker is None or blocker not in selected_snapshot.get_open_blockers() for blocker in selected_blockers):
                raise RuntimeError("a selected canonical correction is unavailable or closed")
            canonical_owner_roots = {blocker.blocker_id: set(blocker.get_root_comment_ids()) for blocker in selected_blockers if blocker is not None}
            canonical_roots = {root for roots in canonical_owner_roots.values() for root in roots}
            if any(not roots for roots in canonical_owner_roots.values()):
                raise RuntimeError("selected canonical corrections have no authenticated roots")
        except Exception as exc:
            return CloudReviewRepairResult([f"Corrective feedback for PR #{pr_number} is waiting for canonical root authority: {exc}"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE)
    route = _select_review_repair_route(repo_name, pr_data, github_client)
    try:
        resolved_roots = resolved_root_authority() if resolved_root_authority is not None else ()
    except Exception as exc:
        return CloudReviewRepairResult([f"Resolved-root repair for PR #{pr_number} is waiting: {exc}"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE)
    if resolved_roots and route.disposition is not ReviewRepairRouteDisposition.CLOUD:
        return CloudReviewRepairResult([f"Resolved-root repair for PR #{pr_number} requires a supported existing cloud owner"], deferred=True, wait_reason=WAIT_ROUTE_UNAVAILABLE)
    if route.disposition is not ReviewRepairRouteDisposition.CLOUD:
        if repair_only_thread_ids is not None:
            return CloudReviewRepairResult([f"Repair-only delivery for PR #{pr_number} requires an existing cloud owner"], deferred=True)
        if not route.synchronous:
            return CloudReviewRepairResult([f"Review repair routing {route.disposition.value} for PR #{pr_number}: {route.reason}"], deferred=route.defer_correction, route_disposition=route.disposition.value)
        if github_client is None:
            return CloudReviewRepairResult([f"Cannot identify actionable adversarial feedback for PR #{pr_number}; GitHub client is unavailable"], route_disposition="UNAVAILABLE")
        try:
            review_threads = github_client.get_pr_review_threads_strict(repo_name, pr_number)
            if canonical_roots is not None:
                review_threads = [thread for thread in review_threads if not thread.is_resolved and thread.comments and thread.comments[0].database_id in canonical_roots and _adversarial_feedback_matches_request(thread.comments[0].body, set(actionable_feedback))]
                observed_roots = {thread.comments[0].database_id for thread in review_threads}
                if any(not observed_roots.intersection(roots) for roots in canonical_owner_roots.values()):
                    return CloudReviewRepairResult([f"Corrective feedback for PR #{pr_number} is waiting for all selected canonical roots to be observable and actionable"], deferred=True, route_disposition="LOCAL_REQUIRED", wait_reason=WAIT_ASSOCIATION_EVIDENCE)
        except Exception as exc:
            return CloudReviewRepairResult([f"Cannot identify actionable adversarial feedback for PR #{pr_number}: {exc}"], route_disposition="UNAVAILABLE")
        # Freshly rendered findings can differ from their retained native roots.
        # Exact report dispositions still authorize those original identities.
        requested_feedback = (
            tuple(actionable_feedback)
            if canonical_blocker_ids
            else tuple(
                dict.fromkeys(
                    (
                        *actionable_feedback,
                        *(thread.comments[0].body for thread in review_threads if not thread.is_resolved and thread.comments and thread.comments[0].body.startswith(_ADVERSARIAL_THREAD_HEADINGS) and _adversarial_feedback_belongs_to_report(thread.comments[0].body, validation_report, thread.id)),
                    )
                )
            )
        )
        if canonical_blocker_ids and requirement_observations:
            target = resolve_existing_pr_repair_target(repo_name, pr_data)
            if target is None:
                return CloudReviewRepairResult([f"Adversarial feedback was not delivered for PR #{pr_number}: PR head/base branch metadata is unavailable"], route_disposition="UNAVAILABLE")
            try:
                local_bundle = build_repair_handoff_bundle(
                    snapshot=selected_snapshot,
                    repo_name=repo_name,
                    pr_number=pr_number,
                    head_branch=target.head_branch,
                    base_branch=target.base_branch,
                    reviewed_head_sha=head_sha,
                    requirement_manifest_revision=pr_data.get("requirement_manifest_revision", ""),
                    target_blocker_ids=canonical_blocker_ids,
                    requirement_observations=requirement_observations,
                    confirmed_gaps=confirmed_gaps,
                )
            except BundleDataAbsentError as exc:
                return CloudReviewRepairResult(
                    [f"No new corrective task was sent for PR #{pr_number}: {exc.message}"],
                    route_disposition="LOCAL_REQUIRED",
                    no_pending_feedback=True,
                )
            requested_feedback = (render_bounded_repair_payload(local_bundle),)
            CanonicalPRBlockerLedger().record_repair_bundle(local_bundle, rendered_payload=requested_feedback[0])
        if not requested_feedback:
            return CloudReviewRepairResult([f"Cannot identify actionable adversarial feedback for PR #{pr_number}; local repair was not attempted"], route_disposition="UNAVAILABLE")
        return _delegate_cloud_review_thread_repair(
            repo_name,
            pr_data,
            github_client=github_client,
            unresolved_threads=tuple(review_threads),
            config=config,
            validated_feedback=requested_feedback,
            validated_head_sha=head_sha,
            canonical_blocker_ids=canonical_blocker_ids,
            canonical_owner_roots=canonical_owner_roots,
            validated_feedback_carries_canonical_scope=bool(canonical_blocker_ids and requirement_observations),
        )
    feedback_marker = adversarial_validation_codex_feedback_marker(head_sha)
    source_validation_report = validation_report

    resolution = _resolve_cloud_task_origin(repo_name, pr_data, github_client, review_route=route)
    if resolution.origin is None:
        return CloudReviewRepairResult([f"Adversarial feedback was not delivered for PR #{pr_number}: {resolution.reason}"], wait_reason=WAIT_ROUTE_UNAVAILABLE)
    provider, task_id, client = resolution.origin.provider, resolution.origin.task_id, resolution.origin.client
    selected_origin = resolution.origin

    if resolved_roots and provider not in {"codex-cloud", "claude-routine"}:
        return CloudReviewRepairResult([f"Resolved-root repair for PR #{pr_number} has no supported existing cloud transport"], deferred=True, wait_reason=WAIT_ROUTE_UNAVAILABLE)

    from .cloud_task_client_base import CloudTaskClientBase

    if getattr(type(client), "send_followup", None) is CloudTaskClientBase.send_followup:
        return CloudReviewRepairResult([f"Adversarial feedback was not delivered for PR #{pr_number}: cloud provider '{provider}' does not support follow-up delivery"], wait_reason=WAIT_ROUTE_UNAVAILABLE)

    if github_client is None:
        return [f"Cannot identify actionable adversarial feedback for PR #{pr_number}; delivery was not attempted"]
    try:
        with _controller_review_feedback_scope(github_client, repo_name):
            return _deliver_adversarial_cloud_feedback(
                repo_name,
                pr_data,
                head_sha,
                source_validation_report,
                github_client,
                actionable_feedback,
                canonical_blocker_ids,
                canonical_roots,
                canonical_owner_roots,
                selected_origin,
                feedback_marker,
                repair_only_thread_ids=repair_only_thread_ids,
                resolved_repair_roots=resolved_roots,
                resolved_root_authority=resolved_root_authority,
                requirement_observations=requirement_observations,
                confirmed_gaps=confirmed_gaps,
                accepted_review=accepted_review,
            )
    except ControllerIdentityHistoryError as exc:
        logger.warning("Controller authority unavailable for adversarial feedback on PR #{}: {}", pr_number, exc)
        return CloudReviewRepairResult([f"Adversarial feedback remains unresolved for PR #{pr_number}: {exc}"], deferred=True, wait_reason=WAIT_INDETERMINATE, diagnostic_reason="controller_authority_unavailable")


def _cross_route_source_receipts(
    repo_name: str,
    pr_data: dict,
    head_sha: str,
    github_client: Any,
    origin: CloudTaskOrigin,
    review: AdversarialValidationResult,
    threads: Sequence[ReviewThread],
    selected_threads: Sequence[ReviewThread],
    validation_snapshot: Mapping[str, str],
    pending_sources: set[str],
) -> tuple[set[int], set[int]]:
    """Join accepted finding ownership to exact native source and delivery evidence."""
    from .managed_implementation_contract import ManagedImplementationContracts
    from .pr_finding_reconciliation import ordinary_observation_owners

    target = resolve_existing_pr_repair_target(repo_name, pr_data)
    context = review.correction_reference_context
    pr_number = int(pr_data["number"])
    base_sha = str((pr_data.get("base") or {}).get("sha") or "")
    if target is None or target.head_sha != head_sha or context is None or not base_sha or not review.attempt_id:
        return set(), set()
    api = "https://api.github.com"
    if (context.api_origin, context.repository, context.pr_number, context.head_sha, context.base_sha) != (api, repo_name, pr_number, head_sha, base_sha):
        return set(), set()
    attempts = AdversarialValidationAttemptRepository(repo_name)
    attempt = attempts.get(review.attempt_id)
    if attempt is None or (attempt.pr_number, attempt.head_sha, attempt.sequence) != (pr_number, head_sha, review.attempt_sequence):
        return set(), set()
    if attempts.latest_sequence(pr_number, head_sha) != attempt.sequence or attempts.latest_published_sequence(pr_number, head_sha) != attempt.sequence:
        return set(), set()
    ledger = CanonicalPRBlockerLedger()
    intent_ids = ledger.get_publication_intent_ids_for_attempt(api, repo_name, pr_number, review.attempt_id)
    if len(intent_ids) > 1:
        return set(), set()
    review_id = None
    published_owners: dict[int, str] = {}
    if intent_ids:
        publication = ledger.get_publication_intent(api, repo_name, pr_number, intent_ids[0])
        event, expected_report, _, review_id = ledger.get_publication_recovery_payload(api, repo_name, pr_number, intent_ids[0])
        if publication is None or publication.status != "CONFIRMED" or event != "REQUEST_CHANGES" or (publication.destination_repo, publication.destination_pr, publication.reviewed_head_sha) != (repo_name, pr_number, head_sha) or not review_id:
            return set(), set()
        published_owners = {root: owner for owner, root in publication.confirmed_roots}
        if len(published_owners) != len(publication.confirmed_roots):
            return set(), set()
    else:
        expected_report = format_adversarial_review_summary(review, head_sha, attached_finding_count=0, attached_test_oracle_gap_count=0)
    reviewer = resolve_reviewer_app_identity(repo_name)
    report, error = _find_authoritative_adversarial_review(github_client, repo_name, pr_number, head_sha, require_current_nonpass=True, reviewer_identity=reviewer, expected_review_id=review_id)
    marker = f"<!-- auto-coder-adversarial-validation-attempt:v1:{attempt.sequence}:{attempt.attempt_id} -->"
    if error or report != expected_report or marker not in expected_report.splitlines():
        return set(), set()
    live = _strict_pull_request_target(github_client, repo_name, pr_number)
    # Adoption is controller evidence, never a field of GitHub's native PR.
    # Re-establish it instead of copying it from the captured repair target.
    managed = ManagedImplementationContracts(github_client).resolve_pr(repo_name, pr_number, require_managed=bool(target.adopted_specification_id))
    live = {**live, "adopted_specification_id": managed.adoption.adoption_id if managed is not None else ""}
    current = _resolve_cloud_task_origin(repo_name, live, github_client, review_route=origin.review_route).origin
    if resolve_existing_pr_repair_target(repo_name, live) != target or live["base"]["sha"] != base_sha or not origin.same_owner(current) or _revalidate_cloud_origin(repo_name, pr_number, origin, github_client=github_client):
        return set(), set()
    snapshot = ledger.get_snapshot(api, repo_name, pr_number, require_retained_state=True)
    prefix = f"{repo_name}#{pr_number}:codex-cloud:{origin.task_id}:"
    observations: list[tuple[str, Optional[int]]] = []
    for finding in review.findings:
        (owner,) = ordinary_observation_owners(snapshot, repo_name, pr_number, head_sha, base_sha, replace(review, findings=[finding], test_oracle_gaps=[]))
        observations.append((owner, finding.original_native_finding_id if finding.evidence_classification == "DEMONSTRATED" else None))
    for gap in review.open_test_oracle_gaps:
        (owner,) = ordinary_observation_owners(snapshot, repo_name, pr_number, head_sha, base_sha, replace(review, findings=[], test_oracle_gaps=[gap]))
        observations.append((owner, gap.original_native_finding_id))
    sources_by_owner: dict[str, list[Optional[str]]] = {}
    for owner, original_id in observations:
        source_identity = None
        if type(original_id) is int and original_id > 0:
            entries = [entry for entry in context.external_review_context if entry.original_native_finding_id == original_id]
            originals = [thread for thread in threads if thread.comments and thread.comments[0].database_id == original_id]
            source_owners = snapshot.get_blockers_for_alias("external_review_comment", f"comment:{original_id}")
            if len(entries) == len(originals) == len(source_owners) == 1:
                entry, original, source = entries[0], originals[0], source_owners[0]
                if (
                    source.blocker_id != owner
                    and (source.blocker_id, source.authoritative_boundary, source.accepted_scope.description) == (entry.blocker_id, entry.authoritative_boundary, entry.review_text)
                    and source.get_root_comment_ids() == (original_id,)
                    and source in snapshot.get_blockers_for_alias("github_thread", original.id)
                    and not original.comments_truncated
                    and original.comments[0].in_reply_to_id is None
                    and original.comments[0].author_login
                ):
                    source_identity = _review_feedback_identity(prefix, original, 0)
        sources_by_owner.setdefault(owner, []).append(source_identity)
    eligible: dict[int, str] = {}
    for thread in selected_threads:
        root = thread.comments[0].database_id
        retained_owners = snapshot.get_blockers_for_alias("github_root_comment", str(root))
        if root is None or len(retained_owners) != 1 or not is_authoritative_adversarial_thread(thread, repo_name, reviewer) or sum(line.startswith(_ADVERSARIAL_THREAD_HEADINGS) for line in thread.comments[0].body.splitlines()) != 1:
            continue
        owner = retained_owners[0].blocker_id
        if root in published_owners and published_owners[root] != owner:
            continue
        if sum(bool(candidate.comments) and candidate.comments[0].database_id == root for candidate in threads) != 1:
            continue
        sources = sources_by_owner.get(owner, [])
        if len(sources) == 1 and sources[0] and sum(values.count(sources[0]) for values in sources_by_owner.values()) == 1:
            eligible[root] = sources[0]
    if not eligible:
        return set(), set()
    baselines = {identity: validation_snapshot.get(f"{identity}:source-baseline", "") for identity in eligible.values()}
    confirmed, unresolved = origin.client.review_repair_source_receipts(origin.task_id, target, baselines)
    unresolved.update(pending_sources - confirmed)
    return {root for root, source in eligible.items() if source in confirmed}, {root for root, source in eligible.items() if source in unresolved}


def _deliver_adversarial_cloud_feedback(
    repo_name: str,
    pr_data: dict,
    head_sha: str,
    source_validation_report: str,
    github_client: Any,
    actionable_feedback: Sequence[str],
    canonical_blocker_ids: Sequence[str],
    canonical_roots: Optional[Set[int]],
    canonical_owner_roots: Dict[str, Set[int]],
    selected_origin: CloudTaskOrigin,
    feedback_marker: str,
    *,
    repair_only_thread_ids: Optional[Tuple[str, ...]] = None,
    resolved_repair_roots: Sequence[int] = (),
    resolved_root_authority: Optional[Callable[[], Tuple[int, ...]]] = None,
    requirement_observations: Sequence[Any] = (),
    confirmed_gaps: Sequence[TestOracleGap] = (),
    accepted_review: Optional[AdversarialValidationResult] = None,
) -> List[str]:
    """Observe, dispatch and settle one adversarial feedback authority snapshot."""
    pr_number = int(pr_data["number"])
    provider, task_id, client = selected_origin.provider, selected_origin.task_id, selected_origin.client
    if repair_only_thread_ids is not None and (resolved_repair_roots or resolved_root_authority is not None):
        return CloudReviewRepairResult([f"Repair-only delivery for PR #{pr_number} cannot use ordinary resolved-root authority"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE)
    state_path = _cloud_review_repair_state_path(repo_name)
    prefix = f"{repo_name}#{pr_number}:{provider}:{task_id}:"

    admitted_target = resolve_existing_pr_repair_target(repo_name, pr_data) if repair_only_thread_ids is not None else None
    admitted_base_sha = str(pr_data.get("base", {}).get("sha") or "")
    admitted_head_repository = (pr_data.get("head", {}).get("repo") or {}).get("full_name")
    admitted_base_repository = (pr_data.get("base", {}).get("repo") or {}).get("full_name")
    reviewer_identity = resolve_reviewer_app_identity(repo_name) if repair_only_thread_ids is not None else None

    def repair_only_authority_is_current(observed_reviewer: Optional[ReviewerAppIdentity] = None) -> bool:
        if admitted_target is None or admitted_target.head_sha != head_sha or not admitted_base_sha:
            return False
        metadata = github_client.get_pull_request_repair_metadata_strict(repo_name, pr_number)
        if (metadata.head_ref, metadata.base_ref, metadata.head_sha) != (admitted_target.head_branch, admitted_target.base_branch, admitted_target.head_sha):
            return False
        live = _strict_pull_request_target(github_client, repo_name, pr_number)
        live_head, live_base = live["head"], live["base"]
        if (live_head.get("ref"), live_base.get("ref"), live_head["sha"], live_base["sha"]) != (admitted_target.head_branch, admitted_target.base_branch, admitted_target.head_sha, admitted_base_sha):
            return False
        live_head_repository = (live_head.get("repo") or {}).get("full_name")
        live_base_repository = (live_base.get("repo") or {}).get("full_name")
        if (admitted_head_repository and live_head_repository != admitted_head_repository) or (admitted_base_repository and live_base_repository != admitted_base_repository) or (live_base_repository and live_base_repository != repo_name):
            return False
        observed_reviewer = observed_reviewer or resolve_reviewer_app_identity(repo_name)
        current_report, error = _find_authoritative_adversarial_review(github_client, repo_name, pr_number, head_sha, require_current_nonpass=True, reviewer_identity=observed_reviewer)
        origin = _resolve_cloud_task_origin(repo_name, pr_data, github_client, review_route=selected_origin.review_route).origin
        current_threads = [
            thread
            for thread in github_client.get_pr_review_threads_strict(repo_name, pr_number)
            if thread.id in (repair_only_thread_ids or ()) and thread.is_resolved is False and not thread.is_outdated and not thread.comments_truncated and thread.comments and is_authoritative_adversarial_thread(thread, repo_name, observed_reviewer)
        ]
        roots_current = bool(canonical_owner_roots) and {thread.id for thread in current_threads} == set(repair_only_thread_ids or ()) and all(sum(thread.comments[0].database_id in roots for thread in current_threads) == 1 for roots in canonical_owner_roots.values())
        return roots_current and not error and metadata.head_sha == head_sha and current_report == source_validation_report and selected_origin.same_owner(origin) and _select_review_repair_route(repo_name, pr_data, github_client).disposition is ReviewRepairRouteDisposition.CLOUD

    if repair_only_thread_ids is not None and not repair_only_authority_is_current(reviewer_identity):
        return CloudReviewRepairResult([f"Repair-only delivery for PR #{pr_number} lost its current verdict, target or owner"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE)
    try:
        review_threads = github_client.get_pr_review_threads_strict(repo_name, pr_number)
    except Exception as exc:
        logger.error(f"Failed to identify actionable adversarial feedback for PR #{pr_number}: {exc}")
        return [f"Cannot identify actionable adversarial feedback for PR #{pr_number}: {exc}"]
    requested_bodies = set(actionable_feedback)
    matching_threads = [
        thread
        for thread in review_threads
        if (not thread.is_resolved or (thread.comments and thread.comments[0].database_id in resolved_repair_roots))
        and thread.comments
        and (repair_only_thread_ids is None or (thread.id in repair_only_thread_ids and thread.is_resolved is False and not thread.is_outdated and not thread.comments_truncated and is_authoritative_adversarial_thread(thread, repo_name, reviewer_identity)))
        and (canonical_roots is None or thread.comments[0].database_id in canonical_roots)
        and thread.comments[0].body.startswith(_ADVERSARIAL_THREAD_HEADINGS)
        and (
            _adversarial_feedback_matches_request(thread.comments[0].body, requested_bodies) or (not canonical_blocker_ids and f"#### `{thread.id}`:" in source_validation_report and _adversarial_feedback_belongs_to_report(thread.comments[0].body, source_validation_report, thread.id))
            if requested_bodies
            else _adversarial_feedback_belongs_to_report(thread.comments[0].body, source_validation_report, thread.id)
        )
    ]
    if canonical_roots is not None:
        observed_roots = {thread.comments[0].database_id for thread in matching_threads}
        if any(not observed_roots.intersection(roots) for roots in canonical_owner_roots.values()):
            return CloudReviewRepairResult([f"Corrective feedback for PR #{pr_number} is waiting for all selected canonical roots to be observable and actionable"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE)
    if repair_only_thread_ids is not None and (not canonical_owner_roots or set(repair_only_thread_ids) != {thread.id for thread in matching_threads} or any(sum(thread.comments[0].database_id in roots for thread in matching_threads) != 1 for roots in canonical_owner_roots.values())):
        return CloudReviewRepairResult([f"Repair-only delivery for PR #{pr_number} requires exact unambiguous canonical roots"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE)
    feedback_bodies = [(thread.comments[0].body, _review_feedback_identity(prefix, thread, 0)) for thread in matching_threads]
    if not feedback_bodies:
        return [f"Cannot identify actionable adversarial feedback for PR #{pr_number}; delivery was not attempted"]
    cross_route_duplicates: set[str] = set()
    cross_route_unknown: set[str] = set()
    resolved_identities = {_review_feedback_identity(prefix, thread, 0) for thread in matching_threads if thread.is_resolved}
    validation_identities = {finding_identity: _adversarial_validation_delivery_identity(finding_identity, source_validation_report) for _body, finding_identity in feedback_bodies}
    observed_tokens = {finding_identity: _cloud_task_remediation_token(client, task_id, finding_identity) for _body, finding_identity in feedback_bodies if finding_identity not in resolved_identities}
    try:
        with _cloud_review_delivery_lock:
            delivered = _load_delivered_review_feedback(state_path)
            validation_generations = _load_review_validation_generations(state_path)
            validation_snapshots = _load_review_validation_snapshots(state_path)
            validation_snapshot = validation_snapshots.get(_adversarial_validation_snapshot_identity(source_validation_report))
            for finding_identity, validation_identity in validation_identities.items():
                if finding_identity in resolved_identities and (validation_snapshot is None or finding_identity not in validation_snapshot):
                    continue  # Delivery-time observation cannot backfill historical validation provenance.
                associated_generation = validation_snapshot.get(finding_identity, "") if validation_snapshot is not None else observed_tokens[finding_identity]
                validation_generations.setdefault(validation_identity, associated_generation)
            _record_review_feedback_state(
                state_path,
                delivered,
                set(),
                validation_generations,
            )
            remediation_tokens = {finding_identity: validation_generations.get(validation_identities[finding_identity], "") for _body, finding_identity in feedback_bodies}
            generation_report = "" if provider == "codex-cloud" else source_validation_report
            feedback_items = [
                (
                    body,
                    finding_identity,
                    _adversarial_feedback_generation_identity(finding_identity, remediation_tokens[finding_identity], generation_report),
                )
                for body, finding_identity in feedback_bodies
            ]
            # Only the persisted pre-validation Codex snapshot proves that the
            # finding-correlated repair completed before this review. A retained
            # delivery-time association or a later observer lookup cannot do so.
            has_remediation_evidence = {
                finding_identity: (
                    provider == "codex-cloud" and bool(remediation_tokens[finding_identity]) and validation_snapshot is not None and validation_snapshot.get(finding_identity) == remediation_tokens[finding_identity]
                    if finding_identity in resolved_identities
                    else _has_adversarial_remediation_evidence(remediation_tokens[finding_identity], generation_report)
                )
                for _body, finding_identity in feedback_bodies
            }
            if provider == "codex-cloud":
                generation_verifier = getattr(type(client), "has_followup_remediation_generation", None)
                has_remediation_evidence = {identity: bool(proven and callable(generation_verifier) and generation_verifier(client, task_id, identity, remediation_tokens[identity])) for identity, proven in has_remediation_evidence.items()}
            selected_prior_pending = {identity for identity in _load_pending_review_feedback(state_path) if any(identity.startswith(f"{finding_identity}:remediation:") for _body, finding_identity in feedback_bodies)}
            all_identities = [
                identity
                for _body, finding_identity, generation_identity in feedback_items
                for identity in (
                    finding_identity,
                    validation_identities[finding_identity],
                    generation_identity,
                    _adversarial_feedback_generation_identity(finding_identity, "", generation_report),
                )
            ]
            all_identities.extend(sorted(selected_prior_pending))
            delivered.update(_load_pr_delivered_review_feedback(github_client, repo_name, pr_number, all_identities))
            reconciliation_candidates = {
                identity
                for _body, finding_identity, generation_identity in feedback_items
                if finding_identity not in delivered or (has_remediation_evidence[finding_identity] and validation_identities[finding_identity] not in delivered)
                for identity in (
                    generation_identity,
                    _adversarial_feedback_generation_identity(finding_identity, "", generation_report),
                )
                if identity not in delivered
            }
            reconciliation_candidates.update(selected_prior_pending - delivered)
            reconciled = _reconcile_codex_review_feedback(
                client,
                provider,
                task_id,
                sorted(reconciliation_candidates),
            )
            reconciled.update(_load_observed_review_feedback(state_path) & set(all_identities))
            if reconciled:
                delivered.update(reconciled)
                reconciled_receipts = set(reconciled)
                for _body, finding_identity, generation_identity in feedback_items:
                    unknown_generation = _adversarial_feedback_generation_identity(finding_identity, "", generation_report)
                    if any(identity.startswith(f"{finding_identity}:remediation:") for identity in reconciled):
                        reconciled_receipts.add(finding_identity)
                    if generation_identity in reconciled:
                        reconciled_receipts.add(finding_identity)
                        if finding_identity not in resolved_identities or has_remediation_evidence[finding_identity]:
                            reconciled_receipts.add(validation_identities[finding_identity])
                    elif unknown_generation in reconciled:
                        reconciled_receipts.add(finding_identity)
                        if generation_identity == unknown_generation and finding_identity not in resolved_identities:
                            reconciled_receipts.add(validation_identities[finding_identity])
                    remediation_token = remediation_tokens[finding_identity]
                    if unknown_generation in reconciled and remediation_token and provider != "codex-cloud" and hasattr(client, "get_followup_remediation_baseline"):
                        baseline_activity = client.get_followup_remediation_baseline(task_id, (unknown_generation,))
                        if isinstance(baseline_activity, str) and baseline_activity:
                            baseline_token = hashlib.sha256(f"{task_id}\n{baseline_activity}".encode("utf-8")).hexdigest()
                            if baseline_token == remediation_token:
                                reconciled_receipts.add(generation_identity)
                delivered.update(reconciled_receipts)
                _record_delivered_review_feedback(state_path, delivered)
                _record_pr_delivered_review_feedback(
                    github_client,
                    repo_name,
                    pr_number,
                    sorted(reconciled_receipts),
                    f"🤖 Auto-Coder: I reconciled previously submitted adversarial feedback with the existing {provider} task.",
                )
        if (
            provider == "codex-cloud"
            and accepted_review is not None
            and repair_only_thread_ids is None
            and validation_snapshot is not None
            and f"<!-- auto-coder-adversarial-validation-attempt:v1:{accepted_review.attempt_sequence}:{accepted_review.attempt_id} -->" in source_validation_report.splitlines()
        ):
            try:
                confirmed_roots, unknown_source_roots = _cross_route_source_receipts(repo_name, pr_data, head_sha, github_client, selected_origin, accepted_review, review_threads, matching_threads, validation_snapshot, _load_pending_review_feedback(state_path) - delivered)
                cross_route_duplicates = {_review_feedback_identity(prefix, thread, 0) for thread in matching_threads if thread.comments[0].database_id in confirmed_roots}
                cross_route_unknown = {_review_feedback_identity(prefix, thread, 0) for thread in matching_threads if thread.comments[0].database_id in unknown_source_roots}
            except Exception as exc:
                logger.warning(f"Could not establish exact cross-route review receipt for PR #{pr_number}: {exc}")
        current_receipts = {
            finding_identity
            for _body, finding_identity, generation_identity in feedback_items
            if validation_identities[finding_identity] in delivered or (generation_identity in delivered and (has_remediation_evidence[finding_identity] or (finding_identity in resolved_identities and bool(remediation_tokens[finding_identity]))))
        }
        settled_duplicates = {finding_identity for _body, finding_identity in feedback_bodies if finding_identity not in resolved_identities and finding_identity in delivered and not has_remediation_evidence[finding_identity]} - current_receipts
        cross_route_duplicates = {identity for identity in cross_route_duplicates if not has_remediation_evidence[identity]}
        settled_duplicates.update(cross_route_duplicates - current_receipts)
        pending_feedback = [
            (body, finding_identity, generation_identity)
            for body, finding_identity, generation_identity in feedback_items
            if generation_identity not in delivered and finding_identity not in current_receipts | settled_duplicates and (finding_identity not in delivered or has_remediation_evidence[finding_identity])
        ]
        pending_identities = {finding_identity for _body, finding_identity, _generation_identity in pending_feedback}
        ineligible = {finding_identity for _body, finding_identity in feedback_bodies} - current_receipts - settled_duplicates - pending_identities
        uncertain = _load_pending_review_feedback(state_path) - delivered
        unknown_roots = {finding_identity for _body, finding_identity in feedback_bodies if any(identity.startswith(f"{finding_identity}:remediation:") for identity in uncertain)} | (cross_route_unknown & pending_identities)
        coverage = f"selected={len(feedback_bodies)}, current_receipts={len(current_receipts)}, settled_duplicates={len(settled_duplicates)}, eligible={len(pending_feedback)}, ineligible={len(ineligible)}, unknown={len(unknown_roots)}"
        if cross_route_duplicates:
            coverage += f", cross_route_confirmed={len(cross_route_duplicates)}"
        if unknown_roots:
            return CloudReviewRepairResult([f"Adversarial feedback for PR #{pr_number} has an unresolved prior delivery; duplicate delivery was suppressed ({coverage})"], deferred=True, wait_reason=WAIT_INDETERMINATE, diagnostic_reason="unconfirmed_delivery_receipt")
        if ineligible:
            return CloudReviewRepairResult(
                [f"Adversarial feedback for PR #{pr_number} lacks pre-validation remediation evidence for all selected roots ({coverage}); delivery was not attempted"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE, diagnostic_reason="incomplete_generation_coverage"
            )
        if not pending_feedback:
            if repair_only_thread_ids is None and not cross_route_duplicates:
                _checkpoint_cloud_review_repair(repo_name, pr_data, github_client, selected_origin)
            return CloudReviewRepairResult([f"Skipped duplicate adversarial feedback to {provider} for PR #{pr_number}: all actionable feedback was already delivered ({coverage})"], delivered=True, cross_route_confirmed=len(cross_route_duplicates))
        pending_generations = {generation_identity for _body, _finding_identity, generation_identity in pending_feedback}
        failed_correction = any(finding_identity in delivered for _body, finding_identity, _generation_identity in pending_feedback)

        target = admitted_target if repair_only_thread_ids is not None else resolve_existing_pr_repair_target(repo_name, pr_data)
        if not target:
            return [f"Adversarial feedback was not delivered for PR #{pr_number}: PR head/base branch metadata is unavailable"]
        target = replace(target, head_sha=head_sha)

        has_canonical_marker = any(_BLOCKER_ID_RE.search(body) for body, _fid, _gid in pending_feedback)

        ledger = CanonicalPRBlockerLedger()
        snapshot = None
        try:
            snapshot = ledger.get_snapshot("https://api.github.com", repo_name, pr_number, require_retained_state=True)
        except Exception:
            pass

        matched_bids: Set[str] = set()
        if canonical_blocker_ids:
            if snapshot is None or any(snapshot.get_blocker(str(bid)) not in snapshot.get_open_blockers() for bid in canonical_blocker_ids):
                return [f"Deferred adversarial correction feedback for PR #{pr_number}: selected canonical correction authority is unavailable"]
            pending_identities = {finding_identity for _body, finding_identity, _generation_identity in pending_feedback}
            pending_roots = {thread.comments[0].database_id for thread in matching_threads if _review_feedback_identity(prefix, thread, 0) in pending_identities}
            matched_bids.update(str(bid) for bid in canonical_blocker_ids if (blocker := snapshot.get_blocker(str(bid))) is not None and pending_roots.intersection(blocker.get_root_comment_ids()))
            if not matched_bids:
                return [f"Deferred adversarial correction feedback for PR #{pr_number}: selected canonical corrections have no matching authenticated roots"]
        elif snapshot is not None and cross_route_duplicates:
            pending_roots = {thread.comments[0].database_id for thread in matching_threads if _review_feedback_identity(prefix, thread, 0) in pending_identities}
            matched_bids.update(blocker.blocker_id for blocker in snapshot.get_open_blockers() if pending_roots.intersection(blocker.get_root_comment_ids()))
        elif snapshot is not None:
            for body, _fid, _gid in pending_feedback:
                m = _BLOCKER_ID_RE.search(body)
                if m and snapshot.get_blocker(m.group(1) or m.group(2)):
                    matched_bids.add(m.group(1) or m.group(2))
                gm = _GAP_ID_RE.search(body)
                if gm and snapshot.get_blocker(gm.group(1) or gm.group(2) or gm.group(3)):
                    matched_bids.add(gm.group(1) or gm.group(2) or gm.group(3))
                for blocker in snapshot.get_open_blockers():
                    if blocker.authoritative_boundary and blocker.authoritative_boundary in body:
                        matched_bids.add(blocker.blocker_id)

        if has_canonical_marker and not matched_bids:
            return [f"Deferred adversarial correction feedback for PR #{pr_number}: canonical blocker bundle data is absent"]

        repair_bundle = None
        if matched_bids and snapshot is not None:
            failed_corrections: dict[str, tuple[Sequence[str], Sequence[str]]] = {}
            if failed_correction:
                for bid in matched_bids:
                    b = snapshot.get_blocker(bid)
                    if b:
                        failed_corrections[str(bid)] = (
                            b.concern_ids,
                            ("The latest corrective attempt did not establish the required observable outcome. " "A pass body, renamed test, green helper test, or source-text assertion does not prove completion; " "the recorded production-boundary regression oracle remains unsatisfied.",),
                        )

            try:
                repair_bundle = build_repair_handoff_bundle(
                    snapshot=snapshot,
                    repo_name=repo_name,
                    pr_number=pr_number,
                    head_branch=target.head_branch,
                    base_branch=target.base_branch,
                    reviewed_head_sha=head_sha,
                    requirement_manifest_revision=pr_data.get("requirement_manifest_revision", ""),
                    target_blocker_ids=sorted(matched_bids),
                    failed_corrections=failed_corrections if failed_corrections else None,
                    requirement_observations=requirement_observations,
                    confirmed_gaps=confirmed_gaps,
                )
            except BundleDataAbsentError as exc:
                return CloudReviewRepairResult(
                    [f"No new corrective task was sent for PR #{pr_number}: {exc.message}"],
                    no_pending_feedback=True,
                )
            val_res = validate_repair_handoff_bundle(repair_bundle, head_sha, pr_data.get("requirement_manifest_revision", ""), snapshot)
            if not val_res.is_valid:
                return [f"Deferred adversarial correction feedback for PR #{pr_number}: bundle {repair_bundle.bundle_id} is stale ({val_res.reason})"]

            delivery_report = render_bounded_repair_payload(repair_bundle)
            if cross_route_duplicates and not canonical_blocker_ids:
                bundle_roots = {root for blocker in snapshot.get_open_blockers() if blocker.blocker_id in matched_bids for root in blocker.get_root_comment_ids()}
                unbound = [thread.comments[0].body for thread in matching_threads if thread.comments[0].database_id not in bundle_roots and _review_feedback_identity(prefix, thread, 0) in pending_identities]
                if unbound:
                    delivery_report += "\n\n" + "\n\n---\n\n".join(unbound)
            ledger.record_repair_bundle(repair_bundle, rendered_payload=delivery_report)
        else:
            report_template = "pr.adversarial_feedback_failed_correction" if failed_correction else "pr.adversarial_feedback_new"
            delivery_report = Template(get_prompt_template(report_template, raw=True)).safe_substitute(actionable_feedback="\n\n---\n\n".join(body for body, _finding_identity, _generation_identity in pending_feedback))

        details = Template(get_prompt_template("pr.adversarial_validation_fix", raw=True)).safe_substitute(
            repo_name=repo_name,
            pr_number=pr_number,
            head_sha=head_sha,
            validation_report=delivery_report,
        )
        prompt = build_existing_pr_repair_prompt(target, details, bundle=repair_bundle, github_client=github_client)
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        return [f"Could not check prior {provider} actionable feedback for PR #{pr_number}: {exc}"]

    work_identity = hashlib.sha256("\n".join(sorted(generation_identity for _body, _finding_identity, generation_identity in pending_feedback)).encode()).hexdigest()
    retained_wait = get_claude_followup_wait_store().get(repo_name, task_id, "adversarial-feedback", work_identity)
    if retained_wait and (retained_wait.certainty is DeliveryCertainty.INDETERMINATE or retained_wait.retry_not_before > time.time()):
        deferred_actions = PRActionList([f"DEFERRED Claude adversarial feedback for PR #{pr_number} until {retained_wait.retry_not_before}"])
        deferred_actions.quota_deferred = True
        deferred_actions.retry_not_before = retained_wait.retry_not_before
        return deferred_actions

    final_refusal = ""
    final_check = selected_origin.source_authority
    if repair_only_thread_ids is not None:

        def repair_only_final_authority() -> bool:
            return repair_only_authority_is_current() and (selected_origin.source_authority is None or selected_origin.source_authority())

        final_check = repair_only_final_authority
    if resolved_repair_roots:
        expected_roots = tuple(resolved_repair_roots)
        expected_head_repo = str(((pr_data.get("head") or {}).get("repo") or {}).get("full_name") or "")
        expected_base = str((pr_data.get("base") or {}).get("sha") or "")
        expected_target = (pr_number, expected_head_repo, target.head_branch, head_sha, repo_name, target.base_branch, expected_base)

        def resolved_final_authority() -> bool:
            nonlocal final_refusal
            try:
                if resolved_root_authority is None or resolved_root_authority() != expected_roots:
                    raise RuntimeError("the exact resolved root set changed")
                live = _strict_pull_request_target(github_client, repo_name, pr_number)
                if not expected_head_repo or not expected_base or (live.get("number"), (live["head"].get("repo") or {}).get("full_name"), live["head"].get("ref"), live["head"]["sha"], (live["base"].get("repo") or {}).get("full_name"), live["base"].get("ref"), live["base"]["sha"]) != expected_target:
                    raise RuntimeError("the exact PR head/base SHA or branch changed")
                current = _resolve_cloud_task_origin(repo_name, live, github_client, review_route=selected_origin.review_route)
                if not selected_origin.same_owner(current.origin):
                    raise RuntimeError("the existing repair owner changed or is unavailable")
                refusal = _revalidate_cloud_origin(repo_name, pr_number, selected_origin, github_client=github_client)
                if refusal:
                    raise RuntimeError(refusal)
                # Another path may have reserved an older request since intake.
                # Completion does not settle unknown transport, even when the
                # newly authorized generation itself has never been attempted.
                current_delivered = _load_delivered_review_feedback(state_path)
                current_pending = _load_pending_review_feedback(state_path) - current_delivered - pending_generations
                if any(identity.startswith(f"{finding_identity}:remediation:") for identity in current_pending for _body, finding_identity in feedback_bodies):
                    raise RuntimeError("an earlier resolved-root delivery is still unconfirmed")
                if pending_generations.intersection(current_delivered | _load_observed_review_feedback(state_path)):
                    raise RuntimeError("the exact generation already has a transport receipt")
                return True
            except Exception as exc:
                final_refusal = str(exc) or type(exc).__name__
                return False

        final_check = resolved_final_authority

    try:
        if resolved_root_authority is not None and resolved_root_authority() != tuple(resolved_repair_roots):
            return CloudReviewRepairResult([f"Resolved-root repair authority changed for PR #{pr_number}"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE)
    except Exception as exc:
        return CloudReviewRepairResult([f"Resolved-root repair for PR #{pr_number} is waiting: {exc}"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE)
    try:
        identities = tuple(sorted(generation_identity for _body, _finding_identity, generation_identity in pending_feedback))
        _record_review_feedback_state(state_path, delivered, set(identities))
        attribution_error = _revalidate_cloud_origin(repo_name, pr_number, selected_origin, github_client=github_client)
        if attribution_error:
            _record_review_feedback_state(state_path, delivered, set(), remove_pending=set(identities))
            return [f"Adversarial feedback was not delivered for PR #{pr_number}: {attribution_error}"]
        with _pr_automation_client_scope(github_client):
            accepted = _send_followup_with_quota_admission(client, repo_name, task_id, prompt, identities, repair_target=target, recovery_provider=provider, final_authority_check=final_check)
    except ClaudeFollowupHoldActive as exc:
        _record_review_feedback_state(state_path, delivered, set(), remove_pending=set(identities))
        deferred_actions = PRActionList([f"DEFERRED Claude adversarial feedback for PR #{pr_number} until {exc.retry_not_before}"])
        deferred_actions.quota_deferred = True
        deferred_actions.retry_not_before = exc.retry_not_before
        return deferred_actions
    except ClaudeFollowupUsageLimitError as exc:
        if exc.delivery_certainty is DeliveryCertainty.NOT_SENT:
            _record_review_feedback_state(state_path, delivered, set(), remove_pending=set(identities))
        retry_at = _retain_claude_quota_deferral(exc, pr_number, task_id, "adversarial-feedback", work_identity)
        deferred_actions = PRActionList([f"DEFERRED Claude adversarial feedback for PR #{pr_number} until {retry_at}"])
        deferred_actions.quota_deferred = True
        deferred_actions.retry_not_before = retry_at
        return deferred_actions
    except ControllerIdentityHistoryError:
        raise
    except Exception as e:
        if final_check is not None:
            from .codex_work_fence import CodexWorkAuthorityRefused
            from .exceptions import CloudSubmissionNotStartedError

            if isinstance(e, (CodexWorkAuthorityRefused, CloudSubmissionNotStartedError)):
                _record_review_feedback_state(state_path, delivered, set(), remove_pending=set(identities))
                if not resolved_repair_roots:
                    return CloudReviewRepairResult([f"Adversarial feedback for PR #{pr_number} was definitely not sent: {e}"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE)
                return CloudReviewRepairResult([f"Resolved-root repair for PR #{pr_number} was definitely not sent: {final_refusal or str(e)}"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE, diagnostic_reason="resolved_root_authority_not_sent")
        if _consume_review_feedback_rejection(client, provider, task_id, identities):
            _record_review_feedback_state(state_path, delivered, set(), remove_pending=set(identities))
        logger.error(f"Error sending adversarial feedback to {provider} for PR #{pr_number}: {e}")
        return CloudReviewRepairResult([f"Adversarial feedback was not delivered to {provider} for PR #{pr_number}: {e}"], wait_reason=WAIT_ROUTE_UNAVAILABLE)

    if not accepted:
        if final_refusal:
            _record_review_feedback_state(state_path, delivered, set(), remove_pending=set(identities))
            return CloudReviewRepairResult([f"Resolved-root repair for PR #{pr_number} was definitely not sent: {final_refusal}"], deferred=True, wait_reason=WAIT_ASSOCIATION_EVIDENCE, diagnostic_reason="resolved_root_authority_not_sent")
        if _consume_review_feedback_rejection(client, provider, task_id, identities):
            _record_review_feedback_state(state_path, delivered, set(), remove_pending=set(identities))
        return CloudReviewRepairResult([f"{provider} task '{task_id}' could not receive adversarial feedback for PR #{pr_number}"], wait_reason=WAIT_ROUTE_UNAVAILABLE)

    get_claude_followup_wait_store().retire(repo_name, task_id, "adversarial-feedback", work_identity)

    baseline_receipts: set[str] = set()
    if provider != "codex-cloud" and all(not remediation_tokens[finding_identity] for _body, finding_identity, _generation_identity in pending_feedback) and hasattr(client, "get_followup_remediation_baseline"):
        logical_identities = tuple(sorted(generation_identity for _body, _finding_identity, generation_identity in pending_feedback))
        baseline_activity = client.get_followup_remediation_baseline(task_id, logical_identities)
        if isinstance(baseline_activity, str) and baseline_activity:
            baseline_token = hashlib.sha256(f"{task_id}\n{baseline_activity}".encode("utf-8")).hexdigest()
            baseline_receipts = {_adversarial_feedback_generation_identity(finding_identity, baseline_token, generation_report) for _body, finding_identity, _generation_identity in pending_feedback}

    local_receipt = False
    try:
        with _cloud_review_delivery_lock:
            delivered = _load_delivered_review_feedback(state_path)
            local_receipt = set(identities).issubset(delivered)
            delivered.update(identity for _body, finding_identity, generation_identity in pending_feedback for identity in (finding_identity, generation_identity))
            delivered.update(validation_identities[finding_identity] for _body, finding_identity, _generation_identity in pending_feedback)
            delivered.update(baseline_receipts)
            _record_delivered_review_feedback(state_path, delivered)
            local_receipt = True
    except (OSError, ValueError) as exc:
        logger.error(f"Failed to persist shared Codex Cloud feedback delivery for PR #{pr_number}: {exc}")

    assert_active_controller_authority()
    get_trace_logger().log(
        "Cloud Task Adversarial Feedback",
        f"Sent NEEDS_FIX report to {provider} task '{task_id}' for PR #{pr_number}",
        item_type="pr",
        item_number=pr_number,
        details={"provider": provider, "task_id": task_id, "head_sha": head_sha},
    )
    actions = CloudReviewRepairResult([f"Sent adversarial NEEDS_FIX report to {provider} task '{task_id}' for PR #{pr_number} ({coverage})"], delivered=True, cross_route_confirmed=len(cross_route_duplicates))
    if github_client:
        comment_body = "\n".join(
            [
                feedback_marker,
                _cloud_review_feedback_markers([identity for _body, finding_identity, generation_identity in pending_feedback for identity in (finding_identity, generation_identity, validation_identities[finding_identity])] + sorted(baseline_receipts)),
                f"🤖 Auto-Coder: I sent the adversarial validation findings to the existing {provider} task and requested a fix.",
            ]
        )
        try:
            assert_active_controller_authority()
            github_client.add_comment_to_pr(repo_name, pr_number, comment_body)
            assert_active_controller_authority()
            remote_receipt = True
            actions.append(f"Recorded {provider} adversarial feedback delivery on PR #{pr_number}")
        except Exception as e:
            remote_receipt = False
            logger.error(f"Failed to record {provider} adversarial feedback delivery on PR #{pr_number}: {e}")
            actions.append(f"Failed to record {provider} adversarial feedback delivery on PR #{pr_number}: {e}")
        if not local_receipt and not remote_receipt:
            logger.error(f"Confirmed adversarial feedback delivery for PR #{pr_number} has no durable receipt")
    return actions


def _describe_merge_operation_outcome(result: Any) -> str:
    """Render one merge-operation adapter result distinctly for observability (REQ-010).

    Never collapses DEFERRED/OPERATIONALLY_BLOCKED/INDETERMINATE/SUPERSEDED
    into a generic "Merge failed" label.
    """
    status = result.operation.status.value
    return f"status={status}, outcome={result.kind.value}, reason={result.reason or 'pending'}"


def _finalize_merge_success(repo_name: str, pr_number: int, method: str, github_client: Any) -> bool:
    """Post-processing after a durably confirmed merge (REQ-009).

    ``_close_linked_issues`` swallows its own failures internally, so a
    post-processing problem is observable via its own logging without ever
    turning a confirmed merge back into a reported failure or triggering a
    re-merge/re-approval. Historical Jules sessions are intentionally left
    untouched: a merged PR is not authority to mutate or replace them.
    """
    from .specification_product_merge import product_merge_policy

    CIReadyStore.confirmed_merge(repo_name, pr_number)
    with development_merge_observation(repo_name, pr_number):
        if admitted_pr_read(repo_name, pr_number):
            require_admitted_pr_read(repo_name, pr_number, github_client.get_pull_request_metadata_strict(repo_name, pr_number))
        result = product_merge_policy(github_client).reconcile(repo_name, pr_number)
        if not result.permitted_to_finalize:
            _record_pr_stage(pr_number, "pr.merge-delivery", f"pr#{pr_number} merge delivery", Outcome.DEFERRED, {"method": method, "reason": result.reason})
            return False
        get_trace_logger().log("Merging", f"Successfully merged PR #{pr_number}", item_type="pr", item_number=pr_number, details={"method": method})
        log_action(f"Successfully merged PR #{pr_number} (method: {method})")
        _record_pr_stage(pr_number, "pr.merge-delivery", f"pr#{pr_number} merge delivery", Outcome.COMPLETED, {"method": method})
        if result.status == "unmanaged":
            _close_linked_issues(repo_name, pr_number, github_client, confirmed_merge_commit_sha=_confirmed_merge_commit_sha(repo_name, pr_number))
        elif result.decision is not None:
            from .managed_work_settlement import reconcile_managed_delivery

            reconcile_managed_delivery(github_client, result.decision)
        return True


def _reconcile_guarded_merge(client: Any, repo_name: str, pr_number: int) -> None:
    """Settle already-sent receipts without authorizing another mutation."""
    from .merge_operation_adapter import reconcile_approval, reconcile_merge
    from .merge_operation_state import EffectName, EffectSenderBinding, EffectState, MergeOperationIdentity, get_merge_operation_store
    from .util.gh_cache import GitHubClient as SharedGitHubClient
    from .util.gh_cache import get_ghapi_client

    store = get_merge_operation_store()
    identity = MergeOperationIdentity("https://api.github.com", repo_name, pr_number)
    from .specification_product_merge import product_merge_policy

    current = store.get(identity)
    if current is None:
        return
    result = product_merge_policy(client, operations=store).reconcile(repo_name, pr_number)
    if result.status != "unmanaged":
        return
    operational_api = client.api_for(repo_name, required_permissions={"pull_requests": "read"}) if isinstance(client, SharedGitHubClient) else get_ghapi_client(client.token)
    if current.effect(EffectName.APPROVAL).state is EffectState.DELIVERY_UNKNOWN:
        credential = resolve_reviewer_mutation_credential(repo_name)
        reconcile_approval(
            store,
            credential.token,
            identity,
            reviewer_identity=credential.bot_login,
            observation_api=operational_api,
        )
    current = store.get(identity)
    if current is not None and current.effect(EffectName.MERGE).state is EffectState.DELIVERY_UNKNOWN:
        reconcile_merge(store, client.token, identity, observation_api=operational_api)


def _merge_pr(
    repo_name: str,
    pr_number: int,
    analysis: Dict[str, Any],
    config: AutomationConfig,
    github_client: Optional[Any] = None,
    expected_head_sha: Optional[str] = None,
    route_disposition: Optional[MergeRouteDisposition] = None,
) -> bool:
    """Merge a PR through the durable per-effect merge operation (Issue #1939).

    Approval and merge are each advanced through ``merge_operation_adapter``
    against a durable ``MergeOperation`` (Issue #1937/#1938) instead of being
    treated as one boolean success/failure: a local admission deferral, a
    real GitHub throttle, an authentication/forbidden block, or an
    indeterminate delivery is reported as such and returned without any
    repository/PR diagnostic GET, alternate merge method, conflict repair, or
    LLM fallback (REQ-001, REQ-002). Only a definitive, cause-specified
    rejection -- GitHub having actually and unambiguously refused the
    mutation -- may fall through to the pre-existing conflict-resolution and
    allowed-alternate-method handling below (REQ-007). The operation persists
    across calls, so a resumed attempt (whether from the next normal
    processing cycle or from ``merge_operation_scheduler``) never re-sends an
    already-confirmed approval or merge.

    After a successful merge, automatically closes any issues referenced in
    the PR body using GitHub's linking keywords (closes, fixes, resolves,
    etc.). Historical provider sessions remain unchanged.
    """
    if config.review_without_merge_pr_url:
        # Also fence alternate entry points and retained merge reconciliation,
        # including its post-merge Issue closure, before any effect is attempted.
        return False

    from .merge_operation_adapter import AdapterOutcomeKind, AdapterResult, attempt_approval, attempt_merge, observe_required_approval, reconcile_approval, reconcile_merge
    from .merge_operation_state import EffectName, EffectSenderBinding, EffectState, MergeOperationIdentity, get_merge_operation_store
    from .specification_product_merge import product_merge_policy
    from .specification_work_state import WorkConflict

    try:
        from auto_coder.util.gh_cache import GitHubClient as SharedGitHubClient
        from auto_coder.util.gh_cache import get_ghapi_client

        client = github_client or GitHubClient.get_instance()
        if config.development_pr_admission is not None:
            if expected_head_sha != config.development_pr_admission.head:
                raise DevelopmentAdmissionRefused("Merge expected SHA differs from development admission")
            config.development_pr_admission.require(repo_name, pr_number, client.get_pull_request_metadata_strict(repo_name, pr_number))
        store = get_merge_operation_store()
        policy = product_merge_policy(client, config=config, operations=store)
        retained = policy.reconcile(repo_name, pr_number)
        if retained.status == "delivered":
            return _finalize_merge_success(repo_name, pr_number, config.MERGE_METHOD, client)
        if retained.status != "unmanaged" and not retained.open_for_attempt:
            raise WorkConflict(retained.reason)
        guard = _pr_automation_decision(client, repo_name, pr_number)
        if not guard.allowed:
            if route_disposition is not None:
                route_disposition.outcome = PRProcessingOutcome.BLOCKED if guard.blocked else PRProcessingOutcome.DEFERRED
                route_disposition.reason = guard.reason
            if guard.blocked:
                try:
                    _reconcile_guarded_merge(client, repo_name, pr_number)
                except Exception as exc:
                    logger.warning("Stopped PR merge receipt remains unresolved: {}", exc)
            return False

        if _is_pr_review_thread_gate_enabled(config, repo_name):
            review_thread_state = _get_review_thread_gate_state(client, repo_name, pr_number, config=config)
            if review_thread_state.lookup_error:
                logger.info(f"PR #{pr_number} review threads could not be checked. Skipping merge.")
                log_action(f"Skipping merge for PR #{pr_number} because review threads could not be checked: {review_thread_state.lookup_error}")
                _record_pr_stage(pr_number, "pr.merge-review-thread-recheck", f"pr#{pr_number} merge review-thread recheck", Outcome.FAILED, {"reason": review_thread_state.lookup_error})
                return False
            if review_thread_state.has_unresolved:
                logger.info(f"PR #{pr_number} has unresolved review threads. Skipping merge.")
                log_action(f"Skipping merge for PR #{pr_number} due to unresolved review threads")
                _record_pr_stage(pr_number, "pr.merge-review-thread-recheck", f"pr#{pr_number} merge review-thread recheck", Outcome.BLOCKED, {})
                return False

        token = client.token
        if isinstance(client, SharedGitHubClient):
            api = client.api_for(repo_name, required_permissions={"pull_requests": "read"})
        else:
            # Lightweight legacy adapters used by existing embedders expose
            # only their explicit token.  App-mode GitHubClient instances
            # must never enter this path or fall back after provider failure.
            api = get_ghapi_client(token)
        owner, repo = repo_name.split("/")
        identity = MergeOperationIdentity("https://api.github.com", repo_name, pr_number)

        try:
            pr_info = api.pulls.get(owner, repo, pr_number)
        except Exception as e:
            logger.error(f"Could not read PR #{pr_number} before merge: {e}")
            return False

        if config.development_pr_admission is not None:
            config.development_pr_admission.require(repo_name, pr_number, pr_info)

        # The strict, freshly-read PR must independently reestablish non-Jules
        # ownership before unavailable or recreated Jules history can be
        # treated as unrelated at the final mutation boundary.
        _record_non_jules_pr_attribution(repo_name, pr_info, client)

        # The ingress classification is not merge authority: selection or
        # invalidation may change while CI/review work is running.  Re-read the
        # durable competition immediately inside the final sender and fail
        # closed unless this exact PR is still the selected artifact.  Legacy
        # PRs remain governed by the ordinary merge gates.
        speculative = get_speculative_jules_lifecycle(
            client,
            possible_retired_ownership=_has_retired_provider_bot_origin(pr_info),
        )
        if speculative is not None:
            issue_numbers = _resolve_pr_issue_numbers(repo_name, pr_info, client)
            issue_data: Dict[str, Any] = {}
            if len(issue_numbers) == 1:
                issue = client.get_issue(repo_name, issue_numbers[0])
                issue_data = issue if isinstance(issue, dict) else {"state": getattr(issue, "state", None), "body": getattr(issue, "body", None)}
            authority = speculative.evaluate_merge_authority(repo_name, pr_number, pr_info, issue_data, tuple(issue_numbers))
            if not authority.allow_ordinary_processing:
                logger.warning(f"Merge aborted for PR #{pr_number}: speculative Jules " f"authority is {authority.classification.value} ({authority.reason})")
                _record_pr_stage(
                    pr_number,
                    "pr.speculative-jules-merge-authority",
                    f"pr#{pr_number} speculative Jules merge authority",
                    Outcome.BLOCKED,
                    {"classification": authority.classification.value, "reason": authority.reason},
                )
                return False

        exhaustion_info = check_pr_repair_exhaustion(repo_name, pr_number)
        if exhaustion_info and exhaustion_info.is_exhausted:
            logger.warning(f"Merge aborted for PR #{pr_number}: repair allowance exhausted for open blocker(s): {', '.join(exhaustion_info.exhausted_blocker_ids)}")
            publish_exhaustion_comment_deduped(client, repo_name, pr_number, exhaustion_info)
            return False

        head_sha = expected_head_sha or pr_info.get("head", {}).get("sha") or ""
        if not head_sha:
            logger.error(f"No head SHA available for PR #{pr_number}; aborting merge")
            return False

        controller_identity = None
        if getattr(client, "_auth_provider", None) is not None:
            controller_identity = client.get_authenticated_controller_identity(repo_name)
        author_login = get_pr_author_login(pr_info)
        approval_applicability = None if not author_login else _is_dependabot_pr(pr_info, controller_identity)
        needs_approval = approval_applicability is True
        reviewer_identity = ""
        reviewer_app_identity = None
        if needs_approval or (controller_identity is not None and controller_identity.app_id is not None):
            try:
                reviewer_app_identity = resolve_reviewer_app_identity(repo_name)
                reviewer_identity = reviewer_app_identity.login
            except Exception as e:
                logger.warning(f"Could not resolve reviewer App identity before processing merge for PR #{pr_number}: {e}")
                return False
        if controller_identity is not None and reviewer_app_identity is not None and controller_identity.app_id == reviewer_app_identity.app_id:
            logger.warning(f"Controller and reviewer roles use the same GitHub App for PR #{pr_number}; refusing merge")
            return False

        # Keep qualified evidence of an open, reviewed product PR even if another
        # actor integrates it before our native request. It grants no send on its own.
        attempt_scope = policy.capture_approval(repo_name, pr_number, head_sha)

        def _authorize_new_merge_effect() -> None:
            if config.development_pr_admission is not None:
                config.development_pr_admission.require(repo_name, pr_number, client.get_pull_request_metadata_strict(repo_name, pr_number))
            guard = _pr_automation_decision(client, repo_name, pr_number)
            if not guard.allowed:
                raise PRAutomationRefused(guard)

        def _advance(
            effect_name: EffectName,
            attempt_fn,
            reconcile_fn,
            *,
            expected_operation=None,
            require_approval_complete: bool = False,
        ) -> AdapterResult:
            current = store.get(identity)
            effect = current.effect(effect_name) if current is not None else None
            mutation_token = token
            sender_binding = None
            if effect_name is EffectName.APPROVAL:
                reviewer_credential = resolve_reviewer_mutation_credential(repo_name)
                if controller_identity is not None and controller_identity.app_id == reviewer_credential.app_id:
                    raise RuntimeError("Controller and reviewer roles must use distinct GitHub Apps")
                mutation_token = reviewer_credential.token
                sender_binding = EffectSenderBinding(
                    "reviewer",
                    reviewer_credential.api_origin,
                    reviewer_credential.repository,
                    reviewer_credential.app_id,
                    reviewer_credential.installation_id,
                    reviewer_credential.bot_login,
                )
                if effect is not None and effect.state is EffectState.DELIVERY_UNKNOWN:
                    return reconcile_fn(
                        store,
                        mutation_token,
                        identity,
                        reviewer_identity=reviewer_credential.bot_login,
                        observation_api=api,
                    )
            elif effect is not None and effect.state is EffectState.DELIVERY_UNKNOWN:
                return reconcile_fn(store, mutation_token, identity, observation_api=api)
            _authorize_new_merge_effect()
            if effect_name is EffectName.MERGE and isinstance(client, SharedGitHubClient) and getattr(client, "_auth_provider", None) is not None:
                from .merge_operation_adapter import controller_merge_sender

                mutation_token, sender_binding = controller_merge_sender(client, repo_name)
            correlation = {}
            if expected_operation is not None:
                correlation = {
                    "expected_generation": expected_operation.generation,
                    "expected_head_sha": expected_operation.expected_head_sha,
                }
                if effect_name is EffectName.MERGE:
                    correlation["require_approval_complete"] = require_approval_complete
                    correlation["attempt_scope"] = attempt_scope
                    correlation["attempt_authorizer"] = lambda operation_id, generation, attempt_id: policy.authorize(operation_id, generation, attempt_id, expected_operation.expected_head_sha)

            def authorize_before_send() -> None:
                _authorize_new_merge_effect()
                if effect_name is EffectName.APPROVAL:
                    policy.authorize_approval(repo_name, pr_number, attempt_scope, head_sha)

            return attempt_fn(
                store,
                mutation_token,
                identity,
                sender_binding=sender_binding,
                **({"observation_api": api} if effect_name is EffectName.APPROVAL else {}),
                new_effect_authorizer=authorize_before_send,
                **correlation,
            )

        def _try_merge(method: str, target_head_sha: str) -> AdapterResult:
            guard = _pr_automation_decision(client, repo_name, pr_number)
            if not guard.allowed:
                raise PRAutomationRefused(guard)
            retained_operation = store.get(identity)
            operation = store.get_or_create(
                identity,
                expected_head_sha=target_head_sha,
                merge_method=method,
                approval_credential_role="auto-coder-bot",
                reviewer_identity=reviewer_identity,
                needs_approval=needs_approval,
            )

            def _confirms_invocation_effect(result: AdapterResult, effect_name: EffectName) -> bool:
                """Accept completion only when it belongs to this invocation generation."""
                if result.kind not in (AdapterOutcomeKind.CONFIRMED_COMPLETE, AdapterOutcomeKind.ALREADY_SATISFIED):
                    return False
                resolved = result.operation
                if resolved.generation != operation.generation or resolved.expected_head_sha != operation.expected_head_sha:
                    return False
                effect = resolved.effect(effect_name)
                if effect_name is EffectName.APPROVAL and effect.state is EffectState.NOT_NEEDED:
                    return result.kind is AdapterOutcomeKind.CONFIRMED_COMPLETE and result.reason == "current_approval_observed"
                receipt = effect.receipt
                return effect.state is EffectState.CONFIRMED_COMPLETE and effect.generation == operation.generation and receipt is not None and receipt.target_head_sha == operation.expected_head_sha

            if approval_applicability is None and retained_operation is not None and retained_operation.effect(EffectName.APPROVAL).state is EffectState.NOT_NEEDED and retained_operation.effect(EffectName.MERGE).state is not EffectState.CONFIRMED_COMPLETE:
                return AdapterResult(
                    AdapterOutcomeKind.INDETERMINATE,
                    operation,
                    reason="approval applicability is unavailable for retained legacy NOT_NEEDED state",
                )
            if needs_approval:
                approval_effect = operation.effect(EffectName.APPROVAL)
                if approval_effect.state is EffectState.NOT_NEEDED:
                    reviewer_credential = resolve_reviewer_mutation_credential(repo_name)
                    approval_result = observe_required_approval(
                        store,
                        reviewer_credential.token,
                        identity,
                        reviewer_credential.bot_login,
                        observation_api=api,
                    )
                else:
                    approval_result = _advance(
                        EffectName.APPROVAL,
                        attempt_approval,
                        reconcile_approval,
                        expected_operation=operation,
                    )
                if not _confirms_invocation_effect(approval_result, EffectName.APPROVAL):
                    if approval_result.kind in (AdapterOutcomeKind.CONFIRMED_COMPLETE, AdapterOutcomeKind.ALREADY_SATISFIED):
                        return AdapterResult(
                            AdapterOutcomeKind.SUPERSEDED,
                            approval_result.operation,
                            reason="uncorrelated_approval_completion",
                        )
                    return approval_result
            merge_result = _advance(
                EffectName.MERGE,
                attempt_merge,
                reconcile_merge,
                expected_operation=operation,
                require_approval_complete=needs_approval,
            )
            if merge_result.kind is AdapterOutcomeKind.DEFINITIVE_REJECTION:
                # Only a correlated rejection can release a claimed attempt for
                # an allowed alternate method. Every new attempt rechecks authority.
                policy.reconcile(repo_name, pr_number)
            if merge_result.kind in (AdapterOutcomeKind.CONFIRMED_COMPLETE, AdapterOutcomeKind.ALREADY_SATISFIED) and not _confirms_invocation_effect(merge_result, EffectName.MERGE):
                return AdapterResult(
                    AdapterOutcomeKind.SUPERSEDED,
                    merge_result.operation,
                    reason="uncorrelated_merge_completion",
                )
            return merge_result

        result = _try_merge(config.MERGE_METHOD.replace("--", ""), head_sha)

        if result.kind in (AdapterOutcomeKind.CONFIRMED_COMPLETE, AdapterOutcomeKind.ALREADY_SATISFIED) and result.operation.effect(EffectName.MERGE).state is EffectState.CONFIRMED_COMPLETE:
            return _finalize_merge_success(repo_name, pr_number, config.MERGE_METHOD, client)

        approval_effect = result.operation.effect(EffectName.APPROVAL)
        if needs_approval and approval_effect.state not in (EffectState.NOT_NEEDED, EffectState.CONFIRMED_COMPLETE):
            log_action(f"Auto-approval not completed for PR #{pr_number}: {_describe_merge_operation_outcome(result)}")
            _record_pr_stage(pr_number, "pr.merge-delivery", f"pr#{pr_number} merge delivery", Outcome.DEFERRED, {"examined_head": head_sha, "reason": "approval not completed", "detail": _describe_merge_operation_outcome(result)})
            return False

        # Anything short of a definitive, cause-specified rejection is a
        # retryable pending state (mutation spacing, a real throttle, an
        # operational block, an indeterminate delivery, or a superseded
        # head): REQ-002/REQ-007 forbid diagnostic GETs, alternate methods,
        # conflict repair, or LLM fallback for any of these. The durable
        # operation (and, in the daemon, merge_operation_scheduler) is what
        # retries it once its own deadline has passed.
        if result.kind is not AdapterOutcomeKind.DEFINITIVE_REJECTION:
            log_action(f"Merge not completed for PR #{pr_number}: {_describe_merge_operation_outcome(result)}")
            _record_pr_stage(pr_number, "pr.merge-delivery", f"pr#{pr_number} merge delivery", Outcome.DEFERRED, {"examined_head": head_sha, "reason": "not a definitive rejection", "detail": _describe_merge_operation_outcome(result)})
            return False

        # A definitive, cause-specified rejection: only now may current
        # conditions be consulted to choose between conflict repair and an
        # allowed alternate method (REQ-007).
        return _handle_definitive_merge_rejection(
            repo_name,
            pr_number,
            config,
            client,
            api,
            owner,
            repo,
            store,
            identity,
            _try_merge,
            head_sha,
            route_disposition,
        )

    except (WorkConflict, DevelopmentAdmissionRefused) as exc:
        _record_pr_stage(pr_number, "pr.merge-delivery", f"pr#{pr_number} merge delivery", Outcome.DEFERRED, {"reason": str(exc)})
        if route_disposition is not None:
            route_disposition.outcome = PRProcessingOutcome.DEFERRED
            route_disposition.reason = str(exc)
        return False
    except PRAutomationRefused as exc:
        guard = exc.decision
        _record_pr_stage(pr_number, "pr.merge-delivery", f"pr#{pr_number} merge delivery", Outcome.BLOCKED if guard.blocked else Outcome.DEFERRED, {"reason": guard.reason})
        if route_disposition is not None:
            route_disposition.outcome = PRProcessingOutcome.BLOCKED if guard.blocked else PRProcessingOutcome.DEFERRED
            route_disposition.reason = guard.reason
        return False
    except Exception as e:
        logger.error(f"Error merging PR #{pr_number}: {e}")
        _record_pr_stage(pr_number, "pr.merge-delivery", f"pr#{pr_number} merge delivery", Outcome.FAILED, {"reason": str(e)})
        if route_disposition is not None:
            route_disposition.outcome = PRProcessingOutcome.FAILED
            route_disposition.reason = str(e)
        return False


def _handle_definitive_merge_rejection(
    repo_name: str,
    pr_number: int,
    config: AutomationConfig,
    client: Any,
    api: Any,
    owner: str,
    repo: str,
    store: Any,
    identity: Any,
    try_merge: Any,
    head_sha: str,
    route_disposition: Optional[MergeRouteDisposition] = None,
) -> bool:
    """Handle a GitHub-confirmed, cause-specified merge rejection (REQ-007).

    Only reached once ``merge_operation_adapter`` has already classified the
    outcome as a definitive rejection (not a mutation-spacing defer, real
    throttle, operational block, or indeterminate delivery); it is therefore
    safe here to re-check current conditions and decide between an allowed
    alternate merge method and conflict resolution.
    """
    from .merge_operation_adapter import AdapterOutcomeKind
    from .merge_operation_state import EffectName, EffectState

    # Preserve the durable adapter's cause-specified classification across
    # the legacy boolean return. A successful retry below still returns True,
    # but every non-successful exit remains a rejection rather than being
    # reconstructed as an opaque deferral by the enclosing merge route.
    if route_disposition is not None:
        route_disposition.outcome = PRProcessingOutcome.FAILED
        route_disposition.reason = "Definitive merge rejection"

    try:
        pr_info = api.pulls.get(owner, repo, pr_number)
    except Exception as e:
        logger.warning(f"Could not re-check PR #{pr_number} after merge rejection: {e}")
        return False

    is_conflict = pr_info.get("mergeable") is False

    if not is_conflict:
        allowed = _get_allowed_merge_methods(repo_name)
        selected = config.MERGE_METHOD
        # REQ-007: an alternate method is only a candidate once current
        # repository settings actually show the selected method disallowed
        # and an alternate allowed -- never merely because the selected one
        # failed.
        if selected not in allowed:
            for alt in [m for m in ["--squash", "--merge", "--rebase"] if m != selected and m in allowed]:
                store.manual_reset_effect(identity, EffectName.MERGE)
                alt_result = try_merge(alt.replace("--", ""), head_sha)
                if alt_result.kind in (AdapterOutcomeKind.CONFIRMED_COMPLETE, AdapterOutcomeKind.ALREADY_SATISFIED) and alt_result.operation.effect(EffectName.MERGE).state is EffectState.CONFIRMED_COMPLETE:
                    return _finalize_merge_success(repo_name, pr_number, alt, client)
            log_action(f"Failed to merge PR #{pr_number} with any currently allowed merge method", False, "Merge API failed")
            _record_pr_stage(pr_number, "pr.merge-delivery", f"pr#{pr_number} merge delivery", Outcome.FAILED, {"examined_head": head_sha, "reason": "no allowed alternate merge method succeeded"})
            if route_disposition is not None:
                route_disposition.outcome = PRProcessingOutcome.FAILED
                route_disposition.reason = "No allowed alternate merge method succeeded"
            return False

        log_action(f"Failed to merge PR #{pr_number}", False, "Merge API failed (not conflict)")
        _record_pr_stage(pr_number, "pr.merge-delivery", f"pr#{pr_number} merge delivery", Outcome.FAILED, {"examined_head": head_sha, "reason": "definitive rejection (not a conflict)"})
        if route_disposition is not None:
            route_disposition.outcome = PRProcessingOutcome.FAILED
            route_disposition.reason = "Definitive merge rejection"
        try:
            pr_data = {"number": pr_number, "body": pr_info.get("body", "")}
            _trigger_fallback_for_pr_failure(repo_name, pr_data, "Automatic merge failed")
        except Exception:
            pass
        return False

    logger.info(f"PR #{pr_number} has merge conflicts, attempting to resolve...")
    log_action(f"PR #{pr_number} has merge conflicts, attempting resolution")

    # Dependency-bot PRs (Dependabot/Renovate) are never conflict-resolved:
    # the bot recreates the PR against the updated base branch by itself.
    try:
        controller_identity = client.get_authenticated_controller_identity(repo_name)
    except Exception:
        controller_identity = None
    if _is_dependabot_pr(pr_info, controller_identity) and not _has_dependabot_repair_participation(repo_name, pr_info):
        logger.info(f"PR #{pr_number} is a dependency-bot PR with merge conflicts. Skipping conflict resolution.")
        log_action(f"Skipped merge conflict resolution for dependency-bot PR #{pr_number}")
        _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.SKIPPED, {"effect": "merge-conflict", "reason": "dependency-bot PR"})
        return False

    cloud_repair = _dispatch_cloud_conflict_repair(repo_name, pr_info, client)
    if cloud_repair.disposition is RepairDisposition.ACCEPTED_OR_UNCERTAIN:
        for action in cloud_repair.actions:
            log_action(action)
        log_action(f"Delegated merge-conflict repair for PR #{pr_number} to its existing cloud session")
        _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.ACCEPTED_HANDOFF, {"effect": "merge-conflict", "backend": "cloud"})
        return False

    if cloud_repair.disposition is RepairDisposition.DEFERRED or cloud_repair.receipt_state is RepairFactState.AVAILABLE:
        logger.info(f"Cloud merge-conflict repair for PR #{pr_number} remains provider-owned; waiting for reobservation")
        _record_pr_stage(pr_number, "pr.repair-delegation", f"pr#{pr_number} repair delegation", Outcome.DEFERRED, {"effect": "merge-conflict", "backend": "cloud", "reason": cloud_repair.reason})
        if route_disposition is not None:
            route_disposition.outcome = PRProcessingOutcome.DEFERRED
            route_disposition.reason = cloud_repair.reason or "Cloud conflict repair requires reobservation"
            route_disposition.retry_not_before = cloud_repair.retry_not_before
        return False

    local_admission = _offer_selected_local_pr_repair(
        repo_name,
        pr_info,
        RepairKind.MERGE_CONFLICT,
        client,
        conflict_eligible=True,
    )
    assert local_admission is not None
    accepted = local_admission.disposition is RepairDisposition.ACCEPTED_OR_UNCERTAIN
    _record_pr_stage(
        pr_number,
        "pr.repair-delegation",
        f"pr#{pr_number} repair delegation",
        Outcome.ACCEPTED_HANDOFF if accepted else Outcome.DEFERRED,
        {
            "effect": "merge-conflict",
            "backend": "local",
            "job_id": local_admission.receipt,
            "reason": local_admission.reason,
        },
    )
    log_action(local_admission.reason)
    if route_disposition is not None:
        route_disposition.outcome = PRProcessingOutcome.DEFERRED
        route_disposition.reason = local_admission.reason
    return False


def _poll_pr_mergeable(
    repo_name: str,
    pr_number: int,
    config: AutomationConfig,
    timeout_seconds: int = 60,
    interval: int = 5,
) -> bool:
    """Poll PR mergeable state for a short period. Returns True if becomes mergeable.
    Uses: gh pr view <num> --repo <repo> --json mergeable,mergeStateStatus
    """
    try:
        from auto_coder.util.gh_cache import get_ghapi_client

        token = GitHubClient.get_instance().token
        api = get_ghapi_client(token)
        owner, repo = repo_name.split("/")

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                pr_info = api.pulls.get(owner, repo, pr_number)
                if pr_info.get("mergeable") is True:
                    return True
            except Exception:
                pass

            # Sleep before next poll
            time.sleep(max(1, interval))
        return False
    except Exception:
        return False


def _get_allowed_merge_methods(repo_name: str) -> List[str]:
    """Return list of allowed merge method flags for the repository.
    Maps GitHub repo settings to gh merge flags.
    """
    allowed: List[str] = []
    try:
        # Use GhApi to get allowed merge methods
        from auto_coder.util.gh_cache import get_ghapi_client

        token = GitHubClient.get_instance().token
        api = get_ghapi_client(token)
        owner, repo = repo_name.split("/")

        repo_data = api.repos.get(owner, repo)

        if repo_data.get("allow_squash_merge"):
            allowed.append("--squash")
        if repo_data.get("allow_merge_commit"):
            allowed.append("--merge")
        if repo_data.get("allow_rebase_merge"):
            allowed.append("--rebase")

        return allowed
    except Exception as e:
        logger.warning(f"Failed to get allowed merge methods via GhApi: {e}")
        return []


@serialize_checkout
def _resolve_pr_merge_conflicts(repo_name: str, pr_number: int, config: AutomationConfig) -> bool:
    """Execute definitive local conflict repair through the bounded service."""
    pr_data: Dict[str, Any] = {"number": pr_number}
    try:
        token = GitHubClient.get_instance().token
        api = get_ghapi_client(token)
        owner, repo = repo_name.split("/")
        pr_data = api.pulls.get(owner, repo, pr_number)
    except Exception as exc:
        # The operation retains its established lookup/fallback behavior.  This
        # observation only enriches the immutable service identity when usable.
        logger.debug(f"Could not pre-observe PR #{pr_number} conflict target: {exc}")

    base_ref = str(pr_data.get("base", {}).get("ref") or config.MAIN_BRANCH)
    expected_head = str(pr_data.get("head", {}).get("sha") or "")
    request = BaseUpdateExecutionRequest(repo_name, pr_number, expected_head, base_ref, "definitive-local-conflict")
    service = BaseUpdateConflictExecutionService()

    return service.execute_conflict_repair(request, config=config).disposition is RepairDisposition.APPLIED


def _fix_pr_issues_with_testing(
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    github_logs: str,
    failed_tests: List[str] | None = None,
) -> PRActionList:
    """Repair a PR's CI failure from the reported failures with focused local checks.

    CI owns full validation. Every local corrective call carries the CI-repair
    designation (no automatic unscoped baseline), the known-failure set F is the
    distinct failed test files reported by the CI diagnostics, and after each edit
    all of F is re-run through the explicit-file test runner. The resulting
    candidate is submitted for CI validation without requiring local full-suite
    success; local outcomes never establish CI clearance or merge authority.
    """
    request = LocalCIRepairRequest(repo_name, pr_data["number"], "", "", True, (), config, object())
    result = execute_correction(request, github_logs, failed_tests, _local_ci_correction_ports(repo_name, pr_data, config), extract_all_failed_tests)
    actions = PRActionList(result.actions)
    actions.repair_attempt_started = result.attempt_started is True
    actions.resulting_head = result.candidate_head
    actions.synchronized = result.synchronized
    return actions


def _local_ci_correction_ports(
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    *,
    github_client: GitHubClient | None = None,
    adopted_specification_id: str | None = None,
    initial_reads: contextlib.ExitStack | None = None,
    cloud_ci_resolution: IssueOracleResolution | None = None,
    captured_manager: object | None = None,
    workspace_root: Path | None = None,
) -> CorrectionPorts:
    pr_number = pr_data["number"]

    def get_current() -> Optional[BackendManager]:
        if captured_manager is not None:
            return captured_manager  # type: ignore[return-value]
        try:
            return get_llm_backend_manager()
        except Exception as exc:
            logger.debug(f"Could not get LLM backend manager: {exc}")
            return None

    def get_high_score() -> Optional[BackendManager]:
        if captured_manager is not None:
            return captured_manager  # type: ignore[return-value]
        try:
            return create_high_score_backend_manager()
        except Exception as exc:
            logger.debug(f"Could not create high score backend manager: {exc}")
            return None

    def durable_resolution() -> IssueOracleResolution | None:
        if adopted_specification_id is None:
            return None
        from . import issue_context
        from .managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts

        # Recheck the captured adoption after preparation and each focused run.
        # Refusals must escape the best-effort edit handlers before mark_started.
        contract = ManagedImplementationContracts(github_client).resolve_repair(repo_name, pr_number, adopted_specification_id)
        if contract is not None:
            return IssueOracleResolution(managed_contract=contract)

        # Ordinary resolution can observe a binding created since resolve_repair.
        # Pass its checked result through so rendering cannot look it up again.
        ordinary = issue_context.resolve_issue_oracles(github_client, repo_name, pr_data=pr_data, pr_body=pr_data.get("body", ""))
        if not isinstance(ordinary, IssueOracleResolution):
            raise ManagedContractUnavailable("Ordinary CI repair context is unavailable")
        if ordinary.managed_unavailable or ordinary.error:
            raise ManagedContractUnavailable(ordinary.error or "Managed CI repair authority is unavailable")
        if ordinary.managed_contract is not None:
            raise ManagedContractUnavailable("The PR became managed after the retained CI repair was classified as independent")
        return ordinary

    def initial(logs: str, manager: object | None, targets: List[str], started: Callable[[], None]) -> Sequence[str]:
        # End immutable artifact reuse before the editor or focused checks run.
        resolution = cloud_ci_resolution if cloud_ci_resolution is not None else durable_resolution()
        if initial_reads is not None:
            initial_reads.close()
        return _apply_github_actions_fix(repo_name, pr_data, config, logs, github_client=github_client, resolution=resolution, backend_manager=manager, focused_targets=targets, on_invocation_started=started)  # type: ignore[arg-type]

    def focused(targets: List[str]) -> FocusedVerification:
        with ProgressStage("Running focused local checks"):

            def run_selected(selected_config: AutomationConfig, *, test_file: str) -> Dict[str, Any]:
                if workspace_root is None:
                    return run_local_tests(selected_config, test_file=test_file)
                return run_local_tests(selected_config, test_file=test_file, workspace_root=workspace_root)

            return verify_targets(
                targets,
                run_selected,
                config,
                workspace_root=workspace_root,
            )

    def follow_up(raw: Dict[str, Any], history: List[Dict[str, object]], manager: object | None, started: Callable[[], None]) -> Tuple[Sequence[str], str]:
        return _apply_local_test_fix(repo_name, pr_data, config, raw, history, github_client=github_client, resolution=durable_resolution(), backend_manager=manager, on_invocation_started=started)  # type: ignore[arg-type]

    from .util.github_action import is_item_closed_on_github

    def pr_closed() -> bool:
        from .util.gh_cache import GitHubClient as LocalGitHubClient

        client = github_client if github_client is not None else LocalGitHubClient.get_instance()
        return is_item_closed_on_github(repo_name, "pr", pr_number, client)

    return CorrectionPorts(
        automatic_fix_enabled=lambda: _is_automatic_test_fix_enabled(config, repo_name),
        current_backend=get_current,
        high_score_backend=get_high_score,
        initial_correction=initial,
        verify=focused,
        follow_up=follow_up,
        new_work_allowed=new_work_allowed,
        pr_closed=pr_closed,
        submit=lambda: _submit_ci_repair_candidate(repo_name, pr_number),
        defer_verification=lambda: os.environ.get("AUTO_CODER_DEFER_LOCAL_TESTS") == "1",
        trace_initial=lambda: get_trace_logger().log("Fixing Issues", f"Fixing PR #{pr_number} using GHA logs", item_type="pr", item_number=pr_number),
    )


def build_durable_ci_correction(job: Any, prepared: Any, github_client: Any, config: AutomationConfig) -> Any:
    """Rebuild an admitted CI correction from its captured backend and request."""
    from .cli_helpers import build_backend_manager
    from .llm_backend_config import active_repo_context, get_llm_config
    from .local_ci_repair_job import DurableCICorrection
    from .utils import bind_command_execution_cwd, reset_command_execution_cwd

    if github_client is None or not isinstance(getattr(job, "adopted_specification_id", None), str):
        return None
    try:
        payload = json.loads(job.invocation_input)
        captured_input = payload.get("invocation_input")
        if not isinstance(captured_input, str):
            return None
        captured = json.loads(captured_input)
        failed_checks = captured["failed_checks"]
        if not isinstance(failed_checks, list) or (not failed_checks and not captured.get("failed_ci_urls")):
            return None
        from .cloud_pr_followup import follows_pr_head
        from .local_job_handoff import LocalJobRecord
        from .managed_implementation_contract import ManagedImplementationContracts

        cloud_ci_resolution = None
        if isinstance(job, LocalJobRecord) and follows_pr_head(job):
            contract, pr_data = ManagedImplementationContracts(github_client).cloud_ci_input(job.repository, job.target_number, job.adopted_specification_id)
            cloud_ci_resolution = IssueOracleResolution(managed_contract=contract)
        else:
            pr_data = github_client.get_pull_request_metadata_strict(job.repository, job.target_number)
        pr_data = dict(pr_data)
        pr_data["_dependabot_compatibility_repair"] = captured.get("dependabot_compatibility_repair") is True
        if pr_data["_dependabot_compatibility_repair"]:
            # Use the fetched commits, never a moving remote PR diff.
            diff = subprocess.run(
                ["git", "diff", "--no-ext-diff", "--no-textconv", prepared.authority.base_identity, prepared.authority.head_sha, "--"],
                cwd=prepared.workspace,
                check=True,
                capture_output=True,
                text=True,
                errors="replace",
            )
            pr_data["_dependency_update_diff"] = diff.stdout[: config.MAX_PR_DIFF_SIZE]
        with active_repo_context(job.repository):
            backend_config = get_llm_config(repo_name=job.repository)
            if cloud_ci_resolution is not None:
                backend = backend_config.get_backend_config(job.backend_name)
                if job.cloud_edit_transport != "push" or not backend or not backend.enabled or backend_config.resolve_backend_type(job.backend_name) != "codex-exec-cloud":
                    return None
            manager = build_backend_manager(
                selected_backends=[job.backend_name],
                primary_backend=job.backend_name,
                models={job.backend_name: backend_config.get_model_for_backend(job.backend_name) or job.backend_name},
                automatic_session_resume=False,
            )
        diagnostics = _get_github_actions_logs(job.repository, config, failed_checks, pr_data, github_client=github_client) if failed_checks else ""
        failed_tests = extract_all_failed_tests(diagnostics)
    except Exception:
        return None

    @contextmanager
    def execution_context():  # type: ignore[no-untyped-def]
        with active_repo_context(job.repository):
            token = bind_command_execution_cwd(str(prepared.workspace))
            try:
                yield
            finally:
                reset_command_execution_cwd(token)

    request = LocalCIRepairRequest(job.repository, job.target_number, prepared.authority.head_sha, prepared.authority.head_ref, True, tuple(failed_checks), config, github_client)
    initial_reads = contextlib.ExitStack()
    ports = _local_ci_correction_ports(job.repository, pr_data, config, github_client=github_client, adopted_specification_id=job.adopted_specification_id, initial_reads=initial_reads, cloud_ci_resolution=cloud_ci_resolution, captured_manager=manager, workspace_root=prepared.workspace)
    return DurableCICorrection(request, diagnostics, failed_tests, ports, extract_all_failed_tests, execution_context, initial_reads)


def _submit_ci_repair_candidate(repo_name: str, pr_number: int) -> CIRepairSubmission:
    """Commit and push a real corrective diff for the still-open PR branch.

    Success means only that a candidate was submitted; CI validation of the
    resulting head remains pending until CI reports on it.
    """
    from .util.gh_cache import GitHubClient
    from .util.github_action import is_item_closed_on_github

    if is_item_closed_on_github(repo_name, "pr", pr_number, GitHubClient.get_instance()):
        return CIRepairSubmission((f"PR #{pr_number} is closed on GitHub; corrective changes were not submitted",))
    status = cmd.run_command(["git", "status", "--porcelain"])
    if not status.success or not status.stdout.strip():
        return CIRepairSubmission(("No changes generated by CI repair; nothing submitted",))
    cmd.run_command(["git", "add", "."])
    c_res = git_commit_with_retry(f"Auto-Coder: Fix issues based on GitHub Actions logs (PR #{pr_number})")
    if not c_res.success:
        return CIRepairSubmission((f"Failed to commit fixes: {c_res.stderr}",), attempt_started=True, synchronized=False)
    head_result = cmd.run_command(["git", "rev-parse", "HEAD"])
    resulting_head = head_result.stdout.strip() if head_result.success else ""
    p_res = git_push()
    if not p_res.success:
        return CIRepairSubmission(
            ("Committed fixes based on GitHub Actions logs", f"Failed to push fixes: {p_res.stderr}"),
            attempt_started=True,
            resulting_head=resulting_head,
            synchronized=False,
        )
    return CIRepairSubmission(
        (
            "Committed fixes based on GitHub Actions logs",
            "Pushed fixes to GitHub to trigger new Actions run; full validation is pending CI on the new head",
        ),
        attempt_started=True,
        resulting_head=resulting_head,
        synchronized=True,
    )


def _managed_cloud_ci() -> bool:
    """A refused Cloud delivery must not enter the focused-test retry loop."""
    from .llm_backend_config import get_llm_config
    from .muse_background_observation import current_muse_job_observation

    managed = current_muse_job_observation()
    if managed is None or managed.job.kind is not LocalJobKind.PR_CI_FAILURE or managed.job.cloud_edit_transport != "push":
        return False
    return get_llm_config(repo_name=managed.job.repository).resolve_backend_type(managed.job.backend_name) == "codex-exec-cloud"


def _apply_github_actions_fix(
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    github_logs: str,
    test_result: Optional[TestResult] = None,
    github_client: Optional[Any] = None,
    backend_manager: Optional[BackendManager] = None,
    focused_targets: Optional[List[str]] = None,
    on_invocation_started: Optional[Callable[[], None]] = None,
    resolution: IssueOracleResolution | None = None,
) -> List[str]:
    """Apply initial fix using GitHub Actions error logs.

    Enhanced: Optionally accepts a TestResult to pass structured error metadata
    and framework context to the LLM prompt for more targeted fixes.
    The LLM is instructed to edit files only; committing and pushing are handled
    by this code after a conflict-marker check.
    """
    actions: List[str] = []
    pr_number = pr_data["number"]
    compatibility_repair_context = render_prompt("pr.dependabot_compatibility_context", dependency_update_diff=pr_data.get("_dependency_update_diff", "")) if pr_data.get("_dependabot_compatibility_repair") is True else ""

    if not _is_automatic_test_fix_enabled(config, repo_name):
        return [f"Automatic test fix is disabled for PR #{pr_number}; skipping GitHub Actions fix"]

    try:
        # Get commit log since branch creation
        commit_log = get_commit_log(base_branch=config.MAIN_BRANCH)

        logger.info(f"Extracted important errors from GitHub Actions logs for PR #{pr_number}")

        # Extract linked issues context
        linked_issues_context = get_linked_issues_context(github_client, repo_name, pr_data.get("body", ""), pr_data, resolution)

        # Create prompt for GitHub Actions error fix (no commit/push by LLM)
        fix_prompt = render_prompt(
            "pr.github_actions_fix",
            pr_number=pr_number,
            repo_name=repo_name,
            pr_title=pr_data.get("title", "Unknown"),
            extracted_errors=github_logs,
            commit_log=commit_log or "(No commit history)",
            linked_issues_context=linked_issues_context,
            # Structured additions (safe if None)
            structured_errors=(test_result.extraction_context if test_result else {}),
            framework_type=(test_result.framework_type if test_result else None),
            focused_targets="\n".join(f"- {t}" for t in dedupe_targets(focused_targets)),
            compatibility_repair_context=compatibility_repair_context,
        )
        logger.debug(
            "Prepared GitHub Actions fix prompt for PR #%s (preview: %s)",
            pr_number,
            fix_prompt[:160].replace("\n", " "),
        )

        # Use LLM backend manager to run the prompt
        if not new_work_allowed():
            actions.append(f"Deferred GitHub Actions repair for PR #{pr_number}: graceful shutdown is draining")
            return actions
        logger.info(f"Requesting LLM GitHub Actions fix for PR #{pr_number}")
        with bind_ci_repair_designation(), bind_invocation_target(repo_name, f"pr#{pr_number}", "github_actions_repair"):
            if on_invocation_started is not None:
                on_invocation_started()
            response = run_llm_prompt(fix_prompt, backend_manager=backend_manager)
            if response == "NO_CHANGE" and _managed_cloud_ci():
                from .local_ci_repair_execution import NoCICorrectionRequired

                raise NoCICorrectionRequired()
            if response == "CANNOT_FIX" and _managed_cloud_ci():
                raise RuntimeError("Cloud CI delivery refused")

        if response:
            response_preview = response.strip()[: config.MAX_RESPONSE_SIZE] if response.strip() else "No response"
            actions.append(f"Applied GitHub Actions fix: {response_preview}...")
        else:
            actions.append("No response from LLM for GitHub Actions fix")

    except AutoCoderRetryableBackendError:
        raise
    except Exception as e:
        if _managed_cloud_ci():
            raise
        logger.error(f"Error applying GitHub Actions fix for PR #{pr_number}: {e}")
        actions.append(f"Error applying GitHub Actions fix for PR #{pr_number}: {e}")

    return actions


def _apply_local_test_fix(
    repo_name: str,
    pr_data: Dict[str, Any],
    config: AutomationConfig,
    test_result: Dict[str, Any],
    attempt_history: List[Dict[str, Any]],
    backend_manager: Optional[BackendManager] = None,
    github_client: Optional[Any] = None,
    on_invocation_started: Optional[Callable[[], None]] = None,
    resolution: IssueOracleResolution | None = None,
) -> Tuple[List[str], str]:
    """Apply fix using local test failure logs.

    This function uses the LLM backend manager to apply fixes based on local test failures,
    similar to apply_workspace_test_fix in fix_to_pass_tests_runner.py.

    Args:
        repo_name: Repository name
        pr_data: PR data dictionary
        config: AutomationConfig instance
        test_result: Test result dictionary from run_local_tests
        attempt_history: List of previous attempts with LLM outputs and test results
        backend_manager: Optional BackendManager instance to use (defaults to global singleton)

    Returns:
        Tuple of (actions_list, llm_response)
    """
    actions = []
    if not _is_automatic_test_fix_enabled(config, repo_name):
        return [f"Automatic test fix is disabled for PR #{pr_data['number']}; skipping local test repair"], ""
    if not new_work_allowed():
        return [f"Deferred local repair for PR #{pr_data['number']}: graceful shutdown is draining"], ""
    llm_response = ""
    with ProgressStage(f"Local test fix"):
        pr_number = pr_data["number"]

        try:
            # Extract important error information (convert legacy dict to TestResult)
            tr = TestResult(
                success=bool(test_result.get("success", False)),
                output=str(test_result.get("output", "")),
                errors=str(test_result.get("errors", "")),
                return_code=int(test_result.get("return_code", test_result.get("returncode", -1)) or -1),
                command=str(test_result.get("command", "")),
                test_file=test_result.get("test_file"),
                stability_issue=bool(test_result.get("stability_issue", False)),
                extraction_context=(test_result.get("extraction_context", {}) if isinstance(test_result.get("extraction_context", {}), dict) else {}),
                framework_type=test_result.get("framework_type"),
            )
            error_summary = extract_important_errors(tr)

            if not error_summary:
                actions.append(f"No actionable errors found in local test output for PR #{pr_number}")
                logger.info("Skipping LLM local test fix because no actionable errors were extracted")
                return actions, llm_response

            # Get commit log since branch creation
            commit_log = get_commit_log(base_branch=config.MAIN_BRANCH)

            # Format attempt history for inclusion in prompt
            history_text = ""
            if attempt_history:
                history_parts = []
                for hist in attempt_history:
                    attempt_num = hist.get("attempt_number", "N/A")
                    llm_output = hist.get("llm_output", "No output")
                    test_out = hist.get("test_result", {})
                    test_errors = test_out.get("errors", "") or test_out.get("output", "")
                    # Truncate long outputs
                    test_errors_truncated = (test_errors[:500] + "...") if len(test_errors) > 500 else test_errors
                    llm_output_truncated = (llm_output[:300] + "...") if len(str(llm_output)) > 300 else llm_output
                    history_parts.append(f"Attempt {attempt_num}:\n" f"  LLM Output: {llm_output_truncated}\n" f"  Test Result: {test_errors_truncated}")
                history_text = "\n\n".join(history_parts)

            # Extract linked issues context
            linked_issues_context = get_linked_issues_context(github_client, repo_name, pr_data.get("body", ""), pr_data, resolution)

            # Create prompt for local test error fix
            fix_prompt = render_prompt(
                "pr.local_test_fix",
                pr_number=pr_number,
                repo_name=repo_name,
                pr_title=pr_data.get("title", "Unknown"),
                error_summary=error_summary[: config.MAX_PROMPT_SIZE],
                test_command=test_result.get("command", "pytest -q --maxfail=1"),
                commit_log=commit_log or "(No commit history)",
                attempt_history=history_text,
                linked_issues_context=linked_issues_context,
                compatibility_repair_context=(render_prompt("pr.dependabot_compatibility_context", dependency_update_diff=pr_data.get("_dependency_update_diff", "")) if pr_data.get("_dependabot_compatibility_repair") is True else ""),
            )
            logger.debug(
                "Prepared local test fix prompt for PR #%s (preview: %s)",
                pr_number,
                fix_prompt[:160].replace("\n", " "),
            )

            # Use LLM backend manager to run the prompt
            # Check if llm_client has run_test_fix_prompt method (BackendManager)
            # or fall back to _run_llm_cli
            logger.info(f"Requesting LLM local test fix for PR #{pr_number}")

            # If test_file is not in the result, try to extract it from the output
            if not tr.test_file:
                tr.test_file = extract_first_failed_test(tr.output, tr.errors)

            # BackendManager with test file tracking
            manager = backend_manager or get_llm_backend_manager()
            if not new_work_allowed():
                actions.append(f"Deferred local repair for PR #{pr_number}: graceful shutdown is draining")
                return actions, llm_response
            with bind_ci_repair_designation():
                if on_invocation_started is not None:
                    on_invocation_started()
                llm_response = manager.run_test_fix_prompt(fix_prompt, current_test_file=tr.test_file)
                if llm_response == "CANNOT_FIX" and _managed_cloud_ci():
                    raise RuntimeError("Cloud CI delivery refused")

            if llm_response:
                response_preview = llm_response.strip()[: config.MAX_RESPONSE_SIZE] if llm_response.strip() else "No response"
                actions.append(f"Applied local test fix: {response_preview}...")
            else:
                actions.append("No response from LLM for local test fix")

        except AutoCoderRetryableBackendError:
            raise
        except Exception as e:
            if _managed_cloud_ci():
                raise
            actions.append(f"Error applying local test fix for PR #{pr_number}: {e}")
            logger.error(f"Error applying local test fix for PR #{pr_number}: {e}", exc_info=True)

    return actions, llm_response
