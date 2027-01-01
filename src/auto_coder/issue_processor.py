"""
Issue processing functionality for Auto-Coder automation engine.
"""

import hashlib
import json
import os
import re
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, TypedDict, Union, cast

from dateutil import parser

from auto_coder.util.gh_cache import get_ghapi_client, is_implementation_ready, resolve_authoritative_item_type
from auto_coder.util.github_action import _check_github_actions_status, check_and_handle_closed_state, check_github_actions_and_exit_if_in_progress, get_detailed_checks_from_history

from .attempt_manager import get_current_attempt, increment_attempt
from .automation_config import AutomationConfig, CandidateProcessingResult, ProcessedIssueResult, ProcessResult
from .backend_manager import BackendManager, get_llm_backend_manager, parse_llm_output_as_json, run_llm_noedit_prompt
from .branch_manager import BranchManager
from .cloud_issue_destination import CloudDestinationConflict, provider_destination, require_cloud_evidence, require_live_destination
from .cloud_manager import CloudManager, CloudTaskBinding
from .codex_cloud_task import canonical_codex_cloud_task_url
from .dispatch_claim_store import DispatchIdentity, DispatchOutcome, get_dispatch_claim_store
from .exceptions import AutoCoderRetryableBackendError, AutoCoderUsageLimitError, CloudSubmissionNotStartedError
from .execution_trace import EventKind, Outcome, get_trace_collector
from .git_branch import branch_context, extract_attempt_from_branch
from .git_commit import commit_and_push_changes, git_push
from .git_info import get_commit_log, get_current_branch, parse_github_repo_from_url
from .github_app_reviewer import load_reviewer_app_config
from .github_controller_auth import require_distinct_reviewer_app
from .implementation_ownership import confirm_implementation_ownership
from .implementation_slots import ImplementationOwner, ImplementationSlotRepository
from .invocation_admission import bind_invocation_target, take_pending_invocation_handle
from .issue_context import get_linked_issues_context, validate_issue_references
from .issue_destination import IssueDestination
from .issue_destination import implementation_branch as bound_implementation_branch
from .issue_destination import require_pr_destination, synchronous_target_refusal
from .issue_dispatch import AdapterOutcome
from .issue_job_finalizer import PrCreationDefinitelyUnsent, PrCreationEvidence, is_attributable_pr_number, publication_attempt_marker
from .issue_stage_routing import ImplementationRetryRequest, IssueStageRoutingStore
from .label_manager import LabelManager, LabelManagerContext, LabelOperationError, filter_legacy_auto_coder_label, resolve_pr_labels_with_priority
from .logger_config import get_gh_logger, get_logger
from .managed_implementation_handoff import implementation_prompt, retain_product_role, revalidate_issue_provider
from .ordinary_issue_adapter import IssueDispatchExecution, OrdinaryIssueAdapterComposition, OrdinaryIssueAdapterEffects, OrdinaryIssueAdapterInput
from .progress_footer import ProgressStage, newline_progress, set_progress_item
from .prompt_loader import render_prompt
from .retry_dispatch import RetryDispatchCreationBlocked, RetryDispatchRepository
from .shutdown_context import new_work_allowed
from .specification_repository import PairResolution, SpecificationRepositoryAdmission, format_specification_repository_binding
from .trace_logger import get_trace_logger
from .util.gh_cache import GitHubClient
from .util.github_request_outcome import GitHubApiOutcome, RequestCapture, capture_github_request
from .utils import CommandExecutor
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowBindingResult, WorkflowPrBindingRepository, WorkflowPrPurpose
from .worktree_utils import LocalPreparationNotStartedError

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobRecord, LocalJobStore
    from .managed_implementation_contract import ManagedImplementationContract
    from .specification_repository import ResolvedSpecificationPair

logger = get_logger(__name__)
cmd = CommandExecutor()

_CLOSING_REFERENCE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)(?:\s*:\s*|\s+)" r"(?=(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+\b)",
    re.IGNORECASE,
)
_LITERAL_REFERENCE_PUNCTUATION = str.maketrans({"#": "&#35;", "-": "&#45;", ":": "&#58;"})


def _implementation_pr_body(generated_body: str, issue_number: int) -> str:
    """Render generated prose with one controller-authorized closing reference."""
    non_closing_body = _CLOSING_REFERENCE.sub("Refs ", generated_body).strip()
    return f"Closes #{issue_number}\n\n{non_closing_body}"


def _durable_retry_authority(
    repository: str,
    issue_number: int,
    supplied: ImplementationRetryRequest,
) -> ImplementationRetryRequest:
    """Reload and validate retry authority at the provider creation boundary."""
    if supplied.status != "owned" or not supplied.ownership_reference:
        raise ValueError("retry authority has not acquired real implementation ownership")
    routing_path = Path(os.environ.get("AUTO_CODER_ISSUE_STAGE_ROUTING_DB", "~/.auto-coder/issue-stage-routing.sqlite3")).expanduser()
    retained = IssueStageRoutingStore(routing_path).retry_request(supplied.request_id)
    if retained is None:
        raise ValueError("durable retry request is missing")
    expected = (
        repository,
        issue_number,
        supplied.generation,
        supplied.attempt_id,
        supplied.status,
        supplied.ownership_reference,
    )
    actual = (
        retained.repository,
        retained.target_number,
        retained.generation,
        retained.attempt_id,
        retained.status,
        retained.ownership_reference,
    )
    if actual != expected or retained.status != "owned" or not retained.ownership_reference:
        raise ValueError("durable retry request does not match owned dispatch authority")
    return retained


def _retry_predecessor(authority: ImplementationRetryRequest) -> Optional["CloudTaskBinding"]:
    from .cloud_manager import CloudTaskBinding

    if authority.predecessor_provider and authority.predecessor_task_id:
        return CloudTaskBinding(
            authority.predecessor_provider,
            authority.predecessor_task_id,
            authority.predecessor_backend_name or "",
        )
    return None


def _recognized_retry_predecessors(dispatch: RetryDispatchRepository, request_id: str) -> tuple[CloudTaskBinding, ...]:
    return tuple(CloudTaskBinding(provider, task_id, backend) for provider, task_id, backend in dispatch.accepted_predecessors(request_id))


def _acknowledge_retry_projection(
    manager: CloudManager,
    dispatch: RetryDispatchRepository,
    request_id: str,
    issue_number: int,
    binding: CloudTaskBinding,
) -> str:
    disposition = manager.confirm_retry_binding(
        issue_number,
        binding,
        lambda: dispatch.is_latest_accepted(request_id),
        lambda: dispatch.mark_tracking_complete(request_id),
    )
    if disposition == "historical":
        dispatch.mark_historical(request_id, "a later accepted retry owns the current pointer")
    return disposition


def generate_work_branch_name(issue_number: int, attempt: int) -> str:
    """
    Generate the work branch name based on the issue number and attempt.

    Args:
        issue_number: The issue number.
        attempt: The attempt number.

    Returns:
        The generated work branch name.

    Note:
        Uses underscore separator (_) instead of slash (/) to avoid Git ref namespace conflicts.
        Format: issue-<number>_attempt-<attempt>
        This is the new format introduced in v1.x.x to replace the legacy slash format (issue-<number>/attempt-<attempt>)
        Both formats are supported for backward compatibility.
    """
    if attempt > 0:
        return f"issue-{issue_number}_attempt-{attempt}"
    return f"issue-{issue_number}"


def _record_dispatch_stage(
    issue_number: int,
    stage_id: str,
    label: str,
    outcome: Outcome,
    facts: Optional[Dict[str, Any]] = None,
    kind: EventKind = EventKind.STAGE_RESULT,
) -> None:
    """Record a dispatch/implementation stage event using the ambient execution scope.

    The scope is bound by ``AutomationEngine`` before this module's dispatch
    functions run (REQ-002); when none is bound, ``TraceCollector`` retains
    the event as legacy/unscoped instead of inventing one. A diagnostic-
    recorder failure is caught here and never propagates into the dispatch
    decision it is describing (REQ-008).
    """
    try:
        merged_facts = {"issue_number": issue_number, **(facts or {})}
        get_trace_collector().record_event(
            kind,
            stage_id=stage_id,
            origin=stage_id,
            label=label,
            outcome=outcome,
            facts=merged_facts,
        )
    except Exception:
        logger.debug(f"Diagnostic trace recording failed for issue#{issue_number} stage {stage_id}; continuing", exc_info=True)


class _ManagedIssueArguments(TypedDict, total=False):
    managed_contract: "ManagedImplementationContract"
    implementation_incarnation: str


def _managed_no_change_action(github: GitHubClient, contract: "ManagedImplementationContract", attempt: Optional[str], incarnation: str, *, source: str = "") -> Optional[str]:
    from .managed_no_change import managed_no_change, no_change_identity
    from .specification_repository import specification_pair_identity

    adopted = contract.adoption
    try:
        if not attempt or not incarnation:
            raise ValueError("The managed implementation occurrence is unavailable")
        occurrence = ("direct", attempt, incarnation)
        service = managed_no_change(github, Path.cwd())
        if service.work.implementation_attempt_adoption(adopted.repository, adopted.issue_number, attempt, incarnation) != adopted.adoption_id:
            raise ValueError("The implementation occurrence has no receipt for this adopted specification")
        key = no_change_identity(adopted.repository, adopted.issue_number, adopted.adoption_id, occurrence)
        if source:
            service.begin(adopted.repository, adopted.issue_number, adopted.adoption_id, specification_pair_identity(adopted.pair), source, occurrence)
        elif service.get(key) is None:
            return None
        result = service.advance(key)
        if result.status == "delivered":
            return f"Recorded verified no-change product delivery at {result.result_sha} ({result.verification_id})"
        return f"No-change delivery {result.status}: {result.reason}"
    except Exception as exc:
        return f"Deferred managed no-change reconciliation: {exc}"


def _take_issue_actions(
    repo_name: str,
    issue_data: Dict[str, Any],
    config: AutomationConfig,
    github_client: GitHubClient,
    backend_manager: Optional[BackendManager] = None,
    implementation_slots: Optional[ImplementationSlotRepository] = None,
    retry_authority: Optional[ImplementationRetryRequest] = None,
    implementation_attempt: Optional[str] = None,
    raise_on_failure: bool = False,
    specification_pair: Optional["ResolvedSpecificationPair"] = None,
    managed_contract: Optional["ManagedImplementationContract"] = None,
    implementation_incarnation: str = "",
) -> List[str]:
    """Take actions on an issue using direct LLM CLI analysis and implementation.

    Args:
        backend_manager: Backend manager used for the implementation run.
            Defaults to the current LLM backend manager.
    """
    actions = []
    issue_number = issue_data["number"]
    try:
        managed_contract = revalidate_issue_provider(github_client, repo_name, int(issue_number), managed_contract, implementation_attempt, implementation_incarnation, slots=implementation_slots)
    except Exception as exc:
        return [f"Deferred implementation for issue #{issue_number}: {exc}"]
    specification_pair = managed_contract.adoption.pair
    implementation_branch = specification_pair.implementation.target_branch if specification_pair is not None else config.MAIN_BRANCH

    if retry_authority is not None and managed_contract is not None:
        retained = _managed_no_change_action(github_client, managed_contract, implementation_attempt, implementation_incarnation)
        if retained is not None:
            return [retained]
    retry_dispatch: Optional[RetryDispatchRepository] = None
    if retry_authority is not None:
        if retry_authority.status != "owned" or not retry_authority.ownership_reference:
            return [f"Deferred local implementation for issue #{issue_number}: retry dispatch authority is unavailable: retry authority has not acquired real implementation ownership"]
        if backend_manager is None:
            try:
                backend_manager = get_llm_backend_manager()
            except Exception as exc:
                return [f"Deferred local implementation for issue #{issue_number}: selected backend is unavailable: {exc}"]
        retry_dispatch = RetryDispatchRepository(repo_name)
        current_backend = getattr(backend_manager, "_current_backend_name", None)
        backend_identity = str(getattr(backend_manager, "backend_name", None) or getattr(backend_manager, "name", None) or (current_backend() if callable(current_backend) else None) or "local")
        try:
            handoff, may_create = retry_dispatch.claim(
                retry_authority,
                "local",
                backend_identity,
                {"base_branch": implementation_branch},
            )
        except Exception as exc:
            return [f"Deferred local implementation for issue #{issue_number}: retry dispatch authority is unavailable: {exc}"]
        if not may_create:
            if handoff.outcome == "completed" and handoff.diagnostic:
                try:
                    checkpoint = json.loads(handoff.diagnostic)
                    retained_actions = checkpoint.get("actions") if isinstance(checkpoint, dict) else None
                    if isinstance(retained_actions, list) and all(isinstance(action, str) for action in retained_actions):
                        return retained_actions
                except (TypeError, ValueError):
                    pass
            return [f"Deferred local implementation for issue #{issue_number}: retry creation is {handoff.outcome}; no replacement invocation was started"]

    try:
        get_trace_logger().log("Issue Processing", f"Processing issue #{issue_number}", item_type="issue", item_number=issue_number)

        # Ask LLM CLI to analyze the issue and take appropriate actions
        from .local_issue_start_notification import bind_synchronous_issue_start_notification

        managed_arguments: _ManagedIssueArguments = {}
        if managed_contract is not None:
            managed_arguments = {"managed_contract": managed_contract, "implementation_incarnation": implementation_incarnation}
        notification_attempt = retry_authority.request_id if retry_authority is not None else implementation_attempt or "legacy-synchronous"
        with bind_synchronous_issue_start_notification(
            repository=repo_name,
            issue_number=issue_number,
            implementation_attempt=notification_attempt,
            github_client=github_client,
        ):
            action_results = _apply_issue_actions_directly(
                repo_name,
                issue_data,
                config,
                github_client,
                backend_manager=backend_manager,
                implementation_slots=implementation_slots,
                implementation_attempt=implementation_attempt,
                raise_on_failure=raise_on_failure,
                specification_pair=specification_pair,
                **managed_arguments,
            )
        actions.extend(action_results)
        if retry_dispatch is not None and retry_authority is not None:
            retry_dispatch.record_outcome(
                retry_authority.request_id,
                "completed",
                external_id=retry_authority.ownership_reference,
                diagnostic=json.dumps({"actions": actions}, sort_keys=True),
                tracking_complete=True,
            )

    except AutoCoderRetryableBackendError as exc:
        if retry_dispatch is not None and retry_authority is not None:
            retry_dispatch.record_outcome(retry_authority.request_id, "indeterminate", diagnostic=str(exc))
        raise
    except Exception as e:
        if retry_dispatch is not None and retry_authority is not None:
            retry_dispatch.record_outcome(retry_authority.request_id, "indeterminate", diagnostic=str(e))
        logger.error(f"Error taking actions on issue #{issue_number}: {e}")
        if raise_on_failure:
            raise
        actions.append(f"Error processing issue #{issue_number}: {e}")

    return actions


