"""Bounded, read-only GitHub Actions evidence for adversarial review prompts.

The records in this module describe provider execution.  They deliberately do
not infer test targets, Requirement coverage, or merge eligibility from logs.
"""

from __future__ import annotations

import io
import json
import zipfile
from dataclasses import asdict, dataclass
from typing import Any

from .ci_observation import CIObservationSnapshot, ObservationAvailability, WorkflowObservation
from .security_utils import redact_string

MAX_RUNS = 6
MAX_JOBS = 40
MAX_LOG_DOWNLOADS = 12
MAX_LOG_CHARS = 48_000
MAX_JOB_LOG_CHARS = 8_000
MAX_REQUESTS = MAX_RUNS * 2 + MAX_LOG_DOWNLOADS


@dataclass(frozen=True)
class CIReviewJobEvidence:
    run_id: str
    attempt: int
    job_id: int
    name: str
    status: str
    conclusion: str
    head_sha: str
    checkout_provenance: str
    log_disposition: str
    log: str = ""
    omitted_log_chars: int = 0


@dataclass(frozen=True)
class CIReviewRunEvidence:
    workflow_id: str
    workflow_path: str
    run_id: str
    attempt: int
    run_head_sha: str
    event: str
    checkout_provenance: str
    disposition: str
    jobs: tuple[CIReviewJobEvidence, ...] = ()
    omitted_jobs: int = 0


@dataclass(frozen=True)
class CIReviewEvidence:
    repository: str
    pr_number: int
    admitted_head_sha: str
    observation_cycle_id: str
    observation_epoch: int
    disposition: str
    runs: tuple[CIReviewRunEvidence, ...] = ()
    omitted_runs: int = 0
    requests_used: int = 0
    limits: str = f"runs={MAX_RUNS}, jobs={MAX_JOBS}, log_downloads={MAX_LOG_DOWNLOADS}, requests={MAX_REQUESTS}, rendered_log_chars={MAX_LOG_CHARS}, per_job_log_chars={MAX_JOB_LOG_CHARS}"


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _log_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, bytes):
        return ""
    try:
        with zipfile.ZipFile(io.BytesIO(value)) as archive:
            parts = []
            for name in sorted(archive.namelist()):
                if not name.endswith("/"):
                    parts.append(archive.read(name).decode("utf-8", errors="replace"))
            return "\n".join(parts)
    except zipfile.BadZipFile:
        return value.decode("utf-8", errors="replace")


