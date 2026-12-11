"""Real native setup, workspace fencing and review evidence regressions."""

from __future__ import annotations

import json
import signal
import sys
from dataclasses import replace
from unittest.mock import patch

import pytest

from auto_coder.adversarial_validator import DynamicCheckWorkspaceError, run_exact_head_dynamic_check
from auto_coder.editable_review import ReviewChangesProduced, bind_editable_review, capture_review_workspace
from auto_coder.git_utils import git_commit_with_retry
from auto_coder.invocation_admission import bind_pr_review_designation
from auto_coder.native_test_preparation import NativeTestPreparationSession
from auto_coder.ordinary_closure_evidence import deserialize_ordinary_result, serialize_ordinary_result
from auto_coder.utils import CommandExecutor
from tests.test_validation_runners import _canonical, _config, _git, _profile, _review
from tests.test_validation_runners import repository as native_repository  # noqa: F401
from tests.test_verification_outcomes import _answer
from tests.test_verification_outcomes import _review as _outcome_review

pytestmark = pytest.mark.usefixtures("_use_real_commands")
NESTED_TARGET = "scripts/tests/nested/prepared.spec.ts"
TOOL = ".agent-tmp/native-tool"
EVENTS = ".agent-tmp/preparation-events.jsonl"


@pytest.fixture
def prepared_repository(native_repository):
    root, _ = native_repository
    (root / NESTED_TARGET).parent.mkdir()
    (root / NESTED_TARGET).write_text("export const prepared = true;\n")
    script = r"""import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

root = Path.cwd()
assert os.environ.get("INSIDE_TARGET_EXECUTION") == "true"
stage = "prepare" if sys.argv[1:] == ["prepare"] else "readiness" if sys.argv[1:] == ["--version"] else "test"
(root / ".agent-tmp").mkdir(exist_ok=True)
entry = {"stage": stage, "cwd": str(root), "head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(), "arguments": sys.argv[1:]}
with (root / ".agent-tmp/preparation-events.jsonl").open("a") as stream:
    stream.write(json.dumps(entry) + "\n")
if stage == "prepare":
    tool = root / ".agent-tmp/native-tool"
    tool.write_text(Path(__file__).read_text())
    tool.chmod(0o755)
if stage == os.environ.get("NATIVE_PREPARATION_STAGE"):
    behavior = os.environ.get("NATIVE_PREPARATION_BEHAVIOR", "")
    if behavior.startswith("exit-"):
        sys.exit(int(behavior.split("-", 1)[1]))
    if behavior == "timeout":
        time.sleep(30)
    if behavior == "signal":
        os.kill(os.getpid(), signal.SIGTERM)
    if behavior in {"source", "source-nonzero", "source-signal"}:
        (root / "source.py").write_text("value = 999\n")
    if behavior == "source-signal":
        os.kill(os.getpid(), signal.SIGTERM)
    if behavior in {"alias", "alias-nonzero"}:
        alias = root / ".agent-tmp/selected"
        alias.unlink()
        alias.symlink_to(root / "scripts/tests", target_is_directory=True)
    if behavior == "index":
        subprocess.run(["git", "update-index", "--force-remove", "source.py"], check=True)
    if behavior == "head":
        subprocess.run(["git", "checkout", "--detach", "HEAD^"], check=True)
    if behavior == "target":
        target = root / "scripts/tests/nested/prepared.spec.ts"
        target.unlink()
        target.symlink_to(root / "scripts/tests/zero.spec.ts")
    if behavior in {"source-nonzero", "index", "alias-nonzero"}:
        sys.exit(3)
if stage == "readiness":
    if os.environ.get("NATIVE_FAIL_SECOND_CHECK"):
        records = [json.loads(line) for line in (root / ".agent-tmp/preparation-events.jsonl").read_text().splitlines()]
        if sum(record["stage"] == "readiness" for record in records) > 1:
            sys.exit(4)
    print("prepared-native-tool 1.0")
elif stage == "test":
    assert sys.argv[1] == "--isolated"
    os.chdir(root / "scripts/tests")
    os.execv(sys.executable, [sys.executable, str(root / "scripts/tests/runner.py"), *sys.argv[2:]])
"""
    (root / "scripts/native-preparation.py").write_text(f"#!{sys.executable}\n" + script)
    _git(root, "add", "scripts/native-preparation.py", NESTED_TARGET)
    assert git_commit_with_retry("Add committed native preparation fixture", cwd=str(root), allow_repair=False).success
    return root, _git(root, "rev-parse", "HEAD")


