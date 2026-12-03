"""Synthetic offline recovery acceptance through the supported local CLI."""

import copy
import hashlib
import json
import os
import platform
import signal
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from auto_coder.legacy_release_recovery import RecoveryRefused, prepare
from auto_coder.worker_supervisor import WorkerSupervisor
from tests.test_worker_supervisor import config, request

pytestmark = pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")

GENERATION = "a" * 32
STOP = "container-shutdown-" + "b" * 32


@pytest.fixture
def legacy(tmp_path):
    settings = replace(config(tmp_path), instance_id="Release", channel="release", repository="outliner-online/auto-coder")
    subprocess.run(["git", "init", "-q", str(settings.workspace_root)], check=True)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    token = WorkerSupervisor._start_token(child.pid)
    child.terminate()
    child.wait(timeout=5)
    worker = {"pid": child.pid, "start_token": token, "process_run_id": None, "deployment_generation": GENERATION, "runtime_id": "bootstrap", "ready": None, "ready_path": None, "started_at": 123.0, "launch_operation_id": "bootstrap-initial-start"}
    state = {
        "schema_version": 1,
        "worker": worker,
        "stopped": False,
        "stop_verified": False,
        "selected_runtime_id": "bootstrap",
        "launch_intent": None,
        "operations": {
            "bootstrap-initial-start": {"request": {"operation_id": "bootstrap-initial-start", "operation": "START"}, "runtime": {"runtime_id": "bootstrap", "interpreter_path": sys.executable, "ready": None}, "result": {"status": "RUNNING", "worker": copy.deepcopy(worker)}},
            STOP: {"request": {"operation_id": STOP, "operation": "REQUEST_GRACEFUL_STOP"}, "runtime": None, "result": {"status": "UNKNOWN", "worker": copy.deepcopy(worker)}},
        },
    }
    supervisor = WorkerSupervisor(settings)
    supervisor.store.write(state)
    return supervisor, state


def arguments(supervisor, state):
    return dict(operation_id="authorized-preparation", expected_instance="Release", expected_sha256=hashlib.sha256(supervisor.store.path.read_bytes()).hexdigest(), pid=state["worker"]["pid"], start_token=state["worker"].get("start_token", "1"), generation=GENERATION)


def cli(supervisor, state):
    args = arguments(supervisor, state)
    environment = dict(os.environ, AUTO_CODER_SUPERVISOR_INSTANCE_ID="Release", AUTO_CODER_CHANNEL="release", AUTO_CODER_REPOSITORY="outliner-online/auto-coder", AUTO_CODER_RUNTIME_ROOT=str(supervisor.config.runtime_root), AUTO_CODER_WORKSPACE_ROOT=str(supervisor.config.workspace_root))
    command = [sys.executable, "-m", "auto_coder.legacy_release_recovery"]
    for key, value in args.items():
        command.extend(["--" + key.replace("_", "-"), str(value)])
    return subprocess.run(command, env=environment, capture_output=True, text=True, timeout=10)


def test_local_cli_retains_bytes_and_never_activates(legacy):
    supervisor, state = legacy
    supervisor.store.path.write_bytes(b" \n" + supervisor.store.path.read_bytes() + b"\n \n")
    original = supervisor.store.path.read_bytes()
    first = cli(supervisor, state)
    assert first.returncode == 0, first.stderr
    manifest = json.loads(first.stdout)
    assert manifest["status"] == "PREPARED_NOT_ACTIVATED"
    assert manifest["dispatch_state"] == "unknown"
    assert manifest["stop_verified"] is False
    assert manifest["durable_work"] == "unresolved_not_admitted"
    assert manifest["external_effects"] == "unresolved_not_replayed"
    assert manifest["observations"]["old_lifetime"] == {"pid": state["worker"]["pid"], "start_token": state["worker"]["start_token"], "status": "exited"}
    assert supervisor.store.path.read_bytes() == original
    retained = supervisor.store.path.parent / "legacy-prepared-authorized-preparation"
    assert (retained / "journal.bin").read_bytes() == original
    assert json.loads((retained / "manifest.json").read_bytes()) == manifest
    # Lost response after atomic publication reads the same original evidence.
    assert cli(supervisor, state).stdout == first.stdout
    assert len(list(supervisor.store.path.parent.glob("legacy-prepared-*"))) == 1
    assert not list(supervisor.store.path.parent.glob("startup-outcomes/*"))


