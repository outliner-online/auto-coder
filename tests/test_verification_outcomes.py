"""Observed native execution survives correction and adjudication failures."""

from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

from auto_coder import adversarial_validator as validator
from auto_coder.adversarial_validator import AdversarialValidationContext, AdversarialValidationResult, IssueRequirement, run_adversarial_validation
from auto_coder.editable_review import ReviewChangesProduced, bind_editable_review, capture_review_workspace
from auto_coder.ordinary_closure_evidence import deserialize_ordinary_result, serialize_ordinary_result
from auto_coder.reviewer_session_registry import ReviewerSession, ReviewerSessionRegistry
from auto_coder.validation_runners import verification_metadata_from_exception
from tests.test_adversarial_test_oracle_gaps import gap_payload, parsed_result
from tests.test_validation_runners import TARGET, _config, _git, _profile
from tests.test_validation_runners import repository as native_repository  # noqa: F401
from tests.test_verification_probes import _review as _probe_review
from tests.test_verification_probes import repository as probe_repository  # noqa: F401

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def _answer(target: str | None = None, **changes: object) -> str:
    answer = {
        "result": "PASS",
        "summary": "Inspect the requested current-head execution",
        "findings": [],
        "dynamic_check_requested": target,
        "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "Inspected admitted source and execution evidence"}],
    }
    answer.update(changes)
    return json.dumps(answer)


def _review(repository, initial: str, followups, *, config=None, stored_gap=None, refresh_ci_status=None):
    root, head = repository
    context = AdversarialValidationContext(
        repo_name="owner/repo",
        pr_number=2983,
        pr_title="Verification outcomes",
        pr_body="Closes #1",
        pr_diff="diff --git a/source.py b/source.py\n+value = 2",
        changed_tests=[TARGET],
        all_changed_files=["source.py", TARGET, "src/grid.py"],
        issue_context="Issue #1: Verify the admitted behavior",
        issue_requirements=[IssueRequirement("REQ-001", "Verify the admitted behavior")],
        validation_snapshot="outcome-snapshot",
    )
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("reviewer", "codex", "strong")
    manager.has_retained_local_session.return_value = True
    manager._last_session_id = "outcome-session"
    registry = ReviewerSessionRegistry(root.parent / "outcome-sessions.json")
    if stored_gap is not None:
        registry.save(ReviewerSession(repository="owner/repo", pr_number=2983, backend_name="reviewer", backend_type="codex", model_name="strong", session_id="old-session", last_head_sha=_git(root, "rev-parse", "HEAD^"), test_oracle_gaps=[stored_gap]))
        manager._last_continue_session_resumed = True
        manager.continue_session.side_effect = [initial, *followups]
    else:
        manager.continue_session.side_effect = followups
    with (
        bind_editable_review(capture_review_workspace(str(root), head)),
        patch.object(validator, "build_adversarial_validation_context", return_value=context),
        patch.object(validator, "run_llm_prompt", return_value=initial),
        patch.object(validator, "run_exact_head_dynamic_check", wraps=validator.run_exact_head_dynamic_check) as runner,
    ):
        result = run_adversarial_validation("owner/repo", {"number": 2983, "head_sha": head}, config or _config(_profile()), backend_manager=manager, execution_cwd=str(root), session_registry=registry, refresh_ci_status=refresh_ci_status)
    return result, manager, runner, registry


def test_target_correction_added_closure_is_revoked_after_failed_adjudication(native_repository):
    correction = _answer(TARGET, thread_dispositions=[{"thread_id": "new-thread", "status": "ADDRESSED", "rationale": "The requested case is covered", "evidence": "Provisional inspection before actual execution"}])
    result, manager, runner, _ = _review(native_repository, _answer("run tests"), [correction, RuntimeError("final reviewer transport failed")])
    assert manager.continue_session.call_count == 2 and runner.call_count == 1
    assert result.result == "BLOCKED" and result.diagnostic_category == "dynamic_check_adjudication_failed"
    receipt = result.verification_execution
    assert receipt.started is True and receipt.completed is True and receipt.returncode == 0
    assert receipt.verification_phase == "adjudication" and receipt.adjudication_status == "failed"
    assert result.thread_dispositions == [] and result.closure_assessment is None
    assert result.source_response_id == "" and result.raw_response == ""
    assert result.findings == []


@pytest.mark.parametrize("followup", [RuntimeError("correction transport failed"), "not valid JSON", _answer("still invalid target")])
def test_real_zero_selection_survives_failed_or_refused_target_correction(native_repository, followup):
    profile = _profile(name="pytest", argv=(sys.executable, "-m", "pytest", "-q"), target_root=".", argument_base=".", suffixes=(".py",), selector_kind="pytest", selection_kind="pytest", required_commands=())
    result, manager, runner, _ = _review(native_repository, _answer("source.py"), [followup], config=_config(profile))
    assert manager.continue_session.call_count == 1 and runner.call_count == 1
    receipt = result.verification_execution
    assert receipt.started is True and receipt.completed is True and receipt.returncode == 5
    assert receipt.execution_outcome == "completed" and receipt.requested_target == "source.py"
    assert receipt.verification_phase == "target_correction" and receipt.adjudication_status == "failed"
    assert result.result in {"ERROR", "BLOCKED"} and result.findings == []
    assert result.thread_dispositions == [] and result.dynamic_check_requested is None


