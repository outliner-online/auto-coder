"""Exercise the workflow commands on real native pytest failures and retained Actions history."""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import time
import zipfile
from argparse import Namespace
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import yaml
from scripts import check_source_test_shards, combine_source_coverage, source_ci_runtime
from scripts.plan_ci_shards import _collect

from auto_coder import source_ci_contract, source_ci_history, tested_source_refs
from auto_coder.ci_shard_plan import ShardContext, _canonical, read_plan
from auto_coder.source_ci_contract import CONTRACT_FILES, SELECTORS, digest
from auto_coder.source_ci_evidence import PLAN_JOB_NAME, WORKFLOW_NAME, WORKFLOW_PATH
from auto_coder.source_ci_metrics import build_report
from auto_coder.util.gh_cache import GitDataResponse, GitHubGitDataClient
from tests.test_ci_shard_plan import _history, _project, _run
from tests.test_tested_source_refs import FakeGitData

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / WORKFLOW_PATH).read_text())
JOBS = WORKFLOW["jobs"]
REPOSITORY = "owner/repo"
PLAN = "source-plan"
QUALITY = "source-quality"
SHARD = "complete-source-shard"
AGGREGATE = "complete-source-tests"
SOURCE = """
import os
import runpy
import pytest

@pytest.mark.parametrize("value", range(6))
def test_square(value):
    with open(os.environ["TEST_TRACE"], "a") as stream:
        stream.write(str(value))
    assert runpy.run_path("src/auto_coder/tiny.py")["square"](value) == value * value
    assert not (value == 2 and os.environ["GITHUB_RUN_ATTEMPT"] == "1"), "controlled native failure"
"""
pytestmark = pytest.mark.usefixtures("_use_real_commands")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _zip(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as stream:
        for name, raw in files.items():
            stream.writestr(name, raw)
    return buffer.getvalue()


def _name(kind, shard=None):
    return JOBS[kind]["name"].replace("${{ matrix.shard }}", str(shard)).replace("${{ needs.source-plan.outputs.count }}", "3")


def _step(kind, name):
    return next(step for step in JOBS[kind]["steps"] if step.get("name") == name)


def _runtime():
    # Controlled hosted observations. The planner has a different platform.
    return {
        "material": {
            "runner_os": "Linux",
            "runner_arch": "X64",
            "image": "ubuntu24",
            "image_version": "20261218.1.0",
            "os": "ubuntu",
            "os_version": "24.04",
            "machine": "x86_64",
            "kernel": "6.8.0-azure",
            "python": "3.12.14",
            "python_implementation": "cpython",
            "uv": "uv 0.7.22",
            "packages_sha256": "a" * 64,
            "chromium": "149.0.1.0",
            "fixture": "auto-coder:management-fixture-" + os.environ["GITHUB_SHA"][:12],
            "fixture_packages_sha256": "f" * 64,
            "probe_profile": "none",
            "probe_ownership": "0",
        },
        "runner": os.environ["RUNNER_NAME"],
        "image_id": "sha256:" + os.environ["GITHUB_RUN_ATTEMPT"] * 64,
    }


def test_measured_package_digests_match_the_native_execution_contract(monkeypatch):
    """Exercise the real metadata serialization and hand it to the aggregate verifier."""
    checkout = "3" * 40
    for name, value in {
        "GITHUB_SHA": checkout,
        "AUTOCODER_FRESH_TEST_BASE_IMAGE": "auto-coder:management-fixture-" + checkout[:12],
        "AUTO_CODER_CI_PROBE_PROFILE": "none",
        "AUTO_CODER_CI_PROBE_OWNERSHIP": "0",
        "RUNNER_NAME": "GitHub Actions 91",
        "RUNNER_ARCH": "X64",
        "RUNNER_OS": "Linux",
        "ImageOS": "ubuntu24",
        "ImageVersion": "20261218.1.0",
    }.items():
        monkeypatch.setenv(name, value)
    platform = source_ci_contract.platform
    monkeypatch.setattr(platform, "freedesktop_os_release", lambda: {"ID": "ubuntu", "VERSION_ID": "24.04"})
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(platform, "release", lambda: "6.8.0-azure")
    monkeypatch.setattr(platform, "python_version", lambda: "3.12.16")
    browser = MagicMock()
    browser.return_value.__enter__.return_value.chromium.launch.return_value.version = "149.0.1.0"
    monkeypatch.setattr("playwright.sync_api.sync_playwright", browser)
    versions = {"image": "sha256:" + "f" * 64, "run": "fixture packages", "--version": "uv 0.7.22"}
    monkeypatch.setattr(source_ci_contract, "_version", lambda *args: versions[args[1]])

    actual = source_ci_contract.measure_runtime()
    material = source_ci_contract.validate_runtime(actual, checkout, ["tests/test_example.py::test_example"])
    packages = sorted((dist.name, dist.version) for dist in source_ci_contract.metadata.distributions())
    assert material["packages_sha256"] == digest(_canonical(packages))
    assert material["fixture_packages_sha256"] == digest(b"fixture packages")


class Actions(FakeGitData):
    """Native API fixtures include GitHub's new alias IDs and old execution timestamps."""

    def __init__(self, project, revision):
        super().__init__()
        self.project = project
        self.source_sha = revision
        self.current_attempt = 0
        self.runs = {}
        self.jobs = {}
        self.artifacts = {}
        self.archives = {}
        self.seal = {}
        self.trace = {}
        self.measurements = {}
        self.history_reads = 0
        self.invalidate = False

    def request(self, method, path, payload=None):
        if path.startswith("actions/"):
            assert method == "GET"
            if path == "actions/runs/7":
                self.history_reads += 1
                run = dict(self.runs[self.current_attempt])
                if self.invalidate and self.history_reads > 1:
                    run["run_attempt"] += 1
                return GitDataResponse(200, run)
            if path.startswith("actions/runs/7/attempts/"):
                n = int(path.split("/")[4])
                if n not in self.runs:
                    return GitDataResponse(404)
                if path.endswith("/jobs?per_page=100"):
                    jobs = list(self.jobs[n].values())
                    return GitDataResponse(200, {"total_count": len(jobs), "jobs": deepcopy(jobs)})
                return GitDataResponse(200, dict(self.runs[n]))
            if path == "actions/runs/7/artifacts?per_page=100":
                return GitDataResponse(200, {"total_count": len(self.artifacts), "artifacts": deepcopy(list(self.artifacts.values()))})
            if path.startswith("actions/artifacts/"):
                artifact = self.artifacts.get(int(path.rsplit("/", 1)[-1]))
                return GitDataResponse(200, deepcopy(artifact)) if artifact else GitDataResponse(404)
            raise AssertionError(path)
        return super().request(method, path, payload)

    def download_actions_artifact(self, artifact_id, *, max_bytes):
        assert 0 < max_bytes <= 64 * 1024 * 1024
        return self.archives[artifact_id]

    def activate(self, patch, kind):
        n = self.current_attempt
        job = self.jobs[n][kind]
        env = {
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_REPOSITORY_ID": "831",
            "GITHUB_WORKFLOW": WORKFLOW_NAME,
            "GITHUB_RUN_ATTEMPT": str(n),
            "GITHUB_RUN_ID": "7",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_JOB": SHARD if isinstance(kind, int) else kind,
            "GITHUB_SHA": self.source_sha,
            "GITHUB_WORKFLOW_SHA": self.source_sha,
            "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/{WORKFLOW_PATH}@refs/heads/main",
            "GITHUB_TOKEN": "source-read-token",
            "SOURCE_CHECK_RUN_ID": str(job["id"]),
            "RUNNER_NAME": job["runner_name"],
            "AUTO_CODER_IMMEDIATE_TEST_FAILURES": "1",
            "AUTO_CODER_REQUIRE_BROWSER": "1",
            "PYTHONPATH": str(ROOT),
            "PYTEST_ADDOPTS": "",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_PLUGINS": "pytest_cov.plugin",
            **self.seal,
        }
        for key, value in env.items():
            patch.setenv(key, value)
        patch.chdir(self.project)
        patch.setattr(check_source_test_shards, "GitHubGitDataClient", lambda *_: self)

    def add_job(self, kind):
        n = self.current_attempt
        key = SHARD if isinstance(kind, int) else kind
        identifier = n * 100 + {QUALITY: 10, PLAN: 11, AGGREGATE: 12}.get(kind, kind)
        started = _now()
        steps = [{"name": step["name"], "status": "completed", "conclusion": "success", "started_at": started, "completed_at": started} for step in JOBS[key]["steps"] if "name" in step]
        job = {
            "name": _name(key, kind),
            "id": identifier,
            "status": "in_progress",
            "conclusion": None,
            "head_sha": self.source_sha,
            "run_id": 7,
            "run_attempt": n,
            "workflow_name": WORKFLOW_NAME,
            "run_url": f"https://api.github.com/repos/{REPOSITORY}/actions/runs/7",
            "check_run_url": f"https://api.github.com/repos/{REPOSITORY}/check-runs/{identifier}",
            "runner_id": identifier,
            "runner_name": f"host-{identifier}",
            "labels": ["ubuntu-24.04" if key == SHARD else "ubuntu-latest"],
            "steps": steps,
            "created_at": started,
            "started_at": started,
            "completed_at": None,
        }
        self.jobs[n][kind] = job
        return job

    @staticmethod
    def finish(job, result="success"):
        job.update(status="completed", conclusion=result, completed_at=_now())

    def upload(self, job, files):
        n = job["run_attempt"]
        number = job["id"] % 100
        planner = job["name"] == PLAN_JOB_NAME
        name = f"source-test-plan-7-{n}" if planner else f"source-test-shard-7-{n}-{number}"
        key = 1000 + job["id"]
        raw = _zip(files)
        self.archives[key] = raw
        # Repack just the selected evidence for negative controls. Replacing
        # the original upload timestamp would mask defects with a clock error.
        created = self.artifacts[key]["created_at"] if key in self.artifacts else _now()
        self.artifacts[key] = {
            "id": key,
            "name": name,
            "digest": "sha256:" + digest(raw),
            "size_in_bytes": len(raw),
            "expired": False,
            "created_at": created,
            "workflow_run": {"id": 7, "head_sha": self.source_sha, "repository_id": 831},
        }
        stamps = [s for s in job["steps"] if s["name"].startswith("Seal source ")]
        assert len(stamps) == 1
        for step in job["steps"]:
            if step["name"] == "Run complete required source selection":
                step["completed_at"] = created
            elif step["name"] in ("Retain immutable source plan even on failure", "Retain shard diagnostics") or step in stamps:
                step.update(started_at=created, completed_at=created)
        if planner:
            self.seal = {"SOURCE_PLAN_ID": str(key), "SOURCE_PLAN_DIGEST": digest(raw), "SOURCE_PLAN_ATTEMPT": str(n)}
            stamps[0]["name"] = f"Seal source plan {key} {digest(raw)}"
        else:
            stamps[0]["name"] = f"Seal source shard {key} {digest(raw)} {digest(files['conditions.json'])}"

    def plan(self, patch, directory):
        self.finish(self.add_job(QUALITY))
        job = self.add_job(PLAN)
        self.activate(patch, PLAN)
        context = directory / "context.json"
        output = directory / "plan.json"
        origin = [str(ROOT / "scripts/source_ci_runtime.py"), "--log-dir", str(directory / "logs")]
        result = _run(
            self.project,
            *origin,
            "context",
            "--seal",
            "--repository",
            REPOSITORY,
            "--source-sha",
            self.source_sha,
            "--event-sha",
            self.source_sha,
            "--event-name",
            "push",
            "--run-head-sha",
            self.source_sha,
            "--run-id",
            "7",
            "--run-attempt",
            str(self.current_attempt),
            "--output",
            str(context),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        history = directory.parent / "profile.json"
        if not history.exists():
            patch.setenv("COVERAGE_FILE", str(directory / "collection.db"))
            profile, nodes = _collect(context, ShardContext.read(context))
            _history(history, profile, nodes, seconds=145)
        planned = _run(
            self.project,
            str(ROOT / "scripts/plan_ci_shards.py"),
            "--log-dir",
            str(directory / "logs"),
            "--context",
            str(context),
            "--duration-policy",
            "source-required-v1",
            "--duration-profile",
            str(history),
            "--output",
            str(output),
            "--",
            *SELECTORS,
            env_patch={"PYTEST_PLUGINS": "pytest_cov.plugin", "COVERAGE_FILE": str(directory / "collection.db")},
        )
        assert planned.returncode == 0, planned.stdout + planned.stderr
        matrix = directory / "matrix"
        exported = _run(self.project, *origin, "matrix", "--plan", str(output), "--github-output", str(matrix))
        assert exported.returncode == 0, exported.stdout + exported.stderr
        assert matrix.read_text().splitlines() == ['matrix={"shard":[1,2,3]}', "count=3", f"planning_attempt={self.current_attempt}"]
        self.upload(job, {"plan.json": output.read_bytes()})
        self.finish(job)

    def gate(self, directory, mode):
        with pytest.MonkeyPatch.context() as step:
            if mode == "verify":
                step.setenv("GITHUB_OUTPUT", str(directory / "verified"))
            elif mode == "final":
                step.setenv("SOURCE_QUALIFICATION_SHA", (directory / "verified").read_text().strip().split("=")[1])
            return check_source_test_shards.main(["--mode", mode, "--repository", REPOSITORY, "--source-sha", self.source_sha, "--run-id", "7", "--run-attempt", str(self.current_attempt), "--plan", str(directory / "plan.json"), "--artifacts", str(directory / "artifacts")])

    def shard(self, patch, directory, number):
        start = time.perf_counter()
        job = self.add_job(number)
        self.activate(patch, number)
        assert self.gate(directory, "fetch") == 0
        patch.setattr(source_ci_contract, "measure_runtime", _runtime)
        output = directory / "conditions.json"
        source_ci_runtime._observe(Namespace(plan=directory / "plan.json", output=output, shard=number, github_output=directory / "output"))
        assert (directory / "output").read_text() == f"digest={digest(output.read_bytes())}\n"
        receipt = directory / "receipt.json"
        trace = directory / "trace"
        arguments = shlex.split(_step(SHARD, "Run complete required source selection")["run"].replace("${{ matrix.shard }}", str(number)).replace("$RUNNER_TEMP/source-plan", str(directory)).replace("$RUNNER_TEMP/source-shard", str(directory)))
        assert arguments[:3] == ["uv", "run", "python"]
        begin = time.perf_counter()
        result = _run(self.project, *arguments[3:], env_patch={"COVERAGE_FILE": str(directory / "coverage/coverage.db"), "PYTEST_PLUGINS": "pytest_cov.plugin", "TEST_TRACE": str(trace)})
        elapsed = time.perf_counter() - begin
        fail = number == 2 and self.current_attempt == 1
        assert result.returncode == int(fail), result.stdout + result.stderr
        assert receipt.is_file(), result.stdout + result.stderr
        assert json.loads(receipt.read_bytes())["complete"] is (not fail)
        self.trace[self.current_attempt][number] = trace.read_text()
        if fail:
            next(step for step in job["steps"] if step["name"] == "Run complete required source selection")["conclusion"] = "failure"
        self.upload(job, {name: (directory / name).read_bytes() for name in ("conditions.json", "receipt.json", "coverage/coverage.db")})
        self.finish(job, "failure" if fail else "success")
        return begin - start, elapsed

    def run(self, patch, directory, *, selective):
        begin = time.perf_counter()
        directory.mkdir()
        self.current_attempt += 1
        n = self.current_attempt
        self.trace[n] = {}
        self.runs[n] = {"id": 7, "run_attempt": n, "workflow_id": 23, "head_sha": self.source_sha, "event": "push", "head_branch": "main", "path": WORKFLOW_PATH, "repository": {"full_name": REPOSITORY, "id": 831}, "status": "in_progress", "conclusion": None, "run_started_at": _now()}
        self.jobs[n] = {}
        if selective:
            for key, previous in self.jobs[n - 1].items():
                if key == AGGREGATE or previous["conclusion"] != "success":
                    continue
                alias = deepcopy(previous)
                new_id = alias["id"] + 100
                alias.update(id=new_id, run_attempt=n, created_at=_now(), check_run_url=f"https://api.github.com/repos/{REPOSITORY}/check-runs/{new_id}")
                self.jobs[n][key] = alias
        else:
            self.plan(patch, directory)
        planned = time.perf_counter()
        setup, tests = 0.0, 0.0
        for m in (1, 2, 3):
            if m not in self.jobs[n]:
                before, elapsed = self.shard(patch, directory / f"shard-{m}", m)
                setup += before
                tests += elapsed
        aggregate = time.perf_counter()
        job = self.add_job(AGGREGATE)
        self.activate(patch, AGGREGATE)
        destination = directory / "aggregate"
        assert self.gate(destination, "fetch") == 0
        self.plan_bytes = (destination / "plan.json").read_bytes()
        if n == 1:
            rejected = subprocess.run(["bash", "-c", _step(AGGREGATE, "Reject an unsuccessful matrix dependency")["run"]], check=False)
            assert rejected.returncode == 1 and self.gate(destination, "verify") == 1
            self.finish(job, "failure")
            self.runs[n].update(status="completed", conclusion="failure")
            return
        assert self.gate(destination, "verify") == 0
        assert combine_source_coverage.main(["--plan", str(destination / "plan.json"), "--artifacts", str(destination / "artifacts"), "--output", str(destination / "reports")]) == 0
        assert (destination / "reports/coverage.xml").is_file()
        assert (destination / "reports/htmlcov/index.html").is_file()
        patch.setenv("GITHUB_OUTPUT", str(destination / "output"))
        patch.setenv("GITHUB_STEP_SUMMARY", str(destination / "summary"))
        assert self.gate(destination, "final") == 0
        publication = (destination / "output").read_text().strip().split("=")[1]
        assert publication == ("mixed" if selective else "2")
        next(s for s in job["steps"] if s["name"].startswith("Complete source proof"))["name"] = f"Complete source proof {publication}"
        self.measurements = {"plan": planned - begin, "queue": 0.0, "setup": setup, "test": tests, "aggregate": time.perf_counter() - aggregate, "elapsed": time.perf_counter() - begin}
        self.destination = destination


@pytest.fixture(scope="module")
def attempts(tmp_path_factory):
    root = tmp_path_factory.mktemp("source-rerun-commands")
    tracked = {name: (ROOT / name).read_bytes() for name in CONTRACT_FILES if name not in {"pyproject.toml", "uv.lock", "tests/conftest.py"}}
    tracked["src/auto_coder/tiny.py"] = b"def square(n): return n*n\n"
    tracked[".gitignore"] = b"__pycache__\n.pytest_cache\n.coverage*\n"
    project, _, context = _project(root, source=SOURCE, tracked=tracked)
    subprocess.run(["git", "config", "remote.origin.url", f"https://github.com/{REPOSITORY}.git"], cwd=project, check=True)
    with pytest.MonkeyPatch.context() as patch:
        first = Actions(project, context.checkout_sha)
        first.run(patch, root / "first", selective=False)
        selective, full = deepcopy(first), deepcopy(first)
        selective.run(patch, root / "selective", selective=True)
        full.run(patch, root / "full", selective=False)
    return first, selective, full


def test_real_native_failure_selective_recovery_and_complete_retry(attempts):
    first, selective, full = attempts
    assert first.trace[1] == {1: "01", 2: "23", 3: "45"}
    assert selective.trace[2] == {2: "23"}
    assert full.trace[2] == first.trace[1]
    assert first.plan_bytes == selective.plan_bytes != full.plan_bytes
    assert first.jobs[1][2]["conclusion"] == "failure"
    for run, expected in [(selective, [1, 2, 1]), (full, [2, 2, 2])]:
        proof = json.loads((run.destination / "reports/qualification.json").read_bytes())
        assert proof["aggregate_attempt"] == 2
        assert [s["attempt"] for s in proof["shards"]] == expected
        assert [s["job_id"] for s in proof["shards"]] == ([101, 202, 103] if run is selective else [201, 202, 203])
        assert [s["artifact_id"] for s in proof["shards"]] == [s["job_id"] + 1000 for s in proof["shards"]]
        plan, _ = read_plan(run.destination / "plan.json")
        assert [len(s) for s in plan.shards] == [2, 2, 2]
        report = build_report(run, plan, run.destination / "artifacts", ROOT / "tests/data/pr-test-durations.json", 7, 2, True)
        assert [s["producing_attempt"] for s in report["shards"]] == expected
    print("Measured local source recovery seconds", json.dumps({"selective": selective.measurements, "full": full.measurements}))


@pytest.fixture
def retry(attempts, monkeypatch):
    run = deepcopy(attempts[1])
    run.activate(monkeypatch, AGGREGATE)
    run.history_reads = 0
    return run


def _files(run, key):
    with zipfile.ZipFile(io.BytesIO(run.archives[key])) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


@pytest.mark.parametrize(
    "defect",
    [
        "alias-runner",
        "alias-steps",
        "aliased-old-failure",
        "missing-history",
        "foreign-run",
        "foreign-repository",
        "foreign-head",
        "duplicate-job",
        "missing-job",
        "new-generation",
        "changed-check-id",
        "expired",
        "foreign-artifact",
        "duplicate-artifact",
        "untrusted-upload",
        "substituted-zip",
        "wrong-size",
        "newer-run",
        "read-failure",
    ],
)
def test_history_cannot_be_assembled_from_inconsistent_or_expired_evidence(retry, tmp_path, defect):
    assert retry.gate(tmp_path, "fetch") == 0
    current = retry.jobs[2]
    if defect == "alias-runner":
        current[3]["runner_name"] = "another runner"
    elif defect == "alias-steps":
        current[1]["steps"][0]["conclusion"] = "cancelled"
    elif defect == "aliased-old-failure":
        current[2].update(started_at=retry.jobs[1][2]["started_at"], completed_at=retry.jobs[1][2]["completed_at"])
    elif defect == "missing-history":
        del retry.runs[1]
    elif defect == "foreign-run":
        retry.jobs[1][2]["run_id"] = 98765
    elif defect == "foreign-repository":
        retry.runs[1]["repository"]["full_name"] = "another/repo"
    elif defect == "foreign-head":
        retry.runs[1]["head_sha"] = "f" * 40
    elif defect == "duplicate-job":
        current[99] = dict(current[2], id=299)
    elif defect == "missing-job":
        del retry.jobs[1][3]
    elif defect == "new-generation":
        current[PLAN].update(started_at=retry.runs[2]["run_started_at"], completed_at=_now())
    elif defect == "changed-check-id":
        current[2]["check_run_url"] = f"https://api.github.com/repos/{REPOSITORY}/check-runs/299"
    elif defect == "expired":
        retry.artifacts[1103]["expired"] = True
    elif defect == "foreign-artifact":
        retry.artifacts[1202]["workflow_run"]["id"] = 8
    elif defect == "duplicate-artifact":
        retry.artifacts[1901] = dict(retry.artifacts[1101], id=1901)
    elif defect == "untrusted-upload":
        retry.artifacts[1202]["id"] = 1901
    elif defect == "substituted-zip":
        retry.archives[1202] = retry.archives[1102]
    elif defect == "wrong-size":
        retry.artifacts[1101]["size_in_bytes"] = 2
    elif defect == "newer-run":
        retry.invalidate = True
    else:
        del retry.runs[2]
    assert retry.gate(tmp_path, "verify") == 1
    assert not (tmp_path / "artifacts/qualification.json").exists()


@pytest.mark.parametrize(("n", "key"), [(1, QUALITY), (2, QUALITY), (1, PLAN), (2, PLAN), (1, 2), (2, 1), (2, 2), (1, AGGREGATE), (2, AGGREGATE)])
def test_foreign_native_check_is_refused_even_for_retained_and_superseded_jobs(retry, tmp_path, n, key, capsys):
    assert retry.gate(tmp_path, "fetch") == 0
    job = retry.jobs[n][key]
    job["check_run_url"] = job["check_run_url"].replace(REPOSITORY, "another/repo")
    assert retry.gate(tmp_path, "verify") == 1
    assert "Unverifiable native check run" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("unknown", "unknown or unfinished result"),
        ("missing", "unknown or unfinished result"),
        ("false-pass", "Unsuccessful native step"),
        ("false-run-pass", "Successful native attempt contradicts its job results"),
        ("false-aggregate-pass", "Aggregate proof conflicts with the producing attempts"),
        ("late-plan", "shard started before the planner completed"),
        ("plan-after-retry", "Aggregate started before its dependency completed"),
        ("late-quality", "Aggregate started before its dependency completed"),
        ("falsified-quality", "Conflicting native step chronology"),
        ("overlap", "Conflicting native workflow history"),
        ("late-upload", "Source archive was not uploaded by its producer"),
    ],
)
def test_native_history_requires_consistent_results_and_chronology(retry, tmp_path, defect, reason, capsys):
    assert retry.gate(tmp_path, "fetch") == 0
    prior, current = retry.jobs[1], retry.jobs[2]
    if defect in ("unknown", "missing", "false-pass"):
        prior[2]["conclusion"] = {"unknown": "inconclusive", "missing": None, "false-pass": "success"}[defect]
    elif defect == "false-run-pass":
        retry.runs[1]["conclusion"] = "success"
    elif defect == "false-aggregate-pass":
        prior[AGGREGATE]["conclusion"] = "success"
    elif defect in ("late-plan", "plan-after-retry"):
        for jobs in (prior, current):
            jobs[PLAN]["completed_at"] = (prior if defect == "late-plan" else current)[2]["started_at"]
    elif defect == "late-quality":
        current[QUALITY].update(started_at=_now(), completed_at=_now())
    elif defect == "falsified-quality":
        current[QUALITY].update(started_at=current[2]["started_at"], completed_at=current[2]["completed_at"])
    elif defect == "overlap":
        prior[AGGREGATE]["completed_at"] = current[2]["started_at"]
    else:
        retry.artifacts[1202]["created_at"] = "2100-01-01T00:00:00Z"
    assert retry.gate(tmp_path, "verify") == 1
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize("newer", ["failure", "cancelled", "skipped", "unfinished", "receipt-less"])
def test_later_actual_execution_blocks_an_earlier_pass(retry, tmp_path, newer, capsys):
    assert retry.gate(tmp_path, "fetch") == 0
    job = retry.add_job(3)
    if newer == "receipt-less":
        files = _files(retry, 1103)
        del files["receipt.json"]
        retry.upload(job, files)
    if newer != "unfinished":
        retry.finish(job, "success" if newer == "receipt-less" else newer)
    retry.add_job(AGGREGATE)
    assert retry.gate(tmp_path, "verify") == 1
    reason = {"unfinished": "dependency completion has no timestamp", "receipt-less": "Required source evidence missing in artifact 1203"}.get(newer, "Latest actual execution was not successful")
    assert reason in capsys.readouterr().err
    assert not (tmp_path / "artifacts/qualification.json").exists()


