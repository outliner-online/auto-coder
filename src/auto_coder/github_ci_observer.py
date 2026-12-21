"""Phase-scoped GitHub Actions observation adapter.

The adapter is deliberately read-only.  Policy effects (notably deployment
approval) consume its immutable output at a separate boundary.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import wraps
from typing import TYPE_CHECKING, Any, Callable, Iterator, TypeVar
from uuid import uuid4

from .ci_advisory_workflows import associated_actions_run_id, is_advisory_ci_run
from .ci_observation import (
    CheckExecutionIdentity,
    CheckObservation,
    CIConclusion,
    CIObservationSnapshot,
    NativeCheckRun,
    ObservationAvailability,
    ObservationRequest,
    ObservationSubject,
    WorkflowExecutionIdentity,
    WorkflowObservation,
)
from .ci_ready import ci_ready_enabled
from .logger_config import get_logger
from .util.github_request_outcome import GitHubRequestError

if TYPE_CHECKING:
    from .entity_invalidation import CIWebhookDelivery

_Key = tuple[str, str, int, str, str]

logger = get_logger(__name__)
T = TypeVar("T")
_PAGE_SIZE = 100


def _conclusion(status: str, conclusion: object) -> CIConclusion:
    if status.lower() in {"queued", "pending", "in_progress", "waiting", "requested"}:
        return CIConclusion.PENDING
    value = str(conclusion or "unknown").lower()
    aliases = {"failure": CIConclusion.FAILURE, "failed": CIConclusion.FAILURE, "timed_out": CIConclusion.TIMED_OUT}
    try:
        return aliases.get(value, CIConclusion(value))
    except ValueError:
        return CIConclusion.UNKNOWN


@dataclass
class _Phase:
    identity: str = field(default_factory=lambda: str(uuid4()))
    epoch: int = 0
    epochs: dict[_Key, int] = field(default_factory=dict)
    cache: dict[_Key, CIObservationSnapshot] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)


_local = threading.local()
_active_phases: list[_Phase] = []
_active_phases_lock = threading.Lock()
_ci_authority_barrier = threading.RLock()
_approval_guard = threading.Lock()
_approval_locks: dict[tuple[str, int], threading.Lock] = {}
_confirmed_approvals: set[tuple[str, int, int, tuple[int, ...], str]] = set()
_indeterminate_approvals: set[tuple[str, int, int, tuple[int, ...], str]] = set()


@contextmanager
def ci_read_phase(reason: str = "read-only") -> Iterator[None]:
    """Share exact observations only for the lifetime of this read-only phase."""
    previous = getattr(_local, "phase", None)
    phase = _Phase()
    with _active_phases_lock:
        _active_phases.append(phase)
    _local.phase = phase
    logger.debug(f"CI observation phase={phase.identity} epoch=0 reason={reason} started")
    try:
        yield
    finally:
        _local.phase = previous
        with _active_phases_lock:
            phase.cache.clear()
            if phase in _active_phases:
                _active_phases.remove(phase)
        logger.debug(f"CI observation phase={phase.identity} ended")


def ci_read_phase_method(function: Callable[..., T]) -> Callable[..., T]:
    """Bind a controller method to one observation phase."""

    @wraps(function)
    def wrapped(*args: object, **kwargs: object) -> T:
        with ci_read_phase(function.__name__):
            return function(*args, **kwargs)

    return wrapped


def end_ci_read_phase(reason: str) -> None:
    """Fence reuse before mutations, governor waits, or external work."""
    phase = getattr(_local, "phase", None)
    if phase is not None:
        with phase.lock, _active_phases_lock:
            phase.epochs.clear()
            phase.epoch += 1
            phase.cache.clear()
            logger.debug(f"CI observation phase={phase.identity} epoch={phase.epoch} fenced reason={reason}")


def _affected(key: _Key, delivery: CIWebhookDelivery) -> bool:
    _, repository, number, head, _ = key
    if repository and delivery.repository and repository.casefold() != delivery.repository.casefold():
        return False
    # Either identity can establish relevance. Without a head we cannot
    # exclude another PR sharing the same commit.
    if not number or number in delivery.pull_request_numbers or not delivery.head_sha:
        return True
    if not re.fullmatch(r"[0-9a-fA-F]{40}", delivery.head_sha) or not re.fullmatch(r"[0-9a-fA-F]{40}", head):
        return True
    return head.casefold() == delivery.head_sha.casefold()


def fence_active_ci_observations(reason: str, delivery: CIWebhookDelivery | None = None) -> None:
    """Fence registered reads without waiting for their network requests."""
    with _active_phases_lock:
        for phase in _active_phases:
            keys = [key for key in phase.epochs if delivery is None or _affected(key, delivery)]
            if phase.epochs and not keys:
                continue
            # Unscoped effect guards also check the phase-wide counter.
            phase.epoch += 1
            for key in keys:
                phase.epochs[key] = phase.epoch
                phase.cache.pop(key, None)
            logger.debug(f"CI observation phase={phase.identity} epoch={phase.epoch} fenced reason={reason}")


def accept_and_fence_ci_delivery(accept: Callable[[], bool], reason: str, delivery: CIWebhookDelivery | None = None) -> bool:
    """Atomically persist CI knowledge and fence merge-decision authority."""
    with _ci_authority_barrier:
        accepted = accept()
        if accepted:
            fence_active_ci_observations(reason, delivery)
        return accepted


@contextmanager
def ci_effect_authority() -> Iterator[Callable[[], bool]]:
    """Fence final CI effects, including invalidations during in-process reads."""
    with _ci_authority_barrier, ci_read_phase("ci-effect-authority"):
        phase = _local.phase
        yield lambda: phase.epoch == 0


@contextmanager
def ci_observation_merge_authority(snapshot: CIObservationSnapshot) -> Iterator[bool]:
    """Prevent accepted CI invalidation between authority proof and merge."""
    with _ci_authority_barrier:
        yield is_current_ci_observation(snapshot)


def has_ci_read_phase() -> bool:
    """Distinguish unscoped entry from evidence fenced in a caller phase."""
    return getattr(_local, "phase", None) is not None


def is_current_ci_observation(snapshot: CIObservationSnapshot) -> bool:
    """Return whether a snapshot still has authority in the active read phase."""
    phase = getattr(_local, "phase", None)
    if phase is None:
        return False
    with _active_phases_lock:
        return any(cached is snapshot and snapshot.invalidation_epoch == phase.epochs[key] for key, cached in phase.cache.items())


def _check_retrieval_executions(runs: list[dict[str, object]], checks: list[dict[str, object]], repository: str, head_sha: str) -> dict[int, WorkflowExecutionIdentity]:
    """Corroborate first-attempt retrieval ties from the existing complete lists.

    A suite may survive reruns. Without independent attempt evidence a check
    cannot be assigned to a rerun, even when its suite and run URL still match.
    This metadata must never populate the check's gate/repair execution identity.
    """
    by_suite: dict[int, list[dict[str, object]]] = {}
    run_counts: dict[int, int] = {}
    check_counts: dict[int, int] = {}
    for run in runs:
        run_id, suite_id = run.get("id"), run.get("check_suite_id")
        if type(run_id) is int:
            run_counts[run_id] = run_counts.get(run_id, 0) + 1
        if type(suite_id) is int and suite_id > 0:
            by_suite.setdefault(suite_id, []).append(run)
    for check in checks:
        check_id = check.get("id")
        if type(check_id) is int:
            check_counts[check_id] = check_counts.get(check_id, 0) + 1
    associated: dict[int, WorkflowExecutionIdentity] = {}
    for check in checks:
        check_id, app, suite = check.get("id"), check.get("app"), check.get("check_suite")
        if type(check_id) is not int or check_id <= 0 or check_counts[check_id] != 1 or check.get("head_sha") != head_sha:
            continue
        # GitHub.com's native Actions App ID and slug, not a display name or
        # an arbitrary App copying an Actions-looking job URL.
        if not isinstance(app, dict) or type(app.get("id")) is not int or app.get("id") != 15368 or app.get("slug") != "github-actions":
            continue
        suite_id = suite.get("id") if isinstance(suite, dict) else None
        if type(suite_id) is not int or len(by_suite.get(suite_id, [])) != 1:
            continue
        run = by_suite[suite_id][0]
        run_id, workflow_id = run.get("id"), run.get("workflow_id")
        if type(run_id) is not int or run_id <= 0 or run_counts[run_id] != 1 or type(workflow_id) is not int or workflow_id <= 0:
            continue
        native_repo = run.get("repository")
        if not isinstance(native_repo, dict) or native_repo.get("full_name") != repository or run.get("head_sha") != head_sha:
            continue
        if type(run.get("run_attempt")) is not int or run.get("run_attempt") != 1:
            continue
        if "run_attempt" in check and (type(check["run_attempt"]) is not int or check["run_attempt"] != 1):
            continue
        details = check.get("details_url")
        if not isinstance(details, str) or re.fullmatch(rf"https://github\.com/{re.escape(repository)}/actions/runs/{run_id}/job/{check_id}", details) is None:
            continue
        if "html_url" in check and check["html_url"] != details:
            continue
        associated[check_id] = WorkflowExecutionIdentity(str(workflow_id), str(run_id), 1)
    return associated


def read_revision_ci_facts(api: Any, repository: str, head_sha: str, *, retrieval: dict[CheckExecutionIdentity, WorkflowExecutionIdentity] | None = None, native_checks: list[NativeCheckRun] | None = None) -> list[CheckObservation | WorkflowObservation]:
    """Read all native workflow and check facts for one immutable commit, including branch-only work."""
    owner, repo = repository.split("/", 1)
    facts: list[CheckObservation | WorkflowObservation] = []
    # Fetch complete workflow provenance before admitting check-run facts.
    # A diagnostic's associated job check is not an independent gate.
    advisory_run_ids: set[int] = set()
    deferred_checks: list[dict[str, object]] = []
    native_runs: list[dict[str, object]] = []
    for source, operation, field_name in (
        ("workflows", api.actions.list_workflow_runs_for_repo, "workflow_runs"),  # type: ignore[attr-defined]
        ("checks", api.checks.list_for_ref, "check_runs"),  # type: ignore[attr-defined]
    ):
        page = 1
        expected_count = None
        observed_count = 0
        while True:
            kwargs = {"ref": head_sha} if source == "checks" else {"head_sha": head_sha}
            payload = operation(owner, repo, per_page=_PAGE_SIZE, page=page, **kwargs)
            if not isinstance(payload, dict) or not isinstance(payload.get(field_name), Sequence) or isinstance(payload[field_name], (str, bytes)):
                raise ValueError(f"malformed {source} page {page}")
            entries = payload[field_name]
            count = payload.get("total_count")
            if count is not None and (type(count) is not int or count < 0 or (expected_count is not None and count != expected_count)):
                raise ValueError(f"Inconsistent native {source} count")
            expected_count = count if count is not None else expected_count
            observed_count += len(entries)
            for item in entries:
                if not isinstance(item, dict) or item.get("head_sha") != head_sha:
                    raise ValueError(f"malformed or mismatched {source} identity")
                if source == "workflows":
                    if retrieval is not None:
                        native_runs.append(item)
                    workflow_path = str(item.get("path") or "").split("@", 1)[0]
                    if is_advisory_ci_run(item):
                        if isinstance(item.get("id"), int):
                            advisory_run_ids.add(item["id"])
                        continue
                    run_id, workflow_id, attempt = item.get("id"), item.get("workflow_id"), item.get("run_attempt")
                    if not run_id or not workflow_id or not isinstance(attempt, int) or attempt <= 0:
                        raise ValueError("workflow run lacks id/workflow_id/run_attempt")
                    explicit_targets = item.get("executed_test_targets")
                    successful_targets = tuple(target for target in explicit_targets if isinstance(target, str)) if isinstance(explicit_targets, list) else ()
                    facts.append(
                        WorkflowObservation(
                            WorkflowExecutionIdentity(str(workflow_id), str(run_id), attempt),
                            _conclusion(str(item.get("status") or ""), item.get("conclusion")),
                            str(item.get("name") or ""),
                            str(item.get("status") or "").lower() == "waiting",
                            workflow_path,
                            successful_targets,
                            completed_dispatch=item.get("event") == "workflow_dispatch" and item.get("status") == "completed",
                        )
                    )
                else:
                    deferred_checks.append(item)
            if len(entries) < _PAGE_SIZE:
                if expected_count is not None and observed_count != expected_count:
                    raise ValueError(f"Incomplete native {source} listing")
                break
            page += 1
    retrieval_executions = _check_retrieval_executions(native_runs, deferred_checks, repository, head_sha) if retrieval is not None else {}
    for item in deferred_checks:
        if associated_actions_run_id(item, repository) in advisory_run_ids:
            continue
        check_id = item.get("id")
        app = item.get("app")
        app_id = app.get("id") if isinstance(app, dict) else None
        if not check_id or not app_id:
            raise ValueError("check run lacks check/app identity")
        identity = CheckExecutionIdentity(str(app_id), str(check_id))
        if native_checks is not None:
            name, status, conclusion = item.get("name"), item.get("status"), item.get("conclusion")
            if type(check_id) is int and check_id > 0 and type(app_id) is int and app_id > 0 and isinstance(name, str) and isinstance(status, str) and isinstance(conclusion, str):
                details, slug = item.get("details_url"), app.get("slug") if isinstance(app, dict) else None
                native_checks.append(NativeCheckRun(check_id, app_id, name, status, conclusion, details if isinstance(details, str) else None, slug if isinstance(slug, str) else None))
        if retrieval is not None and type(check_id) is int and check_id in retrieval_executions:
            retrieval[identity] = retrieval_executions[check_id]
        facts.append(CheckObservation(identity, _conclusion(str(item.get("status") or ""), item.get("conclusion")), str(item.get("name") or "")))
    return facts


def observe_ci(api: Any, authority_key: str, repository: str, pr_number: int, head_sha: str, api_origin: str = "https://api.github.com") -> CIObservationSnapshot:
    """Read every targeted checks/runs page and return fail-closed facts."""
    if hasattr(api, "headers") and isinstance(api.headers, dict):
        api.headers.setdefault("Cache-Control", "no-cache")
    phase = getattr(_local, "phase", None) or _Phase()
    credential = authority_key
    key = (api_origin, repository, pr_number, head_sha, credential)
    subject = ObservationSubject(api_origin, repository, pr_number, head_sha)
    request = ObservationRequest("github-actions", f"checks+workflows;head={head_sha};per_page={_PAGE_SIZE};auth={credential}")
    with phase.lock:  # also coalesces overlapping identical reads
        with _active_phases_lock:
            captured_epoch = phase.epochs.setdefault(key, phase.epoch)
            cached = phase.cache.get(key)
        if cached is not None:
            logger.debug(f"CI observation cycle={cached.cycle_id} epoch={cached.invalidation_epoch} repo={repository} pr={pr_number} head={head_sha} availability={cached.availability.value} reason=phase-reuse")
            return cached
        cycle = str(uuid4())
        facts: list[CheckObservation | WorkflowObservation] = []
        try:
            retrieval: dict[CheckExecutionIdentity, WorkflowExecutionIdentity] = {}
            native_checks: list[NativeCheckRun] | None = [] if ci_ready_enabled() else None
            facts = read_revision_ci_facts(api, repository, head_sha, retrieval=retrieval, native_checks=native_checks)
            availability = ObservationAvailability.KNOWN if facts else ObservationAvailability.KNOWN_EMPTY
            snapshot = CIObservationSnapshot(subject, request, cycle, captured_epoch, availability, tuple(facts), retrieval_executions=tuple(retrieval.items()), native_checks=tuple(native_checks) if native_checks is not None else None)
        except GitHubRequestError as exc:
            classification = getattr(getattr(exc, "outcome", None), "classification", None)
            availability = ObservationAvailability.THROTTLED if str(getattr(classification, "value", classification)) in {"throttled", "forbidden", "authentication"} else ObservationAvailability.UNAVAILABLE
            snapshot = CIObservationSnapshot(subject, request, cycle, captured_epoch, availability, unavailable_reason=f"GitHub CI request failed ({availability.value})")
        except Exception as exc:
            snapshot = CIObservationSnapshot(subject, request, cycle, captured_epoch, ObservationAvailability.PARTIAL, unavailable_reason=str(exc))
        with _active_phases_lock:
            if captured_epoch != phase.epochs.get(key):
                snapshot = CIObservationSnapshot(subject, request, cycle, captured_epoch, ObservationAvailability.SUPERSEDED, unavailable_reason="completion was fenced by newer webhook evidence", diagnostic_facts=snapshot.facts or snapshot.diagnostic_facts)
            else:
                phase.cache[key] = snapshot
        logger.debug(f"CI observation cycle={cycle} epoch={phase.epoch} repo={repository} pr={pr_number} head={head_sha} availability={snapshot.availability.value} reason=network-fetch")
        return snapshot


def approve_waiting_deployment(api: Any, authority_key: str, repository: str, run_id: int, run_attempt: int, head_sha: str, *, new_effect_allowed: Callable[[], bool] | None = None) -> bool | None:
    """Freshly revalidate and approve one authoritative waiting execution."""
    owner, repo = repository.split("/", 1)
    credential = authority_key
    lock_key = (repository, run_id)
    with _approval_guard:
        lock = _approval_locks.setdefault(lock_key, threading.Lock())
    with lock:
        try:
            run = api.actions.get_workflow_run(owner, repo, run_id)
            if not isinstance(run, dict) or run.get("id") != run_id or run.get("run_attempt") != run_attempt or run.get("head_sha") != head_sha or run.get("status") != "waiting":
                return False
            pending = api.actions.get_pending_deployments_for_run(owner, repo, run_id)
            if not isinstance(pending, list):
                return None
            try:
                environment_ids = tuple(sorted({int(item["environment"]["id"]) for item in pending}))
            except (KeyError, TypeError, ValueError):
                return None
            if not environment_ids:
                return False
            identity = (repository, run_id, run_attempt, environment_ids, credential)
            if identity in _confirmed_approvals:
                return True
            if identity in _indeterminate_approvals:
                return None
            if new_effect_allowed is not None and not new_effect_allowed():
                return False
            try:
                api.actions.review_pending_deployments_for_run(owner, repo, run_id, environment_ids=list(environment_ids), state="approved", comment="Auto-approved by Auto-Coder")
            except Exception:
                _indeterminate_approvals.add(identity)
                return None
            _confirmed_approvals.add(identity)
            return True
        except Exception:
            return None