def _preparing_profile(**changes):
    return _profile(
        **{
            "argv": (TOOL, "--isolated"),
            "prepare_argv": (sys.executable, "scripts/native-preparation.py", "prepare"),
            "readiness_argv": (TOOL, "--version"),
            **changes,
        }
    )


def _events(root):
    path = root / EVENTS
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _assert_no_test(root, receipt):
    assert receipt.started is False and receipt.completed is False and receipt.returncode is None
    assert receipt.execution_outcome == "not_started"
    assert not (root / ".agent-tmp/executions.jsonl").exists()
    assert all(event["stage"] != "test" for event in _events(root))


def _stage(receipt, name):
    return next(stage for stage in receipt.preparation.observations if stage.stage == name)


@pytest.mark.parametrize("target,translated", [(NESTED_TARGET, "nested/prepared.spec.ts"), ("all", None)])
def test_preparation_creates_missing_tool_and_runs_exact_native_selection(prepared_repository, target, translated):
    root, head = prepared_repository
    profile = _preparing_profile()
    assert not (root / TOOL).exists()
    with bind_editable_review(capture_review_workspace(str(root), head)):
        result, prompt, manager = _review(root, head, _config(profile), target=target, ci_status=_canonical(head, target))
    assert result.result == "PASS" and manager.continue_session.call_count == 1
    receipt = result.verification_execution
    assert receipt.started is True and receipt.completed is True and receipt.returncode == 0
    assert receipt.preparation.status == "ready" and receipt.preparation.reused is False
    assert receipt.preparation.requested_target == target and receipt.preparation.translated_target == translated
    assert receipt.preparation.expected_sha == head and receipt.preparation.workspace_root == str(root)
    assert all(len(value) == 64 for value in (receipt.preparation.profile_digest, receipt.preparation.configuration_digest, receipt.preparation.request_digest, receipt.preparation.source_digest))
    for stage_name in ("prepare", "readiness"):
        stage = _stage(receipt, stage_name)
        assert stage.started is True and stage.completed is True and stage.returncode == 0 and stage.outcome == "completed"
        assert stage.head_before == stage.head_after == head and stage.fences_intact is True
    records = _events(root)
    expected_arguments = ["--isolated"] + ([] if translated is None else [translated])
    assert [(record["stage"], record["arguments"]) for record in records] == [("prepare", ["prepare"]), ("readiness", ["--version"]), ("test", expected_arguments)]
    assert all(record["cwd"] == str(root) and record["head"] == head for record in records)
    assert '"prepare_argv"' in prompt and '"readiness_argv"' in prompt
    test_record = json.loads((root / ".agent-tmp/executions.jsonl").read_text())
    assert test_record == {"arguments": [] if translated is None else [translated], "cwd": str(root / "scripts/tests"), "head": head}


@pytest.mark.parametrize("initial_target", ["run tests", "scripts/tests/zero.spec.ts"])
def test_corrected_selection_runs_setup_once_and_fresh_readiness(prepared_repository, initial_target):
    root, head = prepared_repository
    with bind_editable_review(capture_review_workspace(str(root), head)):
        result, _, manager = _review(root, head, _config(_preparing_profile()), target=initial_target, corrected_target=NESTED_TARGET)
    assert result.result == "PASS" and manager.continue_session.call_count == 2
    stages = [entry["stage"] for entry in _events(root)]
    assert stages.count("prepare") == 1
    expected_checks = 2 if initial_target.endswith("zero.spec.ts") else 1
    assert stages.count("readiness") == stages.count("test") == expected_checks
    assert result.verification_execution.preparation.reused is (expected_checks == 2)
    assert result.verification_execution.requested_target == NESTED_TARGET
    assert _events(root)[-1]["arguments"] == ["--isolated", "nested/prepared.spec.ts"]


