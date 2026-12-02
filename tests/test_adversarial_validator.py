"""Tests for the adversarial validation module."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from auto_coder.adversarial_validator import (
    ADVERSARIAL_RESPONSE_PREVIEW_LIMIT,
    AdversarialValidationContext,
    AdversarialValidationFinding,
    AdversarialValidationResult,
    ChangeProvenanceItem,
    DynamicCheckExecution,
    EvidenceRecoveryEntry,
    FileDiffEvidence,
    IssueRequirement,
    RequirementCoverageEntry,
    ReviewThreadDisposition,
    _apply_coverage_and_verdict_precedence,
    build_adversarial_validation_context,
    build_file_aware_diff,
    build_issue_requirement_manifest,
    extract_all_changed_files,
    extract_changed_test_files,
    extract_issue_requirements,
    format_adversarial_review_summary,
    format_change_provenance_clarification,
    is_test_file,
    parse_adversarial_validation_response,
    run_adversarial_validation,
    run_exact_head_dynamic_check,
)
from auto_coder.automation_config import AutomationConfig
from auto_coder.ci_observation import CIConclusion, CIObservationSnapshot, ObservationAvailability, ObservationRequest, ObservationSubject, WorkflowExecutionIdentity, WorkflowObservation
from auto_coder.github_ci_observer import ci_read_phase, observe_ci
from auto_coder.issue_context import IssueOracleResolution, VerifiedIssueOracle
from auto_coder.prompt_loader import render_prompt
from auto_coder.reviewer_session_registry import ReviewerSession, ReviewerSessionRegistry, TestOracleGap
from auto_coder.trace_logger import get_trace_logger
from auto_coder.util.github_action import GitHubActionsStatusResult
from auto_coder.utils import CommandResult


def _dynamic_context() -> AdversarialValidationContext:
    return AdversarialValidationContext(
        repo_name="owner/repo",
        pr_number=100,
        pr_title="Feature",
        pr_diff="diff content",
        changed_tests=["tests/test_feature.py"],
        issue_context="Issue specification",
    )


def _ci_status(cycle: str, *facts: WorkflowObservation) -> GitHubActionsStatusResult:
    return GitHubActionsStatusResult(
        success=all(fact.conclusion is CIConclusion.SUCCESS for fact in facts),
        ids=[int(fact.execution.run_id) for fact in facts],
        observation=CIObservationSnapshot(
            ObservationSubject("https://api.github.com", "owner/repo", 100, "b" * 40),
            ObservationRequest("github-actions", "checks+workflows"),
            cycle,
            1,
            ObservationAvailability.KNOWN,
            facts,
        ),
    )


def _workflow(run_id: str, conclusion: CIConclusion, path: str) -> WorkflowObservation:
    return WorkflowObservation(WorkflowExecutionIdentity("1", run_id, 1), conclusion, workflow_path=path)


@patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=_dynamic_context())
@patch("auto_coder.adversarial_validator.run_llm_prompt")
@patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
def test_invalid_then_unselectable_target_consumes_only_one_correction(mock_check, mock_prompt, _mock_context) -> None:
    head_sha = "b" * 40
    mock_prompt.return_value = '{"result":"INCONCLUSIVE","summary":"select","dynamic_check_requested":"run tests"}'
    mock_check.return_value = DynamicCheckExecution(target_selection_error="pytest selected zero tests", started=True, completed=True, returncode=5, execution_outcome="completed")
    manager = MagicMock()
    manager._last_session_id = "session"
    manager.continue_session.return_value = '{"result":"INCONCLUSIVE","summary":"retry","dynamic_check_requested":"tests/test_feature.py::missing"}'

    with patch("auto_coder.adversarial_validator.CommandExecutor.run_command", return_value=CommandResult(True, head_sha, "", 0)):
        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "head_sha": head_sha},
            AutomationConfig(),
            backend_manager=manager,
            execution_cwd=str(Path.cwd()),
        )

    assert result.result == "ERROR"
    assert result.diagnostic_category == "dynamic_check_target_protocol_error"
    manager.continue_session.assert_called_once()


@patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=_dynamic_context())
@patch("auto_coder.adversarial_validator.run_llm_prompt")
def test_pass_after_correction_fails_closed_without_current_ci(mock_prompt, _mock_context) -> None:
    head_sha = "b" * 40
    mock_prompt.return_value = '{"result":"INCONCLUSIVE","summary":"select","dynamic_check_requested":"prose target"}'
    manager = MagicMock()
    manager._last_session_id = "session"
    manager.continue_session.return_value = '{"result":"PASS","summary":"done","findings":[]}'
    unavailable = GitHubActionsStatusResult(
        success=False,
        error="unavailable",
        observation=CIObservationSnapshot(
            ObservationSubject("https://api.github.com", "owner/repo", 100, head_sha),
            ObservationRequest("github-actions", "checks+workflows"),
            "cycle",
            1,
            ObservationAvailability.UNAVAILABLE,
            unavailable_reason="provider unavailable",
        ),
    )

    with patch("auto_coder.adversarial_validator.CommandExecutor.run_command", return_value=CommandResult(True, head_sha, "", 0)):
        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "head_sha": head_sha},
            AutomationConfig(),
            backend_manager=manager,
            execution_cwd=str(Path.cwd()),
            refresh_ci_status=lambda: unavailable,
        )

    assert result.result == "INCONCLUSIVE"
    assert result.diagnostic_category == "validator_evidence_unavailable"


@patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=_dynamic_context())
@patch("auto_coder.adversarial_validator.run_llm_prompt")
@patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
def test_runtime_target_correction_reuses_refreshed_canonical_ci(mock_check, mock_prompt, _mock_context) -> None:
    mock_prompt.return_value = '{"result":"INCONCLUSIVE","summary":"select",' '"dynamic_check_requested":"tests/test_adversarial_validator.py::missing"}'
    mock_check.return_value = DynamicCheckExecution(target_selection_error="pytest selected zero tests", started=True, completed=True, returncode=5, execution_outcome="completed")
    manager = MagicMock()
    manager._last_session_id = "session"
    manager.continue_session.return_value = '{"result":"PASS","summary":"retry","dynamic_check_requested":"all"}'
    facts = (_workflow("10", CIConclusion.SUCCESS, ".github/workflows/test-source-for-runtime.yml"),)
    green = _ci_status("green", *facts)
    refreshed = iter((_ci_status("read-1", *facts), _ci_status("read-2", *facts), _ci_status("read-3", *facts)))

    with patch("auto_coder.adversarial_validator.CommandExecutor.run_command", return_value=CommandResult(True, "b" * 40, "", 0)):
        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "head_sha": "b" * 40},
            AutomationConfig(),
            backend_manager=manager,
            execution_cwd=str(Path.cwd()),
            ci_status=green,
            refresh_ci_status=lambda: next(refreshed),
        )

    assert mock_check.call_count == 1
    assert result.dynamic_check_requested is None


@patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=_dynamic_context())
@patch("auto_coder.adversarial_validator.run_llm_prompt")
def test_corrected_pass_fails_closed_when_known_ci_observation_is_replaced(mock_prompt, _mock_context) -> None:
    mock_prompt.return_value = '{"result":"INCONCLUSIVE","summary":"select","dynamic_check_requested":"prose target"}'
    manager = MagicMock()
    manager._last_session_id = "session"
    manager.continue_session.return_value = '{"result":"PASS","summary":"green CI proves execution","findings":[]}'
    green = _ci_status("green", _workflow("10", CIConclusion.SUCCESS, ".github/workflows/test-source-for-runtime.yml"))
    replaced = _ci_status(
        "replacement",
        _workflow("10", CIConclusion.SUCCESS, ".github/workflows/test-source-for-runtime.yml"),
        _workflow("11", CIConclusion.PENDING, ".github/workflows/other.yml"),
    )
    refreshes = iter((green, replaced))

    with patch("auto_coder.adversarial_validator.CommandExecutor.run_command", return_value=CommandResult(True, "b" * 40, "", 0)):
        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "head_sha": "b" * 40},
            AutomationConfig(),
            backend_manager=manager,
            execution_cwd=str(Path.cwd()),
            ci_status=green,
            refresh_ci_status=lambda: next(refreshes),
        )

    assert result.result == "INCONCLUSIVE"
    assert result.diagnostic_category == "validator_evidence_unavailable"
    assert '"cycle_id": "replacement"' in result.diagnostic_reason
    assert '"conclusion": "pending"' in result.diagnostic_reason


@patch("auto_coder.adversarial_validator.run_llm_prompt")
def test_corrected_complete_pass_accepts_fresh_observer_identity_with_identical_facts(mock_prompt) -> None:
    class Actions:
        def list_workflow_runs_for_repo(self, owner, repo, **kwargs):
            return {
                "workflow_runs": [
                    {
                        "id": 10,
                        "workflow_id": 1,
                        "run_attempt": 1,
                        "head_sha": "b" * 40,
                        "status": "completed",
                        "conclusion": "success",
                        "name": "Test Source for Runtime",
                        "path": ".github/workflows/test-source-for-runtime.yml",
                    }
                ]
            }

    class Checks:
        def list_for_ref(self, owner, repo, **kwargs):
            return {"check_runs": []}

    api = SimpleNamespace(actions=Actions(), checks=Checks())
    with ci_read_phase("correction-prompt"):
        first = observe_ci(api, "credential", "owner/repo", 100, "b" * 40)
    with ci_read_phase("corrected-decision"):
        second = observe_ci(api, "credential", "owner/repo", 100, "b" * 40)
    assert first.cycle_id != second.cycle_id
    assert first.facts == second.facts

    context = _dynamic_context()
    context.issue_requirements = [IssueRequirement(requirement_id="REQ-004", text="Accept a valid corrected verdict")]
    mock_prompt.return_value = '{"result":"INCONCLUSIVE","summary":"select","dynamic_check_requested":"prose target"}'
    manager = MagicMock()
    manager._last_session_id = "session"
    manager.continue_session.return_value = json.dumps(
        {
            "result": "PASS",
            "summary": "Correction completed",
            "requirement_coverage": [{"requirement_id": "REQ-004", "status": "VERIFIED", "evidence": "Current authoritative CI is unchanged"}],
            "findings": [],
        }
    )
    statuses = iter(
        (
            GitHubActionsStatusResult(success=True, ids=[10], observation=first),
            GitHubActionsStatusResult(success=True, ids=[10], observation=second),
        )
    )

    with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context), patch("auto_coder.adversarial_validator.CommandExecutor.run_command", return_value=CommandResult(True, "b" * 40, "", 0)):
        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "head_sha": "b" * 40},
            AutomationConfig(),
            backend_manager=manager,
            execution_cwd=str(Path.cwd()),
            refresh_ci_status=lambda: next(statuses),
        )

    assert result.result == "PASS"
    assert result.diagnostic_category is None


def test_exact_head_dynamic_check_bypasses_container_and_asserts_sha_before_and_after(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_feature.py").write_text("def test_head(): pass\n")
    sha = "b" * 40
    with patch("auto_coder.adversarial_validator.CommandExecutor") as executor_type:
        executor = executor_type.return_value
        executor.DEFAULT_TIMEOUTS = {"test": 60}
        executor.run_command.side_effect = [
            CommandResult(True, f"{sha}\n", "", 0),
            CommandResult(True, "focused test passed", "", 0),
            CommandResult(True, f"{sha}\n", "", 0),
        ]

        result = run_exact_head_dynamic_check(AutomationConfig(), "tests/test_feature.py::test_head", sha, str(tmp_path))

    assert result.success is True
    assert result.output == "focused test passed"
    assert result.executed_sha == sha and result.final_sha == sha
    assert result.started is None and result.completed is None
    assert result.profile_name == "python-tests"
    assert executor.run_command.call_args_list[1].args[0] == [
        "bash",
        AutomationConfig().TEST_SCRIPT_PATH,
        "tests/test_feature.py::test_head",
    ]
    assert executor.run_command.call_args_list[1].kwargs["env_overrides"] == {"INSIDE_TARGET_EXECUTION": "true"}
    assert all(call.args[0][:2] != ["docker", "exec"] for call in executor.run_command.call_args_list)


def test_exact_head_dynamic_check_real_script_does_not_redirect_in_autocoder_container(tmp_path, monkeypatch, _use_real_commands) -> None:
    """Exercise the shipped script's supported container-routing boundary."""
    repo = tmp_path / "validated-head"
    repo.mkdir()
    (repo / "scripts").mkdir()
    (repo / "src" / "auto_coder").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "tests/test_head.py").write_text("def test_head(): pass\n")
    script = repo / "scripts" / "test.sh"
    script.write_text((Path(__file__).parents[1] / "scripts" / "test.sh").read_text(encoding="utf-8"), encoding="utf-8")
    script.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (bin_dir / "uv").chmod(0o755)
    docker_marker = tmp_path / "docker-was-called"
    (bin_dir / "docker").write_text(f"#!/bin/sh\ntouch '{docker_marker}'\nexit 42\n", encoding="utf-8")
    (bin_dir / "docker").chmod(0o755)

    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "validated head"],
        cwd=repo,
        check=True,
    )
    expected_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    monkeypatch.chdir(repo)
    monkeypatch.setenv("AM_I_AUTOCODER_CONTAINER", "true")
    monkeypatch.setenv("REPO_NAME", "owner/repo")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    config = AutomationConfig()
    config.TEST_SCRIPT_PATH = str(script)

    result = run_exact_head_dynamic_check(config, "tests/test_head.py", expected_sha)

    assert result.success
    assert result.executed_sha == expected_sha
    assert result.verification_error is None
    assert not docker_marker.exists(), "the shipped test script redirected to an unrelated target checkout"


def test_exact_head_dynamic_check_rejects_known_mismatch_without_running_test() -> None:
    with patch("auto_coder.adversarial_validator.CommandExecutor") as executor_type:
        executor = executor_type.return_value
        executor.run_command.return_value = CommandResult(True, f"{'a' * 40}\n", "", 0)

        result = run_exact_head_dynamic_check(AutomationConfig(), "all", "b" * 40)

    assert result.executed_sha == "a" * 40
    assert "execution-target mismatch" in (result.verification_error or "")
    executor.run_command.assert_called_once_with(["git", "rev-parse", "HEAD"], cwd=str(Path.cwd().resolve()))


@pytest.mark.parametrize(
    ("execution", "expected_result", "expected_category"),
    [
        (
            DynamicCheckExecution(executed_sha="a" * 40, verification_error="execution-target mismatch"),
            "ERROR",
            "dynamic_check_head_mismatch",
        ),
        (
            DynamicCheckExecution(verification_error="git could not identify HEAD"),
            "INCONCLUSIVE",
            "dynamic_check_head_unverifiable",
        ),
    ],
)
@patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
@patch("auto_coder.adversarial_validator.run_llm_prompt")
@patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
def test_dynamic_check_invalid_revision_evidence_fails_closed_without_followup(
    mock_build_context,
    mock_prompt,
    mock_dynamic_check,
    execution: DynamicCheckExecution,
    expected_result: str,
    expected_category: str,
) -> None:
    mock_build_context.return_value = AdversarialValidationContext(
        repo_name="owner/repo",
        pr_number=100,
        pr_title="Exact head",
        pr_diff="diff content",
        changed_tests=["tests/test_feature.py"],
        issue_context="REQ-001: validate exact head",
        issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="validate exact head")],
    )
    mock_prompt.return_value = json.dumps(
        {
            "result": "INCONCLUSIVE",
            "summary": "Need focused evidence",
            "dynamic_check_requested": "tests/test_feature.py::test_head",
            "findings": [],
        }
    )
    mock_dynamic_check.return_value = execution
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("codex", "cli", "model")

    result = run_adversarial_validation(
        "owner/repo",
        {"number": 100, "head_sha": "b" * 40},
        AutomationConfig(),
        backend_manager=manager,
    )

    assert result.result == expected_result
    assert result.diagnostic_category == expected_category
    assert result.result != "NEEDS_TESTS"
    manager.continue_session.assert_not_called()


@patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
@patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
def test_mismatched_dynamic_execution_preserves_persisted_open_gap(mock_build_context, mock_dynamic_check, tmp_path) -> None:
    """Invalid execution evidence cannot mutate the durable gap lifecycle."""
    old_sha = "a" * 40
    head_sha = "b" * 40
    registry = ReviewerSessionRegistry(tmp_path / "reviewer-sessions.json")
    registry.save(
        ReviewerSession(
            repository="owner/repo",
            pr_number=100,
            backend_name="codex",
            backend_type="cli",
            model_name="model",
            session_id="review-session",
            last_head_sha=old_sha,
            test_oracle_gaps=[TestOracleGap(gap_id="gap-1", requirement_id="REQ-001", status="OPEN")],
        )
    )
    mock_build_context.return_value = AdversarialValidationContext(
        repo_name="owner/repo",
        pr_number=100,
        pr_title="Exact head",
        pr_diff="diff content",
        changed_tests=["tests/test_feature.py"],
        issue_context="REQ-001: validate exact head",
        issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="validate exact head")],
    )
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("codex", "cli", "model")
    manager.continue_session.return_value = json.dumps(
        {
            "result": "INCONCLUSIVE",
            "summary": "Need focused evidence",
            "dynamic_check_requested": "tests/test_feature.py::test_head",
            "findings": [],
        }
    )
    mock_dynamic_check.return_value = DynamicCheckExecution(executed_sha=old_sha, verification_error=f"execution-target mismatch: expected {head_sha}, found {old_sha}")

    result = run_adversarial_validation(
        "owner/repo",
        {"number": 100, "head_sha": head_sha},
        AutomationConfig(),
        backend_manager=manager,
        session_registry=registry,
    )

    assert result.result == "ERROR"
    assert [(gap.gap_id, gap.status) for gap in result.test_oracle_gaps] == [("gap-1", "OPEN")]
    assert manager.continue_session.call_count == 1, "invalid evidence must not trigger a reviewer follow-up"
    persisted = registry.get("owner/repo", 100, "codex", "cli", "model")
    assert persisted is not None
    assert [(gap.gap_id, gap.status) for gap in persisted.test_oracle_gaps] == [("gap-1", "OPEN")]


def _demonstrated_finding_with_anchor(anchor_line: object) -> dict[str, object]:
    return {
        "requirement_id": "REQ-001",
        "finding_identity": "state-update-discard",
        "correction_identity": "test-correction",
        "violated_requirement": "Preserve state",
        "evidence_classification": "DEMONSTRATED",
        "reachability": "The public update entry point reaches this branch",
        "required_behavior": "State must be preserved",
        "actual_behavior": "State is discarded",
        "evidence": "src/state.py executes the destructive branch",
        "counterexample": "Given saved state, when update runs, state is discarded while existing tests only cover empty state",
        "anchor_path": "src/state.py",
        "anchor_line": anchor_line,
        "anchor_side": "RIGHT",
        "anchor_start_line": None,
    }


@pytest.mark.parametrize("anchor_line", [1817, "1817"])
def test_review_anchor_accepts_integer_and_normalizes_decimal_string(anchor_line: object) -> None:
    response = json.dumps(
        {
            "result": "NEEDS_FIX",
            "summary": "State loss found",
            "findings": [_demonstrated_finding_with_anchor(anchor_line)],
        }
    )

    result = parse_adversarial_validation_response(response)

    assert result.result == "NEEDS_FIX"
    assert len(result.findings) == 1
    assert result.findings[0].anchor_line == 1817
    assert isinstance(result.findings[0].anchor_line, int)


def test_recovered_changed_file_allows_independently_verified_pass() -> None:
    context = AdversarialValidationContext(
        all_changed_files=["src/state.py"],
        unverified_files=["src/state.py"],
        issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Preserve state")],
    )
    result = AdversarialValidationResult(
        result="PASS",
        requirement_coverage=[RequirementCoverageEntry(requirement_id="REQ-001", status="VERIFIED", evidence="Current-head focused execution")],
        evidence_recovery=[
            EvidenceRecoveryEntry(
                path="src/state.py",
                source="current-PR retrieval",
                status="RECOVERED",
                evidence="Retrieved and inspected the complete current-head file",
                requirement_ids=["REQ-001"],
            )
        ],
    )

    checked = _apply_coverage_and_verdict_precedence(result, context)

    assert checked.result == "PASS"


def test_unavailable_evidence_cannot_contradict_verified_dependent_requirement() -> None:
    context = AdversarialValidationContext(
        unverified_files=["src/state.py"],
        issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Preserve state")],
    )
    result = AdversarialValidationResult(
        result="PASS",
        requirement_coverage=[RequirementCoverageEntry(requirement_id="REQ-001", status="VERIFIED", evidence="Claimed complete")],
        evidence_recovery=[
            EvidenceRecoveryEntry(
                path="src/state.py",
                source="current-PR retrieval",
                status="UNAVAILABLE",
                evidence="Current-head file retrieval failed",
                requirement_ids=["REQ-001"],
            )
        ],
    )

    checked = _apply_coverage_and_verdict_precedence(result, context)

    assert checked.result == "ERROR"
    assert checked.diagnostic_category == "requirement_evidence_claim_mismatch"
    assert checked.diagnostic_reason == ("Correctness-relevant changed-file evidence is unavailable while dependent requirements are marked decided: REQ-001")


def test_absence_only_irrelevance_cannot_discharge_unavailable_path() -> None:
    """REQ-004/REQ-005: an IRRELEVANT classification justified only by missing
    evidence must not discharge coverage or authorize PASS."""
    context = AdversarialValidationContext(
        unverified_files=["src/state.py"],
        issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Preserve state")],
        controller_file_evidence=[FileDiffEvidence(path="src/state.py", patch="", is_complete=False)],
    )
    result = AdversarialValidationResult(
        result="PASS",
        requirement_coverage=[RequirementCoverageEntry(requirement_id="REQ-001", status="VERIFIED", evidence="Claimed complete")],
        evidence_recovery=[
            EvidenceRecoveryEntry(
                path="src/state.py",
                source="current-PR retrieval",
                status="IRRELEVANT",
                evidence="No patch was available, so this path is irrelevant.",
                requirement_ids=["REQ-001"],
            )
        ],
    )

    checked = _apply_coverage_and_verdict_precedence(result, context)

    assert checked.result == "ERROR"
    assert checked.diagnostic_category == "absence_only_irrelevance_rejected"
    assert "src/state.py" in (checked.diagnostic_reason or "")