@pytest.mark.parametrize("modern", [False, True])
def test_closed_legacy_optional_digest_effect_profile(legacy, modern):
    supervisor, state = legacy
    if modern:
        for record in state["operations"].values():
            record["digest"] = WorkerSupervisor._digest(record["request"])
            record["effect_generation"] = "c" * 32
    supervisor.store.write(state)
    assert prepare(supervisor.config, **arguments(supervisor, state))["status"] == "PREPARED_NOT_ACTIVATED"


@pytest.mark.parametrize("damage", ["extra", "typed", "digest", "effect", "missing-field", "run", "binding", "launch", "stop", "restart", "deploy", "unrelated", "intent", "scope", "instance", "hash", "generation", "pid", "duplicate", "missing-run", "preparations", "caller-proof"])
def test_refuses_unknown_or_conflicting_evidence(legacy, damage):
    supervisor, state = legacy
    record = state["operations"]["bootstrap-initial-start"]
    if damage == "extra":
        state["unknown"] = 0
    elif damage == "typed":
        record["startup_binding"] = {}
    elif damage == "digest":
        record["digest"] = "bad"
    elif damage == "effect":
        record["effect_generation"] = "bad"
    elif damage == "missing-field":
        del state["worker"]["start_token"]
    elif damage == "missing-run":
        del state["worker"]["process_run_id"]
    elif damage == "preparations":
        state["preparations"] = {"pending": {"status": "IN_PROGRESS"}}
    elif damage == "caller-proof":
        state["dispatch_never_entered"] = True
    elif damage == "run":
        state["worker"]["process_run_id"] = "serving"
    elif damage == "binding":
        state["worker"]["runtime_binding"] = {}
    elif damage == "launch":
        record["result"]["status"] = "UNKNOWN"
    elif damage == "stop":
        state["operations"][STOP]["result"]["worker"]["pid"] += 1
    elif damage in {"restart", "deploy", "unrelated"}:
        state["operations"]["other"] = {"request": {"operation": damage}, "result": {"status": "UNKNOWN"}}
    elif damage == "intent":
        state["launch_intent"] = {"pid": 1}
    supervisor.store.write(state)
    if damage == "duplicate":
        raw = supervisor.store.path.read_text().replace('"schema_version":1', '"schema_version":1,"schema_version":1')
        supervisor.store.path.write_text(raw)
    args = arguments(supervisor, legacy[1])
    if damage in {"scope", "instance", "hash", "generation", "pid"}:
        if damage == "scope":
            supervisor.config = replace(supervisor.config, channel="beta")
        else:
            key = {"instance": "expected_instance", "hash": "expected_sha256", "generation": "generation", "pid": "pid"}[damage]
            args[key] = args[key] + 1 if damage == "pid" else "wrong"
    original = supervisor.store.path.read_bytes()
    with pytest.raises(RecoveryRefused):
        prepare(supervisor.config, **args)
    assert supervisor.store.path.read_bytes() == original
    assert not list(supervisor.store.path.parent.glob("legacy-prepared-*"))


@pytest.mark.parametrize("endpoint", ["management.sock", "supervisor/control.sock"])
def test_real_socket_conflict_and_retained_stale_socket(legacy, endpoint):
    supervisor, state = legacy
    path = supervisor.config.runtime_root / endpoint
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    path.chmod(0o600)
    listener.listen()
    try:
        assert cli(supervisor, state).returncode == 2
    finally:
        listener.close()
    inode = path.stat().st_ino
    assert cli(supervisor, state).returncode == 0
    assert path.stat().st_ino == inode


