"""Real-process native recovery before fresh ordinary adjudication."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.adversarial_validator import (
    AdversarialValidationContext,
    AdversarialValidationResult,
    IssueRequirement,
    NativeRecoveryContinuation,
    _bind_requirement_observations,
    _observation_identity,
    run_adversarial_validation,
)
from auto_coder.automation_config import AutomationConfig
from auto_coder.editable_review import bind_editable_review, capture_review_workspace
from auto_coder.git_utils import git_commit_with_retry
from auto_coder.native_test_preparation import prepare_native_recovery, validate_native_recovery_readiness
from auto_coder.native_test_recovery import NativeRecoveryRequest
from auto_coder.reviewer_session_registry import RequirementObservation, ReviewerSession, ReviewerSessionRegistry
from auto_coder.validation_runners import ValidationRunnerProfile

pytestmark = pytest.mark.usefixtures("_use_real_commands")
TARGET = "scripts/tests/recovery.spec.ts"
ZERO_TARGET = "scripts/tests/zero.spec.ts"
TOKEN = "NATIVE-RECOVERY-OBSERVED-19ad5d"


@dataclass
class RecoveryFixture:
    root: Path
    head: str
    config: AutomationConfig
    context: AdversarialValidationContext
    pr: dict[str, object]
    registry_path: Path


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def recovery_fixture(tmp_path: Path) -> RecoveryFixture:
    root = tmp_path / "native"
    (root / "scripts/tests").mkdir(parents=True)
    (root / TARGET).write_text("export const recovery = true;\n")
    (root / ZERO_TARGET).write_text("export const empty = true;\n")
    (root / "source.py").write_text("value = 1\n")
    (root / ".gitignore").write_text(".agent-tmp/\n")
    tool = f"""import json
import os
from pathlib import Path
import subprocess
import sys

root = Path.cwd()
if sys.argv[1:] == ["--ready"]:
    with (root / ".agent-tmp/readiness.calls").open("a") as output:
        output.write("checked\\n")
    sys.exit(int(os.environ.get("RECOVERY_READINESS_EXIT", "0")))