def collect_ci_review_evidence(snapshot: CIObservationSnapshot | None, github_client: Any) -> CIReviewEvidence:
    """Collect exact-attempt native jobs and logs for one complete observation."""
    if snapshot is None:
        return CIReviewEvidence("", 0, "", "", 0, "unavailable:no_observation")
    subject = snapshot.subject
    if snapshot.availability is not ObservationAvailability.KNOWN:
        return CIReviewEvidence(subject.repository, subject.pr_number, subject.head_sha, snapshot.cycle_id, snapshot.invalidation_epoch, f"unavailable:observation_{snapshot.availability.value}")

    newest: dict[tuple[str, str], int] = {}
    workflows: list[WorkflowObservation] = []
    for fact in snapshot.facts:
        if isinstance(fact, WorkflowObservation) and fact.execution.attempt is not None:
            key = (fact.execution.workflow_id, fact.execution.run_id)
            newest[key] = max(newest.get(key, 0), fact.execution.attempt)
            workflows.append(fact)
    selected = [fact for fact in workflows if fact.execution.attempt == newest[(fact.execution.workflow_id, fact.execution.run_id)]]
    selected.sort(key=lambda fact: (fact.execution.run_id, fact.execution.workflow_id))
    omitted_runs = max(0, len(selected) - MAX_RUNS)
    selected = selected[:MAX_RUNS]
    if not selected:
        return CIReviewEvidence(subject.repository, subject.pr_number, subject.head_sha, snapshot.cycle_id, snapshot.invalidation_epoch, "complete:no_actionable_workflows")

    api = github_client.api_for(subject.repository, required_permissions={"actions": "read"}, subsystem="github-ci-review-evidence", extra_headers={"Cache-Control": "no-cache"})
    runs: list[CIReviewRunEvidence] = []
    requests = 0
    job_slots = MAX_JOBS
    log_slots = MAX_LOG_DOWNLOADS
    log_chars = MAX_LOG_CHARS
    for fact in selected:
        run_id = fact.execution.run_id
        attempt = fact.execution.attempt
        assert attempt is not None
        try:
            run = _object(api(f"/repos/{subject.repository}/actions/runs/{run_id}/attempts/{attempt}", verb="GET"))
            requests += 1
            associations = run.get("pull_requests")
            associated = isinstance(associations, list) and any(_object(item).get("number") == subject.pr_number and _object(_object(item).get("head")).get("sha") == subject.head_sha for item in associations)
            repository = _object(run.get("repository")).get("full_name", "")
            path = str(run.get("path") or "").split("@", 1)[0]
            valid = str(run.get("id")) == run_id and run.get("run_attempt") == attempt and run.get("head_sha") == subject.head_sha and str(repository).casefold() == subject.repository.casefold() and associated and path == fact.workflow_path
            if not valid:
                runs.append(CIReviewRunEvidence(fact.execution.workflow_id, fact.workflow_path, run_id, attempt, str(run.get("head_sha") or ""), str(run.get("event") or ""), "unproven", "rejected:native_run_identity_mismatch"))
                continue
            jobs_payload = _object(api(f"/repos/{subject.repository}/actions/runs/{run_id}/attempts/{attempt}/jobs", verb="GET", query={"per_page": 100}))
            requests += 1
            native_jobs = jobs_payload.get("jobs")
            if not isinstance(native_jobs, list):
                runs.append(CIReviewRunEvidence(fact.execution.workflow_id, fact.workflow_path, run_id, attempt, subject.head_sha, str(run.get("event") or ""), "unproven", "incomplete:job_catalog_unavailable"))
                continue
            total_count = jobs_payload.get("total_count")
            catalog_count = total_count if isinstance(total_count, int) and total_count >= len(native_jobs) else len(native_jobs)
            omitted_jobs = max(0, catalog_count - min(len(native_jobs), job_slots))
            jobs: list[CIReviewJobEvidence] = []
            rejected_jobs = 0
            for raw in native_jobs[:job_slots]:
                item = _object(raw)
                job_id = item.get("id")
                job_valid = isinstance(job_id, int) and str(item.get("run_id")) == run_id and item.get("run_attempt") == attempt and item.get("head_sha") == subject.head_sha
                if not job_valid:
                    rejected_jobs += 1
                    continue
                assert isinstance(job_id, int)
                disposition = "not_downloaded:budget"
                text = ""
                omitted = 0
                if log_slots > 0 and log_chars > 0:
                    log_slots -= 1
                    requests += 1
                    try:
                        raw_log = api.actions.download_job_logs_for_workflow_run(owner=subject.repository.split("/", 1)[0], repo=subject.repository.split("/", 1)[1], job_id=job_id)
                        full = redact_string(_log_text(raw_log))
                        allowance = min(MAX_JOB_LOG_CHARS, log_chars)
                        text = full[:allowance]
                        omitted = max(0, len(full) - len(text))
                        log_chars -= len(text)
                        disposition = "available" if not omitted else "truncated"
                    except Exception as exc:
                        disposition = f"unavailable:{type(exc).__name__}"
                jobs.append(CIReviewJobEvidence(run_id, attempt, job_id, str(item.get("name") or ""), str(item.get("status") or ""), str(item.get("conclusion") or ""), subject.head_sha, "unproven:run_head_is_not_checkout_sha", disposition, text, omitted))
            job_slots -= len(jobs)
            omitted_jobs += rejected_jobs
            runs.append(CIReviewRunEvidence(fact.execution.workflow_id, fact.workflow_path, run_id, attempt, subject.head_sha, str(run.get("event") or ""), "unproven:run_head_is_not_checkout_sha", "complete" if not omitted_jobs else "incomplete:omitted_or_rejected_jobs", tuple(jobs), omitted_jobs))
        except Exception as exc:
            runs.append(CIReviewRunEvidence(fact.execution.workflow_id, fact.workflow_path, run_id, attempt, "", "", "unproven", f"unavailable:{type(exc).__name__}"))
    disposition = "complete" if not omitted_runs and all(run.disposition == "complete" for run in runs) else "partial"
    return CIReviewEvidence(subject.repository, subject.pr_number, subject.head_sha, snapshot.cycle_id, snapshot.invalidation_epoch, disposition, tuple(runs), omitted_runs, requests)


def format_ci_review_evidence(evidence: CIReviewEvidence) -> str:
    """Render bounded evidence without assigning semantic authority to it."""
    payload = asdict(evidence)
    payload["authority_notice"] = "Execution evidence only; no named-test success, Requirement coverage, finding resolution, or merge eligibility is inferred."
    return json.dumps(payload, sort_keys=True)
