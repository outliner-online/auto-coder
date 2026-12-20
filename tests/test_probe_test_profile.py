"""The real cgroup profile is isolated to the assigned source shards."""

import os
import subprocess
from pathlib import Path

import yaml
from scripts.probe_test_profile import required_profile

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