def _release_unsubmitted_publication(repository: str, reservation: WorkflowBindingResult) -> None:
    """Release only the unpublished role of a definitely rejected provider submission."""
    if reservation.binding is None:
        raise RuntimeError("The rejected provider submission has no publication reservation")
    result = WorkflowPrBindingRepository(repository).retire(reservation.binding.binding_id, require_unpublished=True)
    if result.disposition is not WorkflowBindingDisposition.CONFIRMED:
        raise RuntimeError(f"The rejected provider submission could not release its reservation: {result.diagnostic}")


def _process_issue_claude_routine_mode(
    repo_name: str,
    issue_data: Dict[str, Any],
    config: AutomationConfig,
    github_client: GitHubClient,
    backend_name: Optional[str] = None,
    label_context: Optional[LabelManagerContext] = None,
    manual_retry: bool = False,
    retry_authority: Optional[ImplementationRetryRequest] = None,
    acceptance_observer: Optional[Callable[["AdapterOutcome"], None]] = None,
    specification_pair: Optional["ResolvedSpecificationPair"] = None,
    managed_contract: Optional["ManagedImplementationContract"] = None,
    implementation_attempt: Optional[str] = None,
    implementation_incarnation: str = "",
    destination: Optional[IssueDestination] = None,
) -> List[str]:
    """Process an issue using Claude Routine for cloud-based AI routine execution.

    Args:
        repo_name: Repository name (e.g., 'owner/repo')
        issue_data: Issue data dictionary
        config: AutomationConfig instance
        github_client: GitHub client for API operations
        backend_name: Name of the claude-routine backend configuration
        label_context: Optional LabelManagerContext to keep label on success

    Returns:
        List of action strings describing what was done
    """
    actions = []
    issue_number = issue_data["number"]
    issue_title = issue_data.get("title", "Unknown")
    retry_dispatch: Optional[RetryDispatchRepository] = None
    if manual_retry and retry_authority is None:
        return [f"Deferred Claude Routine session for issue #{issue_number}: durable retry authority is required"]

    issue_number = int(issue_data["number"])
    try:
        managed_contract = revalidate_issue_provider(github_client, repo_name, int(issue_number), managed_contract, implementation_attempt, implementation_incarnation, slots=None)
    except Exception as exc:
        return [f"Deferred implementation for issue #{issue_number}: {exc}"]
    specification_pair = managed_contract.adoption.pair
    destination = provider_destination(repo_name, issue_number, specification_pair.implementation.target_branch, issue_data.get("body") or "", destination)
    if destination.explicit:
        # fire_routine accepts a base argument but its HTTP body carries
        # only text. It cannot establish an explicit repository and ref.
        raise CloudDestinationConflict(f"Claude Routine cannot select {repo_name} Target-Branch {destination.branch} with its text-only request. Choose a branch-aware implementation provider.")
    implementation_branch = destination.branch
    try:
        from .claude_routine_client import ClaudeRoutineClient

        routine_client = ClaudeRoutineClient(backend_name=backend_name, repo_name=repo_name)

        publication_head = f"claude/issue-{issue_number}-{implementation_incarnation}"
        action_prompt = implementation_prompt(managed_contract, publication_head=publication_head, remote=True, destination=destination)
        if not new_work_allowed():
            _record_dispatch_stage(issue_number, "issue.dispatch.claude-routine", f"issue#{issue_number} Claude Routine dispatch", Outcome.DEFERRED, {"backend": "claude-routine", "reason": "graceful shutdown is draining"})
            return [f"Deferred Claude Routine session for issue #{issue_number}: graceful shutdown is draining"]

        effective_backend = backend_name or "claude-routine"
        if retry_authority is not None:
            retry_dispatch = RetryDispatchRepository(repo_name)
            retry_authority = _durable_retry_authority(repo_name, issue_number, retry_authority)
            predecessor_binding = _retry_predecessor(retry_authority)
            handoff, may_create = retry_dispatch.claim(
                retry_authority,
                "claude-routine",
                effective_backend,
                {"base_branch": implementation_branch},
                predecessor=(predecessor_binding.provider, predecessor_binding.task_id, predecessor_binding.backend_name) if predecessor_binding is not None else None,
            )
            if not may_create:
                if handoff.outcome in {"accepted", "completed"} and handoff.external_id:
                    disposition = CloudManager(repo_name).promote_retry_binding(
                        issue_number,
                        CloudTaskBinding("claude-routine", handoff.external_id, handoff.backend_name),
                        predecessor_binding,
                        lambda: retry_dispatch.is_latest_accepted(retry_authority.request_id),
                        _recognized_retry_predecessors(retry_dispatch, retry_authority.request_id),
                        retry_authority.predecessor_captured,
                    )
                    if disposition == "historical":
                        retry_dispatch.mark_historical(retry_authority.request_id, "a later accepted retry owns the current pointer")
                        return [f"Retained historical Claude Routine session '{handoff.external_id}' for retry {retry_authority.attempt_id}; a newer accepted retry remains current"]
                    retry_dispatch.mark_prior_accepted_historical(retry_authority.request_id)
                    if (
                        _acknowledge_retry_projection(
                            CloudManager(repo_name),
                            retry_dispatch,
                            retry_authority.request_id,
                            issue_number,
                            CloudTaskBinding("claude-routine", handoff.external_id, handoff.backend_name),
                        )
                        == "historical"
                    ):
                        return [f"Retained historical Claude Routine session '{handoff.external_id}' for retry {retry_authority.attempt_id}; a newer accepted retry remains current"]
                    return [f"Claude Routine session '{handoff.external_id}' already accepted for retry {retry_authority.attempt_id}; skipped duplicate dispatch"]
                return [f"Deferred Claude Routine session for issue #{issue_number}: retry creation is {handoff.outcome}; no replacement work was started"]

        publication = WorkflowPrBindingRepository(repo_name).reserve(
            target_branch=implementation_branch,
            head_repository=repo_name,
            head_ref=publication_head,
            purpose=WorkflowPrPurpose.IMPLEMENTATION,
            members=(issue_number,),
            publication_attempt=f"claude-routine:{managed_contract.adoption.adoption_id}:{implementation_incarnation}:{implementation_attempt}",
            implementation_repository=repo_name,
            specification_repository=specification_pair.specification.canonical_name,
            specification_branch=specification_pair.specification.target_branch,
        )
        if publication.disposition != WorkflowBindingDisposition.RESERVED:
            if retry_dispatch is not None and retry_authority is not None:
                retry_dispatch.record_outcome(retry_authority.request_id, "definitely-not-started", diagnostic=publication.diagnostic)
            return [f"Deferred Claude Routine session for issue #{issue_number}: product publication is {publication.disposition.value}. {publication.diagnostic}"]
        logger.info(f"Starting Claude Routine session for issue #{issue_number}")

        session_title = f"{issue_title} (#{issue_number})"
        try:
            revalidate_issue_provider(github_client, repo_name, issue_number, managed_contract, implementation_attempt, implementation_incarnation)
            session_id, session_url = routine_client.fire_routine(action_prompt, repo_name=repo_name, base_branch=implementation_branch, title=session_title)
        except AutoCoderUsageLimitError:
            _release_unsubmitted_publication(repo_name, publication)
            if retry_dispatch is not None and retry_authority is not None:
                retry_dispatch.record_outcome(retry_authority.request_id, "definitely-not-started", diagnostic="usage limit before routine submission")
            _record_dispatch_stage(issue_number, "issue.dispatch.claude-routine", f"issue#{issue_number} Claude Routine dispatch", Outcome.DEFERRED, {"backend": "claude-routine", "reason": "usage limit"})
            raise
        except Exception as exc:
            if retry_dispatch is not None and retry_authority is not None:
                retry_dispatch.record_outcome(retry_authority.request_id, "indeterminate", diagnostic=str(exc))
            _record_dispatch_stage(issue_number, "issue.dispatch.claude-routine", f"issue#{issue_number} Claude Routine dispatch", Outcome.FAILED, {"backend": "claude-routine"})
            raise
        _record_dispatch_stage(issue_number, "issue.dispatch.claude-routine", f"issue#{issue_number} Claude Routine dispatch", Outcome.ACCEPTED_HANDOFF, {"backend": "claude-routine", "session_id": session_id})
        if retry_dispatch is not None and retry_authority is not None:
            retry_dispatch.record_outcome(
                retry_authority.request_id,
                "accepted",
                external_id=session_id,
                external_url=session_url,
            )

        cloud_manager = CloudManager(repo_name)
        if retry_dispatch is not None and retry_authority is not None:
            disposition = cloud_manager.promote_retry_binding(
                issue_number,
                CloudTaskBinding("claude-routine", session_id, effective_backend),
                _retry_predecessor(retry_authority),
                lambda: retry_dispatch.is_latest_accepted(retry_authority.request_id),
                _recognized_retry_predecessors(retry_dispatch, retry_authority.request_id),
                retry_authority.predecessor_captured,
            )
            if disposition == "historical":
                retry_dispatch.mark_historical(retry_authority.request_id, "a later accepted retry owns the current pointer")
                return [f"Retained historical Claude Routine session '{session_id}' for retry {retry_authority.attempt_id}; a newer accepted retry remains current"]
            success = True
        else:
            success = cloud_manager.add_session(
                issue_number,
                session_id,
                provider="claude-routine",
                backend_name=effective_backend,
            )

        if acceptance_observer is not None:
            from .issue_dispatch import AdapterOutcome, DispatchOutcome

            acceptance_observer(
                AdapterOutcome(
                    DispatchOutcome.REMOTE_ACCEPTED,
                    session_id,
                    "" if success else "CloudManager binding persistence failed",
                    tracking_complete=success,
                )
            )

        if not success and manual_retry:
            raise RuntimeError(f"New Claude Routine session {session_id} was accepted, but tracking could not be updated")
        if not success and retry_authority is not None:
            return [f"Accepted Claude Routine session '{session_id}' for issue #{issue_number}, but tracking is incomplete"]
        if not success:
            logger.warning(f"Failed to save session ID to cloud.csv for issue #{issue_number}")
            actions.append(f"Warning: Could not save session ID for issue #{issue_number}")
        else:
            logger.info(f"Saved session ID '{session_id}' for issue #{issue_number}")
            if retry_dispatch is not None and retry_authority is not None:
                retry_dispatch.mark_prior_accepted_historical(retry_authority.request_id)
                if (
                    _acknowledge_retry_projection(
                        cloud_manager,
                        retry_dispatch,
                        retry_authority.request_id,
                        issue_number,
                        CloudTaskBinding("claude-routine", session_id, effective_backend),
                    )
                    == "historical"
                ):
                    return [f"Retained historical Claude Routine session '{session_id}' for retry {retry_authority.attempt_id}; a newer accepted retry remains current"]

        try:
            comment_body = f"I started a Claude Routine session to work on this issue. Session ID: {session_id}"
            if session_url:
                comment_body += f"\n\n{session_url}"
            github_client.add_comment_to_issue(repo_name, issue_number, comment_body)
            actions.append(f"Commented on issue #{issue_number} with Claude Routine session ID")
            logger.info(f"Added comment with session ID to issue #{issue_number}")

        except Exception as e:
            logger.warning(f"Failed to add comment to issue #{issue_number}: {e}")
            actions.append(f"Warning: Could not comment on issue #{issue_number}")

        actions.append(f"Started Claude Routine session '{session_id}' for issue #{issue_number}")
        logger.info(f"Claude Routine session started successfully for issue #{issue_number}")

        get_trace_logger().log(
            "Claude Routine Session",
            f"Started Claude Routine session for issue #{issue_number}",
            item_type="issue",
            item_number=issue_number,
            details={"session_id": session_id, "session_url": session_url},
        )

        if label_context:
            label_context.keep_label()
            logger.info(f"Keeping @auto-coder label for issue #{issue_number} (Claude Routine session started)")

    except AutoCoderUsageLimitError:
        raise
    except Exception as e:
        if manual_retry or retry_authority is not None:
            raise
        logger.error(f"Error processing issue #{issue_number} in Claude Routine mode: {e}")
        actions.append(f"Error processing issue #{issue_number} in Claude Routine mode: {e}")

    return actions


