"""Recognize GitHub job deadlines without changing native CI conclusions."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from .ci_advisory_workflows import associated_actions_run_id
from .ci_cancellation_recovery import _native_jobs
from .ci_observation import CheckObservation, CIConclusion, CIObservationSnapshot, ObservationAvailability, WorkflowObservation
from .ci_rerun_authority import _pages, _validate_pr, _validate_run
from .logger_config import get_logger

logger = get_logger(__name__)
_TIMEOUT_MESSAGE = re.compile(r"The job has exceeded the maximum execution time of (?:(\d+)h)?(?:(\d+)m)?(\d+)s")
_MAX_ANNOTATIONS = 1000


class TimeoutEvidenceChanged(ValueError):
    """A fresh identity read contradicted the original CI admission snapshot."""


def _latest_run(runs: list[dict], path: str) -> dict:
    peers = [item for item in runs if str(item.get("path") or "").split("@", 1)[0] == path]
    numbers = [item.get("run_number") for item in peers]
    if not numbers or any(type(number) is not int or number <= 0 for number in numbers) or len(set(numbers)) != len(numbers):
        raise TimeoutEvidenceChanged("timeout workflow inventory is unavailable or ambiguous")
    return max(peers, key=lambda item: item["run_number"])


def _timeout_seconds(api: Any, repository: str, check: dict) -> int | None:
    output = check.get("output")
    count = output.get("annotations_count") if isinstance(output, dict) else None
    if type(count) is not int or not 0 < count <= _MAX_ANNOTATIONS:
        return None
    annotations: list[dict] = []
    for page in range(1, (count + 99) // 100 + 1):
        entries = api(f"/repos/{repository}/check-runs/{check['id']}/annotations", verb="GET", query={"per_page": 100, "page": page})
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            return None
        annotations.extend(entries)
    if len(annotations) != count:
        return None
    for annotation in annotations:
        if annotation.get("annotation_level") != "failure" or annotation.get("path") != ".github" or annotation.get("start_line") != 1 or annotation.get("end_line") != 1:
            continue
        message = annotation.get("message")
        match = _TIMEOUT_MESSAGE.fullmatch(message) if isinstance(message, str) else None
        if match is not None:
            hours, minutes, seconds = (int(value or 0) for value in match.groups())
            limit = hours * 3600 + minutes * 60 + seconds
            if limit > 0:
                return limit
    return None


def _annotate_timeout(api: Any, snapshot: CIObservationSnapshot, fact: CheckObservation, runs: list[dict]) -> CheckObservation:
    repository = snapshot.subject.repository
    check = api(f"/repos/{repository}/check-runs/{fact.execution.check_id}", verb="GET")
    if not isinstance(check, dict):
        return fact
    app = check.get("app")
    if not isinstance(app, dict) or app.get("slug") != "github-actions" or str(app.get("id")) != fact.execution.app_id:
        return fact
    if str(check.get("id")) != fact.execution.check_id or check.get("head_sha") != snapshot.subject.head_sha or check.get("status") != "completed" or check.get("conclusion") != "cancelled":
        raise TimeoutEvidenceChanged("cancelled check changed during timeout admission")
    run_id = associated_actions_run_id(check, repository)
    job_match = re.fullmatch(rf"https://github\.com/{re.escape(repository)}/actions/runs/{run_id}/job/([1-9][0-9]*)", str(check.get("details_url") or ""))
    if run_id is None or job_match is None:
        return fact
    limit = _timeout_seconds(api, repository, check)
    if limit is None:
        return fact

    # Native inventories establish the latest effective execution. A check's
    # display name or elapsed duration is never evidence of a job deadline.
    if not runs:
        runs.extend(_pages(api, f"/repos/{repository}/actions/runs", "workflow_runs", head_sha=snapshot.subject.head_sha))
    matches = [run for run in runs if run.get("id") == run_id]
    if len(matches) != 1:
        raise TimeoutEvidenceChanged("timeout run disappeared or became ambiguous")
    run = matches[0]
    path = str(run.get("path") or "").split("@", 1)[0]
    if _latest_run(runs, path).get("id") != run_id:
        raise TimeoutEvidenceChanged("timeout run was superseded")
    if run.get("event") != "pull_request":
        return fact
    try:
        metadata = _validate_pr(api, repository, snapshot.subject.pr_number, snapshot.subject.head_sha)
        _validate_run(run, metadata, repository, snapshot.subject.pr_number, snapshot.subject.head_sha)
    except ValueError as exc:
        raise TimeoutEvidenceChanged("timeout PR/run identity changed") from exc
    detail = api(f"/repos/{repository}/actions/runs/{run_id}", verb="GET")
    if not isinstance(detail, dict):
        return fact
    try:
        _validate_run(detail, metadata, repository, snapshot.subject.pr_number, snapshot.subject.head_sha)
    except ValueError as exc:
        raise TimeoutEvidenceChanged("timeout run identity changed") from exc
    identity_fields = ("id", "workflow_id", "run_number", "run_attempt", "path", "status", "conclusion")
    if any(detail.get(key) != run.get(key) for key in identity_fields) or detail.get("status") != "completed":
        raise TimeoutEvidenceChanged("timeout attempt changed during admission")
    attempt = detail.get("run_attempt")
    if type(attempt) is not int or attempt <= 0:
        return fact
    workflows = [
        item
        for item in snapshot.facts
        if isinstance(item, WorkflowObservation) and item.execution.run_id == str(run_id) and item.execution.workflow_id == str(detail.get("workflow_id")) and item.execution.attempt == attempt and item.workflow_path == path and item.conclusion.value == detail.get("conclusion")
    ]
    if len(workflows) != 1:
        raise TimeoutEvidenceChanged("timeout run does not match the CI snapshot")
    try:
        jobs = _native_jobs(api, repository, run_id, attempt, snapshot.subject.head_sha)
    except ValueError as exc:
        raise TimeoutEvidenceChanged("timeout native job identity changed") from exc
    if any(job.status != "completed" for job in jobs):
        raise TimeoutEvidenceChanged("timeout attempt now includes active execution")
    job_id = int(job_match.group(1))
    matching_jobs = [job for job in jobs if job.job_id == job_id and str(job.check_run_id) == fact.execution.check_id and job.conclusion == "cancelled"]
    if len(matching_jobs) != 1:
        raise TimeoutEvidenceChanged("timeout job/check no longer matches the current attempt")

    # Refuse a newer same-head run, attempt or PR after the additional reads.
    fresh_runs = _pages(api, f"/repos/{repository}/actions/runs", "workflow_runs", head_sha=snapshot.subject.head_sha)
    latest = _latest_run(fresh_runs, path)
    if any(latest.get(key) != detail.get(key) for key in identity_fields):
        raise TimeoutEvidenceChanged("timeout workflow was superseded before repair")
    try:
        _validate_pr(api, repository, snapshot.subject.pr_number, snapshot.subject.head_sha)
    except ValueError as exc:
        raise TimeoutEvidenceChanged("timeout PR changed before repair") from exc
    current = api(f"/repos/{repository}/actions/runs/{run_id}", verb="GET")
    if not isinstance(current, dict) or any(current.get(key) != detail.get(key) for key in identity_fields):
        raise TimeoutEvidenceChanged("timeout attempt changed before repair")
    logger.info("Confirmed GitHub job timeout repository={} pr={} run={} attempt={} job={} check={} limit_seconds={}", repository, snapshot.subject.pr_number, run_id, attempt, job_id, fact.execution.check_id, limit)
    return replace(fact, execution=replace(fact.execution, workflow_id=str(detail["workflow_id"]), run_id=str(run_id), attempt=attempt), repair_trigger=True, job_timeout_seconds=limit, timeout_job_id=job_id)


def annotate_cancelled_timeouts(api: Any, snapshot: CIObservationSnapshot) -> CIObservationSnapshot:
    """Add repair-only evidence for current, positively identified job timeouts.

    Unavailable optional annotations cannot manufacture a failure or suppress an
    independent native failure. The caller retains the original observation's
    invalidation capability across these additional reads and the first effect.
    """
    if snapshot.availability is not ObservationAvailability.KNOWN:
        return snapshot
    runs: list[dict] = []
    facts = []
    for fact in snapshot.facts:
        if isinstance(fact, CheckObservation) and fact.conclusion is CIConclusion.CANCELLED:
            try:
                fact = _annotate_timeout(api, snapshot, fact, runs)
            except TimeoutEvidenceChanged:
                raise
            except Exception as exc:
                # Transport errors may contain credentials or signed URLs.
                logger.debug("Cancelled-job timeout evidence unavailable repository={} check={} error={}", snapshot.subject.repository, fact.execution.check_id, type(exc).__name__)
        facts.append(fact)
    return replace(snapshot, facts=tuple(facts))
