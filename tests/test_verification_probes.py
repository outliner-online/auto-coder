"""Real temporary-program execution and its ordinary-review production boundary."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import tomli_w

from auto_coder.adversarial_validator import AdversarialValidationContext, IssueRequirement, _log_contextual_parse_diagnostics, parse_adversarial_validation_response, run_adversarial_validation
from auto_coder.automation_config import AutomationConfig
from auto_coder.editable_review import ReviewChangesProduced, bind_editable_review, capture_review_workspace
from auto_coder.git_utils import git_commit_with_retry
from auto_coder.invocation_process_supervisor import InvocationLaunch, InvocationOutcome, InvocationProcessSupervisor, InvocationPurpose, _OutputCapture
from auto_coder.llm_backend_config import get_verification_probe_configuration_from_config
from auto_coder.ordinary_closure_evidence import deserialize_ordinary_result, serialize_ordinary_result
from auto_coder.reviewer_session_registry import ReviewerSession, ReviewerSessionRegistry
from auto_coder.verification_probes import (
    MAX_PROBE_OUTPUT_BYTES,
    MAX_PROBE_SOURCE_BYTES,
    ProbeContext,
    VerificationProbeConfiguration,
    VerificationProbeProtocolError,
    VerificationProbeRequest,
    VerificationProbeSubject,
    parse_verification_probe_configuration,
    parse_verification_probe_request,
    run_verification_probe,
)
from auto_coder.worktree_utils import WorkspaceHandoffError
from tests.probe_admission_support import ProbeScenario, assessment, probe_runtime, supported_probe  # noqa: F401
from tests.probe_profile import delegation  # noqa: F401
from tests.test_adversarial_test_oracle_gaps import gap_payload, parsed_result

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=root, text=True, capture_output=True, check=True).stdout.strip()


@pytest.fixture
def repository(tmp_path: Path):
    root = tmp_path / "repository"
    (root / "src/sample_target").mkdir(parents=True)
    (root / "src/sample_target/__init__.py").write_text("VALUE = 41\n")
    (root / ".gitignore").write_text(".agent-tmp/\n__pycache__/\n")
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Probe Test")
    _git(root, "config", "user.email", "probe@example.com")
    _git(root, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git(root, "add", ".")
    assert git_commit_with_retry("Probe fixture base", cwd=str(root), allow_repair=False).success
    base = _git(root, "rev-parse", "HEAD")
    (root / "src/sample_target/__init__.py").write_text("VALUE = 42\n")
    (root / "src/sample_target/authorization.py").write_text("def can_edit(role): return role == 'author'\n")
    _git(root, "add", ".")
    assert git_commit_with_retry("Probe fixture head", cwd=str(root), allow_repair=False).success
    head = _git(root, "rev-parse", "HEAD")
    subject = VerificationProbeSubject("owner/repo", 2982, head, base, "probe-validation-snapshot", ("REQ-001",))
    return root, subject


def _request(source: str = "import sample_target\nassert sample_target.VALUE == 42\nprint(sample_target.__file__)\n") -> VerificationProbeRequest:
    return VerificationProbeRequest("python", "Independently check committed behavior", ("REQ-001",), source, "sample_target.VALUE", "Return the committed answer", "The value equals 42")


def _execute(repository, request, config, **kwargs):
    root, subject = repository
    context = ProbeContext((("REQ-001", "Return the committed answer"),), "Independent verification", "Closes #1")
    return run_verification_probe(request, subject, config, str(root), read_context=lambda: context, snapshot_current=lambda: True, **kwargs)


def _config(**changes) -> AutomationConfig:
    config = AutomationConfig()
    config.VERIFICATION_PROBE_CONFIGURATION = VerificationProbeConfiguration(**changes)
    config.VERIFICATION_PROBE_CONFIGURATION_ERROR = None
    return config


def _answer(probe: VerificationProbeRequest | None = None, **changes) -> str:
    answer = {
        "result": "PASS",
        "summary": "Independent evidence establishes the current Requirement",
        "findings": [],
        "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "Inspected committed source and the independent experiment"}],
    }
    if probe is not None:
        answer["verification_probe"] = asdict(probe)
    answer.update(changes)
    return json.dumps(answer)


def _review(repository, *, request=None, followup=None, snapshot_results=None, config=None, stored_gap=None, attempt=None, requirement_text="Return the committed answer"):
    root, subject = repository
    context = AdversarialValidationContext(
        repo_name=subject.repository,
        pr_number=subject.pr_number,
        pr_title="Independent verification",
        pr_body="Closes #1",
        pr_diff="diff --git a/src/sample_target/__init__.py b/src/sample_target/__init__.py\n+VALUE = 42",
        changed_tests=[],
        all_changed_files=["src/sample_target/__init__.py"],
        issue_context="Issue #1: " + requirement_text,
        issue_requirements=[IssueRequirement("REQ-001", requirement_text)],
        validation_snapshot=subject.validation_snapshot,
    )
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("reviewer", "codex", "strong")
    manager.has_retained_local_session.return_value = True
    manager._last_session_id = "probe-session"
    registry = ReviewerSessionRegistry(root.parent / "sessions.json")
    if stored_gap is not None:
        registry.save(
            ReviewerSession(
                repository=subject.repository,
                pr_number=subject.pr_number,
                backend_name="reviewer",
                backend_type="codex",
                model_name="strong",
                session_id="historical-session",
                last_head_sha=subject.base_sha,
                test_oracle_gaps=[stored_gap],
            )
        )
        manager._last_continue_session_resumed = True
        manager.continue_session.side_effect = [_answer(request or _request()), followup or _answer()]
    elif isinstance(followup, Exception) or callable(followup):
        manager.continue_session.side_effect = followup
    else:
        manager.continue_session.return_value = followup or _answer()
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_answer(request or _request())) as initial,
        patch("auto_coder.adversarial_validator.validation_snapshot_is_current", side_effect=snapshot_results, return_value=True),
        bind_editable_review(capture_review_workspace(str(root), subject.head_sha)),
    ):
        result = run_adversarial_validation(
            subject.repository,
            {"number": subject.pr_number, "head": {"sha": subject.head_sha}, "base": {"sha": subject.base_sha}},
            config or _config(),
            backend_manager=manager,
            execution_cwd=str(root),
            session_registry=registry,
            followup=attempt,
        )
    initial_prompt = initial.call_args.args[0] if initial.called else manager.continue_session.call_args_list[0].args[1]
    return result, initial_prompt, manager


def test_real_python_imports_admitted_source_and_cleans_only_own_paths(repository, supported_probe):
    root, subject = repository
    peer = root / ".agent-tmp/verification-probes/peer"
    peer.mkdir(parents=True)
    (peer / "keep").write_text("peer state")
    execution = _execute(repository, _request(), supported_probe.config)
    assert execution.success, execution
    assert execution.started is True and execution.completed is True
    assert execution.returncode == 0 and execution.execution_outcome == "completed"
    assert execution.stdout_complete is True and execution.stderr_complete is True
    assert execution.output.strip() == "/repo/src/sample_target/__init__.py"
    assert execution.probe.settled and execution.probe.inputs_verified and execution.probe.limits_verified
    assert execution.executed_sha == subject.head_sha == execution.final_sha
    assert execution.source_digest == hashlib.sha256(_request().source.encode()).hexdigest()
    assert (peer / "keep").read_text() == "peer state"
    assert sorted(path.name for path in peer.parent.iterdir()) == ["peer"]
    assert _git(root, "status", "--porcelain") == ""


def test_real_runtime_only_allows_disposable_writes(repository, supported_probe):
    root, subject = repository
    source = """from pathlib import Path
