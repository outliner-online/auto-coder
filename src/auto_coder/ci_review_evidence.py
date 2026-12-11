"""Bounded native CI job evidence for semantic review, without gate authority."""

from __future__ import annotations

import io
import os
import re
import zipfile
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from .ci_observation import CIObservationSnapshot, ObservationAvailability, WorkflowObservation
from .github_ci_observer import is_current_ci_observation
from .local_ci_evidence import LOCAL_EVIDENCE_ENV, LocalCIFileReference, discard_collection, private_collection_directory, write_reference
from .logger_config import get_logger
from .security_utils import redact_string
from .validation_runners import redact_verification_text

logger = get_logger(__name__)
_OMISSION = "\n... [OUTPUT OMITTED BY EVIDENCE BUDGET] ...\n"
_LOCAL_LOG_BYTES = 4 * 1024 * 1024
_GENERIC_HINTS = frozenset({"this", "that", "with", "from", "when", "then", "must", "should", "test", "tests", "verify", "verified", "requirement", "requirements"})


@dataclass(frozen=True)
class CIReviewEvidenceLimits:
    max_runs: int = 4
    max_jobs_per_run: int = 25
    max_logs: int = 8
    max_log_bytes: int = 262144
    max_log_characters: int = 4000
    max_total_log_characters: int = 24000
    max_archive_members: int = 20
    max_hint_characters: int = 16000
    max_hint_tokens: int = 128


@dataclass(frozen=True)
class CIJobReviewEvidence:
    job_id: int
    name: str
    status: str
    conclusion: str
    disposition: str
    log: str = ""
    log_excerpt_scope: str = ""
    diagnostic: str = ""
    local_file: LocalCIFileReference | None = None


@dataclass(frozen=True)
class CIRunReviewEvidence:
    workflow_path: str
    run_id: str
    run_attempt: int | None
    associated_head_sha: str
    disposition: str
    checkout_provenance: str = "UNKNOWN: run head association does not establish the checkout actually tested"
    jobs: tuple[CIJobReviewEvidence, ...] = ()
    omitted_job_count: int | None = 0
    diagnostic: str = ""


@dataclass(frozen=True)
class CIReviewEvidence:
    repository: str
    pr_number: int
    admitted_head_sha: str
    observation_cycle: str = ""
    invalidation_epoch: int | None = None
    disposition: str = "unavailable"
    runs: tuple[CIRunReviewEvidence, ...] = ()
    omitted_run_ids: tuple[str, ...] = ()
    omitted_run_count: int = 0
    diagnostic: str = ""
    limits: CIReviewEvidenceLimits = field(default_factory=CIReviewEvidenceLimits)


@dataclass(frozen=True)
class CIJobReviewMetadata:
    """Bounded collection facts; never a job log or inferred test result."""

    job_id: int
    name: str
    status: str
    conclusion: str
    disposition: str
    log_excerpt_scope: str = ""
    diagnostic: str = ""


@dataclass(frozen=True)
class CIRunReviewMetadata:
    workflow_path: str
    run_id: str
    run_attempt: int | None
    associated_head_sha: str
    disposition: str
    jobs: tuple[CIJobReviewMetadata, ...] = ()
    omitted_job_count: int | None = 0
    diagnostic: str = ""


@dataclass(frozen=True)
class CIReviewEvidenceMetadata:
    """One collected phase's historical diagnostics, without decision authority."""

    phase: str
    repository: str
    pr_number: int
    admitted_head_sha: str
    observation_availability: str
    collection_disposition: str
    observation_cycle: str = ""
    invalidation_epoch: int | None = None
    runs: tuple[CIRunReviewMetadata, ...] = ()
    omitted_run_count: int = 0
    diagnostic: str = ""