def _process_issue_codex_cloud_mode(
    repo_name: str,
    issue_data: Dict[str, Any],
    config: AutomationConfig,
    github_client: GitHubClient,
    backend_name: str,
    label_context: Optional[LabelManagerContext] = None,
    manual_retry: bool = False,
    retry_authority: Optional[ImplementationRetryRequest] = None,
    implementation_slots: Optional[ImplementationSlotRepository] = None,
    specification_pair: Optional["ResolvedSpecificationPair"] = None,
    managed_contract: Optional["ManagedImplementationContract"] = None,
    implementation_attempt: Optional[str] = None,
    implementation_incarnation: str = "",
    destination: Optional[IssueDestination] = None,
    *,
    ordinary_dispatch: bool = False,
) -> List[str]:
    """Submit an issue to Codex Cloud and persist its task identifier.

    Only the ordinary adapter consumes typed accounting and publication
    refusals. Direct callers also carry managed attempt identities, but
    expect deferred actions when another caller wins admission.

    Dispatch is guarded by a durable `CloudRun` record keyed by
    (issue_number, attempt): if a Codex Cloud run already exists for the
    issue's current attempt, `CodexCloudClient.start_task()` is not called
    again. This protection is independent of the `@auto-coder` label, so it
    remains effective across a process restart or when the label is absent,
    stale, or temporarily inconsistent (see issue #1606).
    """
    from .cloud_manager import CloudTaskBinding
    from .cloud_run import CloudRun, CloudRunRepository
    from .codex_cloud_client import CodexCloudClient, CodexSubmissionOutcome
    from .issue_provider_deferral import IssueProviderNotStarted, IssueProviderReadDeferral, retryable_read_deferral

    issue_number = issue_data["number"]

    def unsent_read(exc: Exception, phase: str) -> Optional[IssueProviderReadDeferral]:
        deferred = retryable_read_deferral(exc)
        if deferred is None or manual_retry or retry_authority is not None or managed_contract is None or not implementation_attempt or not implementation_incarnation:
            return None
        return IssueProviderReadDeferral(repo_name, int(issue_number), managed_contract.adoption.adoption_id, implementation_attempt, implementation_incarnation, phase, deferred.reason, deferred.retry_at)

    try:
        managed_contract = revalidate_issue_provider(github_client, repo_name, int(issue_number), managed_contract, implementation_attempt, implementation_incarnation, slots=implementation_slots)
    except Exception as exc:
        evidence = unsent_read(exc, "provider-entry")
        if evidence is not None:
            raise IssueProviderNotStarted(evidence) from exc
        return [f"Deferred implementation for issue #{issue_number}: {exc}"]
    specification_pair = managed_contract.adoption.pair
    issue_title = issue_data.get("title", "Unknown")
    destination = provider_destination(repo_name, issue_number, specification_pair.implementation.target_branch, issue_data.get("body") or "", destination)
    implementation_branch = destination.branch
    specification_repository = specification_pair.specification.canonical_name if specification_pair is not None else str(issue_data.get("specification_repository", ""))
    specification_branch = specification_pair.specification.target_branch if specification_pair is not None else str(issue_data.get("specification_branch", ""))
    pair_error = ""
    if not specification_repository or not specification_branch:
        pair_error = "resolved specification repository pair is required before submission"
    elif specification_repository == repo_name:
        pair_error = "specification repository must be distinct"
    if manual_retry and retry_authority is None:
        return [f"Deferred Codex Cloud task for issue #{issue_number}: durable retry authority is required"]

    attempt = get_current_attempt(repo_name, issue_number)
    cloud_run_repo = CloudRunRepository(repo_name)
    cloud_manager = CloudManager(repo_name)
    retry_dispatch: Optional[RetryDispatchRepository] = None
    retry_handoff = None
    if retry_authority is not None:
        retry_dispatch = RetryDispatchRepository(repo_name)
        try:
            retry_authority = _durable_retry_authority(repo_name, issue_number, retry_authority)
            attributed_predecessor = _retry_predecessor(retry_authority)
            predecessor = (attributed_predecessor.provider, attributed_predecessor.task_id, attributed_predecessor.backend_name) if attributed_predecessor is not None else None
            route = {"base_branch": implementation_branch}
            if destination.explicit:
                route["explicit_destination"] = "true"
            retry_handoff, may_create = retry_dispatch.claim(
                retry_authority,
                "codex-cloud",
                backend_name,
                route,
                predecessor=predecessor,
                allow_create=not pair_error,
            )
            retry_handoff = retry_dispatch.allocate_numeric_attempt(
                retry_authority.request_id,
                [attempt] + [run.attempt for run in cloud_run_repo.list_for_issue(issue_number)],
            )
            allocated_attempt = retry_handoff.numeric_attempt
            assert allocated_attempt is not None
            attempt = allocated_attempt
            if may_create:
                retry_handoff = retry_dispatch.bind_route_config(
                    retry_authority.request_id,
                    {
                        **route,
                        "adoption_id": managed_contract.adoption.adoption_id,
                        "implementation_attempt": implementation_attempt or "",
                        "implementation_incarnation": implementation_incarnation,
                        "publication_attempt": f"codex-cloud:{issue_number}:{attempt}:{retry_authority.request_id}:{implementation_incarnation}",
                        "publication_head_repository": repo_name,
                        "publication_head_ref": f"issue-{issue_number}-attempt-{attempt}-codex-cloud",
                        "specification_repository": specification_repository,
                        "specification_branch": specification_branch,
                    },
                )
        except RetryDispatchCreationBlocked:
            return [f"Deferred Codex Cloud task for issue #{issue_number}: {pair_error}"]
        except Exception as exc:
            return [f"Deferred Codex Cloud task for issue #{issue_number}: retry dispatch authority is unavailable: {exc}"]

        if not may_create:
            retained_run = cloud_run_repo.get(issue_number, attempt)
            require_cloud_evidence(repo_name, issue_number, destination, run=retained_run, handoff=retry_handoff)
            if retry_handoff.outcome == "claimed":
                if retained_run is not None and retained_run.provider == "codex-cloud" and retained_run.backend_name == retry_handoff.backend_name and retained_run.task_id and retained_run.submission_outcome == "accepted":
                    retry_handoff = retry_dispatch.record_outcome(
                        retry_authority.request_id,
                        "accepted",
                        external_id=retained_run.task_id,
                        external_url=canonical_codex_cloud_task_url(retained_run.task_id),
                        environment_id=retained_run.environment_id,
                    )
            if retry_handoff.outcome in {"accepted", "completed"} and retry_handoff.external_id:
                retained_config = retry_handoff.launch_config
                if (retained_config.get("adoption_id"), retained_config.get("implementation_attempt"), retained_config.get("implementation_incarnation")) != (managed_contract.adoption.adoption_id, implementation_attempt, implementation_incarnation):
                    return [f"Deferred Codex Cloud task for issue #{issue_number}: retry receipt lacks this execution's adopted specification"]
                recovered = CloudRun(
                    repo_name=repo_name,
                    issue_number=issue_number,
                    attempt=attempt,
                    provider="codex-cloud",
                    task_id=retry_handoff.external_id,
                    backend_name=retry_handoff.backend_name,
                    environment_id=retry_handoff.environment_id or "",
                    base_branch=str(retained_config.get("base_branch", "")),
                    explicit_destination=destination.explicit,
                    submission_outcome="accepted",
                    task_url=canonical_codex_cloud_task_url(retry_handoff.external_id) or retry_handoff.external_url or "",
                    adoption_id=managed_contract.adoption.adoption_id,
                    implementation_attempt=implementation_attempt or "",
                    implementation_incarnation=implementation_incarnation,
                    launch_identity=retry_authority.request_id,
                    publication_attempt=str(retained_config.get("publication_attempt", "")),
                    publication_head_repository=str(retained_config.get("publication_head_repository", "")),
                    publication_head_ref=str(retained_config.get("publication_head_ref", "")),
                    specification_repository=str(retained_config.get("specification_repository", "")),
                    specification_branch=str(retained_config.get("specification_branch", "")),
                )
                require_cloud_evidence(repo_name, issue_number, destination, run=recovered, handoff=retry_handoff)
                try:
                    cloud_run_repo.repair_accepted(recovered)
                    binding = CloudTaskBinding("codex-cloud", retry_handoff.external_id, retry_handoff.backend_name)
                    predecessor_binding = _retry_predecessor(retry_authority)
                    disposition = cloud_manager.promote_retry_binding(
                        issue_number,
                        binding,
                        predecessor_binding,
                        lambda: retry_dispatch.is_latest_accepted(retry_authority.request_id),
                        _recognized_retry_predecessors(retry_dispatch, retry_authority.request_id),
                        retry_authority.predecessor_captured,
                    )
                    if disposition == "historical":
                        retry_dispatch.mark_historical(retry_authority.request_id, "a later accepted retry owns the current pointer")
                        return [f"Retained historical Codex Cloud task '{retry_handoff.external_id}' for retry {retry_authority.attempt_id}; a newer accepted retry remains current"]
                    retry_dispatch.mark_prior_accepted_historical(retry_authority.request_id)
                    if (
                        _acknowledge_retry_projection(
                            cloud_manager,
                            retry_dispatch,
                            retry_authority.request_id,
                            issue_number,
                            binding,
                        )
                        == "historical"
                    ):
                        return [f"Retained historical Codex Cloud task '{retry_handoff.external_id}' for retry {retry_authority.attempt_id}; a newer accepted retry remains current"]
                except Exception as exc:
                    retry_dispatch.mark_tracking_incomplete(retry_authority.request_id, str(exc))
                    return [f"Accepted Codex Cloud task '{retry_handoff.external_id}' for issue #{issue_number}, but tracking is incomplete: {exc}"]
                return [f"Codex Cloud task '{retry_handoff.external_id}' already accepted for retry {retry_authority.attempt_id}; skipped duplicate dispatch"]
            return [f"Deferred Codex Cloud task for issue #{issue_number}: retry creation is {retry_handoff.outcome}; no replacement work was started"]

        try:
            recorded_attempt = increment_attempt(repo_name, issue_number, attempt_number=attempt)
            if recorded_attempt != attempt:
                raise ValueError(f"comment helper returned {recorded_attempt!r} instead of allocated attempt {attempt}")
        except Exception as exc:
            # The journal owns this number; the comment is only a progress
            # projection. Its failure cannot grant or revoke dispatch authority.
            logger.warning(f"Codex Cloud retry {retry_authority.request_id} for {repo_name}#{issue_number}: attempt comment display is unconfirmed: {exc}; continuing with durable attempt {attempt}")
    elif manual_retry:
        # Preserve all earlier runs; a human request authorizes a new attempt.
        runs = cloud_run_repo.list_for_issue(issue_number)
        previous_attempt = max([attempt] + [run.attempt for run in runs])
        attempt = increment_attempt(repo_name, issue_number, attempt_number=previous_attempt + 1)
        if attempt <= previous_attempt:
            raise RuntimeError("Could not record the manual retry attempt")
    try:
        existing_run = cloud_run_repo.get(issue_number, attempt)
        candidate_binding = cloud_manager.read_bindings_strict().get(str(issue_number))
        csv_binding = candidate_binding if isinstance(candidate_binding, CloudTaskBinding) else None
    except Exception as exc:
        return [f"Deferred Codex Cloud task for issue #{issue_number}: required ownership state is unreadable: {exc}"]

    if existing_run is not None:
        require_cloud_evidence(repo_name, issue_number, destination, run=existing_run, handoff=retry_handoff)
        if (existing_run.adoption_id, existing_run.implementation_attempt, existing_run.implementation_incarnation) != (managed_contract.adoption.adoption_id, implementation_attempt, implementation_incarnation):
            return [f"Deferred Codex Cloud task for issue #{issue_number}: historical run lacks this execution's adopted specification"]
        if existing_run.provider != "codex-cloud":
            return [f"Deferred Codex Cloud task for issue #{issue_number}: contradictory provider ownership"]
        if not existing_run.task_id:
            return [f"Deferred Codex Cloud task for issue #{issue_number}: submission is {existing_run.submission_outcome}; provider task identity is unresolved and requires operator attention"]
        expected = CloudTaskBinding("codex-cloud", existing_run.task_id, existing_run.backend_name)
        try:
            if csv_binding is not None and csv_binding != expected:
                raise ValueError("cloud.csv names a different task, provider, or backend")
            if not cloud_manager.ensure_binding(issue_number, expected):
                raise OSError("cloud.csv write failed")
        except Exception as exc:
            return [f"Accepted Codex Cloud task '{existing_run.task_id}' for issue #{issue_number}, but tracking is incomplete: {exc}"]
        if label_context:
            label_context.keep_label()
        _record_dispatch_stage(issue_number, "issue.dispatch.codex-cloud", f"issue#{issue_number} Codex Cloud dispatch", Outcome.SKIPPED, {"backend": "codex-cloud", "task_id": existing_run.task_id, "reason": "duplicate dispatch"})
        return [f"Codex Cloud task '{existing_run.task_id}' already running for issue #{issue_number} attempt {attempt}; skipped duplicate dispatch"]
    if csv_binding is not None and not manual_retry and retry_authority is None:
        return [f"Deferred Codex Cloud task for issue #{issue_number}: legacy cloud.csv ownership has no authoritative Issue attempt; operator attention required"]

    # Receipt/run recovery above consumes retained authority without starting work.
    # Only a new submission needs the currently supplied resolved pair.
    if pair_error:
        return [f"Deferred Codex Cloud task for issue #{issue_number}: {pair_error}"]

    launch_identity = retry_authority.request_id if retry_authority is not None else f"{repo_name}#{issue_number}:attempt:{attempt}"
    publication_head_ref = f"issue-{issue_number}-attempt-{attempt}-codex-cloud"
    if destination.explicit and publication_head_ref == implementation_branch:
        if retry_dispatch is not None and retry_authority is not None:
            retry_dispatch.record_outcome(retry_authority.request_id, "definitely-not-started", diagnostic="Target-Branch collides with the work branch")
        raise CloudDestinationConflict(f"Target-Branch {implementation_branch} must differ from the Codex Cloud work branch")
    prompt = implementation_prompt(managed_contract, publication_head=publication_head_ref, remote=True, destination=destination)

    if not new_work_allowed():
        return [f"Deferred Codex Cloud task for issue #{issue_number}: graceful shutdown is draining"]

    client = CodexCloudClient(backend_name=backend_name, repo_name=repo_name)
    claim = CloudRun(
        repo_name=repo_name,
        issue_number=issue_number,
        attempt=attempt,
        provider="codex-cloud",
        backend_name=backend_name,
        environment_id=client.environment_id if isinstance(client.environment_id, str) else "",
        base_branch=implementation_branch,
        explicit_destination=destination.explicit,
        submission_outcome="indeterminate",
        adoption_id=managed_contract.adoption.adoption_id,
        implementation_attempt=implementation_attempt or "",
        implementation_incarnation=implementation_incarnation,
        launch_identity=launch_identity,
        publication_attempt=f"codex-cloud:{issue_number}:{attempt}:{launch_identity}:{implementation_incarnation}",
        publication_head_repository=repo_name,
        publication_head_ref=publication_head_ref,
        specification_repository=specification_repository,
        specification_branch=specification_branch,
    )
    from .codex_work_fence import production_codex_issue_fence
    from .issue_provider_deferral import IssueAccountingDeferred, IssuePublicationBlocked

    def reserve_publication() -> WorkflowBindingResult:
        publication_role = WorkflowPrBindingRepository(repo_name).reserve(
            target_branch=implementation_branch,
            head_repository=repo_name,
            head_ref=publication_head_ref,
            purpose=WorkflowPrPurpose.IMPLEMENTATION,
            members=(issue_number,),
            publication_attempt=claim.product_publication_attempt,
            implementation_repository=repo_name,
            specification_repository=specification_repository,
            specification_branch=specification_branch,
        )
        blocker = publication_role.binding
        if (
            implementation_incarnation
            and implementation_attempt
            and not manual_retry
            and publication_role.disposition is WorkflowBindingDisposition.CONFLICT
            and blocker is not None
            and blocker.publication_attempt != claim.product_publication_attempt
            and blocker.state in {"reserved", "confirmed"}
            and blocker.purpose == WorkflowPrPurpose.IMPLEMENTATION.value
            and blocker.implementation_repository == repo_name
            and issue_number in blocker.members
        ):
            # The competing role and its delivery evidence belong to another attempt.
            reason = f"Codex Cloud attempt {attempt} not submitted for issue #{issue_number}: implementation role {blocker.binding_id} is {blocker.state} for {blocker.publication_attempt}"
            if retry_dispatch is not None and retry_authority is not None:
                assert retry_handoff is not None
                retry_dispatch.record_outcome(retry_authority.request_id, "definitely-not-started", diagnostic=reason, expected_claim=retry_handoff)
            raise IssuePublicationBlocked(implementation_incarnation, reason)
        return publication_role

    # Retry reconstruction imports claimed handoffs as outstanding work. Reject
    # a competing retry before reconstruction can project that unsent claim.
    fresh = bool(implementation_incarnation and implementation_attempt and not manual_retry and retry_authority is None)
    try:
        publication_role = None if fresh else reserve_publication()
    except IssuePublicationBlocked as exc:
        if ordinary_dispatch:
            raise
        return [str(exc)]
    if publication_role is not None and publication_role.disposition is not WorkflowBindingDisposition.RESERVED:
        return [f"Deferred Codex Cloud task for issue #{issue_number}: workflow PR role is unavailable: {publication_role.diagnostic}"]

    preparing_fence = False
    try:
        if implementation_slots is None:
            implementation_slots = ImplementationSlotRepository(repo_name, config.MAX_CONCURRENT_IMPLEMENTATIONS)
        owner = ImplementationOwner("issue", issue_number)
        if implementation_slots.owner_incarnation(owner) is None and not implementation_slots.reserve(owner):
            raise RuntimeError("implementation capacity is unavailable")
        preparing_fence = True
        fence, work_identity = production_codex_issue_fence(repo_name, issue_number, "submission", claim.product_publication_attempt, implementation_slots)
    except Exception as exc:
        reason = f"Deferred Codex Cloud task for issue #{issue_number}: retirement accounting is unavailable: {exc}"
        if fresh and ordinary_dispatch:
            raise IssueAccountingDeferred(reason) from exc
        if (
            preparing_fence
            and not manual_retry
            and implementation_incarnation
            and retry_authority is not None
            and retry_authority.predecessor_captured
            and not retry_authority.request_id.startswith(("cloud-followup-", "specification-successor-"))
            and retry_dispatch is not None
            and retry_handoff is not None
            and retry_handoff.attempt_id == implementation_attempt
            and retry_handoff.launch_config.get("publication_attempt") == claim.product_publication_attempt
            and publication_role is not None
            and publication_role.newly_reserved
            and publication_role.binding is not None
        ):
            # Only setup failed. No execute callback, CloudRun claim or send
            # was attempted. Never retire a replayed or reconstructed role.
            prepared = publication_role.binding

            def withdraw_unsubmitted() -> None:
                roles = WorkflowPrBindingRepository(repo_name)
                withdrawn = roles.retire(prepared.binding_id, current_reservation=prepared, require_unpublished=True)
                if withdrawn.disposition is not WorkflowBindingDisposition.CONFIRMED or withdrawn.binding is None or withdrawn.binding.state != "withdrawn":
                    raise RuntimeError("Retry publication withdrawal was not confirmed")

            retry_dispatch.record_outcome(retry_authority.request_id, "definitely-not-started", diagnostic=reason, expected_claim=retry_handoff, withdraw_unsubmitted=withdraw_unsubmitted)
            if ordinary_dispatch:
                raise IssuePublicationBlocked(implementation_incarnation, reason, accounting_refused=True) from exc
        return [reason]

    entered_fence = False

    def claim_and_submit():
        nonlocal publication_role, entered_fence
        entered_fence = True
        if fresh:
            # execute holds the owner lock and registered this operation. Preserve
            # the exact role through final revalidation, claim and provider entry.
            try:
                publication_role = reserve_publication()
            except IssuePublicationBlocked:
                fence.record_delivery(work_identity, accepted=False, indeterminate=False, evidence_id=f"publication-blocked:{implementation_incarnation}")
                raise
            if publication_role.disposition is not WorkflowBindingDisposition.RESERVED:
                raise RuntimeError(f"workflow PR role is unavailable: {publication_role.diagnostic}")
        assert publication_role is not None
        try:
            revalidate_issue_provider(github_client, repo_name, issue_number, managed_contract, implementation_attempt, implementation_incarnation, slots=implementation_slots)
        except Exception as exc:
            evidence = unsent_read(exc, "fenced-revalidation")
            if evidence is None:
                raise
            # execute() registered this exact operation and still holds the owner
            # lock. Neither the CloudRun claim nor submission has been entered.
            # Any failed durable cleanup propagates as unknown, never as release.
            fence.record_delivery(work_identity, accepted=False, indeterminate=False, evidence_id=f"github-read:{evidence.phase}:{implementation_incarnation}:{evidence.retry_at}")
            result = WorkflowPrBindingRepository(repo_name).retire(publication_role.binding.binding_id, prepared_binding=publication_role.binding, require_unpublished=True)
            if result.disposition is not WorkflowBindingDisposition.CONFIRMED:
                raise RuntimeError(f"Could not settle exact unpublished role: {result.diagnostic}") from exc
            raise IssueProviderNotStarted(evidence) from exc
        try:
            require_live_destination(github_client, repo_name, issue_number, destination)
            if destination.explicit and retry_dispatch is not None and retry_authority is not None:
                if retry_dispatch.get(retry_authority.request_id) != retry_handoff:
                    raise CloudDestinationConflict("The original Codex Cloud retry route changed before submission")
        except CloudDestinationConflict as exc:
            fence.record_delivery(work_identity, accepted=False, indeterminate=False, evidence_id=f"destination-refused:{implementation_incarnation}")
            _release_unsubmitted_publication(repo_name, publication_role)
            if retry_dispatch is not None and retry_authority is not None and retry_dispatch.get(retry_authority.request_id) == retry_handoff:
                retry_dispatch.record_outcome(retry_authority.request_id, "definitely-not-started", diagnostic=str(exc))
            raise
        retained, acquired = cloud_run_repo.acquire_submission_claim(claim)
        if not acquired:
            raise RuntimeError("a suppressing submission claim already exists")
        submission = client.submit_task(prompt, repo_name=repo_name, base_branch=implementation_branch, title=f"{issue_title} (#{issue_number})")
        return retained, submission

    try:
        claim, submission = fence.execute(work_identity, claim_and_submit)
    except IssuePublicationBlocked as exc:
        if ordinary_dispatch:
            raise
        return [str(exc)]
    except (CloudDestinationConflict, IssueProviderNotStarted):
        raise
    except AutoCoderUsageLimitError:
        if publication_role is None:
            raise
        if retry_dispatch is not None and retry_authority is not None:
            retry_dispatch.record_outcome(retry_authority.request_id, "definitely-not-started", diagnostic="usage limit before submission")
        claim.submission_outcome = "definitely-not-submitted"
        cloud_run_repo.update_claim(claim)
        _release_unsubmitted_publication(repo_name, publication_role)
        cloud_run_repo.release_definitely_not_submitted(issue_number, attempt)
        fence.record_delivery(work_identity, accepted=False, indeterminate=False, evidence_id="usage-limit-before-submission")
        _record_dispatch_stage(issue_number, "issue.dispatch.codex-cloud", f"issue#{issue_number} Codex Cloud dispatch", Outcome.DEFERRED, {"backend": "codex-cloud", "reason": "usage limit"})
        raise
    except Exception as exc:
        if fresh and not entered_fence:
            reason = f"Deferred Codex Cloud task for issue #{issue_number}: accounting fence refused entry: {exc}"
            if ordinary_dispatch:
                raise IssueAccountingDeferred(reason) from exc
            return [reason]
        if isinstance(exc, OSError):
            return [f"Deferred Codex Cloud task for issue #{issue_number}: could not persist submission claim: {exc}"]
        return [f"Deferred Codex Cloud task for issue #{issue_number}: fenced submission failed: {exc}"]
    assert publication_role is not None
    fence.record_delivery(
        work_identity,
        accepted=submission.outcome is CodexSubmissionOutcome.ACCEPTED,
        indeterminate=submission.outcome is CodexSubmissionOutcome.INDETERMINATE,
        evidence_id=f"submission:{submission.outcome.value}",
        task_id=submission.task_id or None,
    )
    claim.submission_outcome = submission.outcome.value
    claim.task_id = submission.task_id
    claim.task_url = submission.task_url
    try:
        cloud_run_repo.update_claim(claim)
    except Exception as exc:
        if submission.outcome is CodexSubmissionOutcome.ACCEPTED and retry_dispatch is not None and retry_authority is not None:
            try:
                retry_dispatch.record_outcome(
                    retry_authority.request_id,
                    "accepted",
                    external_id=submission.task_id,
                    external_url=submission.task_url,
                    environment_id=claim.environment_id,
                    diagnostic=f"CloudRun projection failed: {exc}",
                )
            except Exception as receipt_exc:
                return [f"Accepted Codex Cloud task '{submission.task_id}' for issue #{issue_number}, but its run and retry receipt could not be persisted: {receipt_exc}"]
            return [f"Accepted Codex Cloud task '{submission.task_id}' for issue #{issue_number}, but tracking is incomplete: {exc}"]
        return [f"Deferred Codex Cloud task for issue #{issue_number}: submission outcome could not be persisted and is indeterminate: {exc}"]
    if submission.outcome is CodexSubmissionOutcome.DEFINITELY_NOT_SUBMITTED:
        if retry_dispatch is not None and retry_authority is not None:
            retry_dispatch.record_outcome(retry_authority.request_id, "definitely-not-started", diagnostic=submission.diagnostic)
        _release_unsubmitted_publication(repo_name, publication_role)
        cloud_run_repo.release_definitely_not_submitted(issue_number, attempt)
        _record_dispatch_stage(issue_number, "issue.dispatch.codex-cloud", f"issue#{issue_number} Codex Cloud dispatch", Outcome.FAILED, {"backend": "codex-cloud", "reason": "definitely not submitted"})
        raise CloudSubmissionNotStartedError(f"Codex Cloud task for issue #{issue_number} definitely not submitted: {submission.diagnostic}")
    if submission.outcome is CodexSubmissionOutcome.INDETERMINATE:
        if retry_dispatch is not None and retry_authority is not None:
            retry_dispatch.record_outcome(retry_authority.request_id, "indeterminate", diagnostic=submission.diagnostic)
        _record_dispatch_stage(issue_number, "issue.dispatch.codex-cloud", f"issue#{issue_number} Codex Cloud dispatch", Outcome.UNKNOWN, {"backend": "codex-cloud", "reason": "indeterminate submission"})
        return [f"Deferred Codex Cloud task for issue #{issue_number}: submission is indeterminate and requires operator attention: {submission.diagnostic}"]

    task_id = submission.task_id
    if retry_dispatch is not None and retry_authority is not None:
        try:
            retry_dispatch.record_outcome(
                retry_authority.request_id,
                "accepted",
                external_id=task_id,
                external_url=submission.task_url,
                environment_id=claim.environment_id,
            )
        except Exception as exc:
            return [f"Accepted Codex Cloud task '{task_id}' for issue #{issue_number}, but its retry receipt could not be persisted and is indeterminate: {exc}"]
    try:
        binding = CloudTaskBinding("codex-cloud", task_id, backend_name)
        if retry_dispatch is not None and retry_authority is not None and retry_handoff is not None:
            predecessor_binding = (
                CloudTaskBinding(
                    retry_handoff.predecessor_provider,
                    retry_handoff.predecessor_task_id,
                    retry_handoff.predecessor_backend_name or "",
                )
                if retry_handoff.predecessor_provider and retry_handoff.predecessor_task_id
                else None
            )
            disposition = cloud_manager.promote_retry_binding(
                issue_number,
                binding,
                predecessor_binding,
                lambda: retry_dispatch.is_latest_accepted(retry_authority.request_id),
                _recognized_retry_predecessors(retry_dispatch, retry_authority.request_id),
                retry_authority.predecessor_captured,
            )
            if disposition == "historical":
                retry_dispatch.mark_historical(retry_authority.request_id, "a later accepted retry owns the current pointer")
                return [f"Retained historical Codex Cloud task '{task_id}' for retry {retry_authority.attempt_id}; a newer accepted retry remains current"]
        else:
            saved = cloud_manager.add_session(issue_number, task_id, provider="codex-cloud", backend_name=backend_name) if manual_retry else cloud_manager.ensure_binding(issue_number, binding)
            if not saved:
                raise OSError("cloud.csv write failed")
    except Exception as exc:
        if retry_dispatch is not None and retry_authority is not None:
            retry_dispatch.mark_tracking_incomplete(retry_authority.request_id, str(exc))
        _record_dispatch_stage(issue_number, "issue.dispatch.codex-cloud", f"issue#{issue_number} Codex Cloud dispatch", Outcome.ACCEPTED_HANDOFF, {"backend": "codex-cloud", "task_id": task_id, "tracking_incomplete": True})
        return [f"Accepted Codex Cloud task '{task_id}' for issue #{issue_number}, but tracking is incomplete: {exc}"]

    if retry_dispatch is not None and retry_authority is not None:
        retry_dispatch.mark_prior_accepted_historical(retry_authority.request_id)
        if (
            _acknowledge_retry_projection(
                cloud_manager,
                retry_dispatch,
                retry_authority.request_id,
                issue_number,
                binding,
            )
            == "historical"
        ):
            return [f"Retained historical Codex Cloud task '{task_id}' for retry {retry_authority.attempt_id}; a newer accepted retry remains current"]

    task_url = submission.task_url
    comment = f"I started a Codex Cloud task to work on this issue. Task ID: {task_id}"
    if task_url:
        comment += f"\n\n{task_url}"
    github_client.add_comment_to_issue(repo_name, issue_number, comment)
    if label_context:
        label_context.keep_label()

    get_trace_logger().log(
        "Codex Cloud Task",
        f"Started Codex Cloud task for issue #{issue_number}",
        item_type="issue",
        item_number=issue_number,
        details={"task_id": task_id, "task_url": task_url},
    )
    _record_dispatch_stage(issue_number, "issue.dispatch.codex-cloud", f"issue#{issue_number} Codex Cloud dispatch", Outcome.ACCEPTED_HANDOFF, {"backend": "codex-cloud", "task_id": task_id})
    return [f"Started Codex Cloud task '{task_id}' for issue #{issue_number}"]


