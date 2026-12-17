"""Phase-scoped GitHub Actions observation adapter.

The adapter is deliberately read-only.  Policy effects (notably deployment
approval) consume its immutable output at a separate boundary.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Callable, Iterator, TypeVar
from uuid import uuid4

from .ci_advisory_workflows import associated_actions_run_id, is_advisory_ci_run
from .ci_observation import (
    CheckExecutionIdentity,
    CheckObservation,
    CIConclusion,
    CIObservationSnapshot,
    ObservationAvailability,
    ObservationRequest,
    ObservationSubject,
    WorkflowExecutionIdentity,
    WorkflowObservation,
)
from .logger_config import get_logger
from .util.github_request_outcome import GitHubRequestError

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
    cache: dict[tuple[str, str, int, str, str], CIObservationSnapshot] = field(default_factory=dict)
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
        phase.cache.clear()
        _local.phase = previous
        with _active_phases_lock:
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
        with phase.lock:
            phase.epoch += 1
            phase.cache.clear()
            logger.debug(f"CI observation phase={phase.identity} epoch={phase.epoch} fenced reason={reason}")


def fence_active_ci_observations(reason: str) -> None:
    """Fence reads immediately when durable webhook evidence is accepted."""
    with _active_phases_lock:
        phases = tuple(_active_phases)
    for phase in phases:
        # Do not acquire the phase's network-read lock: webhook intake must not
        # wait for (and thereby depend on) an outbound GitHub request. The GIL
        # makes this epoch assignment atomic; observe_ci compares its captured
        # value before making the result available.
        phase.epoch += 1
        phase.cache.clear()
        logger.debug(f"CI observation phase={phase.identity} epoch={phase.epoch} fenced reason={reason}")


def accept_and_fence_ci_delivery(accept: Callable[[], bool], reason: str) -> bool:
    """Atomically persist CI knowledge and fence merge-decision authority."""
    with _ci_authority_barrier:
        accepted = accept()
        if accepted:
            fence_active_ci_observations(reason)
        return accepted


@contextmanager
def ci_effect_authority() -> Iterator[None]:
    """Serialize a final CI effect validation with accepted webhook knowledge."""
    with _ci_authority_barrier:
        yield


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
    with phase.lock:
        return snapshot.invalidation_epoch == phase.epoch and any(cached is snapshot for cached in phase.cache.values())


def read_revision_ci_facts(api: Any, repository: str, head_sha: str) -> list[CheckObservation | WorkflowObservation]:
    """Read all native workflow and check facts for one immutable commit, including branch-only work."""
    owner, repo = repository.split("/", 1)
    facts: list[CheckObservation | WorkflowObservation] = []
    # Fetch complete workflow provenance before admitting check-run facts.
    # A diagnostic's associated job check is not an independent gate.
    advisory_run_ids: set[int] = set()
    deferred_checks: list[dict[str, Any]] = []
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
    for item in deferred_checks:
        if associated_actions_run_id(item, repository) in advisory_run_ids:
            continue
        check_id = item.get("id")
        app = item.get("app")
        app_id = app.get("id") if isinstance(app, dict) else None
        if not check_id or not app_id:
            raise ValueError("check run lacks check/app identity")
        facts.append(CheckObservation(CheckExecutionIdentity(str(app_id), str(check_id)), _conclusion(str(item.get("status") or ""), item.get("conclusion")), str(item.get("name") or "")))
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
        captured_epoch = phase.epoch
        cached = phase.cache.get(key)
        if cached is not None:
            logger.debug(f"CI observation cycle={cached.cycle_id} epoch={cached.invalidation_epoch} repo={repository} pr={pr_number} head={head_sha} availability={cached.availability.value} reason=phase-reuse")
            return cached
        cycle = str(uuid4())
        facts: list[CheckObservation | WorkflowObservation] = []
        try:
            facts = read_revision_ci_facts(api, repository, head_sha)
            availability = ObservationAvailability.KNOWN if facts else ObservationAvailability.KNOWN_EMPTY
            snapshot = CIObservationSnapshot(subject, request, cycle, captured_epoch, availability, tuple(facts))
        except GitHubRequestError as exc:
            classification = getattr(getattr(exc, "outcome", None), "classification", None)
            availability = ObservationAvailability.THROTTLED if str(getattr(classification, "value", classification)) in {"throttled", "forbidden", "authentication"} else ObservationAvailability.UNAVAILABLE
            snapshot = CIObservationSnapshot(subject, request, cycle, captured_epoch, availability, unavailable_reason=f"GitHub CI request failed ({availability.value})")
        except Exception as exc:
            snapshot = CIObservationSnapshot(subject, request, cycle, captured_epoch, ObservationAvailability.PARTIAL, unavailable_reason=str(exc))
        if captured_epoch != phase.epoch:
            snapshot = CIObservationSnapshot(subject, request, cycle, captured_epoch, ObservationAvailability.SUPERSEDED, unavailable_reason="completion was fenced by newer webhook evidence", diagnostic_facts=snapshot.facts or snapshot.diagnostic_facts)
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
