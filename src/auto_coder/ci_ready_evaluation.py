"""One worker-owned, webhook-scoped readiness decision. No controller authority."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone

from .ci_observation import CheckObservation, CIObservationSnapshot, NativeCheckRun, WorkflowObservation
from .ci_ready import Completion, ReadyBatch, ReadyEvent, ReadyTarget, ReadyVerdict
from .ci_ready_store import CIReadyStore
from .github_ci_observer import has_ci_read_phase, is_current_ci_observation
from .logger_config import get_logger
from .pr_progress_policy import CIEvidenceState, ProgressRoute, PRProgressDecision
from .specification_candidate_checks import RequiredCheckEvidence, pending_required_checks
from .util.gh_cache import GitHubClient

logger = get_logger(__name__)
_ACCEPTED = {"success", "neutral", "skipped"}


def completion_from_delivery(repository: str, delivery_id: str, kind: str, action: str | None, data: Mapping) -> Completion | None:
    """Retain only exact native check, Actions job-check or commit status links."""
    operation = data.get("id")
    if type(operation) is not int or not 0 < operation < 2**63:
        return None
    if kind == "status":
        context = data.get("context")
        if isinstance(context, str) and context.strip() and data.get("state") == "success":
            return Completion(delivery_id, kind, operation, context, None, "success")
        return None
    name, conclusion = data.get("name"), data.get("conclusion")
    if action != "completed" or data.get("status") != "completed" or not isinstance(name, str) or not name.strip() or not isinstance(conclusion, str) or conclusion not in _ACCEPTED:
        return None
    if kind == "check_run":
        app = data.get("app")
        publisher = app.get("id") if isinstance(app, Mapping) else None
        if type(publisher) is int and 0 < publisher < 2**63:
            return Completion(delivery_id, kind, operation, name, publisher, conclusion)
    if kind == "workflow_job":
        run, attempt, url = data.get("run_id"), data.get("run_attempt"), data.get("check_run_url")
        if type(run) is int and 0 < run < 2**63 and type(attempt) is int and 0 < attempt < 2**63 and isinstance(url, str):
            match = re.fullmatch(rf"https://api\.github\.com/repos/{re.escape(repository)}/check-runs/([1-9][0-9]{{0,18}})", url)
            if match and int(match[1]) < 2**63:
                return Completion(delivery_id, kind, int(match[1]), name, 15368, conclusion, run, attempt, operation)
    return None


def _matches_check(completion: Completion, check: NativeCheckRun, snapshot: CIObservationSnapshot) -> bool:
    if (completion.operation, completion.publisher, completion.context, completion.conclusion) != (check.check_id, check.app_id, check.name, check.conclusion):
        return False
    if completion.kind == "check_run":
        return True
    if completion.kind != "workflow_job" or check.app_id != 15368 or check.app_slug != "github-actions":
        return False
    # An explicit check_run_url identifies the operation. Corroborate the job
    # and newest attempt independently without using retrieval_executions.
    if check.details_url != f"https://github.com/{snapshot.subject.repository}/actions/runs/{completion.run_id}/job/{completion.job_id}":
        return False
    runs = [fact.execution for fact in snapshot.facts if isinstance(fact, WorkflowObservation) and fact.execution.run_id == str(completion.run_id)]
    return bool(runs) and len({run.workflow_id for run in runs}) == 1 and max(run.attempt or 0 for run in runs) == completion.run_attempt


def _qualifying_completion(completions: tuple[Completion, ...], checks: tuple[NativeCheckRun, ...], evidence: RequiredCheckEvidence) -> Completion | None:
    applicable: set[int] = set()
    contexts: set[str] = set()
    for context, publisher in evidence.requirements:
        matches = [check for check in checks if check.name == context and (publisher is None or check.app_id == publisher)]
        if len(matches) > 1:
            return None
        applicable.update(check.check_id for check in matches)
        if publisher is None:
            contexts.add(context.casefold())
    for completion in completions:
        if completion.kind == "status":
            key = completion.context.casefold()
            if key in contexts and (key, completion.operation) in evidence.successful_statuses:
                return completion
        elif completion.operation in applicable:
            return completion
    return None


class ReadinessEvaluation:
    """Reuse only the exact ordinary decision within this accepted batch."""

    def __init__(self, batch: ReadyBatch, current: Callable[[ReadyBatch], bool]) -> None:
        self.batch = batch
        self._current = current
        self._phase_bound = False
        self._examined: CIObservationSnapshot | None = None
        self._result: ReadyVerdict | None = None

    def decide(self, client: GitHubClient, progress: PRProgressDecision, snapshot: CIObservationSnapshot | None) -> ReadyVerdict | None:
        if progress.ci_state is not CIEvidenceState.PASSING or progress.route is not ProgressRoute.ENTER_REVIEW or not snapshot or not snapshot.complete or not snapshot.facts:
            return None
        target = self.batch.target
        if (snapshot.subject.repository, snapshot.subject.pr_number, snapshot.subject.head_sha) != (target.repository, target.pr_number, target.head_sha):
            return None
        try:
            if not self._current(self.batch) or ((self._phase_bound or has_ci_read_phase()) and not is_current_ci_observation(snapshot)):
                return None
            if self._examined is None:
                self._examined = snapshot
                self._phase_bound = has_ci_read_phase()
                self._result = self._evaluate(client, snapshot)
            if self._examined is snapshot and self._result and self._current(self.batch) and (not self._phase_bound or is_current_ci_observation(snapshot)):
                return self._result
        except Exception as exc:
            # This optional observation never diverts the ordinary worker route.
            logger.warning("CI readiness evaluation unavailable for {}#{} ({})", target.repository, target.pr_number, type(exc).__name__)
        return None

    def _evaluate(self, client: GitHubClient, snapshot: CIObservationSnapshot) -> ReadyVerdict | None:
        target, checks = self.batch.target, snapshot.native_checks
        if checks is None or len(checks) != sum(isinstance(fact, CheckObservation) for fact in snapshot.facts):
            return None
        if len({check.check_id for check in checks}) != len(checks) or any(check.status != "completed" or check.conclusion not in _ACCEPTED for check in checks):
            return None
        completions = tuple(item for item in self.batch.completions if item.kind == "status" or any(_matches_check(item, check, snapshot) for check in checks))
        if not completions:
            return None
        runs = tuple({"name": check.name, "app": {"id": check.app_id}, "head_sha": target.head_sha, "status": check.status, "conclusion": check.conclusion} for check in checks)
        evidence = RequiredCheckEvidence()
        pending = pending_required_checks(client, target.repository, target.branch, target.head_sha, runs, target.pr_number, decision=evidence)
        if pending or not evidence.combined_passing:
            return None
        completion = _qualifying_completion(completions, checks, evidence)
        if completion is None:
            return None
        final = evidence.final_pr if evidence.final_pr is not None else client.get_pull_request_metadata_strict(target.repository, target.pr_number)
        if ReadyTarget.from_pr(target.repository, target.pr_number, final) != target:
            return None
        return ReadyVerdict(self.batch, completion, datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"))


@dataclass(frozen=True)
class ReadinessObservation:
    status: str
    event: ReadyEvent | None = None


_active: ContextVar[tuple[CIReadyStore, ReadinessEvaluation] | None] = ContextVar("ci_readiness", default=None)


@contextmanager
def worker_readiness(store: CIReadyStore | None, target: ReadyTarget, generation: int) -> Iterator[None]:
    """Limit the optional observer to one ordinary, claimed single-PR handler."""
    active = None
    try:
        if store is not None and (batch := store.take(target, generation)):
            active = store, ReadinessEvaluation(batch, store.current)
    except Exception as exc:
        logger.warning("CI readiness admission unavailable ({})", type(exc).__name__)
    token = _active.set(active)
    try:
        yield
    finally:
        _active.reset(token)


def observe_readiness(client: GitHubClient, repository: str, pr: Mapping, progress: PRProgressDecision, snapshot: CIObservationSnapshot | None) -> ReadinessObservation | None:
    active = _active.get()
    if active is None:
        return None
    store, evaluation = active
    target = evaluation.batch.target
    try:
        if ReadyTarget.from_pr(repository, target.pr_number, pr) != target:
            return ReadinessObservation("changed")
        verdict = evaluation.decide(client, progress, snapshot)
        if verdict is None:
            return ReadinessObservation("unconfirmed")
        event = store.publish(verdict)
        return ReadinessObservation("retained", event) if event is not None else ReadinessObservation("superseded")
    except Exception as exc:
        logger.warning("CI readiness retention unavailable ({})", type(exc).__name__)
        return ReadinessObservation("unavailable")