def test_setup_authority_does_not_cross_separate_checkout(prepared_repository, tmp_path):
    root, head = prepared_repository
    other = tmp_path / "second-checkout"
    _git(root.parent, "clone", "-q", str(root), str(other))
    session = NativeTestPreparationSession()
    receipts = []
    for checkout in (root, other):
        with bind_editable_review(capture_review_workspace(str(checkout), head)):
            receipts.append(run_exact_head_dynamic_check(_config(_preparing_profile()), NESTED_TARGET, head, str(checkout), preparation_session=session))
        assert [event["stage"] for event in _events(checkout)] == ["prepare", "readiness", "test"]
    assert all(receipt.success and receipt.preparation.reused is False for receipt in receipts)
    assert receipts[0].preparation.profile_digest == receipts[1].preparation.profile_digest
    assert receipts[0].preparation.request_digest != receipts[1].preparation.request_digest


@pytest.mark.parametrize("refusal", ["unbound", "wrong_binding", "partial", "ambiguous", "escaping"])
def test_rejected_admission_never_starts_preparation(prepared_repository, tmp_path, refusal):
    root, head = prepared_repository
    profile = _preparing_profile()
    config = _config(profile)
    target = NESTED_TARGET
    snapshot = capture_review_workspace(str(root), head)
    if refusal == "partial":
        config = _config(replace(profile, readiness_argv=None))
    elif refusal == "ambiguous":
        config = _config(profile, replace(profile, name="overlap", aggregate=False))
    elif refusal == "escaping":
        outside = tmp_path / "outside.spec.ts"
        outside.write_text("outside\n")
        (root / "scripts/tests/escape.spec.ts").symlink_to(outside)
        target = "scripts/tests/escape.spec.ts"
    elif refusal == "wrong_binding":
        other = tmp_path / "wrong-checkout"
        _git(root.parent, "clone", "-q", str(root), str(other))
        snapshot = capture_review_workspace(str(other), head)
    if refusal == "unbound":
        execution = run_exact_head_dynamic_check(config, target, head, str(root))
    else:
        with bind_editable_review(snapshot):
            execution = run_exact_head_dynamic_check(config, target, head, str(root))
    _assert_no_test(root, execution)
    assert _events(root) == []
    if refusal in {"ambiguous", "escaping"}:
        assert execution.target_selection_error and execution.preparation is None
    elif refusal == "partial":
        assert execution.preparation.status == "configuration_error"
    else:
        assert execution.preparation.status == "source_rejected" and execution.preparation.stage == "binding"


@pytest.mark.parametrize("missing", ["runtime", "prepare", "readiness", "runner"])
def test_missing_executable_is_confirmed_unavailability_without_test(prepared_repository, missing):
    root, head = prepared_repository
    changes = {
        "runtime": {"required_commands": ("native-fixture-missing-runtime",)},
        "prepare": {"prepare_argv": ("native-fixture-missing-prepare",)},
        "readiness": {"readiness_argv": ("native-fixture-missing-check",)},
        "runner": {"argv": ("native-fixture-missing-runner",)},
    }[missing]
    with bind_editable_review(capture_review_workspace(str(root), head)):
        result, _, manager = _review(root, head, _config(_preparing_profile(**changes)), target=NESTED_TARGET)
    receipt = result.verification_execution
    _assert_no_test(root, receipt)
    assert result.result != "PASS" and result.diagnostic_category == "dynamic_check_preparation_unavailable"
    assert receipt.preparation.status == "unavailable"
    assert receipt.preparation.stage == {"runtime": "prerequisites", "prepare": "prerequisites", "readiness": "readiness", "runner": "runner"}[missing]
    assert receipt.preparation.observations[-1].fences_intact is True
    assert not result.findings and not result.test_oracle_gaps and not result.thread_dispositions and result.closure_assessment is None
    assert manager.continue_session.call_count == 0