@pytest.mark.parametrize(
    "evidence",
    [
        "The patch could not be retrieved; therefore this file cannot affect any requirement.",
        "This path is irrelevant.",
        "No patch was available, so this path is irrelevant to this review.",
        "The patch is unavailable; no .gitattributes or other scope evidence was obtained.",
        "The .gitattributes file was not obtained; no independent scope evidence is available.",
        "This is generated code.",
        "Already reviewed.",
        "Verified by no independent evidence.",
    ],
)
def test_absence_only_irrelevance_rejected_regardless_of_phrasing(evidence: str) -> None:
    """The rejection must not be keyed to one fixed sentence or require a
    recognized absence clause to be present at all: a bare assertion of
    irrelevance, with or without extra words, must also be rejected because
    it offers no independent scope basis."""
    context = AdversarialValidationContext(
        unverified_files=["src/state.py"],
        issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Preserve state")],
        controller_file_evidence=[FileDiffEvidence(path="src/state.py", patch="", is_complete=False)],
    )
    result = AdversarialValidationResult(
        result="PASS",
        requirement_coverage=[RequirementCoverageEntry(requirement_id="REQ-001", status="VERIFIED", evidence="Claimed complete")],
        evidence_recovery=[
            EvidenceRecoveryEntry(
                path="src/state.py",
                source="current-PR retrieval",
                status="IRRELEVANT",
                evidence=evidence,
                requirement_ids=["REQ-001"],
            )
        ],
    )

    checked = _apply_coverage_and_verdict_precedence(result, context)

    assert checked.result == "ERROR"
    assert checked.diagnostic_category == "absence_only_irrelevance_rejected"


def test_irrelevance_with_independent_scope_basis_is_accepted() -> None:
    """An IRRELEVANT classification grounded in a concrete, independent scope
    basis (not merely the absence of evidence) remains valid."""
    context = AdversarialValidationContext(
        unverified_files=["src/state.py"],
        issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Preserve state")],
        controller_file_evidence=[FileDiffEvidence(path="src/state.py", patch="", is_complete=False)],
    )
    result = AdversarialValidationResult(
        result="PASS",
        requirement_coverage=[RequirementCoverageEntry(requirement_id="REQ-001", status="VERIFIED", evidence="Claimed complete")],
        evidence_recovery=[
            EvidenceRecoveryEntry(
                path="src/state.py",
                source="current-PR retrieval",
                status="IRRELEVANT",
                evidence="This is a generated lockfile with no reviewable logic, confirmed via the repository's .gitattributes generated-file marker.",
                requirement_ids=["REQ-001"],
            )
        ],
    )

    checked = _apply_coverage_and_verdict_precedence(result, context)

    assert checked.result == "PASS"


def test_irrelevance_with_negated_marker_in_an_earlier_clause_is_still_accepted() -> None:
    """Clause-scoped negation checking must not over-reject: a negated
    mention of a marker in one clause must not poison a genuine, non-negated
    affirmative marker in a later clause of the same explanation."""
    context = AdversarialValidationContext(
        unverified_files=["src/state.py"],
        issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Preserve state")],
        controller_file_evidence=[FileDiffEvidence(path="src/state.py", patch="", is_complete=False)],
    )
    result = AdversarialValidationResult(
        result="PASS",
        requirement_coverage=[RequirementCoverageEntry(requirement_id="REQ-001", status="VERIFIED", evidence="Claimed complete")],
        evidence_recovery=[
            EvidenceRecoveryEntry(
                path="src/state.py",
                source="current-PR retrieval",
                status="IRRELEVANT",
                evidence="No .gitignore rule was needed here; this is a vendored binary asset confirmed via the vendor manifest.",
                requirement_ids=["REQ-001"],
            )
        ],
    )

    checked = _apply_coverage_and_verdict_precedence(result, context)

    assert checked.result == "PASS"


def test_unresolvable_file_count_is_retained_as_diagnostic_alongside_a_demonstrated_finding() -> None:
    """REQ-010: a demonstrated finding correctly wins the top-level verdict
    (NEEDS_FIX) over an unrelated unidentified-file accounting gap, but that
    gap must still be retained diagnostically rather than silently dropped
    once a higher-precedence verdict determines the result."""
    context = AdversarialValidationContext(
        unverified_files=["src/known.py"],
        all_changed_files=["src/known.py", "src/violation.py"],
        issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Preserve state")],
        unresolvable_file_count=1,
    )
    finding = AdversarialValidationFinding(
        requirement_id="REQ-001",
        violated_requirement="Preserve state",
        counterexample="Given state S, when X runs, then state is lost",
        anchor_path="src/violation.py",
    )
    result = AdversarialValidationResult(
        result="NEEDS_FIX",
        summary="A concrete defect was found",
        requirement_coverage=[RequirementCoverageEntry(requirement_id="REQ-001", status="VIOLATED", evidence="Demonstrated defect")],
        evidence_recovery=[
            EvidenceRecoveryEntry(path="src/known.py", source="current-PR retrieval", status="RECOVERED", evidence="complete", requirement_ids=["REQ-001"]),
        ],
        findings=[finding],
    )

    checked = _apply_coverage_and_verdict_precedence(result, context)

    assert checked.result == "NEEDS_FIX"
    assert checked.diagnostic_category == "incomplete_evidence_coverage"
    assert "1" in (checked.diagnostic_reason or "")
    assert "unidentified" in checked.summary.lower() or "unidentified" in (checked.diagnostic_reason or "").lower()


def test_evidence_recovery_parser_enforces_deterministic_budget() -> None:
    attempts = [{"path": f"src/{index}.py", "source": "repository inspection", "status": "UNAVAILABLE", "evidence": "not present", "requirement_ids": ["REQ-001"]} for index in range(301)]

    result = parse_adversarial_validation_response(json.dumps({"result": "INCONCLUSIVE", "findings": [], "evidence_recovery": attempts}))

    assert result.result == "ERROR"
    assert result.diagnostic_category == "schema_error"


def test_evidence_recovery_parser_rejects_duplicate_path_entries() -> None:
    """REQ-004/REQ-005/REQ-007/REQ-010: a path reported with two different
    (contradictory) statuses must be rejected before any verdict, not
    silently resolved by treating any RECOVERED entry as sufficient."""
    duplicated = [
        {"path": "src/one.py", "source": "current-PR retrieval", "status": "RECOVERED", "evidence": "complete src/one.py", "requirement_ids": ["REQ-001"]},
        {"path": "src/one.py", "source": "current-PR retrieval", "status": "UNAVAILABLE", "evidence": "retrieval failed", "requirement_ids": ["REQ-001"]},
    ]

    result = parse_adversarial_validation_response(json.dumps({"result": "PASS", "findings": [], "evidence_recovery": duplicated}))

    assert result.result == "ERROR"
    assert result.diagnostic_category == "schema_error"
    assert "src/one.py" in (result.diagnostic_reason or "")


def test_inconclusive_without_irreducible_gap_is_rejected() -> None:
    context = AdversarialValidationContext(
        all_changed_files=["src/state.py"],
        unverified_files=["src/state.py"],
        issue_requirements=[IssueRequirement(requirement_id="REQ-013", text="Recover decision-critical evidence")],
    )
    parsed = parse_adversarial_validation_response(
        json.dumps(
            {
                "result": "INCONCLUSIVE",
                "summary": "The material file is unavailable",
                "requirement_coverage": [
                    {
                        "requirement_id": "REQ-013",
                        "status": "UNVERIFIED",
                        "evidence": "The supplied manifest omitted src/state.py",
                    }
                ],
                "findings": [],
                "evidence_recovery": [],
                "decision_critical_evidence_gaps": [],
            }
        )
    )

    checked = _apply_coverage_and_verdict_precedence(parsed, context)

    assert checked.result == "ERROR"
    assert checked.diagnostic_category == "inconclusive_without_exhausted_evidence_recovery"
    assert checked.diagnostic_reason == "INCONCLUSIVE requires a decision-critical evidence gap"


def test_inconclusive_behavioral_gap_does_not_require_path_recovery_entry() -> None:
    context = AdversarialValidationContext(
        issue_requirements=[IssueRequirement(requirement_id="REQ-013", text="Preserve runtime behavior")],
    )
    parsed = parse_adversarial_validation_response(
        json.dumps(
            {
                "result": "INCONCLUSIVE",
                "summary": "The focused execution did not exercise the behavior",
                "requirement_coverage": [{"requirement_id": "REQ-013", "status": "UNVERIFIED", "evidence": "The execution selected no matching case"}],
                "findings": [],
                "evidence_recovery": [],
                "decision_critical_evidence_gaps": [
                    {
                        "requirement_id": "REQ-013",
                        "evidence_needed": "An execution that reaches the required transition",
                        "recovery_attempts": ["Focused test exited successfully but selected no matching case"],
                    }
                ],
            }
        )
    )

    checked = _apply_coverage_and_verdict_precedence(parsed, context)

    assert checked.result == "INCONCLUSIVE"
    assert checked.diagnostic_category is None


def test_inconclusive_rejects_recovery_scoped_only_to_verified_requirement() -> None:
    context = AdversarialValidationContext(
        issue_requirements=[
            IssueRequirement(requirement_id="REQ-A", text="Recover state evidence"),
            IssueRequirement(requirement_id="REQ-B", text="Verify audit evidence"),
        ]
    )
    parsed = parse_adversarial_validation_response(
        json.dumps(
            {
                "result": "INCONCLUSIVE",
                "summary": "State evidence is unavailable",
                "requirement_coverage": [
                    {"requirement_id": "REQ-A", "status": "UNVERIFIED", "evidence": "State file omitted"},
                    {"requirement_id": "REQ-B", "status": "VERIFIED", "evidence": "Audit test passed"},
                ],
                "findings": [],
                "evidence_recovery": [
                    {
                        "path": "tests/test_audit.py",
                        "source": "focused execution",
                        "status": "RECOVERED",
                        "evidence": "Audit test passed",
                        "requirement_ids": ["REQ-B"],
                    }
                ],
                "decision_critical_evidence_gaps": [
                    {
                        "requirement_id": "REQ-B",
                        "evidence_needed": "Additional audit output",
                        "recovery_attempts": ["Ran the audit test"],
                    }
                ],
            }
        )
    )

    checked = _apply_coverage_and_verdict_precedence(parsed, context)

    assert checked.result == "ERROR"
    assert checked.diagnostic_category == "inconclusive_evidence_scope_mismatch"
    assert checked.diagnostic_reason == ("requirements without decision-critical gaps: REQ-A; gaps for already-decided requirements: REQ-B")


@pytest.mark.parametrize("anchor_line", ["abc", "0", "-1", 0, -1, 1.5, True])
def test_invalid_review_anchor_returns_structured_schema_error(anchor_line: object) -> None:
    response = json.dumps(
        {
            "result": "NEEDS_FIX",
            "summary": "State loss found",
            "findings": [_demonstrated_finding_with_anchor(anchor_line)],
        }
    )

    result = parse_adversarial_validation_response(response)

    assert result.result == "ERROR"
    assert result.diagnostic_category == "schema_error"
    assert result.diagnostic_reason == "review anchor lines must be positive integers"
    assert result.findings == []


def test_parses_aggregated_change_provenance_clarification() -> None:
    response = json.dumps(
        {
            "result": "INCONCLUSIVE",
            "summary": "Requirements pass, but lockfile provenance is unknown",
            "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "Implementation and test evidence"}],
            "findings": [],
            "unexplained_changes": [
                {
                    "paths": ["uv.lock", "pyproject.toml"],
                    "change_group": "Dependency metadata",
                    "why_unexplained": "No dependency source change establishes why both files changed",
                }
            ],
            "thread_dispositions": [],
        }
    )

    result = parse_adversarial_validation_response(response)

    assert result.result == "INCONCLUSIVE"
    assert result.findings == []
    assert result.requirement_coverage[0].status == "VERIFIED"
    assert result.unexplained_changes == [
        ChangeProvenanceItem(
            paths=["uv.lock", "pyproject.toml"],
            change_group="Dependency metadata",
            why_unexplained="No dependency source change establishes why both files changed",
        )
    ]


def test_change_provenance_thread_requests_classification_without_code_change() -> None:
    body = format_change_provenance_clarification([ChangeProvenanceItem(paths=["uv.lock"], change_group="Lockfile", why_unexplained="Generator input is not evident")])

    assert body.count("Auto-Coder change-provenance clarification") == 1
    assert "intentional and directly required" in body
    assert "generated or mechanically derived" in body
    assert "unrelated or accidental" in body
    assert "not an instruction to change code or create a commit" in body
    assert "auto-coder-review-addressed:v1" in body
    assert "unverified claim" in body


def test_complete_requirements_with_unexplained_changes_becomes_clarification_blocker() -> None:
    parsed = parse_adversarial_validation_response(
        json.dumps(
            {
                "result": "PASS",
                "summary": "The Issue contract is satisfied",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "Focused test and implementation path"}],
                "findings": [],
                "unexplained_changes": [{"paths": ["uv.lock"], "change_group": "Lockfile", "why_unexplained": "Its generating change is unclear"}],
            }
        )
    )
    context = AdversarialValidationContext(
        issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Required behavior")],
        all_changed_files=["uv.lock"],
    )

    result = _apply_coverage_and_verdict_precedence(parsed, context)

    assert result.result == "INCONCLUSIVE"
    assert result.diagnostic_category == "change_provenance_clarification"
    assert result.requirement_coverage[0].status == "VERIFIED"
    assert len(result.unexplained_changes) == 1


@pytest.mark.parametrize(
    ("rationale", "evidence"),
    [
        ("scripts/example.sh was unrelated work accidentally left in the branch", "The implementer identifies the script change as accidental"),
        ("The generated-file claim is contradicted by manual edits", "generated.json changes keys that are absent from generator input and output"),
    ],
)
def test_review_summary_publishes_concrete_still_valid_provenance(rationale: str, evidence: str) -> None:
    result = AdversarialValidationResult(
        result="INCONCLUSIVE",
        summary="Issue requirements remain verified",
        thread_dispositions=[ReviewThreadDisposition(thread_id="provenance-1", status="STILL_VALID", rationale=rationale, evidence=evidence)],
    )

    body = format_adversarial_review_summary(result, "abc123")

    assert "Issue requirements remain verified" in body
    assert "`provenance-1`: STILL_VALID" in body
    assert rationale in body
    assert evidence in body


def test_one_counterexample_compacts_multiple_requirement_perspectives() -> None:
    shared = {
        "finding_identity": "status-handler-lookup-failure",
        "correction_identity": "test-correction",
        "evidence_classification": "DEMONSTRATED",
        "reachability": "The status handler reaches the exception branch",
        "evidence": "handler.py:42 catches and returns",
        "anchor_path": "handler.py",
        "suggested_regression_scenario": "Raise from lookup and assert failed status",
    }
    response = json.dumps(
        {
            "result": "NEEDS_FIX",
            "findings": [
                {
                    **shared,
                    "requirement_id": "REQ-001",
                    "violated_requirement": "Failures propagate",
                    "required_behavior": "Propagate the fatal lookup failure",
                    "actual_behavior": "Returns success",
                    "counterexample": "Given a lookup error, status must propagate failure but returns success",
                },
                {
                    **shared,
                    "requirement_id": "REQ-002",
                    "reachability": "The public status entry point follows the lookup-error handler",
                    "evidence": "The exception branch at handler.py:42 returns before marking failure",
                    "suggested_regression_scenario": "Make lookup raise and verify failure propagation plus FAILED status",
                    "violated_requirement": "Status distinguishes failure",
                    "required_behavior": "Record FAILED structured status",
                    "actual_behavior": "Leaves the previous SUCCESS status",
                    "counterexample": "Given the same lookup error, status must become FAILED but remains SUCCESS",
                },
            ],
        }
    )

    result = parse_adversarial_validation_response(response)

    assert len(result.findings) == 1
    assert result.findings[0].all_requirement_ids == ["REQ-001", "REQ-002"]
    assert "Failures propagate" in result.findings[0].violated_requirement
    assert "Status distinguishes failure" in result.findings[0].violated_requirement
    assert "Propagate the fatal lookup failure" in result.findings[0].required_behavior
    assert "Record FAILED structured status" in result.findings[0].required_behavior
    assert "Returns success" in result.findings[0].actual_behavior
    assert "Leaves the previous SUCCESS status" in result.findings[0].actual_behavior
    assert "must propagate failure" in result.findings[0].counterexample
    assert "must become FAILED" in result.findings[0].counterexample
    assert "status handler reaches" in result.findings[0].reachability
    assert "public status entry point" in result.findings[0].reachability
    assert "handler.py:42 catches" in result.findings[0].evidence
    assert "exception branch at handler.py:42" in result.findings[0].evidence
    assert "Raise from lookup" in result.findings[0].suggested_regression_scenario
    assert "Make lookup raise" in result.findings[0].suggested_regression_scenario


def test_missing_finding_identity_fails_closed_instead_of_under_compacting() -> None:
    shared = {
        "correction_identity": "lookup-failure-propagation",
        "evidence_classification": "DEMONSTRATED",
        "reachability": "The status handler reaches the exception branch",
        "evidence": "handler.py:42 catches and returns",
        "anchor_path": "handler.py",
        "suggested_regression_scenario": "Raise from lookup and assert failed status",
    }
    response = json.dumps(
        {
            "result": "NEEDS_FIX",
            "findings": [
                {
                    **shared,
                    "requirement_id": "REQ-001",
                    "violated_requirement": "Failures propagate",
                    "required_behavior": "Propagate the fatal lookup failure",
                    "actual_behavior": "Returns success",
                    "counterexample": "Given a lookup error, status must propagate failure but returns success",
                },
                {
                    **shared,
                    "requirement_id": "REQ-002",
                    "violated_requirement": "Status distinguishes failure",
                    "required_behavior": "Record FAILED structured status",
                    "actual_behavior": "Leaves the previous SUCCESS status",
                    "counterexample": "Given the same lookup error, status must become FAILED but remains SUCCESS",
                },
            ],
        }
    )

    result = parse_adversarial_validation_response(response)

    assert result.result == "ERROR"
    assert result.diagnostic_category == "schema_error"
    assert result.diagnostic_reason == "DEMONSTRATED finding is missing: finding_identity"
    assert result.findings == []


def test_missing_correction_identity_fails_closed() -> None:
    response = json.dumps(
        {
            "result": "NEEDS_FIX",
            "findings": [
                {
                    "finding_identity": "status-handler-lookup-failure",
                    "requirement_id": "REQ-001",
                    "violated_requirement": "Failures propagate",
                    "evidence_classification": "DEMONSTRATED",
                    "reachability": "The status handler reaches the exception branch",
                    "required_behavior": "Propagate fatal lookup failure",
                    "actual_behavior": "Returns success",
                    "evidence": "handler.py:42 catches and returns",
                    "counterexample": "Given a lookup error, status returns success",
                    "anchor_path": "handler.py",
                }
            ],
        }
    )

    result = parse_adversarial_validation_response(response)

    assert result.result == "ERROR"
    assert result.diagnostic_category == "schema_error"
    assert result.diagnostic_reason == "DEMONSTRATED finding is missing: correction_identity"


def test_materially_different_corrections_are_not_compacted() -> None:
    common = {
        "requirement_ids": ["REQ-001"],
        "finding_identity": "test-finding",
        "correction_identity": "test-correction",
        "violated_requirement": "Failures propagate",
        "evidence_classification": "DEMONSTRATED",
        "reachability": "The handler reaches an exception branch",
        "required_behavior": "Propagate fatal failures",
        "actual_behavior": "Returns success",
        "evidence": "handler.py catches and returns",
        "counterexample": "Given an operation error, the handler returns success and tests omit the error",
        "anchor_path": "handler.py",
    }
    response = json.dumps(
        {
            "result": "NEEDS_FIX",
            "findings": [
                {
                    **common,
                    "correction_identity": "status-failure",
                    "suggested_regression_scenario": "Raise from status lookup and assert FAILED",
                },
                {
                    **common,
                    "correction_identity": "review-retry",
                    "suggested_regression_scenario": "Raise from review lookup and assert retry",
                },
            ],
        }
    )

    result = parse_adversarial_validation_response(response)

    assert len(result.findings) == 2


@pytest.mark.parametrize("contract_field", ["required_behavior", "actual_behavior", "counterexample"])
def test_different_observable_failure_contracts_are_not_compacted(contract_field: str) -> None:
    common = {
        "requirement_ids": ["REQ-001"],
        "finding_identity": "test-finding",
        "correction_identity": "test-correction",
        "violated_requirement": "Operation failures must be reported",
        "evidence_classification": "DEMONSTRATED",
        "reachability": "The same public handler reaches this return",
        "required_behavior": "Return FAILED",
        "actual_behavior": "Returns SUCCESS",
        "evidence": "handler.py:42 returns without propagating",
        "counterexample": "Given a lookup error, the handler returns SUCCESS",
        "anchor_path": "handler.py",
        # Omit suggested_regression_scenario so both receive the same default,
        # matching the dangerous case from AC-005.
    }
    different_contract = dict(common)
    different_contract["correction_identity"] = f"different-{contract_field}"
    different_contract[contract_field] = f"Materially different {contract_field}"
    response = json.dumps({"result": "NEEDS_FIX", "findings": [common, different_contract]})

    result = parse_adversarial_validation_response(response)

    assert len(result.findings) == 2