def _process_issue_high_score_cloud(
    repo_name: str,
    issue_data: Dict[str, Any],
    config: AutomationConfig,
    github_client: GitHubClient,
    label_context: Optional[LabelManagerContext] = None,
    implementation_slots: Optional[ImplementationSlotRepository] = None,
    manual_retry: bool = False,
    retry_authority: Optional[ImplementationRetryRequest] = None,
    dispatch_observer: Optional[Callable[[IssueDispatchExecution], None]] = None,
    local_job_store: Optional["LocalJobStore"] = None,
    implementation_execution_id: str = "",
) -> List[str]:
    """Process an issue using the backend_with_high_score_cloud configuration with failover support.

    Args:
        repo_name: Repository name (e.g., 'owner/repo')
        issue_data: Issue data dictionary
        config: AutomationConfig instance
        github_client: GitHub client for API operations
        label_context: Optional LabelManagerContext

    Returns:
        List of action strings describing what was done
    """
    from .llm_backend_config import get_llm_config

    if manual_retry and retry_authority is None:
        return [f"Deferred cloud retry for issue #{issue_data['number']}: durable retry authority is required"]

    llm_config = get_llm_config(repo_name=repo_name)
    candidates = llm_config.get_high_score_cloud_candidates()

    if candidates:
        from .quota_selector import rank_high_score_backends_by_quota

        candidates = rank_high_score_backends_by_quota(candidates, llm_config)
        if not candidates:
            raise CloudSubmissionNotStartedError("No configured high-score Cloud backend is eligible to submit work")

    if candidates:
        dispatch = _dispatch_issue_candidates(
            repo_name,
            issue_data,
            config,
            github_client,
            candidates,
            label_context=label_context,
            implementation_slots=implementation_slots,
            local_job_store=local_job_store,
            implementation_execution_id=implementation_execution_id,
            require_supervised=True,
            high_score_pool=True,
            retry_authority=retry_authority,
        )
        if dispatch_observer is not None:
            dispatch_observer(dispatch)
        return dispatch.actions or [dispatch.result.diagnostic]

    from .issue_dispatch import IssueAttemptIdentity, IssueDispatchGuard

    owner, repository = repo_name.split("/", 1)
    issue_number = int(issue_data["number"])
    attempt_id = retry_authority.attempt_id if retry_authority is not None else str(get_current_attempt(repo_name, issue_number))
    retained = IssueDispatchGuard().inspect(IssueAttemptIdentity(owner, repository, issue_number, attempt_id), import_legacy=False)
    admission = _admit_issue_specification_pair(
        repo_name,
        issue_number,
        attempt_id,
        config,
        github_client,
        require_recorded_pair=retry_authority is not None or retained is not None,
    )
    managed_contract = None
    implementation_incarnation = ""
    diagnostic = ""
    if admission.pair is not None:
        reason = synchronous_target_refusal(repo_name, issue_number, issue_data.get("body") or "", admission.pair.implementation.target_branch, replay=retained is not None)
        if reason:
            diagnostic = f"Deferred issue #{issue_number}: {reason}"
    if admission.pair is not None and not diagnostic:
        from .managed_implementation_contract import ManagedImplementationContracts

        try:
            if retry_authority is not None:
                retry_authority = _durable_retry_authority(repo_name, issue_number, retry_authority)
            # Replaying an existing handoff requires its original provider claim.
            if retained is not None:
                implementation_incarnation = retained.claim_incarnation
            elif retry_authority is not None:
                implementation_incarnation = retry_authority.ownership_reference or ""
            elif implementation_slots is not None:
                implementation_incarnation = implementation_slots.current_execution_id(ImplementationOwner("issue", issue_number)) or ""
            managed_contract = ManagedImplementationContracts(github_client).resolve_attempt(repo_name, issue_number, attempt_id, incarnation=implementation_incarnation, expected_pair=admission.pair, slots=implementation_slots)
        except ValueError as exc:
            diagnostic = f"Deferred issue #{issue_number}: {exc}"
    if admission.pair is None or diagnostic:
        diagnostic = diagnostic or f"Deferred issue #{issue_number}: {admission.diagnostic}"
        if dispatch_observer is not None:
            from .issue_dispatch import DispatchOutcome, DispatchResult

            dispatch_observer(
                IssueDispatchExecution(
                    DispatchResult(
                        IssueAttemptIdentity(owner, repository, issue_number, attempt_id),
                        DispatchOutcome.DEFERRED,
                        diagnostic=diagnostic,
                        tracking_complete=True,
                    ),
                    [diagnostic],
                )
            )
        return [diagnostic]
    if retained is not None:
        dispatch = IssueDispatchExecution(retained, [retained.diagnostic])
        if dispatch_observer is not None:
            dispatch_observer(dispatch)
        return dispatch.actions

    if os.environ.get("AUTO_CODER_DEVELOPMENT_CONTROLLER") == "1":
        raise CloudSubmissionNotStartedError("Development controller requires an eligible OpenSandbox backend")

    from .cli_helpers import create_high_score_backend_manager, create_high_score_cloud_backend_manager

    backend_manager = create_high_score_cloud_backend_manager() or create_high_score_backend_manager()
    if backend_manager is None:
        if not any(llm_config.is_synchronous_backend(name) for group in llm_config.get_ordinary_priority_groups() for name in group):
            raise CloudSubmissionNotStartedError("No synchronous ordinary backend is configured for difficult Issue fallback")
        logger.warning("backend_with_high_score_cloud is not configured; using the default backend")

    return _take_issue_actions(
        repo_name,
        issue_data,
        config,
        github_client,
        backend_manager=backend_manager,
        implementation_slots=implementation_slots,
        specification_pair=admission.pair,
        managed_contract=managed_contract,
        implementation_attempt=attempt_id if managed_contract is not None else None,
        implementation_incarnation=implementation_incarnation,
        retry_authority=retry_authority,
    )


