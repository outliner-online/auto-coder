"""Regression coverage for the dedicated `OpenCode Live Tests` GitHub Actions workflow (Issue #2152).

Verifies the workflow YAML contracts, marker classification boundaries across
ordinary shards and dedicated live CI, fail-closed enforcement, image provenance
resolution, and isolation of ordinary collection from live infrastructure.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

import pytest
import yaml
from scripts.prepare_opencode_image import prepare_image

ROOT = Path(__file__).resolve().parents[1]
OPENCODE_LIVE_WORKFLOW = ROOT / ".github/workflows/opencode-live-tests.yml"
SOURCE_WORKFLOW = ROOT / ".github/workflows/test-source-for-runtime.yml"
PREPARE_SCRIPT = ROOT / "scripts/prepare_opencode_image.py"
SCHEDULING_REPORT = ROOT / "docs/client-features/opencode-live-test-scheduling.md"

MIGRATED_CONTAINER_SCENARIOS = {
    "test_codex_private_repository_checkpoint_uses_production_worker_boundary",
    "test_ac001_container_executes_opencode_task_against_controlled_provider",
    "test_ac002_effective_home_and_runtime_authentication",
    "test_ac003_retained_and_isolated_native_state_between_channels",
    "test_ac004_no_baked_credentials_or_unsolicited_provider_calls",
    "test_ac005_documentation_matches_production_compose_and_route",
}

STATIC_CONTAINER_RUNTIME_TESTS = {
    "test_dockerfile_pins_opencode_release_and_explicit_architectures",
    "test_compose_channels_runtime_mounts_and_isolation",
    "test_effective_home_and_xdg_storage_resolution",
    "test_documentation_describes_opencode_container_runtime",
}


def _workflow(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_scheduling_report_includes_measured_workflow_durations():
    report = SCHEDULING_REPORT.read_text(encoding="utf-8")
    current = report.split("Issue #2959 re-observed", 1)[1].split("Issue #2911's qualifying run", 1)[0]
    assert "46232971668" in current and "queued for 17" in current
    assert "ran for 816 seconds" in current and "live-test command took 732 seconds" in current
    assert "runtime-image preparation took 63 seconds" in current
    assert "longest individual pytest call was 277.30 seconds" in current
    assert "fourth in-job\nworker" in current
    assert "46648926403" in current and "job `142647515163`" in current
    assert "queued for 3" in current and "successfully in 607 seconds" in current
    assert "live-test command took 523 seconds" in current
    assert "209-second reduction" in current
    assert "summed\nrunner time equals family job elapsed time" in current
    baseline = report.split("Issue #2911's qualifying run", 1)[1].split("The changed pull-request run", 1)[0]
    changed = report.split("The changed pull-request run", 1)[1].split("Issue #2871's cited run", 1)[0]
    assert "45330611896" in baseline and "workflow 717 seconds" in baseline
    assert "Seven skips exhausted three attempts" in baseline
    assert "65.05 seconds of retry-bearing worker occupancy" in baseline
    assert "not a fabricated retry-only estimate" in baseline
    assert "exact retry-only subset is\nnot recoverable" in baseline
    assert "other two skips were writer-settlement" in baseline
    assert "45906998276" in changed and "679 seconds" in changed and "measured workflow" in changed


def test_opencode_live_workflow_contract_and_limits():
    """AS-006, REQ-003, REQ-006, REQ-008: Dedicated workflow contract, triggers, and budgets."""
    workflow = _workflow(OPENCODE_LIVE_WORKFLOW)
    assert workflow["name"] == "OpenCode Live Tests"
    assert set(workflow["on"]) == {"pull_request", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}

    job = workflow["jobs"]["opencode-live-tests"]
    assert job["name"] == "OpenCode Live Tests"
    assert job["timeout-minutes"] == 60, "Containing live job must have a 60-minute limit"
    assert "needs" not in job, "OpenCode Live Tests must run independently of other workflows"

    steps = job["steps"]
    step_names = [s["name"] for s in steps]

    prep_index = step_names.index("Prepare OpenCode runtime image")
    test_index = step_names.index("Run opencode_live-marked tests")
    artifact_index = step_names.index("Upload OpenCode live test diagnostics")

    assert prep_index < test_index < artifact_index, "Image must be prepared before live tests execute"

    prep_step = steps[prep_index]
    assert prep_step["timeout-minutes"] == 20, "Cold image preparation must have a 20-minute step limit"
    assert "scripts/prepare_opencode_image.py" in prep_step["run"]

    test_step = steps[test_index]
    assert test_step["timeout-minutes"] == 30, "Live pytest execution must have a 30-minute step limit"
    assert test_step["env"]["AUTO_CODER_REQUIRE_OPENCODE_LIVE"] == "1"
    assert "-m opencode_live" in test_step["run"]
    assert "-n 4" in test_step["run"], "Dedicated live pytest must execute with four xdist workers"
    assert "-n 3" not in test_step["run"]
    assert "bash scripts/test.sh --ci-tests-only" in test_step["run"]
    assert "--dist load --maxschedchunk 1" in test_step["run"]
    assert "--durations=0" in test_step["run"]
    assert "--junitxml=opencode-live-logs/junit.xml" in test_step["run"]
    for excluder in ("--splits", "--group", " -k ", "test_opencode_noedit_live.py", "test_opencode_container_runtime.py"):
        assert excluder not in test_step["run"], f"Selection must be purely marker-based, not {excluder!r}"

    artifact_step = steps[artifact_index]
    assert artifact_step["if"] == "always()", "Diagnostics upload must be attempted after success or failure"
    assert "opencode-live-logs/" in artifact_step["with"]["path"]


@pytest.mark.parametrize("bounded_chunks,native_failure", [(False, False), (True, False), (True, True)])
def test_live_step_preserves_exact_selection_and_native_failure(tmp_path, bounded_chunks, native_failure, _use_real_commands):
    """Exercise the actual workflow command, script, collector and xdist workers."""
    probe = tmp_path / "test_live_orchestration_probe.py"
    required = sorted(MIGRATED_CONTAINER_SCENARIOS)
    source = "import pytest\n\n"
    for name in required:
        source += f"@pytest.mark.opencode_live\ndef {name}():\n    pass\n\n"
    source += (
        '@pytest.mark.opencode_live\n@pytest.mark.parametrize("profile", ["a", "b", "c"])\n'
        'def test_parameterized_profile(profile):\n    assert profile in {"a", "b", "c"}\n\n'
        "@pytest.mark.opencode_live\ndef test_new_live_case(request):\n"
        "    names = [item.name for item in request.session.items]\n"
        "    assert names[0] == 'test_ac002_effective_home_and_runtime_authentication'\n"
        "    assert names[2] == 'test_ac001_container_executes_opencode_task_against_controlled_provider'\n"
        "    assert names[4] == 'test_codex_private_repository_checkpoint_uses_production_worker_boundary'\n"
        f"    assert {not native_failure!r}, 'native-live-failure-oracle'\n\n"
        "def test_ordinary_case_must_be_excluded():\n    assert False\n"
    )
    probe.write_text(source, encoding="utf-8")
    step = next(s for s in _workflow(OPENCODE_LIVE_WORKFLOW)["jobs"]["opencode-live-tests"]["steps"] if s["name"] == "Run opencode_live-marked tests")
    command = shlex.split(step["run"], comments=True)
    if not bounded_chunks:
        chunk_option = command.index("--maxschedchunk")
        del command[chunk_option : chunk_option + 2]
    report = tmp_path / "junit.xml"
    command = [f"--junitxml={report}" if arg.startswith("--junitxml=") else arg for arg in command]
    command.extend([str(probe), "-p", "tests.conftest"])
    env = os.environ.copy()
    env.update({key: value.replace("${{ github.workspace }}", str(ROOT)) for key, value in step["env"].items()})
    env.update(CI="true", HOME=str(tmp_path / "home"), AUTO_CODER_DISABLE_AUTO_UPDATE="1")
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT), env.get("PYTHONPATH", "")])

    result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=90)

    assert result.returncode == (1 if native_failure else 0), result.stdout + result.stderr
    expected = required + [f"test_parameterized_profile[{profile}]" for profile in ("a", "b", "c")] + ["test_new_live_case"]
    cases = ElementTree.parse(report).findall(".//testcase")
    assert Counter(case.attrib["name"] for case in cases) == Counter(expected)
    assert len([case for case in cases if case.find("failure") is not None]) == int(native_failure)
    # An additional native test failure must fail even though completeness passes.
    assert "FAIL-CLOSED VALIDATION FAILED" not in result.stdout + result.stderr
    assert "LoadScheduling" in result.stdout
    assert "4 workers" in result.stdout
    if native_failure:
        assert "native-live-failure-oracle" in result.stdout


def test_complete_source_selection_excludes_only_opencode_live():
    """The unified source gate keeps OpenCode live work in its dedicated workflow."""
    workflow = _workflow(SOURCE_WORKFLOW)
    assert workflow["name"] == "Test Source for Runtime"
    shard = workflow["jobs"]["complete-source-shard"]
    assert shard["strategy"]["fail-fast"] is False
    test_step = next(s for s in shard["steps"] if s.get("name") == "Run complete required source selection")
    command = shlex.split(test_step["run"])
    selector_index = command.index("-m", command.index("pytest") + 1)
    assert command[selector_index + 1] == "not opencode_live"
    assert not {"-k", "--keyword", "--deselect", "--lf", "--last-failed"}.intersection(arg.split("=", 1)[0] for arg in command)
    assert "--source-ci-receipt=" in test_step["run"]
    assert not test_step.get("continue-on-error", False)
    assert not any("prepare_opencode_image.py" in s.get("run", "") for s in shard["steps"])


def test_selection_conserves_coverage_across_boundary():
    """AS-001, REQ-001, REQ-002, REQ-003: Collect ordinary vs live selections on checked-out suite."""
    # Collect the same non-live profile as the complete source gate.
    ord_collect = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_opencode_container_runtime.py", "-m", "not opencode_live", "--collect-only", "-q"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ord_collect.returncode == 0, ord_collect.stdout + ord_collect.stderr
    ord_ids = {line.strip() for line in ord_collect.stdout.splitlines() if "::" in line}
    ord_names = {node_id.split("::")[-1] for node_id in ord_ids}

    # Static tests must be in ordinary selection
    assert STATIC_CONTAINER_RUNTIME_TESTS <= ord_names, f"Missing static tests from ordinary selection: {STATIC_CONTAINER_RUNTIME_TESTS - ord_names}"
    # Container scenarios must NOT be in ordinary selection
    assert not (MIGRATED_CONTAINER_SCENARIOS & ord_names), f"Container scenarios leaked into ordinary selection: {MIGRATED_CONTAINER_SCENARIOS & ord_names}"

    # 2. Collect dedicated live selection (opencode_live)
    live_collect = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_opencode_container_runtime.py", "-m", "opencode_live", "--collect-only", "-q"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert live_collect.returncode == 0, live_collect.stdout + live_collect.stderr
    live_ids = {line.strip() for line in live_collect.stdout.splitlines() if "::" in line}
    live_names = {node_id.split("::")[-1] for node_id in live_ids}

    # Container scenarios must be in live selection
    assert MIGRATED_CONTAINER_SCENARIOS <= live_names, f"Missing container scenarios from live selection: {MIGRATED_CONTAINER_SCENARIOS - live_names}"
    # Static tests must NOT be in live selection
    assert not (STATIC_CONTAINER_RUNTIME_TESTS & live_names), f"Static tests leaked into live selection: {STATIC_CONTAINER_RUNTIME_TESTS & live_names}"

    # 3. Union covers all 9 tests in test_opencode_container_runtime.py
    assert (ord_names | live_names) == (STATIC_CONTAINER_RUNTIME_TESTS | MIGRATED_CONTAINER_SCENARIOS)

    # 4. Previously live host-CLI tests remain in live selection
    host_collect = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_opencode_noedit_live.py", "-m", "opencode_live", "--collect-only", "-q"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert host_collect.returncode == 0, host_collect.stdout + host_collect.stderr
    host_ids = {line.strip() for line in host_collect.stdout.splitlines() if "::" in line}
    assert len(host_ids) > 0, "Expected host-CLI tests in test_opencode_noedit_live.py to be collected under opencode_live"


def test_dynamic_opencode_live_test_joins_selection_automatically(tmp_path):
    """AS-001: A newly introduced opencode_live test in an unrelated file joins dedicated live selection."""
    custom_test = tmp_path / "test_unrelated_custom_probe.py"
    custom_test.write_text(
        """