def test_requirement_coverage_stays_violated_for_grouped_current_finding() -> None:
    context = AdversarialValidationContext(issue_requirements=[IssueRequirement("REQ-001", "Propagate"), IssueRequirement("REQ-002", "Distinguish")])
    result = parse_adversarial_validation_response(
        json.dumps(
            {
                "result": "NEEDS_FIX",
                "requirement_coverage": [
                    {"requirement_id": "REQ-001", "status": "VIOLATED", "evidence": "path B"},
                    {"requirement_id": "REQ-002", "status": "VIOLATED", "evidence": "path B"},
                ],
                "findings": [
                    {
                        "requirement_ids": ["REQ-001", "REQ-002"],
                        "finding_identity": "test-finding",
                        "correction_identity": "test-correction",
                        "violated_requirement": "Failure path B violates both contracts",
                        "evidence_classification": "DEMONSTRATED",
                        "reachability": "entry -> path B",
                        "required_behavior": "report failure distinctly",
                        "actual_behavior": "reports success",
                        "evidence": "path_b.py:10",
                        "counterexample": "Given failure B, when invoked, failure is required, but success occurs, and tests omit B",
                        "anchor_path": "path_b.py",
                    }
                ],
                "thread_dispositions": [{"thread_id": "path-a", "status": "ADDRESSED", "rationale": "A is fixed", "evidence": "path_a.py now propagates"}],
            }
        )
    )

    checked = _apply_coverage_and_verdict_precedence(result, context)

    assert checked.result == "NEEDS_FIX"
    assert [entry.status for entry in checked.requirement_coverage] == ["VIOLATED", "VIOLATED"]
    assert checked.thread_dispositions[0].status == "ADDRESSED"


class TestExtractChangedTestFiles:
    """Test extraction of test files from unified git diffs."""

    def test_extract_python_test_files(self):
        diff = """diff --git a/src/auto_coder/main.py b/src/auto_coder/main.py
--- a/src/auto_coder/main.py
+++ b/src/auto_coder/main.py
@@ -1,3 +1,4 @@
+print('hello')
diff --git a/tests/test_main.py b/tests/test_main.py
new file mode 100644
--- /dev/null
+++ b/tests/test_main.py
@@ -0,0 +1,5 @@
+def test_something():
+    assert True
diff --git a/src/service_test.py b/src/service_test.py
--- a/src/service_test.py
+++ b/src/service_test.py
@@ -10,3 +10,4 @@
"""
        test_files = extract_changed_test_files(diff)
        assert "tests/test_main.py" in test_files
        assert "src/service_test.py" in test_files
        assert "src/auto_coder/main.py" not in test_files

    def test_empty_diff(self):
        assert extract_changed_test_files("") == []
        assert extract_all_changed_files("") == []

    def test_git_quoted_utf8_path_is_decoded_into_complete_manifest(self):
        quoted_diff = r'diff --git "a/src/\346\227\245\346\234\254.py" "b/src/\346\227\245\346\234\254.py"' "\n" r'--- "a/src/\346\227\245\346\234\254.py"' "\n" r'+++ "b/src/\346\227\245\346\234\254.py"' "\n" "+changed = True\n"

        assert extract_all_changed_files(quoted_diff) == ["src/日本.py"]

    def test_issue_requirements_receive_stable_machine_checkable_ids(self):
        requirements = extract_issue_requirements("Issue Description:\nR1: Persist state.\nR2: Emit an audit event.")

        assert [requirement.text for requirement in requirements] == ["R1: Persist state.", "R2: Emit an audit event."]
        assert requirements[0].requirement_id.startswith("REQ-001-")
        assert requirements[1].requirement_id.startswith("REQ-002-")

    def test_explicit_contract_uses_only_requirements_section(self):
        issue = VerifiedIssueOracle(
            number=1591,
            body="## Context\nBackground only.\n### Requirements\n- REQ-001: Preserve IDs.\nREQ-002: Preserve Origin: #12/REQ-007\n## Acceptance Scenarios\nREQ-999: Not normative.",
        )

        manifest = build_issue_requirement_manifest(IssueOracleResolution(issues=(issue,)))

        assert manifest.mode == "explicit-contract"
        assert manifest.error is None
        assert [(item.requirement_id, item.text) for item in manifest.requirements] == [
            ("#1591/REQ-001", "Preserve IDs."),
            ("#1591/REQ-002", "Preserve Origin: #12/REQ-007"),
        ]

    def test_explicit_contract_accepts_backticked_requirement_labels(self):
        issue = VerifiedIssueOracle(
            number=1588,
            body=("## Requirements\n" "- `REQ-001:` Classify only materially relevant unspecified policy choices.\n" "* `REQ-002`: Do not invent policy.\n" "1. `REQ-003:` Keep gaps separate from findings."),
        )

        manifest = build_issue_requirement_manifest(IssueOracleResolution(issues=(issue,)))

        assert manifest.error is None
        assert [(item.requirement_id, item.text) for item in manifest.requirements] == [
            ("#1588/REQ-001", "Classify only materially relevant unspecified policy choices."),
            ("#1588/REQ-002", "Do not invent policy."),
            ("#1588/REQ-003", "Keep gaps separate from findings."),
        ]

    @pytest.mark.parametrize("extra_line", ["```", "    code example", "continuation text", "- [ ] task prose"])
    def test_explicit_contract_keeps_line_oriented_semantics_at_adversarial_boundary(self, extra_line):
        issue = VerifiedIssueOracle(number=1726, title="Line grammar", body=f"## Requirements\nREQ-001: Valid.\n{extra_line}")

        manifest = build_issue_requirement_manifest(IssueOracleResolution(issues=(issue,)))

        assert manifest.mode == "explicit-contract"
        assert manifest.requirements == []
        assert "malformed entries" in (manifest.error or "")

    def test_duplicate_explicit_ids_across_issues_are_issue_qualified(self):
        issues = (
            VerifiedIssueOracle(number=101, body="## Requirements\nREQ-001: First contract."),
            VerifiedIssueOracle(number=102, body="###### Requirements\n* REQ-001: Second contract."),
        )

        manifest = build_issue_requirement_manifest(IssueOracleResolution(issues=issues))

        assert [item.requirement_id for item in manifest.requirements] == ["#101/REQ-001", "#102/REQ-001"]

    @pytest.mark.parametrize(
        "body, diagnostic",
        [
            ("## Requirements\nREQ-001: One.\nREQ-001: Again.", "duplicate IDs"),
            ("## Requirements\nMust do something.", "malformed entries"),
            ("## Requirements\n\n## Context\nNothing", "no valid REQ-NNN entries"),
        ],
    )
    def test_invalid_explicit_contract_fails_closed_without_legacy_fallback(self, body, diagnostic):
        manifest = build_issue_requirement_manifest(IssueOracleResolution(issues=(VerifiedIssueOracle(number=7, body=body),)))

        assert manifest.requirements == []
        assert manifest.mode == "explicit-contract"
        assert diagnostic in (manifest.error or "")

    def test_legacy_manifest_extracts_direct_issue_body_only(self):
        issue = VerifiedIssueOracle(number=8, body="Context line.\nRequired behavior.")

        manifest = build_issue_requirement_manifest(IssueOracleResolution(issues=(issue,)))

        assert manifest.mode == "legacy-extraction"
        assert [item.text for item in manifest.requirements] == ["Context line.", "Required behavior."]


class TestParseAdversarialValidationResponse:
    """Test parsing of strong-model validation output."""

    def test_parse_json_pass(self):
        json_resp = """```json
{
  "result": "PASS",
  "summary": "All acceptance criteria verified against implementation.",
  "dynamic_check_requested": null,
  "findings": []
}
```"""
        result = parse_adversarial_validation_response(json_resp)
        assert result.is_pass
        assert not result.needs_fix
        assert result.result == "PASS"
        assert "All acceptance criteria" in result.summary
        assert len(result.findings) == 0

    def test_parse_json_needs_fix(self):
        json_resp = """```json
{
  "result": "NEEDS_FIX",
  "summary": "Found 1 subtle specification violation in edge case handling.",
  "findings": [
    {
      "finding_identity": "test-finding",
      "correction_identity": "test-correction",
      "violated_requirement": "State must be persisted before event dispatch",
      "requirement_id": "REQ-001-test",
      "evidence_classification": "DEMONSTRATED",
      "reachability": "The public save endpoint calls persist_state and then dispatch_event on this branch",
      "required_behavior": "Persist state before dispatching the event",
      "actual_behavior": "dispatch_event runs before persist_state",
      "evidence": "The supplied service patch shows the calls in the conflicting order",
      "counterexample": "Given state S, when action A occurs, then specification requires R, but implementation produces X, and tests pass because mock ignores order",
      "test_gap": "Current unit tests assert both calls happen but not the order",
      "suggested_regression_scenario": "Test state persistence timestamp is strictly before dispatch timestamp",
      "anchor_path": "src/state.py"
    }
  ]
}
```"""
        result = parse_adversarial_validation_response(json_resp)
        assert result.needs_fix
        assert not result.is_pass
        assert result.result == "NEEDS_FIX"
        assert len(result.findings) == 1
        finding = result.findings[0]
        assert finding.violated_requirement == "State must be persisted before event dispatch"
        assert "Given state S" in finding.counterexample
        assert "assert both calls happen" in finding.test_gap
        assert "strictly before" in finding.suggested_regression_scenario
        assert finding.anchor_path == "src/state.py"
        assert finding.anchor_line is None
        assert finding.anchor_side == "RIGHT"

    def test_unverified_finding_cannot_be_repromoted_by_needs_fix_label(self):
        response = """{
  "result": "NEEDS_FIX",
  "summary": "Caching may expose stale state if an assumed call path exists",
  "dynamic_check_requested": "tests/test_cache.py::test_production_entry_point",
  "findings": [
    {
      "finding_identity": "test-finding",
      "correction_identity": "test-correction",
      "violated_requirement": "REQ-001 requires fresh state",
      "evidence_classification": "UNVERIFIED",
      "counterexample": "A theoretical stale-cache path"
    }
  ]
}"""

        result = parse_adversarial_validation_response(response)

        assert result.result == "INCONCLUSIVE"
        assert result.is_blocked
        assert not result.needs_fix
        assert result.findings == []
        assert result.dynamic_check_requested == "tests/test_cache.py::test_production_entry_point"

    def test_unverified_finding_prevents_contradictory_pass(self):
        response = """{
  "result": "PASS",
  "summary": "The implementation appears correct, but one material path is unverified",
  "findings": [{
    "requirement_id": "REQ-001-test",
    "finding_identity": "test-finding",
    "correction_identity": "test-correction",
      "violated_requirement": "REQ-001 requires fresh state",
    "evidence_classification": "UNVERIFIED",
    "counterexample": "A suspected stale-cache path"
  }]
}"""

        result = parse_adversarial_validation_response(response)

        assert result.result == "INCONCLUSIVE"
        assert result.findings == []
        assert result.is_blocked

    @pytest.mark.parametrize(
        "missing_field",
        ["reachability", "required_behavior", "actual_behavior", "evidence"],
    )
    def test_demonstrated_finding_requires_complete_reachability_evidence(self, missing_field):
        finding = {
            "finding_identity": "test-finding",
            "correction_identity": "test-correction",
            "violated_requirement": "REQ-001 requires rejection",
            "requirement_id": "REQ-001-test",
            "evidence_classification": "DEMONSTRATED",
            "reachability": "POST /items reaches validate on input S",
            "required_behavior": "Reject S",
            "actual_behavior": "Return success for S",
            "evidence": "The supplied branch returns True",
            "counterexample": "Given S, POST /items must reject but returns success",
        }
        del finding[missing_field]

        result = parse_adversarial_validation_response(json.dumps({"result": "NEEDS_FIX", "findings": [finding]}))

        assert result.result == "ERROR"
        assert result.diagnostic_category == "schema_error"
        assert missing_field in (result.diagnostic_reason or "")

    def test_inconclusive_test_gap_is_not_normalized_to_needs_fix(self):
        response = """{
  "result": "INCONCLUSIVE",
  "summary": "One file was unavailable, but a required test category is absent",
  "findings": [
    {
      "finding_identity": "test-finding",
      "correction_identity": "test-correction",
      "violated_requirement": "The Issue requires an HTTP-level regression test",
      "evidence_classification": "UNVERIFIED",
      "counterexample": "Given the complete test manifest, when coverage is inspected, then the specification requires an HTTP test, but only a service test exists, and current tests pass because they never cross the HTTP boundary",
      "test_gap": "No changed HTTP or E2E test is present",
      "suggested_regression_scenario": "Exercise diagnosis and apply through the HTTP connector"
    }
  ]
}"""

        result = parse_adversarial_validation_response(response)

        assert result.result == "INCONCLUSIVE"
        assert not result.needs_fix
        assert result.findings == []

    def test_parse_bare_json(self):
        json_resp = '{"result": "PASS", "summary": "Looks good", "findings": []}'
        result = parse_adversarial_validation_response(json_resp)
        assert result.is_pass
        assert result.summary == "Looks good"

    def test_parse_concrete_findings_override_contradictory_pass_label(self):
        """A valid counterexample must survive a contradictory top-level PASS."""
        json_resp = """{
  "result": "PASS",
  "summary": "Says pass but listed a bug",
  "findings": [
    {
      "finding_identity": "test-finding",
      "correction_identity": "test-correction",
      "violated_requirement": "Spec requirement R",
          "requirement_id": "REQ-001-test",
      "evidence_classification": "DEMONSTRATED",
          "reachability": "The public handler reaches branch B for state S",
          "required_behavior": "Produce R",
          "actual_behavior": "Produce X",
          "evidence": "The supplied handler patch returns X from branch B",
      "counterexample": "Given state S, produces X",
      "test_gap": "Gap G",
      "suggested_regression_scenario": "Scenario T",
      "anchor_path": "src/feature.py"
    }
  ]
}"""
        result = parse_adversarial_validation_response(json_resp)
        assert not result.is_pass
        assert result.needs_fix
        assert result.result == "NEEDS_FIX"
        assert len(result.findings) == 1
        assert result.raw_response == json_resp

    def test_parse_malformed_findings_with_empty_dict_fails_closed_to_error(self):
        """Malformed findings containing empty dict must fail closed to ERROR."""
        json_resp = """{
  "result": "PASS",
  "findings": [{}]
}"""
        result = parse_adversarial_validation_response(json_resp)
        assert not result.is_pass
        assert result.is_blocked
        assert result.result == "ERROR"

    def test_parse_malformed_findings_with_numbers_fails_closed_to_error(self):
        """Malformed findings containing non-dict items must fail closed to ERROR."""
        json_resp = """{
  "result": "PASS",
  "findings": [123]
}"""
        result = parse_adversarial_validation_response(json_resp)
        assert not result.is_pass
        assert result.is_blocked
        assert result.result == "ERROR"

    def test_parse_needs_fix_missing_counterexample_fails_closed_to_error(self):
        """NEEDS_FIX without required concrete counterexample must NOT synthesize fake counterexample, fails closed to ERROR."""
        json_resp = """{
  "result": "NEEDS_FIX",
  "findings": [
    {"finding_identity": "test-finding",
    "correction_identity": "test-correction",
      "violated_requirement": "Maybe caching is wrong"}
  ]
}"""
        result = parse_adversarial_validation_response(json_resp)
        assert not result.is_pass
        assert result.is_blocked
        assert result.result == "ERROR"

    def test_parse_text_fallback_needs_fix_fails_closed_without_evidence_schema(self):
        text_resp = """RESULT: NEEDS_FIX
VIOLATED_REQUIREMENT: User session must expire after 2 hours
COUNTEREXAMPLE: Given state S, when token is 3 hours old, then specification requires logout, but current implementation accepts it because timestamp is checked against local time instead of UTC
TEST_GAP: Tests mock datetime.now() with UTC timezone directly
SUGGESTED_REGRESSION_SCENARIO: Assert token expiration with timezone offset differences
"""
        result = parse_adversarial_validation_response(text_resp)
        assert result.result == "ERROR"
        assert not result.needs_fix
        assert result.findings == []

    def test_parse_text_concrete_finding_overrides_pass(self):
        """Legacy text cannot assert the demonstrated fields required to block."""
        text_resp = """RESULT: PASS
VIOLATED_REQUIREMENT: User session must expire after 2 hours
COUNTEREXAMPLE: Given state S, produces invalid token
"""
        result = parse_adversarial_validation_response(text_resp)
        assert not result.is_pass
        assert not result.needs_fix
        assert result.result == "ERROR"

    def test_parse_text_concrete_finding_overrides_blocked(self):
        text_resp = """RESULT: BLOCKED
VIOLATED_REQUIREMENT: Audit events must be persisted
COUNTEREXAMPLE: Given state S, when save succeeds but audit delivery is unavailable, then the specification requires a durable event, but the implementation drops it, and tests pass because delivery is mocked
TEST_GAP: No test covers unavailable audit delivery
SUGGESTED_REGRESSION_SCENARIO: Persist an event while delivery is offline
"""

        result = parse_adversarial_validation_response(text_resp)

        assert result.result == "BLOCKED"
        assert not result.needs_fix
        assert result.findings == []

    def test_parse_empty_response_fails_closed_to_error(self):
        """Empty response must fail closed to ERROR and block merge."""
        result = parse_adversarial_validation_response("")
        assert not result.is_pass
        assert result.is_blocked
        assert result.result == "ERROR"
        assert result.diagnostic_category == "empty_response"
        assert "no non-whitespace content" in (result.diagnostic_reason or "")
        assert result.raw_response == ""

    def test_parse_malformed_response_fails_closed_to_error(self):
        """Unparseable/corrupted response must fail closed to ERROR."""
        result = parse_adversarial_validation_response("Just random chatter with no valid JSON or RESULT header.")
        assert not result.is_pass
        assert result.is_blocked
        assert result.result == "ERROR"
        assert result.diagnostic_category == "unrecognized_format"
        assert result.raw_response == "Just random chatter with no valid JSON or RESULT header."

    def test_parse_invalid_json_reports_syntax_location_and_fails_closed(self):
        response = '{"result": "PASS", "findings": [}'
        result = parse_adversarial_validation_response(response)

        assert result.result == "ERROR"
        assert result.is_blocked
        assert result.diagnostic_category == "json_parse_error"
        assert "line 1" in (result.diagnostic_reason or "")
        assert result.raw_response == response

    def test_parse_valid_json_with_invalid_schema_reports_schema_reason(self):
        response = '{"result": "PASS", "findings": "none"}'
        result = parse_adversarial_validation_response(response)

        assert result.result == "ERROR"
        assert result.is_blocked
        assert result.diagnostic_category == "schema_error"
        assert result.diagnostic_reason == "findings must be a list, got str"
        assert result.raw_response == response

    def test_parse_codex_jsonl_uses_final_agent_message_and_preserves_event_stream(self):
        final_message = '{"result":"PASS","summary":"All requirements verified","findings":[]}'
        response = "\n".join(
            [
                '{"type":"thread.started","thread_id":"thread-1"}',
                '{"type":"turn.started"}',
                '{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"Reviewing the change."}}',
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "item_1", "type": "agent_message", "text": final_message},
                    }
                ),
                '{"type":"turn.completed"}',
            ]
        )

        result = parse_adversarial_validation_response(response)

        assert result.is_pass
        assert result.summary == "All requirements verified"
        assert result.raw_response == response

    def test_parse_claude_jsonl_uses_terminal_result_and_preserves_event_stream(self):
        final_message = '{"result":"PASS","summary":"All requirements verified","findings":[]}'
        response = "\n".join(
            [
                '{"type":"system","subtype":"init","session_id":"session-1"}',
                '{"type":"rate_limit_event","rate_limit_info":{"status":"allowed"}}',
                '{"type":"assistant","message":{"content":[{"type":"text","text":"Reviewing"}]}}',
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": final_message,
                        "session_id": "session-1",
                    }
                ),
            ]
        )

        result = parse_adversarial_validation_response(response)

        assert result.is_pass
        assert result.summary == "All requirements verified"
        assert result.raw_response == response

    def test_parse_claude_jsonl_failed_terminal_result_fails_closed(self):
        response = "\n".join(
            [
                '{"type":"system","subtype":"init","session_id":"session-1"}',
                '{"type":"result","subtype":"error_during_execution","is_error":true}',
            ]
        )

        result = parse_adversarial_validation_response(response)

        assert result.result == "ERROR"
        assert result.diagnostic_category == "cli_event_stream_error"
        assert "failed terminal result error_during_execution" in (result.diagnostic_reason or "")

    def test_parse_claude_jsonl_without_terminal_result_fails_closed(self):
        response = "\n".join(
            [
                '{"type":"system","subtype":"init","session_id":"session-1"}',
                '{"type":"assistant","message":{"content":[]}}',
            ]
        )

        result = parse_adversarial_validation_response(response)

        assert result.result == "ERROR"
        assert result.diagnostic_category == "cli_event_stream_error"
        assert result.diagnostic_reason == "Claude event stream contained no terminal result"

    def test_parse_codex_jsonl_with_non_json_contamination_fails_closed(self):
        response = "\n".join(
            [
                '{"type":"thread.started","thread_id":"thread-1"}',
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_0",
                            "type": "agent_message",
                            "text": '{"result":"PASS","findings":[]}',
                        },
                    }
                ),
                "unexpected stderr warning",
            ]
        )

        result = parse_adversarial_validation_response(response)

        assert result.result == "ERROR"
        assert result.is_blocked
        assert result.diagnostic_category == "cli_event_stream_error"
        assert "non-JSON content" in (result.diagnostic_reason or "")
        assert result.raw_response == response

    @pytest.mark.parametrize(
        ("event_line", "expected_reason"),
        [
            ('{"type":"turn.completed"}', "no completed agent message"),
            ('{"type":"turn.failed","error":{"message":"sandbox unavailable"}}', "turn.failed"),
        ],
    )
    def test_parse_incomplete_or_failed_codex_jsonl_fails_closed(self, event_line, expected_reason):
        response = "\n".join(['{"type":"thread.started","thread_id":"thread-1"}', event_line])

        result = parse_adversarial_validation_response(response)

        assert result.result == "ERROR"
        assert result.is_blocked
        assert result.diagnostic_category == "cli_event_stream_error"
        assert expected_reason in (result.diagnostic_reason or "")
        assert result.raw_response == response