BAD_NATIVE = "shard 2 has incomplete or failed native pytest evidence"
BAD_IDENTITY = "shard 2 receipt does not match plan/run/actual attempt identity"


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("missing", BAD_NATIVE),
        ("duplicate", BAD_NATIVE),
        ("reordered", BAD_NATIVE),
        ("bad-phase", BAD_NATIVE),
        ("late-call", BAD_NATIVE),
        ("interleaved", BAD_NATIVE),
        ("missing-call", BAD_NATIVE),
        ("call-after-skip", BAD_NATIVE),
        ("rerun-outcome", BAD_NATIVE),
        ("repeated-execution", BAD_NATIVE),
        ("wrong-attempt", BAD_IDENTITY),
        ("wrong-plan", BAD_IDENTITY),
        ("legacy", BAD_IDENTITY),
        ("stale-coverage", "Substituted invocation, conditions, producer or coverage for source shard 2"),
        ("missing-coverage", "Required source evidence missing in artifact 1202"),
        ("drift", "Material execution conditions changed for source shard 2"),
        ("missing-runtime", "Missing or unsupported runtime evidence for image_version"),
        ("runner", "Source shard 2 producer differs from its native runner"),
        ("foreign-check", "Source shard 2 execution differs from the plan or native job"),
    ],
)
def test_immutable_but_ineligible_actual_execution_is_not_reused(retry, tmp_path, defect, reason, capsys):
    assert retry.gate(tmp_path, "fetch") == 0
    files = _files(retry, 1202)
    receipt = json.loads(files["receipt.json"])
    observed = json.loads(files["conditions.json"])
    if defect == "missing":
        receipt["executed"].pop()
    elif defect == "duplicate":
        receipt["collected"].append(receipt["collected"][0])
    elif defect == "reordered":
        receipt["executed"].reverse()
    elif defect == "bad-phase":
        receipt["reports"][-1]["outcome"] = "failed"
    elif defect == "late-call":
        reports = receipt["reports"]
        reports[1], reports[2] = reports[2], reports[1]
    elif defect == "interleaved":
        reports = receipt["reports"]
        reports[2], reports[3] = reports[3], reports[2]
    elif defect == "missing-call":
        del receipt["reports"][1]
    elif defect == "call-after-skip":
        receipt["reports"][0]["outcome"] = "skipped"
    elif defect == "rerun-outcome":
        receipt["reports"][1]["outcome"] = "rerun"
    elif defect == "repeated-execution":
        receipt["reports"][:0] = receipt["reports"][:3]
    elif defect == "wrong-attempt":
        receipt["run_attempt"] = 1
    elif defect == "wrong-plan":
        receipt["plan_digest"] = "0" * 64
    elif defect == "legacy":
        receipt["schema_version"] = "source-ci-shard-receipt-v1"
    elif defect == "stale-coverage":
        files["coverage/coverage.db"] += b"stale"
    elif defect == "missing-coverage":
        del files["coverage/coverage.db"]
    elif defect == "drift":
        observed["runtime"]["material"]["chromium"] = "151.0.1.0"
    elif defect == "missing-runtime":
        del observed["runtime"]["material"]["image_version"]
    elif defect == "runner":
        observed["runtime"]["runner"] = "unrelated runner"
    else:
        observed["check_run_id"] = 9999
    files["conditions.json"] = _canonical(observed)
    receipt["conditions_sha256"] = digest(files["conditions.json"])
    files["receipt.json"] = _canonical(receipt)
    retry.upload(retry.jobs[2][2], files)
    assert retry.gate(tmp_path, "verify") == 1
    assert f"Source evidence refused: {reason}." in capsys.readouterr().err
    assert not (tmp_path / "artifacts/qualification.json").exists()


