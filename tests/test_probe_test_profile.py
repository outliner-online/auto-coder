"""The real cgroup profile is isolated to the assigned source shards."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from auto_coder.ci_probe_profile import required_profile
from auto_coder.source_ci_contract import validate_runtime
from auto_coder.source_ci_evidence import SourceEvidenceError

ROOT = Path(__file__).resolve().parents[1]


def test_only_the_relevant_source_shard_gets_a_delegated_runner():
    plain = "tests/test_other.py::test_case"
    inputs = "tests/test_probe_input_runtime.py::test_case"
    owner = "tests/test_probe_process_owner.py::test_case"
    assert required_profile([plain]) == "none"
    assert required_profile([plain, inputs]) == "inputs"
    assert required_profile([inputs, plain, owner]) == "owned"
    assert required_profile(["tests/test_probe_resource_limits.py::test_case"]) == "owned"
    assert required_profile(["tests/test_probe_admission_integration.py::test_case"]) == "owned"
    assert required_profile(["tests/test_probe_recovery_integration.py::test_case"]) == "owned"
    assert required_profile(["tests/test_probe_recovery_integration.py::test_six_actual_submissions_separate_verification_loss_and_launch_failure"]) == "owned"
    assert required_profile(["tests/test_probe_admission_metrics.py::test_case", "tests/test_dashboard_probe_admission.py::test_case"]) == "none"
    assert required_profile(["tests/test_verification_probes.py::test_case"]) == "owned"
    audit = "tests/test_pr_adversarial_validation_evidence.py::test_completed_verification_failed_adjudication_reaches_audit_report_and_dashboard"
    assert required_profile([audit + "[transport-probe]"]) == "owned"
    assert required_profile([audit + "[probe]"]) == "owned"
    assert required_profile([audit + "[transport-test]"]) == "none"
    workflow = yaml.safe_load((ROOT / ".github/workflows/test-source-for-runtime.yml").read_text())
    steps = {step.get("name"): step for step in workflow["jobs"]["complete-source-shard"]["steps"]}
    selection = steps["Provision rootless probe input tests"]["run"]
    assert "required_profile(plan.shards[" in selection
    assert 'echo "AUTO_CODER_CI_PROBE_PROFILE=$required" >> "$GITHUB_ENV"' in selection
    assert 'echo "AUTO_CODER_CI_PROBE_OWNERSHIP=1" >> "$GITHUB_ENV"' in selection
    runner = steps["Run complete required source selection"]
    assert runner["shell"] == "bash scripts/run_probe_profile.sh {0}"
    assert runner["run"].startswith("uv run python -m pytest")


def test_script_keeps_ordinary_tests_in_their_original_leaf(tmp_path):
    command = tmp_path / "original command.sh"
    command.write_text('cat /proc/self/cgroup\nprintf "%s" "$TEST_VALUE"\nexit 3\n')
    env = {"TEST_VALUE": "space\nmultiline", "PATH": os.environ["PATH"]}
    result = subprocess.run(["bash", "scripts/run_probe_profile.sh", str(command)], cwd=ROOT, text=True, capture_output=True, env=env)
    assert result.returncode == 3
    assert result.stdout == Path("/proc/self/cgroup").read_text() + env["TEST_VALUE"]
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("profile", "node"),
    [
        ("none", "tests/test_other.py::test_case"),
        ("inputs", "tests/test_probe_input_runtime.py::test_case"),
        ("owned", "tests/test_probe_process_owner.py::test_case"),
    ],
)
def test_qualification_requires_the_provisioned_tools_for_the_assignment(monkeypatch, profile, node):
    from tests.test_source_ci_recovery import _runtime

    checkout = "a" * 40
    monkeypatch.setenv("GITHUB_SHA", checkout)
    monkeypatch.setenv("RUNNER_NAME", "runner")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    observation = _runtime()
    material = observation["material"]
    material["probe_profile"] = profile
    material["probe_ownership"] = "1" if profile == "owned" else "0"
    required = {
        "none": {},
        "inputs": {"bubblewrap": "bubblewrap 0.8.0"},
        "owned": {"bubblewrap": "bubblewrap 0.8.0", "systemd": "systemd 255"},
    }[profile]
    material.update(required)
    assert validate_runtime(observation, checkout, [node]) == material
    for field in (*required, "probe_profile", "probe_ownership"):
        incomplete = material.copy()
        incomplete.pop(field)
        with pytest.raises(SourceEvidenceError):
            validate_runtime(dict(observation, material=incomplete), checkout, [node])
    material.update(probe_profile="none" if profile != "none" else "inputs")
    with pytest.raises(SourceEvidenceError, match="provisioning"):
        validate_runtime(observation, checkout, [node])