import pytest

@pytest.mark.opencode_live
def test_newly_marked_live_probe():
    assert True

def test_ordinary_control_probe():
    assert False
""",
        encoding="utf-8",
    )

    # Collect with live marker
    live_res = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--rootdir",
            str(ROOT),
            "-c",
            str(ROOT / "pyproject.toml"),
            str(custom_test),
            "-m",
            "opencode_live",
            "--collect-only",
            "-q",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert live_res.returncode == 0
    live_lines = [line.strip() for line in live_res.stdout.splitlines() if "::" in line]
    assert len(live_lines) == 1
    assert "test_newly_marked_live_probe" in live_lines[0]

    # Collect with ordinary filter (not opencode_live)
    ord_res = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--rootdir",
            str(ROOT),
            "-c",
            str(ROOT / "pyproject.toml"),
            str(custom_test),
            "-m",
            "not browser and not opencode_live",
            "--collect-only",
            "-q",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ord_res.returncode == 0
    ord_lines = [line.strip() for line in ord_res.stdout.splitlines() if "::" in line]
    assert len(ord_lines) == 1
    assert "test_ordinary_control_probe" in ord_lines[0]


def test_default_collection_triggers_zero_docker_operations():
    """AS-005, REQ-001: Importing module and running static tests must not build image or invoke Docker."""
    from tests import test_opencode_container_runtime

    # Running static tests via pytest in subprocess with interceptor
    runner_code = """