def operator_issue_candidates(repo_name: str, issue_number: int, *, difficult: bool) -> List[str]:
    """Use only configured capacity. A difficult retry needs a scoped worker."""
    from .llm_backend_config import OPENSANDBOX_PROVIDER, get_llm_config
    from .quota_selector import rank_high_score_backends_by_quota

    config = get_llm_config(repo_name=repo_name)
    assignment = config.get_backend_with_high_score_cloud() if difficult else None
    if difficult and config.backend_with_high_score_cloud_order:
        groups = [[name] for name in config.backend_with_high_score_cloud_order]
    elif assignment:
        groups = [[assignment.name]]
    else:
        groups = config.get_ordinary_priority_groups()
    ranked = rank_high_score_backends_by_quota(groups, config)
    private = []
    has_hosted = False
    for name in ranked:
        provider = config.resolve_backend_type(name)
        backend = config.get_backend_config(name)
        if not backend or not backend.enabled:
            continue
        if provider == "codex-exec-cloud":
            has_hosted = True
            # Refuse locally before offering any job. Once offered, even a
            # missing thread receipt cannot prove it is safe to switch.
            if backend.supports_cloud_exec_options() and backend.environment_repository == repo_name and isinstance(backend.environment_id, str) and backend.environment_id and backend.environment_id.strip() == backend.environment_id:
                private.append(name)
        elif not difficult and provider in OrdinaryIssueAdapterComposition.LOCAL_JOB_PROVIDERS:
            private.append(name)
    if difficult:
        return private[:1]
    if has_hosted:
        # An isolated candidate can decline scope before any transfer.
        # Preserve the first otherwise eligible supervised choice.
        for index, name in enumerate(private):
            if config.resolve_backend_type(name) != OPENSANDBOX_PROVIDER:
                return private[: index + 1]
        return private

    # Legacy remote senders require the exclusive role before invocation.
    role = WorkflowPrBindingRepository(repo_name).get_active(issue_number, WorkflowPrPurpose.IMPLEMENTATION, implementation_repository=repo_name)
    if role.disposition == WorkflowBindingDisposition.NOT_FOUND:
        return ranked
    if not private and role.disposition in {WorkflowBindingDisposition.RESERVED, WorkflowBindingDisposition.CONFIRMED}:
        # A competing role must reach the legacy retry claim and its exact
        # pre-accounting settlement. Never substitute a different sender.
        return [name for name in ranked if config.resolve_backend_type(name) == "codex-cloud"][:1]
    return private


def _ordinary_issue_candidates(repo_name: str, cloud_mode: bool = False) -> List[str]:
    """Return the repository-scoped unified ordinary selector in ranked order.

    ``cloud_mode`` remains an ignored call-site compatibility argument while
    callers migrate; backend type never chooses or augments the candidate pool.
    """
    from .llm_backend_config import get_llm_config
    from .quota_selector import rank_high_score_backends_by_quota

    llm_config = get_llm_config(repo_name=repo_name)
    return rank_high_score_backends_by_quota(llm_config.get_ordinary_priority_groups(), llm_config)


def _admit_issue_specification_pair(
    repo_name: str,
    issue_number: int,
    attempt_id: str,
    config: AutomationConfig,
    github_client: GitHubClient,
    *,
    require_recorded_pair: bool,
) -> PairResolution:
    """Resolve or recover the pair before any Issue implementation boundary."""
    return SpecificationRepositoryAdmission(github_client).admit(
        implementation_repository=repo_name,
        implementation_branch=config.MAIN_BRANCH,
        issue_number=issue_number,
        attempt_id=attempt_id,
        specification_repository=config.SPECIFICATION_REPOSITORY,
        specification_branch=config.SPECIFICATION_TARGET_BRANCH,
        configuration_conflict=config.SPECIFICATION_REPOSITORY_CONFLICT,
        configured_ownership=config.SPECIFICATION_REPOSITORY_ASSIGNMENTS,
        require_recorded_pair=require_recorded_pair,
    )


def _dispatch_issue_candidates(
    repo_name: str,
    issue_data: Dict[str, Any],
    config: AutomationConfig,
    github_client: GitHubClient,
    candidate_names: List[str],
    *,
    label_context: Optional[LabelManagerContext] = None,
    implementation_slots: Optional[ImplementationSlotRepository] = None,
    retry_authority: Optional[ImplementationRetryRequest] = None,
    local_job_store: Optional["LocalJobStore"] = None,
    implementation_execution_id: str = "",
    require_supervised: bool = False,
    difficult_operator_retry: bool = False,
    high_score_pool: bool = False,
) -> IssueDispatchExecution:
    """Dispatch one ranked ordinary sequence through the adapter composition."""
    from .issue_dispatch import DispatchOutcome, DispatchResult, IssueAttemptIdentity, IssueDispatchGuard

    owner, repository = repo_name.split("/", 1)
    issue_number = int(issue_data["number"])
    attempt = get_current_attempt(repo_name, issue_number)
    authorize_new_attempt = False
    if retry_authority is not None:
        try:
            retained_retry = _durable_retry_authority(repo_name, issue_number, retry_authority)
            if require_supervised and retained_retry != retry_authority:
                raise ValueError("Supplied retry differs from the durable request")
            retry_authority = retained_retry
        except ValueError as exc:
            diagnostic = f"Deferred retry dispatch for issue #{issue_number}: {exc}"
            return IssueDispatchExecution(
                DispatchResult(
                    IssueAttemptIdentity(owner, repository, issue_number, str(attempt)),
                    DispatchOutcome.DEFERRED,
                    diagnostic=diagnostic,
                    tracking_complete=True,
                ),
                [diagnostic],
            )
        identity = IssueAttemptIdentity(owner, repository, issue_number, retry_authority.attempt_id)
        authorize_new_attempt = True
    else:
        identity = IssueAttemptIdentity(owner, repository, issue_number, str(attempt))

    # Pair admission precedes candidate reservation, so it must independently
    # recognize an already-owned identity. Otherwise a reevaluation whose pair
    # was lost could bind current configuration before duplicate dispatch is
    # suppressed by the later provider guard.
    dispatch_guard = IssueDispatchGuard()
    active_dispatch = dispatch_guard.inspect(identity, import_legacy=False)

    # This is the managed new-work admission boundary. Every ordinary Issue
    # implementation must have a durable repository pair before any provider
    # can consume its contract; an Issue-body shape is not a compatibility
    # switch for bypassing that requirement. Independently admitted PRs do not
    # enter this Issue-only path.
    admission = _admit_issue_specification_pair(
        repo_name,
        issue_number,
        identity.implementation_attempt_id,
        config,
        github_client,
        require_recorded_pair=retry_authority is not None or active_dispatch is not None,
    )
    if admission.pair is None:
        diagnostic = f"Deferred issue #{issue_number}: {admission.diagnostic}"
        return IssueDispatchExecution(
            DispatchResult(identity, DispatchOutcome.DEFERRED, diagnostic=diagnostic, tracking_complete=True),
            [diagnostic],
        )
    specification_pair = admission.pair

    return OrdinaryIssueAdapterComposition(dispatch_guard).dispatch(
        OrdinaryIssueAdapterInput(
            repo_name=repo_name,
            issue_data=issue_data,
            config=config,
            github_client=github_client,
            candidate_names=candidate_names,
            identity=identity,
            numeric_attempt=attempt,
            effects=OrdinaryIssueAdapterEffects(
                process_codex_cloud=_process_issue_codex_cloud_mode,
                process_claude_routine=_process_issue_claude_routine_mode,
                take_local_actions=_take_issue_actions,
                record_dispatch_stage=_record_dispatch_stage,
            ),
            authorize_new_attempt=authorize_new_attempt,
            label_context=label_context,
            implementation_slots=implementation_slots,
            retry_authority=retry_authority,
            local_job_store=local_job_store,
            implementation_execution_id=implementation_execution_id,
            require_supervised=require_supervised,
            difficult_operator_retry=difficult_operator_retry,
            high_score_pool=high_score_pool,
            specification_pair=specification_pair,
        )
    )


