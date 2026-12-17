"""Native runner selection and real current-head execution regressions."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import tomli_w

from auto_coder import llm_backend_config, utils
from auto_coder.adversarial_validator import (
    AdversarialValidationContext,
    DynamicCheckWorkspaceError,
    IssueRequirement,
    ReviewCheckInterrupted,
    run_adversarial_validation,
    run_exact_head_dynamic_check,
)
from auto_coder.automation_config import AutomationConfig
from auto_coder.ci_observation import CIConclusion, CIObservationSnapshot, ObservationAvailability, ObservationRequest, ObservationSubject, WorkflowExecutionIdentity, WorkflowObservation
from auto_coder.editable_review import ReviewChangesProduced, bind_editable_review, capture_review_workspace
from auto_coder.git_utils import git_commit_with_retry
from auto_coder.invocation_admission import bind_pr_review_designation
from auto_coder.invocation_process_supervisor import InvocationOutcome, SupervisedInvocationResult, WriterState
from auto_coder.llm_backend_config import get_validation_runner_profiles_from_config
from auto_coder.reviewer_session_registry import ReviewerSessionRegistry
from auto_coder.util.github_action import GitHubActionsStatusResult
from auto_coder.utils import CommandExecutor, CommandResult
from auto_coder.validation_runners import ValidationRunnerProfile, ValidationTargetError, effective_validation_runner_profiles, missing_runner_commands, native_target_selection_error, parse_validation_runner_profiles, resolve_validation_target

pytestmark = pytest.mark.usefixtures("_use_real_commands")
TARGET = "scripts/tests/env-direct-runner-os-acquisition-5921b0ad.spec.ts"


def _profile(**overrides: object) -> ValidationRunnerProfile:
    values = {
        "name": "environment-tests",
        "argv": ("bash", "scripts/run-env-tests.sh", "--isolated"),
        "target_root": "scripts/tests",
        "suffixes": (".spec.ts",),
        "argument_base": "scripts/tests",
        "selector_kind": "none",
        "selection_kind": "vitest",
        "timeout_seconds": 10,
        "required_commands": ("bash",),
        "aggregate": True,
    }
    values.update(overrides)
    return ValidationRunnerProfile(**values)


def _entry(**overrides: object) -> dict[str, object]:
    values = {name: value for name, value in asdict(_profile()).items() if value is not None}
    for name in ("argv", "suffixes", "required_commands", "prepare_argv", "readiness_argv"):
        if name in values:
            values[name] = list(values[name])
    values.update(overrides)
    return values


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=root, text=True, capture_output=True, check=True).stdout.strip()


@pytest.fixture
def repository(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repository"
    (root / "scripts/tests").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / TARGET).write_text("export const fixture = true;\n")
    (root / "scripts/tests/zero.spec.ts").write_text("export const fixture = false;\n")
    (root / "tests/test_case.py").write_text("def test_selected():\n    assert 2 + 2 == 4\n")
    (root / "source.py").write_text("value = 1\n")
    (root / ".gitignore").write_text(".agent-tmp/\n.pytest_cache/\n__pycache__/\n")
    wrapper = '#!/bin/bash\nset -eu\n[[ "$1" == --isolated ]]\nshift\ncd "$(dirname "$0")/tests"\nexec ' + shlex.quote(sys.executable) + ' runner.py "$@"\n'
    (root / "scripts/run-env-tests.sh").write_text(wrapper)
    (root / "scripts/tests/runner.py").write_text("""import json
import os
from pathlib import Path
import subprocess
import sys
import time

root = Path.cwd().parents[1]
assert len(sys.argv) <= 2
if len(sys.argv) == 2:
    assert Path(sys.argv[1]).is_file()
