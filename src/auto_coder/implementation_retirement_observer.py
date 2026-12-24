"""Evidence collection for terminal PR-backed implementation slot retirement.

Derives authoritative ImplementationRetirementObservation from fresh GitHub PR
metadata, durable CloudManager/CloudRun bindings, and
local execution liveness checks (Issue #2147).

Retirement scope: ordinary Issue-owned reservations with local work.
This module is strictly read-only — it does not close/reopen/merge Issues or
PRs, or perform any write operations.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .implementation_retirement import (
    CollectionReasonKind,
    ContinuingObligations,
    ExecutionTerminalState,
    ImplementationPRObservation,
    ImplementationRetirementObservation,
    LocalExecutionObservation,
    ProviderSessionObservation,
    PRTerminalState,
    RetirementCollectionReason,
    SessionTerminalState,
)
from .implementation_slots import (
    ImplementationOwner,
    ImplementationSlotRepository,
)
from .issue_context import (
    extract_lifecycle_branch_issue_number,
    extract_lifecycle_directive_issue_references,
)
from .logger_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# PR candidate set construction — REQ-002
# ---------------------------------------------------------------------------


@dataclass
class _PRCandidateSet:
    """Accumulated PR candidate set with attribution tracking."""

    local_prs: List[int] = field(default_factory=list)
    # PR numbers whose attribution is contradictory → must become UNKNOWN
    contradicted_prs: List[int] = field(default_factory=list)
    # PR numbers with incomplete required enumeration
    incomplete_discovery: bool = False
    collection_reasons: List[RetirementCollectionReason] = field(default_factory=list)

    def mark_incomplete(self, boundary: str) -> None:
        self.incomplete_discovery = True
        reason = RetirementCollectionReason(CollectionReasonKind.INCOMPLETE_DISCOVERY, boundary)
        if reason not in self.collection_reasons:
            self.collection_reasons.append(reason)

    def mark_unavailable(self, boundary: str) -> None:
        reason = RetirementCollectionReason(CollectionReasonKind.UNAVAILABLE_EVIDENCE, boundary)
        if reason not in self.collection_reasons:
            self.collection_reasons.append(reason)


def _build_pr_candidate_set(
    owner: ImplementationOwner,
    slots: ImplementationSlotRepository,
    github_client: Any,
    expected_repo: str,
) -> _PRCandidateSet:
    """Collect all PR candidates that must participate in the terminality check.

    Sources (REQ-002):
    1. Durable implementation PR membership from the slot store.
    2. Complete native GitHub Development/closing associations to the source Issue.
    4. Current open PR discovery with restricted attribution.
    """
    result = _PRCandidateSet()
    seen: set[int] = set()

    def _add(pr_num: int) -> None:
        if pr_num not in seen:
            seen.add(pr_num)
            result.local_prs.append(pr_num)

    # 1. Durable slot membership
    with slots._state_lock():
        record = slots._read().get(owner.key, {})
    stored_prs_raw = record.get("implementation_prs", [])
    if isinstance(stored_prs_raw, list):
        for n in stored_prs_raw:
            if isinstance(n, int) and not isinstance(n, bool) and n > 0:
                _add(n)
    else:
        result.mark_unavailable("slot-implementation-pr-membership")

    # 2. Native GitHub Development/closing associations
    try:
        connected = _safe_get_connected_prs(github_client, expected_repo, owner.number)
        for pr_num in connected:
            _add(pr_num)
    except Exception as exc:
        logger.debug(f"Cannot enumerate native GitHub associations for {owner.key}: {exc}; " "marking discovery incomplete")
        result.mark_incomplete("github-native-associations")

    # 4. Open PR discovery with restricted attribution
    try:
        open_prs = _safe_get_open_pull_requests(github_client, expected_repo)
        for pr_data in open_prs:
            pr_num_raw = pr_data.get("number")
            if isinstance(pr_num_raw, bool) or not isinstance(pr_num_raw, int) or pr_num_raw <= 0:
                continue
            if pr_num_raw in seen:
                continue
            attribution = _classify_open_pr_attribution(pr_num_raw, pr_data, owner, expected_repo, github_client)
            if attribution == "owned":
                _add(pr_num_raw)
            elif attribution == "contradicted":
                if pr_num_raw not in result.contradicted_prs:
                    result.contradicted_prs.append(pr_num_raw)
                reason = RetirementCollectionReason(
                    CollectionReasonKind.AMBIGUOUS_ATTRIBUTION,
                    f"open-pr:{pr_num_raw}",
                )
                if reason not in result.collection_reasons:
                    result.collection_reasons.append(reason)
    except _DiscoveryIncomplete as exc:
        logger.debug(f"Open PR discovery incomplete for {owner.key}: {exc}; " "marking incomplete")
        result.mark_incomplete("github-open-pr-enumeration")
    except Exception as exc:
        logger.debug(f"Open PR discovery failed for {owner.key}: {exc}; marking incomplete")
        result.mark_incomplete("github-open-pr-enumeration")

    return result


class _DiscoveryIncomplete(RuntimeError):
    """Raised when open-PR discovery cannot guarantee complete enumeration."""


def _safe_get_connected_prs(github_client: Any, repo_name: str, issue_number: int) -> List[int]:
    """Return native GitHub Development/closing connections for issue_number.

    REQ-003: retirement evidence must never be authorized from a cached
    response, so this always requests a strict, cache-bypassing read when the
    client supports it. A client that lacks the strict parameter entirely
    (no ``get_connected_prs`` at all) contributes nothing — the caller treats
    an exception here as incomplete discovery, but an absent API is not by
    itself an error, so this returns an empty list and callers rely on other
    candidate sources.
    """
    getter = getattr(github_client, "get_connected_prs", None)
    if not callable(getter):
        return []
    try:
        result = getter(repo_name, issue_number, strict=True)
    except TypeError:
        # Client does not support the strict keyword at all — this is not a
        # fresh read, so treat it as a failed discovery rather than silently
        # falling back to a cached/non-strict result (REQ-003).
        raise
    if not isinstance(result, (list, tuple, set, frozenset)):
        raise _DiscoveryIncomplete("get_connected_prs(strict=True) returned non-collection")
    return [n for n in result if isinstance(n, int) and not isinstance(n, bool) and n > 0]


def _safe_get_open_pull_requests(github_client: Any, repo_name: str) -> List[Dict[str, Any]]:
    """Return open PRs via a strict, cache-bypassing complete enumeration (REQ-003).

    Prefers ``get_open_pull_requests_strict`` (fresh, complete pagination).
    Falls back to ``get_open_pull_requests`` only when the strict API does not
    exist on this client at all; any read failure, throttling, malformed
    result, or incomplete pagination raises ``_DiscoveryIncomplete`` so the
    caller marks discovery incomplete rather than treating an empty/partial
    result as a complete candidate set.
    """
    strict_getter = getattr(github_client, "get_open_pull_requests_strict", None)
    if callable(strict_getter):
        try:
            result = strict_getter(repo_name)
        except Exception as exc:
            raise _DiscoveryIncomplete(str(exc)) from exc
        if not isinstance(result, (list, tuple)):
            raise _DiscoveryIncomplete("get_open_pull_requests_strict returned non-list")
        return list(result)

    getter = getattr(github_client, "get_open_pull_requests", None)
    if not callable(getter):
        return []
    try:
        result = getter(repo_name)
    except Exception as exc:
        raise _DiscoveryIncomplete(str(exc)) from exc
    if not isinstance(result, (list, tuple)):
        raise _DiscoveryIncomplete("get_open_pull_requests returned non-list")
    return list(result)


def _classify_open_pr_attribution(
    pr_num: int,
    pr_data: Dict[str, Any],
    owner: ImplementationOwner,
    expected_repo: str,
    github_client: Any,
) -> str:
    """Return 'owned', 'contradicted', or 'unrelated' for one open PR.

    Only an explicit closing directive for the exact local Issue, an
    Issue-bearing head-branch marker, a native association, or an established
    durable provider association may attribute ownership (REQ-002).
    """
    body = pr_data.get("body") or ""
    head = pr_data.get("head") or {}
    branch = head.get("ref") if isinstance(head, dict) else ""

    owners_found: set[int] = set()

    # Closing directives
    for qualifier, candidate in extract_lifecycle_directive_issue_references(str(body)):
        if qualifier is not None:
            try:
                c_owner, c_name = qualifier.split("/")
                e_owner, e_name = expected_repo.split("/")
                if c_owner.lower() != e_owner.lower() or c_name.lower() != e_name.lower():
                    continue
            except ValueError:
                continue
        if candidate == owner.number:
            owners_found.add(candidate)
        elif candidate != pr_num:
            # Confirmed Issue from this repo but a different owner
            try:
                issue = _safe_get_issue(github_client, expected_repo, candidate)
                if issue is not None and not _is_pull_request(issue):
                    owners_found.add(candidate)
            except Exception:
                pass

    # Branch marker
    branch_candidate = extract_lifecycle_branch_issue_number(str(branch or ""))
    if branch_candidate is not None and branch_candidate != pr_num:
        if branch_candidate == owner.number:
            owners_found.add(branch_candidate)

    # Native association
    native_connected = _safe_get_connected_prs(github_client, expected_repo, owner.number)
    if pr_num in native_connected:
        owners_found.add(owner.number)

    if not owners_found:
        return "unrelated"

    # Contradictory: multiple distinct owners found
    distinct = {n for n in owners_found if n != owner.number}
    if distinct and owner.number in owners_found:
        return "contradicted"

    if owner.number in owners_found and not distinct:
        return "owned"

    # Only foreign/contradictory owners found
    return "unrelated"


def _safe_get_issue(github_client: Any, repo_name: str, issue_number: int) -> Optional[Dict[str, Any]]:
    """Get an issue, returning None for definitive absence."""
    getter = getattr(github_client, "get_issue", None)
    if not callable(getter):
        return None
    try:
        result = getter(repo_name, issue_number)
        if isinstance(result, dict):
            return result
        return None
    except Exception:
        return None


def _is_pull_request(issue_data: Dict[str, Any]) -> bool:
    """Return True if the object is actually a pull request."""
    return issue_data.get("pull_request") is not None


# ---------------------------------------------------------------------------
# Individual PR observation — REQ-003
# ---------------------------------------------------------------------------


def _observe_pr(github_client: Any, repo_name: str, pr_number: int) -> ImplementationPRObservation:
    """Return a fresh, identity-checked observation for one PR (REQ-003).

    Missing/404/denied/throttled/malformed/wrong-repo/wrong-number → UNKNOWN.
    Never uses cached responses, listing omissions, or Issue state.

    Uses ``get_pull_request_metadata_strict`` — a cache-bypassing direct read
    — rather than ``get_pull_request``, which is backed by a reusable cache
    (see ``util/gh_cache.py``) and could return a stale ``closed`` snapshot
    after the PR reopened. A client that lacks the strict API entirely falls
    back to ``get_pull_request`` only so this function still degrades
    gracefully for legacy/test doubles that never exercise this specific
    freshness guarantee; production ``GitHubClient`` always has the strict
    method.
    """
    try:
        strict_getter = getattr(github_client, "get_pull_request_metadata_strict", None)
        if callable(strict_getter):
            try:
                pr_data = strict_getter(repo_name, pr_number)
            except Exception as exc:
                logger.debug(f"Strict transport/read failure for PR #{pr_number}: {exc} → UNKNOWN")
                return ImplementationPRObservation(pr_number, PRTerminalState.UNKNOWN)
        else:
            getter = getattr(github_client, "get_pull_request", None)
            if not callable(getter):
                logger.debug(f"github_client has no PR read method; PR #{pr_number} → UNKNOWN")
                return ImplementationPRObservation(pr_number, PRTerminalState.UNKNOWN)
            pr_data = getter(repo_name, pr_number)
    except Exception as exc:
        logger.debug(f"Transport/read failure for PR #{pr_number}: {exc} → UNKNOWN")
        return ImplementationPRObservation(pr_number, PRTerminalState.UNKNOWN)

    if pr_data is None:
        # get_pull_request returns None for 404 / absent
        return ImplementationPRObservation(pr_number, PRTerminalState.UNKNOWN)

    if not isinstance(pr_data, dict):
        logger.debug(f"Malformed PR #{pr_number} response (not dict) → UNKNOWN")
        return ImplementationPRObservation(pr_number, PRTerminalState.UNKNOWN)

    # Identity check: wrong number
    returned_number = pr_data.get("number")
    if returned_number != pr_number:
        logger.debug(f"Identity mismatch for PR #{pr_number}: response.number={returned_number!r} → UNKNOWN")
        return ImplementationPRObservation(pr_number, PRTerminalState.UNKNOWN)

    # Identity check: wrong repository
    returned_repo = _extract_repo_from_pr_dict(pr_data)
    if returned_repo is not None and returned_repo.lower() != repo_name.lower():
        logger.debug(f"Repository mismatch for PR #{pr_number}: " f"expected {repo_name!r}, got {returned_repo!r} → UNKNOWN")
        return ImplementationPRObservation(pr_number, PRTerminalState.UNKNOWN)

    merged = pr_data.get("merged") is True or pr_data.get("merged_at") is not None
    raw_state = str(pr_data.get("state", "")).lower()

    if merged:
        return ImplementationPRObservation(pr_number, PRTerminalState.MERGED, merged=True)
    if raw_state == "closed":
        return ImplementationPRObservation(pr_number, PRTerminalState.CLOSED, merged=False)
    if raw_state == "open":
        return ImplementationPRObservation.open(pr_number, pr_data.get("labels") if callable(strict_getter) else None)

    return ImplementationPRObservation(pr_number, PRTerminalState.UNKNOWN)


# ---------------------------------------------------------------------------
# provider session ownership resolution — REQ-004
# ---------------------------------------------------------------------------


@dataclass
class _ProviderOwnershipResolution:
    """Outcome of resolving provider session ownership for one owner."""

    # Session IDs positively attributed to this owner (via CloudManager/CloudRun)
    attributed_sessions: List[str] = field(default_factory=list)
    attributed_providers: Dict[str, str] = field(default_factory=dict)
    retry_sessions: Tuple[ProviderSessionObservation, ...] = ()
    # Whether ownership resolution is blocked (unsupported/mixed/conflicting)
    blocked: bool = False
    blocked_reason: str = ""
    collection_reason: Optional[RetirementCollectionReason] = None


@dataclass(frozen=True)
class _RetryProviderEvidence:
    sessions: Tuple[ProviderSessionObservation, ...] = ()
    collection_reasons: Tuple[RetirementCollectionReason, ...] = ()


def _read_retry_provider_evidence(owner: ImplementationOwner, slots: ImplementationSlotRepository) -> _RetryProviderEvidence:
    """Preserve remote responsibility recorded before provider/slot projection."""
    from .retry_dispatch import RetryDispatchRepository

    try:
        handoffs = RetryDispatchRepository.read_for_issue(slots.repo_name, owner.number)
        retired = slots.retired_associations(owner) if handoffs else ()
    except Exception as exc:
        logger.debug(f"Cannot read retained retry ownership for {owner.key}: {exc}")
        return _RetryProviderEvidence(collection_reasons=(RetirementCollectionReason(CollectionReasonKind.UNAVAILABLE_EVIDENCE, "retry-dispatch-store"),))

    sessions: Dict[Tuple[str, str], ProviderSessionObservation] = {}
    reasons: List[RetirementCollectionReason] = []
    for handoff in handoffs:
        bindings = []
        # A failed/local successor says nothing about its captured predecessor.
        if handoff.predecessor_provider is not None or handoff.predecessor_task_id is not None:
            bindings.append((handoff.predecessor_provider, handoff.predecessor_task_id, "predecessor"))
        if handoff.route != "local" and handoff.outcome != "definitely-not-started":
            bindings.append((handoff.route, handoff.external_id, "dispatch"))
        for provider, session_id, source in bindings:
            boundary = f"retry-{source}:{handoff.request_id}"
            if not provider or not session_id:
                reasons.append(RetirementCollectionReason(CollectionReasonKind.UNAVAILABLE_EVIDENCE, boundary, provider or "unknown"))
                continue
            if any(record.repository == slots.repo_name and (source == "predecessor" or record.generation == handoff.generation) and session_id in record.provider_sessions for record in retired):
                continue
            sessions[(provider, session_id)] = ProviderSessionObservation(session_id, provider, SessionTerminalState.UNKNOWN)
    return _RetryProviderEvidence(tuple(sessions.values()), tuple(reasons))


def _resolve_provider_session_ownership(
    owner: ImplementationOwner,
    slots: ImplementationSlotRepository,
    cloud_manager: Optional[Any],
    cloud_run_store: Optional[Any],
    expected_repo: str,
    cloud_provider_stores_available: bool = True,
) -> _ProviderOwnershipResolution:
    """Resolve all provider sessions positively attributed to *owner* (REQ-004).

    Uses durable launch/provider bindings from CloudManager and CloudRun,
    corroborated by repository/source context. Does not guess from numeric
    session IDs or PR URLs.
    """
    resolution = _ProviderOwnershipResolution()

    # 1. Slot's own provider_sessions list
    with slots._state_lock():
        record = slots._read().get(owner.key, {})
    stored_sessions_raw = record.get("provider_sessions", [])
    if not isinstance(stored_sessions_raw, list):
        resolution.blocked = True
        resolution.blocked_reason = "Cannot parse stored provider_sessions"
        resolution.collection_reason = RetirementCollectionReason(CollectionReasonKind.UNAVAILABLE_EVIDENCE, "slot-provider-sessions")
        return resolution

    for sid in stored_sessions_raw:
        if not isinstance(sid, str) or not sid:
            resolution.blocked = True
            resolution.blocked_reason = f"Invalid session id in slot store: {sid!r}"
            resolution.collection_reason = RetirementCollectionReason(CollectionReasonKind.AMBIGUOUS_ATTRIBUTION, "slot-provider-sessions")
            return resolution

    slot_sessions: List[str] = list(stored_sessions_raw)
    retry_evidence = _read_retry_provider_evidence(owner, slots)
    resolution.retry_sessions = retry_evidence.sessions
    for session in retry_evidence.sessions:
        if session.session_id not in slot_sessions:
            slot_sessions.append(session.session_id)
    resolution.attributed_sessions = list(slot_sessions)
    if retry_evidence.collection_reasons:
        resolution.blocked = True
        resolution.blocked_reason = "Retained retry ownership is unavailable"
        resolution.collection_reason = retry_evidence.collection_reasons[0]
    for session in retry_evidence.sessions:
        if not resolution.blocked:
            resolution.blocked = True
            resolution.blocked_reason = f"Unsupported retry provider {session.provider!r} for owner {owner.key}"
            resolution.collection_reason = RetirementCollectionReason(CollectionReasonKind.UNSUPPORTED_PROVIDER, f"retry-dispatch-binding:{session.session_id}", session.provider)

    if not cloud_provider_stores_available:
        resolution.blocked = True
        resolution.blocked_reason = "Cloud provider stores were unavailable during due-check setup"
        resolution.collection_reason = RetirementCollectionReason(
            CollectionReasonKind.UNAVAILABLE_EVIDENCE,
            "cloud-provider-store-setup",
        )
        return resolution

    # 2. CloudManager binding
    cm_session: Optional[str] = None
    if cloud_manager is not None:
        try:
            binding = cloud_manager.get_binding(owner.number)
            if binding is not None:
                if binding.task_id:
                    resolution.attributed_providers[binding.task_id] = binding.provider or "unknown"
                    if binding.task_id not in resolution.attributed_sessions:
                        resolution.attributed_sessions.append(binding.task_id)
                if binding.provider and not resolution.blocked:
                    # Remote provider: blocks this early-release path (REQ-004)
                    resolution.blocked = True
                    resolution.blocked_reason = f"Unsupported provider {binding.provider!r} in CloudManager " f"for owner {owner.key}"
                    resolution.collection_reason = RetirementCollectionReason(CollectionReasonKind.UNSUPPORTED_PROVIDER, "cloud-manager-binding", str(binding.provider))
                if binding.task_id:
                    cm_session = binding.task_id
        except Exception as exc:
            resolution.blocked = True
            resolution.blocked_reason = f"Cannot read CloudManager for owner {owner.key}: {exc}"
            resolution.collection_reason = RetirementCollectionReason(CollectionReasonKind.UNAVAILABLE_EVIDENCE, "cloud-manager-binding")
            return resolution

    # 3. CloudRun records (remote provider detection)
    if cloud_run_store is not None:
        try:
            runs = _get_cloud_runs_for_issue(cloud_run_store, expected_repo, owner.number)
            for run in runs:
                provider = getattr(run, "provider", "") or ""
                task_id = getattr(run, "task_id", "") or ""
                if task_id:
                    resolution.attributed_providers[task_id] = provider or "unknown"
                    if task_id not in resolution.attributed_sessions:
                        resolution.attributed_sessions.append(task_id)
                if provider and not resolution.blocked:
                    resolution.blocked = True
                    resolution.blocked_reason = f"Remote provider {provider!r} found in CloudRun " f"for owner {owner.key}"
                    resolution.collection_reason = RetirementCollectionReason(CollectionReasonKind.UNSUPPORTED_PROVIDER, "cloud-run-provider", str(provider))
                # Include pending CloudRun sessions not yet in slot's session array
                if task_id and task_id not in slot_sessions:
                    slot_sessions.append(task_id)
        except Exception as exc:
            resolution.blocked = True
            resolution.blocked_reason = f"Cannot read CloudRun store for owner {owner.key}: {exc}"
            resolution.collection_reason = RetirementCollectionReason(CollectionReasonKind.UNAVAILABLE_EVIDENCE, "cloud-run-store")
            return resolution

    # Merge slot sessions and CloudManager session
    all_sessions: List[str] = list(slot_sessions)
    if cm_session and cm_session not in all_sessions:
        all_sessions.append(cm_session)

    resolution.attributed_sessions = all_sessions
    return resolution


def _get_cloud_runs_for_issue(cloud_run_store: Any, repo_name: str, issue_number: int) -> List[Any]:
    """Return CloudRun records for an issue using CloudRunRepository's real API.

    ``CloudRunRepository`` (see ``cloud_run.py``) exposes ``list_for_issue``
    (issue-scoped, preferred) and ``list_all`` — there is no
    ``get_runs_for_issue``/``list_runs`` method on the real class. Calling a
    nonexistent method would silently return an empty list via ``getattr``
    and make accepted/unresolved provider work recorded only in CloudRunRepository
    invisible to retirement evidence (REQ-004).
    """
    issue_getter = getattr(cloud_run_store, "list_for_issue", None)
    if callable(issue_getter):
        return list(issue_getter(issue_number) or [])
    # Fall back to the full listing only when the issue-scoped API is absent.
    lister = getattr(cloud_run_store, "list_all", None)
    if callable(lister):
        return [r for r in (lister() or []) if getattr(r, "issue_number", None) == issue_number]
    return []


def _observe_local_executions(
    slots: ImplementationSlotRepository,
    owner: ImplementationOwner,
) -> List[LocalExecutionObservation]:
    """Observe liveness of all local executions recorded for *owner* (REQ-010).

    Uses process-identity-aware dead-execution classification. A process whose
    identity cannot be conclusively classified as ended is UNKNOWN.
    """
    with slots._state_lock():
        record = slots._read().get(owner.key, {})
    stored_executions = record.get("executions", [])
    if not isinstance(stored_executions, list):
        return []

    observations: List[LocalExecutionObservation] = []
    for exec_entry in stored_executions:
        if not isinstance(exec_entry, dict):
            continue
        exec_id = exec_entry.get("id")
        if not isinstance(exec_id, str) or not exec_id:
            continue

        state = _classify_execution_liveness(exec_entry)
        observations.append(LocalExecutionObservation(execution_id=exec_id, state=state))

    return observations


def _classify_execution_liveness(
    exec_entry: Dict[str, Any],
) -> ExecutionTerminalState:
    """Classify one execution record's liveness (REQ-010).

    Process-identity-aware: uses boot_id + start_ticks stored during admission
    to distinguish a dead PID from a reused PID on the same machine.
    """
    pid = exec_entry.get("pid")
    boot_id = exec_entry.get("boot_id")
    process_start_ticks = exec_entry.get("process_start_ticks")

    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        # No PID recorded — cannot determine liveness
        return ExecutionTerminalState.UNKNOWN

    if not _pid_exists(pid):
        return ExecutionTerminalState.ENDED

    # PID exists — check identity to distinguish reuse
    if boot_id is not None or process_start_ticks is not None:
        current_identity = _read_process_identity(pid)
        if current_identity is None:
            # Cannot read current process identity — uncertain
            return ExecutionTerminalState.UNKNOWN
        if boot_id is not None and current_identity.get("boot_id") != boot_id:
            return ExecutionTerminalState.ENDED
        if process_start_ticks is not None and current_identity.get("start_ticks") != process_start_ticks:
            return ExecutionTerminalState.ENDED
        # Identity matches — process is genuinely running
        return ExecutionTerminalState.LIVE

    # PID exists but no stored identity to compare against — uncertain
    return ExecutionTerminalState.UNKNOWN


def _pid_exists(pid: int) -> bool:
    """Return True if *pid* exists in the OS process table."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # Process exists but we cannot signal it
    except Exception:
        return False