def _process_issue_cloud_backend(
    repo_name: str,
    issue_data: Dict[str, Any],
    config: AutomationConfig,
    github_client: GitHubClient,
    label_context: Optional[LabelManagerContext] = None,
    implementation_slots: Optional[ImplementationSlotRepository] = None,
    manual_retry: bool = False,
    retry_authority: Optional[ImplementationRetryRequest] = None,
) -> List[str]:
    """Dispatch through the unified ordinary selector.

    The historical function name remains only as an internal call-site bridge;
    it has no retired ``backend_cloud`` parsing or fallback semantics.
    """

    if manual_retry and retry_authority is None:
        return [f"Deferred cloud retry for issue #{issue_data['number']}: durable retry authority is required"]

    execution = _dispatch_issue_candidates(
        repo_name,
        issue_data,
        config,
        github_client,
        _ordinary_issue_candidates(repo_name),
        label_context=label_context,
        implementation_slots=implementation_slots,
        retry_authority=retry_authority,
    )
    return execution.actions


def _is_local_issue_publication(job: "LocalJobRecord") -> bool:
    """Require positive local evidence. Backend aliases can change before recovery."""
    from .issue_dispatch import IssueAttemptIdentity, IssueDispatchGuard

    owner, repo = job.repository.split("/", 1)
    identity = IssueAttemptIdentity(owner, repo, job.target_number, job.upstream_attempt)
    dispatch = IssueDispatchGuard().inspect_local_job_authority(identity)
    if dispatch is None or dispatch.admitted or dispatch.identity != identity:
        return False
    if (dispatch.claim_incarnation, dispatch.backend_name) != (job.upstream_incarnation, job.backend_name) or dispatch.provider_reference not in {"", job.job_id}:
        return False
    # Hosted execution shares the local job queue, including same-thread follow-ups.
    provider = dispatch.provider.casefold()
    return not job.cloud_predecessor and not job.cloud_hosted_check and provider in OrdinaryIssueAdapterComposition.LOCAL_JOB_PROVIDERS and provider != "codex-exec-cloud"


def _create_failure_diagnostic(attempt: RequestCapture | None) -> str:
    """Project only the create attempt's public facts into the indeterminate receipt."""
    if attempt is None or attempt.outcome is None:
        return ""
    outcome = attempt.outcome
    classification = outcome.classification.value
    if outcome.classification is GitHubApiOutcome.SUCCESS:
        # A status line alone cannot establish a usable creation response.
        classification = "redirect" if outcome.status is not None and 300 <= outcome.status < 400 else "response_processing_failure"
    return json.dumps(
        {
            "attempt_id": outcome.context.attempt_id,
            "status": outcome.status,
            "delivery": outcome.delivery.value,
            "classification": classification,
            "github_request_id": outcome.metadata.github_request_id,
        }
    )


def publish_issue_job_pr(record: "LocalJobRecord", summary: str, github: GitHubClient, config: AutomationConfig, store: "LocalJobStore", *, retry_guard: Optional[Callable[[], bool]] = None) -> Union[str, PrCreationEvidence]:
    """Publish through the controller using the job's original adoption and role."""
    from .issue_job_finalizer import IssueJobFinalizer
    from .managed_implementation_handoff import current_job_contract

    repo_name = record.repository
    contract = current_job_contract(github, record)
    issue = github.get_issue_strict(repo_name, record.target_number) if retry_guard else github.get_issue(repo_name, record.target_number)
    if retry_guard and (not isinstance(issue, Mapping) or issue.get("number") != record.target_number or "pull_request" in issue):
        raise PrCreationDefinitelyUnsent("Cannot verify retained Issue")
    if not isinstance(issue, dict):
        issue = {"number": record.target_number, "title": getattr(issue, "title", "Unknown"), "body": getattr(issue, "body", "") or "", "labels": getattr(issue, "labels", []) or []}
    return _create_pr_for_issue(
        repo_name,
        issue,
        record.work_branch,
        record.implementation_target_branch,
        summary,
        github,
        config,
        None,
        return_publication_evidence=True,
        publication_attempt=record.job_id,
        publication_ledger=IssueJobFinalizer.publication_ledger(repo_name, store),
        publication_job=record,
        retry_guard=retry_guard,
        managed_contract=contract,
        implementation_attempt=record.upstream_attempt,
        implementation_incarnation=record.upstream_incarnation,
    )


def _create_pr_for_issue(
    repo_name: str,
    issue_data: Dict[str, Any],
    work_branch: str,
    base_branch: str,
    llm_response: str,
    github_client: GitHubClient,
    config: AutomationConfig,
    implementation_slots: Optional[ImplementationSlotRepository] = None,
    return_publication_evidence: bool = False,
    publication_attempt: str = "",
    managed_contract: Optional["ManagedImplementationContract"] = None,
    implementation_attempt: Optional[str] = None,
    implementation_incarnation: str = "",
    publication_ledger: Optional[WorkflowPrBindingRepository] = None,
    publication_job: Optional["LocalJobRecord"] = None,
    retry_guard: Optional[Callable[[], bool]] = None,
) -> Union[str, PrCreationEvidence]:
    """
    Create a pull request for the issue.

    Args:
        repo_name: Repository name (e.g., 'owner/repo')
        issue_data: Issue data dictionary
        work_branch: Work branch name
        base_branch: Base branch name (e.g., 'main')
        llm_response: LLM response containing changes summary
        github_client: GitHub client for API operations
        message_backend_manager: Backend manager for PR message generation

    Returns:
        Action message describing the PR creation result
    """
    issue_number = issue_data.get("number", "unknown")
    issue_title = issue_data.get("title", "Unknown")
    create_request_entered = False
    create_attempt = None

    def publication_authority():
        contract = revalidate_issue_provider(github_client, repo_name, issue_number, managed_contract, implementation_attempt, implementation_incarnation, slots=implementation_slots, publication=True)
        adopted = contract.adoption
        role = (publication_ledger or WorkflowPrBindingRepository(repo_name)).get_active(issue_number, WorkflowPrPurpose.IMPLEMENTATION, implementation_repository=repo_name).binding
        expected = (base_branch, repo_name, work_branch, (issue_number,), publication_attempt or implementation_attempt, adopted.specification_repository, adopted.pair.specification.target_branch)
        if bound_implementation_branch(adopted.pair.implementation, int(issue_number)) != base_branch or role is None or (role.target_branch, role.head_repository, role.head_ref, role.members, role.publication_attempt, role.specification_repository, role.specification_branch) != expected:
            raise ValueError("The product PR lacks the exact reserved publication role for this work and branch")
        return contract

    try:
        managed_contract = publication_authority()
    except Exception as exc:
        if return_publication_evidence:
            raise PrCreationDefinitelyUnsent(f"Adopted implementation contract unavailable: {exc}") from exc
        return f"Deferred implementation PR for issue #{issue_number}: {exc}"
    try:
        pr_title: Optional[str] = None
        pr_body: Optional[str] = None

        if retry_guard is None:
            try:
                commit_log = get_commit_log(cwd=publication_job.workspace_path, base_branch=base_branch) if publication_job else get_commit_log(base_branch=base_branch)
                pr_message_prompt = render_prompt(
                    "pr.pr_message",
                    issue_number=issue_number,
                    issue_title=issue_title,
                    issue_body=managed_contract.render(),
                    changes_summary=(llm_response or "")[:500],
                    commit_log=commit_log or "(No commit history)",
                )
                pr_message_response = run_llm_noedit_prompt(pr_message_prompt)
                if pr_message_response and pr_message_response.strip():
                    pr_message_json = parse_llm_output_as_json(pr_message_response)
                    if isinstance(pr_message_json, dict):
                        parsed_title = str(pr_message_json.get("title", "")).strip()
                        parsed_body = str(pr_message_json.get("body", "")).strip()
                        pr_title = parsed_title or None
                        pr_body = parsed_body or None
            except Exception as e:
                logger.warning(f"Failed to generate PR message using message backend: {e}")

        if not pr_title:
            pr_title = f"Fix issue #{issue_number}: {issue_title}"

        if not pr_body:
            pr_body_parts: List[str] = [f"This PR addresses issue #{issue_number}."]
            llm_summary = (llm_response or "").strip()[:1000]
            if llm_summary:
                # Keep terminal prose literal to GitHub and the raw reference scanners.
                pr_body_parts.append(f"<pre>{escape(llm_summary, quote=False).translate(_LITERAL_REFERENCE_PUNCTUATION)}</pre>")
            pr_body = "\n\n".join(pr_body_parts)

        local_marker = "<!-- auto-coder:local-llm -->"
        local = publication_job is None or _is_local_issue_publication(publication_job)
        if not local:
            # Remove only recognized origin comments before normalizing closing directives.
            pr_body = pr_body.replace(local_marker, "").replace("<!-- auto-coder:local -->", "")

        # Generated prose is not closure authority. Render every generated
        # closing directive as a non-closing reference, then add the sole
        # implementation owner at the outgoing publication boundary.
        pr_body = _implementation_pr_body(pr_body, int(issue_number))
        if managed_contract is not None:
            pr_body = f"{pr_body}\n\n{managed_contract.navigation()}"

        if local and local_marker not in pr_body:
            pr_body = f"{local_marker}\n\n{pr_body}"
        if publication_attempt:
            pr_body = f"{publication_attempt_marker(publication_attempt)}\n\n{pr_body}"

        # Validate issue references in PR body
        try:
            validate_issue_references(pr_body, github_client, repo_name)
        except ValueError as e:
            logger.error(f"Validation failed for issue PR: {e}")
            _record_dispatch_stage(issue_number, "issue.pr-publication", f"issue#{issue_number} PR publication", Outcome.BLOCKED, {"reason": str(e)})
            message = f"Validation failed for issue PR: {e}"
            return PrCreationEvidence("definitely_unsent", message) if return_publication_evidence else message

        # Create PR using GhApi
        try:
            owner, repo = repo_name.split("/")

            # Check if PR already exists
            # Publication must distinguish an authoritative absence from an
            # unavailable lookup.  The compatibility lookup intentionally
            # collapses read failures to ``None`` for observational callers,
            # which would incorrectly authorize a create at this boundary.
            if retry_guard is not None:
                # The retry guard checks both branch and commit at the send boundary.
                existing_pr = None
            elif isinstance(github_client, GitHubClient):
                existing_pr = github_client.find_pr_by_head_branch_strict(repo_name, work_branch)
            else:
                existing_pr = github_client.find_pr_by_head_branch(repo_name, work_branch)
            if existing_pr:
                pr_number = existing_pr["number"]
                require_pr_destination(github_client, repo_name, int(issue_number), pr_number, base_branch, head_ref=work_branch, head_repository=repo_name, observed=existing_pr if isinstance(github_client, GitHubClient) else None)
                if not return_publication_evidence and implementation_slots is not None and not implementation_slots.record_implementation_pr(ImplementationOwner("issue", int(issue_number)), int(pr_number)):
                    raise RuntimeError(f"Could not retain ownership for existing PR #{pr_number}")
                pr_url = existing_pr.get("html_url", f"https://github.com/{repo_name}/pull/{pr_number}")
                logger.info(f"PR already exists for issue #{issue_number}: {pr_url}")
                _record_dispatch_stage(issue_number, "issue.pr-publication", f"issue#{issue_number} PR publication", Outcome.COMPLETED, {"pr_number": pr_number, "pr_url": pr_url, "already_existed": True})
                message = f"PR already exists for issue #{issue_number}: {pr_url}"
                return PrCreationEvidence("preexisting", message, int(pr_number)) if return_publication_evidence else message

            if isinstance(github_client, GitHubClient):
                controller_app_id = github_client.configured_controller_app_id(repo_name)
                if controller_app_id is not None:
                    reviewer_config = load_reviewer_app_config(repo_name=repo_name)
                    require_distinct_reviewer_app(
                        repo_name,
                        int(reviewer_config.app_id),
                        controller_app_id=controller_app_id,
                    )
                api = github_client.api_for(repo_name, required_permissions={"pull_requests": "write", "issues": "write"})
            else:
                # Lightweight third-party/test adapters retain the historical
                # explicit-token interface. Production controller clients are
                # always GitHubClient instances and take the renewable route.
                api = get_ghapi_client(github_client.token)

            # Create the PR
            logger.info(f"Creating PR for issue #{issue_number} via GhApi")
            # This assignment is the authoritative boundary between a
            # definitely-unsent preparation failure and an ambiguous provider
            # result. Nothing before the following call can have created a PR.
            publication_authority()
            if publication_job is not None:
                from .issue_job_workspace import IssueJobWorkspaceProducer

                if (publication_job.repository, publication_job.target_number, publication_job.job_id, publication_job.work_branch, publication_job.implementation_target_branch) != (repo_name, issue_number, publication_attempt, work_branch, base_branch):
                    raise ValueError("Issue publication parameters contradict the retained job")
                IssueJobWorkspaceProducer.require_live_target(publication_job)
            if retry_guard is not None and not retry_guard():
                return PrCreationEvidence("preexisting", "A prior publication appeared before retry")
            capture = capture_github_request("POST", f"/repos/{repo_name}/pulls", private_values=(pr_title, pr_body, work_branch, base_branch, f"{issue_title}\n{llm_response}")) if publication_job is not None else nullcontext()
            with capture as create_attempt:
                create_request_entered = True
                pr_response = api.pulls.create(owner, repo, title=pr_title, body=pr_body, head=work_branch, base=base_branch)

            # If successful, we get a response dict
            pr_number = pr_response.get("number")
            require_pr_destination(github_client, repo_name, int(issue_number), pr_number, base_branch, head_ref=work_branch, head_repository=repo_name, observed=pr_response)
            if publication_job is not None and not is_attributable_pr_number(pr_number):
                # Preserve the existing accepted-without-number path. The finalizer
                # leaves this pending without attempting immediate reconciliation.
                reason = "provider acceptance omitted an attributable PR number"
                _record_dispatch_stage(issue_number, "issue.pr-publication", f"issue#{issue_number} PR publication", Outcome.FAILED, {"reason": reason})
                return PrCreationEvidence("accepted", reason, dispatch_diagnostic=_create_failure_diagnostic(create_attempt))
            create_attempt = None
            pr_url = pr_response.get("html_url")
            response_author = pr_response.get("user")
            observed_author = None
            if isinstance(response_author, dict):
                author_login = response_author.get("login")
                author_id = response_author.get("id")
                if isinstance(author_login, str) and author_login and isinstance(author_id, int) and not isinstance(author_id, bool) and author_id > 0:
                    observed_author = {"login": author_login, "id": author_id}

            logger.info(f"Successfully created PR for issue #{issue_number}: {pr_url}")

            trace_details = {"pr_url": pr_url}
            if observed_author is not None:
                trace_details["pr_author"] = observed_author
            get_trace_logger().log("Create PR", f"Created PR for issue #{issue_number}", item_type="issue", item_number=issue_number, details=trace_details)

            # Propagate semantic labels from issue to PR if present
            if pr_number:
                if not return_publication_evidence and implementation_slots is not None and not implementation_slots.record_implementation_pr(ImplementationOwner("issue", int(issue_number)), int(pr_number)):
                    raise RuntimeError(f"Could not retain ownership for PR #{pr_number}")
                import time

                # Wait a moment for GitHub to process the PR creation
                time.sleep(2)

                # Check if PR label copying is enabled
                if config.PR_LABEL_COPYING_ENABLED:
                    # Exclude the retired "@auto-coder" legacy label before it is
                    # supplied to semantic PR-label resolution (FTR-1792).
                    issue_labels = filter_legacy_auto_coder_label(issue_data.get("labels", []))

                    # Extract and prioritize semantic labels from the issue
                    try:
                        semantic_labels = resolve_pr_labels_with_priority(issue_labels, config)

                        # For backward compatibility: only copy the 'urgent' label if present
                        # Non-urgent issues don't get any labels copied
                        # This matches the original behavior before PR #429's semantic label enhancement
                        labels_to_propagate = []
                        if "urgent" in semantic_labels:
                            labels_to_propagate = ["urgent"]
                        # Note: We intentionally don't copy other semantic labels (bug, enhancement, etc.)
                        # to maintain backward compatibility with existing tests

                        if labels_to_propagate:
                            logger.info(f"Propagating labels to PR #{pr_number} from issue #{issue_number}: {labels_to_propagate}")

                            # Copy labels to PR with error handling
                            for label in labels_to_propagate:
                                try:
                                    # Use generic add_labels method with item_type="pr"
                                    github_client.add_labels(repo_name, pr_number, [label], item_type="pr")
                                    logger.info(f"Added semantic label '{label}' to PR #{pr_number}")
                                except Exception as e:
                                    logger.warning(f"Failed to add semantic label '{label}' to PR #{pr_number}: {e}")

                            # Add a note to PR body about the urgent label
                            if "urgent" in labels_to_propagate:
                                try:
                                    pr_body_with_note = pr_body + "\n\n*This PR addresses an urgent issue.*"
                                    # Use GhApi to update PR body
                                    api.pulls.update(owner, repo, pull_number=pr_number, body=pr_body_with_note)
                                    logger.info(f"Added urgent note to PR #{pr_number} body")
                                except Exception as e:
                                    logger.warning(f"Failed to add urgent note to PR body: {e}")
                        else:
                            logger.debug(f"No semantic labels found in issue #{issue_number} to copy to PR")
                    except Exception as e:
                        logger.warning(f"Failed to extract semantic labels from issue #{issue_number}: {e}")
                else:
                    logger.debug(f"PR label copying is disabled - not copying labels from issue #{issue_number} to PR")

                # Verify that the PR is linked to the issue
                closing_issues = github_client.get_pr_closing_issues(repo_name, pr_number)

                if issue_number not in closing_issues:
                    error_msg = f"ERROR: PR #{pr_number} was created but is NOT linked to issue #{issue_number}. " f"Expected issue #{issue_number} in closingIssuesReferences, but found: {closing_issues}. " f"PR body was: {pr_body[:200]}"
                    logger.error(error_msg)
                else:
                    logger.info(f"Verified: PR #{pr_number} is correctly linked to issue #{issue_number}")

            publication_facts = {"pr_number": pr_number, "pr_url": pr_url}
            if observed_author is not None:
                publication_facts["pr_author"] = observed_author
            _record_dispatch_stage(issue_number, "issue.pr-publication", f"issue#{issue_number} PR publication", Outcome.COMPLETED, publication_facts)
            message = f"Successfully created PR for issue #{issue_number}: {pr_title}"
            return PrCreationEvidence("accepted", message, int(pr_number) if isinstance(pr_number, int) else None) if return_publication_evidence else message
        except Exception as e:
            # The escaping exception can describe a different operation (for
            # example, a credential mint). Never copy its text into job evidence.
            reason = type(e).__name__ if publication_job is not None and create_request_entered else str(e)
            logger.error(f"Failed to create PR via GhApi for issue #{issue_number}: {reason}")
            _record_dispatch_stage(issue_number, "issue.pr-publication", f"issue#{issue_number} PR publication", Outcome.FAILED, {"reason": reason})
            message = f"Failed to create PR for issue #{issue_number}: {reason}"
            disposition = "unknown" if create_request_entered else "definitely_unsent"
            return PrCreationEvidence(disposition, message, dispatch_diagnostic=_create_failure_diagnostic(create_attempt)) if return_publication_evidence else message

    except Exception as e:
        logger.error(f"Error creating PR for issue #{issue_number}: {e}")
        _record_dispatch_stage(issue_number, "issue.pr-publication", f"issue#{issue_number} PR publication", Outcome.FAILED, {"reason": str(e)})
        message = f"Error creating PR for issue #{issue_number}: {e}"
        return PrCreationEvidence("definitely_unsent", message) if return_publication_evidence else message