class TestBuildAdversarialValidationContext:
    """Test gathering of context for adversarial validation."""

    def test_build_context(self):
        mock_client = MagicMock()
        mock_client.get_pr_diff.return_value = "diff --git a/tests/test_x.py b/tests/test_x.py\n+++ b/tests/test_x.py"
        mock_client.get_pr_changed_file_count.return_value = 1
        mock_issue = MagicMock(spec=["title", "body"])
        mock_issue.title = "Add rate limiting"
        mock_issue.body = "Specification: Limit to 100 req/min. Acceptance Criteria: Return 429 when exceeded."
        mock_client.get_issue.return_value = mock_issue
        mock_client.get_parent_issue_details.return_value = None

        config = AutomationConfig()
        pr_data = {
            "number": 42,
            "title": "Implement rate limiting",
            "body": "Fixes #10",
        }

        context = build_adversarial_validation_context("owner/repo", pr_data, config, github_client=mock_client)
        assert context.pr_number == 42
        assert context.pr_title == "Implement rate limiting"
        assert "tests/test_x.py" in context.changed_tests
        assert "Linked Issue #10" in context.issue_context
        assert not context.is_diff_truncated

    def test_build_context_supplies_complete_evidence_for_diff_far_beyond_former_budget(self):
        """A diff far larger than the old MAX_PR_DIFF_SIZE*3 budget must not be truncated (REQ-001, REQ-002)."""
        mock_client = MagicMock()
        huge_diff = "diff --git a/file1.py b/file1.py\n+++ b/file1.py\n" + ("+" + "a" * 100 + "\n") * 500 + "diff --git a/file_late.py b/file_late.py\n+++ b/file_late.py\n+late_line\n"
        mock_client.get_pr_diff.return_value = huge_diff
        mock_client.get_pr_changed_file_count.return_value = 2
        mock_issue = MagicMock(spec=["title", "body"])
        mock_issue.title = "Big change"
        mock_issue.body = "Spec details"
        mock_client.get_issue.return_value = mock_issue
        mock_client.get_parent_issue_details.return_value = None

        config = AutomationConfig()
        config.MAX_PR_DIFF_SIZE = 100  # far smaller than the diff; must no longer bound evidence
        pr_data = {"number": 99, "title": "Big PR", "body": "Fixes #10"}

        context = build_adversarial_validation_context("owner/repo", pr_data, config, github_client=mock_client)
        assert not context.is_diff_truncated
        assert "COVERAGE INCOMPLETE" not in context.pr_diff
        assert not context.unverified_files
        assert "### Changed file: file1.py" in context.pr_diff
        assert "+" + "a" * 100 in context.pr_diff
        assert "### Changed file: file_late.py" in context.pr_diff
        assert "+late_line" in context.pr_diff
        assert "file_late.py" in context.all_changed_files
        assert "file1.py" in context.all_changed_files

    @pytest.mark.parametrize("editable", [False, True])
    def test_rendered_prompt_preserves_early_and_late_file_patches_in_full(self, editable):
        """Neither an oversized early patch nor a later material file may be locally dropped (REQ-001, REQ-002)."""
        mock_client = MagicMock()
        diff_prefix = "diff --git a/src/early.py b/src/early.py\n+++ b/src/early.py\n" + ("+early_line\n" * 200)
        diff_suffix = "diff --git a/src/late_secret_feature.py b/src/late_secret_feature.py\n+++ b/src/late_secret_feature.py\n+late_line\n"
        huge_diff = diff_prefix + diff_suffix

        mock_client.get_pr_diff.return_value = huge_diff
        mock_client.get_pr_changed_file_count.return_value = 2
        mock_issue = MagicMock(spec=["title", "body"])
        mock_issue.title = "Complex feature"
        mock_issue.body = "Spec: Must handle late secret feature."
        mock_client.get_issue.return_value = mock_issue
        mock_client.get_parent_issue_details.return_value = None

        config = AutomationConfig()
        config.MAX_PR_DIFF_SIZE = 200
        pr_data = {"number": 100, "title": "Complex PR", "body": "Fixes #10"}

        context = build_adversarial_validation_context("owner/repo", pr_data, config, github_client=mock_client)
        assert context.has_complete_file_coverage

        changed_tests_str = "\n".join(f"- {t}" for t in context.changed_tests) if context.changed_tests else "(No test files detected in diff)"
        rendered_prompt = render_prompt(
            "pr.adversarial_validation",
            review_permissions=render_prompt("pr.editable_review_permissions" if editable else "pr.read_only_review_permissions", include_header=False),
            review_policy=render_prompt("pr.adversarial_validation_initial_review"),
            repo_name="owner/repo",
            pr_number=100,
            pr_title=context.pr_title,
            pr_body=context.pr_body,
            pr_diff=context.pr_diff,
            linked_issues_context=context.issue_context,
            changed_tests=changed_tests_str,
            changed_files="\n".join(f"- {path}" for path in context.all_changed_files),
            coverage_status="COMPLETE: every changed file has complete patch evidence.",
            requirement_manifest="\n".join(f"- {item.requirement_id}: {item.text}" for item in context.issue_requirements),
        )

        assert "Complete Changed-File Manifest" in rendered_prompt
        if editable:
            assert "permits edits in its private PR review workspace" in rendered_prompt
            assert "independent review and CI for the new candidate before merge" in rendered_prompt
            assert "Before any retained edit" in rendered_prompt
            assert "stop with PASS and no source edits" in rendered_prompt
            assert "optional test expansion" in rendered_prompt
            assert "admitted pre-edit" in rendered_prompt
            assert "finding and NEEDS_TESTS for a material test-oracle gap" in rendered_prompt
            assert "strictly read-only" not in rendered_prompt
        else:
            assert "This invocation is strictly read-only" in rendered_prompt
            assert "Request any necessary dynamic check through" in rendered_prompt
            assert "Before any retained edit" not in rendered_prompt
        assert "$review_permissions" not in rendered_prompt
        assert "src/early.py" in rendered_prompt
        assert "+early_line" in rendered_prompt
        assert "src/late_secret_feature.py" in rendered_prompt
        assert "+late_line" in rendered_prompt
        assert rendered_prompt.count("Coverage: COMPLETE") == 2

    def test_all_files_receive_complete_untruncated_patch_evidence(self):
        """No file is ever locally omitted or shortened regardless of aggregate size (REQ-001, REQ-002)."""
        huge_patch = "diff --git a/generated.txt b/generated.txt\n+++ b/generated.txt\n" + "+generated\n" * 1000
        security_patch = "diff --git a/src/security.py b/src/security.py\n+++ b/src/security.py\n+reject_unsafe_input()\n"
        test_patch = "diff --git a/tests/test_security.py b/tests/test_security.py\n+++ b/tests/test_security.py\n+assert_rejected()\n"

        evidence, unverified = build_file_aware_diff(huge_patch + security_patch + test_patch)

        assert not unverified
        assert "### Changed file: generated.txt" in evidence
        assert evidence.count("+generated\n") == 1000
        assert "### Changed file: src/security.py" in evidence
        assert "+reject_unsafe_input()" in evidence
        assert "### Changed file: tests/test_security.py" in evidence
        assert "+assert_rejected()" in evidence

    def test_quoted_path_and_normal_file_both_receive_complete_evidence(self):
        quoted_patch = r'diff --git "a/src/\346\227\245\346\234\254.py" "b/src/\346\227\245\346\234\254.py"' "\n" r'--- "a/src/\346\227\245\346\234\254.py"' "\n" r'+++ "b/src/\346\227\245\346\234\254.py"' "\n" + "+quoted_change\n" * 100
        normal_patch = "diff --git a/src/normal.py b/src/normal.py\n+++ b/src/normal.py\n+normal_change\n"

        evidence, unverified = build_file_aware_diff(quoted_patch + normal_patch)

        assert not unverified
        assert "COVERAGE INCOMPLETE" not in evidence
        assert "### Changed file: src/normal.py" in evidence
        assert "+normal_change" in evidence
        assert "### Changed file: src/日本.py" in evidence
        assert evidence.count("+quoted_change\n") == 100

    def test_many_file_evidence_has_no_local_size_bound(self):
        patches = []
        for index in range(100):
            path = f"src/generated/component_{index:03d}_with_a_descriptive_name.py"
            patches.append(f"diff --git a/{path} b/{path}\n+++ b/{path}\n+value_{index} = True\n")

        raw_diff = "".join(patches)
        evidence, unverified = build_file_aware_diff(raw_diff)

        assert not unverified
        assert "COVERAGE INCOMPLETE" not in evidence
        assert len(evidence) > 6000
        for index in range(100):
            assert f"+value_{index} = True" in evidence

    def test_authoritative_301_file_count_requires_human_review(self):
        mock_client = MagicMock()
        visible_files = [f"src/file_{index:03d}.py" for index in range(300)]
        raw_diff = "".join(f"diff --git a/{path} b/{path}\n+++ b/{path}\n+changed = True\n" for path in visible_files)
        mock_client.get_pr_diff.return_value = raw_diff
        mock_client.get_pr_changed_file_count.return_value = 301
        mock_issue = MagicMock(spec=["title", "body"])
        mock_issue.title = "Large PR requirement"
        mock_issue.body = "The hidden test file is material."
        mock_client.get_issue.return_value = mock_issue
        mock_client.get_parent_issue_details.return_value = None

        context = build_adversarial_validation_context(
            "owner/repo",
            {"number": 301, "title": "Large PR", "body": "Fixes #10"},
            AutomationConfig(),
            github_client=mock_client,
        )

        assert len(context.all_changed_files) == 300
        assert context.requires_human_review

    def test_authoritative_changed_file_count_failure_is_recorded(self):
        mock_client = MagicMock()
        mock_client.get_pr_diff.return_value = "diff --git a/src/main.py b/src/main.py\n+++ b/src/main.py\n+changed = True\n"
        mock_client.get_pr_changed_file_count.side_effect = RuntimeError("count unavailable")
        mock_issue = MagicMock(spec=["title", "body"])
        mock_issue.title = "Count requirement"
        mock_issue.body = "The changed-file count must be authoritative."
        mock_client.get_issue.return_value = mock_issue
        mock_client.get_parent_issue_details.return_value = None

        context = build_adversarial_validation_context(
            "owner/repo",
            {"number": 302, "title": "Count failure", "body": "Fixes #10"},
            AutomationConfig(),
            github_client=mock_client,
        )

        assert context.evidence_retrieval_error == "Authoritative changed-file count retrieval failed: count unavailable"
        assert not context.requires_human_review

    def test_bypass_cache_uses_genuinely_cache_bypassing_retrieval(self):
        """REQ-002/REQ-011/REQ-012: reconfirming a validation snapshot must
        reconfirm the live diff and Issue Requirement manifest through
        genuinely cache-bypassing retrieval, not whatever a general-purpose
        HTTP cache happens to still be serving locally."""

        class FakeClient:
            def get_pr_diff(self, repo_name, pr_number):
                return "diff --git a/src/main.py b/src/main.py\n+++ b/src/main.py\n+cached = True\n"

            def get_pr_diff_strict(self, repo_name, pr_number):
                return "diff --git a/src/main.py b/src/main.py\n+++ b/src/main.py\n+fresh = True\n"

            def get_pr_changed_file_count(self, repo_name, pr_number):
                return 1

            def get_pr_changed_file_count_strict(self, repo_name, pr_number):
                return 1

            def get_pr_changed_files(self, repo_name, pr_number):
                raise AssertionError("changed-file listing is not needed once the diff already covers every file")

            def get_pr_changed_files_strict(self, repo_name, pr_number):
                raise AssertionError("changed-file listing is not needed once the diff already covers every file")

            def get_issue_strict(self, repo_name, issue_number):
                return {"title": "Spec", "body": "Cached authoritative requirement text", "pull_request": None}

            def get_issue_dispatch_snapshot_strict(self, repo_name, issue_number):
                return {"title": "Spec", "body": "Fresh authoritative requirement text", "pull_request": None}

            def get_parent_issue_details(self, repo_name, issue_number):
                return None

            def get_parent_issue_details_strict(self, repo_name, issue_number):
                return None

        client = FakeClient()
        pr_data = {"number": 42, "title": "Implement feature", "body": "Fixes #10"}

        cached_context = build_adversarial_validation_context("owner/repo", pr_data, AutomationConfig(), github_client=client, bypass_cache=False)
        fresh_context = build_adversarial_validation_context("owner/repo", pr_data, AutomationConfig(), github_client=client, bypass_cache=True)

        assert "+cached = True" in cached_context.pr_diff
        assert "+fresh = True" in fresh_context.pr_diff
        assert "Cached authoritative requirement text" in cached_context.issue_context
        assert "Fresh authoritative requirement text" in fresh_context.issue_context
        assert fresh_context.validation_snapshot != cached_context.validation_snapshot

    def test_parent_context_outage_only_blocks_explicit_complete_input_comparison(self):
        """Background prose availability must not change child/diff snapshot rules."""
        from auto_coder.adversarial_validator import validation_snapshot_is_current
        from auto_coder.github_request_governor import GitHubRequestDeferred
        from auto_coder.util.github_request_outcome import GitHubRequestContext

        request = GitHubRequestContext("parent-context", "read-one", "pr-validation", "https://api.github.com", "GET", "read", "/repos/{owner}/{repo}/issues/{number}/parent")
        outage = GitHubRequestDeferred(request, "rate_limit_cooldown", 4000000000.0)

        class ParentUnavailableClient:
            parent_unavailable = False
            strict_parent_calls = 0
            issue_body = "## Requirements\nREQ-001: Preserve the value."

            def get_pr_diff(self, repo_name, pr_number):
                return "diff --git a/src/main.py b/src/main.py\n+++ b/src/main.py\n+value = True\n"

            get_pr_diff_strict = get_pr_diff

            def get_pr_changed_file_count(self, repo_name, pr_number):
                return 1

            get_pr_changed_file_count_strict = get_pr_changed_file_count

            def get_pr_changed_files(self, repo_name, pr_number):
                return [{"filename": "src/main.py", "status": "added", "additions": 1, "deletions": 0, "changes": 1, "patch": "@@ -0,0 +1 @@\n+value = True"}]

            get_pr_changed_files_strict = get_pr_changed_files

            def get_issue_strict(self, repo_name, issue_number):
                return {"number": issue_number, "title": "Child contract", "body": self.issue_body}

            get_issue_dispatch_snapshot_strict = get_issue_strict

            def get_parent_issue_details(self, repo_name, issue_number):
                if self.parent_unavailable:
                    raise outage
                return {"number": 9, "title": "Background"}

            def get_parent_issue_body(self, repo_name, issue_number):
                return "Parent background outside the child acceptance scope."

            def get_parent_issue_details_strict(self, repo_name, issue_number):
                self.strict_parent_calls += 1
                return self.get_parent_issue_details(repo_name, issue_number)

        client = ParentUnavailableClient()
        pr_data = {"number": 42, "title": "Implement feature", "body": "Fixes #10", "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}}
        config = AutomationConfig()
        reviewed = build_adversarial_validation_context("owner/repo", pr_data, config, github_client=client)
        assert "Parent background" in reviewed.issue_context

        client.parent_unavailable = True
        assert validation_snapshot_is_current("owner/repo", pr_data, config, client, reviewed.validation_snapshot)
        assert client.strict_parent_calls == 0

        with pytest.raises(GitHubRequestDeferred) as captured:
            build_adversarial_validation_context("owner/repo", pr_data, config, github_client=client, bypass_cache=True, strict_issue_context=True)
        assert captured.value is outage
        assert client.strict_parent_calls == 1

        client.issue_body += "\nREQ-002: Reject a missing value."
        assert not validation_snapshot_is_current("owner/repo", pr_data, config, client, reviewed.validation_snapshot)

    def test_complete_patch_with_source_lines_resembling_diff_headers_is_not_misclassified(self):
        """A real added/deleted source line that happens to start with `++`/`--`
        (e.g. `++counter;`) must not be excluded from the addition/deletion
        count: GitHub's per-file REST `patch` field never includes unified-diff
        `+++`/`---` file headers, only hunk headers and content lines."""
        from auto_coder.adversarial_validator import _github_file_record_has_complete_patch

        record = {"additions": 1, "deletions": 0, "patch": "@@ -1,0 +2 @@\n+++counter;"}
        assert _github_file_record_has_complete_patch(record)

        deletion_record = {"additions": 0, "deletions": 1, "patch": "@@ -2 +1,0 @@\n---marker;"}
        assert _github_file_record_has_complete_patch(deletion_record)

    def test_omitted_raw_diff_paths_are_retrieved_with_complete_patch_checks(self):
        mock_client = MagicMock()
        mock_client.get_pr_diff.return_value = "diff --git a/src/visible.py b/src/visible.py\n+++ b/src/visible.py\n+visible = True\n"
        mock_client.get_pr_changed_file_count.return_value = 3
        mock_client.get_pr_changed_files.return_value = [
            {"filename": "src/visible.py", "additions": 1, "deletions": 0, "patch": "+visible = True"},
            {"filename": "src/complete.py", "additions": 1, "deletions": 1, "patch": "@@ -1 +1 @@\n-old\n+new"},
            {"filename": "src/truncated.py", "additions": 20, "deletions": 0, "patch": "@@ -0,0 +1 @@\n+only one line"},
        ]
        mock_issue = MagicMock(spec=["title", "body"])
        mock_issue.title = "Recover files"
        mock_issue.body = "REQ-001: Review every changed path."
        mock_client.get_issue.return_value = mock_issue
        mock_client.get_parent_issue_details.return_value = None

        context = build_adversarial_validation_context(
            "owner/repo",
            {"number": 303, "title": "Partial raw diff", "body": "Fixes #10", "head_sha": "head", "base_sha": "base"},
            AutomationConfig(),
            github_client=mock_client,
        )

        assert context.all_changed_files == ["src/visible.py", "src/complete.py", "src/truncated.py"]
        assert context.unverified_files == ["src/complete.py", "src/truncated.py"]
        assert [(item.path, item.is_complete) for item in context.controller_file_evidence] == [
            ("src/complete.py", True),
            ("src/truncated.py", False),
        ]
        assert context.validation_snapshot

    def test_partial_changed_file_page_failure_retains_successfully_retrieved_evidence(self):
        """REQ-002/REQ-008: a persistent failure on a later changed-file page must
        not discard per-path evidence a prior page already retrieved; the
        successfully retrieved records must still populate context evidence
        alongside the explicit accounting of what failed."""
        from auto_coder.util.gh_cache import PartialPRChangedFilesError

        mock_client = MagicMock()
        mock_client.get_pr_diff.return_value = "diff --git a/src/visible.py b/src/visible.py\n+++ b/src/visible.py\n+visible = True\n"
        mock_client.get_pr_changed_file_count.return_value = 3
        partial_records = [
            {"filename": "src/visible.py", "additions": 1, "deletions": 0, "patch": "+visible = True"},
            {"filename": "src/complete.py", "additions": 1, "deletions": 1, "patch": "@@ -1 +1 @@\n-old\n+new"},
        ]
        mock_client.get_pr_changed_files.side_effect = PartialPRChangedFilesError(
            "page 2 failed",
            partial_records=partial_records,
            failed_page=2,
            original_error=RuntimeError("network unreachable"),
        )
        mock_issue = MagicMock(spec=["title", "body"])
        mock_issue.title = "Recover files"
        mock_issue.body = "REQ-001: Review every changed path."
        mock_client.get_issue.return_value = mock_issue
        mock_client.get_parent_issue_details.return_value = None

        context = build_adversarial_validation_context(
            "owner/repo",
            {"number": 304, "title": "Partial pagination", "body": "Fixes #10", "head_sha": "head", "base_sha": "base"},
            AutomationConfig(),
            github_client=mock_client,
        )

        # The genuinely unrecoverable third file's name is unknown, so a final
        # PASS remains impossible (enforced later, at verdict precedence); but
        # this is not an immediate hard block: the successfully retrieved
        # src/complete.py evidence is retained so it still reaches the bounded
        # completion round instead of being discarded alongside the failure.
        assert context.evidence_retrieval_error is None
        assert context.unresolvable_file_count == 1
        assert "src/complete.py" in context.unverified_files
        assert [(item.path, item.is_complete) for item in context.controller_file_evidence] == [("src/complete.py", True)]

    @pytest.mark.parametrize("late_file_first", [False, True])
    def test_violating_file_evidence_is_order_independent(self, late_file_first):
        huge_patch = "diff --git a/generated.txt b/generated.txt\n+++ b/generated.txt\n" + "+generated\n" * 1000
        violation_patch = "diff --git a/src/violation.py b/src/violation.py\n+++ b/src/violation.py\n+allow_forbidden_state()\n"
        raw_diff = violation_patch + huge_patch if late_file_first else huge_patch + violation_patch

        evidence, unverified = build_file_aware_diff(raw_diff)

        assert not unverified
        assert "+allow_forbidden_state()" in evidence

    def test_hierarchical_oracle_selection_prefers_explicit_linking_keyword(self):
        """When explicit linking keywords exist in body, other reference issues are NOT included."""
        mock_client = MagicMock()
        mock_client.get_pr_diff.return_value = "diff --git a/src/main.py b/src/main.py\n+++ b/src/main.py"
        mock_client.get_pr_changed_file_count.return_value = 1

        def get_issue_side_effect(repo, issue_num):
            m = MagicMock(spec=["title", "body"])
            if issue_num == 100:
                m.title = "Core Feature Specification"
                m.body = "Specification: Requirement A and B."
                return m
            elif issue_num == 200:
                m.title = "Background Discussion Only"
                m.body = "Discussion: Not the PR requirement."
                return m
            return None

        mock_client.get_issue.side_effect = get_issue_side_effect
        mock_client.get_parent_issue_details.return_value = None

        config = AutomationConfig()
        # PR body explicitly links #100, while merely referencing #200
        pr_data = {
            "number": 50,
            "title": "feat: implementation",
            "body": "Fixes #100\n\nThis implementation follows the approach discussed in issue #200.",
        }

        context = build_adversarial_validation_context("owner/repo", pr_data, config, github_client=mock_client)
        assert "Linked Issue #100" in context.issue_context
        assert "Linked Issue #200" not in context.issue_context

    def test_unaggregated_inconclusive_result_remains_blocked_until_precedence_is_applied(self):
        """Direct result construction remains fail-closed; parsed results apply precedence."""
        finding = AdversarialValidationFinding(
            violated_requirement="Spec invariant",
            counterexample="Given state S, action A produces X",
        )
        res = AdversarialValidationResult(
            result="INCONCLUSIVE",
            summary="Need dynamic verification",
            findings=[finding],
        )
        assert not res.needs_fix
        assert not res.is_pass
        assert res.is_blocked

    def test_parent_issue_scope_boundary_notice(self):
        """Parent issue context includes explicit SCOPE BOUNDARY NOTICE ensuring sub-issue PR scope is preserved."""
        mock_client = MagicMock()
        mock_client.get_pr_diff.return_value = "diff --git a/src/main.py b/src/main.py\n+++ b/src/main.py"
        mock_client.get_pr_changed_file_count.return_value = 1
        mock_issue = MagicMock(spec=["title", "body"])
        mock_issue.title = "Sub-issue A"
        mock_issue.body = "Specification: Implement feature A only."
        mock_client.get_issue.return_value = mock_issue

        mock_client.get_parent_issue_details.return_value = {"number": 100, "title": "Epic Feature A, B and C"}
        mock_client.get_parent_issue_body.return_value = "Parent Specification: Must implement A, B, and C."

        config = AutomationConfig()
        pr_data = {"number": 10, "title": "feat: feature A", "body": "Fixes #101"}

        context = build_adversarial_validation_context("owner/repo", pr_data, config, github_client=mock_client)
        assert "Linked Issue #101: Sub-issue A" in context.issue_context
        assert "SCOPE BOUNDARY NOTICE" in context.issue_context
        assert "Do NOT require parent requirements outside the child issue scope" in context.issue_context
        assert "Parent Issue #100 (CONTEXT ONLY" in context.issue_context

    @patch("auto_coder.claude_client.get_llm_config")
    @patch("auto_coder.claude_client.subprocess.run")
    def test_claude_client_enforces_permission_mode_plan_on_noedit(self, mock_sub_run, mock_get_config):
        """ClaudeClient must inject --permission-mode plan when is_noedit=True even if no options_for_noedit configured."""
        mock_sub_run.return_value.returncode = 0
        mock_config = MagicMock()
        mock_backend = MagicMock()
        mock_backend.model = "claude-3-5-sonnet-20241022"
        mock_backend.options = ["--max-thinking-tokens", "1000"]
        mock_backend.options_for_noedit = []
        mock_config.get_backend_config.return_value = mock_backend
        mock_get_config.return_value = mock_config

        with patch("auto_coder.claude_client.CommandExecutor.run_command") as mock_run, patch("auto_coder.claude_client.check_claude_usage_or_raise"):
            # This is an argv-policy unit test; provider usage is an external boundary.
            mock_run.return_value = MagicMock(success=True, stdout="output", stderr="", returncode=0)
            from auto_coder.claude_client import ClaudeClient

            client = ClaudeClient(backend_name="claude")
            client._run_llm_cli("prompt", is_noedit=True)

            mock_run.assert_called_once()
            called_cmd = mock_run.call_args[0][0]
            assert "--permission-mode" in called_cmd
            assert "plan" in called_cmd

    @patch("auto_coder.claude_client.get_llm_config")
    @patch("auto_coder.claude_client.subprocess.run")
    def test_claude_client_overrides_configured_and_extra_args_write_modes_in_noedit(self, mock_sub_run, mock_get_config):
        """ClaudeClient must override configured bypassPermissions and strip extra args --dangerously-skip-permissions."""
        mock_sub_run.return_value.returncode = 0
        mock_config = MagicMock()
        mock_backend = MagicMock()
        mock_backend.model = "claude-3-5-sonnet-20241022"
        mock_backend.options = ["--permission-mode", "bypassPermissions"]
        mock_backend.options_for_noedit = ["--permission-mode", "bypassPermissions"]
        mock_backend.replace_placeholders.return_value = {
            "options": ["--permission-mode", "bypassPermissions"],
            "options_for_noedit": ["--permission-mode", "bypassPermissions"],
        }
        mock_config.get_backend_config.return_value = mock_backend
        mock_get_config.return_value = mock_config

        with patch("auto_coder.claude_client.CommandExecutor.run_command") as mock_run, patch("auto_coder.claude_client.check_claude_usage_or_raise"):
            # This is an argv-policy unit test; provider usage is an external boundary.
            mock_run.return_value = MagicMock(success=True, stdout="output", stderr="", returncode=0)
            from auto_coder.claude_client import ClaudeClient

            client = ClaudeClient(backend_name="claude")
            client._extra_args = ["--dangerously-skip-permissions", "--permission-mode", "default"]
            client._run_llm_cli("prompt", is_noedit=True)

            mock_run.assert_called_once()
            called_cmd = mock_run.call_args[0][0]
            assert "--dangerously-skip-permissions" not in called_cmd
            assert "bypassPermissions" not in called_cmd
            assert "default" not in called_cmd
            assert "--permission-mode" in called_cmd
            assert "plan" in called_cmd

    @patch("auto_coder.claude_client.get_llm_config")
    @patch("auto_coder.claude_client.subprocess.run")
    def test_claude_client_preserves_writable_mode_when_not_noedit(self, mock_sub_run, mock_get_config):
        """Normal implementation runs (is_noedit=False) retain writable configurations."""
        mock_sub_run.return_value.returncode = 0
        mock_config = MagicMock()
        mock_backend = MagicMock()
        mock_backend.model = "claude-3-5-sonnet-20241022"
        mock_backend.options = ["--dangerously-skip-permissions"]
        mock_backend.options_for_noedit = []
        mock_backend.replace_placeholders.return_value = {
            "options": ["--dangerously-skip-permissions"],
            "options_for_noedit": [],
        }
        mock_config.get_backend_config.return_value = mock_backend
        mock_get_config.return_value = mock_config

        with patch("auto_coder.claude_client.CommandExecutor.run_command") as mock_run, patch("auto_coder.claude_client.check_claude_usage_or_raise"):
            # This is an argv-policy unit test; provider usage is an external boundary.
            mock_run.return_value = MagicMock(success=True, stdout="output", stderr="", returncode=0)
            from auto_coder.claude_client import ClaudeClient

            client = ClaudeClient(backend_name="claude")
            client._run_llm_cli("prompt", is_noedit=False)

            mock_run.assert_called_once()
            called_cmd = mock_run.call_args[0][0]
            assert "--dangerously-skip-permissions" in called_cmd
            assert "--permission-mode" not in called_cmd

    @patch("auto_coder.codex_client.get_llm_config")
    @patch("auto_coder.codex_client.subprocess.run")
    def test_codex_client_enforces_sandbox_readonly_on_noedit(self, mock_sub_run, mock_get_config):
        """CodexClient must inject --sandbox read-only when is_noedit=True even if no options_for_noedit configured."""
        mock_sub_run.return_value.returncode = 0
        mock_config = MagicMock()
        mock_backend = MagicMock()
        mock_backend.model = "codex-model"
        mock_backend.options = ["exec", "--json"]
        mock_backend.options_for_noedit = []
        mock_backend.replace_placeholders.return_value = {
            "options": ["exec", "--json"],
            "options_for_noedit": [],
        }
        mock_config.get_backend_config.return_value = mock_backend
        mock_get_config.return_value = mock_config

        with patch("auto_coder.codex_client.CommandExecutor.run_command") as mock_run:
            mock_run.return_value = MagicMock(success=True, stdout="output", stderr="", returncode=0)
            from auto_coder.codex_client import CodexClient

            client = CodexClient(backend_name="codex")
            client._run_llm_cli("prompt", is_noedit=True)

            mock_run.assert_called_once()
            called_cmd = mock_run.call_args[0][0]
            expected_cmd = [
                "codex",
                "--sandbox",
                "read-only",
                "--ask-for-approval",
                "never",
                "-c",
                'approvals_reviewer="user"',
                "exec",
                "--json",
                "-",
            ]
            assert called_cmd == expected_cmd

    @patch("auto_coder.codex_client.get_llm_config")
    @patch("auto_coder.codex_client.subprocess.run")
    def test_codex_client_overrides_configured_and_extra_args_write_modes_in_noedit(self, mock_sub_run, mock_get_config):
        """CodexClient must override configured workspace-write and strip extra args danger-full-access/full-auto."""
        mock_sub_run.return_value.returncode = 0
        mock_config = MagicMock()
        mock_backend = MagicMock()
        mock_backend.model = "codex-model"
        mock_backend.options = ["--sandbox", "workspace-write", "exec", "--full-auto"]
        mock_backend.options_for_noedit = ["--sandbox", "workspace-write", "exec"]
        mock_backend.replace_placeholders.return_value = {
            "options": ["--sandbox", "workspace-write", "exec", "--full-auto"],
            "options_for_noedit": ["--sandbox", "workspace-write", "exec"],
        }
        mock_config.get_backend_config.return_value = mock_backend
        mock_get_config.return_value = mock_config

        with patch("auto_coder.codex_client.CommandExecutor.run_command") as mock_run:
            mock_run.return_value = MagicMock(success=True, stdout="output", stderr="", returncode=0)
            from auto_coder.codex_client import CodexClient

            client = CodexClient(backend_name="codex")
            client._extra_args = ["--sandbox", "danger-full-access", "-y", "--ask-for-approval", "always"]
            client._run_llm_cli("prompt", is_noedit=True)

            mock_run.assert_called_once()
            called_cmd = mock_run.call_args[0][0]
            assert "workspace-write" not in called_cmd
            assert "danger-full-access" not in called_cmd
            assert "--full-auto" not in called_cmd
            assert "-y" not in called_cmd
            assert "always" not in called_cmd
            expected_cmd = [
                "codex",
                "--sandbox",
                "read-only",
                "--ask-for-approval",
                "never",
                "-c",
                'approvals_reviewer="user"',
                "exec",
                "-",
            ]
            assert called_cmd == expected_cmd

    @patch("auto_coder.codex_client.get_llm_config")
    @patch("auto_coder.codex_client.subprocess.run")
    def test_codex_client_strips_yolo_and_dangerously_bypass_approvals_and_sandbox(self, mock_sub_run, mock_get_config):
        """CodexClient must strip real YOLO/bypass flags and -s alias and enforce -c approvals_reviewer="user"."""
        mock_sub_run.return_value.returncode = 0
        mock_config = MagicMock()
        mock_backend = MagicMock()
        mock_backend.model = "codex-model"
        mock_backend.options = ["--dangerously-bypass-approvals-and-sandbox", "exec", "-s", "workspace-write"]
        mock_backend.options_for_noedit = ["--dangerously-bypass-approvals-and-sandbox", "exec"]
        mock_backend.replace_placeholders.return_value = {
            "options": ["--dangerously-bypass-approvals-and-sandbox", "exec", "-s", "workspace-write"],
            "options_for_noedit": ["--dangerously-bypass-approvals-and-sandbox", "exec"],
        }
        mock_config.get_backend_config.return_value = mock_backend
        mock_get_config.return_value = mock_config

        with patch("auto_coder.codex_client.CommandExecutor.run_command") as mock_run:
            mock_run.return_value = MagicMock(success=True, stdout="output", stderr="", returncode=0)
            from auto_coder.codex_client import CodexClient

            client = CodexClient(backend_name="codex")
            client._extra_args = ["--yolo", "--approve-for-me", "--not-so-yolo", "-c", 'approvals_reviewer="auto_review"']
            client._run_llm_cli("prompt", is_noedit=True)

            mock_run.assert_called_once()
            called_cmd = mock_run.call_args[0][0]
            assert "--dangerously-bypass-approvals-and-sandbox" not in called_cmd
            assert "--yolo" not in called_cmd
            assert "--approve-for-me" not in called_cmd
            assert "--not-so-yolo" not in called_cmd
            assert "workspace-write" not in called_cmd
            assert 'approvals_reviewer="auto_review"' not in called_cmd
            expected_cmd = [
                "codex",
                "--sandbox",
                "read-only",
                "--ask-for-approval",
                "never",
                "-c",
                'approvals_reviewer="user"',
                "exec",
                "-",
            ]
            assert called_cmd == expected_cmd

    @patch("auto_coder.codex_client.get_llm_config")
    @patch("auto_coder.codex_client.subprocess.run")
    def test_codex_client_preserves_writable_mode_when_not_noedit(self, mock_sub_run, mock_get_config):
        """Normal implementation runs (is_noedit=False) retain writable configurations."""
        mock_sub_run.return_value.returncode = 0
        mock_config = MagicMock()
        mock_backend = MagicMock()
        mock_backend.model = "codex-model"
        mock_backend.options = ["--sandbox", "workspace-write", "--full-auto"]
        mock_backend.options_for_noedit = []
        mock_backend.replace_placeholders.return_value = {
            "options": ["--sandbox", "workspace-write", "--full-auto"],
            "options_for_noedit": [],
        }
        mock_config.get_backend_config.return_value = mock_backend
        mock_get_config.return_value = mock_config

        with patch("auto_coder.codex_client.CommandExecutor.run_command") as mock_run:
            mock_run.return_value = MagicMock(success=True, stdout="output", stderr="", returncode=0)
            from auto_coder.codex_client import CodexClient

            client = CodexClient(backend_name="codex")
            client._run_llm_cli("prompt", is_noedit=False)

            mock_run.assert_called_once()
            called_cmd = mock_run.call_args[0][0]
            assert "--sandbox" in called_cmd
            assert "workspace-write" in called_cmd
            assert "--full-auto" in called_cmd

    def test_oracle_recovery_falls_back_to_title_when_no_body_link(self):
        """Issue specification is recovered from PR title when body omits linking phrase."""
        mock_client = MagicMock()
        mock_client.get_pr_diff.return_value = "diff --git a/src/main.py b/src/main.py\n+++ b/src/main.py"
        mock_client.get_pr_changed_file_count.return_value = 1
        mock_issue = MagicMock(spec=["title", "body"])
        mock_issue.title = "Implement rate limiting"
        mock_issue.body = "Spec: Limit to 100 req/min"
        mock_client.get_issue.return_value = mock_issue
        mock_client.get_parent_issue_details.return_value = None

        config = AutomationConfig()
        # PR body has no linking keyword
        pr_data = {
            "number": 200,
            "title": "feat: rate limiting implementation for issue #1567",
            "body": "This PR updates the rate limiting algorithm.",
        }

        context = build_adversarial_validation_context("owner/repo", pr_data, config, github_client=mock_client)
        assert "Linked Issue #1567" in context.issue_context
        assert "Limit to 100 req/min" in context.issue_context


class TestRunAdversarialValidation:
    """Test executing adversarial validation."""

    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_fetched_invalid_contract_blocks_before_llm_at_context_boundary(self, mock_run_prompt):
        """The fetched oracle's shared manifest error must survive context construction."""
        issue_body = "## Requirements\nREQ-001: Valid.\n```"
        github = MagicMock()
        github.get_pr_diff.return_value = "diff --git a/src/main.py b/src/main.py\n+++ b/src/main.py\n+change"
        github.get_pr_changed_file_count.return_value = 1
        github.get_issue.return_value = {
            "number": 1726,
            "title": "Invalid explicit contract",
            "body": issue_body,
        }
        github.get_parent_issue_details.return_value = None
        manager = MagicMock()

        result = run_adversarial_validation(
            "owner/repo",
            {
                "number": 1747,
                "title": "Implement manifest",
                "body": "Closes #1726",
                "head": {"sha": "a" * 40},
            },
            AutomationConfig(),
            github_client=github,
            backend_manager=manager,
        )

        expected_error = "Issue #1726 Requirements section contains malformed entries: ```"
        assert result.result == "BLOCKED"
        assert result.diagnostic_category == "invalid_requirement_contract"
        assert result.summary == expected_error
        assert result.diagnostic_reason == expected_error
        github.get_issue.assert_called_once_with("owner/repo", 1726)
        mock_run_prompt.assert_not_called()
        assert manager.mock_calls == []

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    @patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
    def test_dynamic_followup_retains_current_run_recovered_evidence(self, mock_dynamic_check, mock_run_prompt, mock_build_ctx, tmp_path):
        """Recovery from the initial response survives final-result replacement."""
        missing_path = ".github/workflows/release.yml"
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=1675,
            pr_title="Recover workflow evidence",
            pr_diff="bounded workflow evidence",
            all_changed_files=[missing_path],
            unverified_files=[missing_path],
            issue_context="Issue requires immutable artifact publication.",
            issue_requirements=[IssueRequirement(requirement_id="REQ-005", text="Recovered coverage permits PASS")],
            validation_snapshot="snapshot-a",
        )
        mock_run_prompt.return_value = json.dumps(
            {
                "result": "INCONCLUSIVE",
                "summary": "Workflow recovered; confirm behavior dynamically",
                "dynamic_check_requested": "tests/test_release.py::test_current_head",
                "requirement_coverage": [{"requirement_id": "REQ-005", "status": "VERIFIED", "evidence": "Current-head workflow inspected"}],
                "evidence_recovery": [
                    {
                        "path": missing_path,
                        "source": "repository inspection",
                        "status": "RECOVERED",
                        "evidence": "Inspected the complete workflow on the current head",
                        "requirement_ids": ["REQ-005"],
                    }
                ],
                "decision_critical_evidence_gaps": [],
                "findings": [],
            }
        )
        followup_response = json.dumps(
            {
                "result": "PASS",
                "summary": "Focused execution confirmed the requirement",
                "requirement_coverage": [{"requirement_id": "REQ-005", "status": "VERIFIED", "evidence": "Focused check passed"}],
                "evidence_recovery": [],
                "decision_critical_evidence_gaps": [],
                "findings": [],
            }
        )
        manager = MagicMock()
        manager.get_current_backend_identity.return_value = ("reviewer", "codex", "strong")
        manager._last_session_id = "review-session"
        manager.continue_session.return_value = followup_response
        mock_dynamic_check.return_value = DynamicCheckExecution(success=True, output="1 passed", executed_sha="same-head", started=True, completed=True, returncode=0, execution_outcome="completed")
        registry = ReviewerSessionRegistry(tmp_path / "reviewer-sessions.json")

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 1675, "title": "Recover workflow evidence", "head": {"sha": "same-head"}},
            AutomationConfig(),
            backend_manager=manager,
            session_registry=registry,
        )

        assert result.result == "PASS"
        assert [(entry.path, entry.status) for entry in result.evidence_recovery] == [(missing_path, "RECOVERED")]
        persisted = registry.get("owner/repo", 1675, "reviewer", "codex", "strong")
        assert persisted is not None
        assert persisted.evidence_head_sha == "same-head"
        assert [(entry.path, entry.status) for entry in persisted.recovered_file_evidence] == [(missing_path, "RECOVERED")]
        mock_dynamic_check.assert_called_once()
        assert mock_dynamic_check.call_args.args[1:] == ("tests/test_release.py::test_current_head", "same-head")

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_unchanged_head_retry_retains_recovered_file_evidence(self, mock_run_prompt, mock_build_ctx, tmp_path):
        """Exercise parsing, persistence, retry reconciliation, and verdict precedence."""
        workflow_paths = [".github/workflows/beta.yml", ".github/workflows/release.yml"]
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=1675,
            pr_title="Recover bounded evidence",
            pr_diff="bounded workflow evidence",
            all_changed_files=workflow_paths,
            unverified_files=workflow_paths,
            issue_context="Issue requires immutable artifact publication.",
            issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Publish immutable artifacts")],
            validation_snapshot="snapshot-a",
            file_change_identities={path: f"identity-{path}" for path in workflow_paths},
            requirement_manifest_identity="manifest-a",
        )
        recovered = [
            {
                "path": path,
                "source": "repository inspection",
                "status": "RECOVERED",
                "evidence": f"Inspected {path} at current-head",
                "requirement_ids": ["REQ-001"],
            }
            for path in workflow_paths
        ]
        first_response = json.dumps(
            {
                "result": "PASS",
                "summary": "All requirements verified",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "Current-head workflows inspected"}],
                "evidence_recovery": recovered,
                "decision_critical_evidence_gaps": [],
                "findings": [],
            }
        )
        retry_response = json.dumps(
            {
                "result": "PASS",
                "summary": "All requirements remain verified",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "Unchanged current head"}],
                "evidence_recovery": [],
                "decision_critical_evidence_gaps": [],
                "findings": [],
            }
        )
        mock_run_prompt.return_value = first_response
        manager = MagicMock()
        manager.get_current_backend_identity.return_value = ("reviewer", "codex", "strong")
        manager._last_session_id = "review-session"
        manager.continue_session.return_value = retry_response
        registry = ReviewerSessionRegistry(tmp_path / "reviewer-sessions.json")
        pr_data = {"number": 1675, "title": "Recover bounded evidence", "head": {"sha": "same-head"}}

        first = run_adversarial_validation("owner/repo", pr_data, AutomationConfig(), backend_manager=manager, session_registry=registry)
        retry = run_adversarial_validation("owner/repo", pr_data, AutomationConfig(), backend_manager=manager, session_registry=registry)

        assert first.result == "PASS"
        assert retry.result == "PASS"
        assert [(entry.path, entry.status) for entry in retry.evidence_recovery] == [
            (workflow_paths[0], "RECOVERED"),
            (workflow_paths[1], "RECOVERED"),
        ]
        persisted = registry.get("owner/repo", 1675, "reviewer", "codex", "strong")
        assert persisted is not None
        assert persisted.evidence_head_sha == "same-head"
        assert [entry.path for entry in persisted.recovered_file_evidence] == workflow_paths
        retry_prompt = manager.continue_session.call_args.args[1]
        assert "COMPLETE: every initially incomplete changed file has fresh or proven-equivalent recovered evidence for this validation snapshot." in retry_prompt

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    def test_rereview_prompt_composition_excludes_initial_broad_policy(self, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=1594,
            pr_title="Convergent rereview",
            pr_body="Closes #1594",
            pr_diff="diff --git a/fix.py b/fix.py\n+corrective_change = True",
            all_changed_files=["fix.py"],
            changed_tests=["tests/test_fix.py"],
            issue_context="Issue requires convergence.",
            issue_requirements=[IssueRequirement(requirement_id="REQ-003", text="Rereview must converge.")],
        )
        registry = MagicMock()
        registry.get.return_value = ReviewerSession(
            repository="owner/repo",
            pr_number=1594,
            backend_name="reviewer",
            backend_type="codex",
            model_name="strong",
            session_id="persisted-session",
            last_head_sha="previous-head",
        )
        manager = MagicMock()
        manager.get_current_backend_identity.return_value = ("reviewer", "codex", "strong")
        manager.continue_session.return_value = """{
          "result": "PASS",
          "summary": "Previous blockers are fixed",
          "requirement_coverage": [{"requirement_id": "REQ-003", "status": "VERIFIED", "evidence": "Corrective change and regression test"}],
          "findings": []
        }"""

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 1594, "title": "Convergent rereview", "body": "Closes #1594", "head": {"sha": "current-head"}},
            AutomationConfig(),
            backend_manager=manager,
            session_registry=registry,
        )

        assert result.is_pass
        prompt = manager.continue_session.call_args.args[1]
        normalized_prompt = " ".join(prompt.split())
        assert "Do NOT restart unrestricted broad adversarial exploration" in prompt
        assert "FIXED, STILL_VIOLATED, or REGRESSED" in prompt
        assert "incremental requirement-coverage validation" in normalized_prompt
        assert "carry that status forward only after checking" in normalized_prompt
        assert "Never carry forward a status merely because the previous reviewer reported it" in normalized_prompt
        assert "exactly one coverage entry for every stable requirement ID" in normalized_prompt
        assert "initial validation remains a full-coverage, fail-closed review" in normalized_prompt
        assert "Stable Issue Requirement Manifest:\nManifest mode: legacy-extraction\n- REQ-003: Rereview must converge." in prompt
        assert "Changed/Added Tests:\n- tests/test_fix.py" in prompt
        assert "corrective_change = True" in prompt
        assert "Your mission: Falsify the implementation" not in prompt
        assert "Assume the implementation may contain subtle requirement misunderstandings, unhandled edge cases" not in prompt

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_run_adversarial_validation_empty_stored_session_id_does_not_continue_session(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=1594,
            pr_title="Stateless rereview",
            pr_body="Closes #1594",
            pr_diff="diff content",
            changed_tests=["tests/test_fix.py"],
            issue_context="Issue requires convergence.",
            issue_requirements=[IssueRequirement(requirement_id="REQ-003", text="Rereview must converge.")],
        )
        registry = MagicMock()
        registry.get.return_value = ReviewerSession(
            repository="owner/repo",
            pr_number=1594,
            backend_name="reviewer",
            backend_type="muse",
            model_name="muse-spark",
            session_id="",
            last_head_sha="previous-head",
        )
        mock_run_prompt.return_value = """{
          "result": "PASS",
          "summary": "Review passed",
          "requirement_coverage": [{"requirement_id": "REQ-003", "status": "VERIFIED", "evidence": "Verified"}],
          "findings": []
        }"""
        manager = MagicMock()
        manager.get_current_backend_identity.return_value = ("reviewer", "muse", "muse-spark")

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 1594, "title": "Stateless rereview", "body": "Closes #1594", "head": {"sha": "current-head"}},
            AutomationConfig(),
            backend_manager=manager,
            session_registry=registry,
        )

        assert result.is_pass
        manager.continue_session.assert_not_called()
        mock_run_prompt.assert_called_once()
        prompt = mock_run_prompt.call_args.args[0]
        assert "incremental requirement-coverage validation" in prompt
        assert "Previous reviewed head: previous-head" in prompt
        assert "Current head: current-head" in prompt
        assert "Do not rely on access to a previous provider conversation" in " ".join(prompt.split())
        assert "Your mission: Falsify the implementation" not in prompt

    @pytest.mark.parametrize("backend_type", ["muse", "codex", "opencode", "claude", "gemini", "qwen"])
    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_local_rereview_starts_fresh_when_private_workspace_was_released(self, mock_run_prompt, mock_build_ctx, tmp_path, backend_type):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=5419,
            pr_title="Local CLI rereview",
            pr_diff="diff --git a/feature.py b/feature.py\n+fixed = True",
            all_changed_files=["feature.py"],
            issue_context="Issue requires a working feature.",
            issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="The feature works.")],
        )
        registry = ReviewerSessionRegistry(tmp_path / "reviewer-sessions.json")
        registry.save(
            ReviewerSession(
                repository="owner/repo",
                pr_number=5419,
                backend_name="reviewer",
                backend_type=backend_type,
                model_name="review-model",
                session_id="session-from-previous-worktree",
                last_head_sha="previous-head",
            )
        )
        manager = MagicMock()
        manager.get_current_backend_identity.return_value = ("reviewer", backend_type, "review-model")
        manager.has_retained_local_session.return_value = False
        manager._last_session_id = "session-in-current-worktree"
        mock_run_prompt.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Current head satisfies the requirement",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "Inspected feature.py at current head"}],
                "findings": [],
            }
        )

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 5419, "head": {"sha": "current-head"}},
            AutomationConfig(),
            backend_manager=manager,
            session_registry=registry,
        )

        assert result.result == "PASS"
        manager.has_retained_local_session.assert_called_once_with("session-from-previous-worktree")
        manager.continue_session.assert_not_called()
        mock_run_prompt.assert_called_once()
        assert result.reviewer_session_checkpoint is not None
        assert result.reviewer_session_checkpoint.session_id == "session-in-current-worktree"
        assert result.reviewer_session_checkpoint.last_head_sha == "current-head"
        prompt = mock_run_prompt.call_args.args[0]
        assert "incremental requirement-coverage validation" in prompt
        assert "Previous reviewed head: previous-head" in prompt
        assert "Current head: current-head" in prompt
        assert "Do not rely on access to a previous provider conversation" in " ".join(prompt.split())
        assert "Your mission: Falsify the implementation" not in prompt

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_conversation_resumability_changes_transport_not_incremental_request(self, mock_run_prompt, mock_build_ctx, tmp_path):
        """The same accepted lifecycle must produce the same review authority."""
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=5419,
            pr_title="Transport-independent rereview",
            pr_diff="diff --git a/feature.py b/feature.py\n+fixed = True",
            all_changed_files=["feature.py"],
            changed_tests=["tests/test_feature.py"],
            issue_context="Issue requires a working feature.",
            issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="The feature works.")],
        )
        response = json.dumps(
            {
                "result": "PASS",
                "summary": "Current evidence verifies the requirement",
                "requirement_coverage": [
                    {
                        "requirement_id": "REQ-001",
                        "status": "VERIFIED",
                        "evidence": "Current patch and regression test establish the behavior",
                    }
                ],
                "findings": [],
            }
        )
        prompts = []

        for can_resume in (True, False):
            registry = ReviewerSessionRegistry(tmp_path / f"reviewer-sessions-{can_resume}.json")
            registry.save(
                ReviewerSession(
                    repository="owner/repo",
                    pr_number=5419,
                    backend_name="reviewer",
                    backend_type="muse",
                    model_name="review-model",
                    session_id="accepted-session",
                    last_head_sha="previous-head",
                )
            )
            manager = MagicMock()
            manager.get_current_backend_identity.return_value = ("reviewer", "muse", "review-model")
            manager.has_retained_local_session.return_value = can_resume
            manager._last_session_id = "current-session"
            manager._last_continue_session_resumed = can_resume
            manager.continue_session.return_value = response
            mock_run_prompt.return_value = response
            mock_run_prompt.reset_mock()

            result = run_adversarial_validation(
                "owner/repo",
                {"number": 5419, "head": {"sha": "current-head"}},
                AutomationConfig(),
                backend_manager=manager,
                session_registry=registry,
            )

            assert result.result == "PASS"
            manager.has_retained_local_session.assert_called_once_with("accepted-session")
            if can_resume:
                manager.continue_session.assert_called_once()
                mock_run_prompt.assert_not_called()
                prompts.append(manager.continue_session.call_args.args[1])
            else:
                manager.continue_session.assert_not_called()
                mock_run_prompt.assert_called_once()
                prompts.append(mock_run_prompt.call_args.args[0])

        assert prompts[0] == prompts[1]
        assert "incremental requirement-coverage validation" in prompts[0]
        assert "Previous reviewed head: previous-head" in prompts[0]
        assert "Current head: current-head" in prompts[0]

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_run_adversarial_validation_pass(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="diff content",
            changed_tests=["tests/test_feature.py"],
            issue_context="Issue specification: Must do X.",
            issue_requirements=[IssueRequirement(requirement_id="REQ-001-x", text="Must do X")],
        )
        mock_run_prompt.return_value = """{
  "result": "PASS",
  "summary": "Valid implementation",
  "requirement_coverage": [{"requirement_id": "REQ-001-x", "status": "VERIFIED", "evidence": "Patch implements X and its test asserts X"}],
  "findings": []
}"""

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": "Fixes #1", "head_sha": "b" * 40}

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=MagicMock())
        assert result.is_pass
        assert result.result == "PASS"

    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_reviewer_invocation_receives_complete_changed_file_manifest_beyond_former_budget(self, mock_run_prompt):
        """Production-path regression (REQ-001): the manifest reaching the reviewer prompt
        must list every retrieved changed path, exercising the real context builder rather
        than manually composing the prompt section (a mocked context cannot catch a
        MAX_PR_DIFF_SIZE-derived slice reintroduced between context building and the
        `run_llm_prompt` call in `run_adversarial_validation`)."""
        paths = [f"src/generated/component_{index:03d}_with_a_descriptive_name.py" for index in range(30)]
        raw_diff = "".join(f"diff --git a/{path} b/{path}\n+++ b/{path}\n+value_{index} = True\n" for index, path in enumerate(paths))

        mock_client = MagicMock()
        mock_client.get_pr_diff.return_value = raw_diff
        mock_client.get_pr_changed_file_count.return_value = len(paths)
        mock_issue = MagicMock(spec=["title", "body"])
        mock_issue.title = "Large manifest feature"
        mock_issue.body = "Specification: Persist every changed generated component."
        mock_client.get_issue.return_value = mock_issue
        mock_client.get_parent_issue_details.return_value = None
        mock_run_prompt.return_value = '{"result": "PASS", "summary": "ok", "findings": []}'

        config = AutomationConfig()
        config.MAX_PR_DIFF_SIZE = 50  # far smaller than the manifest; must not bound it
        pr_data = {"number": 200, "title": "Large manifest PR", "body": "Fixes #10", "head_sha": "c" * 40}

        run_adversarial_validation("owner/repo", pr_data, config, github_client=mock_client, backend_manager=MagicMock())

        assert mock_run_prompt.called
        prompt = mock_run_prompt.call_args.args[0]
        manifest_section = prompt.split("Complete Changed-File Manifest:", 1)[1].split("Evidence Coverage Status:", 1)[0]
        assert "SHA-256" not in manifest_section
        assert "Bounded manifest" not in manifest_section
        for path in paths:
            assert f"- {path}" in manifest_section

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_run_adversarial_validation_needs_fix(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="diff content",
            changed_tests=["tests/test_feature.py"],
            issue_context="Issue specification: Must do X.",
            issue_requirements=[IssueRequirement(requirement_id="REQ-001-test", text="Must do X")],
        )
        mock_run_prompt.return_value = """{
  "result": "NEEDS_FIX",
  "summary": "Found violation",
  "findings": [
    {
      "finding_identity": "test-finding",
      "correction_identity": "test-correction",
      "violated_requirement": "Spec X",
          "requirement_id": "REQ-001-test",
      "evidence_classification": "DEMONSTRATED",
          "reachability": "The public entry point reaches the shown branch for S",
          "required_behavior": "Return R",
          "actual_behavior": "Return X",
          "evidence": "The supplied diff returns X on that branch",
      "counterexample": "Given state S, when A occurs, then R, but produces X, tests pass because Y",
      "test_gap": "Gap",
      "suggested_regression_scenario": "Scenario",
      "anchor_path": "src/feature.py"
    }
  ]
}"""

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": "Fixes #1", "head_sha": "b" * 40}

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=MagicMock())
        assert result.needs_fix
        assert len(result.findings) == 1

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_parse_failure_trace_is_correlated_bounded_and_references_full_log(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=1582,
            pr_title="Diagnose malformed response",
            pr_body="Fixes #1582",
            pr_diff="diff content",
            issue_context="Malformed validation responses must remain blocked.",
        )
        response = "unexpected validator prose " + ("x" * (ADVERSARIAL_RESPONSE_PREVIEW_LIMIT + 500))
        mock_run_prompt.return_value = response
        backend_manager = MagicMock()
        backend_manager.get_last_backend_and_model.return_value = ("codex", "gpt-5.6")
        backend_manager.get_last_interaction_log_path.return_value = "/tmp/llm_output.jsonl"
        trace_logger = get_trace_logger()
        trace_logger.clear()

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 1582, "title": "Diagnose malformed response", "body": "Fixes #1582"},
            AutomationConfig(),
            backend_manager=backend_manager,
        )

        assert result.result == "ERROR"
        assert result.is_blocked
        assert result.raw_response == response
        parse_entries = [entry for entry in trace_logger.get_logs(item_type="pr", item_number=1582) if entry["category"] == "Adversarial Validation Parse Failure"]
        assert len(parse_entries) == 1
        details = parse_entries[0]["details"]
        assert details["attempt"] == "initial"
        assert details["backend"] == "codex"
        assert details["model"] == "gpt-5.6"
        assert details["response_state"] == "non-empty"
        assert details["response_length"] == len(response)
        assert details["diagnostic_category"] == "unrecognized_format"
        assert details["interaction_log"] == "/tmp/llm_output.jsonl"
        assert len(details["response_preview"]) <= ADVERSARIAL_RESPONSE_PREVIEW_LIMIT + 50
        assert "characters omitted" in details["response_preview"]

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    def test_run_adversarial_validation_no_issue_context_fails_closed_to_blocked(self, mock_build_ctx):
        """Oracle acquisition failure must block merge (BLOCKED), not pass."""
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="No linked issue",
            pr_diff="diff content",
            changed_tests=[],
            issue_context="",
        )

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": ""}

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=MagicMock())
        assert not result.is_pass
        assert result.is_blocked
        assert result.result == "BLOCKED"
        assert "Oracle acquisition failed" in result.summary

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    def test_run_adversarial_validation_missing_diff_fails_closed_to_blocked(self, mock_build_ctx):
        """Diff retrieval failure must block merge (BLOCKED) rather than validating against empty diff."""
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="",  # Diff unavailable
            changed_tests=[],
            issue_context="Issue specification: Must do X.",
        )

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": "Fixes #1", "head_sha": "b" * 40}

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=MagicMock())
        assert not result.is_pass
        assert result.is_blocked
        assert result.result == "BLOCKED"
        assert "Diff retrieval failed" in result.summary

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_run_adversarial_validation_301_files_requires_human_review(self, mock_run_prompt, mock_build_ctx):
        """A model cannot authorize merge from a raw diff capped at 300 files."""
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=301,
            pr_title="Large PR",
            pr_body="Fixes #1",
            pr_diff="diff content for the first 300 files",
            issue_context="Issue specification: Must do X.",
            requires_human_review=True,
        )

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 301, "title": "Large PR", "body": "Fixes #1"},
            AutomationConfig(),
            backend_manager=MagicMock(),
        )

        assert result.result == "BLOCKED"
        assert result.is_blocked
        assert result.diagnostic_category == "human_review_required"
        assert "human review is required" in result.summary
        mock_run_prompt.assert_not_called()

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_run_adversarial_validation_missing_authoritative_count_blocks(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=302,
            pr_title="Count unavailable",
            pr_body="Fixes #1",
            pr_diff="diff content",
            issue_context="Issue specification: Must do X.",
            evidence_retrieval_error="Authoritative changed-file count retrieval failed: unavailable",
        )

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 302, "title": "Count unavailable", "body": "Fixes #1"},
            AutomationConfig(),
            backend_manager=MagicMock(),
        )

        assert result.result == "BLOCKED"
        assert result.diagnostic_category == "evidence_retrieval_failure"
        mock_run_prompt.assert_not_called()

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.cli_helpers.resolve_adversarial_validation_availability")
    def test_run_adversarial_validation_no_backend_available_fails_closed(self, mock_availability, mock_build_ctx):
        """No strong backend configured or available must fail closed to BLOCKED."""
        from auto_coder.cli_helpers import AdversarialValidationAvailability

        mock_availability.return_value = AdversarialValidationAvailability(backend_manager=None, exhausted=False)
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="diff content",
            changed_tests=[],
            issue_context="Spec content",
        )

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": "Fixes #1", "head_sha": "b" * 40}

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=None)
        assert not result.is_pass
        assert result.is_blocked
        assert result.result == "BLOCKED"
        assert "No strong adversarial validation backend configured" in result.summary

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.cli_helpers.resolve_adversarial_validation_availability")
    def test_run_adversarial_validation_reports_exhaustion_instead_of_blocked(self, mock_availability, mock_build_ctx):
        """REQ-001, REQ-004: whole-set quota exhaustion must publish EXHAUSTED, not BLOCKED."""
        from auto_coder.cli_helpers import AdversarialValidationAvailability

        retry_epoch = 1234567890.0
        mock_availability.return_value = AdversarialValidationAvailability(backend_manager=None, exhausted=True, retry_not_before_epoch=retry_epoch)
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=101,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="diff content",
            changed_tests=[],
            issue_context="Spec content",
        )

        config = AutomationConfig()
        pr_data = {"number": 101, "title": "Add feature", "body": "Fixes #1", "head_sha": "c" * 40}

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=None)

        assert result.result == "EXHAUSTED"
        assert result.is_exhausted
        assert result.is_blocked
        assert not result.is_pass
        assert not result.needs_fix
        assert not result.needs_tests
        assert not result.allows_auto_merge
        assert result.retry_not_before_epoch == retry_epoch

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    @patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
    def test_concrete_finding_prevents_later_dynamic_uncertainty_from_erasing_it(self, mock_run_tests, mock_run_prompt, mock_build_ctx):
        """A concrete finding wins immediately and is not downgraded by a later check."""
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="diff content",
            changed_tests=["tests/test_feature.py"],
            issue_context="Issue specification: Must do X.",
            issue_requirements=[IssueRequirement(requirement_id="REQ-001-test", text="Must do X")],
        )
        mock_run_prompt.side_effect = [
            """{
  "result": "INCONCLUSIVE",
  "summary": "Suspected defect in state reload",
  "dynamic_check_requested": "tests/test_feature.py",
  "findings": [
    {
      "finding_identity": "test-finding",
      "correction_identity": "test-correction",
      "violated_requirement": "State reload invariant",
          "requirement_id": "REQ-001-test",
      "evidence_classification": "DEMONSTRATED",
          "reachability": "The focused reload test executes the production reload path",
          "required_behavior": "Preserve reloaded state",
          "actual_behavior": "Reload produces X",
          "evidence": "The supplied path or focused dynamic check demonstrates X",
      "counterexample": "Given state S, when reload occurs, then persisted timestamp is lost",
      "test_gap": "Test does not check reload",
      "suggested_regression_scenario": "Test state reload",
      "anchor_path": "src/feature.py"
    }
  ]
}""",
            '{"result": "PASS", "summary": "Reviewer confirmed reload output satisfies spec", "requirement_coverage_complete": true, "unverified_requirements": [], "findings": []}',
        ]
        # run_local_tests returns dict with output and errors
        mock_run_tests.return_value = DynamicCheckExecution(success=True, output="PASSED tests/test_feature.py::test_reload_scenario", errors="DeprecationWarning: something deprecated", executed_sha="b" * 40, started=True, completed=True, returncode=0, execution_outcome="completed")

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": "Fixes #1", "head_sha": "b" * 40}

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=MagicMock())
        assert result.needs_fix
        assert result.result == "NEEDS_FIX"
        assert mock_run_prompt.call_count == 1
        mock_run_tests.assert_not_called()

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_pass_is_rejected_when_material_file_evidence_is_incomplete(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Large change",
            pr_diff="bounded evidence",
            all_changed_files=["src/huge.py", "tests/test_feature.py"],
            changed_tests=["tests/test_feature.py"],
            issue_context="Issue specification",
            is_diff_truncated=True,
            unverified_files=["src/huge.py"],
        )
        mock_run_prompt.return_value = '{"result": "PASS", "summary": "Looks correct", "findings": []}'

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "title": "Large change"},
            AutomationConfig(),
            backend_manager=MagicMock(),
        )

        assert result.result == "ERROR"
        assert result.is_blocked
        assert result.diagnostic_category == "changed_file_completion_session_unavailable"

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_controller_recovers_exact_paths_in_one_same_session_round(self, mock_run_prompt, mock_build_ctx):
        context = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Large change",
            pr_diff="partial evidence",
            all_changed_files=["src/one.py", "src/two.py"],
            issue_context="Issue specification",
            unverified_files=["src/one.py", "src/two.py"],
            issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Behavior remains correct")],
            validation_snapshot="snapshot-1",
            controller_file_evidence=[
                FileDiffEvidence(path="src/one.py", patch="complete one", is_complete=True),
                FileDiffEvidence(path="src/two.py", patch="complete two", is_complete=True),
            ],
        )
        mock_build_ctx.return_value = context
        mock_run_prompt.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Initially complete",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "initial evidence"}],
                "findings": [],
            }
        )
        manager = MagicMock()
        manager._last_session_id = "session-1"
        manager.get_current_backend_identity.return_value = ("codex", "codex", "model")
        manager.continue_session.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Coverage completed",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "retained plus recovered evidence"}],
                "evidence_recovery": [{"path": path, "source": "current-PR retrieval", "status": "RECOVERED", "evidence": f"complete {path}", "requirement_ids": ["REQ-001"]} for path in context.unverified_files],
                "findings": [],
            }
        )

        result = run_adversarial_validation("owner/repo", {"number": 100, "head_sha": "head-1"}, AutomationConfig(), backend_manager=manager)

        assert result.result == "PASS"
        assert manager.continue_session.call_count == 1
        completion_prompt = manager.continue_session.call_args.args[1]
        assert '"src/one.py"' in completion_prompt
        assert '"src/two.py"' in completion_prompt
        assert "complete one" in completion_prompt
        assert "complete two" in completion_prompt

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_completion_rejects_negated_verification_as_irrelevance_basis(self, mock_run_prompt, mock_build_ctx):
        """REQ-004/REQ-005: production completion must not let a verification
        marker mask the absence of an independent same-snapshot scope basis."""
        context = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Incomplete material change",
            pr_diff="partial evidence",
            all_changed_files=["src/state.py"],
            issue_context="Issue specification",
            unverified_files=["src/state.py"],
            issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Preserve state")],
            validation_snapshot="snapshot-1",
            controller_file_evidence=[FileDiffEvidence(path="src/state.py", patch="", is_complete=False)],
        )
        mock_build_ctx.return_value = context
        mock_run_prompt.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Initially claimed complete",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "initial claim"}],
                "findings": [],
            }
        )
        manager = MagicMock()
        manager._last_session_id = "session-1"
        manager._last_continue_session_resumed = True
        manager.get_current_backend_identity.return_value = ("codex", "codex", "model")
        manager.continue_session.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Unsupported verification supposedly discharged the path",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "prior review claim"}],
                "evidence_recovery": [
                    {
                        "path": "src/state.py",
                        "source": "current-PR retrieval",
                        "status": "IRRELEVANT",
                        "evidence": "Verified by no independent evidence.",
                        "requirement_ids": ["REQ-001"],
                    }
                ],
                "findings": [],
            }
        )

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "head_sha": "head-1"},
            AutomationConfig(),
            backend_manager=manager,
        )

        assert manager.continue_session.call_count == 1
        assert result.result == "ERROR"
        assert result.diagnostic_category == "absence_only_irrelevance_rejected"
        assert result.diagnostic_reason == ("Paths marked IRRELEVANT without a recognized independent scope basis while their evidence is unavailable: src/state.py")

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_completion_transitions_unavailable_path_to_recovered_with_new_finding(self, mock_run_prompt, mock_build_ctx):
        """REQ-003/REQ-006/REQ-010: a path left UNAVAILABLE by the initial round
        is exactly what the completion round exists to resolve, so its status
        transitioning to RECOVERED must not be treated as a contradiction; and
        a demonstrated finding the completion round reveals from that newly
        supplied evidence must win, not be discarded."""
        context = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Large change",
            pr_diff="partial evidence",
            all_changed_files=["src/one.py"],
            issue_context="Issue specification",
            unverified_files=["src/one.py"],
            issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Behavior remains correct")],
            validation_snapshot="snapshot-1",
            controller_file_evidence=[
                FileDiffEvidence(path="src/one.py", patch="complete one", is_complete=True),
            ],
        )
        mock_build_ctx.return_value = context
        mock_run_prompt.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Initially incomplete for src/one.py",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "initial evidence"}],
                "evidence_recovery": [{"path": "src/one.py", "source": "current-PR retrieval", "status": "UNAVAILABLE", "evidence": "retrieval failed initially", "requirement_ids": []}],
                "findings": [],
            }
        )
        manager = MagicMock()
        manager._last_session_id = "session-1"
        manager.get_current_backend_identity.return_value = ("codex", "codex", "model")
        manager.continue_session.return_value = json.dumps(
            {
                "result": "NEEDS_FIX",
                "summary": "Recovered patch reveals a violation",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VIOLATED", "evidence": "recovered patch shows a defect"}],
                "evidence_recovery": [{"path": "src/one.py", "source": "current-PR retrieval", "status": "RECOVERED", "evidence": "complete one revealing violation", "requirement_ids": ["REQ-001"]}],
                "findings": [
                    {
                        "finding_identity": "test-finding",
                        "correction_identity": "test-correction",
                        "violated_requirement": "Behavior remains correct",
                        "requirement_id": "REQ-001",
                        "evidence_classification": "DEMONSTRATED",
                        "reachability": "The recovered patch is on the production path",
                        "required_behavior": "Preserve correct behavior",
                        "actual_behavior": "The recovered change breaks it",
                        "evidence": "The recovered src/one.py patch demonstrates the defect",
                        "counterexample": "Given input X, when src/one.py runs, then output is wrong",
                        "test_gap": "No test exercises this path",
                        "suggested_regression_scenario": "Add a test for src/one.py",
                        "anchor_path": "src/one.py",
                    }
                ],
            }
        )

        result = run_adversarial_validation("owner/repo", {"number": 100, "head_sha": "head-1"}, AutomationConfig(), backend_manager=manager)

        assert result.result == "NEEDS_FIX"
        assert len(result.findings) == 1
        recovered = {entry.path: entry.status for entry in result.evidence_recovery}
        assert recovered == {"src/one.py": "RECOVERED"}

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_completion_rejects_response_from_a_rotated_backend_session(self, mock_run_prompt, mock_build_ctx):
        """REQ-003: the completion round must continue the same reviewer session;
        a fresh session's PASS (from a rotated backend or rejected resume) must
        never be accepted."""
        context = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Large change",
            pr_diff="partial evidence",
            all_changed_files=["src/one.py"],
            issue_context="Issue specification",
            unverified_files=["src/one.py"],
            issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Behavior remains correct")],
            validation_snapshot="snapshot-1",
            controller_file_evidence=[
                FileDiffEvidence(path="src/one.py", patch="complete one", is_complete=True),
            ],
        )
        mock_build_ctx.return_value = context
        mock_run_prompt.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Initially complete",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "initial evidence"}],
                "findings": [],
            }
        )
        manager = MagicMock()
        manager._last_session_id = "session-1"
        manager._last_continue_session_resumed = False  # backend fell back to a fresh session
        manager.get_current_backend_identity.return_value = ("codex", "codex", "model")
        manager.continue_session.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Coverage completed on a fresh session",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "recovered evidence"}],
                "evidence_recovery": [{"path": "src/one.py", "source": "current-PR retrieval", "status": "RECOVERED", "evidence": "complete src/one.py", "requirement_ids": ["REQ-001"]}],
                "findings": [],
            }
        )

        result = run_adversarial_validation("owner/repo", {"number": 100, "head_sha": "head-1"}, AutomationConfig(), backend_manager=manager)

        assert result.result == "ERROR"
        assert result.diagnostic_category == "changed_file_completion_session_discontinuity"

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_completion_round_preserves_prior_recovered_path(self, mock_run_prompt, mock_build_ctx):
        """REQ-003 forbids silently discarding or resetting already recovered
        changed-file evidence bound to the same snapshot: recovering one
        remaining path in the completion round must not invalidate or lose a
        different path the initial round already recovered."""
        context = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Large change",
            pr_diff="partial evidence",
            all_changed_files=["src/one.py", "src/two.py"],
            issue_context="Issue specification",
            unverified_files=["src/one.py", "src/two.py"],
            issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Behavior remains correct")],
            validation_snapshot="snapshot-1",
            controller_file_evidence=[
                FileDiffEvidence(path="src/one.py", patch="complete one", is_complete=True),
                FileDiffEvidence(path="src/two.py", patch="complete two", is_complete=True),
            ],
        )
        mock_build_ctx.return_value = context
        # The initial reviewer round already independently recovered src/one.py.
        mock_run_prompt.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Initially complete",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "initial evidence"}],
                "evidence_recovery": [{"path": "src/one.py", "source": "initial review", "status": "RECOVERED", "evidence": "recovered during initial review", "requirement_ids": ["REQ-001"]}],
                "findings": [],
            }
        )
        manager = MagicMock()
        manager._last_session_id = "session-1"
        manager.get_current_backend_identity.return_value = ("codex", "codex", "model")
        # The completion round only needs to recover src/two.py, but echoes the
        # prior src/one.py recovery in its complete-schema response.
        manager.continue_session.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Coverage completed",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "retained plus recovered evidence"}],
                "evidence_recovery": [
                    {"path": "src/one.py", "source": "initial review", "status": "RECOVERED", "evidence": "recovered during initial review", "requirement_ids": ["REQ-001"]},
                    {"path": "src/two.py", "source": "current-PR retrieval", "status": "RECOVERED", "evidence": "complete src/two.py", "requirement_ids": ["REQ-001"]},
                ],
                "findings": [],
            }
        )

        result = run_adversarial_validation("owner/repo", {"number": 100, "head_sha": "head-1"}, AutomationConfig(), backend_manager=manager)

        assert result.result == "PASS"
        recovered_paths = {entry.path for entry in result.evidence_recovery if entry.status == "RECOVERED"}
        assert recovered_paths == {"src/one.py", "src/two.py"}

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_unresolvable_file_count_reaches_completion_but_blocks_final_pass(self, mock_run_prompt, mock_build_ctx):
        """REQ-002/REQ-008: a persistent pagination failure must not immediately
        block validation before the reviewer ever runs; the successfully
        retrieved evidence must still reach the single completion round, but
        the genuinely unresolvable accounting gap must still make a final PASS
        impossible."""
        context = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Large change",
            pr_diff="partial evidence",
            all_changed_files=["src/complete.py"],
            issue_context="Issue specification",
            unverified_files=["src/complete.py"],
            issue_requirements=[IssueRequirement(requirement_id="REQ-001", text="Behavior remains correct")],
            validation_snapshot="snapshot-1",
            controller_file_evidence=[
                FileDiffEvidence(path="src/complete.py", patch="complete patch", is_complete=True),
            ],
            unresolvable_file_count=1,
        )
        mock_build_ctx.return_value = context
        mock_run_prompt.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Initially complete",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "initial evidence"}],
                "findings": [],
            }
        )
        manager = MagicMock()
        manager._last_session_id = "session-1"
        manager.get_current_backend_identity.return_value = ("codex", "codex", "model")
        manager.continue_session.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Coverage completed",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "retained plus recovered evidence"}],
                "evidence_recovery": [{"path": "src/complete.py", "source": "current-PR retrieval", "status": "RECOVERED", "evidence": "complete src/complete.py", "requirement_ids": ["REQ-001"]}],
                "findings": [],
            }
        )

        result = run_adversarial_validation("owner/repo", {"number": 100, "head_sha": "head-1"}, AutomationConfig(), backend_manager=manager)

        # The completion round did run (proving the retrieved evidence reached
        # it), but the unresolvable gap still prevents a false PASS.
        assert manager.continue_session.call_count == 1
        assert result.result == "ERROR"
        assert result.diagnostic_category == "pass_with_unresolvable_changed_file_count"

    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_stale_raw_diff_for_an_already_decided_file_is_rejected_at_finalization(self, mock_run_prompt):
        """REQ-002/REQ-010/REQ-011/REQ-012: the finalization snapshot recheck
        must catch a changed raw diff for a file the initial round already
        decided from, even when the authoritative REST listing, PR metadata,
        and Issue Requirement manifest are all unchanged. This exercises the
        real (unmocked) build_adversarial_validation_context / snapshot-digest
        boundary rather than a preconstructed context, so it can actually
        detect this class of staleness."""

        class FakeClient:
            def __init__(self, diff_content: str):
                self.diff_content = diff_content

            def _diff(self) -> str:
                return f"diff --git a/src/a.py b/src/a.py\n+++ b/src/a.py\n+{self.diff_content}\n"

            def get_pr_diff(self, repo_name, pr_number):
                return self._diff()

            def get_pr_diff_strict(self, repo_name, pr_number):
                return self._diff()

            def get_pr_changed_file_count(self, repo_name, pr_number):
                return 2

            def get_pr_changed_file_count_strict(self, repo_name, pr_number):
                return 2

            def _records(self):
                return [
                    {"filename": "src/a.py", "additions": 1, "deletions": 0, "patch": f"+{self.diff_content}"},
                    {"filename": "src/b.py", "additions": 1, "deletions": 0, "patch": "+b_line"},
                ]

            def get_pr_changed_files(self, repo_name, pr_number):
                return self._records()

            def get_pr_changed_files_strict(self, repo_name, pr_number):
                return self._records()

            def get_issue_strict(self, repo_name, issue_number):
                return {"title": "Spec", "body": "## Requirements\nREQ-001: Preserve A's behavior.", "pull_request": None}

            def get_issue_dispatch_snapshot_strict(self, repo_name, issue_number):
                return self.get_issue_strict(repo_name, issue_number)

            def get_parent_issue_details(self, repo_name, issue_number):
                return None

            def get_pull_request_metadata_strict(self, repo_name, pr_number):
                return {"number": pr_number, "head": {"sha": "head-1"}, "base": {"sha": "base-1"}}

        # The cached diff (served for the initial round) differs from the
        # fresh diff (served for the finalization recheck) for the exact same
        # file, simulating a stale cached observation despite an unchanged
        # authoritative REST listing, PR metadata, and Issue manifest.
        client = FakeClient("old_a_line")
        real_diff = FakeClient("new_a_line")._diff()

        def make_diff_strict(repo_name, pr_number):
            return real_diff

        client.get_pr_diff_strict = make_diff_strict  # type: ignore[method-assign]

        mock_run_prompt.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "src/a.py verified from the (cached) diff",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "src/a.py's diff shows correct behavior"}],
                "findings": [],
            }
        )
        manager = MagicMock()
        manager._last_session_id = "session-1"
        manager.get_current_backend_identity.return_value = ("codex", "codex", "model")
        manager.continue_session.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "src/b.py recovered",
                "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "src/a.py's diff shows correct behavior"}],
                "evidence_recovery": [{"path": "src/b.py", "source": "current-PR retrieval", "status": "RECOVERED", "evidence": "complete src/b.py", "requirement_ids": ["REQ-001"]}],
                "findings": [],
            }
        )

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "head_sha": "head-1", "body": "Fixes #10"},
            AutomationConfig(),
            github_client=client,
            backend_manager=manager,
        )

        assert result.result == "ERROR"
        assert result.diagnostic_category == "validation_snapshot_stale"

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_pass_without_structured_requirement_coverage_is_rejected(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Two requirements",
            pr_diff="complete bounded evidence",
            all_changed_files=["src/feature.py"],
            issue_context="R1: persist state. R2: emit an audit event.",
            issue_requirements=[
                IssueRequirement(requirement_id="REQ-001-r1", text="R1: persist state"),
                IssueRequirement(requirement_id="REQ-002-r2", text="R2: emit an audit event"),
            ],
        )
        mock_run_prompt.return_value = '{"result": "PASS", "summary": "Reviewed R1", "findings": []}'

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "title": "Two requirements"},
            AutomationConfig(),
            backend_manager=MagicMock(),
        )

        assert result.result == "ERROR"
        assert result.diagnostic_category == "pass_with_incomplete_requirement_coverage"

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_false_complete_boolean_cannot_hide_omitted_requirement_id(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Two requirements",
            pr_diff="complete bounded evidence",
            all_changed_files=["src/feature.py"],
            issue_context="R1: persist state. R2: emit an audit event.",
            issue_requirements=[
                IssueRequirement(requirement_id="REQ-001-r1", text="R1: persist state"),
                IssueRequirement(requirement_id="REQ-002-r2", text="R2: emit an audit event"),
            ],
        )
        mock_run_prompt.return_value = """{
  "result": "PASS",
  "summary": "R1 is correct",
  "requirement_coverage_complete": true,
  "requirement_coverage": [
    {"requirement_id": "REQ-001-r1", "status": "VERIFIED", "evidence": "R1 patch inspected"}
  ],
  "findings": []
}"""

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "title": "Two requirements"},
            AutomationConfig(),
            backend_manager=MagicMock(),
        )

        assert result.result == "ERROR"
        assert result.diagnostic_category == "pass_with_incomplete_requirement_coverage"

    @pytest.mark.parametrize("top_level_result", ["PASS", "INCONCLUSIVE"])
    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_violated_coverage_without_finding_fails_closed_to_error(self, mock_run_prompt, mock_build_ctx, top_level_result):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Two requirements",
            pr_diff="complete bounded evidence",
            all_changed_files=["src/feature.py"],
            issue_context="R1: persist state. R2: emit an audit event.",
            issue_requirements=[
                IssueRequirement(requirement_id="REQ-001-r1", text="R1: persist state"),
                IssueRequirement(requirement_id="REQ-002-r2", text="R2: emit an audit event"),
            ],
        )
        mock_run_prompt.return_value = json.dumps(
            {
                "result": top_level_result,
                "summary": "R2 is violated but no finding was emitted",
                "requirement_coverage": [
                    {"requirement_id": "REQ-001-r1", "status": "VERIFIED", "evidence": "R1 patch inspected"},
                    {"requirement_id": "REQ-002-r2", "status": "VIOLATED", "evidence": "Audit event is dropped"},
                ],
                "findings": [],
            }
        )

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "title": "Two requirements"},
            AutomationConfig(),
            backend_manager=MagicMock(),
        )

        assert result.result == "ERROR"
        assert result.diagnostic_category == "violated_requirement_without_finding"
        assert "REQ-002-r2" in (result.diagnostic_reason or "")

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_unknown_violated_requirement_id_cannot_disappear_into_pass(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Two requirements",
            pr_diff="complete bounded evidence",
            all_changed_files=["src/feature.py"],
            issue_context="R1: persist state. R2: emit an audit event.",
            issue_requirements=[
                IssueRequirement(requirement_id="REQ-001-r1", text="R1: persist state"),
                IssueRequirement(requirement_id="REQ-002-r2", text="R2: emit an audit event"),
            ],
        )
        mock_run_prompt.return_value = json.dumps(
            {
                "result": "PASS",
                "summary": "Expected IDs are covered but a typo ID reports a violation",
                "requirement_coverage": [
                    {"requirement_id": "REQ-001-r1", "status": "VERIFIED", "evidence": "R1 inspected"},
                    {"requirement_id": "REQ-002-r2", "status": "VERIFIED", "evidence": "R2 inspected"},
                    {"requirement_id": "REQ-002-typo", "status": "VIOLATED", "evidence": "Audit event is dropped"},
                ],
                "findings": [],
            }
        )

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "title": "Two requirements"},
            AutomationConfig(),
            backend_manager=MagicMock(),
        )

        assert result.result == "ERROR"
        assert result.diagnostic_category == "unknown_requirement_coverage_id"
        assert "REQ-002-typo" in (result.diagnostic_reason or "")

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_demonstrated_finding_for_unknown_requirement_cannot_block_as_needs_fix(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="One requirement",
            pr_diff="complete bounded evidence",
            all_changed_files=["src/feature.py"],
            issue_context="REQ-001: Persist state",
            issue_requirements=[IssueRequirement(requirement_id="REQ-001-r1", text="Persist state")],
        )
        mock_run_prompt.return_value = json.dumps(
            {
                "result": "NEEDS_FIX",
                "summary": "An invented hardening invariant is violated",
                "requirement_coverage": [{"requirement_id": "REQ-001-r1", "status": "VERIFIED", "evidence": "Persistence is correct"}],
                "findings": [
                    {
                        "requirement_id": "REQ-999-invented",
                        "finding_identity": "test-finding",
                        "correction_identity": "test-correction",
                        "violated_requirement": "All caches should have extra defensive guards",
                        "evidence_classification": "DEMONSTRATED",
                        "reachability": "The cache entry point accepts an empty key",
                        "required_behavior": "Reject empty keys",
                        "actual_behavior": "Accept an empty key",
                        "evidence": "The implementation has no empty-key guard",
                        "counterexample": "Given an empty key, the cache accepts it",
                        "anchor_path": "src/feature.py",
                    }
                ],
            }
        )

        result = run_adversarial_validation("owner/repo", {"number": 100, "title": "One requirement"}, AutomationConfig(), backend_manager=MagicMock())

        assert result.result == "ERROR"
        assert not result.needs_fix
        assert result.findings == []
        assert result.diagnostic_category == "unknown_finding_requirement_id"
        assert "REQ-999-invented" in (result.diagnostic_reason or "")

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_normalized_inconclusive_without_recovery_contract_is_rejected(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Two requirements",
            pr_diff="complete bounded evidence",
            all_changed_files=["src/feature.py"],
            issue_context="R1: persist state. R2: emit an audit event.",
            issue_requirements=[
                IssueRequirement(requirement_id="REQ-001-r1", text="R1: persist state"),
                IssueRequirement(requirement_id="REQ-002-r2", text="R2: emit an audit event"),
            ],
        )
        mock_run_prompt.return_value = """{
  "result": "PASS",
  "summary": "R1 was verified but R2 was not inspected",
  "requirement_coverage": [
    {"requirement_id": "REQ-001-r1", "status": "VERIFIED", "evidence": "Persistence patch inspected"},
    {"requirement_id": "REQ-002-r2", "status": "UNVERIFIED", "evidence": "Audit behavior was not inspected"}
  ],
  "findings": []
}"""

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "title": "Two requirements"},
            AutomationConfig(),
            backend_manager=MagicMock(),
        )

        assert result.result == "ERROR"
        assert result.diagnostic_category == "pass_with_incomplete_requirement_coverage"
        assert result.diagnostic_reason == "Material Issue requirement IDs remain unverified: REQ-002-r2"

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    def test_unverified_suspicion_without_recovery_contract_is_rejected(self, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Large change",
            pr_diff="bounded evidence",
            all_changed_files=["src/huge.py", "tests/service_test.py"],
            changed_tests=["tests/service_test.py"],
            issue_context="Issue requires service and HTTP tests",
            unverified_files=["src/huge.py"],
        )
        mock_run_prompt.return_value = """{
  "result": "INCONCLUSIVE",
  "summary": "Implementation file is partial, but required HTTP coverage is absent",
  "findings": [{
    "finding_identity": "test-finding",
    "correction_identity": "test-correction",
      "violated_requirement": "HTTP-level tests are required",
    "evidence_classification": "UNVERIFIED",
    "counterexample": "Given the complete test manifest, when required categories are compared, then an HTTP test is required, but only a service test exists, and CI passes because no HTTP test runs",
    "test_gap": "The changed-test manifest has no HTTP test",
    "suggested_regression_scenario": "Add an HTTP connector regression test"
  }]
}"""

        result = run_adversarial_validation(
            "owner/repo",
            {"number": 100, "title": "Large change"},
            AutomationConfig(),
            backend_manager=MagicMock(),
        )

        assert result.result == "ERROR"
        assert not result.needs_fix
        assert result.findings == []
        assert result.diagnostic_category == "inconclusive_without_exhausted_evidence_recovery"

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    @patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
    def test_dynamic_followup_overturns_initial_addressed_disposition(self, mock_run_tests, mock_run_prompt, mock_build_ctx):
        """The dynamic check disproves an initial ADDRESSED claim; the
        follow-up's fresh STILL_VALID must win, never the stale initial one."""
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="diff content",
            changed_tests=["tests/test_feature.py"],
            issue_context="Issue specification: Must do X.",
        )
        mock_run_prompt.return_value = """{
  "result": "PASS",
  "summary": "Need dynamic verification of claimed thread",
  "dynamic_check_requested": "tests/test_feature.py",
  "findings": [],
  "thread_dispositions": [
    {"thread_id": "thread-1", "status": "ADDRESSED", "rationale": "Looks fixed", "evidence": "Code inspection"}
  ]
}"""
        mock_run_tests.return_value = DynamicCheckExecution(success=False, output="FAILED tests/test_feature.py::test_reload", executed_sha="b" * 40, started=True, completed=True, returncode=1, execution_outcome="completed")

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": "Fixes #1", "head_sha": "b" * 40}

        manager = MagicMock()
        manager._last_session_id = "review-session"
        manager.continue_session.return_value = """{
  "result": "PASS",
  "summary": "Dynamic check disproves the claimed fix",
  "findings": [],
  "thread_dispositions": [
    {"thread_id": "thread-1", "status": "STILL_VALID", "rationale": "The dynamic test reproduces the original defect", "evidence": "FAILED tests/test_feature.py::test_reload"}
  ]
}"""

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=manager)

        assert len(result.thread_dispositions) == 1
        assert result.thread_dispositions[0].status == "STILL_VALID"

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    @patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
    def test_dynamic_followup_confirms_initial_inconclusive_as_addressed(self, mock_run_tests, mock_run_prompt, mock_build_ctx):
        """The dynamic check proves an initially INCONCLUSIVE thread is fixed."""
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="diff content",
            changed_tests=["tests/test_feature.py"],
            issue_context="Issue specification: Must do X.",
        )
        mock_run_prompt.return_value = """{
  "result": "PASS",
  "summary": "Need dynamic verification of claimed thread",
  "dynamic_check_requested": "tests/test_feature.py",
  "findings": [],
  "thread_dispositions": [
    {"thread_id": "thread-1", "status": "INCONCLUSIVE", "rationale": "Cannot tell from the diff alone", "evidence": "No dynamic evidence yet"}
  ]
}"""
        mock_run_tests.return_value = DynamicCheckExecution(success=True, output="PASSED tests/test_feature.py::test_reload", executed_sha="b" * 40, started=True, completed=True, returncode=0, execution_outcome="completed")

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": "Fixes #1", "head_sha": "b" * 40}

        manager = MagicMock()
        manager._last_session_id = "review-session"
        manager.continue_session.return_value = """{
  "result": "PASS",
  "summary": "Dynamic check proves the fix",
  "findings": [],
  "thread_dispositions": [
    {"thread_id": "thread-1", "status": "ADDRESSED", "rationale": "The dynamic test now exercises and passes the original failing path", "evidence": "PASSED tests/test_feature.py::test_reload"}
  ]
}"""

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=manager)

        assert len(result.thread_dispositions) == 1
        assert result.thread_dispositions[0].status == "ADDRESSED"

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    @patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
    def test_dynamic_followup_omitting_dispositions_does_not_resurrect_stale_ones(self, mock_run_tests, mock_run_prompt, mock_build_ctx):
        """If the follow-up response omits thread_dispositions entirely, the
        claimed thread must fail closed to unresolved rather than silently
        keep the initial (now unverified) disposition."""
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="diff content",
            changed_tests=["tests/test_feature.py"],
            issue_context="Issue specification: Must do X.",
        )
        mock_run_prompt.return_value = """{
  "result": "PASS",
  "summary": "Need dynamic verification of claimed thread",
  "dynamic_check_requested": "tests/test_feature.py",
  "findings": [],
  "thread_dispositions": [
    {"thread_id": "thread-1", "status": "ADDRESSED", "rationale": "Looks fixed", "evidence": "Code inspection"}
  ]
}"""
        mock_run_tests.return_value = DynamicCheckExecution(success=True, output="PASSED", executed_sha="b" * 40, started=True, completed=True, returncode=0, execution_outcome="completed")

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": "Fixes #1", "head_sha": "b" * 40}

        manager = MagicMock()
        manager._last_session_id = "review-session"
        manager.continue_session.return_value = """{
  "result": "PASS",
  "summary": "Dynamic check passed",
  "findings": []
}"""

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=manager)

        assert result.thread_dispositions == []

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    @patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
    def test_run_adversarial_validation_dynamic_check_failure_routes_to_reviewer(self, mock_run_tests, mock_run_prompt, mock_build_ctx):
        """Failing dynamic check is sent to the reviewer for semantic determination against the counterexample."""
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="diff content",
            changed_tests=["tests/test_feature.py"],
            issue_context="Issue specification: Must do X.",
            issue_requirements=[IssueRequirement(requirement_id="REQ-001-test", text="Must do X")],
        )
        mock_run_prompt.side_effect = [
            """{
  "result": "INCONCLUSIVE",
  "summary": "Need dynamic verification",
  "dynamic_check_requested": "tests/test_feature.py",
  "findings": []
}""",
            """{
  "result": "NEEDS_FIX",
  "summary": "Test failure confirmed the suspected specification violation",
  "findings": [
    {
      "finding_identity": "test-finding",
      "correction_identity": "test-correction",
      "violated_requirement": "State reload invariant",
          "requirement_id": "REQ-001-test",
      "evidence_classification": "DEMONSTRATED",
          "reachability": "The focused reload test executes the production reload path",
          "required_behavior": "Preserve reloaded state",
          "actual_behavior": "Reload produces X",
          "evidence": "The supplied path or focused dynamic check demonstrates X",
      "counterexample": "Given state S, produces X",
      "test_gap": "Test failed on reload",
        "suggested_regression_scenario": "Fix reload logic",
        "anchor_path": "src/feature.py"
    }
  ]
}""",
        ]
        mock_run_tests.return_value = DynamicCheckExecution(success=False, output="FAILED tests/test_feature.py::test_reload", errors="AssertionError: 1 != 2", executed_sha="b" * 40, started=True, completed=True, returncode=1, execution_outcome="completed")

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": "Fixes #1", "head_sha": "b" * 40}

        manager = MagicMock()
        manager._last_session_id = "review-session"
        manager.continue_session.return_value = """{
  "result": "NEEDS_FIX",
  "summary": "Test failure confirmed the suspected specification violation",
  "findings": [{
    "finding_identity": "test-finding",
    "correction_identity": "test-correction",
      "violated_requirement": "State reload invariant",
          "requirement_id": "REQ-001-test",
      "evidence_classification": "DEMONSTRATED",
          "reachability": "The focused reload test executes the production reload path",
          "required_behavior": "Preserve reloaded state",
          "actual_behavior": "Reload produces X",
          "evidence": "The supplied path or focused dynamic check demonstrates X",
    "counterexample": "Given state S, produces X",
    "test_gap": "Test failed on reload",
    "suggested_regression_scenario": "Fix reload logic",
    "anchor_path": "src/feature.py"
  }]
}"""
        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=manager)
        assert result.needs_fix
        assert result.result == "NEEDS_FIX"
        assert len(result.findings) == 1
        assert mock_run_prompt.call_count == 1
        manager.continue_session.assert_called_once()

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    @patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
    def test_run_adversarial_validation_dynamic_check_exception_fails_closed(self, mock_run_tests, mock_run_prompt, mock_build_ctx):
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="diff content",
            changed_tests=["tests/test_feature.py"],
            issue_context="Issue specification: Must do X.",
        )
        mock_run_prompt.return_value = '{"result": "INCONCLUSIVE", "summary": "Need dynamic test", "dynamic_check_requested": "tests/test_feature.py", "findings": []}'
        mock_run_tests.side_effect = RuntimeError("Test runner crashed")

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": "Fixes #1", "head_sha": "b" * 40}

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=MagicMock())
        assert not result.is_pass
        assert result.is_blocked
        assert result.result == "BLOCKED"
        assert result.diagnostic_category == "dynamic_check_execution_failed"
        assert result.verification_execution.started is None
        assert result.verification_execution.completed is None
        assert result.verification_execution.returncode is None
        assert result.verification_execution.execution_outcome == "unknown"
        assert result.verification_execution.verification_phase == "execution"

    @patch("auto_coder.adversarial_validator.build_adversarial_validation_context")
    @patch("auto_coder.adversarial_validator.run_llm_prompt")
    @patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check")
    def test_dynamic_check_exception_discards_initial_thread_dispositions(self, mock_run_tests, mock_run_prompt, mock_build_ctx):
        """If the dynamic check that would re-adjudicate a claimed thread
        fails before a final disposition is obtained, the provisional initial
        disposition must not survive: it must never be able to resolve a
        thread when the PR-level result itself is BLOCKED."""
        mock_build_ctx.return_value = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Add feature",
            pr_body="Fixes #1",
            pr_diff="diff content",
            changed_tests=["tests/test_feature.py"],
            issue_context="Issue specification: Must do X.",
        )
        mock_run_prompt.return_value = """{
  "result": "PASS",
  "summary": "Need dynamic verification of claimed thread",
  "dynamic_check_requested": "tests/test_feature.py",
  "findings": [],
  "thread_dispositions": [
    {"thread_id": "thread-1", "status": "ADDRESSED", "rationale": "Looks fixed", "evidence": "Code inspection"}
  ]
}"""
        mock_run_tests.side_effect = RuntimeError("Test runner crashed")

        config = AutomationConfig()
        pr_data = {"number": 100, "title": "Add feature", "body": "Fixes #1", "head_sha": "b" * 40}

        result = run_adversarial_validation("owner/repo", pr_data, config, backend_manager=MagicMock())

        assert result.result == "BLOCKED"
        assert result.thread_dispositions == []