def _read_process_identity(pid: int) -> Optional[Dict[str, Any]]:
    """Read current process identity fields for *pid*, or None if unreadable."""
    try:
        stat_path = f"/proc/{pid}/stat"
        with open(stat_path, "r", encoding="utf-8") as f:
            content = f.read()
        # starttime is field 22 (0-indexed 21) in /proc/PID/stat
        parts = content.split()
        if len(parts) >= 22:
            start_ticks = int(parts[21])
        else:
            return None
        boot_id = _read_boot_id()
        return {"start_ticks": start_ticks, "boot_id": boot_id}
    except Exception:
        return None


def _read_boot_id() -> Optional[str]:
    """Read the system boot_id from /proc/sys/kernel/random/boot_id."""
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Main entry point — REQ-001
# ---------------------------------------------------------------------------


def collect_retirement_observation(
    owner: ImplementationOwner,
    slots: ImplementationSlotRepository,
    github_client: Any,
    cloud_manager: Optional[Any] = None,
    cloud_run_store: Optional[Any] = None,
    cloud_provider_stores_available: bool = True,
    *,
    check_standalone_pause: bool = False,
) -> Optional[ImplementationRetirementObservation]:
    """Derive an authoritative ImplementationRetirementObservation for *owner*.

    Returns None when the owner is not in scope (not active, or not an
    Issue-owned slot eligible for PR-backed retirement).

    The caller must evaluate the returned observation with
    ``evaluate_retirement_predicate`` (or pass it to ``retire_implementation_slot``)
    before acting on it. This function only collects evidence; it does not
    commit any state.

    REQ-001: identifies repository, owner, incarnation, activity_revision,
    complete PR/session membership, local execution evidence, and continuing
    obligations. Missing required evidence produces UNKNOWN, not empty sets.
    """
    if owner.kind != "issue" and not (check_standalone_pause and owner.kind == "pr"):
        return None

    # Read live slot state
    with slots._state_lock():
        records = slots._read()
        record = records.get(owner.key)
    if record is None:
        return None

    incarnation = record.get("incarnation")
    if not isinstance(incarnation, str) or not incarnation:
        return None
    activity_revision = record.get("activity_revision")
    if activity_revision is None or isinstance(activity_revision, bool) or not isinstance(activity_revision, int):
        return None

    expected_repo = slots.repo_name

    if owner.kind == "pr":
        # Standalone owners have no source Issue/provider-reconstruction authority.
        # Only a purely local, idle reservation can yield capacity here.
        pr = _observe_pr(github_client, expected_repo, owner.number)
        if pr.is_terminal or pr.pending is False:
            return None
        reasons: tuple[RetirementCollectionReason, ...] = ()
        if record.get("provider_sessions") or "codex_work_accounting" in record:
            reasons = (RetirementCollectionReason(CollectionReasonKind.UNAVAILABLE_EVIDENCE, "standalone-provider-work"),)
        return ImplementationRetirementObservation(
            expected_repo,
            owner,
            incarnation,
            activity_revision,
            (pr,),
            local_executions=tuple(_observe_local_executions(slots, owner)),
            continuing_obligations=_read_continuing_obligations(record),
            collection_reasons=reasons,
        )

    # Check for unsupported provider conditions (REQ-004)
    resolution = _resolve_provider_session_ownership(
        owner,
        slots,
        cloud_manager,
        cloud_run_store,
        expected_repo,
        cloud_provider_stores_available,
    )
    if resolution.blocked:
        logger.debug(f"Provider ownership resolution blocked for {owner.key}: " f"{resolution.blocked_reason}")
        stored_prs = record.get("implementation_prs", [])
        known_prs = tuple(ImplementationPRObservation(number, PRTerminalState.UNKNOWN) for number in stored_prs if isinstance(number, int) and not isinstance(number, bool) and number > 0) if isinstance(stored_prs, list) else ()
        reason = resolution.collection_reason or RetirementCollectionReason(CollectionReasonKind.AMBIGUOUS_ATTRIBUTION, "provider-ownership")
        known_sessions = (
            tuple(
                ProviderSessionObservation(
                    session_id=session_id,
                    provider=resolution.attributed_providers.get(session_id, reason.provider or "unknown"),
                    state=SessionTerminalState.UNKNOWN,
                )
                for session_id in resolution.attributed_sessions
                if session_id not in {session.session_id for session in resolution.retry_sessions}
            )
            + resolution.retry_sessions
        )
        return ImplementationRetirementObservation(
            repository=expected_repo,
            owner=owner,
            reservation_incarnation=incarnation,
            activity_revision=activity_revision,
            implementation_prs=known_prs,
            provider_sessions=known_sessions,
            local_executions=tuple(_observe_local_executions(slots, owner)),
            continuing_obligations=_read_continuing_obligations(record),
            collection_reasons=(reason,),
        )

    attributed_sessions = resolution.attributed_sessions

    # Build PR candidate set (REQ-002)
    candidate_set = _build_pr_candidate_set(owner, slots, github_client, expected_repo)
    session_collection_reasons = list(
        RetirementCollectionReason(
            CollectionReasonKind.UNAVAILABLE_EVIDENCE,
            f"provider-session:{session_id}",
            resolution.attributed_providers.get(session_id, "unknown"),
        )
        for session_id in attributed_sessions
    )

    # Observe each PR individually (REQ-003)
    pr_observations: List[ImplementationPRObservation] = []
    for pr_num in candidate_set.local_prs:
        obs = _observe_pr(github_client, expected_repo, pr_num)
        pr_observations.append(obs)

    # Contradicted PRs → UNKNOWN blocker (REQ-002)
    for pr_num in candidate_set.contradicted_prs:
        pr_observations.append(ImplementationPRObservation(pr_num, PRTerminalState.UNKNOWN))

    # Observe local executions (REQ-010)
    local_exec_observations = _observe_local_executions(slots, owner)

    # Continuing obligations (read from slot store — set by admission writers)
    obligations = _read_continuing_obligations(record)

    return ImplementationRetirementObservation(
        repository=expected_repo,
        owner=owner,
        reservation_incarnation=incarnation,
        activity_revision=activity_revision,
        implementation_prs=tuple(pr_observations),
        provider_sessions=tuple(ProviderSessionObservation(sid, resolution.attributed_providers.get(sid, "unknown"), SessionTerminalState.UNKNOWN) for sid in attributed_sessions),
        local_executions=tuple(local_exec_observations),
        continuing_obligations=obligations,
        collection_reasons=tuple(candidate_set.collection_reasons + session_collection_reasons),
    )