@pytest.mark.parametrize("change", ["identical", "setup-skip", "call-xfail"])
def test_repacked_native_receipt_preserves_allowed_pytest_outcomes(retry, tmp_path, change):
    assert retry.gate(tmp_path, "fetch") == 0
    files = _files(retry, 1202)
    receipt = json.loads(files["receipt.json"])
    if change == "setup-skip":
        receipt["reports"][0]["outcome"] = "skipped"
        del receipt["reports"][1]
    elif change == "call-xfail":
        receipt["reports"][1].update(outcome="skipped", wasxfail="expected failure")
    files["receipt.json"] = _canonical(receipt)
    original_time = retry.artifacts[1202]["created_at"]
    retry.upload(retry.jobs[2][2], files)
    assert retry.artifacts[1202]["created_at"] == original_time
    assert retry.gate(tmp_path, "verify") == 0


@pytest.mark.parametrize("attempt", [1, 2])
def test_dispatched_shard_can_read_the_verified_plan_while_siblings_are_queued(retry, tmp_path, monkeypatch, attempt):
    # GitHub may continue reporting the whole run and attempt as queued
    # while individual matrix cells are already running on available hosts.
    retry.current_attempt = attempt
    retry.runs[attempt].update(status="queued", conclusion=None)
    retry.jobs[attempt][2].update(status="in_progress", conclusion=None, completed_at=None)
    retry.jobs[attempt][3].update(status="queued", conclusion=None, started_at=None, completed_at=None)
    retry.activate(monkeypatch, 2)
    assert retry.gate(tmp_path, "fetch") == 0
    assert (tmp_path / "plan.json").read_bytes() == retry.plan_bytes


