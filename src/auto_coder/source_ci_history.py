"""Bounded native Actions history for one sealed complete-source plan generation."""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from datetime import timedelta
from time import sleep
from typing import cast

from .ci_shard_plan import SOURCE_SHARD_CAP, VerifiedPlan, _digest, _object
from .logger_config import get_logger
from .source_ci_contract import PlanSeal, digest, positive
from .source_ci_evidence import PLAN_JOB_NAME, WORKFLOW_NAME, WORKFLOW_PATH, ActionsPageMismatch, SourceEvidenceError, _all_pages, _artifact_name, _object_response, _time
from .util.gh_cache import GitHubGitDataClient

logger = get_logger(__name__)

QUALITY = "Source identity and quality"
AGGREGATE = "Complete source tests with Chromium"
QUALITY_STEPS = ("Install dependencies", "Establish exact clean source identity", "Check repository hygiene", "Black (check)", "isort (check)", "Flake8", "Mypy", "Test CLI entry point")
PLAN_STEPS = ("Bind exact source, inventory and attempt", "Collect complete current source tests and immutable shard plan", "Export exact dynamic matrix", "Retain immutable source plan even on failure")
SHARD_STEPS = (
    "Download sealed complete-source plan",
    "Provision rootless probe input tests",
    "Prepare Python-only management test fixture",
    "Install Chromium",
    "Verify real headless Chromium",
    "Observe source execution conditions",
    "Run complete required source selection",
    "Retain shard diagnostics",
)
AGGREGATE_STEPS = ("Download sealed complete-source plan", "Verify exact sealed source executions", "Combine complete-source coverage", "Upload combined source coverage", "Recheck native history after coverage upload")
JOB_CONCLUSIONS = ("success", "failure", "cancelled", "skipped", "timed_out", "neutral", "action_required", "stale")
MAX_GENERATION_ATTEMPTS = 10
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
# The native timeline records the actual outputs of each upload action, even on
# a later attempt which presents an alias of that job with another API ID.
STAMP = re.compile(r"Seal source (plan|shard) ([1-9][0-9]*) (?:sha256:)?([a-f0-9]{64})(?: ([a-f0-9]{64}))?")
Job = dict[str, object]


def shard_name(number: int, count: int) -> str:
    return f"Complete source tests ({number}/{count})"


def _steps(job: Job) -> list[Job]:
    steps = job.get("steps")
    if not isinstance(steps, list) or any(not isinstance(step, dict) or not isinstance(step.get("name"), str) for step in steps):
        raise SourceEvidenceError(f"Missing or malformed native steps for {job.get('name')}")
    return cast(list[Job], steps)


def _require_steps(job: Job, names: tuple[str, ...], *, failed_shard: bool = False) -> None:
    steps = _steps(job)
    previous = -1
    earliest = _time(job.get("started_at"), "native job start")
    end = _time(job.get("completed_at"), "native job completion")
    for name in names:
        matches = [index for index, step in enumerate(steps) if step["name"] == name]
        if len(matches) != 1 or matches[0] <= previous:
            raise SourceEvidenceError(f"Missing, duplicate or out-of-order native step {job.get('name')}/{name}")
        previous = matches[0]
        step = steps[previous]
        allowed = JOB_CONCLUSIONS if failed_shard and name == SHARD_STEPS[-2] else ("success",)
        if step.get("status") != "completed" or step.get("conclusion") not in allowed:
            raise SourceEvidenceError(f"Unsuccessful native step {job.get('name')}/{name}")
        started = _time(step.get("started_at"), "native step start")
        finished = _time(step.get("completed_at"), "native step completion")
        if not earliest <= started <= finished <= end:
            raise SourceEvidenceError(f"Conflicting native step chronology {job.get('name')}/{name}")
        earliest = finished


def _marker(job: Job, prefix: str) -> str:
    markers = [str(step["name"]) for step in _steps(job) if str(step["name"]).startswith(prefix)]
    if len(markers) != 1:
        raise SourceEvidenceError(f"Missing or ambiguous {prefix} marker for {job.get('name')}")
    return markers[0]


def _producer_seal(job: Job, *, planner: bool) -> re.Match[str]:
    marker = _marker(job, "Seal source")
    match = STAMP.fullmatch(marker)
    kind = "plan" if planner else "shard"
    expects_conditions = not planner
    if not match or match[1] != kind or bool(match[4]) != expects_conditions:
        raise SourceEvidenceError(f"Invalid native upload seal for {job.get('name')}")
    names = PLAN_STEPS if planner else SHARD_STEPS
    # A superseded failed shard must still have completed the prerequisites
    # and sealed the pre-test observation needed to compare retry conditions.
    _require_steps(job, (*names, marker), failed_shard=not planner and job.get("conclusion") != "success")
    return match