class TestParseThreadDispositions:
    """Tests for parsing the optional `thread_dispositions` field (issue #1619)."""

    def test_valid_thread_dispositions_are_parsed(self):
        json_resp = json.dumps(
            {
                "result": "PASS",
                "summary": "Looks good",
                "findings": [],
                "thread_dispositions": [
                    {
                        "thread_id": "thread-1",
                        "status": "addressed",
                        "rationale": "The counter reset bug is fixed in the current head",
                        "evidence": "Traced the retry path in counter.py:42; it now resets before increment",
                    }
                ],
            }
        )
        result = parse_adversarial_validation_response(json_resp)
        assert result.result == "PASS"
        assert len(result.thread_dispositions) == 1
        disposition = result.thread_dispositions[0]
        assert disposition.thread_id == "thread-1"
        assert disposition.status == "ADDRESSED"
        assert "counter reset" in disposition.rationale

    def test_missing_thread_dispositions_defaults_to_empty(self):
        json_resp = '{"result": "PASS", "summary": "Looks good", "findings": []}'
        result = parse_adversarial_validation_response(json_resp)
        assert result.thread_dispositions == []

    def test_invalid_status_entry_is_dropped_without_failing_pr_verdict(self):
        json_resp = json.dumps(
            {
                "result": "PASS",
                "summary": "Looks good",
                "findings": [],
                "thread_dispositions": [
                    {"thread_id": "thread-1", "status": "FIXED", "rationale": "x", "evidence": "y"},
                ],
            }
        )
        result = parse_adversarial_validation_response(json_resp)
        assert result.result == "PASS"
        assert result.thread_dispositions == []

    def test_missing_rationale_or_evidence_entry_is_dropped(self):
        json_resp = json.dumps(
            {
                "result": "PASS",
                "summary": "Looks good",
                "findings": [],
                "thread_dispositions": [
                    {"thread_id": "thread-1", "status": "ADDRESSED", "rationale": "", "evidence": "y"},
                    {"thread_id": "thread-2", "status": "ADDRESSED", "rationale": "x", "evidence": ""},
                ],
            }
        )
        result = parse_adversarial_validation_response(json_resp)
        assert result.thread_dispositions == []

    def test_thread_dispositions_not_a_list_is_ignored(self):
        json_resp = json.dumps({"result": "PASS", "summary": "Looks good", "findings": [], "thread_dispositions": "not-a-list"})
        result = parse_adversarial_validation_response(json_resp)
        assert result.result == "PASS"
        assert result.thread_dispositions == []

    def test_duplicate_thread_id_invalidates_the_thread(self):
        """A contradictory/duplicate thread_id (e.g. ADDRESSED then STILL_VALID
        for the same thread) must not resolve to whichever entry came first;
        the thread must receive no valid disposition at all (fail-closed)."""
        json_resp = json.dumps(
            {
                "result": "PASS",
                "summary": "Looks good",
                "findings": [],
                "thread_dispositions": [
                    {"thread_id": "thread-1", "status": "ADDRESSED", "rationale": "first", "evidence": "first"},
                    {"thread_id": "thread-1", "status": "STILL_VALID", "rationale": "second", "evidence": "second"},
                    {"thread_id": "thread-2", "status": "ADDRESSED", "rationale": "ok", "evidence": "ok"},
                ],
            }
        )
        result = parse_adversarial_validation_response(json_resp)
        assert [d.thread_id for d in result.thread_dispositions] == ["thread-2"]

    def test_duplicate_thread_id_invalidates_thread_even_when_one_entry_is_malformed(self):
        """A duplicate thread_id must be detected from the raw list before
        per-entry validation: a valid ADDRESSED plus a malformed duplicate
        (e.g. empty evidence) for the same ID must still yield no disposition
        for that thread, not silently keep the one valid entry."""
        json_resp = json.dumps(
            {
                "result": "PASS",
                "summary": "Looks good",
                "findings": [],
                "thread_dispositions": [
                    {"thread_id": "thread-1", "status": "ADDRESSED", "rationale": "valid", "evidence": "valid"},
                    {"thread_id": "thread-1", "status": "STILL_VALID", "rationale": "malformed dup", "evidence": ""},
                    {"thread_id": "thread-2", "status": "ADDRESSED", "rationale": "ok", "evidence": "ok"},
                ],
            }
        )
        result = parse_adversarial_validation_response(json_resp)
        assert [d.thread_id for d in result.thread_dispositions] == ["thread-2"]

    def test_still_valid_and_inconclusive_statuses_parse(self):
        json_resp = json.dumps(
            {
                "result": "PASS",
                "summary": "Looks good",
                "findings": [],
                "thread_dispositions": [
                    {"thread_id": "thread-1", "status": "STILL_VALID", "rationale": "r1", "evidence": "e1"},
                    {"thread_id": "thread-2", "status": "INCONCLUSIVE", "rationale": "r2", "evidence": "e2"},
                ],
            }
        )
        result = parse_adversarial_validation_response(json_resp)
        statuses = {d.thread_id: d.status for d in result.thread_dispositions}
        assert statuses == {"thread-1": "STILL_VALID", "thread-2": "INCONCLUSIVE"}

    def test_a_thread_addressed_is_independent_of_pr_needs_fix(self):
        """REQ-005 / AC-007: a thread may be ADDRESSED even when the PR itself
        needs fixes for an unrelated defect."""
        json_resp = json.dumps(
            {
                "result": "NEEDS_FIX",
                "summary": "Unrelated defect found",
                "findings": [
                    {
                        "requirement_id": "REQ-001",
                        "finding_identity": "test-finding",
                        "correction_identity": "test-correction",
                        "violated_requirement": "Must validate input",
                        "evidence_classification": "DEMONSTRATED",
                        "reachability": "call foo() with bad input",
                        "required_behavior": "reject bad input",
                        "actual_behavior": "accepts bad input",
                        "evidence": "foo.py:10",
                        "counterexample": "Given bad input, when foo() runs, then it should reject, but it accepts, and tests still pass because no test covers it",
                        "anchor_path": "foo.py",
                    }
                ],
                "thread_dispositions": [
                    {"thread_id": "thread-1", "status": "ADDRESSED", "rationale": "r1", "evidence": "e1"},
                ],
            }
        )
        result = parse_adversarial_validation_response(json_resp)
        assert result.result == "NEEDS_FIX"
        assert result.thread_dispositions[0].status == "ADDRESSED"