def test_queued_run_cannot_qualify_even_with_every_shard_successful(retry, tmp_path, capsys):
    assert retry.gate(tmp_path, "fetch") == 0
    retry.runs[2].update(status="queued")
    assert retry.gate(tmp_path, "verify") == 1
    assert "superseded native workflow attempt" in capsys.readouterr().err
    assert not (tmp_path / "artifacts/qualification.json").exists()


@pytest.mark.parametrize("defect", ["prior-queued", "unknown", "contradictory", "expired", "replaced"])
def test_queued_dispatch_still_requires_a_current_attempt_and_sealed_planner(retry, tmp_path, monkeypatch, defect):
    retry.activate(monkeypatch, 2)
    retry.runs[2].update(status="queued")
    if defect == "prior-queued":
        retry.runs[1].update(status="queued", conclusion=None)
    elif defect == "unknown":
        retry.runs[2].update(status="unknown")
    elif defect == "contradictory":
        retry.runs[2].update(conclusion="cancelled")
    elif defect == "expired":
        retry.artifacts[int(retry.seal["SOURCE_PLAN_ID"])]["expired"] = True
    else:
        retry.invalidate = True
    assert retry.gate(tmp_path, "fetch") == 1
    assert not (tmp_path / "plan.json").exists()


@pytest.mark.parametrize("defect", ["checkout", "workflow", "tampered-plan", "missing-seal", "planner-attempt", "relabelled-plan", "legacy-plan", "replacement-plan"])
def test_shards_refuse_plan_drift_before_native_dispatch(retry, tmp_path, defect, monkeypatch):
    retry.activate(monkeypatch, 2)
    key = int(retry.seal["SOURCE_PLAN_ID"])
    if defect == "checkout":
        monkeypatch.setenv("GITHUB_SHA", "b" * 40)
    elif defect == "workflow":
        monkeypatch.setenv("GITHUB_WORKFLOW_SHA", "c" * 40)
    elif defect == "tampered-plan":
        retry.archives[key] += b"different bytes"
    elif defect == "missing-seal":
        monkeypatch.delenv("SOURCE_PLAN_ID")
    elif defect == "planner-attempt":
        monkeypatch.setenv("SOURCE_PLAN_ATTEMPT", "2")
    else:
        plan = json.loads(retry.plan_bytes)
        if defect == "relabelled-plan":
            plan["origin"]["run_attempt"] = "2"
        elif defect == "legacy-plan":
            del plan["origin"]["execution_contract"]
        else:
            plan["semantic"]["inventory"].pop()
        retry.upload(retry.jobs[1][PLAN], {"plan.json": _canonical(plan)})
        retry.jobs[2][PLAN]["steps"] = deepcopy(retry.jobs[1][PLAN]["steps"])
        monkeypatch.setenv("SOURCE_PLAN_DIGEST", retry.seal["SOURCE_PLAN_DIGEST"])
    assert retry.gate(tmp_path, "fetch") == 1
    assert not (tmp_path / "plan.json").exists()


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("substitute-id", "Missing, substituted or expired source archive"),
        ("foreign-check", "Unverifiable native check run"),
        ("foreign-alias-check", "Unverifiable native check run"),
        ("missing-attempt", "native run attempt Actions API readback unavailable"),
        ("missing-planner", "missing or foreign native jobs"),
        ("altered-marker", "Missing, substituted or expired source archive"),
        ("expired-plan", "Missing, substituted or expired source archive"),
        ("foreign-archive", "Source archive was not uploaded by its producer"),
        ("replaced-planner", "newer planning execution"),
        ("newer-attempt", "superseded native workflow attempt"),
    ],
)
def test_native_planner_is_verified_before_dispatch(retry, tmp_path, defect, reason, monkeypatch, capsys):
    retry.activate(monkeypatch, 2)
    key = int(retry.seal["SOURCE_PLAN_ID"])
    if defect == "substitute-id":
        retry.archives[4711] = retry.archives[key]
        retry.artifacts[4711] = dict(retry.artifacts[key], id=4711)
        monkeypatch.setenv("SOURCE_PLAN_ID", "4711")
    elif defect in ("foreign-check", "foreign-alias-check"):
        planner = retry.jobs[1 if defect == "foreign-check" else 2][PLAN]
        planner["check_run_url"] = planner["check_run_url"].replace(REPOSITORY, "another/repo")
    elif defect == "missing-attempt":
        del retry.runs[1]
    elif defect == "missing-planner":
        del retry.jobs[1][PLAN]
    elif defect == "altered-marker":
        for jobs in retry.jobs.values():
            jobs[PLAN]["steps"][-1]["name"] = f"Seal source plan {key} " + "0" * 64
    elif defect == "expired-plan":
        retry.artifacts[key]["expired"] = True
    elif defect == "foreign-archive":
        retry.artifacts[key]["workflow_run"]["id"] = 991
    elif defect == "replaced-planner":
        retry.jobs[2][PLAN].update(started_at=retry.runs[2]["run_started_at"], completed_at=_now())
    else:
        retry.invalidate = True
    assert retry.gate(tmp_path, "fetch") == 1
    assert reason in capsys.readouterr().err
    assert not (tmp_path / "plan.json").exists()