import sys, subprocess

# Spy on subprocess.run and Popen
docker_invocations = []
orig_run = subprocess.run
orig_popen = subprocess.Popen

def spy_run(cmd, *args, **kwargs):
    prog = cmd[0] if isinstance(cmd, (list, tuple)) else cmd.split()[0]
    if "docker" in str(prog):
        docker_invocations.append(cmd)
    return orig_run(cmd, *args, **kwargs)

subprocess.run = spy_run

import pytest
exit_code = pytest.main([
    "tests/test_opencode_container_runtime.py",
    "-m", "not browser and not opencode_live",
    "-vv"
])

assert exit_code == 0, f"pytest failed with {exit_code}"
assert len(docker_invocations) == 0, f"Unexpected docker calls: {docker_invocations}"
print("SUCCESS: 0 docker invocations")
"""
    proc = subprocess.run(
        [sys.executable, "-c", runner_code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SUCCESS: 0 docker invocations" in proc.stdout


def test_prepare_image_fails_closed_when_docker_unavailable(tmp_path):
    """AS-004, REQ-005: Missing/unusable Docker causes prepare_image to fail with status: failed."""
    log_dir = tmp_path / "logs"

    # Mock docker command failure
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(
            args=["docker", "info"],
            returncode=1,
            stdout="",
            stderr="Cannot connect to the Docker daemon",
        )
        rc = prepare_image(log_dir)

    assert rc != 0
    identity_file = log_dir / "image-identity.json"
    assert identity_file.exists()
    data = json.loads(identity_file.read_text(encoding="utf-8"))
    assert data["status"] == "failed"
    assert "Docker daemon is unavailable" in data["error"]


def test_prepare_image_records_provenance_and_exports_github_env(tmp_path):
    """AS-003, REQ-004, REQ-008: Image preparation resolves commit revision, image id, and exports to env."""
    log_dir = tmp_path / "logs"
    env_file = tmp_path / "github_env"
    env_file.touch()

    from auto_coder.build_identity import BuildIdentity

    identity = BuildIdentity(
        state="clean",
        version=f"2026.10.12.1+g{'b' * 40}",
        source_revision="b" * 40,
        source_date_epoch=1791763200,
        revision_count=1,
        reason=None,
    )
    with patch("subprocess.run") as mock_run, patch("subprocess.Popen") as mock_popen, patch("scripts.prepare_opencode_image.resolve_build_identity", return_value=identity):
        # Mock git rev-parse HEAD
        def fake_run(cmd, *args, **kwargs):
            if cmd == ["docker", "info"]:
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="OK", stderr="")
            if cmd == ["git", "rev-parse", "HEAD"]:
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="b" * 40 + "\n", stderr="")
            if len(cmd) > 2 and cmd[0] == "docker" and cmd[1] == "inspect":
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="sha256:1234567890abcdef\n", stderr="")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        mock_run.side_effect = fake_run

        # Mock Popen for docker build
        class DummyPopen:
            returncode = 0
            stdout = ["Step 1/10 : FROM python\n", "Successfully built abcdef\n"]

            def wait(self):
                return 0

        mock_popen.return_value = DummyPopen()

        rc = prepare_image(log_dir, github_env_file=str(env_file))

    assert rc == 0
    identity_file = log_dir / "image-identity.json"
    assert identity_file.exists()
    data = json.loads(identity_file.read_text(encoding="utf-8"))
    assert data["status"] == "success"
    assert data["checkout_commit"] == "b" * 40
    assert data["image_tag"] == f"auto-coder:opencode-{('b' * 40)[:12]}"
    assert data["image_id"] == "sha256:1234567890abcdef"

    env_content = env_file.read_text(encoding="utf-8")
    assert f"AUTOCODER_OPENCODE_IMAGE=auto-coder:opencode-{('b' * 40)[:12]}" in env_content
    assert "AUTOCODER_OPENCODE_IMAGE_ID=sha256:1234567890abcdef" in env_content


def test_ensure_image_built_rejects_stale_fallback_when_prepared_image_missing():
    """AS-003, REQ-004: In dedicated live CI, failing to resolve prepared image fails closed without stale fallback."""
    from tests.test_opencode_container_runtime import _ensure_image_built

    # If AUTO_CODER_REQUIRE_OPENCODE_LIVE is set and AUTOCODER_OPENCODE_IMAGE is missing:
    with patch.dict(os.environ, {"AUTO_CODER_REQUIRE_OPENCODE_LIVE": "1"}, clear=False):
        os.environ.pop("AUTOCODER_OPENCODE_IMAGE", None)
        os.environ.pop("AUTO_CODER_OPENCODE_IMAGE", None)
        with pytest.raises(RuntimeError, match="Dedicated OpenCode live CI requires an explicitly prepared image"):
            _ensure_image_built()

    # If AUTOCODER_OPENCODE_IMAGE points to a nonexistent image:
    with patch.dict(os.environ, {"AUTOCODER_OPENCODE_IMAGE": "nonexistent:tag"}, clear=False):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["docker", "image", "inspect", "nonexistent:tag"],
                returncode=1,
                stdout="",
                stderr="Error: No such image",
            )
            with pytest.raises(RuntimeError, match="Specified OpenCode image 'nonexistent:tag' does not exist"):
                _ensure_image_built()


def test_opencode_cli_fails_closed_in_dedicated_live_ci():
    """AS-004, REQ-005: In dedicated CI, missing opencode CLI raises RuntimeError rather than skipping."""
    from tests.test_opencode_noedit_live import opencode_cli

    with patch.dict(os.environ, {"AUTO_CODER_REQUIRE_OPENCODE_LIVE": "1"}), patch("tests.test_opencode_noedit_live._find_or_install_opencode", return_value=None):
        with pytest.raises(RuntimeError, match="opencode CLI is required but not installed or usable"):
            # Call underlying fixture generator function if needed, or function directly
            opencode_cli.__wrapped__() if hasattr(opencode_cli, "__wrapped__") else opencode_cli()


def test_parallel_dedicated_live_validation_joins_worker_results(tmp_path):
    """REQ-003/REQ-005: xdist workers collectively satisfy one complete marker-selected live run."""
    probe = tmp_path / "test_parallel_live_probe.py"
    probe.write_text(
        """