@pytest.mark.parametrize("stage,exit_code", [("prepare", 2), ("readiness", 3), ("prepare", 127), ("readiness", 130)])
def test_observed_ordinary_nonzero_setup_or_check_is_not_a_test(prepared_repository, monkeypatch, stage, exit_code):
    root, head = prepared_repository
    monkeypatch.setenv("NATIVE_PREPARATION_STAGE", stage)
    monkeypatch.setenv("NATIVE_PREPARATION_BEHAVIOR", f"exit-{exit_code}")
    with bind_editable_review(capture_review_workspace(str(root), head)):
        result, _, manager = _review(root, head, _config(_preparing_profile()), target=NESTED_TARGET)
    receipt = result.verification_execution
    _assert_no_test(root, receipt)
    observed = _stage(receipt, stage)
    assert observed.started is True and observed.completed is True and observed.returncode == exit_code
    assert observed.outcome == "completed" and observed.fences_intact is True
    assert receipt.preparation.status == "unavailable" and receipt.preparation.stage == stage
    assert result.diagnostic_category == "dynamic_check_preparation_unavailable" and not result.allows_auto_merge
    assert manager.continue_session.call_count == 0 and not result.findings
    restored = deserialize_ordinary_result(serialize_ordinary_result(result))
    assert restored.verification_execution == receipt


def test_missing_process_observation_is_ambiguous_even_after_real_zero_exit(prepared_repository):
    root, head = prepared_repository
    profile = _preparing_profile()
    original = CommandExecutor.run_command

    def lose_observation(command, *args, **kwargs):
        returned = original(command, *args, **kwargs)
        return replace(returned, process_observation=None) if tuple(command) == profile.prepare_argv else returned

    with bind_editable_review(capture_review_workspace(str(root), head)), patch.object(CommandExecutor, "run_command", side_effect=lose_observation):
        result, _, manager = _review(root, head, _config(profile), target=NESTED_TARGET)
    receipt = result.verification_execution
    _assert_no_test(root, receipt)
    observed = _stage(receipt, "prepare")
    assert observed.started is None and observed.completed is None and observed.returncode is None
    assert observed.outcome == "unknown" and observed.fences_intact is True
    assert receipt.preparation.status == "unknown" and result.diagnostic_category == "dynamic_check_preparation_incomplete"
    assert manager.continue_session.call_count == 0
    assert [entry["stage"] for entry in _events(root)] == ["prepare"]


@pytest.mark.parametrize("behavior,status", [("timeout", "timed_out"), ("signal", "interrupted")])
def test_actual_timeout_and_signal_remain_distinct_from_unavailability(prepared_repository, monkeypatch, behavior, status):
    root, head = prepared_repository
    monkeypatch.setenv("NATIVE_PREPARATION_STAGE", "readiness")
    monkeypatch.setenv("NATIVE_PREPARATION_BEHAVIOR", behavior)
    with bind_editable_review(capture_review_workspace(str(root), head)):
        result, _, manager = _review(root, head, _config(_preparing_profile(timeout_seconds=1)), target=NESTED_TARGET)
    receipt = result.verification_execution
    _assert_no_test(root, receipt)
    observed = _stage(receipt, "readiness")
    assert observed.started is True and observed.completed is True and observed.fences_intact is True
    assert observed.returncode is not None and observed.returncode < 0
    if behavior == "signal":
        assert observed.returncode == -signal.SIGTERM
    assert observed.outcome == status and receipt.preparation.status == status
    assert result.diagnostic_category == f"dynamic_check_preparation_{status}" and manager.continue_session.call_count == 0