def test_latest_check_blocks_retirement_and_changed_coverage_after_adjudication(retry, tmp_path, monkeypatch):
    assert retry.gate(tmp_path, "fetch") == 0
    assert retry.gate(tmp_path, "verify") == 0
    (tmp_path / "artifacts/source-test-shard-7-1-1/coverage/coverage.db").write_bytes(b"stale replacement")
    with pytest.raises(ValueError, match="coverage changed"):
        combine_source_coverage.combine(tmp_path / "plan.json", tmp_path / "artifacts", tmp_path / "reports")
    retry.artifacts[1101]["expired"] = True
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    assert retry.gate(tmp_path, "final") == 1
    assert not (tmp_path / "output").exists()


ARTIFACTS = "actions/runs/7/artifacts?per_page=100"
NEXT_PAGE = ARTIFACTS + "&page=2"


def _final_reads(run, monkeypatch, tmp_path, pages):
    """Replay only the wire responses over the real final command and Git-data client."""
    run.activate(monkeypatch, AGGREGATE)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setattr(check_source_test_shards, "GitHubGitDataClient", GitHubGitDataClient)
    requests = []
    waits = []
    monkeypatch.setattr(source_ci_history, "sleep", waits.append)

    def send(transport, request):
        assert request.method == "GET"
        base = f"https://api.github.com/repos/{REPOSITORY}/"
        assert str(request.url).startswith(base)
        path = str(request.url).removeprefix(base)
        requests.append(path)
        if path in (ARTIFACTS, NEXT_PAGE):
            return pages.pop(0)
        response = run.request("GET", path)
        return httpx.Response(response.status, json=response.data)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    return requests, waits


