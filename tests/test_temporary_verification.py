from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import tomli_w

from auto_coder.invocation_process_supervisor import InvocationOutcome, PolicyInstallation, SupervisedInvocationResult, WriterState
from auto_coder.llm_backend_config import get_temporary_program_runtimes_from_config
from auto_coder.temporary_verification import (
    TemporaryProgramBinding,
    TemporaryRuntimeProfile,
    TemporaryVerificationError,
    default_temporary_runtimes,
    execute_temporary_program,
    format_temporary_runtime_capabilities,
    parse_temporary_program_request,
    parse_temporary_runtime_profiles,
)

PROFILE = TemporaryRuntimeProfile("python", "python3", ("-I",), timeout_seconds=2, max_source_bytes=100, max_output_bytes=5)


def _request(source: str = "print('hello')"):
    return parse_temporary_program_request(
        {"runtime": "python", "purpose": "independent check", "requirement_ids": ["REQ-001"], "source": source},
        known_requirement_ids=["REQ-001"],
        profiles=[PROFILE],
    )


@pytest.mark.parametrize(
    "change",
    [
        {"runtime": "ruby"},
        {"purpose": ""},
        {"requirement_ids": ["REQ-999"]},
        {"requirement_ids": ["REQ-001", "REQ-001"]},
        {"source": "x" * 101},
        {"source": "x\x00"},
    ],
)
def test_request_validation_rejects_unbounded_or_unknown_input(change):
    value = {"runtime": "python", "purpose": "check", "requirement_ids": ["REQ-001"], "source": "print(1)"}
    value.update(change)
    with pytest.raises(TemporaryVerificationError):
        parse_temporary_program_request(value, known_requirement_ids=["REQ-001"], profiles=[PROFILE])


def _repo(tmp_path: Path) -> tuple[Path, str]:
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    subprocess.run(["git", "-C", tmp_path, "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", tmp_path, "config", "user.name", "Test"], check=True)
    (tmp_path / "tracked.py").write_text("VALUE = 1\n")
    subprocess.run(["git", "-C", tmp_path, "add", "tracked.py"], check=True)
    subprocess.run(["git", "-C", tmp_path, "commit", "-qm", "initial"], check=True)
    return tmp_path, subprocess.check_output(["git", "-C", tmp_path, "rev-parse", "HEAD"], text=True).strip()


class _Supervisor:
    def __init__(self, result: SupervisedInvocationResult):
        self.result = result
        self.requests = []

    def run(self, request):
        self.requests.append(request)
        return self.result


def test_execution_binds_identity_bounds_output_and_cleans_unique_source(tmp_path):
    root, head = _repo(tmp_path)
    result = SupervisedInvocationResult(
        "ignored",
        InvocationOutcome.FAILED,
        WriterState.DIRECT_PROCESS_STOPPED,
        7,
        "123456",
        "abcdef",
        "verification-probe direct-process completion policy",
        (PolicyInstallation(True, establishes_filesystem_enforcement=True),),
        True,
    )
    supervisor = _Supervisor(result)
    binding = TemporaryProgramBinding("owner/repo", 42, head, "requirements-v1", "validation-v1")
    evidence = execute_temporary_program(_request(), binding, root, profiles=[PROFILE], supervisor=supervisor)  # type: ignore[arg-type]

    assert evidence.admissible
    assert evidence.returncode == 7  # nonzero is delivered, not interpreted
    assert (evidence.stdout, evidence.stderr) == ("12345", "abcde")
    assert evidence.stdout_truncated and evidence.stderr_truncated
    assert evidence.repository == "owner/repo" and evidence.admitted_head == head
    assert not Path(evidence.source_path).exists()
    launch = supervisor.requests[0]
    assert launch.cwd == root and launch.effective_mode == "no-edit"
    assert launch.protected_paths == (root,)
    assert launch.timeout_seconds == 2


def test_head_mismatch_refuses_before_launch(tmp_path):
    root, _head = _repo(tmp_path)
    supervisor = _Supervisor(None)  # type: ignore[arg-type]
    evidence = execute_temporary_program(
        _request(),
        TemporaryProgramBinding("owner/repo", 1, "0" * 40, "r", "v"),
        root,
        profiles=[PROFILE],
        supervisor=supervisor,  # type: ignore[arg-type]
    )
    assert not evidence.admissible and evidence.started_at is None
    assert "pre-launch HEAD mismatch" in evidence.rejection_reason
    assert supervisor.requests == []