def _require_proof(job: Job, expected: str) -> None:
    proof = _marker(job, "Complete source proof")
    if proof != f"Complete source proof {expected}":
        raise SourceEvidenceError("Aggregate proof conflicts with the producing attempts")
    _require_steps(job, (*AGGREGATE_STEPS, proof))


def check_id(job: Job, repository: str) -> int:
    identifier = positive(job.get("id"), "native job ID")
    if job.get("check_run_url") != f"https://api.github.com/repos/{repository}/check-runs/{identifier}":
        raise SourceEvidenceError(f"Unverifiable native check run for {job.get('name')}")
    return identifier


def _job_identity(job: Job, native: Job, repository: str) -> None:
    if (
        positive(job.get("run_id"), "native run") != native["id"]
        or positive(job.get("run_attempt"), "native attempt") != native["run_attempt"]
        or job.get("workflow_name") != WORKFLOW_NAME
        or job.get("head_sha") != native["head_sha"]
        or job.get("run_url") != f"https://api.github.com/repos/{repository}/actions/runs/{native['id']}"
    ):
        raise SourceEvidenceError(f"Job identity conflicts with native attempt {native['run_attempt']}")
    check_id(job, repository)


def _dependency_order(jobs: list[Job]) -> None:
    by_name = {job["name"]: job for job in jobs}
    planned = _time(by_name[PLAN_JOB_NAME].get("completed_at"), "planner completion")
    aggregate = _time(by_name[AGGREGATE].get("started_at"), "aggregate start")
    for job in jobs:
        if job["name"] == AGGREGATE:
            continue
        if job["name"] not in (QUALITY, PLAN_JOB_NAME) and _time(job.get("started_at"), "shard start") < planned:
            raise SourceEvidenceError("Native shard started before the planner completed")
        if _time(job.get("completed_at"), "dependency completion") > aggregate:
            raise SourceEvidenceError(f"Aggregate started before its dependency completed: {job['name']}")


def require_publishable_attempt(run: Job, jobs: list[Job], repository: str) -> None:
    """Check the native, same-attempt main gates before a *new* tag write.

    The publisher never downloads or executes a test artifact. It requires the
    sealed aggregate's final native step and independently rules out aliases.
    """
    if run.get("event") != "push" or run.get("head_branch") != "main" or _object(run.get("repository"), "native repository").get("full_name") != repository:
        raise SourceEvidenceError("Publication requires the original repository's main push")
    started = _time(run.get("run_started_at"), "main attempt start")
    count = len(jobs) - 3
    expected = {QUALITY, PLAN_JOB_NAME, AGGREGATE, *(shard_name(i, count) for i in range(1, count + 1))}
    if not 1 <= count <= SOURCE_SHARD_CAP or {job.get("name") for job in jobs} != expected or len({positive(job.get("id"), "job") for job in jobs}) != len(jobs):
        raise SourceEvidenceError("Publication lacks a complete native planning and shard inventory")
    artifacts: set[int] = set()
    for job in jobs:
        _job_identity(job, run, repository)
        if job.get("status") != "completed" or job.get("conclusion") != "success" or not started <= _time(job.get("started_at"), "native job start") <= _time(job.get("completed_at"), "native job completion"):
            raise SourceEvidenceError(f"Publication cannot use an aliased or unsuccessful execution of {job.get('name')}")
        if job["name"] == AGGREGATE:
            _require_proof(job, str(run["run_attempt"]))
        elif job["name"] == QUALITY:
            _require_steps(job, QUALITY_STEPS)
        else:
            artifact = int(_producer_seal(job, planner=job["name"] == PLAN_JOB_NAME)[2])
            if artifact in artifacts:
                raise SourceEvidenceError("Multiple source jobs claim the same immutable upload")
            artifacts.add(artifact)
    _dependency_order(jobs)


def _alias(job: Job, prior: Job) -> bool:
    # GitHub creates new API job IDs, check URLs, attempt numbers and created_at
    # values for retained matrix cells. Those are not proof of a new execution.
    stable = ("name", "status", "conclusion", "started_at", "completed_at", "runner_id", "runner_name", "labels", "steps")
    return all(key in job and job[key] == prior.get(key) for key in stable)