@pytest.mark.parametrize("followup", [RuntimeError("prelaunch correction failed"), "not valid JSON", _answer("still invalid target")])
def test_prelaunch_correction_failure_keeps_known_not_started(native_repository, followup):
    result, manager, runner, _ = _review(native_repository, _answer("run tests"), [followup])
    assert manager.continue_session.call_count == 1 and runner.call_count == 0
    assert result.result == "ERROR" and result.diagnostic_category == "dynamic_check_target_protocol_error"
    receipt = result.verification_execution
    assert receipt.started is False and receipt.completed is False and receipt.returncode is None
    assert receipt.execution_outcome == "not_started" and receipt.verification_phase == "target_correction"
    assert receipt.adjudication_status == "failed"
    assert result.findings == [] and result.thread_dispositions == []


def test_source_change_during_prelaunch_correction_retains_refused_request(native_repository):
    root, _ = native_repository

    def correction(*args, **kwargs):
        (root / "source.py").write_text("value = 99\n")
        return _answer(TARGET)

    with pytest.raises(ReviewChangesProduced) as changed:
        _review(native_repository, _answer("run tests"), correction)
    receipt = verification_metadata_from_exception(changed.value)
    assert receipt.started is False and receipt.completed is False and receipt.returncode is None
    assert receipt.verification_phase == "evidence_verification" and receipt.adjudication_status == "failed"
    assert not (root / ".agent-tmp/executions.jsonl").exists()


@pytest.mark.parametrize("initial_target", ["run tests", "scripts/tests/zero.spec.ts"])
def test_independent_finding_survives_repeated_invalid_target(native_repository, initial_target):
    finding = {
        "finding_identity": "independent-state-defect",
        "correction_identity": "state-value",
        "violated_requirement": "Verify the admitted behavior",
        "reachability": "The ordinary source module is imported by the caller",
        "required_behavior": "Expose the required state value",
        "actual_behavior": "The committed value violates the required invariant",
        "counterexample": "Importing the current module returns 2 while the Issue requires 3",
        "anchor_path": "source.py",
        "anchor_line": 1,
        "evidence": "The constant assignment at source.py:1 fixes the observable value to 2",
        "evidence_classification": "DEMONSTRATED",
        "requirement_id": "REQ-001",
    }
    correction = _answer("still invalid target", result="NEEDS_FIX", findings=[finding], requirement_coverage=[{"requirement_id": "REQ-001", "status": "VIOLATED", "evidence": "The committed value is 2"}])
    result, manager, runner, _ = _review(native_repository, _answer(initial_target), [correction])
    assert manager.continue_session.call_count == 1
    assert runner.call_count == (0 if initial_target == "run tests" else 1)
    assert len(result.findings) == 1 and result.findings[0].finding_identity == "independent-state-defect"
    assert result.requirement_coverage[0].status == "VIOLATED"
    assert result.diagnostic_category == "dynamic_check_target_protocol_error" and not result.is_pass


@pytest.mark.parametrize("failure", ["transport", "missing_runtime"])
@pytest.mark.parametrize("provisional_resolution", [False, True])
def test_terminal_native_failure_cannot_replay_historical_gap_completion(native_repository, failure, provisional_resolution):
    root, head = native_repository
    base = _git(root, "rev-parse", "HEAD^")
    gap = parsed_result(gap_payload(status="RESOLVED", resolution_evidence="tests/test_grid.py asserts the recorded invariant through the authoritative boundary")).test_oracle_gaps[0]
    gap.resolution_head_sha = base
    changes = {"test_oracle_gaps": [gap_payload(status="RESOLVED", resolution_evidence="tests/test_current.py asserts the recorded invariant through the authoritative boundary")]} if provisional_resolution else {}
    config = _config(_profile(required_commands=("outcome-test-missing-runtime",))) if failure == "missing_runtime" else _config(_profile())
    followups = [] if failure == "missing_runtime" else [RuntimeError("final review failed")]
    result, manager, runner, registry = _review(native_repository, _answer(TARGET, **changes), followups, config=config, stored_gap=gap)
    assert runner.call_count == 1
    assert manager.continue_session.call_count == (1 if failure == "missing_runtime" else 2)
    assert result.result == ("INCONCLUSIVE" if failure == "missing_runtime" else "BLOCKED")
    assert result.findings == [] and result.thread_dispositions == [] and result.closure_assessment is None
    assert result.current_test_oracle_gaps == []
    assert all(item.status == "RESOLVED" and item.resolution_head_sha == base for item in result.test_oracle_gaps)
    checkpoint = result.reviewer_session_checkpoint
    assert checkpoint.last_head_sha == base
    assert all(item.status == "RESOLVED" and item.resolution_head_sha == base for item in checkpoint.test_oracle_gaps)
    assert registry.get("owner/repo", 2983, "reviewer", "codex", "strong").last_head_sha == base