with (root / ".agent-tmp/test.calls").open("a") as output:
    output.write(json.dumps({{"argv": sys.argv[1:], "cwd": str(root), "head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()}}) + "\\n")
print("{TOKEN}", flush=True)
if sys.argv[-1:] == ["zero.spec.ts"]:
    print("No test files found, exiting with code 1")
    sys.exit(1)
exit_code = int(os.environ.get("RECOVERY_TEST_EXIT", "0"))
print("Tests  1 failed (1)" if exit_code else "Tests  1 passed (1)")
sys.exit(exit_code)
"""
    prepare = f"""import os
from pathlib import Path
import sys

root = Path.cwd()
(root / ".agent-tmp").mkdir(exist_ok=True)
with (root / ".agent-tmp/prepare.calls").open("a") as output:
    output.write("prepared\\n")
exit_code = int(os.environ.get("RECOVERY_PREPARE_EXIT", "0"))
if exit_code:
    sys.exit(exit_code)
(root / ".agent-tmp/native-tool.py").write_text({tool!r})
"""
    (root / "scripts/prepare.py").write_text(prepare)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Native Recovery Test")
    _git(root, "config", "user.email", "native-recovery@example.com")
    _git(root, "add", ".")
    assert git_commit_with_retry("Committed native recovery fixture", cwd=str(root), allow_repair=False).success
    head = _git(root, "rev-parse", "HEAD")
    config = AutomationConfig()
    config.VALIDATION_RUNNER_PROFILES = (
        ValidationRunnerProfile(
            name="native-recovery",
            argv=(sys.executable, ".agent-tmp/native-tool.py"),
            target_root="scripts/tests",
            suffixes=(".spec.ts",),
            argument_base="scripts/tests",
            selector_kind="none",
            selection_kind="vitest",
            timeout_seconds=10,
            required_commands=(sys.executable,),
            aggregate=True,
            prepare_argv=(sys.executable, "scripts/prepare.py"),
            readiness_argv=(sys.executable, ".agent-tmp/native-tool.py", "--ready"),
        ),
    )
    context = AdversarialValidationContext(
        repo_name="owner/repo",
        pr_number=3152,
        pr_title="Recover the compound native verification",
        pr_body="Closes #3152",
        pr_diff="diff --git a/source.py b/source.py\n+value = 1",
        all_changed_files=["source.py"],
        changed_tests=[TARGET],
        issue_context="REQ-001: Verify the current preparation and delivery boundaries.",
        issue_requirements=[IssueRequirement("REQ-001", "Verify the current preparation and delivery boundaries.")],
        requirement_manifest_mode="explicit",
        validation_snapshot="native-recovery-snapshot",
        requirement_manifest_identity="native-recovery-manifest",
    )
    return RecoveryFixture(root, head, config, context, {"number": 3152, "head": {"sha": head}, "base": {"sha": "base-sha"}}, tmp_path / "sessions.json")


def _answer(target: str | None = None, observations: list[dict[str, object]] | None = None) -> str:
    payload: dict[str, object] = {
        "result": "PASS",
        "summary": "The current authoritative evidence supports the requirement",
        "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "Current source and directly relevant native result"}],
        "findings": [],
        "dynamic_check_requested": target,
    }
    if observations is not None:
        payload["requirement_observations"] = observations
    return json.dumps(payload)


def _manager() -> MagicMock:
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("new-provider", "codex", "strong")
    manager.has_retained_local_session.return_value = False
    manager._last_session_id = None
    return manager


def _invoke(fixture: RecoveryFixture, manager: MagicMock, *, continuation: NativeRecoveryContinuation | None = None) -> AdversarialValidationResult:
    return run_adversarial_validation(
        "owner/repo",
        fixture.pr,
        fixture.config,
        backend_manager=manager,
        execution_cwd=str(fixture.root),
        session_registry=ReviewerSessionRegistry(fixture.registry_path),
        native_recovery_continuation=continuation,
    )


def _interrupt(fixture: RecoveryFixture, monkeypatch: pytest.MonkeyPatch, *, target: str = TARGET, correction: bool = False) -> NativeRecoveryRequest:
    monkeypatch.setenv("RECOVERY_PREPARE_EXIT", "1")
    manager = _manager()
    manager._last_session_id = "original-session-now-lost"
    manager.has_retained_local_session.return_value = True
    manager.continue_session.return_value = _answer(target)
    with (
        bind_editable_review(capture_review_workspace(str(fixture.root), fixture.head)),
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=fixture.context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_answer("scripts/tests/missing.spec.ts" if correction else target)),
    ):
        result = _invoke(fixture, manager)
    assert result.result == "INCONCLUSIVE"
    assert result.dynamic_check_requested is None
    assert result.native_recovery_request is not None
    assert result.native_recovery_request.remaining_corrections == (0 if correction else 1)
    assert result.verification_execution.started is False
    assert not (fixture.root / ".agent-tmp/test.calls").exists()
    monkeypatch.delenv("RECOVERY_PREPARE_EXIT")
    return NativeRecoveryRequest.from_dict(json.loads(json.dumps(result.native_recovery_request.to_dict())))


def _calls(fixture: RecoveryFixture, name: str) -> list[str]:
    path = fixture.root / f".agent-tmp/{name}.calls"
    return path.read_text().splitlines() if path.exists() else []


def test_recovery_runs_exact_test_before_first_fresh_provider_call(recovery_fixture, monkeypatch):
    fixture = recovery_fixture
    request = _interrupt(fixture, monkeypatch)
    manager = _manager()
    manager._last_session_id = "unrelated-old-session"
    manager.has_retained_local_session.return_value = True
    prompts = []

    def adjudicate(prompt, **_kwargs):
        assert len(_calls(fixture, "test")) == 1
        assert len(_calls(fixture, "prepare")) == 2
        assert len(_calls(fixture, "readiness")) == 1
        assert TOKEN in prompt
        assert "never add requirements or narrow compliant choices" in prompt
        assert "No target-to-requirement mapping" in prompt
        prompts.append(prompt)
        return _answer()

    with bind_editable_review(capture_review_workspace(str(fixture.root), fixture.head)):
        prepared = prepare_native_recovery(request, fixture.config, str(fixture.root))
        assert prepared.readiness is not None and not _calls(fixture, "test")
        with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=fixture.context), patch("auto_coder.adversarial_validator.run_llm_prompt", side_effect=adjudicate):
            result = _invoke(fixture, manager, continuation=NativeRecoveryContinuation(request, prepared.readiness))
        assert not validate_native_recovery_readiness(request, prepared.readiness)
    manager.continue_session.assert_not_called()
    assert len(prompts) == 1
    assert result.result == "PASS"
    assert result.native_recovery_request is None
    assert result.verification_execution.returncode == 0
    assert result.verification_execution.adjudication_status == "completed"
    assert [json.loads(line) for line in _calls(fixture, "test")] == [{"argv": ["recovery.spec.ts"], "cwd": str(fixture.root), "head": fixture.head}]


@pytest.mark.parametrize("failure", [RuntimeError("adjudicator unavailable"), "malformed response", _answer(TARGET)])
def test_recovered_nonzero_test_receipt_survives_failed_or_recursive_adjudication(recovery_fixture, monkeypatch, failure):
    fixture = recovery_fixture
    request = _interrupt(fixture, monkeypatch)
    monkeypatch.setenv("RECOVERY_TEST_EXIT", "1")
    manager = _manager()
    with bind_editable_review(capture_review_workspace(str(fixture.root), fixture.head)):
        prepared = prepare_native_recovery(request, fixture.config, str(fixture.root))
        with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=fixture.context), patch("auto_coder.adversarial_validator.run_llm_prompt", side_effect=[failure]) as model:
            result = _invoke(fixture, manager, continuation=NativeRecoveryContinuation(request, prepared.readiness))
    assert result.result in {"BLOCKED", "ERROR"}
    assert result.verification_execution.started is True
    assert result.verification_execution.completed is True
    assert result.verification_execution.returncode == 1
    assert result.verification_execution.adjudication_status == "failed"
    assert not result.findings and not result.needs_fix and not result.allows_auto_merge
    assert result.native_recovery_request is None
    assert len(_calls(fixture, "test")) == model.call_count == 1


@pytest.mark.parametrize("remaining", [0, 1])
def test_recovery_preserves_original_single_zero_selection_allowance(recovery_fixture, monkeypatch, remaining):
    fixture = recovery_fixture
    request = _interrupt(fixture, monkeypatch, target=ZERO_TARGET, correction=remaining == 0)
    responses = [_answer(TARGET), _answer()]
    with bind_editable_review(capture_review_workspace(str(fixture.root), fixture.head)):
        prepared = prepare_native_recovery(request, fixture.config, str(fixture.root))
        with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=fixture.context), patch("auto_coder.adversarial_validator.run_llm_prompt", side_effect=responses) as model:
            result = _invoke(fixture, _manager(), continuation=NativeRecoveryContinuation(request, prepared.readiness))
    assert result.result == ("PASS" if remaining else "ERROR")
    assert len(_calls(fixture, "test")) == (2 if remaining else 1)
    assert model.call_count == (2 if remaining else 0)
    assert len(_calls(fixture, "prepare")) == 2
    assert len(_calls(fixture, "readiness")) == (2 if remaining else 1)
    assert result.native_recovery_request is None


@pytest.mark.parametrize("drift", ["manifest", "snapshot", "prose", "base", "adoption", "profile", "source", "head", "transferred", "copied"])
def test_stale_or_transferred_live_readiness_never_launches(recovery_fixture, monkeypatch, drift):
    fixture = recovery_fixture
    request = _interrupt(fixture, monkeypatch)
    manager = _manager()
    with bind_editable_review(capture_review_workspace(str(fixture.root), fixture.head)):
        prepared = prepare_native_recovery(request, fixture.config, str(fixture.root))
        readiness = prepared.readiness
        if drift == "manifest":
            fixture.context.requirement_manifest_identity = "new-manifest"
        elif drift == "snapshot":
            fixture.context.validation_snapshot = "new-snapshot"
        elif drift == "prose":
            fixture.context.pr_body += " changed"
        elif drift == "base":
            fixture.pr["base"] = {"sha": "new-base"}
        elif drift == "adoption":
            fixture.context.adopted_specification_id = "new-adoption"
        elif drift == "profile":
            fixture.config.VALIDATION_RUNNER_PROFILES = (replace(fixture.config.VALIDATION_RUNNER_PROFILES[0], timeout_seconds=11),)
        elif drift == "source":
            (fixture.root / "source.py").write_text("value = 2\n")
        elif drift == "head":
            (fixture.root / "source.py").write_text("value = 3\n")
            _git(fixture.root, "add", "source.py")
            assert git_commit_with_retry("Changed recovery head", cwd=str(fixture.root), allow_repair=False).success
        elif drift == "copied":
            readiness = replace(readiness)
        elif drift == "transferred":
            other = fixture.root.parent / "other-checkout"
            _git(fixture.root, "worktree", "add", "--detach", str(other), fixture.head)
            fixture.root = other
        with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=fixture.context), patch("auto_coder.adversarial_validator.run_llm_prompt") as model:
            if drift in {"source", "head"}:
                from auto_coder.editable_review import ReviewChangesProduced
                from auto_coder.worktree_utils import WorkspaceHandoffError

                with pytest.raises((ReviewChangesProduced, WorkspaceHandoffError)):
                    _invoke(fixture, manager, continuation=NativeRecoveryContinuation(request, readiness))
            else:
                result = _invoke(fixture, manager, continuation=NativeRecoveryContinuation(request, readiness))
                assert result.result != "PASS"
        model.assert_not_called()
        manager.continue_session.assert_not_called()
        assert not _calls(fixture, "test")


def _accepted_observation(fixture: RecoveryFixture, scope: str, outcome: str) -> RequirementObservation:
    return RequirementObservation(
        observation_id=_observation_identity("REQ-001", scope),
        requirement_id="REQ-001",
        requirement_text=fixture.context.issue_requirements[0].text,
        scope=scope,
        scope_anchor=scope,
        outcome=outcome,
        evidence=f"Accepted independent {scope} evidence" if outcome == "ESTABLISHED" else "Earlier inspection did not answer delivery",
        evidence_source="accepted prior source inspection",
        remaining_question="Does the native token reach the ordinary adjudicator?" if outcome == "UNINSPECTED" else "",
    )


@pytest.mark.parametrize("answer_open", [False, True])
def test_recovery_preserves_accepted_sibling_origin_and_unanswered_compound_obligation(recovery_fixture, monkeypatch, answer_open):
    fixture = recovery_fixture
    prior = [_accepted_observation(fixture, "preparation boundary", "ESTABLISHED"), _accepted_observation(fixture, "delivery boundary", "UNINSPECTED")]
    assert _bind_requirement_observations(prior, fixture.context.issue_requirements, head_sha=fixture.head, base_sha="base-sha", validation_snapshot=fixture.context.validation_snapshot, manifest_identity=fixture.context.requirement_manifest_identity, provenance="prior/provider/model") is None
    registry = ReviewerSessionRegistry(fixture.registry_path)
    registry.save(ReviewerSession(repository="owner/repo", pr_number=3152, backend_name="prior", backend_type="cloud", model_name="old", session_id="lost-session", requirement_observations=prior))
    original_origin = prior[0].evidence_origin_id
    request = _interrupt(fixture, monkeypatch)
    observations = []
    if answer_open:
        observations = [asdict(replace(prior[1], outcome="ESTABLISHED", evidence=f"Exact native execution emitted {TOKEN}; this prompt received it", evidence_source="current native runner result", remaining_question="", evidence_origin_id="", reuses_prior_evidence=False))]
    manager = _manager()
    with bind_editable_review(capture_review_workspace(str(fixture.root), fixture.head)):
        prepared = prepare_native_recovery(request, fixture.config, str(fixture.root))
        with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=fixture.context), patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_answer(observations=observations)) as model:
            result = _invoke(fixture, manager, continuation=NativeRecoveryContinuation(request, prepared.readiness))
    assert result.result == ("PASS" if answer_open else "INCONCLUSIVE")
    prompt = model.call_args.args[0]
    assert TOKEN in prompt and original_origin in prompt
    assert "Does the native token reach the ordinary adjudicator?" in prompt
    sibling = next(item for item in result.requirement_observations if item.scope == "preparation boundary")
    assert sibling.evidence_origin_id == original_origin
    assert sibling.evidence == prior[0].evidence
    assert model.call_count == 1
    manager.continue_session.assert_not_called()
    reloaded = ReviewerSessionRegistry(fixture.registry_path)
    origins = {item.evidence_origin_id for session in reloaded.sessions_for_pr("owner/repo", 3152) for item in session.requirement_observations}
    assert original_origin in origins


def test_manifest_drift_after_actual_test_keeps_receipt_without_adjudication(recovery_fixture, monkeypatch):
    fixture = recovery_fixture
    request = _interrupt(fixture, monkeypatch)

    def context(*_args, **_kwargs):
        return replace(fixture.context, requirement_manifest_identity="changed-after-test") if _calls(fixture, "test") else fixture.context

    with bind_editable_review(capture_review_workspace(str(fixture.root), fixture.head)):
        prepared = prepare_native_recovery(request, fixture.config, str(fixture.root))
        with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", side_effect=context), patch("auto_coder.adversarial_validator.run_llm_prompt") as model:
            result = _invoke(fixture, _manager(), continuation=NativeRecoveryContinuation(request, prepared.readiness))
    assert result.result != "PASS"
    assert result.verification_execution.started is True
    assert result.verification_execution.completed is True
    assert result.verification_execution.returncode == 0
    assert not result.findings and not result.allows_auto_merge
    model.assert_not_called()
    assert len(_calls(fixture, "test")) == 1


def test_missing_readiness_and_consumed_live_handle_cannot_execute_again(recovery_fixture, monkeypatch):
    fixture = recovery_fixture
    request = _interrupt(fixture, monkeypatch)
    manager = _manager()
    with bind_editable_review(capture_review_workspace(str(fixture.root), fixture.head)):
        prepared = prepare_native_recovery(request, fixture.config, str(fixture.root))
        with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=fixture.context), patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_answer()) as model:
            missing = _invoke(fixture, manager, continuation=NativeRecoveryContinuation(request, None))
            assert missing.result == "INCONCLUSIVE"
            assert not _calls(fixture, "test")
            first = _invoke(fixture, manager, continuation=NativeRecoveryContinuation(request, prepared.readiness))
            assert first.result == "PASS"
            replay = _invoke(fixture, manager, continuation=NativeRecoveryContinuation(request, prepared.readiness))
    assert replay.result == "INCONCLUSIVE"
    assert replay.verification_execution.started is False
    assert len(_calls(fixture, "test")) == model.call_count == 1
    assert len(_calls(fixture, "prepare")) == 2


def test_changed_inputs_after_adjudication_preserve_test_receipt_and_block_acceptance(recovery_fixture, monkeypatch):
    fixture = recovery_fixture
    request = _interrupt(fixture, monkeypatch)

    def adjudicate(*_args, **_kwargs):
        fixture.context.pr_body += " changed while the reviewer ran"
        return _answer()

    with bind_editable_review(capture_review_workspace(str(fixture.root), fixture.head)):
        prepared = prepare_native_recovery(request, fixture.config, str(fixture.root))
        with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=fixture.context), patch("auto_coder.adversarial_validator.run_llm_prompt", side_effect=adjudicate) as model:
            result = _invoke(fixture, _manager(), continuation=NativeRecoveryContinuation(request, prepared.readiness))
    assert result.result == "INCONCLUSIVE"
    assert result.diagnostic_category == "validation_snapshot_stale"
    assert result.verification_execution.completed is True
    assert result.verification_execution.returncode == 0
    assert result.verification_execution.adjudication_status == "failed"
    assert not result.allows_auto_merge
    assert model.call_count == 1


def test_configuration_change_during_zero_selection_correction_cannot_run_replacement(recovery_fixture, monkeypatch):
    fixture = recovery_fixture
    request = _interrupt(fixture, monkeypatch, target=ZERO_TARGET)

    def correction(*_args, **_kwargs):
        fixture.config.VALIDATION_RUNNER_PROFILES = (replace(fixture.config.VALIDATION_RUNNER_PROFILES[0], timeout_seconds=11),)
        return _answer(TARGET)

    with bind_editable_review(capture_review_workspace(str(fixture.root), fixture.head)):
        prepared = prepare_native_recovery(request, fixture.config, str(fixture.root))
        with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=fixture.context), patch("auto_coder.adversarial_validator.run_llm_prompt", side_effect=correction) as model:
            result = _invoke(fixture, _manager(), continuation=NativeRecoveryContinuation(request, prepared.readiness))
    assert not result.is_pass and not result.allows_auto_merge
    assert model.call_count == 1
    assert len(_calls(fixture, "test")) == 1
    assert len(_calls(fixture, "prepare")) == 2
    assert len(_calls(fixture, "readiness")) == 1
    assert result.native_recovery_request is None
    assert result.verification_execution.returncode == 1
    assert result.verification_execution.started is True
    assert result.verification_execution.completed is True


def test_prelaunch_rejection_is_not_zero_selection_and_does_not_spend_model_correction(recovery_fixture, monkeypatch):
    from auto_coder.validation_runners import DynamicCheckExecution

    fixture = recovery_fixture
    request = _interrupt(fixture, monkeypatch)
    with bind_editable_review(capture_review_workspace(str(fixture.root), fixture.head)):
        prepared = prepare_native_recovery(request, fixture.config, str(fixture.root))
        refusal = DynamicCheckExecution(requested_target=TARGET, started=False, completed=False, execution_outcome="not_started", error_stage="target_selection", target_selection_error="target disappeared before exact execution")
        with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=fixture.context), patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check", return_value=refusal), patch("auto_coder.adversarial_validator.run_llm_prompt") as model:
            result = _invoke(fixture, _manager(), continuation=NativeRecoveryContinuation(request, prepared.readiness))
    assert result.result == "INCONCLUSIVE"
    assert result.diagnostic_category == "native_recovery_admission_rejected"
    assert result.verification_execution.started is False
    model.assert_not_called()
    assert not _calls(fixture, "test")