def _run_identity(run: Job, plan: VerifiedPlan, run_id: int, attempt: int, current: bool, *, fetching_plan: bool = False) -> None:
    origin = plan.context.origin
    repository = _object(run.get("repository"), "native repository")
    contract = _object(origin["execution_contract"], "execution contract")
    expected = {"id": run_id, "run_attempt": attempt, "head_sha": origin["run_head_sha"], "event": origin["event_name"], "path": WORKFLOW_PATH}
    # With limited runner capacity GitHub can report a queued run even
    # after matrix jobs have started. Only reading the plan can use that
    # state. The aggregate still needs its own active attempt and check.
    statuses: tuple[str, ...] = ("in_progress",) if current else ("completed",)
    if current and fetching_plan:
        statuses = ("queued", "in_progress")
    if (
        any(type(run.get(key)) is not type(value) or run.get(key) != value for key, value in expected.items())
        or run.get("status") not in statuses
        or repository.get("full_name") != plan.context.repository
        or repository.get("id") != contract["repository_id"]
        or (current and run.get("conclusion") is not None)
        or (not current and run.get("conclusion") not in ("success", "failure", "cancelled", "timed_out"))
    ):
        raise SourceEvidenceError(f"Foreign, unfinished or superseded native workflow attempt {attempt}")


def _job_inventory(client: GitHubGitDataClient, plan: VerifiedPlan, native: Job, expected: set[str]) -> list[Job]:
    run_id, attempt = native["id"], native["run_attempt"]
    jobs = _all_pages(client, f"actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs", limit=100)
    # Before dispatch the matrix and aggregate need not have been scheduled.
    # In that phase only the planner is required, once per attempt.
    if expected == {PLAN_JOB_NAME}:
        jobs = [job for job in jobs if job.get("name") == PLAN_JOB_NAME]
    if len(jobs) != len(expected) or {job.get("name") for job in jobs} != expected:
        raise SourceEvidenceError(f"Duplicate, missing or foreign native jobs in attempt {attempt}")
    for job in jobs:
        _job_identity(job, native, plan.context.repository)
    return jobs


@dataclass(frozen=True)
class History:
    fingerprint: str
    planner: Job
    quality: Job
    aggregate: Job
    shards: tuple[tuple[Job, ...], ...]
    artifacts: dict[str, Job]
    workflow_id: int


def _executions(client: GitHubGitDataClient, plan: VerifiedPlan, seal: PlanSeal, run_id: int, attempt: int, aggregate_check: int | None) -> tuple[Job, dict[str, list[Job]], list[object]]:
    """Resolve every actual execution. The last actual result supersedes *all* earlier results."""
    if not 0 <= attempt - seal.attempt < MAX_GENERATION_ATTEMPTS:
        raise SourceEvidenceError("Source generation exceeds the bounded attempt history")
    base = f"actions/runs/{run_id}"
    current = _object_response(client, base, "latest native run")
    _run_identity(current, plan, run_id, attempt, True, fetching_plan=aggregate_check is None)
    workflow_id = positive(current.get("workflow_id"), "native workflow ID")
    shard_names = [shard_name(number, len(plan.shards)) for number in range(1, len(plan.shards) + 1)]
    required = (PLAN_JOB_NAME,) if aggregate_check is None else (QUALITY, PLAN_JOB_NAME, AGGREGATE, *shard_names)
    executions: dict[str, list[Job]] = {name: [] for name in required}
    identities: set[int] = set()
    records: list[object] = [workflow_id]
    previous_start = previous_end = None
    for n in range(seal.attempt, attempt + 1):
        run = _object_response(client, f"{base}/attempts/{n}", "native run attempt")
        _run_identity(run, plan, run_id, n, n == attempt, fetching_plan=aggregate_check is None)
        started = _time(run.get("run_started_at"), "attempt start")
        if run.get("workflow_id") != workflow_id or (previous_start and started <= previous_start) or (previous_end and started < previous_end) or (n == attempt and run["run_started_at"] != current.get("run_started_at")):
            raise SourceEvidenceError(f"Conflicting native workflow history at attempt {n}")
        previous_start = started
        jobs = _job_inventory(client, plan, run, set(executions))
        if aggregate_check is not None:
            _dependency_order(jobs)
            if run.get("conclusion") == "success" and any(job.get("conclusion") != "success" for job in jobs):
                raise SourceEvidenceError("Successful native attempt contradicts its job results")
        records.append([n, run["run_started_at"], run.get("conclusion")])
        for job in sorted(jobs, key=lambda value: str(value["name"])):
            name = str(job["name"])
            job_id = positive(job["id"], "native job ID")
            if job_id in identities:
                raise SourceEvidenceError("Native job ID occurs in multiple attempts")
            identities.add(job_id)
            previous = executions[name]
            began = _time(job.get("started_at"), f"start of {name}")
            if name == AGGREGATE and n == attempt:
                if job.get("status") != "in_progress" or job.get("conclusion") is not None or check_id(job, plan.context.repository) != aggregate_check or began < started:
                    raise SourceEvidenceError("Aggregate is no longer the current native execution")
                # Its other steps advance while we verify. The sender identity cannot.
                records.append([name, job_id, aggregate_check, job["started_at"]])
                previous.append(job)
                continue
            records.append(job)
            finished = _time(job.get("completed_at"), f"end of {name}")
            if job.get("status") != "completed" or job.get("conclusion") not in JOB_CONCLUSIONS or finished < began:
                raise SourceEvidenceError(f"Native execution has unknown or unfinished result: {name}")
            previous_end = max(previous_end, finished) if previous_end else finished
            if began < started:
                if not previous or not _alias(job, previous[-1]):
                    raise SourceEvidenceError(f"Unresolved or contradictory native alias in attempt {n}: {name}")
                continue
            if name == PLAN_JOB_NAME and previous:
                raise SourceEvidenceError("A newer planning execution invalidated the selected generation")
            if previous and began <= _time(previous[-1]["completed_at"], "prior completion"):
                raise SourceEvidenceError(f"Overlapping or ambiguous execution of {name}")
            if name == QUALITY and job["conclusion"] == "success":
                _require_steps(job, QUALITY_STEPS)
            if name == AGGREGATE and job["conclusion"] == "success":
                _require_proof(job, str(n) if n == seal.attempt else "mixed")
                if run.get("conclusion") != "success":
                    raise SourceEvidenceError("Successful aggregate contradicts the native attempt")
            previous.append(job)
    for name, jobs_for_name in executions.items():
        if name != AGGREGATE and jobs_for_name[-1].get("conclusion") != "success":
            raise SourceEvidenceError(f"Latest actual execution was not successful: {name}")
    planner = executions[PLAN_JOB_NAME][-1]
    contract = _object(plan.context.origin["execution_contract"], "execution contract")
    if check_id(planner, plan.context.repository) != contract.get("planner_check_id") or planner["run_attempt"] != seal.attempt:
        raise SourceEvidenceError("Planner check run does not match the sealed plan")
    return current, executions, records