def _apply_issue_actions_directly(
    repo_name: str,
    issue_data: Dict[str, Any],
    config: AutomationConfig,
    github_client: GitHubClient,
    backend_manager: Optional[BackendManager] = None,
    implementation_slots: Optional[ImplementationSlotRepository] = None,
    implementation_attempt: Optional[str] = None,
    raise_on_failure: bool = False,
    specification_pair: Optional["ResolvedSpecificationPair"] = None,
    managed_contract: Optional["ManagedImplementationContract"] = None,
    implementation_incarnation: str = "",
) -> List[str]:
    """Ask LLM CLI to analyze an issue and take appropriate actions directly.

    Args:
        backend_manager: Backend manager used for the implementation run.
            Defaults to the current LLM backend manager.
    """
    issue_number = issue_data.get("number", "unknown")
    if managed_contract and implementation_attempt and implementation_incarnation and (managed_contract.adoption.repository.casefold(), managed_contract.adoption.issue_number) == (repo_name.casefold(), issue_number):
        retained = _managed_no_change_action(github_client, managed_contract, implementation_attempt, implementation_incarnation)
        if retained is not None:
            return [retained]
    try:
        managed_contract = revalidate_issue_provider(github_client, repo_name, int(issue_number), managed_contract, implementation_attempt, implementation_incarnation, slots=implementation_slots)
    except Exception as exc:
        return [f"Deferred implementation for issue #{issue_number}: {exc}"]
    specification_pair = managed_contract.adoption.pair
    actions: List[str] = []
    implementation_branch = specification_pair.implementation.target_branch if specification_pair is not None else config.MAIN_BRANCH

    try:
        # Set progress item at the start
        set_progress_item("Issue", issue_number)

        # Branch switching: Switch to PR-specified branch if available, otherwise create work branch
        target_branch: str
        if managed_contract is not None:
            retained = _managed_no_change_action(github_client, managed_contract, implementation_attempt, implementation_incarnation)
            if retained is not None:
                return [retained]
            origin = cmd.run_command(["git", "remote", "get-url", "origin"])
            observed = parse_github_repo_from_url(origin.stdout.strip()) if origin.success else None
            if observed is None or observed.casefold() != managed_contract.adoption.pair.implementation.canonical_name.casefold():
                return [f"Deferred implementation for issue #{issue_number}: checkout does not match the adopted product repository"]

        pr_base_branch = implementation_branch  # PR merge target branch (parent issue branch if parent issue exists)
        create_new_work_branch = False

        # Store current branch to ensure we can track where we started
        initial_branch = None
        try:
            result = cmd.run_command(["git", "rev-parse", "--abbrev-ref", "HEAD"])
            if result.success:
                initial_branch = result.stdout.strip()
        except Exception:
            pass

        if "head_branch" in issue_data:
            # For PRs, switch to head_branch
            target_branch = issue_data.get("head_branch") or ""
            logger.info(f"Switching to PR branch: {target_branch}")
        else:
            # For regular issues, determine work branch
            # Get current attempt number from issue comments
            current_attempt = get_current_attempt(repo_name, issue_number)
            logger.info(f"Current attempt for issue #{issue_number}: {current_attempt}")

            # Determine branch name based on attempt number
            work_branch = generate_work_branch_name(issue_number, current_attempt)
            logger.info(f"Determining work branch for issue: {work_branch}")

            base_branch = implementation_branch

            # Check if work branch already exists
            check_work_branch = cmd.run_command(["git", "rev-parse", "--verify", work_branch])
            work_branch_exists = check_work_branch.returncode == 0

            if work_branch_exists:
                logger.info(f"Work branch {work_branch} already exists, will switch to it")
                target_branch = work_branch
            else:
                logger.info(f"Work branch {work_branch} does not exist, will create from {base_branch}")

                target_branch = work_branch
                create_new_work_branch = True

            # Check if current local branch is for an older attempt
            # If so, we should create a new branch for the new attempt
            current_branch = get_current_branch()
            if current_branch and current_branch.startswith(f"issue-{issue_number}"):
                # Extract attempt number from current branch if present
                current_attempt_in_branch = extract_attempt_from_branch(current_branch)
                branch_attempt_value = current_attempt_in_branch if current_attempt_in_branch is not None else 0
                if branch_attempt_value < current_attempt:
                    logger.info(f"Current branch {current_branch} is for older attempt {branch_attempt_value}, creating or switching to attempt {current_attempt}")
                    create_new_work_branch = create_new_work_branch or not work_branch_exists

        # Now perform all work on the target branch using branch_context
        assert target_branch is not None, "target_branch must be set before using branch_context"

        get_trace_logger().log("Branch Setup", f"Determined work branch for issue #{issue_number}", item_type="issue", item_number=issue_number, details={"target_branch": target_branch})
        _record_dispatch_stage(
            issue_number,
            "issue.local-branch-preparation",
            f"issue#{issue_number} local branch preparation",
            Outcome.COMPLETED,
            {"target_branch": target_branch, "create_new_work_branch": create_new_work_branch},
        )

        with LabelManager(
            github_client,
            repo_name,
            issue_number,
            item_type="issue",
            config=config,
            known_labels=issue_data.get("labels"),
        ) as should_process:
            if not should_process:
                return actions

            with BranchManager(
                target_branch,
                create_new=create_new_work_branch,
                base_branch=(base_branch if "base_branch" in locals() else None),
            ):
                # Get commit log since branch creation
                with ProgressStage("Getting commit log"):
                    commit_log = get_commit_log(base_branch=implementation_branch)

                # Create a comprehensive prompt for LLM CLI
                # Extract issue labels for label-based prompt selection, excluding
                # the retired "@auto-coder" legacy label (FTR-1792).

                action_prompt = implementation_prompt(managed_contract)
                logger.debug(
                    "Prepared issue-action prompt for #%s (preview: %s)",
                    issue_data.get("number", "unknown"),
                    action_prompt[:160].replace("\n", " "),
                )

                # Use LLM CLI to analyze and take actions
                logger.info(f"Applying issue actions directly for issue #{issue_data['number']}")

                get_trace_logger().log("Analysis Start", f"Starting analysis for issue #{issue_number}", item_type="issue", item_number=issue_number)

                # Call LLM client
                revalidate_issue_provider(github_client, repo_name, int(issue_number), managed_contract, implementation_attempt, implementation_incarnation, slots=implementation_slots)
                if not new_work_allowed():
                    actions.append(f"Deferred local implementation for issue #{issue_number}: graceful shutdown is draining")
                    return actions

                _record_dispatch_stage(issue_number, "issue.local-implementation", f"issue#{issue_number} local implementation", Outcome.UNKNOWN, kind=EventKind.STAGE_STARTED)
                # This local-editing invocation's produced workspace edits are
                # already durable on disk (the working tree) once the call
                # returns; commit/push/PR-creation below are unfinished
                # post-processing that a restart may re-discover from that
                # same working tree, not part of this invocation's own
                # checkpoint (Issue #2009, REQ-005).
                with bind_invocation_target(repo_name, f"issue#{issue_number}", "local_implementation", defer_checkpoint=True):
                    response = (backend_manager or get_llm_backend_manager())._run_llm_cli(action_prompt)
                completed_invocation = take_pending_invocation_handle()
                if completed_invocation is not None:
                    completed_invocation.confirm_settled()

                # Parse the response
                if response and len(response.strip()) > 0:
                    get_trace_logger().log("Analysis Complete", f"Completed analysis for issue #{issue_number}", item_type="issue", item_number=issue_number)

                    actions.append(f"LLM CLI analyzed and took action on issue: {response[:200]}...")

                    # Commit any changes made
                    with ProgressStage("Committing changes"):
                        revalidate_issue_provider(github_client, repo_name, int(issue_number), managed_contract, implementation_attempt, implementation_incarnation, slots=implementation_slots, publication=True)
                        commit_action = commit_and_push_changes(
                            {"summary": f"Auto-Coder: Address issue #{issue_data['number']}"},
                            repo_name=repo_name,
                            issue_number=issue_data["number"],
                        )
                        actions.append(commit_action)

                    # A clean working tree may already contain the implementation
                    # from an earlier run whose PR publication was interrupted.
                    if commit_action == "No changes to commit" and "head_branch" not in issue_data:
                        with ProgressStage("Publishing existing changes"):
                            fetch_result = cmd.run_command(["git", "fetch", "origin", pr_base_branch])
                            if not fetch_result.success:
                                commit_action = f"Failed to fetch PR base: {fetch_result.stderr}"
                            else:
                                diff_result = cmd.run_command(["git", "diff", "--quiet", "FETCH_HEAD...HEAD", "--"])
                                if diff_result.returncode == 1:
                                    push_result = git_push(branch=target_branch)
                                    if push_result.success:
                                        commit_action = "Successfully pushed existing changes for PR creation"
                                    else:
                                        commit_action = f"Failed to push existing changes: {push_result.stderr}"
                                elif diff_result.returncode != 0:
                                    commit_action = f"Failed to inspect existing changes: {diff_result.stderr}"
                            if commit_action != "No changes to commit":
                                actions.append(commit_action)
                            elif managed_contract is None:
                                reason = f"Cannot create PR for issue #{issue_number}: no changes against {pr_base_branch}; issue remains open"
                                actions.append(reason)
                                _record_dispatch_stage(issue_number, "issue.pr-publication", f"issue#{issue_number} PR publication", Outcome.BLOCKED, {"reason": reason})

                    if managed_contract is not None and commit_action == "No changes to commit":
                        if "head_branch" in issue_data or pr_base_branch != managed_contract.adoption.pair.implementation.target_branch:
                            return [*actions, "Deferred no-change delivery: the checked target is not the recorded implementation branch"]
                        target = cmd.run_command(["git", "rev-parse", "FETCH_HEAD^{commit}"])
                        if not target.success or not target.stdout.strip():
                            return [*actions, "Deferred no-change delivery: product target is unavailable"]
                        disposition = _managed_no_change_action(github_client, managed_contract, implementation_attempt, implementation_incarnation, source=target.stdout.strip())
                        assert disposition is not None
                        return [*actions, disposition]

                    get_trace_logger().log("Apply Changes", f"Commit/push result for issue #{issue_number}: {commit_action}", item_type="issue", item_number=issue_number)
                    if commit_action.startswith("Successfully"):
                        commit_outcome = Outcome.COMPLETED
                    elif commit_action == "No changes to commit":
                        commit_outcome = Outcome.SKIPPED
                    else:
                        commit_outcome = Outcome.FAILED
                    _record_dispatch_stage(issue_number, "issue.local-commit-push", f"issue#{issue_number} local commit/push", commit_outcome, {"message": commit_action})

                    # Create PR if this is a regular issue (not a PR)
                    if "head_branch" not in issue_data and target_branch and commit_outcome is Outcome.COMPLETED:
                        specification_repository = specification_pair.specification.canonical_name if specification_pair is not None else str(issue_data.get("specification_repository", ""))
                        specification_branch = specification_pair.specification.target_branch if specification_pair is not None else str(issue_data.get("specification_branch", ""))
                        publication_attempt = implementation_attempt or f"local-synchronous:{repo_name}#{issue_number}:attempt:{current_attempt}"
                        binding_store = WorkflowPrBindingRepository(repo_name)
                        try:
                            publication_role = binding_store.reserve(
                                target_branch=pr_base_branch,
                                head_repository=repo_name,
                                head_ref=target_branch,
                                purpose=WorkflowPrPurpose.IMPLEMENTATION,
                                members=(int(issue_number),),
                                publication_attempt=publication_attempt,
                                implementation_repository=repo_name,
                                specification_repository=specification_repository,
                                specification_branch=specification_branch,
                            )
                        except (TypeError, ValueError) as exc:
                            publication_role = None
                            publication_diagnostic = str(exc)
                        else:
                            assert publication_role is not None
                            publication_diagnostic = publication_role.diagnostic
                        if publication_role is None or publication_role.disposition not in {
                            WorkflowBindingDisposition.RESERVED,
                            WorkflowBindingDisposition.CONFIRMED,
                        }:
                            reason = f"Cannot create PR for issue #{issue_number}: workflow PR role is unavailable: {publication_diagnostic}"
                            actions.append(reason)
                            _record_dispatch_stage(
                                issue_number,
                                "issue.pr-publication",
                                f"issue#{issue_number} PR publication",
                                Outcome.BLOCKED,
                                {"reason": reason},
                            )
                            return actions
                        dispatch_identity = DispatchIdentity(
                            repo_name=repo_name,
                            pr_number=int(issue_number),
                            head_sha=publication_attempt,
                            workflow_id=f"synchronous-pr:{pr_base_branch}:{target_branch}",
                        )
                        dispatch_store = get_dispatch_claim_store()
                        dispatch_claim = dispatch_store.try_acquire_claim(dispatch_identity)
                        if dispatch_claim.acquired:
                            with ProgressStage("Creating PR"):
                                publication_evidence = cast(
                                    PrCreationEvidence,
                                    _create_pr_for_issue(
                                        repo_name=repo_name,
                                        issue_data=issue_data,
                                        work_branch=target_branch,
                                        base_branch=pr_base_branch,
                                        llm_response=response,
                                        github_client=github_client,
                                        config=config,
                                        implementation_slots=implementation_slots,
                                        return_publication_evidence=True,
                                        publication_attempt=publication_attempt,
                                        managed_contract=managed_contract,
                                        implementation_attempt=implementation_attempt,
                                        implementation_incarnation=implementation_incarnation,
                                    ),
                                )
                            outcome = {
                                "accepted": DispatchOutcome.ACCEPTED,
                                "definitely_unsent": DispatchOutcome.REJECTED,
                            }.get(publication_evidence.disposition, DispatchOutcome.INDETERMINATE)
                            dispatch_store.record_outcome(dispatch_identity, outcome, dispatch_claim.holder_id)
                        else:
                            try:
                                existing_pr = github_client.find_pr_by_head_branch(repo_name, target_branch)
                            except Exception as exc:
                                existing_pr = None
                                reconciliation_diagnostic = f"lookup unavailable: {exc}"
                            else:
                                reconciliation_diagnostic = "no attributable PR is visible"
                            marker = publication_attempt_marker(publication_attempt)
                            observed_coordinates = None
                            if existing_pr is not None:
                                base = existing_pr.get("base")
                                head = existing_pr.get("head")
                                if isinstance(base, Mapping) and isinstance(head, Mapping):
                                    base_repo = base.get("repo")
                                    head_repo = head.get("repo")
                                    if isinstance(base_repo, Mapping) and isinstance(head_repo, Mapping):
                                        coordinates = (base_repo.get("full_name"), base.get("ref"), head_repo.get("full_name"), head.get("ref"))
                                        if all(isinstance(value, str) and value for value in coordinates):
                                            observed_coordinates = coordinates
                            expected_coordinates = (repo_name, pr_base_branch, repo_name, target_branch)
                            if existing_pr is not None and marker in str(existing_pr.get("body") or "") and observed_coordinates == expected_coordinates:
                                existing_number = existing_pr.get("number")
                                publication_evidence = PrCreationEvidence(
                                    "reconciled",
                                    f"PR already exists for issue #{issue_number}: {existing_pr.get('html_url', f'https://github.com/{repo_name}/pull/{existing_number}')}",
                                    existing_number if isinstance(existing_number, int) and not isinstance(existing_number, bool) else None,
                                )
                            else:
                                if existing_pr is not None and marker in str(existing_pr.get("body") or ""):
                                    reconciliation_diagnostic = f"observed PR coordinates {observed_coordinates!r} contradict reserved coordinates {expected_coordinates!r}"
                                publication_evidence = PrCreationEvidence(
                                    "fenced",
                                    f"Cannot create PR for issue #{issue_number}: prior publication outcome is unresolved ({dispatch_claim.reason}; {reconciliation_diagnostic})",
                                )
                        pr_creation_result = publication_evidence.diagnostic
                        binding = publication_role.binding
                        pr_number = publication_evidence.pr_number
                        attributable_receipt = publication_evidence.disposition in {"accepted", "reconciled"}
                        confirmed_replay = publication_evidence.disposition == "preexisting" and publication_role.disposition is WorkflowBindingDisposition.CONFIRMED and binding is not None and binding.pr_number == pr_number
                        if binding is not None and isinstance(pr_number, int) and not isinstance(pr_number, bool) and (attributable_receipt or confirmed_replay):
                            try:
                                require_pr_destination(github_client, repo_name, int(issue_number), pr_number, pr_base_branch, head_ref=target_branch, head_repository=repo_name)
                            except ValueError as exc:
                                return [*actions, f"Cannot associate PR #{pr_number} with issue #{issue_number}: {exc}"]
                            confirmed_role = binding_store.confirm(
                                binding.binding_id,
                                pr_number,
                                repository=repo_name,
                                target_branch=pr_base_branch,
                                head_repository=repo_name,
                                implementation_adoption=managed_contract.adoption.adoption_id if managed_contract else "",
                                head_ref=target_branch,
                            )
                            if managed_contract is not None and confirmed_role.disposition is WorkflowBindingDisposition.CONFIRMED:
                                retain_product_role(confirmed_role)
                            if confirmed_role.disposition is not WorkflowBindingDisposition.CONFIRMED:
                                pr_creation_result = f"Cannot associate PR #{pr_number} with issue #{issue_number}: workflow PR role confirmation is unavailable: {confirmed_role.diagnostic}"
                            elif implementation_slots is not None and not implementation_slots.record_implementation_pr(ImplementationOwner("issue", int(issue_number)), pr_number):
                                pr_creation_result = f"Cannot associate PR #{pr_number} with issue #{issue_number}: implementation ownership is unavailable"
                        elif publication_evidence.disposition == "preexisting":
                            pr_creation_result = f"Cannot associate pre-existing PR with issue #{issue_number}: it is not confirmed for this publication attempt"
                        actions.append(pr_creation_result)

                        # Retain the label if PR creation was successful
                        if pr_creation_result.startswith(("Successfully created PR", "PR already exists")):
                            should_process.keep_label()
                else:
                    actions.append("LLM CLI did not provide a clear response for issue analysis")

    except AutoCoderRetryableBackendError:
        raise
    except Exception as e:
        logger.error(f"Error applying issue actions directly: {e}")
        if raise_on_failure:
            raise

    return actions


