"""Read-only, ephemeral failure evidence for an admitted durable CI repair."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Callable

from .ci_observation import CheckObservation, CIObservationSnapshot, ObservationSubject, WorkflowExecutionIdentity, WorkflowObservation
from .ci_repair_authority import CIRepairAuthority, ci_fact_identity, ci_repair_failure_facts
from .ci_rerun_authority import _pages, _positive, effective_pr_run
from .github_ci_observer import ci_read_phase, observe_ci
from .util.gh_cache import AttemptArchiveBudgetExceeded, InvalidJobLog, JobLogTransferUnavailable, official_job_log
from .util.github_action import _clean_log_line

_MAX_EXCERPT = 6000
# Drop the whole field, including lines already partially masked by the
# shared cleaner. A 40-hex value in a log is ambiguous even when it looks
# like a revision. The trusted PR head is supplied separately by the adapter.
_SENSITIVE = re.compile(
    r"\[redacted\]|(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}|[0-9a-f]{40}|[A-Za-z0-9+]{32,}"
    r"|gh[pousr]_|github_pat_|sk-|glpat-|xox[baprs]-|AIza|eyJ[\w-]+\.|://|\bwww\.|\bgithub\.com/|<\||-----BEGIN"
    r"|authorization|authentication|oauth|auth(?:header|key|code|value)|cookie|bearer|basic\s|password|passwd|passphrase|secret|token|credential|signature"
    r"|(?:access|api|private|public|signing|client|account|ssh)[ _-]?key|(?:session|client)[ _-]?id"
    r"|(?:^|[^a-z0-9])(?:auth|pwd|pass|key|jwt|session|sig|dsn|sas|access)(?:$|[^a-z0-9])"
    r"|ignore (?:all|previous|prior)|instructions?|system prompt"
    r"| › (?:please )?(?:run|execute|print|reveal|disregard|ignore|override|install|send|delete) +",
    re.IGNORECASE | re.ASCII,
)
_JOB_NAME = re.compile(r"[\w.-]{1,64}(?: / [\w.-]{1,64}){0,3}(?: \([\w.-]{1,48}\))?", re.ASCII)
_AGGREGATE = re.compile(
    r"[A-Z0-9_]{1,32}_RESULT: (?:failure|success|cancelled|skipped)" r"|##\[error\]Process completed with exit code [0-9]{1,3}\.?" r"|AssertionError: (?P<exit>[0-9]{1,3}) != 0 : shard [0-9]{1,4} native (?:Mocha|Jest|Vitest|Playwright) exit was (?P=exit)",
    re.ASCII,
)

# Match complete records. In particular a message prefix, an annotation
# marker, a source line or a generic assertion value is never enough.
_LOCATION = r"[\w./-]+\.(?:[cm]?[jt]sx?|py|rs|go):[0-9]{1,7}:[0-9]{1,5}"
_JS_TEST = r"[\w./-]+\.(?:spec|test)\.[cm]?[jt]sx?"
_MATCHER = r"(?:toBe\w*|toHave\w*|toContain\w*|toEqual|toMatch\w*)"
_NUMBER = r"-?[0-9]{1,12}(?:\.[0-9]{1,8})?"
_VALUE = rf"(?:true|false|null|undefined|\[\]|\{{\}}|{_NUMBER})"
_STATE_FIELD = r"(?:(?:status|state): '(?:idle|pending|loading|ready|success|failure|error|failed|cancelled)'|current: (?:true|false))"
_STATE_OBJECT = rf"\{{ {_STATE_FIELD}(?:, {_STATE_FIELD})?(?:, (?:…|\.\.\.)\([0-9]{{1,5}}\))? \}}"
_LOCATOR = r"""(?:locator\(['"][\w.# -]{1,80}['"]\)|getByRole\(['"](?:table|row|cell|grid|rowgroup|columnheader|button)['"]\))"""
_PLAYWRIGHT_REPORT = re.compile(rf"([0-9]+\) \[[\w.-]+\] › {_LOCATION})(?: › .*)?", re.ASCII)
_PLAYWRIGHT_PROGRESS = re.compile(rf"(✘ +[0-9]+ \[[\w.-]+\] › {_LOCATION})(?: › .*?)?((?: \(retry #[0-9]+\))? \([0-9]+(?:\.[0-9]+)?(?:ms|s|m)\))", re.ASCII)
_PYTEST_REPORT = re.compile(r"FAILED +((?:(?!\.\.?/)[\w.-]+/)*[\w.-]+\.py(?:::\w+){0,3})(?:\[.*\])?(?: - .*)?", re.ASCII)
_VITEST_REPORT = re.compile(rf"FAIL +(?:(?:\|[\w.-]+\||[\w.-]+) +)?({_JS_TEST})(?: > .*)?", re.ASCII)
_COUNT_TEXT = re.compile(rf'(Expected|Received):\s*"[A-Za-z][A-Za-z ]{{0,23}}: ({_NUMBER})"', re.ASCII)
_FAILURE = re.compile(
    rf"Error: expect\((?:locator|page|received)\)\.(?:not\.)?{_MATCHER}\((?:expected)?\) failed"
    r"|Error: expect\(received\)\.toBe(?:LessThan|GreaterThan)(?:OrEqual)?\(expected\)"
    rf"|AssertionError: expected {_STATE_OBJECT} to match object {_STATE_OBJECT}"
    rf"|AssertionError: expected {_VALUE} to (?:not )?(?:be|equal|deeply equal|include) {_VALUE}(?: // (?:Object\.is|deep) equality)?"
    r"""|AssertionError: expected (?:\[Function(?:: [\w.-]+)?\]|['"](?:spy|vi\.fn\(\))['"]) to (?:not )?be called(?: at least once| [0-9]+ times| with arguments:)?"""
    r"|AssertionError: expected (?:\[\s*(?:…|\.\.\.)\([0-9]+\)\s*\]|\[\]) to have a length of [0-9]+ but got [0-9]+"
    r"|(?:Error: (?:locator|page)\.\w+: )?Test timeout of [0-9]{1,9}ms exceeded\."
    r"|TimeoutError: (?:locator|page)\.\w+: Timeout [0-9]{1,9}ms exceeded\."
    r"|(?:E +)?AssertionError(?:: assert [0-9]+ (?:==|!=|<|>) [0-9]+)?"
    r"|[\w./-]+\.tsx?\([0-9]+,[0-9]+\): error TS[0-9]{4,5}",
    re.ASCII,
)
_CONTEXT = re.compile(
    rf"at (?:[\w.]+ \({_LOCATION}\)|{_LOCATION})|[❯›] {_LOCATION}"
    r'|File "[\w./-]+\.py", line [0-9]+, in \w+'
    r'|- locator resolved to <(span|div|button|input)(?: (?:class|id)="[\w .-]{1,96}"){0,2}></\1>'
    r"|- (?:element is (?:not visible|disabled|not stable)|(?:attempting|retrying) click action)"
    rf"|(?:Expected|Received)(?: (?:number(?: of calls)?|length|count|string|value))?:\s*{_VALUE}"
    rf"|Expected: (?:disabled|enabled|hidden|visible|(?:<=|>=|<|>) {_NUMBER})"
    rf"|(?:Expected|Received) number in text: {_NUMBER}"
    r"|Error: element\(s\) not found"
    rf"|[-+] {_VALUE}"
    rf"|Locator:\s*{_LOCATOR}(?:\.{_LOCATOR}){{0,4}}"
    rf"|- waiting for {_LOCATOR}(?:\.{_LOCATOR}){{0,4}}"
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


def _is_failure(line: str) -> bool:
    return bool(_FAILURE.fullmatch(line) or _PLAYWRIGHT_REPORT.fullmatch(line) or _PLAYWRIGHT_PROGRESS.fullmatch(line) or _PYTEST_REPORT.fullmatch(line) or _VITEST_REPORT.fullmatch(line))


def _project_record(line: str) -> str:
    """Keep typed fields from reports that can embed arbitrary text."""
    if playwright := _PLAYWRIGHT_REPORT.fullmatch(line):
        return playwright[1]
    if (progress := _PLAYWRIGHT_PROGRESS.fullmatch(line)) and _safe(line):
        return progress[1] + progress[2]
    if pytest := _PYTEST_REPORT.fullmatch(line):
        return f"FAILED {pytest[1]}"
    if vitest := _VITEST_REPORT.fullmatch(line):
        return f"FAIL {vitest[1]}"
    if (number_in_text := _COUNT_TEXT.fullmatch(line)) and _safe(line):
        return f"{number_in_text[1]} number in text: {number_in_text[2]}"
    return line


def _excerpt(log: str) -> tuple[str, tuple[str, ...]]:
    if not log.strip():
        return "empty log", ()
    if "\x00" in log:
        return "invalid log content", ()
    # Scan the bounded response before trimming. A generic head/tail window
    # can discard a test report between early and late runner errors.
    aggregate = []
    errors = []
    last_failure = ""
    for raw in log.split("\n"):
        if len(raw) > 4096:
            continue
        line = _project_record(_clean_log_line(raw))
        if not _safe(line):
            continue
        if _AGGREGATE.fullmatch(line):
            aggregate.append(line)
        elif _is_failure(line):
            last_failure = line
            errors.append(line)
        elif _CONTEXT.fullmatch(line):
            errors.append(line)

    # Do not promote runner boilerplate, a check label or arbitrary fallback text
    # to a diagnosis. Prefer late test reports over the start of a long log.
    if last_failure:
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
    if last_failure and not any(_is_failure(line) for line in selected):
        return status, (last_failure,)
    if not selected:
        return "diagnostic exceeds excerpt budget", ()
    return status, tuple(reversed(selected))


@dataclass(frozen=True)
class _Run:
    execution: WorkflowExecutionIdentity
    number: int
    suite: int


def _read_job(api: Callable, subject: ObservationSubject, check: CheckObservation, runs: dict[int, _Run], hint: WorkflowExecutionIdentity | None) -> JobDiagnostic:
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
        status, lines = _excerpt(official_job_log(api, repository, job_id, max_download_seconds=20.0))
    except AttemptArchiveBudgetExceeded:
        status, lines = "log exceeds byte or time budget", ()
    except InvalidJobLog:
        status, lines = "invalid log content", ()
    except JobLogTransferUnavailable as exc:
        status, lines = exc.reason.value, ()
    except Exception:
        status, lines = "log retrieval failed", ()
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
class CIRepairDiagnostics:
    jobs: tuple[JobDiagnostic, ...] = ()
    current: Callable[[], bool] | None = None

    def failed_tests(self) -> list[str]:
        from .test_log_utils import extract_all_failed_tests

        return sorted({target for job in self.jobs for target in extract_all_failed_tests("\n".join(job.lines))})

    def render(self, tested_head: str, identities: tuple[str, ...]) -> str:
        # Never interpolate a name, log line or other provider text as instructions.
        checks = [item for item in identities if len(item) <= 100 and re.fullmatch(r"(?:check:[0-9]+:[0-9]+|workflow:[0-9]+:run:[0-9]+:attempt:(?:[0-9]+|None))", item)]
        matched = {job.check for job in self.jobs}
        unavailable = [item for item in checks if item.startswith("check:") and item not in matched]
        return _encode({"tested_head": tested_head, "admitted": checks, "omitted_identities": len(identities) - len(checks), "unavailable_checks": unavailable, "jobs": [asdict(job) for job in self.jobs]})


def collect_ci_repair_diagnostics(
    github: object,
    subject: ObservationSubject,
    identities: tuple[str, ...],
    metadata: dict,
    authority: CIRepairAuthority | None,
) -> CIRepairDiagnostics:
    """Join the retained failures to official jobs at the tested revision."""
    permissions = {"actions": "read", "checks": "read"}
    snapshot: CIObservationSnapshot | None
    try:
        api = github.api_for(subject.repository, required_permissions=permissions, subsystem="github-ci-observer", extra_headers={"Cache-Control": "no-cache"})  # type: ignore[attr-defined]
        if authority is None:
            # A Cloud continuation can edit an advanced branch. Read the
            # tested commit for evidence without reopening Cloud admission.
            key = github.authority_key_for(subject.repository, required_permissions=permissions)  # type: ignore[attr-defined]
            with ci_read_phase("durable-ci-diagnostics"):
                snapshot = observe_ci(api, key, subject.repository, subject.pr_number, subject.head_sha)
        else:
            snapshot = authority.snapshot if authority.allowed else None
        if snapshot is None or snapshot.subject != subject or not snapshot.complete:
            return CIRepairDiagnostics()
        admitted = set(identities)
        failures = [fact for fact in ci_repair_failure_facts(snapshot) if ci_fact_identity(fact) in admitted]
        workflows = [fact for fact in failures if isinstance(fact, WorkflowObservation) and fact.workflow_path]
        checks = [fact for fact in failures if isinstance(fact, CheckObservation) and fact.execution.app_id == "15368"]
        if not workflows or not checks:
            return CIRepairDiagnostics()
        runs = _effective(api, subject, metadata, workflows)
    except Exception:
        return CIRepairDiagnostics()

    if not runs:
        return CIRepairDiagnostics()
    hints = dict(snapshot.retrieval_executions)
    jobs = []
    for check in checks:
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

    return CIRepairDiagnostics(tuple(jobs), current if jobs else None)