receipt = {"arguments": sys.argv[1:], "cwd": str(Path.cwd()), "head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()}
(root / ".agent-tmp").mkdir(exist_ok=True)
with (root / ".agent-tmp/executions.jsonl").open("a") as record:
    record.write(json.dumps(receipt) + "\\n")
print(json.dumps(receipt), flush=True)
behavior = os.environ.get("RUNNER_FIXTURE_BEHAVIOR", "")
if behavior == "head":
    subprocess.run(["git", "checkout", "--detach", "HEAD^"], check=True)
elif behavior == "source":
    (root / "source.py").write_text("value = 99\\n")
elif behavior == "timeout":
    time.sleep(30)
elif behavior == "startup_exit":
    sys.exit(127)
if sys.argv[-1] == "zero.spec.ts":
    print("No test files found, exiting with code 1")
    sys.exit(1)
if behavior == "failed":
    print("FAIL fixture assertion\\nTests  1 failed (1)")
    sys.exit(1)
print("Test Files  1 passed (1)\\nTests  1 passed (1)")
""")
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Runner Test")
    _git(root, "config", "user.email", "runner@example.com")
    _git(root, "remote", "add", "origin", str(tmp_path / "remote.git"))
    _git(root, "add", ".")
    assert git_commit_with_retry("Runner fixture base", cwd=str(root), allow_repair=False).success
    (root / "source.py").write_text("value = 2\n")
    _git(root, "add", "source.py")
    assert git_commit_with_retry("Runner fixture head", cwd=str(root), allow_repair=False).success
    return root, _git(root, "rev-parse", "HEAD")


def _config(*profiles: ValidationRunnerProfile) -> AutomationConfig:
    config = AutomationConfig()
    config.VALIDATION_RUNNER_PROFILES = profiles
    return config


def _answer(target: str | None = None) -> str:
    return json.dumps({"result": "PASS", "summary": "The admitted source meets the Requirement", "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "Inspected the admitted source and current runner evidence"}], "findings": [], "dynamic_check_requested": target})


def _review(root: Path, head: str, config: AutomationConfig, *, target: str = TARGET, corrected_target: str | None = None, ci_status: GitHubActionsStatusResult | None = None):
    context = AdversarialValidationContext(
        repo_name="owner/repo",
        pr_number=2981,
        pr_title="Native runner support",
        pr_body="Closes #1",
        pr_diff="diff --git a/source.py b/source.py\n+value = 2",
        changed_tests=[TARGET],
        all_changed_files=["source.py", TARGET],
        issue_context="Issue #1: Execute the admitted repository target",
        issue_requirements=[IssueRequirement("REQ-001", "Execute the admitted repository target")],
        validation_snapshot="native-runner-snapshot",
    )
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("reviewer", "codex", "strong")
    manager.has_retained_local_session.return_value = True
    manager._last_session_id = "native-session"
    manager.continue_session.side_effect = [_answer(corrected_target), _answer()] if corrected_target is not None else [_answer()]
    with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context), patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_answer(target)) as initial:
        result = run_adversarial_validation("owner/repo", {"number": 2981, "head_sha": head}, config, backend_manager=manager, execution_cwd=str(root), ci_status=ci_status, session_registry=ReviewerSessionRegistry(root.parent / "sessions.json"))
    return result, initial.call_args.args[0], manager


def _canonical(head: str, target: str = TARGET) -> GitHubActionsStatusResult:
    fact = WorkflowObservation(WorkflowExecutionIdentity("1", "10", 1), CIConclusion.SUCCESS, workflow_path=".github/workflows/test-source-for-runtime.yml", successful_test_targets=(target,))
    snapshot = CIObservationSnapshot(ObservationSubject("https://api.github.com", "owner/repo", 2981, head), ObservationRequest("github-actions", "checks+workflows"), "cycle", 1, ObservationAvailability.KNOWN, (fact,))
    return GitHubActionsStatusResult(success=True, ids=[10], observation=snapshot)


def test_native_target_reaches_real_runner_through_production_review(repository):
    root, head = repository
    snapshot = capture_review_workspace(str(root), head)
    with bind_editable_review(snapshot):
        result, prompt, manager = _review(root, head, _config(_profile()))
    assert result.result == "PASS"
    assert manager.continue_session.call_count == 1
    calls = [json.loads(line) for line in (root / ".agent-tmp/executions.jsonl").read_text().splitlines()]
    assert calls == [{"arguments": [Path(TARGET).name], "cwd": str(root / "scripts/tests"), "head": head}]
    assert '"argument_base": "scripts/tests"' in prompt
    assert '"selector_kind": "none"' in prompt
    followup = manager.continue_session.call_args.args[1]
    assert '"command": ["bash", "scripts/run-env-tests.sh", "--isolated", "env-direct-runner-os-acquisition-5921b0ad.spec.ts"]' in followup
    assert '"started": true' in followup and '"completed": true' in followup
    assert '"execution_outcome": "completed"' in followup and '"returncode": 0' in followup
    assert f'"executed_sha": "{head}"' in followup


@pytest.mark.parametrize("target", ["all", TARGET])
def test_explicit_runner_does_not_borrow_ci_identity(repository, target):
    root, head = repository
    result, _, manager = _review(root, head, _config(_profile()), target=target, ci_status=_canonical(head))
    assert result.result == "PASS"
    assert manager.continue_session.call_count == 1
    receipt = json.loads((root / ".agent-tmp/executions.jsonl").read_text())
    assert receipt["arguments"] == ([] if target == "all" else [Path(TARGET).name])


def test_native_zero_selection_has_one_correction_with_current_capabilities(repository):
    root, head = repository
    result, _, manager = _review(root, head, _config(_profile()), target="scripts/tests/zero.spec.ts", corrected_target=TARGET)
    assert result.result == "PASS"
    assert manager.continue_session.call_count == 2
    correction = manager.continue_session.call_args_list[0].args[1]
    assert "vitest could not resolve" in correction
    assert '"target_root": "scripts/tests"' in correction
    calls = [json.loads(line)["arguments"] for line in (root / ".agent-tmp/executions.jsonl").read_text().splitlines()]
    assert calls == [["zero.spec.ts"], [Path(TARGET).name]]


def test_repeated_native_zero_selection_stops_after_single_correction(repository):
    root, head = repository
    result, _, manager = _review(root, head, _config(_profile()), target="scripts/tests/zero.spec.ts", corrected_target="scripts/tests/zero.spec.ts")
    assert result.result == "ERROR"
    assert result.diagnostic_category == "dynamic_check_target_protocol_error"
    assert manager.continue_session.call_count == 1
    assert len((root / ".agent-tmp/executions.jsonl").read_text().splitlines()) == 2


def test_syntax_correction_and_native_zero_share_one_budget(repository):
    root, head = repository
    result, _, manager = _review(root, head, _config(_profile()), target="run the tests", corrected_target="scripts/tests/zero.spec.ts")
    assert result.result == "ERROR"
    assert result.diagnostic_category == "dynamic_check_target_protocol_error"
    assert manager.continue_session.call_count == 1
    assert len((root / ".agent-tmp/executions.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("failure", ["missing_command", "invalid_configuration"])
def test_capability_refusal_is_nonpassing_without_findings_or_ci_bypass(repository, failure):
    root, head = repository
    config = _config(_profile(required_commands=("auto-coder-unavailable-runner-fixture",)))
    if failure == "invalid_configuration":
        config.VALIDATION_RUNNER_CONFIGURATION_ERROR = "invalid runner profile configuration"
    result, _, manager = _review(root, head, config, target="all", ci_status=_canonical(head))
    assert result.result == "INCONCLUSIVE"
    expected = "dynamic_check_configuration_error" if failure == "invalid_configuration" else "dynamic_check_capability_unavailable"
    assert result.diagnostic_category == expected
    assert result.findings == [] and result.test_oracle_gaps == []
    assert manager.continue_session.call_count == 0
    assert not (root / ".agent-tmp/executions.jsonl").exists()


@pytest.mark.parametrize("target", ["/tmp/test.spec.ts", "scripts/tests/../tests/zero.spec.ts", "scripts/tests/zero.spec.ts;echo", "scripts/tests/zero.spec.ts::case", "scripts/tests/zero.spec.ts::", "scripts/tests/missing.spec.ts"])
def test_refused_targets_never_launch(repository, target):
    root, head = repository
    execution = run_exact_head_dynamic_check(_config(_profile()), target, head, str(root))
    assert execution.target_selection_error
    assert execution.started is False and execution.completed is False
    assert execution.execution_outcome == "not_started"
    assert not (root / ".agent-tmp/executions.jsonl").exists()


def test_symlink_escape_and_ambiguous_profiles_never_launch(repository, tmp_path):
    root, head = repository
    outside = tmp_path / "outside.spec.ts"
    outside.write_text("outside")
    (root / "scripts/tests/escape.spec.ts").symlink_to(outside)
    execution = run_exact_head_dynamic_check(_config(_profile()), "scripts/tests/escape.spec.ts", head, str(root))
    assert execution.target_selection_error == "target resolves outside the repository"
    ambiguous = _config(_profile(), _profile(name="second", aggregate=False))
    execution = run_exact_head_dynamic_check(ambiguous, TARGET, head, str(root))
    assert "ambiguous" in execution.target_selection_error
    assert not (root / ".agent-tmp/executions.jsonl").exists()


def test_file_argument_base_cannot_translate_into_aggregate_dot(repository):
    root, _ = repository
    profile = _profile(target_root=TARGET, argument_base=TARGET)
    with pytest.raises(ValidationTargetError, match="existing directories"):
        resolve_validation_target(TARGET, root, (profile,))


def test_translated_option_is_refused(repository):
    root, _ = repository
    (root / "scripts/tests/-option.spec.ts").write_text("fixture")
    with pytest.raises(ValidationTargetError, match="runner option"):
        resolve_validation_target("scripts/tests/-option.spec.ts", root, (_profile(),))


def test_python_node_selector_runs_actual_pytest(repository):
    root, head = repository
    profile = _profile(name="pytest", argv=(sys.executable, "-m", "pytest", "-q"), target_root="tests", argument_base=".", suffixes=(".py",), selector_kind="pytest", selection_kind="pytest", required_commands=())
    execution = run_exact_head_dynamic_check(_config(profile), "tests/test_case.py::test_selected", head, str(root))
    assert execution.success and execution.returncode == 0
    assert execution.command[-1] == "tests/test_case.py::test_selected"
    assert "1 passed" in execution.output
    assert execution.started is True and execution.completed is True
    missing = run_exact_head_dynamic_check(_config(profile), "tests/test_case.py::missing", head, str(root))
    assert missing.target_selection_error == "pytest could not resolve the requested file/node or selected zero tests"
    assert missing.returncode == 4


def test_before_head_mismatch_does_not_launch(repository):
    root, head = repository
    execution = run_exact_head_dynamic_check(_config(_profile()), TARGET, "f" * 40, str(root))
    assert execution.error_stage == "head_before"
    assert execution.executed_sha == head
    assert execution.started is False and execution.completed is False
    assert not (root / ".agent-tmp/executions.jsonl").exists()


@pytest.mark.parametrize("behavior", ["head", "source"])
def test_bound_source_fence_preserves_completed_process_facts(repository, monkeypatch, behavior):
    root, head = repository
    snapshot = capture_review_workspace(str(root), head)
    monkeypatch.setenv("RUNNER_FIXTURE_BEHAVIOR", behavior)
    expected_error = DynamicCheckWorkspaceError if behavior == "head" else ReviewChangesProduced
    with bind_editable_review(snapshot), pytest.raises(expected_error) as rejected:
        run_exact_head_dynamic_check(_config(_profile()), TARGET, head, str(root))
    receipt = rejected.value.dynamic_check_execution
    assert receipt.started is True and receipt.completed is True
    assert receipt.returncode == 0 and receipt.execution_outcome == "completed"
    assert receipt.executed_sha == head and receipt.error_stage == "source_after"


def test_unbound_after_head_mismatch_preserves_executed_revision(repository, monkeypatch):
    root, head = repository
    monkeypatch.setenv("RUNNER_FIXTURE_BEHAVIOR", "head")
    execution = run_exact_head_dynamic_check(_config(_profile()), TARGET, head, str(root))
    assert execution.error_stage == "head_after"
    assert execution.executed_sha == head and execution.final_sha != head
    assert execution.returncode == 0 and execution.completed is True


def test_intentional_interruption_keeps_observed_completed_receipt(repository, monkeypatch):
    root, head = repository
    monkeypatch.setenv("RUNNER_FIXTURE_BEHAVIOR", "startup_exit")
    with bind_pr_review_designation(), pytest.raises(ReviewCheckInterrupted) as interrupted:
        run_exact_head_dynamic_check(_config(_profile()), TARGET, head, str(root))
    receipt = interrupted.value.dynamic_check_execution
    assert receipt.started is True and receipt.completed is True
    assert receipt.returncode == 127 and receipt.execution_outcome == "completed"
    assert receipt.error_stage == "execution"


@pytest.mark.parametrize("command,outcome,started,completed", [([sys.executable, "-c", "raise SystemExit(3)"], "completed", True, True), (["auto-coder-unavailable-process-fixture"], "startup_failed", False, False)])
def test_process_receipt_uses_observed_launch_and_exit(command, outcome, started, completed):
    result = CommandExecutor.run_command(command, stream_output=False)
    assert result.process_observation.started is started
    assert result.process_observation.completed is completed
    assert result.process_observation.outcome == outcome
    assert result.process_observation.returncode == (3 if started else None)


def test_timeout_records_killed_and_reaped_process_without_relabeling_startup():
    result = CommandExecutor.run_command([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1, stream_output=False)
    assert result.returncode == -1
    assert result.process_observation.started is True and result.process_observation.completed is True
    assert result.process_observation.outcome == "timed_out"
    assert result.process_observation.returncode < 0


def test_uninstrumented_producer_remains_unknown(repository):
    root, head = repository
    with patch("auto_coder.adversarial_validator.CommandExecutor.run_command", side_effect=[CommandResult(True, head, "", 0), CommandResult(True, "passed", "", 0), CommandResult(True, head, "", 0)]):
        execution = run_exact_head_dynamic_check(_config(_profile()), TARGET, head, str(root))
    assert execution.started is None and execution.completed is None
    assert execution.returncode is None and execution.execution_outcome == "unknown"


@pytest.mark.parametrize(
    "output,code,selection",
    [
        ("No test files found, exiting with code 1", 1, True),
        ("No test files found, exiting with code 0", 0, True),
        ("No tests found\nFAIL assertion\nTests  1 failed (1)", 1, False),
        ("No test files found\nTest Files  1 passed (1)\nTests  1 passed (1)", 0, False),
        ("No tests found\nFailed Suites 1\nError: Cannot find module", 1, False),
        ("Test Files 1 failed (1)\nTests no tests\nSyntaxError: invalid import", 1, False),
    ],
)
def test_vitest_zero_selection_is_distinct_from_test_or_collection_results(output, code, selection):
    assert (native_target_selection_error("vitest", code, output, "") is not None) is selection


@pytest.mark.parametrize(
    "change",
    [
        {"selector_kind": []},
        {"selection_kind": {}},
        {"selector_kind": "pytest"},
        {"timeout_seconds": True},
        {"timeout_seconds": 0},
        {"argv": []},
        {"target_root": "../scripts"},
        {"argument_base": "/tmp"},
        {"argument_base": "scripts/tests\x7f"},
        {"suffixes": [".spec.ts", ".spec.ts"]},
        {"required_commands": ["node", "node"]},
        {"aggregate": "true"},
        {"unexpected": "ignored"},
    ],
)
def test_invalid_profile_schema_fails_closed(change):
    with pytest.raises(ValueError):
        parse_validation_runner_profiles([_entry(**change)])


def test_duplicate_names_and_aggregate_profiles_fail_closed():
    with pytest.raises(ValueError, match="distinct"):
        parse_validation_runner_profiles([_entry(), _entry()])
    with pytest.raises(ValueError, match="aggregate"):
        parse_validation_runner_profiles([_entry(), _entry(name="second")])


def test_default_and_explicit_empty_profiles_are_distinct():
    config = AutomationConfig()
    assert effective_validation_runner_profiles(config)[0].name == "python-tests"
    config.VALIDATION_RUNNER_PROFILES = ()
    assert effective_validation_runner_profiles(config) == ()


def test_app_config_repository_overlay_replaces_profile_array(tmp_path):
    config_path = tmp_path / "config.toml"
    base = _entry(name="base")
    inline = _entry(name="inline")
    config_path.write_text(tomli_w.dumps({"adversarial_validation": {"runner_profiles": [base]}, "repository": {"owner/repo": {"adversarial_validation": {"runner_profiles": [inline]}}}}))
    assert get_validation_runner_profiles_from_config(str(config_path), "owner/repo")[0].name == "inline"
    override = Path.home() / ".auto-coder/owner/repo/config.toml"
    override.parent.mkdir(parents=True)
    override.write_text(tomli_w.dumps({"adversarial_validation": {"runner_profiles": [_entry(name="repository-file")]}}))
    assert [profile.name for profile in get_validation_runner_profiles_from_config(str(config_path), "owner/repo")] == ["repository-file"]
    override.write_text("[adversarial_validation]\nrunner_profiles = []\n")
    assert get_validation_runner_profiles_from_config(str(config_path), "owner/repo") == ()


@pytest.mark.parametrize("text", ["[adversarial_validation]\nrunner_profile = []\n", "[adversarial_validation\nrunner_profiles = [", "[adversarial_validation]\nrunner_profiles = true\n"])
def test_invalid_local_config_does_not_fall_back_to_default_or_home(tmp_path, monkeypatch, text):
    local = tmp_path / ".auto-coder/config.toml"
    local.parent.mkdir()
    local.write_text(text)
    home_config = Path.home() / ".auto-coder/config.toml"
    home_config.parent.mkdir(exist_ok=True)
    home_config.write_text(tomli_w.dumps({"adversarial_validation": {"runner_profiles": [_entry(name="home-fallback")]}}))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError):
        get_validation_runner_profiles_from_config(repo_name="owner/repo")
    config = AutomationConfig(repo_name="owner/repo")
    assert config.VALIDATION_RUNNER_CONFIGURATION_ERROR
    assert config.VALIDATION_RUNNER_PROFILES == ()


def test_profile_loading_keeps_existing_non_runner_settings(tmp_path):
    config_path = tmp_path / "config.toml"
    config_path.write_text("[adversarial_validation]\nmax_reviews = 3\n[process_issues]\nvalidation_concurrency = 2\n")
    assert get_validation_runner_profiles_from_config(str(config_path), "owner/repo") is None
    assert llm_backend_config.get_adversarial_validation_max_reviews_from_config(str(config_path), "owner/repo") == 3


@pytest.mark.parametrize(
    "outcome,code,state,expected",
    [
        (InvocationOutcome.PRESTART_UNAVAILABLE, None, WriterState.NOT_STARTED, (None, None, "unknown")),
        (InvocationOutcome.FAILED, None, WriterState.TERMINATION_UNKNOWN, (None, None, "unknown")),
        (InvocationOutcome.FAILED, -9, WriterState.DIRECT_PROCESS_STOPPED, (True, True, "interrupted")),
        (InvocationOutcome.TIMED_OUT, -9, WriterState.DIRECT_PROCESS_STOPPED, (True, True, "timed_out")),
        (InvocationOutcome.FAILED, 3, WriterState.DIRECT_PROCESS_STOPPED, (True, True, "completed")),
    ],
)
def test_supervisor_projection_preserves_unknown_and_direct_completion(tmp_path, monkeypatch, outcome, code, state, expected):
    native = SupervisedInvocationResult("receipt", outcome, state, code, "", "", direct_process_complete=state is WriterState.DIRECT_PROCESS_STOPPED)
    binding = SimpleNamespace(workspace=tmp_path, invocation_id="receipt", caller_root=tmp_path / "caller", caller_git_dir=tmp_path / "caller-git", caller_common_dir=tmp_path / "caller-common")
    boundary = SimpleNamespace(backend_type="qwen", editable=False, binding=binding)
    supervisor = SimpleNamespace(owner=None, run=lambda request, boundary: native)
    monkeypatch.setattr(utils, "_prepare_invocation_runtime", lambda context, environment: None)
    token = utils._SUPERVISED_COMMAND.set(SimpleNamespace(supervisor=supervisor, boundary=boundary))
    try:
        result = CommandExecutor.run_command(["fixture-provider"], cwd=str(tmp_path))
    finally:
        utils._SUPERVISED_COMMAND.reset(token)
    facts = result.process_observation
    assert (facts.started, facts.completed, facts.outcome) == expected
    assert facts.returncode == code


def test_required_command_lookup_uses_admitted_cwd_for_relative_path_entries(tmp_path, monkeypatch):
    root = tmp_path / "admitted"
    root.mkdir()
    command = root / "fixture-runtime"
    command.write_text("#!/bin/sh\nexit 0\n")
    command.chmod(0o755)
    monkeypatch.setenv("PATH", ".")
    profile = _profile(argv=(sys.executable,), required_commands=("fixture-runtime",))
    assert missing_runner_commands(profile, root) == ()
    assert missing_runner_commands(profile, tmp_path) == ("fixture-runtime",)