def _page(total, items):
    return httpx.Response(200, json={"total_count": total, "artifacts": items})


@pytest.mark.parametrize(("index", "publication"), [(2, "2"), (1, "mixed")])
def test_final_restarts_inconsistent_run_artifacts(attempts, tmp_path, monkeypatch, index, publication):
    run = deepcopy(attempts[index])
    # Match the incident's later count with unrelated uploads alongside the real sealed evidence.
    items = list(run.artifacts.values())
    items.extend({"id": 2000 + n, "name": f"diagnostic-{n}"} for n in range(31 - len(items)))
    pages = [_page(31, items[:30]), _page(31, []), _page(31, items)]
    requests, waits = _final_reads(run, monkeypatch, tmp_path, pages)
    assert run.gate(run.destination, "final") == 0
    native = ["actions/runs/7"]
    for attempt in range(index, 3):
        native += [f"actions/runs/7/attempts/{attempt}", f"actions/runs/7/attempts/{attempt}/jobs?per_page=100"]
    assert requests == [*native, ARTIFACTS, NEXT_PAGE, *native, ARTIFACTS, "actions/runs/7"]
    assert waits == [1]
    assert (tmp_path / "output").read_text() == f"publication={publication}\n"


@pytest.mark.parametrize("recover", [True, False])
def test_final_artifact_recovery_has_one_budget_across_pages(retry, tmp_path, monkeypatch, recover, capsys):
    items = list(retry.artifacts.values())
    items = [{"id": 2000 + n, "name": f"diagnostic-{n}"} for n in range(101 - len(items))] + items
    pages = [_page(101, items[:100]), _page(102, items[100:]), _page(101, items[:100]), _page(101, []), _page(101, items[:100]), _page(101, items[100:] if recover else [])]
    requests, waits = _final_reads(retry, monkeypatch, tmp_path, pages)
    assert retry.gate(retry.destination, "final") == (0 if recover else 1)
    assert [path for path in requests if "/artifacts" in path] == [ARTIFACTS, NEXT_PAGE] * 3
    assert waits == [1, 2]
    if recover:
        assert (tmp_path / "output").read_text() == "publication=mixed\n"
    else:
        assert "Source evidence refused: Actions artifacts result page is missing or truncated (page 2, received 100 of 101)" in capsys.readouterr().err
        assert not (tmp_path / "output").exists()
        assert not (tmp_path / "summary").exists()


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        (401, "Actions API readback unavailable"),
        (403, "Actions API readback unavailable"),
        (404, "Actions API readback unavailable"),
        (429, "Actions API readback unavailable"),
        (503, "Actions API readback unavailable"),
        ("invalid-page", "result page is missing or truncated"),
        ("invalid-count", "total_count unavailable"),
        ("over-limit", "total_count unavailable"),
        ("duplicate-id", "result ID is missing or duplicated"),
        ("duplicate-name", "Duplicate native source artifact"),
        ("missing", "Native evidence changed"),
        ("foreign", "Native evidence changed"),
        ("wrong-attempt", "Native evidence changed"),
        ("expired", "Native evidence changed"),
        ("job-changed", "Native evidence changed"),
    ],
)
def test_final_artifact_retry_never_substitutes_partial_or_invalid_evidence(retry, tmp_path, monkeypatch, capsys, defect, reason):
    items = list(retry.artifacts.values())
    # Even a partial listing containing every required upload has no authority.
    pages = [_page(len(items) + 1, items), _page(len(items) + 1, [])]
    shard = retry.artifacts[1202]
    if isinstance(defect, int):
        pages.append(httpx.Response(defect, json={"total_count": len(items), "artifacts": items}))
    elif defect == "invalid-page":
        pages.append(_page(len(items), None))
    elif defect == "invalid-count":
        pages.append(_page(True, items))
    elif defect == "over-limit":
        pages.append(_page(2001, items))
    else:
        if defect == "duplicate-id":
            items.append(shard)
        elif defect == "duplicate-name":
            items.append(dict(shard, id=9999))
        elif defect == "missing":
            items.remove(shard)
        elif defect == "foreign":
            shard["workflow_run"]["id"] = 8
        elif defect == "wrong-attempt":
            shard["name"] = "source-test-shard-7-3-2"
        elif defect == "expired":
            shard["expired"] = True
        pages.append(_page(len(items), items))
    requests, waits = _final_reads(retry, monkeypatch, tmp_path, pages)
    if defect == "job-changed":

        def change_job(delay):
            waits.append(delay)
            retry.jobs[2][2]["runner_name"] = "replaced"

        monkeypatch.setattr(source_ci_history, "sleep", change_job)
    assert retry.gate(retry.destination, "final") == 1
    assert reason in capsys.readouterr().err
    assert [path for path in requests if "/artifacts" in path] == [ARTIFACTS, NEXT_PAGE, ARTIFACTS]
    assert waits == [1]
    assert not (tmp_path / "output").exists()
    assert not (tmp_path / "summary").exists()


