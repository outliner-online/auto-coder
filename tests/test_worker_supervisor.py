import hashlib
import json
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

import pytest

from auto_coder.worker_supervisor import SupervisorConfig, WorkerSupervisor
from auto_coder.worker_supervisor_store import SupervisorStore
from auto_coder.worker_versions import InstalledProvenance, ReadyReceipt, WorkerVersionPreparer


def config(tmp_path: Path, command: tuple[str, ...] | None = None) -> SupervisorConfig:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return SupervisorConfig("beta-worker", "beta", "owner/repo", tmp_path, workspace, Path(sys.executable), tmp_path / "versions", command)


def request(endpoint: Path, payload: dict[str, object]) -> dict[str, object]:
    client: socket.socket | None = None
    for _ in range(500):
        candidate = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            candidate.connect(str(endpoint))
            client = candidate
            break
        except (FileNotFoundError, ConnectionRefusedError):
            candidate.close()
            time.sleep(0.01)
    if client is None:
        raise AssertionError("supervisor control socket did not become reachable")
    client.sendall(json.dumps(payload).encode() + b"\n")
    response = json.loads(client.makefile("rb").readline())
    client.close()
    return response


def test_store_rejects_corrupt_schema(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text('{"schema_version":2}')
    try:
        SupervisorStore(path).read()
    except ValueError as error:
        assert str(error) == "invalid supervisor state"
    else:
        raise AssertionError("corrupt state was accepted")


def test_corrupt_selected_runtime_pointer_refuses_start_without_replacement(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    state = supervisor.store.read()
    state["selected_runtime_id"] = {"unexpected": "object"}
    supervisor.store.write(state)
    persisted = supervisor.store.path.read_bytes()

    with patch("auto_coder.worker_supervisor.subprocess.Popen") as spawn:
        assert supervisor.apply({"operation_id": "new", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}
        spawn.assert_not_called()
    assert supervisor.store.path.read_bytes() == persisted


def test_missing_selected_runtime_pointer_with_prior_worker_refuses_start(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    state = supervisor.store.read()
    state["last_worker"] = {"runtime_id": "bootstrap", "deployment_generation": "earlier"}
    state["stopped"] = True
    supervisor.store.write(state)

    with patch("auto_coder.worker_supervisor.subprocess.Popen") as spawn:
        assert supervisor.apply({"operation_id": "new", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}
        spawn.assert_not_called()


def test_corrupt_persisted_runtime_pointer_is_fenced_through_control_socket(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    environment = os.environ.copy()
    environment.update(
        AUTO_CODER_SUPERVISOR_INSTANCE_ID="beta-worker",
        AUTO_CODER_CHANNEL="beta",
        AUTO_CODER_REPOSITORY="owner/repo",
        AUTO_CODER_RUNTIME_ROOT=str(tmp_path),
        AUTO_CODER_WORKSPACE_ROOT=str(tmp_path),
        AUTO_CODER_SUPERVISOR_AUTO_START="0",
    )
    process = subprocess.Popen([sys.executable, "-m", "auto_coder.worker_supervisor"], env=environment)
    endpoint = tmp_path / "supervisor" / "control.sock"
    try:
        assert request(endpoint, {"operation_id": "initial-inspect", "operation": "INSPECT"})["status"] == "UNKNOWN"
        state_file = tmp_path / "supervisor" / "state.json"
        corrupt_cases = (
            {"schema_version": 1, "operations": {}, "worker": None, "stopped": False, "selected_runtime_id": {"bad": "pointer"}},
            {"schema_version": 1, "operations": {}, "worker": None, "stopped": True, "last_worker": {"runtime_id": "bootstrap"}},
        )
        for index, state in enumerate(corrupt_cases):
            state_file.write_text(json.dumps(state))
            original = state_file.read_bytes()
            assert request(endpoint, {"operation_id": f"start-{index}", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}
            assert request(endpoint, {"operation_id": f"inspect-{index}", "operation": "INSPECT"})["status"] == "NEEDS_ATTENTION"
            assert state_file.read_bytes() == original
            assert process.poll() is None
    finally:
        process.terminate()
        process.wait(timeout=5)


def test_control_socket_survives_client_disconnect_and_remains_queryable(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    environment = os.environ.copy()
    environment.update(
        AUTO_CODER_SUPERVISOR_INSTANCE_ID="beta-worker",
        AUTO_CODER_CHANNEL="beta",
        AUTO_CODER_REPOSITORY="owner/repo",
        AUTO_CODER_RUNTIME_ROOT=str(tmp_path),
        AUTO_CODER_WORKSPACE_ROOT=str(tmp_path),
        AUTO_CODER_SUPERVISOR_AUTO_START="0",
    )
    endpoint = tmp_path / "supervisor" / "control.sock"
    process = subprocess.Popen([sys.executable, "-m", "auto_coder.worker_supervisor"], env=environment)
    try:
        first = request(endpoint, {"operation_id": "inspect-1", "operation": "INSPECT"})
        assert first["status"] == "UNKNOWN"
        assert process.poll() is None
        second = request(endpoint, {"operation_id": "inspect-2", "operation": "INSPECT"})
        assert second["supervisor_incarnation"] == first["supervisor_incarnation"]
        assert process.poll() is None
    finally:
        process.terminate()
        process.wait(timeout=5)


def test_aborted_control_client_never_terminates_supervisor(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    environment = os.environ.copy()
    environment.update(
        AUTO_CODER_SUPERVISOR_INSTANCE_ID="beta-worker",
        AUTO_CODER_CHANNEL="beta",
        AUTO_CODER_REPOSITORY="owner/repo",
        AUTO_CODER_RUNTIME_ROOT=str(tmp_path),
        AUTO_CODER_WORKSPACE_ROOT=str(tmp_path),
        AUTO_CODER_SUPERVISOR_AUTO_START="0",
    )
    endpoint = tmp_path / "supervisor" / "control.sock"
    process = subprocess.Popen([sys.executable, "-m", "auto_coder.worker_supervisor"], env=environment)
    try:
        original = request(endpoint, {"operation_id": "original-inspect", "operation": "INSPECT"})
        for index in range(8):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(endpoint))
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                client.sendall(json.dumps({"operation_id": f"aborted-{index}", "operation": "INSPECT"}).encode() + b"\n")
            observed = request(endpoint, {"operation_id": f"after-abort-{index}", "operation": "INSPECT"})
            assert observed["supervisor_incarnation"] == original["supervisor_incarnation"]
            assert process.poll() is None
    finally:
        process.terminate()
        process.wait(timeout=5)


def test_reset_during_response_write_does_not_escape_request_handler(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))

    class ResetStream:
        def readline(self, _limit: int) -> bytes:
            return b'{"operation_id":"inspect","operation":"INSPECT"}\n'

        def write(self, _payload: bytes) -> None:
            raise ConnectionResetError("peer closed before response")

    class ResetConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def settimeout(self, _seconds: int) -> None:
            return None

        def makefile(self, _mode: str) -> ResetStream:
            return ResetStream()

    supervisor._serve(ResetConnection())  # type: ignore[arg-type]


def test_second_supervisor_cannot_take_over_live_control_socket(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    environment = os.environ.copy()
    environment.update(
        AUTO_CODER_SUPERVISOR_INSTANCE_ID="beta-worker",
        AUTO_CODER_CHANNEL="beta",
        AUTO_CODER_REPOSITORY="owner/repo",
        AUTO_CODER_RUNTIME_ROOT=str(tmp_path),
        AUTO_CODER_WORKSPACE_ROOT=str(tmp_path),
        AUTO_CODER_SUPERVISOR_AUTO_START="0",
    )
    endpoint = tmp_path / "supervisor" / "control.sock"
    first = subprocess.Popen([sys.executable, "-m", "auto_coder.worker_supervisor"], env=environment)
    second: subprocess.Popen[bytes] | None = None
    try:
        original = request(endpoint, {"operation_id": "inspect-first", "operation": "INSPECT"})
        second = subprocess.Popen(
            [sys.executable, "-m", "auto_coder.worker_supervisor"],
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert second.wait(timeout=10) != 0
        still_owned = request(endpoint, {"operation_id": "inspect-after-contender", "operation": "INSPECT"})
        assert still_owned["supervisor_incarnation"] == original["supervisor_incarnation"]
        assert first.poll() is None
    finally:
        if second is not None and second.poll() is None:
            second.terminate()
            second.wait(timeout=5)
        first.terminate()
        first.wait(timeout=5)


def test_control_socket_survives_child_exit_before_lifetime_capture(
    tmp_path: Path,
    _use_real_commands: None,
    _use_real_sleep: None,
) -> None:
    launches = tmp_path / "launches"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    child_script = f"from pathlib import Path; Path({str(launches)!r}).open('a').write('x')"
    entry = (
        "import sys; from pathlib import Path; "
        "from auto_coder.worker_supervisor import SupervisorConfig, WorkerSupervisor; "
        f"config=SupervisorConfig('beta-worker','beta','owner/repo',Path({str(tmp_path)!r}),Path({str(workspace)!r}),Path(sys.executable),"
        f"Path({str(tmp_path / 'versions')!r}),(sys.executable,'-c',{child_script!r})); "
        "supervisor=WorkerSupervisor(config); original=supervisor._start_token; first=[True]\n"
        "def sample(pid):\n"
        " if first[0]:\n"
        "  first[0]=False; supervisor.child.wait(timeout=5)\n"
        " return original(pid)\n"
        "supervisor._start_token=sample; supervisor.run()"
    )
    process = subprocess.Popen([sys.executable, "-c", entry])
    reconstructed = None
    endpoint = tmp_path / "supervisor" / "control.sock"
    try:
        started = request(endpoint, {"operation_id": "start", "operation": "START"})
        assert started == {
            "status": "UNKNOWN",
            "reason": "child lifetime unavailable during startup",
        }
        inspected = request(endpoint, {"operation_id": "inspect", "operation": "INSPECT"})
        assert inspected["status"] == "UNKNOWN"
        assert process.poll() is None
        assert request(endpoint, {"operation_id": "retry", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}
        assert launches.read_text() == "x"
        process.terminate()
        process.wait(timeout=5)
        reconstructed = subprocess.Popen([sys.executable, "-c", entry])
        assert request(endpoint, {"operation_id": "start", "operation": "START"})["status"] == "UNKNOWN"
        assert request(endpoint, {"operation_id": "retry-after-reconstruction", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}
        assert launches.read_text() == "x"
    finally:
        for owner in (process, reconstructed):
            if owner is not None and owner.poll() is None:
                owner.terminate()
                owner.wait(timeout=5)


def test_same_id_changed_operation_preserves_original_acceptance(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    original = {"operation_id": "K", "operation": "REQUEST_GRACEFUL_STOP"}
    assert supervisor.apply(original) == {"status": "UNKNOWN"}
    assert supervisor.apply(original) == {"status": "UNKNOWN"}
    assert supervisor.apply({"operation_id": "K", "operation": "START"}) == {"status": "CONFLICT"}
    persisted = json.loads((tmp_path / "supervisor" / "state.json").read_text())
    assert persisted["operations"]["K"]["request"] == original


def test_typed_operation_rejects_untrusted_launch_parameters(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    malicious_fields = (
        ("command", ["/bin/sh", "-c", "unexpected"]),
        ("interpreter", "/tmp/other-python"),
        ("user", "root"),
        ("network", "host"),
        ("target", "other/repository"),
    )

    class Child:
        pid = 123

    with patch("auto_coder.worker_supervisor.subprocess.Popen", return_value=Child()) as spawn, patch.object(supervisor, "_start_token", return_value="77"):
        for index, (field, value) in enumerate(malicious_fields):
            result = supervisor.apply({"operation_id": f"reject-{index}", "operation": "START", field: value})
            assert result == {"status": "UNSUPPORTED"}
        spawn.assert_not_called()
    assert not supervisor.store.path.exists()


def test_start_uses_fixed_configuration_and_fences_second_start(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))

    class Child:
        pid = 123

    with patch("auto_coder.worker_supervisor.subprocess.Popen", return_value=Child()) as spawn, patch.object(supervisor, "_start_token", return_value="77"):
        result = supervisor.apply({"operation_id": "one", "operation": "START"})
        assert result["status"] == "RUNNING"
        assert result["worker"]["process_run_id"] is None
        assert supervisor.apply({"operation_id": "two", "operation": "START"}) == {"status": "CONFLICT"}
    assert spawn.call_args.args[0][:4] == [sys.executable, "-m", "auto_coder.cli", "process-issues"]
    assert spawn.call_args.kwargs["env"]["AUTO_CODER_DEPLOYMENT_GENERATION"]


@pytest.mark.parametrize(
    "damage",
    [
        "missing-operations",
        "invalid-operations",
        "missing-record",
        "invalid-record",
        "missing-effect",
        "invalid-effect",
        "missing-request",
        "invalid-request",
        "wrong-operation",
        "unknown-request-field",
        "wrong-id",
        "wrong-digest",
        "missing-runtime",
        "wrong-runtime",
        "missing-result",
        "invalid-result",
        "terminal-result",
        "ambiguous-start",
    ],
)
def test_start_requires_accepted_pending_launch_record(tmp_path: Path, damage: str) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    state = supervisor.store.read()
    runtime = {"runtime_id": "bootstrap", "interpreter_path": sys.executable, "ready": None}
    request = {"operation_id": "launch", "operation": "START"}
    record = {"digest": supervisor._digest(request), "request": request, "runtime": runtime, "effect_generation": "a" * 32, "result": {"status": "IN_PROGRESS"}}
    state["operations"]["launch"] = record
    if damage == "missing-operations":
        state.pop("operations")
    elif damage == "invalid-operations":
        state["operations"] = []
    elif damage == "missing-record":
        state["operations"].clear()
    elif damage == "invalid-record":
        state["operations"]["launch"] = []
    elif damage == "missing-effect":
        record.pop("effect_generation")
    elif damage == "invalid-effect":
        record["effect_generation"] = "not-an-effect-generation"
    elif damage == "missing-request":
        record.pop("request")
    elif damage == "invalid-request":
        record["request"] = []
    elif damage == "wrong-operation":
        request["operation"] = "REQUEST_GRACEFUL_STOP"
        record["digest"] = supervisor._digest(request)
    elif damage == "unknown-request-field":
        request["unrecognized"] = "value"
    elif damage == "wrong-id":
        request["operation_id"] = "another-launch"
    elif damage == "wrong-digest":
        record["digest"] = "0" * 64
    elif damage == "missing-runtime":
        record.pop("runtime")
    elif damage == "wrong-runtime":
        record["runtime"] = {"runtime_id": "anotherRuntime"}
    elif damage == "missing-result":
        record.pop("result")
    elif damage == "invalid-result":
        record["result"] = []
    elif damage == "terminal-result":
        record["result"]["status"] = "RUNNING"
    elif damage == "ambiguous-start":
        record["result"]["status"] = "UNKNOWN"
    before = json.dumps(state, sort_keys=True)
    with patch.object(supervisor, "_verify_runtime") as verify, patch.object(supervisor.store, "write") as write, patch("auto_coder.worker_supervisor.subprocess.Popen") as spawn:
        assert supervisor._start(state, runtime, "launch") == {"status": "NEEDS_ATTENTION", "reason": "accepted pending launch record unavailable"}
        verify.assert_not_called()
        write.assert_not_called()
        spawn.assert_not_called()
    assert json.dumps(state, sort_keys=True) == before
    assert supervisor.child is None


def test_stale_worker_fences_do_not_signal_current_real_child(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)")))
    started = supervisor.apply({"operation_id": "start", "operation": "START"})
    worker = started["worker"]
    assert isinstance(worker, dict)
    try:
        stale = supervisor.apply({"operation_id": "stale", "operation": "REQUEST_GRACEFUL_STOP", "expected_process_run_id": "old-run", "expected_generation": "old-generation"})
        assert stale == {"status": "CONFLICT"}
        assert supervisor._is_alive(worker)
        exact = supervisor.apply({"operation_id": "exact", "operation": "REQUEST_GRACEFUL_STOP", "expected_generation": worker["deployment_generation"]})
        assert exact["status"] == "DRAINING"
    finally:
        assert supervisor.child is not None
        supervisor.child.wait(timeout=5)


def test_persisted_stale_pid_start_token_cannot_signal_live_replacement(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    supervisor = WorkerSupervisor(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)")))
    started = supervisor.apply({"operation_id": "original-start", "operation": "START"})
    worker = started["worker"]
    assert isinstance(worker, dict)
    assert supervisor.child is not None

    # A different live process occupies the persisted PID, but not its lifetime.
    time.sleep(0.1)
    replacement = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        replacement_token = WorkerSupervisor._start_token(replacement.pid)
        assert replacement_token != worker["start_token"]
        state = supervisor.store.read()
        state["worker"]["pid"] = replacement.pid
        supervisor.store.write(state)

        recovered = WorkerSupervisor(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)")))
        inspected = recovered.apply({"operation_id": "stale-inspect", "operation": "INSPECT"})
        assert inspected["status"] == "UNKNOWN"
        assert inspected["worker"]["pid"] == replacement.pid
        assert inspected["worker"]["binding_status"] == "UNAVAILABLE"
        assert "runtime_binding" not in inspected["worker"]

        stop = recovered.apply(
            {
                "operation_id": "stale-lifetime-stop",
                "operation": "REQUEST_GRACEFUL_STOP",
                "expected_generation": worker["deployment_generation"],
            }
        )
        assert stop["status"] == "UNKNOWN"
        assert replacement.poll() is None
        assert supervisor.child.poll() is None
        assert recovered.apply({"operation_id": "unsafe-restart", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}
        assert recovered.child is None
        assert not recovered.store.read()["worker"].get("stop_requested")
    finally:
        replacement.terminate()
        replacement.wait(timeout=5)
        supervisor.child.terminate()
        supervisor.child.wait(timeout=5)


def test_crash_without_terminal_receipt_stays_unknown_and_blocks_start(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(30)")))
    assert supervisor.apply({"operation_id": "start", "operation": "START"})["status"] == "RUNNING"
    assert supervisor.child is not None
    # End a demonstrably running child without a terminal receipt. A child
    # executing `pass` can exit before the START acknowledgement is observed.
    supervisor.child.kill()
    supervisor.child.wait(timeout=5)
    assert supervisor.apply({"operation_id": "stop", "operation": "REQUEST_GRACEFUL_STOP"})["status"] == "UNKNOWN"
    assert supervisor.apply({"operation_id": "new", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}


def test_confirmed_crashed_successor_allows_one_previous_prepared_runtime_recovery(tmp_path: Path) -> None:
    """Use real OS child lifetimes; only the READY producer is controlled here."""
    supervisor = WorkerSupervisor(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)")))
    old = {"runtime_id": "preparedOld", "interpreter_path": sys.executable, "ready": {"installed_runtime_id": "preparedOld", "environment_path": str(tmp_path)}, "ready_path": "/versions/old/READY.json"}
    new = {"runtime_id": "preparedNew", "interpreter_path": sys.executable, "ready": {"installed_runtime_id": "preparedNew", "environment_path": str(tmp_path)}, "ready_path": "/versions/new/READY.json"}
    selections = {"preparedOld": old, "preparedNew": new}
    with patch.object(supervisor, "_resolve_runtime", side_effect=selections.get), patch.object(supervisor, "_verify_runtime", side_effect=lambda runtime: runtime if runtime in (old, new) else None):
        first = supervisor.apply({"operation_id": "old-start", "operation": "START", "runtime_id": "preparedOld"})
        assert first["status"] == "RUNNING"
        state = supervisor.store.read()
        state["worker"]["process_run_id"] = "old-worker-run"
        supervisor.store.write(state)
        stop = {"operation_id": "old-stop", "operation": "REQUEST_GRACEFUL_STOP", "expected_process_run_id": "old-worker-run", "expected_generation": first["worker"]["deployment_generation"], "expected_runtime_id": "preparedOld"}
        try:
            assert supervisor.apply(stop)["status"] == "DRAINING"
            assert supervisor.child is not None
            supervisor.child.wait(timeout=5)
            receipt = {"schema_version": 1, "repository": "owner/repo", "channel": "beta", "deployment_generation": first["worker"]["deployment_generation"], "process_run_id": "old-worker-run", "lifecycle_state": "stopped", "is_graceful_ready": True, "unsettled_count": 0}
            (tmp_path / "last-terminal.json").write_text(json.dumps(receipt))
            assert supervisor.apply(stop)["status"] == "STOPPED"
            next_child = supervisor.apply({"operation_id": "new-start", "operation": "START", "runtime_id": "preparedNew", "expected_runtime_id": "preparedOld"})
            assert next_child["status"] == "RUNNING"
            assert supervisor.child is not None
            supervisor.child.kill()
            supervisor.child.wait(timeout=5)
            assert supervisor.inspect()["alive"] is False
            recover = {"operation_id": "restore-prior", "operation": "RECOVER_PREVIOUS", "runtime_id": "preparedOld", "expected_runtime_id": "preparedNew", "expected_generation": next_child["worker"]["deployment_generation"], "expected_process_run_id": None}
            restored = supervisor.apply(recover)
            assert restored["status"] == "RUNNING"
            assert restored["worker"]["runtime_id"] == "preparedOld"
            assert supervisor.store.read()["prior_recovery_attempted"] is True
            assert supervisor.apply(recover) == restored
            assert supervisor.apply({**recover, "operation_id": "second-recovery"})["status"] == "CONFLICT"
        finally:
            if supervisor.child is not None and supervisor.child.poll() is None:
                supervisor.child.terminate()
                supervisor.child.wait(timeout=5)


def test_previous_runtime_recovery_limit_is_per_failed_process_generation(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    old = {"runtime_id": "preparedOld", "ready": {"source_sha": "a" * 40}, "interpreter_path": sys.executable}
    prior = {"runtime_id": "preparedOld", "ready": old["ready"]}

    def failed_state(generation: str) -> dict[str, object]:
        state = supervisor.store.read()
        state.update(worker={"runtime_id": "preparedNew", "deployment_generation": generation}, last_worker=prior, selected_runtime_id="preparedNew", stopped=False)
        return state

    with patch.object(supervisor, "_is_alive", return_value=False), patch.object(supervisor, "_verify_runtime", return_value=old), patch.object(supervisor, "_start", return_value={"status": "RUNNING"}) as start:
        first = failed_state("failed-generation-a")
        assert supervisor._recover_previous(first, old, "recovery-a")["status"] == "RUNNING"
        assert first["prior_recovery_generation"] == "failed-generation-a"
        assert supervisor._recover_previous({**first, "worker": {"runtime_id": "preparedNew", "deployment_generation": "failed-generation-a"}, "selected_runtime_id": "preparedNew"}, old, "recovery-a")["status"] == "CONFLICT"
        second = failed_state("failed-generation-b")
        assert supervisor._recover_previous(second, old, "recovery-b")["status"] == "RUNNING"
        assert second["prior_recovery_generation"] == "failed-generation-b"
        assert start.call_count == 2


@pytest.mark.parametrize("socket_available", [True, False, "storage-unavailable"])
def test_release_pid1_reboot_recovery_consumes_pinned_prior_ready_once(tmp_path: Path, socket_available) -> None:
    settings = replace(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)")), instance_id="release-worker", channel="release")
    first = WorkerSupervisor(settings)
    prior = {"runtime_id": "preparedOld", "interpreter_path": sys.executable, "ready": {"installed_runtime_id": "preparedOld", "environment_path": str(tmp_path)}, "ready_path": "/versions/old/READY.json"}
    state = first.store.read()
    state.update(
        worker={"pid": 12345, "start_token": "failed-token", "runtime_id": "preparedNew", "deployment_generation": "failed-generation", "process_run_id": "candidate-run"},
        last_worker={"runtime_id": "preparedOld", "ready": prior["ready"]},
        selected_runtime_id="preparedNew",
        stopped=False,
    )
    first.store.write(state)
    recovery = {"operation_id": "restore-prior", "operation": "RECOVER_PREVIOUS_REBOOT", "runtime_id": "preparedOld", "expected_runtime_id": "preparedNew", "expected_generation": "failed-generation", "expected_process_run_id": "candidate-run"}
    with (
        patch.object(first, "_resolve_runtime", return_value=prior),
        patch.object(first, "_verify_runtime", return_value=prior),
        patch.object(first, "_is_alive", return_value=True),
        patch.object(first, "_reconcile_worker"),
        patch.object(
            first,
            "_reboot_candidate_evidence",
            return_value={"pid": 12345, "start_token": "failed-token", "process_run_id": "candidate-run", "deployment_generation": "failed-generation", "runtime_id": "preparedNew", "socket_device": 1, "socket_inode": 2, "socket_ctime_ns": 3, "startup_reconciled": False, "daemon_serving": False},
        ),
        patch.object(first, "_pid1_lifetime_token", return_value="pid1-original"),
        patch.object(WorkerSupervisor, "_is_pid1", return_value=True),
        patch("auto_coder.worker_supervisor.subprocess.Popen") as launch,
    ):
        result = first.apply(recovery)
        assert result["status"] == "RESTARTING"
        assert first.apply(recovery) == result
        assert first.apply({**recovery, "operation_id": "second-restore"})["status"] == "NEEDS_ATTENTION"
        launch.assert_not_called()
        with patch("auto_coder.worker_supervisor.os._exit") as exit_pid1:
            first._exit_for_reboot_if_eligible()
            exit_pid1.assert_called_once_with(81)
    requested = first.store.read()
    assert requested["reboot_recovery"] == {
        "operation_id": "restore-prior",
        "origin_incarnation": first.incarnation,
        "origin_pid1_start_token": "pid1-original",
        "failed_generation": "failed-generation",
        "eligibility": {"pid": 12345, "start_token": "failed-token", "process_run_id": "candidate-run", "deployment_generation": "failed-generation", "runtime_id": "preparedNew", "socket_device": 1, "socket_inode": 2, "socket_ctime_ns": 3, "startup_reconciled": False, "daemon_serving": False},
        "phase": "REQUESTED",
    }
    assert requested["worker"]["runtime_id"] == "preparedNew"
    # Without an actual Docker restart, there is no prior-runtime launch or
    # confirmed recovery, even after the durable request is acknowledged.
    assert requested["operations"]["restore-prior"]["result"]["status"] == "RESTARTING"

    resumed = WorkerSupervisor(settings)
    try:
        with patch.object(resumed, "_is_alive", return_value=False), patch.object(resumed, "_verify_runtime", return_value=prior), patch.object(resumed, "_pid1_lifetime_token", return_value="pid1-restarted"), patch.object(WorkerSupervisor, "_is_pid1", return_value=True):
            cleanup = resumed._remove_original_reboot_socket
            with patch.object(resumed, "_remove_original_reboot_socket", side_effect=cleanup if socket_available else lambda evidence: False):
                if socket_available == "storage-unavailable":
                    with patch.object(resumed.store, "write", side_effect=OSError("unavailable")):
                        resumed._resume_reboot_recovery()
                else:
                    resumed._resume_reboot_recovery()
        restored = resumed.store.read()
        if socket_available == "storage-unavailable":
            assert resumed.child is None and restored == requested
            return
        if not socket_available:
            assert resumed.child is None and restored["worker"] is None
            assert restored["prior_recovery_generation"] == "failed-generation"
            assert restored["reboot_recovery"]["phase"] == "RECOVERING"
            assert restored["operations"]["restore-prior"]["result"] == {"status": "NEEDS_ATTENTION", "reason": "original_reboot_socket_not_reclaimable"}
            with patch("auto_coder.worker_supervisor.subprocess.Popen") as launch:
                WorkerSupervisor(settings)._resume_reboot_recovery()
                launch.assert_not_called()
            return
        assert "reboot_recovery" not in restored
        assert restored["operations"]["restore-prior"]["result"]["status"] == "IN_PROGRESS"
        assert restored["operations"]["restore-prior"]["reboot_evidence"] == {
            "origin_incarnation": first.incarnation,
            "origin_pid1_start_token": "pid1-original",
            "recovered_incarnation": resumed.incarnation,
            "recovered_pid1_start_token": "pid1-restarted",
            "failed_generation": "failed-generation",
            "original_socket_reclaimed": True,
        }
        assert restored["worker"]["runtime_id"] == "preparedOld"
        assert restored["worker"]["launch_operation_id"] == "restore-prior"
        assert restored["prior_recovery_generation"] == "failed-generation"
        assert restored["failed_worker"]["runtime_id"] == "preparedNew"
        assert restored["worker"]["deployment_generation"] != "failed-generation"
        with patch.object(WorkerSupervisor, "_is_pid1", return_value=True), patch("auto_coder.worker_supervisor.subprocess.Popen") as launch:
            WorkerSupervisor(settings)._resume_reboot_recovery()
            launch.assert_not_called()
    finally:
        if resumed.child is not None and resumed.child.poll() is None:
            resumed.child.terminate()
            resumed.child.wait(timeout=5)


def test_reboot_recovery_refuses_beta_and_surviving_candidate(tmp_path: Path) -> None:
    prior = {"runtime_id": "preparedOld", "interpreter_path": sys.executable, "ready": {"installed_runtime_id": "preparedOld"}}
    settings = replace(config(tmp_path), instance_id="release-worker", channel="release")
    supervisor = WorkerSupervisor(settings)
    state = supervisor.store.read()
    state.update(worker={"pid": 12345, "start_token": "failed-token", "runtime_id": "preparedNew", "deployment_generation": "failed-generation", "process_run_id": "candidate-run"}, last_worker={"runtime_id": "preparedOld", "ready": prior["ready"]}, selected_runtime_id="preparedNew")
    supervisor.store.write(state)
    payload = {"operation_id": "restore-prior", "operation": "RECOVER_PREVIOUS_REBOOT", "runtime_id": "preparedOld", "expected_runtime_id": "preparedNew", "expected_generation": "failed-generation", "expected_process_run_id": "candidate-run"}
    with (
        patch.object(supervisor, "_resolve_runtime", return_value=prior),
        patch.object(supervisor, "_verify_runtime", return_value=prior),
        patch.object(supervisor, "_is_alive", return_value=True),
        patch.object(supervisor, "_reconcile_worker"),
        patch.object(
            supervisor,
            "_reboot_candidate_evidence",
            return_value={"pid": 12345, "start_token": "failed-token", "process_run_id": "candidate-run", "deployment_generation": "failed-generation", "runtime_id": "preparedNew", "socket_device": 1, "socket_inode": 2, "socket_ctime_ns": 3, "startup_reconciled": False, "daemon_serving": False},
        ),
        patch.object(supervisor, "_pid1_lifetime_token", return_value="pid1-original"),
        patch.object(WorkerSupervisor, "_is_pid1", return_value=True),
    ):
        assert supervisor.apply(payload)["status"] == "RESTARTING"
        with patch("auto_coder.worker_supervisor.os._exit") as exit_pid1:
            supervisor._exit_for_reboot_if_eligible()
            exit_pid1.assert_called_once_with(81)

    reconstruction = WorkerSupervisor(settings)
    with (
        patch.object(reconstruction, "_is_alive", return_value=True),
        patch.object(reconstruction, "_verify_runtime", return_value=prior),
        patch.object(reconstruction, "_pid1_lifetime_token", return_value="pid1-restarted"),
        patch.object(WorkerSupervisor, "_is_pid1", return_value=True),
        patch("auto_coder.worker_supervisor.subprocess.Popen") as launch,
    ):
        reconstruction._resume_reboot_recovery()
        launch.assert_not_called()
    assert supervisor.store.read()["operations"]["restore-prior"]["result"]["status"] == "NEEDS_ATTENTION"

    beta = WorkerSupervisor(replace(settings, channel="beta"))
    beta.store = SupervisorStore(tmp_path / "other" / "state.json")
    beta_state = beta.store.read()
    beta_state.update(worker=state["worker"], last_worker=state["last_worker"], selected_runtime_id="preparedNew")
    beta.store.write(beta_state)
    with patch.object(beta, "_resolve_runtime", return_value=prior), patch.object(beta, "_is_alive", return_value=True), patch.object(beta, "_reconcile_worker"), patch.object(WorkerSupervisor, "_is_pid1", return_value=True):
        assert beta.apply(payload)["status"] == "CONFLICT"
    assert beta.store.read().get("reboot_recovery") is None


def test_reboot_recovery_requires_verified_prior_runtime(tmp_path: Path) -> None:
    settings = replace(config(tmp_path), instance_id="release-worker", channel="release")
    supervisor = WorkerSupervisor(settings)
    state = supervisor.store.read()
    state.update(worker={"runtime_id": "preparedNew", "deployment_generation": "failed-generation"}, last_worker=None, selected_runtime_id="preparedNew")
    supervisor.store.write(state)
    request = {"operation_id": "restore-without-prior", "operation": "RECOVER_PREVIOUS_REBOOT", "runtime_id": "preparedOld", "expected_runtime_id": "preparedNew", "expected_generation": "failed-generation", "expected_process_run_id": None}
    with (
        patch.object(supervisor, "_resolve_runtime", return_value={"runtime_id": "preparedOld"}),
        patch.object(supervisor, "_is_alive", return_value=True),
        patch.object(supervisor, "_reconcile_worker"),
        patch.object(WorkerSupervisor, "_is_pid1", return_value=True),
        patch("auto_coder.worker_supervisor.subprocess.Popen") as launch,
    ):
        assert supervisor.apply(request)["status"] == "CONFLICT"
        launch.assert_not_called()
    assert supervisor.store.read().get("reboot_recovery") is None


def test_reconstruction_fences_unresolved_durable_effect(tmp_path: Path) -> None:
    first = WorkerSupervisor(config(tmp_path))
    state = first.store.read()
    state["operations"]["lost"] = {"digest": "digest", "request": {"operation": "REQUEST_GRACEFUL_STOP"}, "result": {"status": "IN_PROGRESS"}}
    first.store.write(state)
    reconstructed = WorkerSupervisor(config(tmp_path))
    assert reconstructed.apply({"operation_id": "new", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}


def test_missing_staged_runtime_never_falls_back_to_bootstrap(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    with patch("auto_coder.worker_supervisor.subprocess.Popen") as spawn:
        assert supervisor.apply({"operation_id": "staged", "operation": "START", "runtime_id": "missingruntime"}) == {"status": "UNAVAILABLE"}
    spawn.assert_not_called()


def test_held_staged_verification_does_not_block_inspection(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    entered = threading.Event()
    release = threading.Event()
    result: list[dict[str, object]] = []

    def held_resolution(_runtime_id: object) -> None:
        entered.set()
        assert release.wait(timeout=5)
        return None

    with patch.object(supervisor, "_resolve_runtime", side_effect=held_resolution):
        request = threading.Thread(
            target=lambda: result.append(
                supervisor.apply(
                    {
                        "operation_id": "held-stage",
                        "operation": "START",
                        "runtime_id": "preparedruntime",
                    }
                )
            )
        )
        request.start()
        assert entered.wait(timeout=2)

        inspection = supervisor.apply({"operation_id": "inspect-during-stage", "operation": "INSPECT"})
        assert inspection["status"] == "UNKNOWN"
        assert supervisor.store.read()["operations"] == {}

        release.set()
        request.join(timeout=2)
        assert not request.is_alive()
        assert result == [{"status": "UNAVAILABLE"}]
        assert supervisor.store.read()["operations"] == {}


def test_staged_ready_selection_revalidates_exact_receipt_and_profile(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    runtime_id = "d" * 32
    attempt = tmp_path / "versions" / "revisions" / ("k" * 64) / "attempt"
    environment = attempt / "venv"
    interpreter = environment / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("test interpreter")
    (environment / ".auto-coder-runtime-id").write_text(runtime_id + "\n")
    source = attempt / "source"
    source.mkdir()
    lock = b"first locked environment"
    (source / "uv.lock").write_bytes(lock)
    provenance = InstalledProvenance("a" * 40, "1.0")
    bindings = {
        "attempt_id": "attempt",
        "runtime_profile": "python-3.12",
        "environment_path": str(environment.resolve()),
        "interpreter_path": str(interpreter),
        "source_sha": provenance.source_revision,
        "distribution_version": provenance.distribution_version,
        "lock_sha256": hashlib.sha256(lock).hexdigest(),
        "installed_runtime_id": runtime_id,
    }
    identity = hashlib.sha256(json.dumps(bindings, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    receipt = ReadyReceipt(1, "a" * 40, "a" * 40, bindings["environment_path"], bindings["interpreter_path"], "1.0", bindings["lock_sha256"], "attempt", "python-3.12", runtime_id, identity, provenance, "2026-10-26T00:00:00+00:00")
    ready_path = attempt / "READY.json"
    ready_path.write_text(json.dumps(asdict(receipt)))

    with patch.object(WorkerVersionPreparer, "_observe", return_value=provenance), patch.object(WorkerVersionPreparer, "_interpreter_prefix", return_value=environment.resolve()):
        selected = supervisor._resolve_runtime(runtime_id)
        assert selected is not None
        assert selected["ready"]["lock_sha256"] == hashlib.sha256(lock).hexdigest()
        assert supervisor._verify_runtime(selected) == selected

        # Exercise the production default command branch with a validated
        # staged selection, not a custom-command fixture's PATH resolution.
        class Child:
            pid = 123

        with patch("auto_coder.worker_supervisor.subprocess.Popen", return_value=Child()) as spawn, patch.object(supervisor, "_start_token", return_value="77"):
            result = supervisor.apply({"operation_id": "staged-default", "operation": "START", "runtime_id": runtime_id})
        assert result["status"] == "RUNNING"
        assert spawn.call_args.args[0] == [
            str(interpreter),
            "-m",
            "auto_coder.cli",
            "process-issues",
            "--repo",
            "owner/repo",
            "--log-file",
            str(tmp_path / "logs" / "auto-coder.log"),
        ]
        assert spawn.call_args.kwargs["env"]["VIRTUAL_ENV"] == str(environment.resolve())
        assert spawn.call_args.kwargs["env"]["PATH"].split(os.pathsep)[0] == str(interpreter.parent)
        assert spawn.call_args.kwargs["cwd"] == tmp_path / "workspace"
        ready_path.write_text(json.dumps(asdict(replace(receipt, installed_at="replaced"))))
        assert supervisor._verify_runtime(selected) is None
        ready_path.write_text(json.dumps(asdict(receipt)))
        (source / "uv.lock").write_bytes(b"changed same-source lock")
        assert supervisor._verify_runtime(selected) is None
        (source / "uv.lock").write_bytes(lock)
        with patch.object(WorkerVersionPreparer, "read_ready", return_value=replace(receipt, runtime_profile="python-3.13")):
            assert supervisor._resolve_runtime(runtime_id) is None


def test_stop_reconciles_only_matching_terminal_receipt_and_exit(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)")))
    worker = supervisor.apply({"operation_id": "start", "operation": "START"})["worker"]
    assert isinstance(worker, dict)
    state = supervisor.store.read()
    state["worker"]["process_run_id"] = "real-worker-run"
    supervisor.store.write(state)
    stop = {"operation_id": "stop", "operation": "REQUEST_GRACEFUL_STOP", "expected_process_run_id": "real-worker-run", "expected_generation": worker["deployment_generation"]}
    assert supervisor.apply(stop)["status"] == "DRAINING"
    assert supervisor.child is not None
    supervisor.child.wait(timeout=5)
    assert supervisor.apply(stop)["status"] == "DRAINING"
    receipt = {"schema_version": 1, "repository": "owner/repo", "channel": "beta", "deployment_generation": worker["deployment_generation"], "process_run_id": "real-worker-run", "lifecycle_state": "stopped", "is_graceful_ready": True, "unsettled_count": 0}
    (tmp_path / "last-terminal.json").write_text(json.dumps(receipt))
    with socket.socket(socket.AF_UNIX) as conflict:
        conflict.bind(str(supervisor.worker_socket))
        conflict.listen()
        assert supervisor.apply(stop)["status"] == "DRAINING"
        assert supervisor.store.read()["worker"]["pid"] == worker["pid"]
    assert supervisor.apply(stop) == {"status": "STOPPED"}


def test_restart_refuses_changed_staged_ready_during_held_drain(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)")))
    worker = supervisor.apply({"operation_id": "first", "operation": "START"})["worker"]
    assert isinstance(worker, dict)
    state = supervisor.store.read()
    state["worker"]["process_run_id"] = "worker-run"
    supervisor.store.write(state)
    ready = {"installed_runtime_id": "runtimeA", "content_identity": "content1", "source_sha": "a" * 40}
    selected = {"runtime_id": "runtimeA", "interpreter_path": sys.executable, "ready": ready, "ready_path": "/private/READY.json"}
    restart = {"operation_id": "restart", "operation": "RESTART_WORKER", "runtime_id": "runtimeA", "expected_generation": worker["deployment_generation"]}

    with patch.object(supervisor, "_resolve_runtime", return_value=selected) as resolve:
        assert supervisor.apply(restart)["status"] == "DRAINING"
        assert supervisor.child is not None
        supervisor.child.wait(timeout=5)
        receipt = {"schema_version": 1, "repository": "owner/repo", "channel": "beta", "deployment_generation": worker["deployment_generation"], "process_run_id": "worker-run", "lifecycle_state": "stopped", "is_graceful_ready": True, "unsettled_count": 0}
        (tmp_path / "last-terminal.json").write_text(json.dumps(receipt))
        resolve.return_value = {**selected, "ready": {**ready, "content_identity": "content2"}}
        assert supervisor.apply(restart) == {"status": "UNAVAILABLE"}
        assert supervisor.apply(restart) == {"status": "UNAVAILABLE"}

    persisted = supervisor.store.read()
    assert persisted["worker"] is None
    assert persisted["operations"]["restart"]["runtime"] == selected
    assert persisted["last_worker"]["deployment_generation"] == worker["deployment_generation"]


def test_fresh_staged_runtime_binding_never_returns_stale_verified_identity(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)")))
    started = supervisor.apply({"operation_id": "start", "operation": "START"})
    worker = started["worker"]
    ready = {"interpreter_path": sys.executable, "source_sha": "a" * 40, "distribution_version": "1.0", "installed_provenance": {"source_revision": "a" * 40, "distribution_version": "1.0"}, "content_identity": "bound-content", "lock_sha256": "b" * 64}
    state = supervisor.store.read()
    state["worker"].update(runtime_id="runtimeA", ready=ready, ready_path="/private/READY.json")
    state["selected_runtime_id"] = "runtimeA"
    supervisor.store.write(state)
    artifact = {"source_revision": {"value": "a" * 40, "available": True}, "distribution_version": {"value": "1.0", "available": True}}
    observation = {"process_run_id": "genuine-run", "artifact": artifact}
    selected = {"runtime_id": "runtimeA", "interpreter_path": sys.executable, "ready": ready, "ready_path": "/private/READY.json"}
    try:
        with patch.object(supervisor, "_verify_runtime", return_value=selected) as verify, patch.object(supervisor, "_observation", return_value=observation) as observe:
            first = supervisor.inspect()["worker"]
            assert first["binding_status"] == "VERIFIED"
            assert first["runtime_binding"]["content_identity"] == "bound-content"

            observe.return_value = {"process_run_id": "genuine-run", "artifact": {**artifact, "distribution_version": {"value": "2.0", "available": True}}}
            second = supervisor.inspect()["worker"]
            assert second["binding_status"] == "CONFLICT"
            assert "runtime_binding" not in second

            observe.return_value = observation
            verify.return_value = None
            third = supervisor.inspect()["worker"]
            assert third["binding_status"] == "UNAVAILABLE"
            assert "runtime_binding" not in third
            # Reestablish VERIFIED immediately before actual OS death: a dead
            # child's old receipt must never remain an authoritative binding.
            verify.return_value = selected
            fresh = supervisor.inspect()["worker"]
            assert fresh["binding_status"] == "VERIFIED"
            assert fresh["runtime_binding"]["start_token"] == worker["start_token"]
            assert observe.call_count == 4
            assert supervisor.child is not None
            supervisor.child.terminate()
            supervisor.child.wait(timeout=5)
    finally:
        assert supervisor.child is not None
        if supervisor.child.poll() is None:
            supervisor.child.terminate()
            supervisor.child.wait(timeout=5)

    dead = supervisor.inspect()["worker"]
    assert dead["binding_status"] == "UNAVAILABLE"
    assert "runtime_binding" not in dead
    repeated = supervisor.inspect()["worker"]
    assert repeated["binding_status"] == "UNAVAILABLE"
    assert "runtime_binding" not in repeated
    persisted = supervisor.store.read()["worker"]
    assert persisted["binding_status"] == "UNAVAILABLE"
    assert "runtime_binding" not in persisted

    reconstructed = WorkerSupervisor(config(tmp_path, (sys.executable, "-c", "pass")))
    after_reconstruction = reconstructed.inspect()["worker"]
    assert after_reconstruction["binding_status"] == "UNAVAILABLE"
    assert "runtime_binding" not in after_reconstruction


def test_empty_shutdown_requires_durable_pristine_state(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    store = supervisor.store
    assert not supervisor._can_exit_before_launch()
    store.write(store.initial_state())
    assert supervisor._can_exit_before_launch()
    for conflict in (supervisor.worker_socket, tmp_path / "last-terminal.json"):
        conflict.touch()
        assert not supervisor._can_exit_before_launch()
        conflict.unlink()
    for change in (
        {"stopped": 0},
        {"stop_verified": False},
        {"last_worker": {"runtime_id": "bootstrap"}},
        {"launch_intent": {"generation": "pending"}},
        {"operations": {"launch": {"request": {"operation": "START"}, "result": {"status": "IN_PROGRESS"}}}},
        {"operations": {"stop": {"result": {"status": "UNKNOWN"}}}},
    ):
        store.write({**store.initial_state(), **change})
        before = store.path.read_bytes()
        assert not supervisor._can_exit_before_launch()
        assert store.path.read_bytes() == before
    store.path.write_text("{")
    assert not supervisor._can_exit_before_launch()


def test_shutdown_during_runtime_probe_blocks_late_start(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    supervisor.store.write(supervisor.store.initial_state())
    resolve = supervisor._resolve_runtime

    def interrupted(runtime_id):
        supervisor._handle_shutdown(signal.SIGTERM, None)
        return resolve(runtime_id)

    with patch.object(supervisor, "_resolve_runtime", side_effect=interrupted), patch("auto_coder.worker_supervisor.subprocess.Popen") as spawn:
        assert supervisor.apply({"operation": "START", "operation_id": "late"}) == {"status": "CONFLICT"}
        spawn.assert_not_called()
    assert supervisor.store.is_pristine()


@pytest.mark.timeout(45)
def _child_pids(pid: int) -> list[int]:
    try:
        return [int(value) for value in Path(f"/proc/{pid}/task/{pid}/children").read_text().split()]
    except FileNotFoundError:
        # Some Linux builds omit /proc/PID/task/PID/children.
        pass
    result = []
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            parent = path.read_text().rsplit(")", 1)[1].split()[1]
        except (FileNotFoundError, ProcessLookupError):
            continue
        if parent == str(pid):
            result.append(int(path.parent.name))
    return result


def _verify_container_stop(process: subprocess.Popen[bytes], root: Path, live: dict, incarnation: str, start_result: dict) -> None:
    terminal = root / "last-terminal.json"
    journal = root / "supervisor" / "state.json"
    shutdown_id = "container-shutdown-" + incarnation
    identity = {key: live[key] for key in ("pid", "start_token", "deployment_generation", "process_run_id")}
    hold = root / "fixture-hold-terminal-exit"
    hold.touch()
    pidfd = os.pidfd_open(live["pid"])
    try:
        # Shared CI shards can allocate a pidfd above select()'s FD_SETSIZE.
        exits = select.poll()
        exits.register(pidfd, select.POLLIN)
        # Pin the observed lifetime before signaling. Only the kernel can
        # make this descriptor readable, even if the PID is later reused.
        stat_fields = Path(f"/proc/{live['pid']}/stat").read_text().rsplit(")", 1)[1].split()
        assert stat_fields[1] == str(process.pid) and stat_fields[19] == live["start_token"]
        deadline = time.monotonic() + 10

        def wait_for_marker(name: str) -> None:
            while not (root / name).exists():
                assert process.poll() is None and time.monotonic() < deadline, name
                assert not exits.poll(20), name

        process.terminate()
        wait_for_marker("shutdown-returned-draining")
        wait_for_marker("fixture-draining")
        draining = json.loads(journal.read_text())
        operation = draining["operations"][shutdown_id]
        assert operation["request"] == {"operation_id": shutdown_id, "operation": "REQUEST_GRACEFUL_STOP"}
        assert operation["result"] == {"status": "DRAINING", "worker": draining["worker"]}
        assert draining["worker"]["stop_requested"] is True and "stop_signal_pending" not in draining["worker"]
        assert identity.items() <= draining["worker"].items()
        assert draining["stop_verified"] is False and not terminal.exists()

        (root / "fixture-release").touch()
        wait_for_marker("fixture-terminal-exit-held")
        receipt = json.loads(terminal.read_text())
        assert receipt["schema_version"] == 1 and receipt["terminal_reason"] == "supervisor SIGTERM"
        assert receipt["repository"] == "owner/repo" and receipt["channel"] == "beta"
        assert receipt["deployment_generation"] == live["deployment_generation"]
        assert receipt["process_run_id"] == live["process_run_id"]
        assert receipt["lifecycle_state"] == "stopped"
        assert receipt["is_graceful_ready"] is True and receipt["unsettled_count"] == 0
        assert not exits.poll(0)
        assert json.loads(journal.read_text()) == draining
        hold.unlink()
        [(observed, events)] = exits.poll(max(0, deadline - time.monotonic()) * 1000)
        assert observed == pidfd and events & select.POLLIN
        assert process.poll() is None
        # Resume the original iteration only after independent exit evidence.
        assert process.stdin is not None
        process.stdin.close()
        assert process.wait(timeout=max(0, deadline - time.monotonic())) == 0
    finally:
        os.close(pidfd)

    assert json.loads(terminal.read_text()) == receipt
    final = json.loads(journal.read_text())
    assert final["stop_verified"] is True and final["stopped"] is True
    assert final["worker"] is None and identity.items() <= final["last_worker"].items()
    assert set(final["operations"]) == {"explicit", shutdown_id}
    assert final["operations"]["explicit"]["result"] == start_result
    assert final["operations"][shutdown_id] == {**operation, "result": {"status": "STOPPED"}}


@pytest.mark.parametrize("history", ["fresh", "unknown-stop", "prior-worker", "missing", "socket"])
def test_empty_supervisor_sigterm(tmp_path: Path, history: str, _use_real_commands: None, _use_real_sleep: None) -> None:
    fixture = Path(__file__).resolve().parent / "fixtures" / "supervisor_bridge_worker.py"
    entry = """
import sys
from dataclasses import replace
from pathlib import Path
from auto_coder.worker_supervisor import SupervisorConfig, WorkerSupervisor

# Suspend scheduling at the real apply return, before the loop's independent
# retirement check. Never supply a result or change Supervisor state.
def pause_after_drain(frame, event, result):
    if event == "return" and frame.f_code is WorkerSupervisor.apply.__code__ and result and result.get("status") == "DRAINING":
        sys.setprofile(None)
        Path("shutdown-returned-draining").touch()
        if sys.stdin.buffer.read(1):
            raise AssertionError("expected EOF at shutdown barrier")

if sys.argv[2] == "hold":
    sys.setprofile(pause_after_drain)
config = replace(SupervisorConfig.environment(), child_command=(sys.executable, sys.argv[1]))
WorkerSupervisor(config).run()
"""
    # Keep both Unix socket paths short even in deeply nested checkouts.
    environment = {
        "HOME": str(tmp_path),
        "PATH": os.defpath,
        "PYTHONPATH": str(fixture.parents[2] / "src"),
        "AUTO_CODER_SUPERVISOR_INSTANCE_ID": "beta-worker",
        "AUTO_CODER_CHANNEL": "beta",
        "AUTO_CODER_REPOSITORY": "owner/repo",
        "AUTO_CODER_RUNTIME_ROOT": "/proc/self/cwd",
        "AUTO_CODER_WORKSPACE_ROOT": str(tmp_path),
        "AUTO_CODER_SUPERVISOR_AUTO_START": "0",
    }
    journal = tmp_path / "supervisor" / "state.json"
    inspect = {"operation_id": "inspect", "operation": "INSPECT"}
    for attempt in range(2):
        barrier = attempt == 1 and history == "fresh"
        process = subprocess.Popen([sys.executable, "-c", entry, str(fixture), "hold" if barrier else "normal"], cwd=tmp_path, env=environment, stdin=subprocess.PIPE if barrier else None, start_new_session=True)
        endpoint = Path(f"/proc/{process.pid}/cwd/supervisor/control.sock")
        try:
            observed = request(endpoint, inspect)
            print("INSPECT", process.pid, observed, _child_pids(process.pid))
            assert observed["status"] == "UNKNOWN"
            assert observed["worker"] is None and observed["alive"] is False
            assert _child_pids(process.pid) == []
            incarnation = observed["supervisor_incarnation"]
            if not attempt:
                original = incarnation
                initial = json.loads(journal.read_text()) if journal.exists() else {}
                assert initial.get("operations", {}) == {}
                assert initial.get("launch_intent") is None and initial.get("last_worker") is None
                if history == "unknown-stop":
                    assert request(endpoint, {"operation_id": "prior", "operation": "REQUEST_GRACEFUL_STOP"}) == {"status": "UNKNOWN"}
                    prior = journal.read_bytes()
                elif history == "prior-worker":
                    initial.update(selected_runtime_id="bootstrap", last_worker={"runtime_id": "bootstrap", "deployment_generation": "prior"})
                    journal.write_text(json.dumps(initial))
                elif history == "missing":
                    journal.unlink()
                elif history == "socket":
                    with socket.socket(socket.AF_UNIX) as conflict:
                        conflict.bind(str(endpoint.parents[1] / "management.sock"))
                process.terminate()
                assert process.wait(timeout=10) == 0
                persisted = json.loads(journal.read_text())
                print("after SIGTERM", process.pid, process.returncode, persisted)
                assert not (tmp_path / "last-terminal.json").exists()
                if history == "unknown-stop":
                    assert journal.read_bytes() == prior
                elif history != "fresh":
                    assert persisted["operations"]["container-shutdown-" + original]["result"] == {"status": "UNKNOWN"}
                if history == "fresh":
                    # A persisted empty journal must suppress even first-boot auto-start.
                    environment["AUTO_CODER_SUPERVISOR_AUTO_START"] = "1"
                continue

            assert incarnation != original
            start = {"operation": "START", "operation_id": "explicit", "expected_supervisor_incarnation": incarnation}
            result = request(endpoint, start)
            print("START", result, json.loads(journal.read_text()))
            if history != "fresh":
                assert result == {"status": "NEEDS_ATTENTION"}
                assert json.loads(journal.read_text()) == persisted
                assert _child_pids(process.pid) == []
                return
            assert result["status"] == "RUNNING"
            assert persisted == initial == {"schema_version": 1, "operations": {}, "worker": None, "stopped": False}
            assert request(endpoint, start) == result
            worker = result["worker"]
            pid = worker["pid"]
            for _ in range(300):
                live = request(endpoint, inspect)["worker"]
                if live and live["process_run_id"]:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("fixture did not publish a run ID")
            proc = Path(f"/proc/{pid}")
            stat_fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
            print("worker", pid, stat_fields[1], stat_fields[19], live["process_run_id"])
            assert _child_pids(process.pid) == [pid]
            assert stat_fields[1] == str(process.pid)
            assert stat_fields[19] == worker["start_token"] == live["start_token"]
            assert (proc / "cmdline").read_bytes().split(b"\0") == [os.fsencode(sys.executable), os.fsencode(fixture), b""]
            state = json.loads(journal.read_text())
            assert list(state["operations"]) == ["explicit"]
            assert state["operations"]["explicit"]["result"] == result
            assert state["worker"]["pid"] == live["pid"] == pid
            assert state["worker"]["deployment_generation"] == live["deployment_generation"] == worker["deployment_generation"]
            assert state["worker"]["process_run_id"] == live["process_run_id"]
            _verify_container_stop(process, tmp_path, live, incarnation, result)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            if process.stdin is not None:
                process.stdin.close()


def test_pid1_start_on_boot_and_sigterm_drains_child(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    child_script = "import time; time.sleep(60)"
    entry = (
        "from pathlib import Path; from auto_coder.worker_supervisor import SupervisorConfig, WorkerSupervisor; "
        f"WorkerSupervisor(SupervisorConfig('beta-worker', 'beta', 'owner/repo', Path({str(tmp_path)!r}), "
        f"Path({str(workspace)!r}), Path({sys.executable!r}), "
        f"child_command=({sys.executable!r}, '-c', {child_script!r}), start_on_boot=True)).run()"
    )
    process = subprocess.Popen([sys.executable, "-c", entry])
    try:
        inspected = request(tmp_path / "supervisor" / "control.sock", {"operation_id": "inspect", "operation": "INSPECT"})
        assert inspected["status"] == "RUNNING"
        assert inspected["worker"]["process_run_id"] is None
        process.terminate()
        assert process.wait(timeout=10) == 0
        state = json.loads((tmp_path / "supervisor" / "state.json").read_text())
        assert state["worker"]["stop_requested"] is True
        assert state["operations"]["container-shutdown-" + inspected["supervisor_incarnation"]]["request"]["operation"] == "REQUEST_GRACEFUL_STOP"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_real_management_bridge_held_drain_and_original_stop_replay(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    fixture = Path(__file__).parent / "fixtures" / "supervisor_bridge_worker.py"
    supervisor = WorkerSupervisor(config(tmp_path, (sys.executable, str(fixture))))
    started = supervisor.apply({"operation_id": "start", "operation": "START"})
    assert started["status"] == "RUNNING"
    try:
        for _ in range(300):
            live = supervisor.inspect()["worker"]
            if live["process_run_id"]:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("real management bridge never exposed its worker-owned run ID")
        assert live["process_run_id"] != live["deployment_generation"]
        assert live["binding_status"] == "UNAVAILABLE"  # No invented bootstrap lock identity.

        stop = {"operation_id": "stop", "operation": "REQUEST_GRACEFUL_STOP", "expected_process_run_id": live["process_run_id"], "expected_generation": live["deployment_generation"]}
        assert supervisor.apply(stop)["status"] == "DRAINING"
        for _ in range(300):
            if (tmp_path / "fixture-draining").exists():
                break
            time.sleep(0.02)
        else:
            raise AssertionError("real bridge worker never entered held drain")

        assert supervisor.apply({**stop, "operation": "RESTART_WORKER"}) == {"status": "CONFLICT"}
        assert supervisor.apply({**stop, "expected_generation": "stale"}) == {"status": "CONFLICT"}
        assert supervisor.apply(stop)["status"] == "DRAINING"
        assert supervisor.child is not None
        assert supervisor.child.poll() is None
        assert not (tmp_path / "last-terminal.json").exists()

        (tmp_path / "fixture-release").write_text("release")
        supervisor.child.wait(timeout=10)
        assert supervisor.apply(stop) == {"status": "STOPPED"}
        assert supervisor.apply(stop) == {"status": "STOPPED"}
        receipt = json.loads((tmp_path / "last-terminal.json").read_text())
        assert receipt["process_run_id"] == live["process_run_id"]
        assert receipt["deployment_generation"] == live["deployment_generation"]
        assert receipt["terminal_reason"] == "supervisor SIGTERM"
        assert supervisor.store.read()["operations"]["stop"]["request"] == stop
    finally:
        (tmp_path / "fixture-release").write_text("release")
        if supervisor.child is not None and supervisor.child.poll() is None:
            supervisor.child.terminate()
            supervisor.child.wait(timeout=10)


def test_real_held_stop_survives_lost_response_and_supervisor_death(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    fixture = Path(__file__).parent / "fixtures" / "supervisor_bridge_worker.py"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    entry = (
        "import sys; from pathlib import Path; "
        "from auto_coder.worker_supervisor import SupervisorConfig, WorkerSupervisor; "
        f"config=SupervisorConfig('beta-worker','beta','owner/repo',Path({str(tmp_path)!r}),"
        f"Path({str(workspace)!r}),Path(sys.executable),"
        f"child_command=(sys.executable,{str(fixture)!r}),start_on_boot=True); "
        "WorkerSupervisor(config).run()"
    )
    endpoint = tmp_path / "supervisor" / "control.sock"
    first = subprocess.Popen([sys.executable, "-c", entry])
    second: subprocess.Popen[bytes] | None = None
    worker_pid: int | None = None
    worker_token: str | None = None
    try:
        for _ in range(500):
            status = request(endpoint, {"operation_id": "inspect-live", "operation": "INSPECT"})
            worker = status.get("worker")
            if isinstance(worker, dict) and worker.get("process_run_id"):
                break
            time.sleep(0.02)
        else:
            raise AssertionError("production bridge did not expose its live process-run ID")
        worker_pid = worker["pid"]
        worker_token = worker["start_token"]
        stop = {
            "operation_id": "held-original",
            "operation": "REQUEST_GRACEFUL_STOP",
            "expected_process_run_id": worker["process_run_id"],
            "expected_generation": worker["deployment_generation"],
        }
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(endpoint))
            client.sendall(json.dumps(stop).encode() + b"\n")
            # Close without observing the result, as with a dropped transport.

        for _ in range(300):
            if (tmp_path / "fixture-draining").exists():
                break
            time.sleep(0.02)
        else:
            raise AssertionError("real child did not enter held drain")

        for _ in range(300):
            accepted = json.loads((tmp_path / "supervisor" / "state.json").read_text())["operations"]["held-original"]
            if accepted["result"]["status"] == "DRAINING":
                break
            time.sleep(0.02)
        else:
            raise AssertionError("lost-response stop acceptance did not persist DRAINING")
        assert accepted["request"] == stop
        assert accepted["result"]["status"] == "DRAINING"
        first.kill()
        first.wait(timeout=5)

        second = subprocess.Popen([sys.executable, "-c", entry])
        replay = request(endpoint, stop)
        assert replay["status"] == "DRAINING"
        assert request(endpoint, {**stop, "operation": "RESTART_WORKER"}) == {"status": "CONFLICT"}
        assert request(endpoint, {**stop, "expected_generation": "changed"}) == {"status": "CONFLICT"}
        assert request(endpoint, {"operation_id": "another-start", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}
        assert not (tmp_path / "last-terminal.json").exists()

        (tmp_path / "fixture-release").write_text("release")
        for _ in range(500):
            if request(endpoint, stop) == {"status": "STOPPED"}:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("reconstructed stop did not reconcile terminal receipt and exit")
        saved = json.loads((tmp_path / "supervisor" / "state.json").read_text())
        assert saved["operations"]["held-original"]["request"] == stop
        assert saved["operations"]["held-original"]["result"] == {"status": "STOPPED"}
        assert saved["last_worker"]["pid"] == worker_pid
        assert saved["worker"] is None
    finally:
        (tmp_path / "fixture-release").write_text("release")
        for process in (first, second):
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
        if worker_pid is not None and worker_token is not None:
            try:
                if WorkerSupervisor._start_token(worker_pid) == worker_token:
                    os.kill(worker_pid, signal.SIGTERM)
            except (OSError, ValueError):
                pass


def test_start_receipt_recovers_persisted_child_after_supervisor_death(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    fixture = Path(__file__).parent / "fixtures" / "supervisor_bridge_worker.py"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    setup = (
        "import os,sys; from pathlib import Path; "
        "from auto_coder.worker_supervisor import SupervisorConfig, WorkerSupervisor; "
        f"config=SupervisorConfig('beta-worker','beta','owner/repo',Path({str(tmp_path)!r}),"
        f"Path({str(workspace)!r}),Path(sys.executable),child_command=(sys.executable,{str(fixture)!r})); "
    )
    crash = setup + "s=WorkerSupervisor(config); s._finish=lambda *args: os._exit(91); s.run()"
    normal = setup + "WorkerSupervisor(config).run()"
    endpoint = tmp_path / "supervisor" / "control.sock"
    first = subprocess.Popen([sys.executable, "-c", crash])
    second = None
    pid = None
    try:
        request(endpoint, {"operation_id": "inspect", "operation": "INSPECT"})
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(endpoint))
            client.sendall(b'{"operation_id":"lost-start","operation":"START"}\n')
            assert client.recv(1) == b""
        assert first.wait(timeout=10) == 91
        state = json.loads((tmp_path / "supervisor" / "state.json").read_text())
        pid = state["worker"]["pid"]
        token = state["worker"]["start_token"]
        generation = state["worker"]["deployment_generation"]
        assert state["operations"]["lost-start"]["result"]["status"] == "IN_PROGRESS"
        second = subprocess.Popen([sys.executable, "-c", normal])
        assert request(endpoint, {"operation_id": "other-start", "operation": "START"})["status"] == "NEEDS_ATTENTION"
        for _ in range(500):
            recovered = request(endpoint, {"operation_id": "lost-start", "operation": "START"})
            if recovered["status"] == "RUNNING":
                break
            time.sleep(0.02)
        else:
            raise AssertionError("original live child was not reconciled")
        assert recovered["worker"]["pid"] == pid
        assert recovered["worker"]["start_token"] == token
        assert recovered["worker"]["deployment_generation"] == generation
        assert recovered["worker"]["process_run_id"]
        assert request(endpoint, {"operation_id": "lost-start", "operation": "START", "runtime_id": "another"})["status"] == "CONFLICT"
        assert request(endpoint, {"operation_id": "other-start", "operation": "START"})["status"] == "CONFLICT"
    finally:
        (tmp_path / "fixture-release").write_text("release")
        if second is not None and second.poll() is None:
            second.terminate()
            second.wait(timeout=10)
        if first.poll() is None:
            first.kill()
            first.wait(timeout=5)
        if pid is not None:
            try:
                if WorkerSupervisor._start_token(pid) == token:
                    os.kill(pid, signal.SIGTERM)
            except (OSError, ValueError):
                pass


@pytest.mark.parametrize("damage", ("stale_token", "foreign_run", "foreign_operation", "runtime_manifest", "missing_socket", "foreign_socket", "dead_child"))
@pytest.mark.parametrize("restart_draining", (False, True))
def test_incomplete_start_recovery_refuses_unmatched_evidence(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None, damage: str, restart_draining: bool) -> None:
    fixture = Path(__file__).parent / "fixtures" / "supervisor_bridge_worker.py"
    supervisor = WorkerSupervisor(config(tmp_path, (sys.executable, str(fixture))))
    with patch.object(supervisor, "_finish", side_effect=OSError("interrupted receipt write")):
        with pytest.raises(OSError, match="interrupted"):
            supervisor.apply({"operation_id": "original-start", "operation": "START"})
    child = supervisor.child
    assert child is not None
    foreign_socket = None
    try:
        for _ in range(300):
            worker = supervisor.inspect()["worker"]
            if worker.get("process_run_id"):
                break
            time.sleep(0.02)
        assert worker.get("process_run_id")
        state = supervisor.store.read()
        if restart_draining:
            state["operations"]["original-start"]["request"]["operation"] = "RESTART_WORKER"
            state["operations"]["original-start"]["result"] = {"status": "DRAINING"}
        if damage == "stale_token":
            state["worker"]["start_token"] = "0"
        elif damage == "foreign_run":
            state["worker"]["process_run_id"] = "foreign-run"
        elif damage == "foreign_operation":
            state["worker"]["launch_operation_id"] = "different-operation"
        elif damage == "runtime_manifest":
            state["worker"]["ready"] = {"content_identity": "different"}
        elif damage == "missing_socket":
            supervisor.worker_socket.unlink()
        elif damage == "foreign_socket":
            supervisor.worker_socket.unlink()
            foreign_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            foreign_socket.bind(str(supervisor.worker_socket))
            foreign_socket.listen(1)
        else:
            (tmp_path / "fixture-release").write_text("release")
            child.terminate()
            child.wait(timeout=10)
        supervisor.store.write(state)
        recovered = WorkerSupervisor(supervisor.config)
        result = recovered.read_operation("original-start")
        assert result["status"] in {"IN_PROGRESS", "DRAINING", "UNKNOWN", "NEEDS_ATTENTION"}
        assert recovered.apply({"operation_id": "another-start", "operation": "START"})["status"] == "NEEDS_ATTENTION"
        assert recovered.child is None
        assert recovered.store.read()["worker"]["pid"] == child.pid
    finally:
        if foreign_socket is not None:
            foreign_socket.close()
        (tmp_path / "fixture-release").write_text("release")
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=10)


def test_restart_receipt_recovers_successor_after_supervisor_death(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    fixture = Path(__file__).parent / "fixtures" / "supervisor_bridge_worker.py"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    setup = (
        "import os,sys; from pathlib import Path; "
        "from auto_coder.worker_supervisor import SupervisorConfig, WorkerSupervisor; "
        f"config=SupervisorConfig('beta-worker','beta','owner/repo',Path({str(tmp_path)!r}),"
        f"Path({str(workspace)!r}),Path(sys.executable),child_command=(sys.executable,{str(fixture)!r})); "
    )
    crash = setup + "s=WorkerSupervisor(config); original=s._finish; s._finish=lambda op,state,result: os._exit(91) if op=='restart-lost' and result.get('status')=='RUNNING' else original(op,state,result); s.run()"
    normal = setup + "WorkerSupervisor(config).run()"
    endpoint = tmp_path / "supervisor" / "control.sock"
    first = subprocess.Popen([sys.executable, "-c", crash])
    second = None
    identities: list[tuple[int, str]] = []
    try:
        request(endpoint, {"operation_id": "start", "operation": "START"})
        for _ in range(500):
            old = request(endpoint, {"operation_id": "inspect", "operation": "INSPECT"}).get("worker")
            if isinstance(old, dict) and old.get("process_run_id"):
                break
            time.sleep(0.02)
        else:
            raise AssertionError("original worker did not become observable")
        identities.append((old["pid"], old["start_token"]))
        restart = {"operation_id": "restart-lost", "operation": "RESTART_WORKER", "expected_generation": old["deployment_generation"], "expected_process_run_id": old["process_run_id"]}
        assert request(endpoint, restart)["status"] == "DRAINING"
        (tmp_path / "fixture-release").write_text("release")
        for _ in range(500):
            try:
                request(endpoint, restart)
            except (json.JSONDecodeError, ConnectionResetError):
                break
            time.sleep(0.02)
        assert first.wait(timeout=10) == 91
        state = json.loads((tmp_path / "supervisor" / "state.json").read_text())
        successor = state["worker"]
        identities.append((successor["pid"], successor["start_token"]))
        assert state["operations"]["restart-lost"]["result"]["status"] == "DRAINING"
        assert state["last_worker"]["pid"] == old["pid"]
        assert successor["pid"] != old["pid"]
        assert successor["launch_operation_id"] == "restart-lost"
        assert WorkerSupervisor._start_token(successor["pid"]) == successor["start_token"]
        second = subprocess.Popen([sys.executable, "-c", normal])
        assert request(endpoint, {"operation_id": "other-start", "operation": "START"})["status"] == "NEEDS_ATTENTION"
        for _ in range(500):
            recovered = request(endpoint, restart)
            if recovered["status"] == "RUNNING":
                break
            time.sleep(0.02)
        else:
            raise AssertionError(f"successor receipt remained {recovered['status']}")
        assert recovered["worker"]["pid"] == successor["pid"]
        assert recovered["worker"]["start_token"] == successor["start_token"]
        assert recovered["worker"]["deployment_generation"] == successor["deployment_generation"]
        assert recovered["worker"]["process_run_id"]
        assert request(endpoint, {**restart, "expected_generation": "changed"}) == {"status": "CONFLICT"}
        assert request(endpoint, {"operation_id": "other-start", "operation": "START"})["status"] == "CONFLICT"
    finally:
        (tmp_path / "fixture-release").write_text("release")
        for pid, token in identities:
            try:
                if WorkerSupervisor._start_token(pid) == token:
                    os.kill(pid, signal.SIGTERM)
            except (OSError, ValueError):
                pass
        for process in (first, second):
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def _stopped_failed_release_state(supervisor, tmp_path):
    """Controlled durable READY/terminal inputs for boundary unit tests only."""
    old_ready = {
        "content_identity": "c" * 64,
        "source_sha": "a" * 40,
        "distribution_version": "1.0",
        "lock_sha256": "b" * 64,
        "environment_path": str(tmp_path),
    }
    binding = {**old_ready, "runtime_id": "priorRuntime", "process_run_id": "prior-run", "deployment_generation": "prior-generation"}
    prior = {"runtime_id": "priorRuntime", "ready": old_ready, "ready_path": "/versions/prior/READY.json", "process_run_id": "prior-run", "deployment_generation": "prior-generation", "last_verified_binding": binding}
    failed = {
        "pid": 99999999,
        "start_token": "missing-process",
        "stop_requested": True,
        "runtime_id": "failedRuntime",
        "process_run_id": "failed-run",
        "deployment_generation": "failed-generation",
        "startup_failure": {"failure_id": "f" * 32, "reason": "startup_reconciliation_abandoned"},
        "recovery_parent": prior,
    }
    state = supervisor.store.read()
    state.update(worker=None, last_worker=failed, stopped=True, stop_verified=True, selected_runtime_id="failedRuntime")
    supervisor.store.write(state)
    terminal = {"schema_version": 1, "repository": supervisor.config.repository, "channel": "release", "deployment_generation": "failed-generation", "process_run_id": "failed-run", "lifecycle_state": "stopped", "is_graceful_ready": True, "unsettled_count": 0}
    (tmp_path / "last-terminal.json").write_text(json.dumps(terminal))
    runtime = {"runtime_id": "priorRuntime", "ready": old_ready, "interpreter_path": sys.executable, "ready_path": prior["ready_path"]}
    return state, runtime


def test_signed_recovery_retains_original_prior_after_failed_graceful_exit(tmp_path):
    """Real signed transport and OS launch, controlled READY/terminal producers."""
    from tests.test_worker_supervisor_bridge import _bridge

    supervisor = WorkerSupervisor(replace(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)")), channel="release", instance_id="release-worker"))
    original, runtime = _stopped_failed_release_state(supervisor, tmp_path)
    # Reconstruct both state owner and signed transport before recovery.
    supervisor = WorkerSupervisor(supervisor.config)
    listener, client = _bridge(supervisor, b"r" * 48)
    try:
        with patch.object(supervisor, "_resolve_runtime", return_value=runtime), patch.object(supervisor, "_verify_runtime", return_value=runtime):
            assert client.inspect_supervisor().data["status"] == "STOPPED"
            response = client.dispatch_worker_operation("original-recovery", "RECOVER_PREVIOUS", process_run_id="failed-run", deployment_generation="failed-generation", selected_runtime_id="failedRuntime", runtime_id="priorRuntime")
            assert response.result_code == "RUNNING", response
            launched = supervisor.store.read()["worker"]
            assert launched["runtime_id"] == "priorRuntime" and launched["ready"] == runtime["ready"]
            assert supervisor._is_alive(launched)
            assert supervisor.store.read()["failed_worker"] == original["last_worker"]
            assert supervisor.store.read()["prior_recovery_generation"] == "failed-generation"
            retained = client.read_worker_operation("original-recovery")
            assert retained.result_code == "RUNNING" and retained.data["worker"]["deployment_generation"] == launched["deployment_generation"]
            rejected = client.dispatch_worker_operation("duplicate-recovery", "RECOVER_PREVIOUS", process_run_id="failed-run", deployment_generation="failed-generation", selected_runtime_id="failedRuntime", runtime_id="priorRuntime")
            assert rejected.result_code == "CONFLICT"
            assert supervisor.store.read()["worker"]["pid"] == launched["pid"]
    finally:
        listener.close()
        if supervisor.child is not None:
            supervisor.child.terminate()
            supervisor.child.wait(timeout=5)


@pytest.mark.parametrize("damage", ["alive", "missing-failure", "changed-failure", "missing-parent", "parent-source", "parent-run", "terminal-run", "unconfirmed-stop", "selected-runtime"])
def test_stopped_failed_recovery_refuses_missing_or_mismatched_original_proof(tmp_path, damage):
    supervisor = WorkerSupervisor(replace(config(tmp_path), channel="release"))
    state, runtime = _stopped_failed_release_state(supervisor, tmp_path)
    failed = state["last_worker"]
    if damage == "alive":
        failed.update(pid=os.getpid(), start_token=supervisor._start_token(os.getpid()))
    elif damage == "missing-failure":
        failed.pop("startup_failure")
    elif damage == "changed-failure":
        failed["startup_failure_conflict"] = True
    elif damage == "missing-parent":
        failed.pop("recovery_parent")
    elif damage == "parent-source":
        failed["recovery_parent"]["last_verified_binding"]["source_sha"] = "9" * 40
    elif damage == "parent-run":
        failed["recovery_parent"]["last_verified_binding"]["process_run_id"] = "foreign"
    elif damage == "terminal-run":
        terminal = json.loads((tmp_path / "last-terminal.json").read_text())
        terminal["process_run_id"] = "foreign"
        (tmp_path / "last-terminal.json").write_text(json.dumps(terminal))
    elif damage == "unconfirmed-stop":
        state["stop_verified"] = False
    elif damage == "selected-runtime":
        state["selected_runtime_id"] = "foreign"
    with patch.object(supervisor, "_start") as launch:
        assert supervisor._recover_previous(state, runtime, "original-recovery")["status"] == "CONFLICT"
        launch.assert_not_called()
    assert "prior_recovery_generation" not in state


def test_candidate_launch_captures_prior_proof_without_nested_worker_history(tmp_path):
    supervisor = WorkerSupervisor(replace(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)")), channel="release"))
    state, prior_runtime = _stopped_failed_release_state(supervisor, tmp_path)
    prior = state["last_worker"]["recovery_parent"]
    prior["recovery_parent"] = {"irrelevant": "older-history"}
    state.update(last_worker=prior, selected_runtime_id="priorRuntime")
    supervisor.store.write(state)
    candidate = {**prior_runtime, "runtime_id": "candidateRuntime"}
    try:
        with patch.object(supervisor, "_resolve_runtime", return_value=candidate), patch.object(supervisor, "_verify_runtime", return_value=candidate):
            launched = supervisor.apply({"operation_id": "candidate-start", "operation": "START", "runtime_id": "candidateRuntime"})
            assert launched["status"] == "RUNNING"
            captured = supervisor.store.read()["worker"]["recovery_parent"]
            assert captured["runtime_id"] == "priorRuntime"
            assert captured["last_verified_binding"] == prior["last_verified_binding"]
            assert "recovery_parent" not in captured
    finally:
        if supervisor.child is not None:
            supervisor.child.terminate()
            supervisor.child.wait(timeout=5)


@pytest.mark.parametrize("original_token,current_token", [("pid1-original", "pid1-original"), ("pid1-original", None), ("pid1-original", ""), (None, "pid1-new"), ("", "pid1-new"), pytest.param("pid1-original", "pid1-restarted", id="invalid-prior-ready")])
@pytest.mark.parametrize("persistence_available", [True, False])
def test_reboot_recovery_requires_positive_new_pid1_lifetime_even_when_candidate_exited(tmp_path: Path, original_token, current_token, persistence_available) -> None:
    settings = replace(config(tmp_path), instance_id="release-worker", channel="release")
    first = WorkerSupervisor(settings)
    prior = {"runtime_id": "preparedOld", "interpreter_path": sys.executable, "ready": {"installed_runtime_id": "preparedOld"}}
    state = first.store.read()
    state.update(worker={"pid": 12345, "start_token": "failed-token", "runtime_id": "preparedNew", "deployment_generation": "failed-generation", "process_run_id": "candidate-run"}, last_worker={"runtime_id": "preparedOld", "ready": prior["ready"]}, selected_runtime_id="preparedNew")
    first.store.write(state)
    request = {"operation_id": "restore-prior", "operation": "RECOVER_PREVIOUS_REBOOT", "runtime_id": "preparedOld", "expected_runtime_id": "preparedNew", "expected_generation": "failed-generation", "expected_process_run_id": "candidate-run"}
    with (
        patch.object(first, "_resolve_runtime", return_value=prior),
        patch.object(first, "_verify_runtime", return_value=prior),
        patch.object(first, "_is_alive", return_value=True),
        patch.object(first, "_reconcile_worker"),
        patch.object(
            first,
            "_reboot_candidate_evidence",
            return_value={"pid": 12345, "start_token": "failed-token", "process_run_id": "candidate-run", "deployment_generation": "failed-generation", "runtime_id": "preparedNew", "socket_device": 1, "socket_inode": 2, "socket_ctime_ns": 3, "startup_reconciled": False, "daemon_serving": False},
        ),
        patch.object(first, "_pid1_lifetime_token", return_value="pid1-original"),
        patch.object(WorkerSupervisor, "_is_pid1", return_value=True),
    ):
        assert first.apply(request)["status"] == "RESTARTING"
        with patch("auto_coder.worker_supervisor.os._exit") as exit_pid1:
            first._exit_for_reboot_if_eligible()
            exit_pid1.assert_called_once_with(81)
    requested = first.store.read()
    requested["reboot_recovery"]["origin_pid1_start_token"] = original_token
    first.store.write(requested)
    reconstructed = WorkerSupervisor(settings)
    assert reconstructed.incarnation != first.incarnation
    with (
        patch.object(reconstructed, "_is_alive", return_value=False),
        patch.object(reconstructed, "_verify_runtime", return_value=None if current_token == "pid1-restarted" else prior),
        patch.object(reconstructed, "_pid1_lifetime_token", return_value=current_token),
        patch.object(WorkerSupervisor, "_is_pid1", return_value=True),
        patch("auto_coder.worker_supervisor.subprocess.Popen") as launch,
    ):
        if persistence_available:
            reconstructed._resume_reboot_recovery()
        else:
            with patch.object(reconstructed.store, "write", side_effect=OSError("unavailable")):
                reconstructed._resume_reboot_recovery()
        launch.assert_not_called()
    refused = reconstructed.store.read()
    if persistence_available:
        assert refused["operations"]["restore-prior"]["result"] == {"status": "NEEDS_ATTENTION", "reason": "reboot_recovery_revalidation_failed"}
    else:
        assert refused == requested
    assert refused["reboot_recovery"] == requested["reboot_recovery"]
    assert refused["worker"] == requested["worker"]
    assert refused.get("prior_recovery_generation") is None and refused.get("launch_intent") is None


@pytest.mark.parametrize("token", [None, ""])
def test_reboot_request_without_pid1_lifetime_never_schedules_exit(tmp_path: Path, token) -> None:
    supervisor = WorkerSupervisor(replace(config(tmp_path), instance_id="release-worker", channel="release"))
    prior = {"runtime_id": "preparedOld", "ready": {"installed_runtime_id": "preparedOld"}}
    state = supervisor.store.read()
    state.update(worker={"runtime_id": "preparedNew", "deployment_generation": "failed-generation"}, last_worker={"runtime_id": "preparedOld", "ready": prior["ready"]}, selected_runtime_id="preparedNew")
    supervisor.store.write(state)
    with patch.object(supervisor, "_pid1_lifetime_token", return_value=token), patch.object(supervisor, "_is_alive", return_value=True), patch.object(supervisor, "_verify_runtime", return_value=prior), patch.object(WorkerSupervisor, "_is_pid1", return_value=True):
        assert supervisor._request_reboot_recovery(state, prior, "restore-prior")["status"] == "CONFLICT"
    assert supervisor.store.read() == state and "reboot_recovery" not in state
    assert supervisor._reboot_recovery_requested_at is None


@pytest.mark.parametrize("failure", [OSError("unreadable"), ValueError("invalid")])
def test_pid1_lifetime_probe_fails_closed(tmp_path: Path, failure) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    with patch.object(WorkerSupervisor, "_is_pid1", return_value=True), patch.object(supervisor, "_start_token", side_effect=failure):
        assert supervisor._pid1_lifetime_token() is None
    with patch.object(WorkerSupervisor, "_is_pid1", return_value=False), patch.object(supervisor, "_start_token") as probe:
        assert supervisor._pid1_lifetime_token() is None
        probe.assert_not_called()


@pytest.mark.parametrize("damage", [None, "ready", "partial", "unavailable", "run", "generation", "artifact", "prior-alive", "terminal-missing", "draining"])
def test_reboot_requires_affirmative_local_unready_and_prior_terminal(tmp_path: Path, damage) -> None:
    supervisor = WorkerSupervisor(replace(config(tmp_path), channel="release"))
    ready = {"source_sha": "a" * 40, "distribution_version": "1.0", "installed_provenance": {"source_revision": "a" * 40, "distribution_version": "1.0"}}
    failed = {"pid": 12345, "start_token": "token", "process_run_id": "candidate-run", "deployment_generation": "candidate-generation", "runtime_id": "preparedNew", "ready": ready}
    previous = {"runtime_id": "preparedOld"}
    state = {"worker": failed, "last_worker": previous, "selected_runtime_id": "preparedNew"}
    observed = {
        "process_run_id": "candidate-run",
        "deployment_generation": "candidate-generation",
        "lifecycle": {"state": "running", "startup_reconciled": False, "daemon_serving": False},
        "artifact": {"source_revision": {"available": True, "value": ready["source_sha"], "origin": "build_embedded"}, "distribution_version": {"available": True, "value": ready["distribution_version"], "origin": "installed_distribution_metadata"}},
    }
    if damage == "ready":
        observed["lifecycle"].update(startup_reconciled=True, daemon_serving=True)
    elif damage == "partial":
        observed["lifecycle"].pop("startup_reconciled")
    elif damage == "run":
        observed["process_run_id"] = "other-run"
    elif damage == "generation":
        observed["deployment_generation"] = "other-generation"
    elif damage == "artifact":
        observed["artifact"]["source_revision"]["value"] = "b" * 40
    elif damage == "draining":
        observed["lifecycle"]["state"] = "draining"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as endpoint:
        endpoint.bind(str(supervisor.worker_socket))
    with (
        patch.object(supervisor, "_is_alive", side_effect=lambda worker: worker is failed or damage == "prior-alive"),
        patch.object(supervisor, "_receipt", return_value=damage != "terminal-missing"),
        patch.object(supervisor, "_observation", return_value=None if damage == "unavailable" else observed),
    ):
        evidence = supervisor._reboot_candidate_evidence(state)
    assert (evidence is not None) is (damage is None)
    if evidence:
        assert all(evidence[key] == failed[key] for key in ("pid", "start_token", "process_run_id", "deployment_generation", "runtime_id"))
        details = supervisor.worker_socket.lstat()
        assert (evidence["socket_device"], evidence["socket_inode"], evidence["socket_ctime_ns"]) == (details.st_dev, details.st_ino, details.st_ctime_ns)


@pytest.mark.parametrize("damage", ["ready-or-unavailable", "changed-lifetime", "storage-unavailable"])
def test_reboot_exit_rechecks_candidate_and_never_crashes_on_missing_proof(tmp_path: Path, damage) -> None:
    supervisor = WorkerSupervisor(replace(config(tmp_path), channel="release"))
    evidence = {"pid": 12345, "start_token": "token", "process_run_id": "candidate-run", "deployment_generation": "candidate-generation", "runtime_id": "preparedNew"}
    request = {"operation": "RECOVER_PREVIOUS_REBOOT"}
    record = {"request": request, "digest": supervisor._digest(request), "runtime": {"runtime_id": "preparedOld"}, "result": {"status": "RESTARTING"}}
    state = supervisor.store.read()
    state.update(reboot_recovery={"operation_id": "original", "phase": "REQUESTED", "origin_incarnation": supervisor.incarnation, "origin_pid1_start_token": "pid1-original", "failed_generation": "candidate-generation", "eligibility": evidence})
    state["operations"]["original"] = record
    supervisor.store.write(state)
    supervisor._reboot_recovery_requested_at = 1
    fresh = None if damage == "ready-or-unavailable" else {**evidence, "start_token": "changed"} if damage == "changed-lifetime" else evidence
    with (
        patch.object(WorkerSupervisor, "_is_pid1", return_value=True),
        patch.object(supervisor, "_pid1_lifetime_token", return_value="pid1-original"),
        patch.object(supervisor, "_verify_runtime", return_value=record["runtime"]),
        patch.object(supervisor, "_reboot_candidate_evidence", return_value=fresh),
        patch("auto_coder.worker_supervisor.os._exit") as exit_pid1,
    ):
        if damage == "storage-unavailable":
            with patch.object(supervisor.store, "write", side_effect=OSError("unavailable")):
                supervisor._exit_for_reboot_if_eligible()
        else:
            supervisor._exit_for_reboot_if_eligible()
        exit_pid1.assert_not_called()
    assert supervisor._reboot_recovery_requested_at is None
    retained = supervisor.store.read()
    if damage != "storage-unavailable":
        assert retained["reboot_recovery"]["phase"] == "BLOCKED"
        assert retained["operations"]["original"]["result"]["status"] == "NEEDS_ATTENTION"
    else:
        assert retained == state


@pytest.mark.parametrize("kind", ["stale", "absent", "live", "file", "symlink", "wrong-inode", "wrong-ctime", "missing-proof", "probe-unavailable", "unlink-unavailable", "replaced-after-probe"])
def test_reboot_socket_reclamation_never_removes_live_or_unrelated_endpoint(tmp_path: Path, kind) -> None:
    import errno

    supervisor = WorkerSupervisor(replace(config(tmp_path), channel="release"))
    path = supervisor.worker_socket
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        if kind == "file":
            path.write_text("unrelated", encoding="utf-8")
        elif kind == "symlink":
            target = tmp_path / "target"
            target.write_text("unrelated", encoding="utf-8")
            path.symlink_to(target)
        elif kind != "absent":
            listener.bind(str(path))
            if kind == "live":
                listener.listen()
            else:
                listener.close()
        details = path.lstat() if kind != "absent" else None
        evidence = {"socket_device": details.st_dev if details else 1, "socket_inode": details.st_ino if details else 2, "socket_ctime_ns": details.st_ctime_ns if details else 3}
        if kind == "wrong-inode":
            evidence["socket_inode"] += 1
        elif kind == "wrong-ctime":
            evidence["socket_ctime_ns"] -= 1
        elif kind == "missing-proof":
            evidence.pop("socket_inode")
        if kind == "probe-unavailable":
            with patch("auto_coder.worker_supervisor.socket.socket.connect", side_effect=PermissionError(errno.EACCES, "unavailable")):
                result = supervisor._remove_original_reboot_socket(evidence)
        elif kind == "unlink-unavailable":
            with patch.object(Path, "unlink", side_effect=PermissionError(errno.EACCES, "unavailable")):
                result = supervisor._remove_original_reboot_socket(evidence)
        elif kind == "replaced-after-probe":
            connect = socket.socket.connect

            def replaced(probe, destination):
                try:
                    return connect(probe, destination)
                finally:
                    path.unlink()
                    replacement.bind(str(path))
                    replacement.listen()

            with patch("auto_coder.worker_supervisor.socket.socket.connect", replaced):
                result = supervisor._remove_original_reboot_socket(evidence)
        else:
            result = supervisor._remove_original_reboot_socket(evidence)
        assert result is (kind in {"stale", "absent"})
        if result:
            assert not path.exists()
        else:
            assert path.is_symlink() or path.exists()
            if kind != "replaced-after-probe":
                retained = path.lstat()
                assert (retained.st_dev, retained.st_ino) == (details.st_dev, details.st_ino)
            if kind == "file":
                assert path.read_text() == "unrelated"
            if kind == "symlink":
                assert target.read_text() == "unrelated"
    finally:
        listener.close()
        replacement.close()


@pytest.mark.parametrize("primitive", ["pidfd_open", "pidfd_send_signal", "after_start"])
def test_native_supervisor_missing_pidfd(tmp_path, primitive, _use_real_commands, _use_real_sleep):
    entry = """
import os, signal, sys
from auto_coder.worker_supervisor import SupervisorConfig, WorkerSupervisor
from dataclasses import replace
if sys.argv[1] == "after_start":
    signal.signal(signal.SIGUSR1, lambda *_: delattr(os, "pidfd_open"))
else:
    delattr(os if sys.argv[1] == "pidfd_open" else signal, sys.argv[1])
WorkerSupervisor(replace(SupervisorConfig.environment(), child_command=(sys.executable, "-c", "import time; time.sleep(60)"))).run()
"""
    environment = {
        "HOME": str(tmp_path),
        "PATH": os.defpath,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "AUTO_CODER_SUPERVISOR_INSTANCE_ID": "beta-worker",
        "AUTO_CODER_CHANNEL": "beta",
        "AUTO_CODER_REPOSITORY": "owner/repo",
        "AUTO_CODER_RUNTIME_ROOT": "/proc/self/cwd",
        "AUTO_CODER_WORKSPACE_ROOT": str(tmp_path),
        "AUTO_CODER_SUPERVISOR_AUTO_START": "0",
    }
    with subprocess.Popen([sys.executable, "-c", entry, primitive], cwd=tmp_path, env=environment) as process:
        try:
            endpoint = Path(f"/proc/{process.pid}/cwd/supervisor/control.sock")
            result = request(endpoint, {"operation_id": "start", "operation": "START"})
            if primitive == "after_start":
                from auto_coder.worker_supervisor_store import exclusive_runtime_owner

                pid = result["worker"]["pid"]
                try:
                    process.send_signal(signal.SIGUSR1)
                    request(endpoint, {"operation_id": "sync", "operation": "INSPECT"})
                    process.terminate()
                    journal = tmp_path / "supervisor/state.json"
                    for _ in range(100):
                        state = json.loads(journal.read_text())
                        stops = [v["result"] for k, v in state["operations"].items() if k.startswith("container-shutdown-")]
                        if stops and stops[0]["status"] == "UNKNOWN":
                            break
                        time.sleep(0.02)
                    assert len(stops) == 1 and "pidfd" in stops[0]["reason"]
                    assert not state["worker"].get("stop_requested")
                    assert _child_pids(process.pid) == [pid]
                    assert request(endpoint, {"operation_id": "inspect", "operation": "INSPECT"})["alive"]
                    with pytest.raises(RuntimeError, match="already owned"), exclusive_runtime_owner(journal.parent):
                        pytest.fail("runtime owner released")
                finally:
                    if pid in _child_pids(process.pid):
                        os.kill(pid, signal.SIGTERM)
                return
            assert result["status"] == "UNAVAILABLE"
            assert primitive in result["reason"]
            assert _child_pids(process.pid) == []
            state = json.loads((tmp_path / "supervisor/state.json").read_text())
            assert state["worker"] is None and "launch_intent" not in state
        finally:
            process.terminate()
            assert process.wait(timeout=10) == 0


@pytest.mark.parametrize("failure", ["missing", "denied", "uncertain"])
def test_stop_failure_retains_lifetime(tmp_path, monkeypatch, failure):
    supervisor = WorkerSupervisor(config(tmp_path, (sys.executable, "-c", "import time; time.sleep(60)")))
    worker = supervisor.apply({"operation_id": "start", "operation": "START"})["worker"]
    child = supervisor.child
    assert child is not None
    calls = []

    def uncertain_send(fd, sig):
        calls.append(sig)
        raise OSError("effect unknown")

    def denied_open(pid):
        raise PermissionError(pid)

    try:
        if failure == "missing":
            monkeypatch.delattr(os, "pidfd_open")
        elif failure == "denied":
            monkeypatch.setattr(os, "pidfd_open", denied_open)
        monkeypatch.setattr(signal, "pidfd_send_signal", uncertain_send)
        stop = {"operation": "REQUEST_GRACEFUL_STOP", "operation_id": "stop", "expected_generation": worker["deployment_generation"]}
        result = supervisor.apply(stop)
        assert result["status"] == "UNKNOWN" and "pidfd" in result["reason"]
        assert supervisor.apply(stop) == result
        state = supervisor.store.read()
        assert state["worker"]["pid"] == child.pid and child.poll() is None
        assert not state["worker"].get("stop_requested")
        assert bool(state["worker"].get("stop_signal_pending")) == (failure == "uncertain")
        assert supervisor.apply({"operation": "START", "operation_id": "next"})["status"] == "NEEDS_ATTENTION"
        assert calls == ([signal.SIGTERM] if failure == "uncertain" else [])
    finally:
        child.terminate()
        child.wait(timeout=5)