def _read_continuing_obligations(record: Dict[str, Any]) -> ContinuingObligations:
    """Read continuing-work obligations from a slot owner record."""
    # The slot store's boolean flags set by admission/dispatch writers
    has_unresolved = bool(record.get("submission_outcome_indeterminate", False))
    has_repair = bool(record.get("assigned_repair", False))
    has_replacement = bool(record.get("replacement_publication", False))
    has_retry_handoff = bool(record.get("admitted_retry_handoff", False))
    return ContinuingObligations(
        has_unresolved_submission=has_unresolved,
        has_assigned_repair=has_repair,
        has_replacement_publication=has_replacement,
        has_admitted_retry_handoff=has_retry_handoff,
    )


def _explicit_repo_field(pr_dict: Dict[str, Any], key: str) -> Optional[str]:
    """Extract an explicit (non-URL-derived) repository full_name field.

    Reads ``repository.full_name``/``repository.name`` when *key* is
    "repository", or ``base.repo.full_name``/``base.repo.name`` when *key*
    is "base" — kept as a distinct signal from any url/html_url-derived
    identity so the two can be cross-validated (Issue #2284 REQ-002).
    """
    val = pr_dict.get(key)
    if key == "base" and isinstance(val, dict):
        val = val.get("repo")
    if isinstance(val, dict):
        full_name = val.get("full_name") or val.get("name")
        if isinstance(full_name, str) and full_name:
            return full_name
    return None