def _unchanged(client: GitHubGitDataClient, plan: VerifiedPlan, run_id: int, attempt: int, current: Job, *, fetching_plan: bool = False) -> None:
    # A newer attempt can be admitted while the paginated job and artifact
    # reads are in flight. Bracket every adjudication with latest-run reads.
    latest = _object_response(client, f"actions/runs/{run_id}", "latest native run")
    _run_identity(latest, plan, run_id, attempt, True, fetching_plan=fetching_plan)
    if latest.get("workflow_id") != current["workflow_id"] or latest.get("run_started_at") != current["run_started_at"]:
        raise SourceEvidenceError("Native run changed during source adjudication")


def _require_plan_upload(artifacts: dict[str, Job], plan: VerifiedPlan, seal: PlanSeal, job: Job) -> None:
    planner = upload(artifacts, plan, job, None)
    if planner.artifact_id != seal.artifact_id or planner.sha256 != seal.sha256:
        raise SourceEvidenceError("Plan archive differs from the native planning job upload")


def verify_planner(client: GitHubGitDataClient, plan: VerifiedPlan, seal: PlanSeal, run_id: int, attempt: int, artifact: Job) -> None:
    """Admit only the actual planner's own sealed upload before native dispatch."""
    current, executions, _ = _executions(client, plan, seal, run_id, attempt, None)
    _require_plan_upload({_artifact_name(run_id, seal.attempt): artifact}, plan, seal, executions[PLAN_JOB_NAME][-1])
    _unchanged(client, plan, run_id, attempt, current, fetching_plan=True)


def history(client: GitHubGitDataClient, plan: VerifiedPlan, seal: PlanSeal, run_id: int, attempt: int, aggregate_check: int) -> History:
    # An upload can coincide with pagination. Discard the entire observation,
    # including its job history, before reading the same run again from page one.
    for delay in (1, 2, None):
        current, executions, records = _executions(client, plan, seal, run_id, attempt, aggregate_check)
        try:
            inventory = _all_pages(client, f"actions/runs/{run_id}/artifacts", "artifacts", limit=2000)
            break
        except ActionsPageMismatch as error:
            if delay is None:
                raise
            logger.warning(f"{error}. Rechecking source run {run_id} attempt {attempt} in {delay}s")
            sleep(delay)
    planner = executions[PLAN_JOB_NAME][-1]
    quality = executions[QUALITY][-1]
    artifacts: dict[str, Job] = {}
    for artifact in inventory:
        artifact_name = str(artifact.get("name"))
        if not artifact_name.startswith(("source-test-plan-", "source-test-shard-")):
            continue
        if artifact_name in artifacts:
            raise SourceEvidenceError(f"Duplicate native source artifact {artifact_name}")
        artifacts[artifact_name] = artifact
    records.append(artifacts)
    _require_plan_upload(artifacts, plan, seal, planner)
    _unchanged(client, plan, run_id, attempt, current)
    shards = tuple(tuple(executions[shard_name(number, len(plan.shards))]) for number in range(1, len(plan.shards) + 1))
    return History(_digest(records), planner, quality, executions[AGGREGATE][-1], shards, artifacts, positive(current["workflow_id"], "native workflow ID"))


