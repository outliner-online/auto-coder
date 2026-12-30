"""Read-only, ephemeral failure evidence for one admitted OpenSandbox continuation."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from functools import partial
from typing import Callable

from .ci_observation import CheckObservation, ObservationSubject, WorkflowExecutionIdentity, WorkflowObservation
from .ci_repair_authority import CIRepairAuthority, ci_fact_identity
from .ci_rerun_authority import _pages, _positive, effective_pr_run
from .reviewer_ci_profiles import MAX_JOB_LOG_BYTES, official_job_log
from .util.gh_cache import AttemptArchiveBudgetExceeded

_MAX_JOBS = 8
_MAX_EXCERPT = 6000
# Drop the whole field, including lines already partially masked by the
# shared cleaner. A 40-hex value in a log is ambiguous even when it looks
# like a revision. The trusted PR head is supplied separately by the adapter.
_SENSITIVE = re.compile(
    r"\[redacted\]|(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}|[0-9a-f]{40}|[A-Za-z0-9+]{32,}"
    r"|gh[pousr]_|github_pat_|sk-|glpat-|xox[baprs]-|AIza|eyJ[\w-]+\.|://|<\||-----BEGIN"
    r"|auth(?:orization)?|cookie|bearer|basic\s|password|passwd|passphrase|secret|token|credential|signature"
    r"|(?:access|api|private|public|signing|client|account|ssh)[ _-]?key|(?:session|client)[ _-]?id"
    r"|(?:^|[^a-z0-9])(?:pwd|pass|key|jwt|session|sig|dsn|sas|access)(?:$|[^a-z0-9])"
    r"|ignore (?:all|previous|prior)|instructions?|system prompt",
    re.IGNORECASE | re.ASCII,
)
_JOB_NAME = re.compile(r"[\w.-]{1,64}(?: / [\w.-]{1,64}){0,3}(?: \([\w.-]{1,48}\))?", re.ASCII)
_AGGREGATE = re.compile(r"(?:[A-Z0-9_]{1,32}_RESULT: (?:failure|success|cancelled|skipped)|##\[error\]Process completed with exit code [0-9]{1,3}\.?)")

# Match complete records. In particular a message prefix, an annotation
# marker, a source line or a generic assertion value is never enough.
_LOCATION = r"[\w./-]+\.(?:[cm]?[jt]sx?|py|rs|go):[0-9]{1,7}:[0-9]{1,5}"
_FAILURE = re.compile(
    rf"✘ +[0-9]+ \[[\w.-]+\] › {_LOCATION} › [\w .,-]{{1,120}}(?: \(retry #[0-9]+\))? \([0-9]+(?:\.[0-9]+)?(?:ms|s|m)\)"
    r"|(?:Error: (?:locator|page)\.\w+: )?Test timeout of [0-9]{1,9}ms exceeded\."
    r"|TimeoutError: (?:locator|page)\.\w+: Timeout [0-9]{1,9}ms exceeded\."
    r"|FAILED [\w./-]+\.py(?:::\w+){1,3}(?: - \w*Error)?"
    r"|(?:E +)?AssertionError(?:: assert [0-9]+ (?:==|!=|<|>) [0-9]+)?"
    r"|[\w./-]+\.tsx?\([0-9]+,[0-9]+\): error TS[0-9]{4,5}",
    re.ASCII,
)
_CONTEXT = re.compile(
    rf"at (?:[\w.]+ \({_LOCATION}\)|{_LOCATION})"
    r'|File "[\w./-]+\.py", line [0-9]+, in \w+'
    r'|- locator resolved to <(span|div|button|input)(?: (?:class|id)="[\w .-]{1,96}"){0,2}></\1>'
    r"|- (?:element is (?:not visible|disabled|not stable)|(?:attempting|retrying) click action)"
    r"|(?:Expected|Received): (?:true|false|null|undefined|-?[0-9]{1,12}(?:\.[0-9]{1,8})?)"
    r"|Retry #[0-9]{1,3} ─{1,120}|[0-9]+ failed",
    re.ASCII,
)


@dataclass(frozen=True)
class JobDiagnostic:
    check: str
    run: int
    attempt: int
    job: int
    name: str
    status: str
    lines: tuple[str, ...] = ()


def _safe(line: str) -> bool:
    return 0 < len(line) <= 512 and line.isprintable() and not _SENSITIVE.search(line)


def _excerpt(log: str) -> tuple[str, tuple[str, ...]]:
    from .util.github_action import _extract_error_context

    # Bound line count and individual regex inputs before the ordinary extractor.
    if not log.strip():
        return "empty log", ()
    if log.count("\n") > 100000 or "\x00" in log:
        return "log exceeds processing limits or is invalid", ()
    filtered = "\n".join(line if len(line) <= 4096 else "" for line in log.split("\n"))
    context = _extract_error_context(filtered)
    aggregate = []
    errors = []
    for line in context.splitlines():
        if not _safe(line):
            continue
        if _AGGREGATE.fullmatch(line):
            aggregate.append(line)
        elif _FAILURE.fullmatch(line) or _CONTEXT.fullmatch(line):
            errors.append(line)

    # Do not promote runner boilerplate, a check label or arbitrary fallback text
    # to a diagnosis. Prefer late test reports over the start of a long log.
    has_failure = any(_FAILURE.fullmatch(line) for line in errors)
    if has_failure:
        status, lines = "selected error lines", errors
    elif aggregate:
        status, lines = "aggregate only, root cause unavailable", aggregate
    else:
        return "no usable diagnostics", ()
    selected = []
    remaining = _MAX_EXCERPT
    for line in reversed(lines):
        remaining -= len(_encode(line)) + 2
        if remaining < 0:
            status += " (truncated)"
            break
        selected.append(line)
    if not selected or (has_failure and not any(_FAILURE.fullmatch(line) for line in selected)):
        return "diagnostic exceeds excerpt budget", ()
    return status, tuple(reversed(selected))


@dataclass(frozen=True)
class _Run:
    execution: WorkflowExecutionIdentity
    number: int
    suite: int


def _read_job(api: Callable, subject: ObservationSubject, check: CheckObservation, runs: dict[int, _Run], hint: WorkflowExecutionIdentity | None) -> JobDiagnostic:
    from .util.github_action import _clean_log_line

    repository = subject.repository
    identity = check.execution
    if not re.fullmatch("[1-9][0-9]{0,18}", identity.check_id):
        raise ValueError("Invalid check identifier")

    # The observer corroborates a check-ID/job-ID tie only on attempt one.
    # Otherwise require an exact Actions check URL and independently join
    # the job back to that check, suite and current attempt.
    if hint is not None:
        run_id, job_id = int(hint.run_id), int(identity.check_id)
        if runs[run_id].execution != hint:
            raise ValueError("Check belongs to another run")
    else:
        detail = api(f"/repos/{repository}/check-runs/{identity.check_id}", verb="GET")
        url = detail["details_url"]
        match = re.fullmatch(rf"https://github\.com/{re.escape(repository)}/actions/runs/([1-9][0-9]{{0,18}})/job/([1-9][0-9]{{0,18}})", url)
        if not match or detail.get("html_url", url) != url:
            raise ValueError("Invalid check URL")
        run_id, job_id = map(int, match.groups())
        run = runs[run_id]
        if (
            detail["app"]["id"] != 15368
            or detail["app"]["slug"] != "github-actions"
            or _positive(detail["id"]) != int(identity.check_id)
            or _positive(detail["check_suite"]["id"]) != run.suite
            or _positive(detail.get("run_attempt", run.execution.attempt)) != run.execution.attempt
            or detail["head_sha"] != subject.head_sha
            or detail["status"] != "completed"
            or detail["conclusion"] != check.conclusion.value
        ):
            raise ValueError("Unverified Actions check")
    attempt = _positive(runs[run_id].execution.attempt)
    native = api(f"/repos/{repository}/actions/jobs/{job_id}", verb="GET")
    if (
        _positive(native["id"]) != job_id
        or _positive(native["run_id"]) != run_id
        or _positive(native["run_attempt"]) != attempt
        or native["head_sha"] != subject.head_sha
        or ("run_url" in native and native["run_url"] != f"https://api.github.com/repos/{repository}/actions/runs/{run_id}")
        or native["check_run_url"] != f"https://api.github.com/repos/{repository}/check-runs/{check.execution.check_id}"
        or native["html_url"] != f"https://github.com/{repository}/actions/runs/{run_id}/job/{job_id}"
        or native["status"] != "completed"
        or native["conclusion"] != check.conclusion.value
    ):
        raise ValueError("Job identity changed")
    name = _clean_log_line(native["name"]) if len(native["name"]) <= 256 else ""
    try:
        bounded = partial(api, max_response_bytes=MAX_JOB_LOG_BYTES, max_download_seconds=20.0)
        status, lines = _excerpt(official_job_log(bounded, repository, job_id))
    except AttemptArchiveBudgetExceeded:
        status, lines = "log exceeds byte or time budget", ()
    except Exception:
        # Native transport errors may include signed URLs and response bodies.
        status, lines = "log unavailable or exceeds processing limit", ()
    return JobDiagnostic(ci_fact_identity(check), run_id, attempt, job_id, name if _safe(name) and _JOB_NAME.fullmatch(name) else "[withheld]", status, lines)


def _effective(api: Callable, subject: ObservationSubject, metadata: dict, workflows: list[WorkflowObservation]) -> dict[int, _Run]:
    runs = _pages(api, f"/repos/{subject.repository}/actions/runs", "workflow_runs", head_sha=subject.head_sha, max_total=100)
    selected = {}
    for fact in workflows:
        try:
            run = effective_pr_run(runs, metadata, subject.repository, subject.pr_number, subject.head_sha, fact.workflow_path, require_idle=True, workflow_id=int(fact.execution.workflow_id))
            if run and str(run["id"]) == fact.execution.run_id and run["run_attempt"] == fact.execution.attempt and run["conclusion"] == fact.conclusion.value:
                selected[run["id"]] = _Run(fact.execution, run["run_number"], _positive(run.get("check_suite_id")))
        except ValueError:
            continue
    return selected


def _encode(data: object) -> str:
    return json.dumps(data, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e")


@dataclass(frozen=True)
class SessionDiagnostics:
    jobs: tuple[JobDiagnostic, ...] = ()
    current: Callable[[], bool] | None = None

    def render(self, identities: tuple[str, ...]) -> str:
        # Never interpolate a name, log line or other provider text as instructions.
        checks = [item for item in identities[:64] if len(item) <= 100 and re.fullmatch(r"(?:check:[0-9]+:[0-9]+|workflow:[0-9]+:run:[0-9]+:attempt:[0-9]+)", item)]
        matched = {job.check for job in self.jobs}
        unavailable = [item for item in checks if item.startswith("check:") and item not in matched]
        return _encode({"admitted": checks, "omitted_identities": len(identities) - len(checks), "unavailable_checks": unavailable, "jobs": [asdict(job) for job in self.jobs]})


def session_diagnostics(github: object, authority: CIRepairAuthority, metadata: dict) -> SessionDiagnostics:
    """Join only admitted Actions checks to the effective exact-head PR workflow."""
    snapshot = authority.snapshot
    if not authority.allowed or snapshot is None or not snapshot.complete:
        return SessionDiagnostics()
    subject = snapshot.subject
    admitted = set(authority.failure_identities)
    failures = [fact for fact in authority.current_facts if ci_fact_identity(fact) in admitted]
    workflows = [fact for fact in failures if isinstance(fact, WorkflowObservation) and fact.workflow_path]
    checks = [fact for fact in failures if isinstance(fact, CheckObservation) and fact.execution.app_id == "15368"]
    if not workflows or not checks or len(failures) != len(admitted):
        return SessionDiagnostics()
    try:
        api = github.api_for(subject.repository, required_permissions={"actions": "read", "checks": "read"}, subsystem="github-ci-observer", extra_headers={"Cache-Control": "no-cache"})  # type: ignore[attr-defined]
        runs = _effective(api, subject, metadata, workflows)
    except Exception:
        return SessionDiagnostics()

    if not runs:
        return SessionDiagnostics()
    hints = dict(snapshot.retrieval_executions)
    jobs = []
    for check in checks[:_MAX_JOBS]:
        try:
            jobs.append(_read_job(api, subject, check, runs, hints.get(check.execution)))
        except Exception:
            # A missing association on one check cannot supply evidence for
            # that check or discard independent failures from other jobs.
            continue

    def current() -> bool:
        try:
            return _effective(api, subject, metadata, workflows) == runs
        except Exception:
            return False

    return SessionDiagnostics(tuple(jobs), current if jobs else None)