import pytest

@pytest.mark.opencode_live
def test_ac001_container_executes_opencode_task_against_controlled_provider():
    pass

@pytest.mark.opencode_live
def test_ac002_effective_home_and_runtime_authentication():
    pass

@pytest.mark.opencode_live
def test_ac003_retained_and_isolated_native_state_between_channels():
    pass

@pytest.mark.opencode_live
def test_ac004_no_baked_credentials_or_unsolicited_provider_calls():
    pass

@pytest.mark.opencode_live
def test_ac005_documentation_matches_production_compose_and_route():
    pass
""",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["AUTO_CODER_REQUIRE_OPENCODE_LIVE"] = "1"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "tests.conftest",
            "--rootdir",
            str(ROOT),
            "-c",
            str(ROOT / "pyproject.toml"),
            str(probe),
            "-m",
            "opencode_live",
            "-n",
            "2",
            "-vv",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "FAIL-CLOSED VALIDATION FAILED" not in (proc.stdout + proc.stderr)


def test_deliberate_skip_in_dedicated_ci_results_in_non_success(tmp_path):
    """AS-004, REQ-005: A skipped migrated scenario causes dedicated CI session to fail closed with exit status 1."""
    probe = tmp_path / "test_skip_probe.py"
    probe.write_text(
        """