def ci_review_evidence_metadata(
    evidence: CIReviewEvidence,
    *,
    phase: str,
    observation_availability: str,
) -> CIReviewEvidenceMetadata:
    """Project the actual collector graph before prompt serialization."""

    def safe(value: str) -> str:
        return redact_verification_text(value, 300)[0]

    runs = tuple(
        CIRunReviewMetadata(
            workflow_path=safe(run.workflow_path),
            run_id=safe(run.run_id),
            run_attempt=run.run_attempt,
            associated_head_sha=safe(run.associated_head_sha),
            disposition=safe(run.disposition),
            jobs=tuple(CIJobReviewMetadata(job.job_id, safe(job.name), safe(job.status), safe(job.conclusion), safe(job.disposition), safe(job.log_excerpt_scope), safe(job.diagnostic)) for job in run.jobs),
            omitted_job_count=run.omitted_job_count,
            diagnostic=safe(run.diagnostic),
        )
        for run in evidence.runs
    )
    return CIReviewEvidenceMetadata(
        phase=safe(phase),
        repository=safe(evidence.repository),
        pr_number=evidence.pr_number,
        admitted_head_sha=safe(evidence.admitted_head_sha),
        observation_availability=safe(observation_availability),
        collection_disposition=safe(evidence.disposition),
        observation_cycle=safe(evidence.observation_cycle),
        invalidation_epoch=evidence.invalidation_epoch,
        runs=runs,
        omitted_run_count=evidence.omitted_run_count,
        diagnostic=safe(evidence.diagnostic),
    )


class _NativeIdentityMismatch(ValueError):
    """Native metadata does not identify the admitted execution."""


def _text(value: object) -> str:
    """Keep provider metadata bounded and redact it before prompt delivery."""
    return redact_verification_text(str(value or ""), 300)[0]


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("malformed native metadata")
    return value