def _extract_repo_from_pr_dict(pr_dict: Dict[str, Any]) -> Optional[str]:
    """Extract repository full_name from a PR API response dict, if present."""
    repo_name = _explicit_repo_field(pr_dict, "repository") or _explicit_repo_field(pr_dict, "base")
    if repo_name is not None:
        return repo_name
    url = pr_dict.get("url") or pr_dict.get("html_url")
    if isinstance(url, str):
        _, repo_name = _parse_github_pr_url(url)
        return repo_name
    return None


def _parse_github_pr_url(url: str) -> Tuple[Optional[int], Optional[str]]:
    """Strictly parse a GitHub PR URL into (pr_number, repo_full_name).

    Accepts only ``https://github.com/<owner>/<repo>/pull/<positive-decimal>``
    (host matched exactly, case-insensitively), with no user-info and no
    non-default port; a trailing slash, query string, or fragment does not
    change identity. Rejects host look-alikes (e.g. a "github.com" substring
    embedded in a different host or path), extra path segments, and
    boolean/zero/negative-shaped numbers — a partial/loose match must never
    authorize a PR identity (Issue #2284 REQ-002).
    """
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None, None

    if parsed.scheme.lower() != "https":
        return None, None
    if parsed.username is not None or parsed.password is not None:
        return None, None
    hostname = parsed.hostname
    if hostname is None or hostname.lower() != "github.com":
        return None, None
    if parsed.port is not None and parsed.port != 443:
        return None, None

    m = re.fullmatch(r"/([^/]+)/([^/]+)/pull/(\d+)/?", parsed.path)
    if not m:
        return None, None

    owner, repo, number_str = m.group(1), m.group(2), m.group(3)
    try:
        number = int(number_str)
    except ValueError:
        return None, None
    if number <= 0:
        return None, None
    return number, f"{owner}/{repo}"