@pytest.mark.parametrize("kind", ["live", "reused", "unreadable", "competing", "lock-other", "lock-malformed", "lock-symlink", "owner-held"])
def test_local_probe_negatives(legacy, kind):
    supervisor, state = legacy
    child = None
    descriptor = None
    lock = supervisor.config.workspace_root / ".git" / "auto-coder.lock"
    if kind in {"live", "reused", "competing"}:
        command = [sys.executable, "-c", "import time; time.sleep(60)"]
        if kind == "competing":
            command.append("process-issues")
        child = subprocess.Popen(command)
        if kind != "competing":
            for worker in (state["worker"], *(r["result"]["worker"] for r in state["operations"].values())):
                worker["pid"] = child.pid
                worker["start_token"] = WorkerSupervisor._start_token(child.pid) if kind == "live" else "0"
            supervisor.store.write(state)
    elif kind.startswith("lock-"):
        lock.write_text(json.dumps({"pid": os.getpid(), "hostname": platform.node(), "started_at": "2026-12-03T00:00:00"}) if kind == "lock-other" else "{}")
        if kind == "lock-symlink":
            lock.unlink()
            lock.symlink_to(supervisor.store.path)
    elif kind == "owner-held":
        import fcntl

        descriptor = os.open(supervisor.store.path.parent / "owner.lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        if kind == "unreadable":
            with patch.object(WorkerSupervisor, "_start_token", side_effect=PermissionError):
                with pytest.raises(PermissionError):
                    prepare(supervisor.config, **arguments(supervisor, state))
        else:
            result = cli(supervisor, state)
            assert result.returncode == 2, result.stdout
        assert not list(supervisor.store.path.parent.glob("legacy-prepared-*"))
    finally:
        if child:
            child.terminate()
            child.wait(timeout=5)
        if descriptor is not None:
            os.close(descriptor)


def test_retained_pid_lock_is_observation_only(legacy):
    supervisor, state = legacy
    lock = supervisor.config.workspace_root / ".git" / "auto-coder.lock"
    lock.write_text(json.dumps({"pid": state["worker"]["pid"], "hostname": platform.node(), "started_at": "2026-12-03T00:00:00"}))
    raw = lock.read_bytes()
    assert json.loads(cli(supervisor, state).stdout)["observations"]["worker_lock"] == {"status": "retained_pid_only_lock", "sha256": hashlib.sha256(raw).hexdigest()}
    assert lock.read_bytes() == raw


def test_crash_before_publication_retry_does_not_duplicate(legacy):
    supervisor, state = legacy
    args = arguments(supervisor, state)
    with patch("auto_coder.legacy_release_recovery.os.rename", side_effect=OSError("ambiguous crash")):
        with pytest.raises(OSError):
            prepare(supervisor.config, **args)
    assert not list(supervisor.store.path.parent.glob("legacy-prepared-*"))
    assert prepare(supervisor.config, **args)["status"] == "PREPARED_NOT_ACTIVATED"
    with pytest.raises(RecoveryRefused):
        prepare(supervisor.config, **{**args, "generation": "d" * 32})
    supervisor.store.path.write_bytes(supervisor.store.path.read_bytes() + b"\n")
    with pytest.raises(RecoveryRefused):
        prepare(supervisor.config, **args)


def test_supported_lifecycle_still_blocks_after_preparation(legacy):
    supervisor, state = legacy
    assert cli(supervisor, state).returncode == 0
    # Real production lifecycle server, no mocks and no worker launch permitted.
    environment = dict(
        os.environ,
        AUTO_CODER_SUPERVISOR_INSTANCE_ID="Release",
        AUTO_CODER_CHANNEL="release",
        AUTO_CODER_REPOSITORY="outliner-online/auto-coder",
        AUTO_CODER_RUNTIME_ROOT=str(supervisor.config.runtime_root),
        AUTO_CODER_WORKSPACE_ROOT=str(supervisor.config.workspace_root),
        AUTO_CODER_SUPERVISOR_AUTO_START="1",
    )
    process = subprocess.Popen([sys.executable, "-m", "auto_coder.worker_supervisor"], env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        endpoint = supervisor.control_socket
        assert request(endpoint, {"operation_id": "normal-start", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}
        assert request(endpoint, {"operation_id": "legacy-remote", "operation": "PREPARE_LEGACY_RELEASE"}) == {"status": "UNSUPPORTED"}
        assert request(endpoint, {"operation_id": "reconcile", "operation": "RECONCILE_STARTUP_FAILURE", "launch_operation_id": "bootstrap-initial-start", "expected_generation": GENERATION, "expected_runtime_id": "bootstrap"}) == {"status": "NEEDS_ATTENTION"}
        assert request(endpoint, {"operation_id": "read", "operation": "INSPECT"})["alive"] is False
        stored = supervisor.store.read()
        assert stored["worker"]["pid"] == state["worker"]["pid"]
        assert stored["stop_verified"] is False
        assert stored["operations"][STOP]["result"]["status"] == "UNKNOWN"
        assert cli(supervisor, stored).returncode == 2  # active owner excludes offline preparation
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=10)


def test_prepared_hold_and_fresh_normal_start(legacy, tmp_path):
    supervisor, state = legacy
    assert cli(supervisor, state).returncode == 0
    assert supervisor.apply({"operation_id": "new-start", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}
    assert supervisor.child is None
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    settings = config(fresh, (sys.executable, "-c", "import time; time.sleep(60)"))
    normal = WorkerSupervisor(settings)
    try:
        first = normal.apply({"operation_id": "fresh-start", "operation": "START"})
        assert first["status"] == "RUNNING"
        assert normal.child is not None
        assert normal.child.poll() is None
        assert first["worker"]["deployment_generation"] != GENERATION
        replay = normal.apply({"operation_id": "fresh-start", "operation": "START"})
        assert replay["worker"]["pid"] == first["worker"]["pid"]
        assert normal.apply({"operation_id": "second-start", "operation": "START"}) == {"status": "CONFLICT"}
    finally:
        if normal.child:
            normal.child.terminate()
            normal.child.wait(timeout=5)


def test_snapshot_observation_variants_remain_exact_lifetime(legacy):
    supervisor, state = legacy
    state["worker"]["binding_status"] = "UNAVAILABLE"
    state["operations"][STOP]["result"]["worker"]["binding_status"] = "UNAVAILABLE"
    supervisor.store.write(state)
    result = prepare(supervisor.config, **arguments(supervisor, state))
    assert result["status"] == "PREPARED_NOT_ACTIVATED"


def test_ambiguous_publication_and_journal_mutation(legacy):
    supervisor, state = legacy
    args = arguments(supervisor, state)
    original = supervisor.store.path.read_bytes()
    from auto_coder import legacy_release_recovery as recovery

    real_sync = recovery._sync

    def crash_after_publish(path):
        if path == supervisor.store.path.parent:
            raise OSError("lost final acknowledgement")
        real_sync(path)

    with patch.object(recovery, "_sync", side_effect=crash_after_publish):
        with pytest.raises(OSError):
            prepare(supervisor.config, **args)
    first = (supervisor.store.path.parent / "legacy-prepared-authorized-preparation" / "manifest.json").read_bytes()
    assert prepare(supervisor.config, **args)["status"] == "PREPARED_NOT_ACTIVATED"
    assert (supervisor.store.path.parent / "legacy-prepared-authorized-preparation" / "manifest.json").read_bytes() == first
    assert supervisor.store.path.read_bytes() == original
    assert len(list(supervisor.store.path.parent.glob("legacy-prepared-*"))) == 1

    def change_journal(*_args):
        supervisor.store.path.write_bytes(original + b"\n")
        return {}

    with patch.object(recovery, "_local_probe", side_effect=change_journal):
        with pytest.raises(RecoveryRefused, match="journal changed"):
            prepare(supervisor.config, **{**args, "operation_id": "different-preparation"})
    assert not (supervisor.store.path.parent / "legacy-prepared-different-preparation").exists()