def test_distinct_attempts_have_unique_controller_paths_and_identities(tmp_path):
    root, head = _repo(tmp_path)
    result = SupervisedInvocationResult("ignored", InvocationOutcome.SUCCEEDED, WriterState.DIRECT_PROCESS_STOPPED, 0, "", "", "", (), True)
    supervisor = _Supervisor(result)
    binding = TemporaryProgramBinding("owner/repo", 1, head, "r", "v")
    first = execute_temporary_program(_request(), binding, root, profiles=[PROFILE], supervisor=supervisor)  # type: ignore[arg-type]
    second = execute_temporary_program(_request(), binding, root, profiles=[PROFILE], supervisor=supervisor)  # type: ignore[arg-type]
    assert first.invocation_id != second.invocation_id
    assert first.source_path != second.source_path
    assert first.source_digest == second.source_digest


def test_capabilities_state_limits_semantics_and_actual_availability():
    capabilities = format_temporary_runtime_capabilities([PROFILE])
    assert '"runtime_id": "python"' in capabilities
    assert '"timeout_seconds": 2' in capabilities
    assert "detached descendant termination is not established" in capabilities
    assert ('"available": true' in capabilities) == (os.system("command -v python3 >/dev/null") == 0)


@pytest.mark.usefixtures("_use_real_commands")
def test_real_python_reads_committed_code_and_delivers_nonzero(tmp_path):
    root, head = _repo(tmp_path)
    request = parse_temporary_program_request(
        {"runtime": "python", "purpose": "load committed code", "requirement_ids": ["REQ-001"], "source": "import tracked\nprint(tracked.VALUE)\nraise SystemExit(7)"},
        known_requirement_ids=["REQ-001"],
        profiles=default_temporary_runtimes(),
    )
    with patch("auto_coder.invocation_process_supervisor.os.geteuid", return_value=65532):
        evidence = execute_temporary_program(request, TemporaryProgramBinding("owner/repo", 1, head, "r", "v"), root)
    if evidence.outcome == "pre-start-unavailable":
        pytest.skip(evidence.rejection_reason or evidence.policy_detail)
    assert evidence.admissible
    assert evidence.returncode == 7
    assert evidence.stdout.strip() == "1"
    assert evidence.direct_process_complete


@pytest.mark.usefixtures("_use_real_commands")
def test_real_no_edit_policy_denies_source_write_and_absolute_timeout_survives_output(tmp_path):
    root, head = _repo(tmp_path)
    profiles = (TemporaryRuntimeProfile("python", default_temporary_runtimes()[0].executable, default_temporary_runtimes()[0].arguments, timeout_seconds=1),)
    write_request = parse_temporary_program_request(
        {"runtime": "python", "purpose": "attempt source write", "requirement_ids": ["REQ-001"], "source": "open('tracked.py','w').write('changed')"},
        known_requirement_ids=["REQ-001"],
        profiles=profiles,
    )
    with patch("auto_coder.invocation_process_supervisor.os.geteuid", return_value=65532):
        denied = execute_temporary_program(write_request, TemporaryProgramBinding("owner/repo", 1, head, "r", "v"), root, profiles=profiles)
    if denied.outcome == "pre-start-unavailable":
        pytest.skip(denied.rejection_reason or denied.policy_detail)
    assert (root / "tracked.py").read_text() == "VALUE = 1\n"
    assert denied.returncode != 0

    timeout_request = parse_temporary_program_request(
        {"runtime": "python", "purpose": "fixed deadline", "requirement_ids": ["REQ-001"], "source": "import time\nwhile True:\n print('x', flush=True)\n time.sleep(.01)"},
        known_requirement_ids=["REQ-001"],
        profiles=profiles,
    )
    with patch("auto_coder.invocation_process_supervisor.os.geteuid", return_value=65532):
        timed = execute_temporary_program(timeout_request, TemporaryProgramBinding("owner/repo", 1, head, "r", "v"), root, profiles=profiles)
    assert timed.outcome == "timed-out"
    assert timed.stdout
    assert timed.direct_process_complete


def test_runtime_configuration_is_strict():
    configured = parse_temporary_runtime_profiles([{"runtime_id": "python", "executable": "python3", "arguments": ["-I"], "suffix": ".py", "timeout_seconds": 3, "max_source_bytes": 10, "max_output_bytes": 20}])
    assert configured[0].timeout_seconds == 3
    with pytest.raises(ValueError, match="unknown or missing"):
        parse_temporary_runtime_profiles([{"runtime_id": "python"}])


def test_repository_scoped_runtime_configuration_reaches_production_loader(tmp_path):
    entry = {"runtime_id": "python-custom", "executable": "python3", "arguments": ["-I"], "suffix": ".py", "timeout_seconds": 3, "max_source_bytes": 10, "max_output_bytes": 20}
    config = tmp_path / "config.toml"
    config.write_text(tomli_w.dumps({"repository": {"owner/repo": {"adversarial_validation": {"temporary_program_runtimes": [entry]}}}}))
    loaded = get_temporary_program_runtimes_from_config(str(config), "owner/repo")
    assert loaded is not None and loaded[0].runtime_id == "python-custom"