@pytest.mark.parametrize(
    "issues, expected",
    [
        ((VerifiedIssueOracle(number=2422, body="## Requirements\nREQ-001: First."),), ["#2422/REQ-001"]),
        ((VerifiedIssueOracle(number=2422, body="## Requirements\nREQ-001: First."), VerifiedIssueOracle(number=2423, body="## Requirements\nREQ-002: Second.")), ["#2422/REQ-001", "#2423/REQ-002"]),
    ],
)
def test_explicit_requirement_ids_are_always_issue_qualified(issues, expected) -> None:
    manifest = build_issue_requirement_manifest(IssueOracleResolution(issues=issues))
    assert manifest.error is None
    assert [requirement.requirement_id for requirement in manifest.requirements] == expected


@pytest.mark.parametrize("reported_id", ["#2422/REQ-001", "REQ-001", "#2423/REQ-001"])
def test_qualified_coverage_requires_the_exact_manifest_id(reported_id: str) -> None:
    from auto_coder.adversarial_validator import _apply_coverage_and_verdict_precedence

    context = AdversarialValidationContext(issue_requirements=[IssueRequirement("#2422/REQ-001", "Preserve IDs")])
    parsed = parse_adversarial_validation_response(json.dumps({"result": "PASS", "summary": "Verified", "findings": [], "requirement_coverage": [{"requirement_id": reported_id, "status": "VERIFIED", "evidence": "Current-head source inspected"}]}))
    checked = _apply_coverage_and_verdict_precedence(parsed, context)
    assert checked.result == ("PASS" if reported_id == "#2422/REQ-001" else "ERROR")
    if reported_id != "#2422/REQ-001":
        assert checked.diagnostic_category == "unknown_requirement_coverage_id"


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize(
    "requirements",
    [
        [IssueRequirement("#2423/REQ-001", "Verify focused files")],
        [IssueRequirement("#2422/REQ-001", "Preserve designation"), IssueRequirement("#2423/REQ-001", "Verify focused files")],
        [IssueRequirement("REQ-001-legacy-hash", "Preserve legacy behavior")],
    ],
)
def test_ordinary_reviewer_receives_exact_id_authority_without_closure(requirements, resumed: bool) -> None:
    """Bare Issue declarations must not override the IDs in ordinary review."""
    context = AdversarialValidationContext(
        pr_title="Focused verification",
        pr_body="Implements #2423",
        pr_diff="diff --git a/fix.py b/fix.py\n+fixed = True",
        issue_context="## Requirements\nREQ-001: Verify focused files",
        issue_requirements=requirements,
    )
    response = json.dumps(
        {
            "result": "PASS",
            "summary": "Verified current-head implementation",
            "findings": [],
            "requirement_coverage": [{"requirement_id": requirement.requirement_id, "status": "VERIFIED", "evidence": "Current-head source inspected"} for requirement in requirements],
        }
    )
    registry = MagicMock()
    registry.get.return_value = ReviewerSession(repository="owner/repo", pr_number=2428, session_id="prior-session", last_head_sha="prior-head") if resumed else None
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("reviewer", "codex", "strong")
    manager.continue_session.return_value = response
    with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context), patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=response) as invoke:
        result = run_adversarial_validation("owner/repo", {"number": 2428, "head": {"sha": "current-head"}}, AutomationConfig(), backend_manager=manager, session_registry=registry)

    assert result.result == "PASS"
    assert [entry.requirement_id for entry in result.requirement_coverage] == [requirement.requirement_id for requirement in requirements]
    prompt = manager.continue_session.call_args.args[1] if resumed else invoke.call_args.args[0]
    authority = prompt.split("REQUIREMENT ID AUTHORITY (applies to initial review and rereview):\n", 1)[1]
    assert json.loads(authority.splitlines()[0]) == [requirement.requirement_id for requirement in requirements]
    assert "even for a single Issue or a unique source" in authority
    assert "Legacy\nextracted requirements retain their exact generated IDs" in authority
    assert "Do not invent, renumber, or strip prefixes." in authority
    assert "ORDINARY STRONG-FINDING CLOSURE EXTENSION" not in prompt
    if resumed:
        invoke.assert_not_called()
        manager.continue_session.assert_called_once()
    else:
        invoke.assert_called_once()
        manager.continue_session.assert_not_called()