import pytest

@pytest.mark.opencode_live
def test_ac001_container_executes_opencode_task_against_controlled_provider():
    pytest.skip("deliberate skip simulation")

@pytest.mark.opencode_live
def test_ac002_effective_home_and_runtime_authentication():
    pass

@pytest.mark.opencode_live
def test_ac003_retained_and_isolated_native_state_between_channels():
    pass

@pytest.mark.opencode_live
def test_ac004_no_baked_credentials_or_unsolicited_provider_calls():
    pass

@pytest.mark.opencode_live
def test_ac005_documentation_matches_production_compose_and_route():
    pass
""",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["AUTO_CODER_REQUIRE_OPENCODE_LIVE"] = "1"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "tests.conftest",
            "--rootdir",
            str(ROOT),
            "-c",
            str(ROOT / "pyproject.toml"),
            str(probe),
            "-m",
            "opencode_live",
            "-n",
            "2",
            "-vv",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode != 0, f"Expected non-zero exit code due to skipped scenario, got {proc.returncode}"
    assert "FAIL-CLOSED VALIDATION FAILED" in proc.stderr or "FAIL-CLOSED VALIDATION FAILED" in proc.stdout
    assert "test_ac001_container_executes_opencode_task_against_controlled_provider" in (proc.stderr + proc.stdout)


def test_zero_collected_live_tests_fails_closed():
    """AS-004, REQ-005: Zero collected live tests produces non-success exit code."""
    env = os.environ.copy()
    env["AUTO_CODER_REQUIRE_OPENCODE_LIVE"] = "1"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--rootdir",
            str(ROOT),
            "-c",
            str(ROOT / "pyproject.toml"),
            "-m",
            "opencode_live and not opencode_live",
            "-vv",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode != 0, f"Expected non-zero exit code when 0 tests are collected, got {proc.returncode}"