def _positive(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("native identity must be a positive integer")
    return value


def _run_matches(payload: object, fact: WorkflowObservation, repository: str, pr_number: int, head: str) -> None:
    run = _object(payload)
    if str(run.get("id")) != fact.execution.run_id or str(run.get("workflow_id")) != fact.execution.workflow_id or run.get("run_attempt") != fact.execution.attempt or run.get("head_sha") != head:
        raise _NativeIdentityMismatch("native run/head/attempt identity mismatch")
    if _object(run.get("repository")).get("full_name") != repository or str(run.get("path") or "").split("@", 1)[0] != fact.workflow_path:
        raise _NativeIdentityMismatch("native repository/workflow identity mismatch")
    if run.get("event") == "pull_request":
        associations = run.get("pull_requests")
        if not isinstance(associations, list) or not any(isinstance(pr, dict) and pr.get("number") == pr_number and isinstance(pr.get("head"), dict) and pr["head"].get("sha") == head for pr in associations):
            raise _NativeIdentityMismatch("native PR association mismatch")


def _byte_excerpt(data: bytes, budget: int) -> bytes:
    if len(data) <= budget:
        return data
    marker = _OMISSION.encode("utf-8")[:budget]
    retained = budget - len(marker)
    first = (retained + 1) // 2
    last = retained // 2
    # Redaction needs intact tokens. Drop partial boundary lines before it
    # sees the bounded source; otherwise a cut can hide a secret's prefix.
    beginning = data[:first]
    beginning = beginning[: beginning.rfind(b"\n") + 1]
    ending = data[-last:] if last else b""
    if ending and data[-last - 1 : -last] != b"\n":
        newline = ending.find(b"\n")
        ending = ending[newline + 1 :] if newline >= 0 else b""
    return beginning + marker + ending


def _text_excerpt(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    marker = _OMISSION[:budget]
    retained = budget - len(marker)
    first = (retained + 1) // 2
    last = retained // 2
    return text[:first] + marker + (text[-last:] if last else "")


def _decode_log(payload: object, limits: CIReviewEvidenceLimits) -> tuple[str, bool, str]:
    """Bound processing and distinguish source head/tail from archive prefixes."""
    truncated = False
    scope = "complete"
    if isinstance(payload, bytes) and payload.startswith(b"PK"):
        if len(payload) > limits.max_log_bytes:
            raise ValueError("log archive exceeds accepted byte budget")
        remaining = limits.max_log_bytes
        parts: list[str] = []
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = [entry for entry in archive.infolist() if not entry.is_dir()]
            truncated = len(members) > limits.max_archive_members
            for member in members[: limits.max_archive_members]:
                with archive.open(member) as stream:
                    data = stream.read(remaining + 1)
                truncated = truncated or len(data) > remaining
                accepted = data[:remaining]
                if len(data) > remaining:
                    accepted = accepted[: accepted.rfind(b"\n") + 1]
                parts.append(accepted.decode("utf-8", errors="replace"))
                remaining -= min(len(data), remaining)
                if remaining == 0:
                    truncated = truncated or member is not members[-1]
                    break
        text = "\n".join(parts)
        scope = "archive_prefix; source tail unavailable" if truncated else "complete_archive_in_provider_member_order"
    elif isinstance(payload, (str, bytes)):
        data = payload.encode("utf-8") if isinstance(payload, str) else payload
        truncated = len(data) > limits.max_log_bytes
        text = _byte_excerpt(data, limits.max_log_bytes).decode("utf-8", errors="replace")
        scope = "source_head_and_tail" if truncated else "complete"
    else:
        raise ValueError("log response is not text or bytes")
    return redact_string(text), truncated, scope


def _hint_tokens(hints: str, limits: CIReviewEvidenceLimits) -> frozenset[str]:
    # Hints affect retrieval order only; they never establish target success.
    tokens = re.findall(r"[a-z0-9]{4,}", hints[: limits.max_hint_characters].lower())
    return frozenset(list(dict.fromkeys(token for token in tokens if token not in _GENERIC_HINTS))[: limits.max_hint_tokens])


def _retrieval_priority(text: str, hints: frozenset[str]) -> int:
    return len(hints.intersection(re.findall(r"[a-z0-9]{4,}", text.lower())))


def _context_excerpt(text: str, budget: int, hints: frozenset[str]) -> tuple[str, bool]:
    """Add one best-effort context window without widening presentation limits."""
    if len(text) <= budget or not hints or budget < 400:
        return _text_excerpt(text, budget), False
    edge = budget // 8
    lines = text.splitlines(keepends=True)
    offset = 0
    ranked: list[tuple[int, int]] = []
    for index, line in enumerate(lines):
        # Head/tail already preserve these regions; find a useful inner line.
        if offset >= edge and offset + len(line) <= len(text) - edge:
            score = _retrieval_priority(line, hints)
            if score:
                ranked.append((score, index))
        offset += len(line)
    if not ranked:
        return _text_excerpt(text, budget), False
    # Prefer the later occurrence on ties so copied setup commands do not
    # automatically displace their eventual execution output.
    _, selected = max(ranked)
    nearby = "".join(lines[max(0, selected - 2) : selected + 13])
    available = budget - 2 * edge - 2 * len(_OMISSION)
    excerpt = text[:edge] + _OMISSION + _text_excerpt(nearby, available) + _OMISSION + text[-edge:]
    return excerpt, True


def collect_ci_review_evidence(
    client: Any,
    observation: CIObservationSnapshot | None,
    repository: str,
    pr_number: int,
    head_sha: str,
    *,
    retrieval_hints: str = "",
    limits: CIReviewEvidenceLimits | None = None,
    current: Callable[[CIObservationSnapshot], bool] = is_current_ci_observation,
) -> CIReviewEvidence:
    """Collect identified logs without manufacturing test or Requirement proof."""
    local_root = os.environ.get(LOCAL_EVIDENCE_ENV, "")
    if limits is None:
        # The explicit local directory selects a fixed retention profile:
        # at most eight 4-MiB logs (32 MiB), without widening inline excerpts.
        limits = CIReviewEvidenceLimits(max_log_bytes=_LOCAL_LOG_BYTES) if local_root else CIReviewEvidenceLimits()
    evidence = CIReviewEvidence(repository, pr_number, head_sha, limits=limits)
    accepted_logs: dict[tuple[int, int], tuple[str, bool, str]] = {}
    if observation is None:
        return replace(evidence, diagnostic="No CI observation supplied")
    evidence = replace(evidence, observation_cycle=observation.cycle_id, invalidation_epoch=observation.invalidation_epoch)
    subject = observation.subject
    if (subject.repository, subject.pr_number, subject.head_sha) != (repository, pr_number, head_sha):
        return replace(evidence, disposition="mismatched", diagnostic="CI observation does not match the admitted repository/PR/head")
    if observation.availability is not ObservationAvailability.KNOWN:
        return replace(evidence, disposition=observation.availability.value, diagnostic="Current complete CI evidence is unavailable")
    if not current(observation):
        return replace(evidence, disposition="superseded", diagnostic="CI observation is no longer current")
    if client is None:
        return replace(evidence, diagnostic="No CI client supplied")
    try:
        api = client.api_for(repository, required_permissions={"actions": "read"}, extra_headers={"Cache-Control": "no-cache"}, subsystem="adversarial-ci-evidence")
    except Exception as exc:
        return replace(evidence, diagnostic=_text(f"CI credentials unavailable: {type(exc).__name__}"))

    latest: dict[tuple[str, str], WorkflowObservation] = {}
    for fact in observation.facts:
        if isinstance(fact, WorkflowObservation):
            key = (fact.execution.workflow_id, fact.execution.run_id)
            prior = latest.get(key)
            if prior is None or (fact.execution.attempt or 0) > (prior.execution.attempt or 0):
                latest[key] = fact
    hints = _hint_tokens(retrieval_hints, limits)
    facts = sorted(latest.values(), key=lambda fact: (-_retrieval_priority(fact.workflow_path, hints), fact.workflow_path, fact.execution.run_id))
    if not facts:
        return replace(evidence, diagnostic="No native workflow executions in the current CI observation")
    omitted_count = max(0, len(facts) - limits.max_runs)
    omitted = tuple(fact.execution.run_id for fact in facts[limits.max_runs : limits.max_runs + 25])
    runs: list[CIRunReviewEvidence] = []
    admitted_facts: dict[int, WorkflowObservation] = {}
    for fact in facts[: limits.max_runs]:
        run_id, attempt = fact.execution.run_id, fact.execution.attempt
        run_result = CIRunReviewEvidence(_text(fact.workflow_path), run_id, attempt, head_sha, "complete")
        if not current(observation):
            break
        try:
            path = f"/repos/{repository}/actions/runs/{run_id}"
            _run_matches(api(path, verb="GET"), fact, repository, pr_number, head_sha)
            payload = _object(api(f"{path}/attempts/{attempt}/jobs", verb="GET", query={"per_page": limits.max_jobs_per_run, "page": 1}))
            entries, total = payload.get("jobs"), payload.get("total_count")
            if not isinstance(entries, list) or type(total) is not int or total < len(entries):
                raise ValueError("malformed native job catalog")
            if len(entries) < min(total, limits.max_jobs_per_run):
                raise ValueError("incomplete native job catalog")
            omitted_jobs = max(0, total - min(len(entries), limits.max_jobs_per_run))
            jobs: list[CIJobReviewEvidence] = []
            seen: set[int] = set()
            for entry in entries[: limits.max_jobs_per_run]:
                job = _object(entry)
                job_id = _positive(job.get("id"))
                if job_id in seen:
                    raise ValueError("duplicate native job identity")
                seen.add(job_id)
                item = CIJobReviewEvidence(job_id, _text(job.get("name")), _text(job.get("status")), _text(job.get("conclusion")), "omitted", diagnostic="Log omitted by collection budget")
                if job.get("run_id") != int(run_id) or job.get("run_attempt") != attempt or job.get("head_sha") != head_sha:
                    item = replace(item, disposition="mismatched", diagnostic="Native job/run/attempt/head association mismatch; log not fetched")
                elif item.status != "completed":
                    item = replace(item, disposition="pending", diagnostic="Job execution is not complete")
                jobs.append(item)
            run_result = replace(run_result, jobs=tuple(jobs), omitted_job_count=omitted_jobs)
            admitted_facts[len(runs)] = fact
        except _NativeIdentityMismatch as exc:
            return replace(evidence, disposition="superseded", diagnostic=_text(f"Native execution conflicts with the observation; all collected evidence discarded: {exc}"))
        except Exception as exc:
            run_result = replace(run_result, disposition="unavailable", omitted_job_count=None, diagnostic=_text(f"Native run evidence rejected: {type(exc).__name__}: {exc}"))
        runs.append(run_result)

    # Read every admitted catalog before choosing logs, so early guard jobs do
    # not consume the budget before a later relevant verification job is known.
    candidates = [(run_index, job_index) for run_index, run in enumerate(runs) for job_index, job in enumerate(run.jobs) if job.disposition == "omitted"]
    candidates.sort(key=lambda position: (-_retrieval_priority(runs[position[0]].jobs[position[1]].name + " " + runs[position[0]].workflow_path, hints), *position))
    downloaded = 0
    remaining_characters = limits.max_total_log_characters
    owner, repo = repository.split("/", 1)
    for run_index, job_index in candidates[: limits.max_logs]:
        if (not local_root and remaining_characters <= 0) or not current(observation):
            break
        item = runs[run_index].jobs[job_index]
        downloaded += 1
        try:
            raw = api.actions.download_job_logs_for_workflow_run(owner=owner, repo=repo, job_id=item.job_id)
            log, truncated, scope = _decode_log(raw, limits)
            if local_root:
                # Full accepted byte/member regions, redacted before persistence.
                # Character excerpt budgets continue to apply in default mode.
                log = redact_verification_text(log, max(len(log) * 10, limits.max_log_bytes * 10))[0]
                safe_bytes = log.encode("utf-8")
                if len(safe_bytes) > limits.max_log_bytes:
                    log = _byte_excerpt(safe_bytes, limits.max_log_bytes).decode("utf-8", errors="replace")
                    truncated = True
                    scope += "; redacted text exceeds byte budget"
                accepted_logs[(run_index, job_index)] = (log, not truncated, scope)
            size = len(log) if local_root else min(limits.max_log_characters, remaining_characters)
            if len(log) > size:
                truncated = True
                if scope == "complete":
                    scope = "source_head_and_tail"
                elif scope == "complete_archive_in_provider_member_order":
                    scope = "archive_head_and_tail_in_provider_member_order"
            excerpt, sampled_context = _context_excerpt(log, size, hints)
            if sampled_context:
                if scope.startswith("archive_prefix"):
                    scope = "archive_prefix_with_hint_context; source tail unavailable"
                elif scope.startswith("archive") or scope.startswith("complete_archive"):
                    scope = "archive_head_tail_and_hint_context_in_provider_member_order"
                else:
                    scope = "source_head_tail_and_hint_context"
            if not local_root:
                remaining_characters -= len(excerpt)
            item = replace(item, disposition="truncated" if truncated else "complete", log="" if local_root else excerpt, log_excerpt_scope=scope, diagnostic="Log excerpt omits output beyond the byte/character budget" if truncated else "")
        except Exception as exc:
            item = replace(item, disposition="unavailable", diagnostic=_text(f"Log retrieval failed: {type(exc).__name__}: {exc}"))
        changed_jobs = list(runs[run_index].jobs)
        changed_jobs[job_index] = item
        runs[run_index] = replace(runs[run_index], jobs=tuple(changed_jobs))

    for run_index, fact in admitted_facts.items():
        if not current(observation):
            break
        try:
            # A newly started attempt must not hide behind an older observation.
            _run_matches(api(f"/repos/{repository}/actions/runs/{fact.execution.run_id}", verb="GET"), fact, repository, pr_number, head_sha)
            run_result = runs[run_index]
            incomplete = run_result.omitted_job_count or any(job.disposition != "complete" for job in run_result.jobs)
            runs[run_index] = replace(run_result, disposition="partial" if incomplete else "complete")
        except _NativeIdentityMismatch as exc:
            return replace(evidence, disposition="superseded", diagnostic=_text(f"Native execution changed during collection; all collected evidence discarded: {exc}"))
        except Exception as exc:
            runs[run_index] = replace(runs[run_index], disposition="unavailable", jobs=(), omitted_job_count=None, diagnostic=_text(f"Native run evidence rejected after collection: {type(exc).__name__}: {exc}"))
    if not current(observation):
        # Do not expose logs collected under invalidated observation authority.
        return replace(evidence, disposition="superseded", diagnostic="CI observation was invalidated during collection; collected logs discarded")
    partial = bool(omitted_count) or any(run.disposition != "complete" for run in runs)
    collected = replace(evidence, disposition="partial" if partial else "complete", runs=tuple(runs), omitted_run_ids=omitted, omitted_run_count=omitted_count)
    if local_root:
        collected = _localize_logs(collected, accepted_logs, local_root, observation, current)
    logger.debug("CI review evidence for {}#{} cycle={} disposition={} runs={} log_requests={}", repository, pr_number, observation.cycle_id, collected.disposition, len(runs), downloaded)
    return collected


def _localize_logs(evidence: CIReviewEvidence, accepted: dict[tuple[int, int], tuple[str, bool, str]], root: str, observation: CIObservationSnapshot, current: Callable[[CIObservationSnapshot], bool]) -> CIReviewEvidence:
    """Publish only after final native identity checks; roll back on invalidation."""
    directory = None
    runs = list(evidence.runs)
    try:
        if any(run.disposition != "unavailable" and (index, job_index) in accepted for index, run in enumerate(runs) for job_index, job in enumerate(run.jobs)):
            directory = private_collection_directory(root)
        for run_index, run in enumerate(runs):
            jobs = []
            for job_index, job in enumerate(run.jobs):
                source = accepted.get((run_index, job_index))
                if source is not None and run.disposition != "unavailable" and directory is not None:
                    text, complete, scope = source
                    reference = write_reference(
                        directory,
                        run_id=run.run_id,
                        attempt=run.run_attempt,
                        job_id=job.job_id,
                        text=text,
                        complete=complete,
                        scope=scope,
                        identity={
                            "repository": evidence.repository,
                            "pr_number": evidence.pr_number,
                            "admitted_head_sha": evidence.admitted_head_sha,
                            "associated_head_sha": run.associated_head_sha,
                            "workflow_path": run.workflow_path,
                            "run_id": run.run_id,
                            "attempt": run.run_attempt,
                            "job_id": job.job_id,
                            "observation_cycle": evidence.observation_cycle,
                            "invalidation_epoch": evidence.invalidation_epoch,
                        },
                    )
                    job = replace(job, log="", disposition="complete" if complete else "truncated", log_excerpt_scope=scope, local_file=reference, diagnostic="Local redacted execution evidence; incomplete source" if not complete else "Local redacted execution evidence")
                jobs.append(job)
            runs[run_index] = replace(run, jobs=tuple(jobs))
        if not current(observation):
            if directory is not None:
                discard_collection(directory)
            return replace(evidence, disposition="superseded", runs=(), diagnostic="CI observation invalidated before local evidence delivery")
    except Exception:
        if directory is not None:
            discard_collection(directory)
        # Opted-in file delivery must not silently dump inline logs on failure.
        runs = []
        for index, run in enumerate(evidence.runs):
            jobs = []
            failed = False
            for job_index, job in enumerate(run.jobs):
                if (index, job_index) in accepted:
                    failed = True
                    job = replace(job, log="", local_file=None, disposition="unavailable", diagnostic="Local evidence files unavailable")
                jobs.append(job)
            runs.append(replace(run, disposition="partial" if failed and run.disposition == "complete" else run.disposition, jobs=tuple(jobs)))
        if not current(observation):
            return replace(evidence, disposition="superseded", runs=(), diagnostic="CI observation invalidated before local evidence delivery")
    # File availability affects evidence completeness, never the carried CI status.
    return replace(evidence, disposition="partial" if any(run.disposition != "complete" for run in runs) else evidence.disposition, runs=tuple(runs))
