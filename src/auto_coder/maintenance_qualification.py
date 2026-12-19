"""Trusted launch and read-only proof for the single legacy maintenance ref."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import tempfile
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast

from .ci_shard_plan import CONTEXT_SCHEMA, VerifiedPlan, _canonical, read_plan
from .source_ci_evidence import _all_pages, _object_response, _time, verify_source_job_evidence
from .tested_source_refs import REQUIRED_JOBS, TestedSourceError, _require_sha
from .util.gh_cache import GitHubGitDataClient

REPOSITORY = "outliner-online/auto-coder"
BRANCH = "release-maintenance"
WORKFLOW_PATH = ".github/workflows/qualify-maintenance-source.yml"
WORKFLOW_NAME = "Qualify Legacy Maintenance Source"
LAUNCH_JOB = "Bind maintenance launch"
SCHEMA = "legacy-maintenance-qualification-v2"
LAUNCH_SCHEMA = "legacy-maintenance-launch-v1"
# Match the existing complete-source selector and candidate-owned harness inputs.
# The receipt producer is separately staged by the trusted launch, not imported
# from the candidate's scripts/source_ci_receipt_plugin.py.
SELECTORS = ("-m", "not opencode_live", "--cov=src/auto_coder", "--cov-report=")
HARNESS = ("tests/conftest.py", "tests/ci_timing_plugin.py", "tests/pytest_fault_diagnostics.py", "scripts/ci_shard_plugin.py", "src/auto_coder/ci_shard_plan.py", "src/auto_coder/source_ci_evidence.py")
SEMANTIC_ENV = ("AUTO_CODER_REQUIRE_BROWSER", "AUTO_CODER_IMMEDIATE_TEST_FAILURES")


@dataclass(frozen=True)
class MaintenancePolicy:
    repository: str
    branch: str
    workflow_revision: str
    workflow_id: int

    def validate(self) -> None:
        if self.repository != REPOSITORY or self.branch != BRANCH:
            raise TestedSourceError("maintenance policy must select outliner-online/auto-coder refs/heads/release-maintenance")
        _require_sha(self.workflow_revision, "trusted workflow revision")
        if type(self.workflow_id) is not int or self.workflow_id <= 0:
            raise TestedSourceError("trusted workflow ID is missing")


def _content(client: GitHubGitDataClient, path: str, sha: str) -> bytes:
    data = _object_response(client, f"contents/{path}?ref={sha}", "source content")
    content = data.get("content")
    if data.get("encoding") != "base64" or not isinstance(content, str):
        raise TestedSourceError("source content unavailable")
    return base64.b64decode(content.replace("\n", ""), validate=True)


def _tip(client: GitHubGitDataClient, policy: MaintenancePolicy, sha: str) -> None:
    ref = _object_response(client, f"git/ref/heads/{policy.branch}", "maintenance branch")
    target = ref.get("object")
    if ref.get("ref") != f"refs/heads/{policy.branch}" or not isinstance(target, dict) or target.get("type") != "commit" or target.get("sha") != sha:
        raise TestedSourceError("maintenance branch no longer selects the requested landed SHA")


def _run(client: GitHubGitDataClient, policy: MaintenancePolicy, run_id: int, attempt: int, *, completed: bool) -> dict[str, object]:
    policy.validate()
    if any(type(value) is not int or value <= 0 for value in (run_id, attempt)):
        raise TestedSourceError("run and attempt must be positive integers")
    run = _object_response(client, f"actions/runs/{run_id}/attempts/{attempt}", "maintenance run")
    expected: dict[str, object] = {"id": run_id, "run_attempt": attempt, "workflow_id": policy.workflow_id, "head_sha": policy.workflow_revision, "head_branch": "main", "event": "workflow_dispatch", "path": WORKFLOW_PATH}
    if completed:
        expected.update(status="completed", conclusion="success")
    repository = run.get("repository")
    if not isinstance(repository, dict) or repository.get("full_name") != policy.repository or any(run.get(key) != value for key, value in expected.items()):
        raise TestedSourceError("not the exact trusted main workflow dispatch attempt")
    return run


def launch_name(run_id: int, attempt: int) -> str:
    return f"maintenance-launch-{run_id}-{attempt}"


def _binding(policy: MaintenancePolicy, sha: str, run_id: int, attempt: int) -> dict[str, object]:
    return {"schema": LAUNCH_SCHEMA, **asdict(policy), "source_sha": sha, "run_id": run_id, "run_attempt": attempt, "workflow_path": WORKFLOW_PATH, "workflow_ref": f"{REPOSITORY}/{WORKFLOW_PATH}@refs/heads/main"}


def launch_context(binding: dict[str, object]) -> dict[str, object]:
    return {
        "schema_version": CONTEXT_SCHEMA,
        "repository": REPOSITORY,
        "profile_id": "source-required-v1",
        "checkout_sha": binding["source_sha"],
        "pytest_args": list(SELECTORS),
        "harness_files": list(HARNESS),
        "semantic_environment": list(SEMANTIC_ENV),
        "origin": {
            "repository": REPOSITORY,
            "workflow": WORKFLOW_NAME,
            "run_id": str(binding["run_id"]),
            "run_attempt": str(binding["run_attempt"]),
            "planning_attempt": f"source-plan-{binding['run_id']}-{binding['run_attempt']}",
            "event_sha": binding["workflow_revision"],
            "event_name": "workflow_dispatch",
            "run_head_sha": binding["workflow_revision"],
            "maintenance_launch_sha256": hashlib.sha256(_canonical(binding)).hexdigest(),
        },
    }


def prepare_launch(client: GitHubGitDataClient, policy: MaintenancePolicy, sha: str, run_id: int, attempt: int, *, workflow_sha: str, workflow_ref: str, event_ref: str, checkout_sha: str) -> dict[str, object]:
    """Only trusted preflight calls this, before any candidate checkout or code."""
    policy.validate()
    _require_sha(sha, "landed source SHA")
    binding = _binding(policy, sha, run_id, attempt)
    if workflow_sha != policy.workflow_revision or checkout_sha != workflow_sha or workflow_ref != binding["workflow_ref"] or event_ref != "refs/heads/main":
        raise TestedSourceError("launch must execute the exact trusted main workflow revision")
    _run(client, policy, run_id, attempt, completed=False)
    _tip(client, policy, sha)
    return binding


def _launch_artifact(artifacts: list[dict[str, object]], run_id: int, attempt: int) -> dict[str, object]:
    found = [artifact for artifact in artifacts if artifact.get("name") == launch_name(run_id, attempt)]
    if len(found) != 1 or found[0].get("expired") is not False:
        raise TestedSourceError("immutable trusted launch artifact missing, duplicated or expired")
    return found[0]


def verify_maintenance_source_attempt(client: GitHubGitDataClient, policy: MaintenancePolicy, sha: str, run_id: int, attempt: int, binding: dict[str, object], plan_path: Path, artifacts_root: Path, *, completed: bool = True) -> VerifiedPlan:
    """Maintenance-only run identity gate, then the unchanged native source checks."""
    _require_sha(sha, "landed source SHA")
    run = _run(client, policy, run_id, attempt, completed=completed)
    if binding != _binding(policy, sha, run_id, attempt):
        raise TestedSourceError("trusted launch binding differs from requested workflow/source/attempt")
    plan, _ = read_plan(plan_path)
    if plan.context.json() != launch_context(binding):
        raise TestedSourceError("source plan differs from the pre-execution trusted launch")
    jobs = _all_pages(client, f"actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
    launch = [job for job in jobs if job.get("name") == LAUNCH_JOB]
    if len(launch) != 1:
        raise TestedSourceError("trusted launch job missing or duplicated")
    required = {"run_id": run_id, "run_attempt": attempt, "head_sha": policy.workflow_revision, "status": "completed", "conclusion": "success"}
    if any(launch[0].get(key) != value for key, value in required.items()):
        raise TestedSourceError("trusted launch did not complete in this attempt")
    started = _time(run.get("run_started_at"), "attempt start")
    launch_start = _time(launch[0].get("started_at"), "launch start")
    launch_end = _time(launch[0].get("completed_at"), "launch completion")
    if launch_start < started or launch_end < launch_start:
        raise TestedSourceError("trusted launch was produced in an older attempt")
    artifact = _launch_artifact(_all_pages(client, f"actions/runs/{run_id}/artifacts", "artifacts"), run_id, attempt)
    created = _time(artifact.get("created_at"), "launch artifact creation")
    artifact_run = artifact.get("workflow_run")
    if not launch_start <= created < launch_end or not isinstance(artifact_run, dict) or artifact_run.get("id") != run_id or artifact_run.get("head_sha") != policy.workflow_revision:
        raise TestedSourceError("launch artifact is not from the trusted preflight job")
    for job in jobs:
        if job.get("head_sha") != policy.workflow_revision:
            raise TestedSourceError("native job has a mixed workflow revision")
        if job is not launch[0] and _time(job.get("started_at"), "dependent job start") < launch_end:
            raise TestedSourceError("candidate or verifier ran before trusted launch completion")
    for name in REQUIRED_JOBS:
        # The aggregate is in progress while checking its own dependencies.
        if not completed and name == "Complete source tests with Chromium":
            continue
        matches = [job for job in jobs if job.get("name") == name]
        if len(matches) != 1 or any(matches[0].get(key) != value for key, value in required.items()):
            raise TestedSourceError(f"required maintenance job missing or failed: {name}")
    return verify_source_job_evidence(client, plan, run_id, attempt, artifacts_root, run, workflow_name=WORKFLOW_NAME)


def _archive_json(artifact: dict[str, object], archives: Path, filename: str) -> bytes:
    identifier = artifact.get("id")
    if type(identifier) is not int or identifier <= 0:
        raise TestedSourceError("invalid native artifact ID")
    raw = (archives / f"{identifier}.zip").read_bytes()
    if artifact.get("digest") != "sha256:" + hashlib.sha256(raw).hexdigest() or artifact.get("expired") is not False:
        raise TestedSourceError("unverified or expired Actions archive")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = [item for item in archive.infolist() if item.filename == filename]
        if len(entries) != 1 or entries[0].file_size > 64 * 1024 * 1024:
            raise TestedSourceError("archive has missing, duplicate or oversized evidence")
        return archive.read(entries[0])


def qualify(client: GitHubGitDataClient, policy: MaintenancePolicy, sha: str, run_id: int, attempt: int, archives: Path, trusted_workflow: bytes) -> dict[str, object]:
    """Reconstruct proof with GETs only; never run candidate code or create a tag."""
    policy.validate()
    _require_sha(sha, "landed source SHA")
    _run(client, policy, run_id, attempt, completed=True)
    _tip(client, policy, sha)
    workflow = _content(client, WORKFLOW_PATH, policy.workflow_revision)
    if workflow != trusted_workflow:
        raise TestedSourceError("workflow differs from the pinned trusted workflow revision")
    artifacts = _all_pages(client, f"actions/runs/{run_id}/artifacts", "artifacts")
    launch_artifact = _launch_artifact(artifacts, run_id, attempt)
    binding_raw = _archive_json(launch_artifact, archives, "binding.json")
    binding = json.loads(binding_raw)
    if binding_raw != _canonical(binding) or binding != _binding(policy, sha, run_id, attempt):
        raise TestedSourceError("unverified trusted launch binding")
    bindings = [{key: launch_artifact[key] for key in ("id", "name", "digest")}]
    with tempfile.TemporaryDirectory(prefix="maintenance-proof-") as temporary:
        root = Path(temporary)
        plan_name = f"source-test-plan-{run_id}-{attempt}"
        shard_prefix = f"source-test-shard-{run_id}-{attempt}-"
        for artifact in artifacts:
            name = artifact.get("name")
            if not isinstance(name, str) or (name != plan_name and not (name.startswith(shard_prefix) and name[len(shard_prefix) :].isdigit())):
                continue
            filename = "plan.json" if name == plan_name else "receipt.json"
            raw = _archive_json(artifact, archives, filename)
            destination = root / name / filename
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw)
            bindings.append({key: artifact[key] for key in ("id", "name", "digest")})
        plan = verify_maintenance_source_attempt(client, policy, sha, run_id, attempt, binding, root / plan_name / "plan.json", root)
    lock_sha256 = hashlib.sha256(_content(client, "uv.lock", sha)).hexdigest()
    _tip(client, policy, sha)
    return {
        "schema": SCHEMA,
        **asdict(policy),
        "source_sha": sha,
        "run_id": run_id,
        "run_attempt": attempt,
        "workflow_sha256": hashlib.sha256(workflow).hexdigest(),
        "launch_sha256": hashlib.sha256(binding_raw).hexdigest(),
        "plan_digest": plan.digest,
        "lock_sha256": lock_sha256,
        "artifacts": sorted(bindings, key=lambda item: cast(int, item["id"])),
    }


def validate_stage(record: dict[str, object], verified: dict[str, object], input_sha: str, prepared: dict[str, object]) -> None:
    """Additional pre-switch fence; the operator independently authenticates READY."""
    if record != verified or verified.get("schema") != SCHEMA:
        raise TestedSourceError("qualification record is missing or not freshly verified")
    if input_sha != verified.get("source_sha") or prepared.get("source_sha") != input_sha or prepared.get("resolved_commit") != input_sha or prepared.get("lock_sha256") != verified.get("lock_sha256"):
        raise TestedSourceError("qualification does not match exact staged source and lock")
    provenance = prepared.get("installed_provenance")
    version = prepared.get("distribution_version")
    if not isinstance(version, str) or not version.endswith(f"+g{input_sha}") or not isinstance(provenance, dict) or provenance.get("source_revision") != input_sha or provenance.get("distribution_version") != version:
        raise TestedSourceError("prepared installed provenance differs")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--run-attempt", type=int, required=True)
    parser.add_argument("--archives", type=Path, required=True)
    parser.add_argument("--trusted-workflow", type=Path, required=True)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--prepared-build", type=Path)
    args = parser.parse_args(argv)
    policy = MaintenancePolicy(**json.loads(args.policy.read_text()))
    policy.validate()
    client = GitHubGitDataClient("", policy.repository)
    verified = qualify(client, policy, args.source_sha, args.run_id, args.run_attempt, args.archives, args.trusted_workflow.read_bytes())
    if args.prepared_build:
        validate_stage(json.loads(args.record.read_text()), verified, args.source_sha, json.loads(args.prepared_build.read_text()))
    else:
        with args.record.open("x") as stream:
            stream.write(json.dumps(verified, sort_keys=True, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
