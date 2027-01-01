"""Bounded native CI job evidence for semantic review, without gate authority."""

from __future__ import annotations

import hashlib
import io
import re
import stat
import zipfile
import zlib
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from .ci_observation import CheckObservation, CIConclusion, CIObservationSnapshot, ObservationAvailability, WorkflowObservation
from .ci_review_logs import ReviewLogs, SearchableLog
from .github_ci_observer import is_current_ci_observation
from .hosted_issue_gate import HostedJob
from .logger_config import get_logger
from .reviewer_ci_profiles import checkout_evidence, hosted_scenarios, ordinary_checkout, standalone_checkout, verify_current_checkout
from .util.gh_cache import MAX_JOB_LOG_BYTES
from .validation_runners import redact_verification_text

logger = get_logger(__name__)
_OMISSION = "\n... [OUTPUT OMITTED BY EVIDENCE BUDGET] ...\n"
_GENERIC_HINTS = frozenset({"this", "that", "with", "from", "when", "then", "must", "should", "test", "tests", "verify", "verified", "requirement", "requirements"})


@dataclass(frozen=True)
class CIReviewEvidenceLimits:
    max_jobs_per_run: int = 400
    max_hosted_slices: int = 8
    max_preview_logs: int = 8
    max_log_bytes: int = MAX_JOB_LOG_BYTES
    max_log_characters: int = 4000
    max_total_log_characters: int = 24000
    max_archive_members: int = 2000
    max_archive_bytes: int = 32 * 1024 * 1024
    max_download_seconds: float = 60.0
    max_expanded_bytes: int = 128 * 1024 * 1024
    max_collection_bytes: int = 256 * 1024 * 1024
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
    log_source: str = "unavailable"
    search: SearchableLog | None = None
    checkout: str = "unknown"
    checkout_sha: str = ""
    scenario_results: tuple[str, ...] | None = None
    archive_member: str = ""
    preview_truncated: bool = False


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

    def job_metadata(job: CIJobReviewEvidence) -> CIJobReviewMetadata:
        # The durable emitter counts source outcomes, never preview lengths.
        disposition = job.log_source if job.disposition in {"complete", "truncated"} else job.disposition
        return CIJobReviewMetadata(job.job_id, safe(job.name), safe(job.status), safe(job.conclusion), safe(disposition), safe(job.log_excerpt_scope), safe(job.diagnostic))

    runs = tuple(
        CIRunReviewMetadata(
            workflow_path=safe(run.workflow_path),
            run_id=safe(run.run_id),
            run_attempt=run.run_attempt,
            associated_head_sha=safe(run.associated_head_sha),
            disposition=safe(run.disposition),
            jobs=tuple(job_metadata(job) for job in run.jobs),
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


class _CatalogError(ValueError):
    """Safe, locally generated catalog diagnostic."""


class _ArchiveBudgetExceeded(ValueError):
    """A local archive acceptance limit prevented source delivery."""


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


def _run_matches(payload: object, fact: WorkflowObservation, repository: str, pr_number: int, head: str) -> tuple[bool, bool]:
    """Validate identity and distinguish ordinary checkout from successful PR evidence."""
    run = _object(payload)
    if type(fact.execution.attempt) is not int or fact.execution.attempt <= 0 or type(run.get("run_attempt")) is not int:
        raise _NativeIdentityMismatch("invalid native attempt")
    if type(run.get("id")) is not int or type(run.get("workflow_id")) is not int or str(run.get("id")) != fact.execution.run_id or str(run.get("workflow_id")) != fact.execution.workflow_id or run.get("run_attempt") != fact.execution.attempt or run.get("head_sha") != head:
        raise _NativeIdentityMismatch("native run/head/attempt identity mismatch")
    if _object(run.get("repository")).get("full_name") != repository or str(run.get("path") or "").split("@", 1)[0] != fact.workflow_path:
        raise _NativeIdentityMismatch("native repository/workflow identity mismatch")
    associations = run.get("pull_requests")
    if run.get("event") in {"pull_request", "pull_request_target"} or run.get("pull_requests"):
        if not isinstance(associations, list) or not any(isinstance(pr, dict) and type(pr.get("number")) is int and pr.get("number") == pr_number and isinstance(pr.get("head"), dict) and pr["head"].get("sha") == head for pr in associations):
            raise _NativeIdentityMismatch("native PR association mismatch")
    source = run.get("head_repository")
    same_repo = isinstance(source, dict) and source.get("full_name") == repository
    hosted = same_repo and run.get("event") == "pull_request" and isinstance(associations, list) and len(associations) == 1 and run.get("status") == "completed" and run.get("conclusion") == "success"
    return same_repo, hosted


def _text_excerpt(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    marker = _OMISSION[:budget]
    retained = budget - len(marker)
    first = (retained + 1) // 2
    last = retained // 2
    return text[:first] + marker + (text[-last:] if last else "")


def _decode_log(data: bytes, limits: CIReviewEvidenceLimits) -> str:
    """Redact a verified root or its bounded, line-aligned preview windows."""
    if len(data) > limits.max_log_bytes:
        raise _ArchiveBudgetExceeded("Job log exceeds individual byte limit")
    text = data.decode("utf-8", errors="strict")
    if not text or "\x00" in text or "\ufffd" in text:
        raise ValueError("empty or invalid log")
    text = re.sub(r"(?i)\b(?:authorization|password|access[_-]?token|api[_-]?key)[ \t]*[:=][^\r\n]*", "[REDACTED]", text)
    redacted, clipped = redact_verification_text(text, limits.max_log_bytes)
    if clipped or len(redacted.encode()) > limits.max_log_bytes:
        raise _ArchiveBudgetExceeded("Redacted job log exceeds individual byte limit")
    return redacted


def _attempt_archive(payload: object, limits: CIReviewEvidenceLimits, remaining: int) -> tuple[zipfile.ZipFile, io.BytesIO, int]:
    """Validate in memory only. Step entries are never extracted or duplicated."""
    if not isinstance(payload, bytes) or not payload.startswith(b"PK\x03\x04"):
        raise ValueError("unavailable or malformed attempt archive")
    if len(payload) > limits.max_archive_bytes:
        raise _ArchiveBudgetExceeded("attempt archive exceeds compressed byte limit")
    # Also enforce acceptance here for alternate/controller-supplied adapters.
    # Production GhApi bounds the foreign transfer before buffering these bytes.
    source = io.BytesIO(payload)
    archive = zipfile.ZipFile(source)
    entries = archive.infolist()
    expanded = sum(entry.file_size for entry in entries)
    if not entries:
        archive.close()
        raise ValueError("empty attempt archive")
    if len(entries) > limits.max_archive_members or expanded > min(limits.max_expanded_bytes, remaining):
        archive.close()
        if len(entries) > limits.max_archive_members:
            raise _ArchiveBudgetExceeded("Archive member count exceeds limit")
        if expanded > limits.max_expanded_bytes:
            raise _ArchiveBudgetExceeded("Archive expansion exceeds per-archive byte limit")
        raise _ArchiveBudgetExceeded("Archive expansion exceeds remaining collection byte limit")
    names: set[str] = set()
    for entry in entries:
        if entry.orig_filename != entry.filename or re.search(r"[:\\]|(?:^|/)\.\.?(?:/|$)|^/", entry.filename) or entry.filename in names:
            archive.close()
            raise ValueError("unsafe or duplicate archive path")
        names.add(entry.filename)
        if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) or entry.flag_bits & 1 or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR):
            archive.close()
            raise ValueError("unsupported archive member")
    return archive, source, expanded


def _member_bytes(archive: zipfile.ZipFile, source: io.BytesIO, member: zipfile.ZipInfo, budget: int, *, excerpt_only: bool = False) -> bytes:
    # Independently bound actual expansion: forged central-directory sizes must
    # not turn a ZipExtFile's early EOF into apparent complete evidence.
    with archive.open(member):
        pass
    decoder = zlib.decompressobj(-15) if member.compress_type == zipfile.ZIP_DEFLATED else None
    remaining = member.compress_size
    pending = b""
    total = crc = 0
    retained = bytearray()
    tail = bytearray()
    marker = _OMISSION.encode()[:budget]
    window = budget - len(marker)
    first, last = (window + 1) // 2, window // 2
    # Deflate can consume the last input byte while a full output chunk
    # leaves decoded bytes buffered. Drain under the same expansion bound.
    drain = False
    while remaining or pending or drain:
        if pending or not remaining:
            compressed = pending
        else:
            read_size = min(65536, remaining)
            if decoder is None:
                read_size = min(read_size, member.file_size - total + 1)
            compressed = source.read(read_size)
            if not compressed:
                raise ValueError("short archive member")
            remaining -= len(compressed)
        data = decoder.decompress(compressed, min(65536, member.file_size - total + 1)) if decoder is not None else compressed
        pending = decoder.unconsumed_tail if decoder is not None else b""
        drain = decoder is not None and not decoder.eof and len(data) == 65536
        total += len(data)
        # The aggregate archive reservation already includes file_size. Never
        # expand past that reservation except for one byte detecting a forgery.
        if total > member.file_size or (not excerpt_only and total > budget):
            raise ValueError("member exceeds reserved expansion budget")
        crc = zlib.crc32(data, crc)
        if excerpt_only:
            retained.extend(data[: max(0, first - len(retained))])
            tail.extend(data)
            if len(tail) > last + 1:
                del tail[: -(last + 1)]
        else:
            retained.extend(data)
        if decoder is not None and decoder.unused_data:
            raise ValueError("trailing deflate data")
    if total != member.file_size or crc != member.CRC or (decoder is not None and not decoder.eof):
        raise ValueError("invalid complete archive member")
    if not excerpt_only:
        return bytes(retained)
    # Redaction sees only complete source lines, including a final line without
    # a newline. A cut must never hide the prefix identifying a secret token.
    beginning = bytes(retained)
    beginning = beginning[: beginning.rfind(b"\n") + 1]
    ending = bytes(tail[-last:]) if last else b""
    if ending and tail[-last - 1 : -last] != b"\n":
        newline = ending.find(b"\n")
        ending = ending[newline + 1 :] if newline >= 0 else b""
    if not beginning and not ending:
        return b""
    return beginning + marker + ending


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
    best = (0, -1)
    for index, line in enumerate(lines):
        # Head/tail already preserve these regions; find a useful inner line.
        if offset >= edge and offset + len(line) <= len(text) - edge:
            score = _retrieval_priority(line, hints)
            if score:
                best = max(best, (score, index))
        offset += len(line)
    if not best[0]:
        return _text_excerpt(text, budget), False
    # Prefer the later occurrence on ties so copied setup commands do not
    # automatically displace their eventual execution output.
    _, selected = best
    nearby = "".join(lines[max(0, selected - 2) : selected + 13])
    available = budget - 2 * edge - 2 * len(_OMISSION)
    excerpt = text[:edge] + _OMISSION + _text_excerpt(nearby, available) + _OMISSION + text[-edge:]
    return excerpt, True


def _catalog_job(entry: object, run_id: str, attempt: int, head_sha: str, seen: set[int]) -> tuple[CIJobReviewEvidence, dict[str, object]]:
    job = _object(entry)
    job_id = _positive(job.get("id"))
    if job_id in seen:
        raise _CatalogError("duplicate native job identity")
    seen.add(job_id)
    item = CIJobReviewEvidence(job_id, _text(job.get("name")), _text(job.get("status")), _text(job.get("conclusion")), "omitted", diagnostic="Log omitted by collection budget")
    if type(job.get("run_attempt")) is not int or type(job.get("run_id")) is not int or job.get("run_id") != int(run_id) or job.get("run_attempt") != attempt or job.get("head_sha") != head_sha:
        item = replace(item, disposition="mismatched", diagnostic="Native job/run/attempt/head association mismatch; log not fetched")
    elif not isinstance(job.get("name"), str) or not job["name"]:
        item = replace(item, disposition="unavailable", diagnostic="Missing native job name")
    elif item.conclusion == "skipped":
        item = replace(item, disposition="skipped", log_source="skipped", diagnostic="Native job was skipped; no complete execution log expected")
    elif item.status != "completed":
        item = replace(item, disposition="pending", diagnostic="Job execution is not complete")
    return item, job


@dataclass(frozen=True)
class StrongMergeProof:
    reviewed_base_sha: str
    canonical_base_sha: str
    checkout_sha: str
    ordered_parents: tuple[str, str]


def _run_review_branch(payload: object, reviewed_base: str) -> str:
    """Called only after the native run has exactly one matching PR."""
    associations = _object(payload).get("pull_requests")
    if not isinstance(associations, list) or len(associations) != 1:
        return ""
    base = _object(associations[0]).get("base")
    if not isinstance(base, dict) or base.get("sha") != reviewed_base:
        return ""
    branch = base.get("ref")
    return branch if isinstance(branch, str) else ""


@dataclass(frozen=True)
class StrongJobEvidence:
    workflow: str
    run_id: str
    attempt: int
    job_id: int
    checkout_sha: str
    checkout: str
    job_key: str
    native_merge_proof: StrongMergeProof | None
    # Native number, exact name digest, conclusion, inert search terms.
    steps: tuple[tuple[int, str, str, tuple[str, ...]], ...]


def _strong_job(run: CIRunReviewEvidence, job: CIJobReviewEvidence, native: dict[str, object], verified_merge: StrongMergeProof | None, hints: frozenset[str]) -> StrongJobEvidence | None:
    """Project native metadata only. Even default step names can contain shell commands."""
    if not run.run_attempt or not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_.-]{1,128}\.ya?ml", run.workflow_path):
        return None
    standalone = job.checkout == "standalone_head" and job.checkout_sha == run.associated_head_sha
    synthetic = job.checkout == "synthetic_merge" and verified_merge is not None and job.checkout_sha == verified_merge.checkout_sha
    if job.log_source != "complete" or not (standalone or synthetic):
        return None
    if native.get("status") != "completed" or native.get("conclusion") != "success":
        return None
    steps = native.get("steps")
    if not isinstance(steps, list) or len(steps) > 64:
        return None
    outcomes = []
    previous = 0
    for step in steps:
        if not isinstance(step, dict):
            return None
        number, name, conclusion = step.get("number"), step.get("name"), step.get("conclusion")
        if type(number) is not int or not previous < number <= 65535 or not isinstance(name, str) or not 0 < len(name) <= 512:
            return None
        if step.get("status") != "completed" or conclusion not in ("success", "failure", "skipped", "cancelled"):
            return None
        # Never render ordered provider prose. Only terms already in the
        # contract and fixed test categories can be used as search keys.
        words = set(re.findall(r"[a-z0-9]{4,}", name.lower()))
        terms = tuple(sorted(w for w in words & (hints | {"regression", "tests", "test"}) if len(w) <= 32)[:8])
        outcomes.append((number, hashlib.sha256(name.encode()).hexdigest(), conclusion, terms))
        previous = number
    key = job.name if re.fullmatch(r"[a-z0-9_-]{1,64}(?: / [a-z0-9_-]{1,64})?", job.name) else ""
    return StrongJobEvidence(run.workflow_path, run.run_id, run.run_attempt, job.job_id, job.checkout_sha, "synthetic_merge_supporting_only" if synthetic else "standalone_head", key, verified_merge if synthetic else None, tuple(outcomes))