import os
Path(os.environ['TMPDIR'], 'allowed').write_text('allowed')
try:
    Path('src/sample_target/__init__.py').write_text('VALUE = 999')
except OSError as error:
    import errno
    assert error.errno in (errno.EACCES, errno.EPERM, errno.EROFS)
    print('source-write-denied')
else:
    raise AssertionError('writable source')
"""
    execution = _execute(repository, _request(source), supported_probe.config)
    assert execution.started is True and execution.completed is True
    assert "source-write-denied" in execution.output
    assert execution.probe.inputs_verified and execution.probe.settled and execution.returncode == 0
    assert (root / "src/sample_target/__init__.py").read_text() == "VALUE = 42\n"


def test_continuous_output_does_not_extend_elapsed_timeout(repository, tmp_path, monkeypatch, probe_runtime, delegation):
    root, subject = repository
    source = "import time\nend = time.monotonic() + 3\nwhile time.monotonic() < end:\n    print('heartbeat', flush=True)\n    time.sleep(0.005)\n"
    scenario = ProbeScenario(tmp_path, monkeypatch, probe_runtime, delegation=delegation, timeout_seconds=1.0)
    start = time.monotonic()
    execution = _execute(repository, _request(source), scenario.config)
    assert time.monotonic() - start < 10
    assert execution.execution_outcome == "timed_out", execution
    assert execution.started is True and execution.completed is None and execution.returncode is None
    assert execution.probe.settled is True and not execution.probe.usable
    assert "heartbeat" in execution.output


def test_capped_output_redacts_complete_keys_and_discards_split_key_boundary(repository, supported_probe):
    root, subject = repository
    secret = "ghp_" + "A" * 36
    # Keep source under its own bound by constructing the long output at runtime.
    source = f"import sys\nsecret = {'ghp_'!r} + 'A' * 36\nsys.stdout.write(secret + '\\nkept\\n' + 'x' * {MAX_PROBE_OUTPUT_BYTES - len(secret) - 15} + secret + '\\nend\\n')\n"
    execution = _execute(repository, _request(source), supported_probe.config)
    assert execution.success
    assert execution.stdout_truncated and execution.stdout_complete
    assert len(execution.output.encode()) <= MAX_PROBE_OUTPUT_BYTES
    assert secret not in execution.output and "ghp_A" not in execution.output
    assert "[REDACTED]" in execution.output and "kept\n" in execution.output


def test_distinct_attempts_keep_distinct_subject_bound_receipts(repository, supported_probe):
    root, subject = repository
    first = _execute(repository, _request(), supported_probe.config)
    second = _execute(repository, _request(), supported_probe.config)
    assert first.success and second.success
    assert first.invocation_id != second.invocation_id
    assert first.request_digest != second.request_digest
    assert first.probe.assessment_id != second.probe.assessment_id
    assert len(supported_probe.calls) == 2
    assert first.source_digest == second.source_digest
    assert first.repository == subject.repository and first.pr_number == subject.pr_number
    assert first.base_sha == subject.base_sha and first.validation_snapshot == subject.validation_snapshot


@pytest.mark.parametrize("parent", [".agent-tmp", ".agent-tmp/verification-probes"])
def test_controller_never_uses_redirected_worktree_for_materialization(repository, tmp_path, parent, supported_probe):
    root, subject = repository
    outside = tmp_path / "outside"
    outside.mkdir()
    path = root / parent
    path.parent.mkdir(exist_ok=True)
    path.symlink_to(outside, target_is_directory=True)
    execution = _execute(repository, _request(), supported_probe.config)
    assert execution.started is True and execution.probe.inputs_verified
    assert not list(outside.iterdir())


@pytest.mark.parametrize("change", [{"runtime": "node"}, {"requirement_ids": []}, {"source": "x" * (MAX_PROBE_SOURCE_BYTES + 1)}, {"source": "\ud800"}, {"purpose": ""}, {"target_code": ""}, {"intended_behavior": " "}, {"expected_observation": None}, {"environment": {"PATH": "/tmp"}}])
def test_strict_request_refuses_unadmitted_shape(change):
    with pytest.raises(VerificationProbeProtocolError):
        parse_verification_probe_request({**asdict(_request()), **change})


def test_unknown_requirement_and_missing_runtime_never_launch(repository, assessment):
    unknown = _execute(repository, replace(_request(), requirement_ids=("REQ-999",)), assessment.config)
    assessment.config.VERIFICATION_PROBE_CONFIGURATION = replace(assessment.settings, runtime_directory="/definitely-missing-test-probe-runtime")
    unavailable = _execute(repository, _request(), assessment.config)
    assert unknown.started is False and unknown.target_selection_error
    assert unavailable.started is False and unavailable.error_stage == "inputs_unavailable"
    assert not assessment.calls


def test_unavailable_policy_has_no_unrestricted_launch(repository, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unconfigured verification must not start a subprocess")

    config = _config(enabled=False)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    execution = _execute(repository, _request(), config)
    assert execution.started is False and execution.completed is False
    assert execution.error_stage == "configuration"


@pytest.mark.parametrize("mutation", ["source", "program", "head"])
def test_post_execution_source_and_program_integrity_rejects_evidence(repository, supported_probe, mutation, monkeypatch):
    from auto_coder import probe_admission

    root, subject = repository
    request = _request()
    observe = probe_admission._observe_execution

    def change_after_launch(execution, result, binding, profile):
        observe(execution, result, binding, profile)
        assert execution.probe.settled and execution.returncode == 0
        if mutation == "head":
            _git(root, "checkout", "--detach", "HEAD^")
        elif mutation == "source":
            (root / "src/sample_target/__init__.py").write_text("VALUE = 999\n")
        else:
            object.__setattr__(request, "source", request.source + "\nprint('changed')")

    monkeypatch.setattr(probe_admission, "_observe_execution", change_after_launch)
    execution = _execute(repository, request, supported_probe.config)
    assert execution.started is True and execution.completed is True and execution.returncode == 0
    assert execution.verification_error and execution.error_stage == "source_after"
    assert not execution.probe.usable


def test_production_review_delivers_real_execution_and_retains_metadata_only(repository, supported_probe):
    result, prompt, manager = _review(repository, config=supported_probe.config)
    assert result.result == "PASS"
    receipt = result.verification_execution
    assert receipt.started is True and receipt.completed is True and receipt.returncode == 0
    assert receipt.execution_kind == "probe" and receipt.repository == "owner/repo"
    assert manager.continue_session.call_count == 1
    assert '"supported_runtimes": ["python"]' in prompt
    followup = manager.continue_session.call_args.args[1]
    assert receipt.source_digest in followup and receipt.invocation_id in followup
    assert "/repo/src/sample_target/__init__.py" in followup
    assert "cannot satisfy" in followup and "committed test" in followup
    payload = serialize_ordinary_result(result)
    assert _request().source not in payload
    restored = deserialize_ordinary_result(payload)
    assert restored.verification_execution == receipt
    assert restored.is_pass
    for fault in ("parent", "missing", "execution_budget", "start", "outer_probe"):
        raw = json.loads(payload)
        saved = raw["verification_execution"]
        episode = saved["episode"]
        if fault == "missing":
            episode["candidates"] = []
        elif fault == "parent":
            episode["candidates"][0]["parent_id"] = "another"
        elif fault == "start":
            episode["started"] = False
        elif fault == "outer_probe":
            saved.pop("probe")
        else:
            episode["execution_consumed"] = False
        damaged = deserialize_ordinary_result(json.dumps(raw))
        assert not damaged.is_pass and damaged.verification_execution.episode.disposition == "unknown"
    repeated = deserialize_ordinary_result(payload)
    assert repeated.is_pass and repeated.verification_execution == receipt


def test_nonzero_program_is_delivered_for_semantic_adjudication(repository, supported_probe):
    result, _, manager = _review(repository, config=supported_probe.config, request=_request("raise AssertionError('independent counterexample')\n"))
    assert result.result == "PASS" and result.findings == []
    assert result.verification_execution.returncode == 1
    assert "independent counterexample" in manager.continue_session.call_args.args[1]
    assert manager.continue_session.call_count == 1
    assert deserialize_ordinary_result(serialize_ordinary_result(result)).is_pass
    receipt = result.verification_execution
    candidate = receipt.probe
    for change in (
        {"adjudication_status": "pending"},
        {"classification": "DENY"},
        {"non_execution_reason": "cancelled"},
        {"generated_started": None},
        {"release_attempted": False},
        {"limits_verified": False},
        {"limit_denied": True},
        {"limit_denied": None},
        {"inputs_verified": None},
        {"settled": None},
        {"usable": False},
        {"probabilities": candidate.probabilities[:-1]},
        {"probabilities": ((candidate.probabilities[0][0], 0.0), *candidate.probabilities[1:])},
    ):
        inconsistent = replace(receipt, probe=replace(candidate, **change))
        restored = deserialize_ordinary_result(serialize_ordinary_result(replace(result, verification_execution=inconsistent)))
        assert not restored.is_pass and not restored.allows_auto_merge
        unknown = replace(receipt.episode, disposition="unknown", evidence_accepted=None, terminal_reason="incomplete_observation")
        assert restored.verification_execution == replace(inconsistent, episode=unknown)


@pytest.mark.parametrize("failure", [RuntimeError("controlled reviewer failure"), "not valid JSON"])
def test_failed_followup_preserves_completed_receipt_without_reexecution(repository, supported_probe, failure):
    result, _, manager = _review(repository, config=supported_probe.config, followup=failure)
    assert result.result == "ERROR" and result.diagnostic_category == "verification_probe_adjudication_failed"
    assert result.verification_execution.started is True and result.verification_execution.completed is True
    assert result.verification_execution.returncode == 0 and result.verification_execution.execution_outcome == "completed"
    assert result.source_response_id == "" and result.thread_dispositions == []
    assert result.raw_response == "" and result.verification_probe is None
    assert manager.continue_session.call_count == 1
    assert not (repository[0] / ".agent-tmp/verification-probes").exists()


def test_recursive_followup_request_is_terminal(repository, supported_probe):
    result, _, manager = _review(repository, config=supported_probe.config, followup=_answer(_request()))
    assert result.result == "ERROR" and result.diagnostic_category == "verification_probe_recursive_request"
    assert manager.continue_session.call_count == 1
    assert result.verification_execution.completed is True


@pytest.mark.parametrize("snapshots,started", [([False], False), ([True, False], False), ([True, True, False], True), ([True, True, True, False], True)])
def test_production_snapshot_change_never_approves(repository, supported_probe, snapshots, started):
    result, _, manager = _review(repository, config=supported_probe.config, snapshot_results=snapshots)
    assert not result.is_pass
    assert result.verification_execution is not None
    assert result.verification_execution.started is started
    assert result.verification_execution.completed is started
    if not started:
        assert result.verification_execution.returncode is None
        assert result.verification_execution.execution_outcome == "not_started"
    assert manager.continue_session.call_count == (1 if len(snapshots) == 4 else 0)


def test_simultaneous_requests_are_refused_without_retained_program():
    source = "print('program-source-must-not-be-retained')\n"
    result = parse_adversarial_validation_response(_answer(_request(source), dynamic_check_requested="all"))
    assert result.result == "ERROR" and result.diagnostic_category == "verification_probe_protocol_error"
    assert "program-source-must-not-be-retained" not in serialize_ordinary_result(result)


def test_initial_probe_request_is_transient_and_not_merge_eligible():
    request = _request("print('transient-program-marker')\n")
    result = parse_adversarial_validation_response(_answer(request))
    assert result.verification_probe == request and not result.is_pass
    assert result.result == "INCONCLUSIVE" and result.raw_model_result == "PASS"
    payload = serialize_ordinary_result(result)
    assert "transient-program-marker" not in payload
    restored = deserialize_ordinary_result(payload)
    assert not restored.is_pass and not restored.allows_auto_merge


@pytest.mark.parametrize("value", [{"enabled": "yes"}, {"timeout_seconds": 0}, {"timeout_seconds": float("nan")}, {"timeout_seconds": 121}, {"timeout_seconds": 10**1000}, {"required_commands": ["python", "python"]}, {"unexpected": True}])
def test_invalid_runtime_configuration_is_refused(value):
    with pytest.raises(ValueError):
        parse_verification_probe_configuration(value)


def test_repository_probe_configuration_uses_strict_overlay(tmp_path):
    config_path = tmp_path / "config.toml"
    config_path.write_text(tomli_w.dumps({"adversarial_validation": {"verification_probes": {"timeout_seconds": 10}}, "repository": {"owner/repo": {"adversarial_validation": {"verification_probes": {"enabled": False}}}}}))
    config = get_verification_probe_configuration_from_config(str(config_path), "owner/repo")
    assert config.enabled is False and config.timeout_seconds == 10
    config_path.write_text("[adversarial_validation.verification_probes\n")
    with pytest.raises(ValueError):
        get_verification_probe_configuration_from_config(str(config_path), "owner/repo")


def test_reader_metadata_does_not_claim_eof_from_a_bounded_snapshot():
    capture = _OutputCapture(4)
    capture.append(b"\xff" * 10)
    text, truncated, complete = capture.snapshot()
    assert len(text.encode()) <= 4 and truncated and not complete


def test_verification_purpose_cannot_launch_editable_process(tmp_path):
    request = InvocationLaunch("invalid-purpose", "python", "editable", tmp_path, (), sys.executable, purpose=InvocationPurpose.VERIFICATION)
    observed = InvocationProcessSupervisor().run(request)
    assert observed.outcome is InvocationOutcome.PRESTART_UNAVAILABLE
    assert observed.started is False and observed.completed is False


def test_transport_failure_cannot_retain_temporary_program_source():
    marker = "temporary-source-must-not-survive-jsonl-failure"
    answer = _answer(_request(f"print({marker!r})"))
    stream = "\n".join(
        (
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": answer}}),
            json.dumps({"type": "turn.failed", "error": {"message": "controlled transport failure"}}),
        )
    )
    result = parse_adversarial_validation_response(stream)
    assert result.result == "ERROR"
    assert marker not in result.raw_response
    assert marker not in serialize_ordinary_result(result)


def test_duplicate_probe_request_cannot_silently_remove_execution():
    answer = _answer(_request())
    duplicate = answer[:-1] + ', "verification_probe": null}'
    result = parse_adversarial_validation_response(duplicate)
    assert result.result == "ERROR"
    assert result.diagnostic_category == "verification_probe_protocol_error"


def test_parse_failure_trace_cannot_retain_temporary_program_source():
    marker = "temporary-source-must-not-survive-trace-preview"
    response = _answer(_request(f"print({marker!r})"), dynamic_check_requested="all")
    result = parse_adversarial_validation_response(response)
    manager = MagicMock()
    manager.get_last_backend_and_model.return_value = ("reviewer", "strong")
    with patch("auto_coder.adversarial_validator.get_trace_logger") as trace:
        _log_contextual_parse_diagnostics(result, response, manager, 2982, "initial")
    details = trace.return_value.log.call_args.kwargs["details"]
    assert result.result == "ERROR"
    assert marker not in details["response_preview"]
    assert "omitted" in details["response_preview"]


@pytest.mark.parametrize("failure", [RuntimeError("controlled reviewer failure"), "not valid JSON"])
def test_failed_probe_followup_with_historical_gap_cannot_start_gap_completion(repository, supported_probe, failure):
    root, subject = repository
    gap = parsed_result(
        gap_payload(
            status="RESOLVED",
            resolution_evidence="tests/test_sample.py asserts the recorded invariant through the authoritative boundary",
        )
    ).test_oracle_gaps[0]
    gap.resolution_head_sha = subject.base_sha
    result, _, manager = _review(repository, config=supported_probe.config, followup=failure, stored_gap=gap)
    assert result.result == "ERROR" and result.diagnostic_category == "verification_probe_adjudication_failed"
    assert result.verification_execution.completed is True and result.verification_execution.returncode == 0
    # The first turn resumes the historical review; only one later adjudication is allowed.
    assert manager.continue_session.call_count == 2
    assert result.test_oracle_gaps[0].resolution_head_sha == subject.base_sha
    saved = ReviewerSessionRegistry(root.parent / "sessions.json").get(subject.repository, subject.pr_number, "reviewer", "codex", "strong")
    assert saved.test_oracle_gaps[0].resolution_head_sha == subject.base_sha


@pytest.mark.parametrize("mutation", ["source", "head"])
def test_final_workspace_fence_retains_completed_probe_facts(repository, supported_probe, mutation):
    root, subject = repository
    checks = 0

    def snapshot_check(*args, **kwargs):
        nonlocal checks
        checks += 1
        if checks == 4:
            if mutation == "source":
                (root / "src/sample_target/__init__.py").write_text("VALUE = 999\n")
            else:
                _git(root, "checkout", "--detach", "HEAD^")
        return True

    with pytest.raises((ReviewChangesProduced, WorkspaceHandoffError)) as raised:
        _review(repository, config=supported_probe.config, snapshot_results=snapshot_check)
    receipt = raised.value.dynamic_check_execution
    assert receipt.started is True and receipt.completed is True and receipt.returncode == 0


def test_lost_execution_observation_never_guesses_program_outcome(repository, supported_probe, monkeypatch):
    from auto_coder import probe_admission

    starts = []

    def lose_observation(execution, result, binding, profile):
        starts.append(result.start)
        assert result.usable
        raise RuntimeError("lost release acknowledgement")

    monkeypatch.setattr(probe_admission, "_observe_execution", lose_observation)
    execution = _execute(repository, _request(), supported_probe.config)
    assert execution.started is None and execution.completed is None and execution.returncode is None
    assert execution.execution_outcome == "unknown" and execution.error_stage == "start_unknown"
    assert execution.probe.release_attempted is True and execution.probe.generated_started is None
    assert execution.probe.settled is None and not execution.probe.usable
    assert starts == ["started"] and len(supported_probe.calls) == 1