def test_observed_timeout_is_terminal_without_becoming_a_test_defect(native_repository, monkeypatch):
    monkeypatch.setenv("RUNNER_FIXTURE_BEHAVIOR", "timeout")
    result, manager, runner, _ = _review(native_repository, _answer(TARGET), [], config=_config(_profile(timeout_seconds=1)))
    receipt = result.verification_execution
    assert runner.call_count == 1 and manager.continue_session.call_count == 0
    assert receipt.started is True and receipt.completed is True and receipt.returncode < 0
    assert receipt.execution_outcome == "timed_out" and receipt.adjudication_status == "not_requested"
    assert result.result == "BLOCKED" and result.diagnostic_category == "dynamic_check_timed_out"
    assert result.findings == [] and result.test_oracle_gaps == []


def test_deferred_final_adjudication_preserves_existing_exhaustion_semantics(native_repository):
    real_parse = validator._parse_reviewer_response

    def parse(stage, *args, **kwargs):
        if stage == "dynamic_check_followup":
            return AdversarialValidationResult(result="EXHAUSTED", summary="All reviewer capacity is exhausted", diagnostic_category="adversarial_validation_backend_exhausted", retry_not_before_epoch=1900000123.0)
        return real_parse(stage, *args, **kwargs)

    with patch.object(validator, "_parse_reviewer_response", side_effect=parse):
        result, manager, runner, _ = _review(native_repository, _answer(TARGET), [_answer()])
    assert runner.call_count == 1 and manager.continue_session.call_count == 1
    assert result.is_exhausted and result.retry_not_before_epoch == 1900000123.0
    assert result.verification_execution.returncode == 0 and result.verification_execution.completed is True
    assert result.verification_execution.adjudication_status == "deferred"
    restored = deserialize_ordinary_result(serialize_ordinary_result(result))
    assert restored.is_exhausted and restored.retry_not_before_epoch == 1900000123.0
    assert restored.verification_execution == result.verification_execution


def test_completed_runner_receipt_survives_final_prompt_render_failure(native_repository):
    render = validator.render_prompt

    def failing_render(name, **kwargs):
        if name == "pr.adversarial_validation_followup":
            raise RuntimeError("final prompt render failed")
        return render(name, **kwargs)

    with patch.object(validator, "render_prompt", side_effect=failing_render):
        result, manager, runner, _ = _review(native_repository, _answer(TARGET), [])
    assert runner.call_count == 1 and manager.continue_session.call_count == 0
    assert result.result == "BLOCKED" and result.diagnostic_category == "dynamic_check_adjudication_failed"
    receipt = result.verification_execution
    assert receipt.started is True and receipt.completed is True and receipt.returncode == 0
    assert receipt.verification_phase == "adjudication" and receipt.adjudication_status == "failed"


def test_completed_zero_selection_survives_correction_ci_refresh_failure(native_repository):
    profile = _profile(name="pytest", argv=(sys.executable, "-m", "pytest", "-q"), target_root=".", argument_base=".", suffixes=(".py",), selector_kind="pytest", selection_kind="pytest", required_commands=())
    refresh = MagicMock(side_effect=[None, RuntimeError("correction CI refresh failed")])
    result, manager, runner, _ = _review(native_repository, _answer("source.py"), [], config=_config(profile), refresh_ci_status=refresh)
    assert runner.call_count == 1 and refresh.call_count == 2 and manager.continue_session.call_count == 0
    assert result.result == "BLOCKED" and result.diagnostic_category == "dynamic_check_target_protocol_error"
    receipt = result.verification_execution
    assert receipt.started is True and receipt.completed is True and receipt.returncode == 5
    assert receipt.verification_phase == "target_correction" and receipt.adjudication_status == "failed"


def test_unobserved_probe_exception_cannot_claim_a_process_never_started(probe_repository):
    with patch.object(validator, "run_verification_probe", side_effect=RuntimeError("runtime observation unavailable")) as probe:
        result, _, manager = _probe_review(probe_repository)
    assert probe.call_count == 1 and manager.continue_session.call_count == 0
    receipt = result.verification_execution
    assert receipt.started is None and receipt.completed is None and receipt.returncode is None
    assert receipt.execution_outcome == "unknown" and receipt.verification_phase == "execution"
    assert result.result == "ERROR" and result.diagnostic_category == "verification_probe_execution_incomplete"
    assert result.findings == [] and result.thread_dispositions == []