def collect_ci_review_evidence(
    client: Any,
    observation: CIObservationSnapshot | None,
    repository: str,
    pr_number: int,
    head_sha: str,
    *,
    hosted_jobs: list[HostedJob] | None = None,
    strong_jobs: list[StrongJobEvidence] | None = None,
    strong_base: str = "",
    hosted_selector: str = "",
    hosted_only: bool = False,
    retrieval_hints: str = "",
    review_logs: ReviewLogs | None = None,
    merge_sha: object = None,
    limits: CIReviewEvidenceLimits | None = None,
    current: Callable[[CIObservationSnapshot], bool] = is_current_ci_observation,
) -> CIReviewEvidence:
    """Collect identified logs without manufacturing test or Requirement proof."""
    if limits is None:
        limits = CIReviewEvidenceLimits(max_log_bytes=40 * 1024 * 1024) if review_logs is not None and not hosted_only else CIReviewEvidenceLimits()
    evidence = CIReviewEvidence(repository, pr_number, head_sha, limits=limits)
    if observation is None:
        return replace(evidence, diagnostic="No CI observation supplied")
    if not isinstance(observation, CIObservationSnapshot):
        return replace(evidence, diagnostic="Invalid CI observation type")
    evidence = replace(evidence, observation_cycle=observation.cycle_id, invalidation_epoch=observation.invalidation_epoch)
    subject = observation.subject
    if (subject.repository, subject.pr_number, subject.head_sha) != (repository, pr_number, head_sha):
        return replace(evidence, disposition="mismatched", diagnostic="CI observation does not match the admitted repository/PR/head")
    latest: dict[tuple[str, str], WorkflowObservation] = {}
    # Diagnostic facts may belong to an earlier cycle and never admit logs.
    for fact in observation.facts:
        if isinstance(fact, WorkflowObservation):
            key = (fact.execution.workflow_id, fact.execution.run_id)
            prior = latest.get(key)
            if prior is None or (fact.execution.attempt or 0) > (prior.execution.attempt or 0):
                latest[key] = fact

    def unavailable(reason: str, disposition: str = "unavailable") -> CIReviewEvidence:
        indexed = tuple(CIRunReviewEvidence(_text(fact.workflow_path), fact.execution.run_id, fact.execution.attempt, head_sha, "unavailable", omitted_job_count=None, diagnostic=reason) for fact in latest.values())
        return replace(evidence, disposition=disposition, diagnostic=reason, runs=indexed)

    if observation.availability is not ObservationAvailability.KNOWN:
        return unavailable("Current complete CI evidence is unavailable; indexed identities are diagnostic only", observation.availability.value)

    def superseded(reason: str) -> CIReviewEvidence:
        # Never hand off invalidated jobs, even as preview-only evidence.
        ids = tuple(fact.execution.run_id for fact in latest.values())
        return replace(evidence, disposition="superseded", diagnostic=_text(reason), omitted_run_ids=ids, omitted_run_count=len(ids))

    if not current(observation):
        return superseded("CI observation is no longer current")
    if len({fact.execution.run_id for fact in latest.values()}) != len(latest):
        return superseded("Conflicting native workflow identities for the same run")
    hints = _hint_tokens(retrieval_hints, limits)
    # Only explicit current native execution associations may give a check's
    # name retrieval weight. Display-name similarity cannot supply identity,
    # and unresolved/older attempts must retain deterministic path fallback.
    check_priorities: dict[tuple[str, str, int | None], int] = {}
    retrieval = dict(observation.retrieval_executions)
    for check in observation.facts:
        if not isinstance(check, CheckObservation):
            continue
        execution = retrieval.get(check.execution) or check.execution
        workflow = latest.get((execution.workflow_id or "", execution.run_id or ""))
        if workflow is None or execution.attempt is None or execution.attempt != workflow.execution.attempt:
            continue
        execution_key = (workflow.execution.workflow_id, workflow.execution.run_id, execution.attempt)
        check_priorities[execution_key] = max(check_priorities.get(execution_key, 0), _retrieval_priority(check.display_name, hints))
    facts = sorted(latest.values(), key=lambda fact: (-check_priorities.get((fact.execution.workflow_id, fact.execution.run_id, fact.execution.attempt), 0), -_retrieval_priority(fact.workflow_path, hints), fact.workflow_path, fact.execution.run_id))
    if hosted_only:
        selected_path, _, selected_name = hosted_selector.partition("::")
        facts = [fact for fact in facts if fact.workflow_path == selected_path]
        if len(facts) != 1 or not selected_name:
            return unavailable("Expected one named hosted workflow")
    if not facts:
        return replace(evidence, diagnostic="No native workflow executions in the current CI observation")
    if client is None:
        return unavailable("No CI client supplied")
    try:
        api = client.api_for(repository, required_permissions={"actions": "read"}, extra_headers={"Cache-Control": "no-cache"}, subsystem="adversarial-ci-evidence")
    except Exception as exc:
        return unavailable(_text(f"CI credentials unavailable: {type(exc).__name__}"))
    runs: list[CIRunReviewEvidence] = []
    native_jobs: dict[tuple[int, int], dict[str, object]] = {}
    staged: dict[tuple[int, int], str] = {}
    eligible: set[int] = set()
    review_branches: dict[int, str] = {}
    merge_candidates: set[tuple[str, str, str]] = set()
    hosted_logs: dict[tuple[int, int], str] = {}
    admitted_facts: dict[int, WorkflowObservation] = {}
    for fact in facts:
        run_id, attempt = fact.execution.run_id, fact.execution.attempt
        run_result = CIRunReviewEvidence(_text(fact.workflow_path), run_id, attempt, head_sha, "complete")
        if not current(observation):
            break
        jobs: list[CIJobReviewEvidence] = []
        total: int | None = None
        try:
            if not isinstance(run_id, str) or not re.fullmatch(r"[1-9][0-9]*", run_id) or type(attempt) is not int or attempt <= 0:
                raise _NativeIdentityMismatch("invalid run or attempt")
            path = f"/repos/{repository}/actions/runs/{run_id}"
            run_payload = api(path, verb="GET")
            same_repo, hosted = _run_matches(run_payload, fact, repository, pr_number, head_sha)
            if strong_jobs is not None and (not hosted or fact.conclusion is not CIConclusion.SUCCESS):
                runs.append(replace(run_result, disposition="unavailable"))
                continue
            if strong_jobs is not None:
                review_branches[len(runs)] = _run_review_branch(run_payload, strong_base)
            seen: set[int] = set()
            page_size = min(100, limits.max_jobs_per_run)
            for page in range(1, (limits.max_jobs_per_run + page_size - 1) // page_size + 1):
                if not current(observation):
                    return superseded("CI observation invalidated during catalog read")
                response = api(f"{path}/attempts/{attempt}/jobs", verb="GET", query={"per_page": page_size, "page": page})
                try:
                    payload = _object(response)
                    batch, count = payload.get("jobs"), payload.get("total_count")
                    if not isinstance(batch, list) or type(count) is not int or count < 0 or (total is not None and count != total):
                        raise _CatalogError("malformed native job catalog")
                    if len(batch) != min(page_size, count - len(jobs)):
                        raise _CatalogError("incomplete native job catalog")
                    if not count:
                        raise _CatalogError("empty native job catalog")
                    # Accept the entire page atomically. A broken entry must not
                    # expose any other identity from the rejected page.
                    accepted = [_catalog_job(entry, run_id, attempt, head_sha, seen) for entry in batch]
                    if total is not None and any(item.disposition in {"mismatched", "unavailable"} for item, _ in accepted):
                        raise _CatalogError("invalid native catalog continuation")
                except _CatalogError:
                    raise
                except ValueError as exc:
                    raise _CatalogError("malformed native job catalog") from exc
                total = count
                for item, native_job in accepted[: limits.max_jobs_per_run - len(jobs)]:
                    native_jobs[len(runs), len(jobs)] = {**native_job, "_checkout_eligible": same_repo}
                    jobs.append(item)
                if len(jobs) >= total:
                    break
            assert total is not None
            run_result = replace(run_result, jobs=tuple(jobs), omitted_job_count=total - len(jobs))
            if hosted:
                eligible.add(len(runs))
            admitted_facts[len(runs)] = fact
        except _NativeIdentityMismatch as exc:
            return superseded(f"Native execution conflicts with the observation for {run_id}/{attempt}; all collected evidence discarded: {exc}")
        except Exception as exc:
            if total is not None:
                reason = f"Native job catalog page {page} " + ("malformed" if isinstance(exc, _CatalogError) else "unavailable")
                identities = tuple(CIJobReviewEvidence(job.job_id, job.name, "", "", "unavailable", diagnostic=reason) for job in jobs if job.disposition != "mismatched")
                run_result = replace(run_result, disposition="unavailable", jobs=identities, omitted_job_count=total - len(identities), diagnostic=reason)
            else:
                run_result = replace(run_result, disposition="unavailable", omitted_job_count=None, diagnostic=str(exc) if isinstance(exc, _CatalogError) else _text(f"Native run evidence rejected: {type(exc).__name__}"))
        runs.append(run_result)

    from .util.gh_cache import AttemptArchiveBudgetExceeded

    # One governed native archive request per selected exact attempt. Metadata
    # alone binds root names; ordinal prefixes are not job IDs or authority.
    requested: set[int] = set()
    remaining_expanded = limits.max_collection_bytes
    remaining_characters = limits.max_total_log_characters
    preview_count = 0
    # Rank all current catalogs. Keep the payload's run order and
    # workflow membership unchanged, while giving globally relevant jobs the
    # first archive request and the scarce preview slots.
    for ri, run in enumerate(runs):
        if run.omitted_job_count and run.disposition != "unavailable":
            # No root can be uniquely attributed without a complete catalog.
            jobs = [replace(job, disposition="ambiguous", log_source="ambiguous", diagnostic="Incomplete native catalog exceeds job limit") if job.disposition == "omitted" else job for job in run.jobs]
            runs[ri] = replace(run, jobs=tuple(jobs), diagnostic="Native job catalog exceeds job limit")
    positions = [(ri, ji) for ri, run in enumerate(runs) for ji, job in enumerate(run.jobs) if job.disposition == "omitted"]
    if strong_jobs is not None:
        positions = [(ri, ji) for ri, ji in positions if runs[ri].jobs[ji].conclusion == "success"]
    named_positions = [(ri, ji) for ri, ji in positions if f"{runs[ri].workflow_path}::{runs[ri].jobs[ji].name}" == hosted_selector]
    named_position = named_positions[0] if len(named_positions) == 1 else None
    if hosted_only:
        positions = named_positions
        if len(positions) != 1:
            return unavailable("Expected one named native job")
    positions.sort(key=lambda position: (-_retrieval_priority(runs[position[0]].jobs[position[1]].name, hints), -_retrieval_priority(runs[position[0]].jobs[position[1]].name + " " + runs[position[0]].workflow_path, hints), *position))
    # The sole named proof consumes the already bounded complete root in memory.
    # Preserve the original ranking and byte cap for all general hosted slices.
    slice_bytes = 256 * 1024
    hosted_positions = positions[: limits.max_hosted_slices]
    if named_position is not None and named_position not in hosted_positions:
        hosted_positions.append(named_position)
    previews = set(positions[: limits.max_preview_logs]) if not hosted_only else set()
    archive_order: dict[int, list[int]] = {}
    for ri, ji in positions:
        archive_order.setdefault(ri, []).append(ji)
    for run_index, candidates in archive_order.items():
        run = runs[run_index]
        if not current(observation):
            return superseded("CI observation was invalidated during collection; collected logs discarded")
        changed_jobs = list(run.jobs)
        archive = None
        try:
            if remaining_expanded <= 0:
                raise _ArchiveBudgetExceeded("Collection expansion budget exhausted")
            requested.add(run_index)
            raw = api(f"/repos/{repository}/actions/runs/{run.run_id}/attempts/{run.run_attempt}/logs", verb="GET", max_response_bytes=limits.max_archive_bytes, max_download_seconds=limits.max_download_seconds)
            if not current(observation):
                return superseded("CI observation was invalidated during collection; collected logs discarded")
            archive, source, expanded = _attempt_archive(raw, limits, remaining_expanded)
            remaining_expanded -= expanded
            roots: dict[str, list[zipfile.ZipInfo]] = {}
            for member in archive.infolist():
                match = re.fullmatch(r"[0-9]+_(.+)\.txt", member.filename)
                if match:
                    roots.setdefault(match[1], []).append(member)
            names: dict[str, list[int]] = {}
            for index in range(len(run.jobs)):
                # Use exact untruncated native metadata, never redacted display
                # names, and reject collisions even with skipped/pending jobs.
                native = native_jobs[run_index, index]
                name = native.get("name")
                if isinstance(name, str):
                    names.setdefault(name.replace("/", "_"), []).append(index)
            for job_index in candidates:
                item = changed_jobs[job_index]
                native = native_jobs[run_index, job_index]
                # Checkout eligibility is separate from log attribution.
                name = native.get("name")
                root_name = name.replace("/", "_") if isinstance(name, str) else ""
                matches = roots.get(root_name, [])
                if len(names.get(root_name, [])) != 1 or len(matches) > 1:
                    changed_jobs[job_index] = replace(item, disposition="ambiguous", log_source="ambiguous", diagnostic="Complete catalog and unique native job/root name required")
                    continue
                if not matches:
                    changed_jobs[job_index] = replace(item, disposition="missing", log_source="missing", diagnostic="No attributable complete-job root text entry in native attempt archive")
                    continue
                member = matches[0]
                over_budget = member.file_size > limits.max_log_bytes
                if over_budget:
                    item = replace(item, disposition="over_budget", log_source="over_budget", archive_member=_text(member.filename), diagnostic="Complete job root exceeds individual log byte limit; no searchable file or checkout proof")
                    if (run_index, job_index) not in previews or remaining_characters <= 0:
                        changed_jobs[job_index] = item
                        continue
                try:
                    data = _member_bytes(archive, source, member, limits.max_log_bytes, excerpt_only=over_budget)
                    if over_budget and not data:
                        changed_jobs[job_index] = item
                        continue
                    log = _decode_log(data, limits)
                    checkout_job = native if native.get("_checkout_eligible") else {}
                    if over_budget:
                        kind, sha = "unknown", ""
                    elif strong_jobs is None:
                        kind, sha = ordinary_checkout(checkout_job, log, repository, head_sha, merge_sha, pr_number)
                    else:
                        kind, sha, parent = checkout_evidence(checkout_job, log, repository, head_sha, None, pr_number, strong=True)
                        if kind == "synthetic_merge" and review_branches.get(run_index):
                            merge_candidates.add((sha, parent, review_branches[run_index]))
                    if (run_index, job_index) in hosted_positions and run_index in eligible and kind == "standalone_head" and item.conclusion == "success" and name == item.name:
                        # Searchable review files have a separate budget from hosted proof.
                        if member.file_size <= slice_bytes or ((run_index, job_index) == named_position and member.file_size <= MAX_JOB_LOG_BYTES and len(log.encode()) <= MAX_JOB_LOG_BYTES):
                            hosted_logs[run_index, job_index] = log
                    excerpt = ""
                    if (run_index, job_index) in previews and preview_count < limits.max_preview_logs and remaining_characters > 0:
                        size = min(limits.max_log_characters, remaining_characters)
                        if review_logs is not None and len(previews) > 1:
                            size = min(size, max(1, limits.max_log_characters // len(previews)))
                        excerpt, sampled = _context_excerpt(log, size, hints)
                        scope = "source_head_tail_and_hint_context" if sampled else "source_head_and_tail" if len(excerpt) < len(log) else "complete"
                        remaining_characters -= len(excerpt)
                        preview_count += 1
                    else:
                        scope = "preview omitted by presentation budget; complete source available only if search path supplied"
                    if over_budget:
                        changed_jobs[job_index] = replace(item, disposition="truncated", log=excerpt, preview_truncated=True, log_excerpt_scope="source_head_and_tail; full source over individual byte limit; EOF/size/CRC verified")
                        continue
                    if review_logs is not None:
                        staged[run_index, job_index] = log
                    changed_jobs[job_index] = replace(
                        item,
                        log_source="complete",
                        disposition="complete" if excerpt == log else "truncated",
                        preview_truncated=excerpt != log,
                        log=excerpt,
                        log_excerpt_scope=scope,
                        checkout=kind,
                        checkout_sha=sha,
                        archive_member=_text(member.filename),
                        diagnostic="" if excerpt == log else "Inline preview shortened" if review_logs is not None else "Inline preview shortened; searchable input unavailable",
                    )
                except _ArchiveBudgetExceeded as exc:
                    changed_jobs[job_index] = replace(item, disposition="over_budget", log_source="over_budget", archive_member=_text(member.filename), diagnostic=str(exc))
                except Exception as exc:
                    changed_jobs[job_index] = replace(item, disposition="unavailable", log_source="unavailable", diagnostic=_text(f"Complete root rejected: {type(exc).__name__}"))
        except (AttemptArchiveBudgetExceeded, _ArchiveBudgetExceeded) as exc:
            for index in candidates:
                changed_jobs[index] = replace(changed_jobs[index], disposition="over_budget", log_source="over_budget", diagnostic=str(exc))
        except Exception as exc:
            for index in candidates:
                changed_jobs[index] = replace(changed_jobs[index], disposition="unavailable", diagnostic=_text(f"Attempt archive unavailable: {type(exc).__name__}"))
        finally:
            if archive is not None:
                archive.close()
        runs[run_index] = replace(run, jobs=tuple(changed_jobs))

    verified_merge = None
    # Separate the recorded review base from the Git parent of the checkout.
    # Authenticate one unambiguous candidate before the final attempt reads.
    if len(merge_candidates) == 1 and re.fullmatch("[0-9a-f]{40}", strong_base) and current(observation):
        candidate, logged_parent, branch = merge_candidates.pop()
        try:
            canonical = verify_current_checkout(client, repository, pr_number, head_sha, candidate, subsystem="adversarial-ci-evidence", review_base=strong_base, review_branch=branch)
            if canonical == logged_parent and candidate not in (canonical, strong_base):
                verified_merge = StrongMergeProof(strong_base, canonical, candidate, (canonical, head_sha))
        except Exception:
            logger.debug("Strong synthetic checkout proof unavailable")
    for run_index, fact in admitted_facts.items():
        if not current(observation):
            break
        try:
            # A newly started attempt must not hide behind an older observation.
            run_payload = api(f"/repos/{repository}/actions/runs/{fact.execution.run_id}", verb="GET")
            same_repo, hosted = _run_matches(run_payload, fact, repository, pr_number, head_sha)
            if strong_jobs is not None and review_branches.get(run_index) != _run_review_branch(run_payload, strong_base):
                return superseded("Native review base association changed during collection")
            run_result = runs[run_index]
            if not hosted:
                eligible.discard(run_index)
            if not same_repo:
                run_result = replace(run_result, jobs=tuple(replace(job, checkout="unknown", checkout_sha="") for job in run_result.jobs))
            incomplete = run_result.omitted_job_count or any(job.log_source not in {"complete", "skipped"} or (job.preview_truncated and review_logs is None) for job in run_result.jobs)
            runs[run_index] = replace(run_result, disposition="partial" if incomplete else "complete")
        except _NativeIdentityMismatch as exc:
            return superseded(f"Native execution changed during collection for {fact.execution.run_id}/{fact.execution.attempt}; all collected evidence discarded: {exc}")
        except Exception as exc:
            reason = _text(f"Native run evidence rejected after collection: {type(exc).__name__}")
            rejected_jobs = tuple(CIJobReviewEvidence(job.job_id, job.name, job.status, job.conclusion, "unavailable", diagnostic=reason) for job in runs[run_index].jobs)
            runs[run_index] = replace(runs[run_index], disposition="unavailable", jobs=rejected_jobs, diagnostic=reason)
    if not current(observation):
        # Do not expose logs collected under invalidated observation authority.
        return superseded("CI observation was invalidated during collection; collected logs discarded")
    # Only expose files once the final native and epoch checks have passed.
    if review_logs is not None:
        for (run_index, job_index), text in staged.items():
            jobs = list(runs[run_index].jobs)
            if runs[run_index].disposition == "unavailable":
                continue
            item = jobs[job_index]
            try:
                search = review_logs.publish(item.job_id, text)
                jobs[job_index] = replace(item, search=search)
            except OSError:
                jobs[job_index] = replace(item, diagnostic="Local log unavailable; inline evidence only")
                runs[run_index] = replace(runs[run_index], disposition="partial")
            runs[run_index] = replace(runs[run_index], jobs=tuple(jobs))
        try:
            review_logs.finish_publication()
        except OSError:
            review_logs.clear()
            for index, run in enumerate(runs):
                if any(job.search for job in run.jobs):
                    jobs = [replace(job, search=None, diagnostic="Local log directory identity unavailable; inline evidence only") if job.search else job for job in run.jobs]
                    runs[index] = replace(run, disposition="partial", jobs=tuple(jobs))
        if not current(observation):
            review_logs.clear()
            return superseded("CI observation invalidated during log handoff")
    # Archives are grouped by attempt. Spend hosted slices in global rank order
    # only after the final native checks, without reading reviewer-writable files.
    pending_jobs: list[HostedJob] = []
    for index, pos in hosted_positions:
        proof_log = hosted_logs.get((index, pos))
        if proof_log is None or index not in eligible:
            continue
        run = runs[index]
        fact = admitted_facts[index]
        job = run.jobs[pos]
        if job.log_source != "complete" or run.omitted_job_count or not run.run_attempt or run.workflow_path != fact.workflow_path or sum(f.workflow_path == run.workflow_path for f in facts) != 1:
            continue
        native = native_jobs[index, pos]
        if job.checkout_sha != head_sha or not standalone_checkout(native, proof_log, repository, head_sha):
            continue
        scenarios = hosted_scenarios(repository, run.workflow_path, job.name, native, proof_log, head_sha)
        if scenarios is not None:
            jobs = list(run.jobs)
            jobs[pos] = replace(job, scenario_results=scenarios)
            runs[index] = replace(run, jobs=tuple(jobs))
        link = re.fullmatch(rf"https://api[.]github[.]com/repos/{re.escape(repository)}/check-runs/([1-9][0-9]{{0,19}})", str(native.get("check_run_url") or ""))
        if link and scenarios != () and (native.get("status"), native.get("conclusion"), native.get("name")) == ("completed", "success", job.name) and sum(j.name == job.name for j in run.jobs) == 1:
            pending_jobs.append(HostedJob(repository, pr_number, head_sha, fact.execution.workflow_id, run.workflow_path, run.run_id, run.run_attempt, job.job_id, job.name, job.checkout_sha, int(link[1])))
    if hosted_logs and not current(observation):
        if review_logs is not None:
            review_logs.clear()
        return superseded("CI observation invalidated during hosted verification")
    if hosted_jobs is not None:
        hosted_jobs.extend(pending_jobs)
    if strong_jobs is not None:
        # Both native run reads must confirm a successful same-repository PR.
        # Publish only after the archive, final identity and epoch checks.
        ranked = []
        for index, pos in positions:
            run = runs[index]
            if index not in eligible or admitted_facts[index].conclusion is not CIConclusion.SUCCESS or run.disposition == "unavailable":
                continue
            job_evidence = _strong_job(run, run.jobs[pos], native_jobs[index, pos], verified_merge if review_branches.get(index) else None, hints)
            if job_evidence is not None:
                score = max(((len(hints.intersection(terms)), "regression" in terms, len(terms)) for _, _, _, terms in job_evidence.steps), default=(0, False, 0))
                ranked.append((score, job_evidence))
        ranked.sort(key=lambda item: item[0], reverse=True)
        strong_jobs.extend(job for _, job in ranked[:8])
    partial = any(run.disposition != "complete" for run in runs)
    collected = replace(evidence, disposition="partial" if partial else "complete", runs=tuple(runs))
    logger.debug("CI review evidence for {}#{} cycle={} disposition={} runs={} log_requests={}", repository, pr_number, observation.cycle_id, collected.disposition, len(runs), len(requested))
    return collected