@dataclass(frozen=True)
class Upload:
    artifact_id: int
    sha256: str
    conditions_sha256: str
    size: int


def _require_artifact(artifact: Job | None, name: str, artifact_id: int, sha256: str) -> Job:
    if artifact is None or artifact.get("name") != name or artifact.get("id") != artifact_id or artifact.get("digest") != "sha256:" + sha256 or artifact.get("expired") is not False:
        raise SourceEvidenceError(f"Missing, substituted or expired source archive {name}")
    return artifact


def plan_artifact(client: GitHubGitDataClient, seal: PlanSeal, run_id: int) -> Job:
    # Other shards may still be uploading. Fetch the immutable planner record
    # directly instead of paginating an unrelated changing artifact inventory.
    artifact = _object_response(client, f"actions/artifacts/{seal.artifact_id}", "source plan archive")
    return _require_artifact(artifact, _artifact_name(run_id, seal.attempt), seal.artifact_id, seal.sha256)


def upload(artifacts: dict[str, Job], plan: VerifiedPlan, job: Job, shard: int | None) -> Upload:
    """Verify immutable artifact ID and digest recorded by this exact native upload step."""
    run_id, attempt = positive(job["run_id"], "run"), positive(job["run_attempt"], "attempt")
    name = _artifact_name(run_id, attempt, shard)
    match = _producer_seal(job, planner=shard is None)
    upload_step = PLAN_STEPS[-1] if shard is None else SHARD_STEPS[-1]
    step = next(step for step in _steps(job) if step["name"] == upload_step)
    artifact = _require_artifact(artifacts.get(name), name, int(match[2]), match[3])
    created = _time(artifact.get("created_at"), "native upload time")
    identity = _object(artifact.get("workflow_run"), "native artifact provenance")
    contract = _object(plan.context.origin["execution_contract"], "execution contract")
    if (
        identity.get("id") != run_id
        or identity.get("repository_id") != contract["repository_id"]
        or identity.get("head_sha") != plan.context.origin["run_head_sha"]
        or not _time(step.get("started_at"), "upload start") - timedelta(seconds=5) <= created <= _time(step.get("completed_at"), "upload completion") + timedelta(seconds=5)
    ):
        raise SourceEvidenceError(f"Source archive was not uploaded by its producer: {name}")
    return Upload(int(match[2]), match[3], match[4] or "", positive(artifact.get("size_in_bytes"), "archive size"))


def archive_members(client: GitHubGitDataClient, artifact_id: int, sha256: str, selected: set[str], *, size: int = MAX_ARTIFACT_BYTES, timing: bool = False) -> dict[str, bytes]:
    """Read only bounded, unique regular files from the original digest-verified archive."""
    if not 0 < size <= MAX_ARTIFACT_BYTES:
        raise SourceEvidenceError("Oversized source evidence archive")
    raw = client.download_actions_artifact(artifact_id, max_bytes=size)
    if len(raw) > size or digest(raw) != sha256:
        raise SourceEvidenceError(f"Archive digest mismatch for artifact {artifact_id}")
    members: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if len(archive.infolist()) > 2048 or sum(entry.file_size for entry in archive.infolist()) > 192 * 1024 * 1024:
                raise SourceEvidenceError("Source archive exceeds bounds")
            for entry in archive.infolist():
                name = entry.filename
                if name not in selected and not (timing and re.fullmatch(r"timing/timing-[A-Za-z0-9._-]+\.jsonl", name)):
                    continue
                if name in members or entry.is_dir() or entry.external_attr >> 28 not in (0, 8):
                    raise SourceEvidenceError(f"Ambiguous source evidence member: {name}")
                members[name] = archive.read(entry)
    except (zipfile.BadZipFile, RuntimeError, OSError) as error:
        raise SourceEvidenceError(f"Invalid source archive {artifact_id}") from error
    if not selected.issubset(members):
        raise SourceEvidenceError(f"Required source evidence missing in artifact {artifact_id}")
    return members