@pytest.mark.parametrize("stage,behavior", [("prepare", "source"), ("readiness", "source-nonzero"), ("prepare", "index"), ("readiness", "head"), ("prepare", "target")])
def test_post_operation_fences_reject_source_index_head_and_target_changes(prepared_repository, monkeypatch, stage, behavior):
    root, head = prepared_repository
    monkeypatch.setenv("NATIVE_PREPARATION_STAGE", stage)
    monkeypatch.setenv("NATIVE_PREPARATION_BEHAVIOR", behavior)
    with bind_editable_review(capture_review_workspace(str(root), head)), pytest.raises((ReviewChangesProduced, DynamicCheckWorkspaceError)) as raised:
        run_exact_head_dynamic_check(_config(_preparing_profile()), NESTED_TARGET, head, str(root))
    execution = raised.value.dynamic_check_execution
    _assert_no_test(root, execution)
    assert execution.preparation.status == "source_rejected" and execution.preparation.stage == stage
    observed = _stage(execution, stage)
    assert observed.started is True and observed.completed is True and observed.outcome == "completed"
    assert observed.returncode == (3 if behavior in {"source-nonzero", "index"} else 0)
    assert observed.fences_intact is False


def test_failed_check_after_zero_selection_retains_prior_actual_test_receipt(prepared_repository, monkeypatch):
    root, head = prepared_repository
    monkeypatch.setenv("NATIVE_FAIL_SECOND_CHECK", "1")
    with bind_editable_review(capture_review_workspace(str(root), head)):
        result, _, manager = _review(root, head, _config(_preparing_profile()), target="scripts/tests/zero.spec.ts", corrected_target=NESTED_TARGET)
    receipt = result.verification_execution
    assert result.diagnostic_category == "dynamic_check_preparation_unavailable" and not result.allows_auto_merge
    assert receipt.started is True and receipt.completed is True and receipt.returncode == 1
    assert receipt.requested_target == "scripts/tests/zero.spec.ts"
    assert receipt.preparation.requested_target == NESTED_TARGET and receipt.preparation.translated_target == "nested/prepared.spec.ts"
    assert receipt.preparation.status == "unavailable" and receipt.preparation.stage == "readiness" and receipt.preparation.reused is True
    assert _stage(receipt, "readiness").returncode == 4
    assert [entry["stage"] for entry in _events(root)] == ["prepare", "readiness", "test", "readiness"]
    assert manager.continue_session.call_count == 1
    assert deserialize_ordinary_result(serialize_ordinary_result(result)).verification_execution == receipt


def test_completed_failing_test_survives_malformed_adjudication_after_setup(prepared_repository, monkeypatch):
    root, _ = prepared_repository
    monkeypatch.setenv("RUNNER_FIXTURE_BEHAVIOR", "failed")
    result, manager, runner, _ = _outcome_review(prepared_repository, _answer(NESTED_TARGET), ["not valid JSON"], config=_config(_preparing_profile()))
    receipt = result.verification_execution
    assert receipt.preparation.status == "ready" and receipt.preparation.stage == "ready"
    assert receipt.requested_target == NESTED_TARGET and receipt.started is True and receipt.completed is True
    assert receipt.returncode == 1 and receipt.execution_outcome == "completed"
    assert receipt.verification_phase == "adjudication" and receipt.adjudication_status == "failed"
    assert result.diagnostic_category == "dynamic_check_adjudication_failed" and not result.allows_auto_merge
    assert manager.continue_session.call_count == 1 and runner.call_count == 1
    assert [entry["stage"] for entry in _events(root)] == ["prepare", "readiness", "test"]
    assert deserialize_ordinary_result(serialize_ordinary_result(result)).verification_execution == receipt