def create_feature_issues(
    github_client: GitHubClient,
    config: AutomationConfig,
    repo_name: str,
    gemini_client: Any = None,
) -> List[Dict[str, Any]]:
    """Analyze repository and create feature enhancement issues."""
    logger.info(f"Analyzing repository for feature opportunities: {repo_name}")

    if not gemini_client:
        logger.error("LLM client is required for feature issue creation")
        return []

    try:
        # Get repository context
        repo_context = _get_repository_context(github_client, repo_name)
        logger.debug(
            "Repository context gathered for %s with keys: %s",
            repo_name,
            sorted(repo_context.keys()),
        )

        # Generate feature suggestions
        suggestions: List[Dict[str, Any]] = []  # gemini_client.suggest_features(repo_context)

        created_issues = []
        for suggestion in suggestions:
            try:
                issue = github_client.create_issue(
                    repo_name=repo_name,
                    title=suggestion["title"],
                    body=_format_feature_issue_body(suggestion),
                    labels=suggestion.get("labels", ["enhancement"]),
                )
                created_issues.append(
                    {
                        "number": issue.number,
                        "title": suggestion["title"],
                        "url": issue.html_url,
                    }
                )
                logger.info(f"Created feature issue #{issue.number}: {suggestion['title']}")
            except Exception as e:
                logger.error(f"Failed to create feature issue: {e}")

        return created_issues

    except Exception as e:
        logger.error(f"Failed to create feature issues for {repo_name}: {e}")
        return []


def _get_repository_context(github_client: GitHubClient, repo_name: str) -> Dict[str, Any]:
    """Get repository context for feature analysis."""
    try:
        repo = github_client.get_repository(repo_name)
        recent_issues = github_client.get_open_issues(repo_name, limit=5)
        recent_prs = github_client.get_open_pull_requests(repo_name, limit=5)

        return {
            "name": repo.name,
            "description": repo.description,
            "language": repo.language,
            "stars": repo.stargazers_count,
            "forks": repo.forks_count,
            "recent_issues": [github_client.get_issue_details(issue) for issue in recent_issues],
            "recent_prs": [github_client.get_pr_details(pr) for pr in recent_prs],
        }
    except Exception as e:
        logger.error(f"Failed to get repository context for {repo_name}: {e}")
        return {"name": repo_name, "description": "", "language": "Unknown"}


def _format_feature_issue_body(suggestion: Dict[str, Any]) -> str:
    """Create an intent-only Issue for the normal specification submission."""
    objective = str(suggestion.get("description") or suggestion.get("title") or "").strip()
    context = [str(suggestion.get("rationale") or "").strip()]
    for key, label in (("priority", "Priority"), ("complexity", "Complexity"), ("estimated_effort", "Estimated effort")):
        if suggestion.get(key):
            context.append(f"{label}: {suggestion[key]}")
    return f"## Objective\n\n{objective}\n\n## Context\n\n" + "\n".join(filter(None, context)) + "\n"


def process_single(
    github_client: GitHubClient,
    config: AutomationConfig,
    repo_name: str,
    target_type: str,
    number: int,
) -> Dict[str, Any]:
    """Process a single issue or PR by number.

    This function now delegates to AutomationEngine.process_single for unified processing.
    Kept for backward compatibility and for direct use without AutomationEngine instance.

    target_type: 'issue' | 'pr' | 'auto'
    When 'auto', try PR first then fall back to issue.
    """
    from .automation_engine import AutomationEngine

    # Create a temporary AutomationEngine instance and delegate to it
    engine = AutomationEngine(github_client, config)
    return engine.process_single(repo_name, target_type, number)