def _publish(run, patch):
    config = yaml.safe_load((ROOT / ".github/workflows/publish-tested-source.yml").read_text())
    publication = config["jobs"]["publish-tested-source"]
    assert publication["if"] == "github.event.workflow_run.event == 'push' && github.event.workflow_run.head_branch == 'main'"
    assert publication["steps"][0]["with"]["ref"] == "${{ github.event.workflow_run.head_sha }}"
    args = publication["steps"][-1]["run"].replace("\\\n", " ")
    args = args.replace("${{ github.repository }}", REPOSITORY)
    for key, value in {**run.runs[2], "updated_at": _now()}.items():
        args = args.replace("${{ github.event.workflow_run." + key + " }}", str(value))
    command = shlex.split(args)
    assert command[:5] == ["uv", "run", "python", "-m", "auto_coder.tested_source_refs"]
    patch.setattr(sys, "argv", command[4:])
    patch.setenv("AUTO_CODER_PUBLICATION_REPOSITORY", REPOSITORY)
    patch.setenv("GITHUB_TOKEN", "controlled-publisher")
    patch.chdir(run.project)
    patch.setattr(tested_source_refs, "GitHubGitDataClient", lambda *_: run)
    run.finish(run.jobs[2][AGGREGATE])
    run.runs[2].update(status="completed", conclusion="success")
    return tested_source_refs.main()


@pytest.mark.parametrize("disturbance", ["mixed", "alias-quality", "alias-plan", "alias-shard", "missing-step", "incomplete", "not-main", "not-push"])
def test_publication_entry_never_writes_on_mixed_or_ineligible_green_history(attempts, monkeypatch, disturbance):
    run = deepcopy(attempts[1 if disturbance == "mixed" else 2])
    if disturbance.startswith("alias-"):
        key = {"alias-quality": QUALITY, "alias-plan": PLAN, "alias-shard": 1}[disturbance]
        run.jobs[2][key]["started_at"] = run.jobs[1][key]["started_at"]
    elif disturbance == "missing-step":
        run.jobs[2][AGGREGATE]["steps"].pop()
    elif disturbance == "incomplete":
        del run.jobs[2][1]
    elif disturbance == "not-main":
        run.runs[2]["head_branch"] = "release/one"
    elif disturbance == "not-push":
        run.runs[2]["event"] = "pull_request"
    with pytest.raises(tested_source_refs.TestedSourceError, match="publication refused"):
        _publish(run, monkeypatch)
    assert run.creates == 0 and run.ref is None


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("foreign-run", "Job identity conflicts"),
        ("foreign-check", "Unverifiable native check run"),
        ("other-check", "Unverifiable native check run"),
        ("contradictory-proof", "ambiguous Complete source proof"),
        ("failed-proof", "Unsuccessful native step"),
        ("missing-plan-seal", "ambiguous Seal source"),
        ("missing-shard-seal", "ambiguous Seal source"),
        ("incomplete-seal", "Invalid native upload seal"),
        ("failed-seal", "Unsuccessful native step"),
        ("shared-upload", "same immutable upload"),
        ("exchanged-steps", "out-of-order native step"),
        ("late-seal", "Conflicting native step chronology"),
        ("late-plan", "shard started before the planner completed"),
        ("late-quality", "Aggregate started before its dependency completed"),
    ],
)
def test_publication_demands_native_seals_chronology_and_unique_proof(attempts, monkeypatch, defect, reason):
    run = deepcopy(attempts[2])
    jobs = run.jobs[2]
    shard = jobs[1]
    aggregate = jobs[AGGREGATE]
    if defect in ("foreign-run", "foreign-check"):
        field = "run_url" if defect == "foreign-run" else "check_run_url"
        shard[field] = shard[field].replace(REPOSITORY, "another/repo")
    elif defect == "other-check":
        shard["check_run_url"] = jobs[2]["check_run_url"]
    elif defect == "contradictory-proof":
        aggregate["steps"].append(dict(aggregate["steps"][-1], name="Complete source proof mixed"))
    elif defect == "failed-proof":
        aggregate["steps"][-1]["conclusion"] = "failure"
    elif defect in ("missing-plan-seal", "missing-shard-seal"):
        jobs[PLAN if defect == "missing-plan-seal" else 1]["steps"].pop()
    elif defect == "incomplete-seal":
        shard["steps"][-1]["name"] = shard["steps"][-1]["name"].rsplit(" ", 1)[0]
    elif defect == "failed-seal":
        shard["steps"][-1]["conclusion"] = "failure"
    elif defect == "shared-upload":
        shard["steps"][-1]["name"] = jobs[2]["steps"][-1]["name"]
    elif defect == "exchanged-steps":
        steps = shard["steps"]
        steps[-2], steps[-1] = steps[-1], steps[-2]
    elif defect == "late-seal":
        shard["steps"][-1].update(started_at=_now(), completed_at=_now())
    elif defect == "late-plan":
        jobs[PLAN]["completed_at"] = jobs[2]["started_at"]
    else:
        jobs[QUALITY]["completed_at"] = _now()
    with pytest.raises(tested_source_refs.TestedSourceError, match=reason):
        _publish(run, monkeypatch)
    assert run.creates == 0 and run.ref is None