@pytest.mark.parametrize("boundary,exit_code", [("prepare", 0), ("readiness", 3), ("launch", 0)])
def test_profile_change_after_operation_or_at_launch_refuses_stale_setup(prepared_repository, monkeypatch, boundary, exit_code):
    root, head = prepared_repository
    profile = _preparing_profile()
    config = _config(profile)
    if exit_code:
        monkeypatch.setenv("NATIVE_PREPARATION_STAGE", boundary)
        monkeypatch.setenv("NATIVE_PREPARATION_BEHAVIOR", f"exit-{exit_code}")
    original = CommandExecutor.run_command

    def change_profile(command, *args, **kwargs):
        returned = original(command, *args, **kwargs)
        selected = profile.prepare_argv if boundary == "prepare" else profile.readiness_argv
        at_operation = boundary != "launch" and tuple(command) == selected
        at_launch = boundary == "launch" and command == ["git", "rev-parse", "HEAD"] and "timeout" not in kwargs
        if at_operation or at_launch:
            config.VALIDATION_RUNNER_PROFILES = (replace(profile, timeout_seconds=profile.timeout_seconds + 1),)
        return returned

    with bind_editable_review(capture_review_workspace(str(root), head)), patch.object(CommandExecutor, "run_command", side_effect=change_profile):
        execution = run_exact_head_dynamic_check(config, NESTED_TARGET, head, str(root))
    _assert_no_test(root, execution)
    assert execution.preparation.status == "configuration_error" and execution.preparation.stage == "configuration"
    assert len(execution.preparation.request_digest) == 64
    if boundary != "launch":
        observation = _stage(execution, boundary)
        assert observation.completed is True and observation.returncode == exit_code and observation.fences_intact is True
    else:
        assert [entry["stage"] for entry in _events(root)] == ["prepare", "readiness"]


@pytest.mark.parametrize("behavior", ["alias", "alias-nonzero"])
def test_ignored_directory_alias_is_reresolved_even_after_failed_check(prepared_repository, monkeypatch, behavior):
    root, head = prepared_repository
    alias = root / ".agent-tmp/selected"
    alias.parent.mkdir()
    alias.symlink_to(root / "scripts/tests/nested", target_is_directory=True)
    monkeypatch.setenv("NATIVE_PREPARATION_STAGE", "readiness")
    monkeypatch.setenv("NATIVE_PREPARATION_BEHAVIOR", behavior)
    with bind_editable_review(capture_review_workspace(str(root), head)):
        execution = run_exact_head_dynamic_check(_config(_preparing_profile()), ".agent-tmp/selected", head, str(root))
    _assert_no_test(root, execution)
    assert execution.preparation.requested_target == ".agent-tmp/selected" and execution.preparation.translated_target == "nested"
    assert execution.preparation.status == "target_rejected" and execution.preparation.stage == "target"
    readiness = _stage(execution, "readiness")
    assert readiness.fences_intact is True and readiness.completed is True
    assert readiness.returncode == (3 if behavior == "alias-nonzero" else 0)
    assert [entry["stage"] for entry in _events(root)] == ["prepare", "readiness"]


def test_selected_test_source_mutation_is_fenced_before_interruption_escape(prepared_repository, monkeypatch):
    root, head = prepared_repository
    monkeypatch.setenv("NATIVE_PREPARATION_STAGE", "test")
    monkeypatch.setenv("NATIVE_PREPARATION_BEHAVIOR", "source-signal")
    with bind_editable_review(capture_review_workspace(str(root), head)), bind_pr_review_designation(), pytest.raises(ReviewChangesProduced) as raised:
        run_exact_head_dynamic_check(_config(_preparing_profile()), NESTED_TARGET, head, str(root))
    execution = raised.value.dynamic_check_execution
    assert execution.preparation.status == "ready"
    assert execution.started is True and execution.completed is True and execution.returncode == -signal.SIGTERM
    assert execution.execution_outcome == "interrupted"
    assert execution.error_stage == "source_after" and execution.verification_error
    assert execution.executed_sha == execution.final_sha == head
    assert [entry["stage"] for entry in _events(root)] == ["prepare", "readiness", "test"]
