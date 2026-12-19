"""Recorded native API fixtures exercise the existing complete-source verifier."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from auto_coder.ci_shard_plan import _canonical, _digest, read_plan
from auto_coder.maintenance_qualification import BRANCH, LAUNCH_JOB, REPOSITORY, WORKFLOW_NAME, WORKFLOW_PATH, MaintenancePolicy, launch_context, prepare_launch, qualify, validate_stage
from auto_coder.source_ci_evidence import SourceEvidenceError
from auto_coder.tested_source_refs import TestedSourceError as QualificationError
from auto_coder.util.gh_cache import GitDataResponse
from tests.test_tested_source_refs import OTHER_SHA, SHA, FakeShardEvidence, _iso

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / WORKFLOW_PATH).read_bytes()
POLICY = MaintenancePolicy(REPOSITORY, BRANCH, OTHER_SHA, 42)


class MaintenanceEvidence(FakeShardEvidence):
    def __init__(self, directory: Path) -> None:
        super().__init__(directory)
        self.event_name = "workflow_dispatch"
        self.branch = "main"
        self.source_sha = OTHER_SHA
        self.tip = SHA
        self.workflow = WORKFLOW
        self.workflow_id = 42
        self.conclusion = "success"
        self.extra_run: dict[str, object] = {}
        self.jobs.extend({"name": name, "run_id": 17, "run_attempt": 2, "head_sha": SHA, "id": identifier, "status": "completed", "conclusion": "success"} for identifier, name in enumerate(("Source identity and quality", "Complete source tests with Chromium"), 200))
        for job in self.jobs:
            job.update(head_sha=OTHER_SHA)
            job.setdefault("started_at", "2026-11-08T12:00:20Z")
        self.jobs.insert(0, {"name": LAUNCH_JOB, "run_id": 17, "run_attempt": 2, "head_sha": OTHER_SHA, "id": 99, "status": "completed", "conclusion": "success", "started_at": _iso(0), "completed_at": _iso(10)})
        self.total_count = len(self.jobs)
        data = json.loads(self.plan_path.read_bytes())
        self.binding = prepare_launch(self, POLICY, SHA, 17, 2, workflow_sha=OTHER_SHA, workflow_ref=f"{REPOSITORY}/{WORKFLOW_PATH}@refs/heads/main", event_ref="refs/heads/main", checkout_sha=OTHER_SHA)
        context = launch_context(self.binding)
        data["semantic"]["context"] = {key: value for key, value in context.items() if key != "origin"}
        data["origin"] = context["origin"]
        data["semantic"]["profile"]["repository"] = REPOSITORY
        data["digest_sha256"] = _digest(data["semantic"])
        self.plan_path.write_bytes(_canonical(data))
        plan, _ = read_plan(self.plan_path)
        self.archives = directory / "archives"
        self.archives.mkdir()
        self.artifacts.append({"name": "maintenance-launch-17-2", "id": 399, "expired": False, "created_at": _iso(5), "workflow_run": {"id": 17, "head_sha": OTHER_SHA}})
        self.artifact_count = len(self.artifacts)
        for artifact in self.artifacts:
            name = str(artifact["name"])
            filename = "binding.json" if name.startswith("maintenance-launch-") else "plan.json" if "plan-" in name else "receipt.json"
            raw = _canonical(self.binding) if filename == "binding.json" else self.plan_path.read_bytes() if filename == "plan.json" else (self.artifacts_root / name / filename).read_bytes()
            if filename == "receipt.json":
                receipt = json.loads(raw)
                receipt.update(repository=REPOSITORY, profile=plan.profile, plan_digest=plan.digest, workflow=WORKFLOW_NAME)
                raw = _canonical(receipt)
                (self.artifacts_root / name / filename).write_bytes(raw)
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                archive.writestr(filename, raw)
                archive.writestr("../../must-not-extract.py", "raise AssertionError('never execute')")
            payload = stream.getvalue()
            artifact["digest"] = "sha256:" + hashlib.sha256(payload).hexdigest()
            (self.archives / f"{artifact['id']}.zip").write_bytes(payload)

    def request(self, method: str, path: str, payload: dict[str, object] | None = None) -> GitDataResponse:
        assert method == "GET" and payload is None
        if path.startswith("git/ref/heads/"):
            return GitDataResponse(200, {"ref": f"refs/heads/{POLICY.branch}", "object": {"type": "commit", "sha": self.tip}})
        if path.startswith("contents/"):
            content = self.workflow if WORKFLOW_PATH in path else b"locked fixture"
            return GitDataResponse(200, {"encoding": "base64", "content": base64.b64encode(content).decode()})
        response = super().request(method, path, payload)
        if path == "actions/runs/17/attempts/2":
            response.data.update(workflow_id=self.workflow_id, path=WORKFLOW_PATH, head_branch=self.branch, status="completed", conclusion=self.conclusion, repository={"full_name": REPOSITORY})
            response.data.update(self.extra_run)
        return response


def verify(remote: MaintenanceEvidence) -> dict[str, object]:
    return qualify(remote, POLICY, SHA, 17, 2, remote.archives, WORKFLOW)  # type: ignore[arg-type]


def test_complete_native_maintenance_attempt_and_pre_switch_fence(tmp_path: Path) -> None:
    remote = MaintenanceEvidence(tmp_path)
    proof = verify(remote)
    assert proof == verify(remote)
    assert proof["schema"] == "legacy-maintenance-qualification-v2"
    assert proof["source_sha"] == SHA
    assert proof["workflow_revision"] == OTHER_SHA
    assert proof["run_attempt"] == 2
    assert len(proof["artifacts"]) == 4
    prepared = {"source_sha": SHA, "resolved_commit": SHA, "lock_sha256": proof["lock_sha256"], "distribution_version": f"2026.12.5.1+g{SHA}", "installed_provenance": {"source_revision": SHA, "distribution_version": f"2026.12.5.1+g{SHA}"}}
    live = {"selected": "prior", "state": "preserved"}
    original = deepcopy(live)
    validate_stage(proof, verify(remote), SHA, prepared)
    for changed in ({}, {**prepared, "source_sha": OTHER_SHA}, {**prepared, "lock_sha256": "0" * 64}, {**prepared, "installed_provenance": {}}):
        with pytest.raises(QualificationError):
            validate_stage(proof, verify(remote), SHA, changed)
    with pytest.raises(QualificationError):
        validate_stage({}, verify(remote), SHA, prepared)
    with pytest.raises(QualificationError):
        validate_stage(proof, verify(remote), OTHER_SHA, prepared)
    assert live == original
    assert not (tmp_path / "must-not-extract.py").exists()


@pytest.mark.parametrize(
    "defect",
    [
        "pr",
        "branch",
        "tip",
        "workflow",
        "workflow_id",
        "attempt",
        "sha",
        "missing_shard",
        "failed_shard",
        "failed_quality",
        "missing_aggregate",
        "archive",
        "repository",
        "failed_run",
        "mixed_job_sha",
        "old_quality",
        "missing_digest",
        "missing_launch",
        "late_launch_artifact",
        "boundary_launch_artifact",
        "failed_launch",
        "wrong_launch_sha",
        "wrong_launch_attempt",
        "candidate_branch_run",
        "old_source_path",
        "wrong_plan_origin",
    ],
)
def test_refuses_unusable_qualification(tmp_path: Path, defect: str) -> None:
    remote = MaintenanceEvidence(tmp_path)
    if defect == "pr":
        remote.event_name = "pull_request"
    elif defect == "branch":
        remote.branch = "unrelated"
    elif defect == "tip":
        remote.tip = OTHER_SHA
    elif defect == "workflow":
        remote.workflow += b"\n# changed workflow\n"
    elif defect == "workflow_id":
        remote.workflow_id += 1
    elif defect == "attempt":
        remote.run_attempt = 3
    elif defect == "sha":
        remote.source_sha = SHA
    elif defect == "missing_shard":
        remote.jobs.pop(2)
    elif defect == "failed_shard":
        remote.jobs[2]["conclusion"] = "failure"
    elif defect == "failed_quality":
        remote.jobs[-2]["conclusion"] = "failure"
    elif defect == "missing_aggregate":
        remote.jobs.pop()
    elif defect == "archive":
        (remote.archives / "400.zip").write_bytes(b"substitution")
    elif defect == "repository":
        remote.extra_run["repository"] = {"full_name": "foreign/repo"}
    elif defect == "failed_run":
        remote.conclusion = "failure"
    elif defect == "mixed_job_sha":
        remote.jobs[1]["head_sha"] = SHA
    elif defect == "old_quality":
        remote.jobs[-2]["started_at"] = _iso(1)
    elif defect == "missing_digest":
        del remote.artifacts[0]["digest"]
    elif defect == "missing_launch":
        remote.jobs.pop(0)
    elif defect == "late_launch_artifact":
        remote.artifacts[-1]["created_at"] = _iso(500)
    elif defect == "boundary_launch_artifact":
        remote.artifacts[-1]["created_at"] = _iso(10)
    elif defect == "failed_launch":
        remote.jobs[0]["conclusion"] = "failure"
    elif defect in {"wrong_launch_sha", "wrong_launch_attempt"}:
        binding = {**remote.binding, "source_sha": OTHER_SHA} if defect == "wrong_launch_sha" else {**remote.binding, "run_attempt": 1}
        rewrite_archive(remote, 399, "binding.json", _canonical(binding))
    elif defect == "candidate_branch_run":
        remote.branch = BRANCH
    elif defect == "old_source_path":
        remote.extra_run["path"] = ".github/workflows/test-source-for-runtime.yml"
    elif defect == "wrong_plan_origin":
        plan = json.loads(remote.plan_path.read_bytes())
        plan["origin"]["event_sha"] = SHA
        rewrite_archive(remote, 400, "plan.json", _canonical(plan))
    remote.total_count = len(remote.jobs)
    with pytest.raises((QualificationError, SourceEvidenceError)):
        verify(remote)


def test_single_ref_policy_and_main_beta_rules_unchanged() -> None:
    for branch in ("main", "beta", "*", "maintenance,other", "../other"):
        with pytest.raises(QualificationError):
            MaintenancePolicy(REPOSITORY, branch, OTHER_SHA, 42).validate()
    with pytest.raises(QualificationError):
        MaintenancePolicy("foreign/repo", POLICY.branch, OTHER_SHA, 42).validate()
    publish = yaml.safe_load((ROOT / ".github/workflows/publish-tested-source.yml").read_text())
    assert publish["jobs"]["publish-tested-source"]["if"] == "github.event.workflow_run.event == 'push' && github.event.workflow_run.head_branch == 'main'"
    assert yaml.safe_load(WORKFLOW)["permissions"] == {"contents": "read", "actions": "read"}


def test_trusted_cli_creates_only_reverified_record_and_checks_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import asdict

    from auto_coder import maintenance_qualification as module

    remote = MaintenanceEvidence(tmp_path)
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(asdict(POLICY)))
    trusted = tmp_path / "trusted-workflow.yml"
    trusted.write_bytes(WORKFLOW)
    record = tmp_path / "qualification.json"
    constructed = []

    def read_only_client(token: str, repository: str) -> MaintenanceEvidence:
        assert token == "" and repository == REPOSITORY
        constructed.append(repository)
        return remote

    monkeypatch.setattr(module, "GitHubGitDataClient", read_only_client)
    monkeypatch.setenv("GITHUB_TOKEN", "must-never-be-read-or-forwarded")
    arguments = ["--policy", str(policy_path), "--source-sha", SHA, "--run-id", "17", "--run-attempt", "2", "--archives", str(remote.archives), "--trusted-workflow", str(trusted), "--record", str(record)]
    assert module.main(arguments) == 0
    original = record.read_bytes()
    assert json.loads(original) == verify(remote)
    with pytest.raises(FileExistsError):
        module.main(arguments)
    build = tmp_path / "prepared.json"
    proof = json.loads(original)
    version = f"2026.12.5.1+g{SHA}"
    build.write_text(json.dumps({"source_sha": SHA, "resolved_commit": SHA, "lock_sha256": proof["lock_sha256"], "distribution_version": version, "installed_provenance": {"source_revision": SHA, "distribution_version": version}}))
    assert module.main([*arguments, "--prepared-build", str(build)]) == 0
    record.write_text("{}")
    with pytest.raises(QualificationError):
        module.main([*arguments, "--prepared-build", str(build)])
    record.unlink()
    remote.tip = OTHER_SHA
    with pytest.raises(QualificationError):
        module.main(arguments)
    assert not record.exists()
    assert constructed == [REPOSITORY] * 5


def test_changed_trusted_workflow_and_tip_advance_during_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = MaintenanceEvidence(tmp_path)
    original = remote.request

    def changed(method: str, path: str, payload: dict[str, object] | None = None) -> GitDataResponse:
        response = original(method, path, payload)
        if path == f"contents/{WORKFLOW_PATH}?ref={OTHER_SHA}":
            response.data["content"] = base64.b64encode(WORKFLOW + b"\n# changed trusted definition").decode()
        return response

    monkeypatch.setattr(remote, "request", changed)
    with pytest.raises(QualificationError, match="workflow differs"):
        verify(remote)

    calls = 0

    def advancing(method: str, path: str, payload: dict[str, object] | None = None) -> GitDataResponse:
        nonlocal calls
        if path.startswith("git/ref/heads/"):
            calls += 1
            if calls == 2:
                remote.tip = OTHER_SHA
        return original(method, path, payload)

    monkeypatch.setattr(remote, "request", advancing)
    with pytest.raises(QualificationError, match="no longer selects"):
        verify(remote)
    assert calls == 2


def rewrite_archive(remote: MaintenanceEvidence, identifier: int, filename: str, raw: bytes) -> None:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(filename, raw)
    payload = stream.getvalue()
    (remote.archives / f"{identifier}.zip").write_bytes(payload)
    next(item for item in remote.artifacts if item["id"] == identifier)["digest"] = "sha256:" + hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize("defect", ["ref", "workflow_sha", "workflow_ref", "checkout_sha", "short_sha", "advanced_tip", "native_branch", "native_path", "native_attempt"])
def test_preflight_rejects_before_staging_binding(tmp_path: Path, defect: str) -> None:
    remote = MaintenanceEvidence(tmp_path)
    arguments = {"workflow_sha": OTHER_SHA, "workflow_ref": f"{REPOSITORY}/{WORKFLOW_PATH}@refs/heads/main", "event_ref": "refs/heads/main", "checkout_sha": OTHER_SHA}
    candidate = SHA
    if defect == "ref":
        arguments["event_ref"] = "refs/heads/release-maintenance"
    elif defect == "workflow_sha":
        arguments["workflow_sha"] = SHA
    elif defect == "workflow_ref":
        arguments["workflow_ref"] = f"{REPOSITORY}/{WORKFLOW_PATH}@refs/heads/release-maintenance"
    elif defect == "checkout_sha":
        arguments["checkout_sha"] = SHA
    elif defect == "short_sha":
        candidate = SHA[:7]
    elif defect == "advanced_tip":
        remote.tip = OTHER_SHA
    elif defect == "native_branch":
        remote.branch = BRANCH
    elif defect == "native_path":
        remote.extra_run["path"] = ".github/workflows/test-source-for-runtime.yml"
    elif defect == "native_attempt":
        remote.run_attempt = 3
    with pytest.raises(QualificationError):
        prepare_launch(remote, POLICY, candidate, 17, 2, **arguments)


def test_dedicated_workflow_preserves_required_profile_and_separates_trusted_code() -> None:
    workflow = yaml.safe_load(WORKFLOW)
    source = yaml.safe_load((ROOT / ".github/workflows/test-source-for-runtime.yml").read_bytes())
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {"source_sha"}
    jobs = workflow["jobs"]
    assert set(jobs) == {"maintenance-launch", "source-quality", "source-plan", "complete-source-shard", "complete-source-tests"}
    assert jobs["maintenance-launch"]["if"] == "github.repository == 'outliner-online/auto-coder' && github.ref == 'refs/heads/main'"
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    assert "secrets." not in WORKFLOW.decode()
    assert "write" not in str(workflow.get("permissions"))
    for key, job in jobs.items():
        assert "permissions" not in job
        checkouts = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")]
        assert len(checkouts) == (2 if key == "complete-source-tests" else 1)
        assert all(step["with"]["persist-credentials"] is False for step in checkouts)
        if key in {"maintenance-launch", "complete-source-tests"}:
            assert checkouts[0]["with"]["ref"] == "${{ github.sha }}"
        else:
            assert "maintenance-launch" in job["needs"]
            assert checkouts[0]["with"]["ref"] == "${{ needs.maintenance-launch.outputs.source-sha }}"
        if key != "maintenance-launch":
            assert job["name"] == source["jobs"][key]["name"]
    quality = jobs["source-quality"]["steps"]
    expected_quality = deepcopy(source["jobs"]["source-quality"]["steps"])
    expected_quality[0]["with"].update(ref="${{ needs.maintenance-launch.outputs.source-sha }}", **{"persist-credentials": False})
    expected_quality[4]["run"] = expected_quality[4]["run"].replace("${{ github.sha }}", "${{ needs.maintenance-launch.outputs.source-sha }}")
    assert quality == expected_quality
    shard = jobs["complete-source-shard"]
    assert shard["strategy"] == source["jobs"]["complete-source-shard"]["strategy"]
    steps = {step.get("name"): step for step in shard["steps"]}
    source_steps = {step.get("name"): step for step in source["jobs"]["complete-source-shard"]["steps"]}
    for name in ("Prepare Python-only management test fixture", "Install Chromium", "Verify real headless Chromium"):
        assert steps[name] == source_steps[name]
    command = steps["Run complete required source selection"]["run"]
    assert command.replace('python "$RUNNER_TEMP/maintenance-launch/maintenance_shard.py"', "python -m pytest") == source_steps["Run complete required source selection"]["run"]
    assert steps["Run complete required source selection"]["env"]["PYTHONPATH"] == "${{ github.workspace }}"
    aggregate = jobs["complete-source-tests"]
    assert aggregate["if"] == "always()"
    assert set(aggregate["needs"]) == set(jobs) - {"complete-source-tests"}
    aggregate_steps = {step.get("name"): step for step in aggregate["steps"]}
    assert '"$RUNNER_TEMP/maintenance-tool/scripts/maintenance_source_ci.py" check' in aggregate_steps["Verify exact current-attempt shard evidence"]["run"]
    expected_coverage = deepcopy(next(step for step in source["jobs"]["complete-source-tests"]["steps"] if step.get("name") == "Combine complete-source coverage"))
    expected_coverage["run"] = expected_coverage["run"].replace("uv run python scripts/combine_source_coverage.py", '"$RUNNER_TEMP/maintenance-tool/.venv/bin/python" -I "$RUNNER_TEMP/maintenance-tool/scripts/combine_source_coverage.py"')
    assert aggregate_steps["Combine complete-source coverage"] == expected_coverage
    assert aggregate_steps["Upload combined source coverage"] == next(step for step in source["jobs"]["complete-source-tests"]["steps"] if step.get("name") == "Upload combined source coverage")
    assert aggregate_steps["Read exact candidate source for coverage reports only"]["with"]["ref"] == "${{ needs.maintenance-launch.outputs.source-sha }}"
    sync = next(step for step in aggregate["steps"] if step.get("run") == "uv sync --locked --extra test")
    assert sync["working-directory"] == "${{ runner.temp }}/maintenance-tool"
    for name in ("Verify exact current-attempt shard evidence", "Combine complete-source coverage"):
        assert aggregate_steps[name]["run"].startswith('"$RUNNER_TEMP/maintenance-tool/.venv/bin/python" -I ')


def test_main_verifier_rejects_maintenance_launch_identity(tmp_path: Path) -> None:
    from auto_coder.source_ci_evidence import verify_current_source_attempt

    remote = MaintenanceEvidence(tmp_path)
    with pytest.raises(SourceEvidenceError, match="plan is not from this exact"):
        verify_current_source_attempt(remote, 17, 2, SHA, remote.plan_path, remote.artifacts_root)


def test_trusted_entry_point_stages_binding_before_candidate_and_checks_aggregate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from scripts import maintenance_source_ci

    remote = MaintenanceEvidence(tmp_path)
    native = {
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_WORKFLOW_SHA": OTHER_SHA,
        "GITHUB_SHA": OTHER_SHA,
        "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/{WORKFLOW_PATH}@refs/heads/main",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ID": "17",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_OUTPUT": str(tmp_path / "outputs"),
    }
    for key, value in native.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(maintenance_source_ci, "GitHubGitDataClient", lambda token, repository: remote if token == "" and repository == REPOSITORY else pytest.fail("unexpected credential or repository"))
    monkeypatch.setattr(maintenance_source_ci.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, OTHER_SHA + "\n"))
    output = tmp_path / "launch-stage"
    assert maintenance_source_ci.main(["launch", "--source-sha", SHA, "--output", str(output)]) == 0
    assert json.loads((output / "binding.json").read_bytes()) == remote.binding
    assert json.loads((output / "context.json").read_bytes()) == launch_context(remote.binding)
    assert (output / "source_ci_receipt_plugin.py").read_bytes() == (ROOT / "scripts/source_ci_receipt_plugin.py").read_bytes()
    assert (output / "maintenance_shard.py").read_bytes() == (ROOT / "scripts/maintenance_shard.py").read_bytes()
    assert (tmp_path / "outputs").read_text() == f"source-sha={SHA}\n"
    remote.extra_run.update(status="in_progress", conclusion=None)
    assert maintenance_source_ci.main(["check", "--binding", str(output / "binding.json"), "--plan", str(remote.plan_path), "--artifacts", str(remote.artifacts_root)]) == 0
    monkeypatch.setenv("GITHUB_REF", "refs/heads/release-maintenance")
    refused = tmp_path / "refused"
    with pytest.raises(QualificationError):
        maintenance_source_ci.main(["launch", "--source-sha", SHA, "--output", str(refused)])
    assert not refused.exists()


def test_staged_shard_runner_uses_adjacent_producer_and_original_plugin_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from scripts import maintenance_shard

    previous = sys.modules.get("scripts.source_ci_receipt_plugin")
    monkeypatch.setitem(sys.modules, "scripts.source_ci_receipt_plugin", None)
    arguments = ["-p", "scripts.ci_shard_plugin", "-p", "scripts.source_ci_receipt_plugin", "--ci-shard=1", "-m", "not opencode_live", "--cov=src/auto_coder", "--cov-report="]
    observed = []

    def native_pytest(args: list[str]) -> int:
        producer = sys.modules["scripts.source_ci_receipt_plugin"]
        assert Path(producer.__file__) == ROOT / "scripts/source_ci_receipt_plugin.py"
        assert callable(producer.pytest_sessionfinish)
        observed.append(args)
        return 1

    monkeypatch.setattr(maintenance_shard.pytest, "main", native_pytest)
    assert maintenance_shard.main(arguments) == 1
    assert observed == [arguments]
    if previous is not None:
        sys.modules["scripts.source_ci_receipt_plugin"] = previous


@pytest.mark.parametrize("native_sha", [OTHER_SHA, SHA])
def test_native_receipt_keeps_trusted_run_head_separate_from_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_sha: str) -> None:
    from types import SimpleNamespace

    from scripts import source_ci_receipt_plugin as producer
    from scripts.ci_shard_plugin import STATE as SHARD_STATE
    from scripts.ci_shard_plugin import Adapter

    remote = MaintenanceEvidence(tmp_path)
    plan, raw = read_plan(remote.plan_path)
    nodes = list(plan.shards[0])
    path = tmp_path / "native-receipt.json"
    reports = [{"nodeid": node, "phase": phase, "outcome": "passed", "wasxfail": None, "duration_ms": 1.0} for node in nodes for phase in ("setup", "call", "teardown")]
    stash = pytest.Stash()
    stash[producer.STATE] = producer.ReceiptState(path, _iso(500), "native-fixture", nodes, reports)
    stash[SHARD_STATE] = Adapter("apply", None, remote.plan_path, raw, plan, 1, plan.context, plan.profile, collected=plan.inventory, selected=tuple(nodes))
    session = SimpleNamespace(config=SimpleNamespace(stash=stash), exitstatus=pytest.ExitCode.OK)
    for key, value in {"GITHUB_RUN_ID": "17", "GITHUB_RUN_ATTEMPT": "2", "GITHUB_WORKFLOW": WORKFLOW_NAME, "GITHUB_JOB": "complete-source-shard", "GITHUB_SHA": native_sha, "GITHUB_EVENT_NAME": "workflow_dispatch"}.items():
        monkeypatch.setenv(key, value)
    producer.pytest_sessionfinish(session, 0)
    if native_sha == OTHER_SHA:
        assert session.exitstatus == pytest.ExitCode.OK
        receipt = json.loads(path.read_bytes())
        assert receipt["source_sha"] == SHA
        assert receipt["workflow"] == WORKFLOW_NAME
        assert receipt["run_attempt"] == 2
        assert receipt["complete"] is True
    else:
        assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
        assert not path.exists()