@pytest.mark.parametrize("change_during", [1, 2])
def test_new_attempt_during_publication_job_lookup_blocks_ref_creation(attempts, monkeypatch, change_during):
    run = deepcopy(attempts[2])
    original = run.request
    reads = 0

    def supersede(method, path, payload=None):
        nonlocal reads
        result = original(method, path, payload)
        if path == "actions/runs/7/attempts/2/jobs?per_page=100":
            reads += 1
            if reads == change_during:
                run.runs[3] = dict(run.runs[2], run_attempt=3, status="in_progress", conclusion=None)
                run.current_attempt = 3
        return result

    monkeypatch.setattr(run, "request", supersede)
    with pytest.raises(tested_source_refs.TestedSourceError, match="source run changed during verification"):
        _publish(run, monkeypatch)
    assert reads == change_during
    assert run.creates == change_during - 1
    assert run.ref is None and ("POST", "git/refs") not in run.requests


@pytest.mark.parametrize("historical_shards", [0, 4])
def test_same_attempt_main_publishes_and_historical_readback_keeps_original_rules(attempts, monkeypatch, historical_shards):
    run = deepcopy(attempts[2])
    assert _publish(run, monkeypatch) == 0
    assert run.creates == 1 and run.ref["ref"] == f"refs/tags/auto-coder-tested-{run.source_sha}"
    original = run.jobs[2]
    history = {key: {k: original[key][k] for k in ("name", "status", "conclusion", "run_attempt")} for key in (QUALITY, AGGREGATE)}
    for index in range(1, historical_shards + 1):
        history[index] = {"name": f"Complete source tests ({index}/4)", "status": "completed", "conclusion": "success", "run_attempt": 2}
    run.jobs[2] = history
    monkeypatch.setattr(sys, "argv", ["tested_source_refs", "--repository", REPOSITORY, "--source-sha", run.source_sha, "--verify-only"])
    assert tested_source_refs.main() == 0
    assert run.creates == 1


def test_workflow_selects_sealed_producer_and_required_aggregate():
    assert WORKFLOW["permissions"] == {"contents": "read", "actions": "read"}
    assert "context --seal" in _step(PLAN, "Bind exact source, inventory and attempt")["run"]
    assert JOBS[PLAN]["outputs"]["planning_attempt"] == "${{ steps.matrix.outputs.planning_attempt }}"
    assert JOBS[PLAN]["outputs"]["artifact_id"] == "${{ steps.plan.outputs.artifact-id }}"
    assert JOBS[PLAN]["outputs"]["artifact_digest"] == "${{ steps.plan.outputs.artifact-digest }}"
    for key in (SHARD, AGGREGATE):
        env = JOBS[key]["env"]
        for name, expected in {"SOURCE_PLAN_ATTEMPT": "planning_attempt", "SOURCE_PLAN_ID": "artifact_id", "SOURCE_PLAN_DIGEST": "artifact_digest"}.items():
            assert env[name] == "${{ needs.source-plan.outputs." + expected + " }}"
        fetch = _step(key, "Download sealed complete-source plan")
        assert "--mode fetch" in fetch["run"] and "if" not in fetch and "continue-on-error" not in fetch
        assert "source-test-plan-" not in fetch["run"]
    names = [step.get("name", "") for step in JOBS[SHARD]["steps"]]
    assert names.index("Verify real headless Chromium") < names.index("Observe source execution conditions") < names.index("Run complete required source selection") < names.index("Retain shard diagnostics")
    assert len([name for name in names if name.startswith("Seal source shard ") and "steps.conditions.outputs.digest" in name and "steps.shard.outputs.artifact-id" in name and "steps.shard.outputs.artifact-digest" in name]) == 1
    final = _step(AGGREGATE, "Recheck native history after coverage upload")
    assert "--mode final" in final["run"] and "if" not in final and "continue-on-error" not in final
    assert final["env"]["SOURCE_QUALIFICATION_SHA"] == "${{ steps.verify.outputs.evidence }}"
    assert JOBS[AGGREGATE]["steps"].index(final) > JOBS[AGGREGATE]["steps"].index(_step(AGGREGATE, "Upload combined source coverage"))


def test_final_gate_refuses_tampered_producer_selection(retry, tmp_path, monkeypatch):
    assert retry.gate(tmp_path, "fetch") == 0
    assert retry.gate(tmp_path, "verify") == 0
    path = tmp_path / "artifacts/qualification.json"
    proof = json.loads(path.read_bytes())
    proof["shards"][0]["attempt"] = 2
    proof["same_attempt"] = True
    path.write_bytes(_canonical(proof))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "result"))
    assert retry.gate(tmp_path, "final") == 1
    assert not (tmp_path / "result").exists()


def test_incomplete_timing_is_unavailable_or_excluded_from_retry_work(retry):
    path = retry.destination / "artifacts"
    plan, _ = read_plan(retry.destination / "plan.json")
    selected = retry.jobs[2][2]
    selected["completed_at"] = None
    next(step for step in selected["steps"] if step["name"] == "Run complete required source selection")["completed_at"] = None
    report = build_report(retry, plan, path, ROOT / "tests/data/pr-test-durations.json", 7, 2, True)
    assert report["total_runner_work_seconds"] is None
    assert report["native_test_critical_path_seconds"] is None
    assert [entry["producing_attempt"] for entry in report["shards"]] == [1, 2, 1]
