"""Offline legacy Release evidence and explicit scoped maintenance authorization."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .worker_supervisor import SupervisorConfig, WorkerSupervisor


class RecoveryRefused(ValueError):
    """Evidence is absent, conflicting, unsupported or uncertain."""


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise RecoveryRefused("duplicate JSON field")
        result[key] = value
    return result


def _read(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise RecoveryRefused("untrusted local file")
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            raw = handle.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise RecoveryRefused("local evidence exceeds bound")
        return raw
    finally:
        os.close(descriptor)


def _constant(value: str) -> None:
    raise RecoveryRefused("non-finite JSON number")


def _decode(raw: bytes) -> dict[str, Any]:
    value = json.loads(raw, object_pairs_hook=_object, parse_constant=_constant)
    if not isinstance(value, dict):
        raise RecoveryRefused("expected JSON object")
    return value


def _legacy(raw: bytes, pid: int, token: str, generation: str) -> dict[str, Any]:
    """Closed compatibility profile; missing modern fields are never backfilled."""
    state = _decode(raw)
    required = {"schema_version", "operations", "worker", "stopped", "selected_runtime_id", "stop_verified", "launch_intent"}
    if set(state) != required or (type(state["schema_version"]) is not int or state["schema_version"] != 1) or state["stopped"] is not False or state["stop_verified"] is not False or state["selected_runtime_id"] != "bootstrap" or state["launch_intent"] is not None:
        raise RecoveryRefused("unsupported legacy state profile")
    worker = state["worker"]
    fields = {"pid", "start_token", "process_run_id", "deployment_generation", "runtime_id", "ready", "ready_path", "started_at", "launch_operation_id"}
    if not isinstance(worker, dict) or not fields <= worker.keys() or not worker.keys() <= fields | {"binding_status", "stop_requested", "stop_requested_at"}:
        raise RecoveryRefused("unsupported legacy worker profile")
    if (
        type(worker["pid"]) is not int
        or worker["pid"] != pid
        or worker["start_token"] != token
        or worker["deployment_generation"] != generation
        or worker["runtime_id"] != "bootstrap"
        or worker["process_run_id"] is not None
        or worker["ready"] is not None
        or worker["ready_path"] is not None
        or worker["launch_operation_id"] != "bootstrap-initial-start"
        or type(worker["started_at"]) not in (int, float)
    ):
        raise RecoveryRefused("legacy worker fence mismatch")
    if worker.get("binding_status", "UNAVAILABLE") != "UNAVAILABLE" or ("stop_requested" in worker and worker["stop_requested"] is not True):
        raise RecoveryRefused("legacy worker has conflicting evidence")
    if not math.isfinite(worker["started_at"]):
        raise RecoveryRefused("invalid legacy start timestamp")
    if "stop_requested_at" in worker and (worker.get("stop_requested") is not True or type(worker["stop_requested_at"]) not in (int, float)):
        raise RecoveryRefused("invalid legacy stop timestamp")
    operations = state["operations"]
    if not isinstance(operations, dict) or len(operations) != 2 or "bootstrap-initial-start" not in operations:
        raise RecoveryRefused("unrelated or missing operations")
    for key, record in operations.items():
        launch = key == "bootstrap-initial-start"
        if not launch and re.fullmatch(r"container-shutdown-[0-9a-f]{32}", key) is None:
            raise RecoveryRefused("unrelated operation")
        base = {"request", "runtime", "result"}
        if not isinstance(record, dict) or not base <= record.keys() or not record.keys() <= base | {"digest", "effect_generation"}:
            raise RecoveryRefused("unsupported legacy operation profile")
        request = {"operation_id": key, "operation": "START" if launch else "REQUEST_GRACEFUL_STOP"}
        result = record["result"]
        snapshot = result.get("worker") if isinstance(result, dict) else None
        if (
            record["request"] != request
            or not isinstance(result, dict)
            or set(result) != {"status", "worker"}
            or result["status"] != ("RUNNING" if launch else "UNKNOWN")
            or not isinstance(snapshot, dict)
            or not fields <= snapshot.keys()
            or not snapshot.keys() <= fields | {"binding_status", "stop_requested", "stop_requested_at"}
            or any(snapshot[field] != worker[field] for field in fields)
        ):
            raise RecoveryRefused("legacy operation does not bind exact worker")
        if snapshot.get("binding_status", "UNAVAILABLE") != "UNAVAILABLE" or ("stop_requested" in snapshot and snapshot["stop_requested"] is not True) or ("stop_requested_at" in snapshot and (snapshot.get("stop_requested") is not True or type(snapshot["stop_requested_at"]) not in (int, float))):
            raise RecoveryRefused("conflicting legacy snapshot observation")
        if "digest" in record and record["digest"] != WorkerSupervisor._digest(request):
            raise RecoveryRefused("conflicting operation digest")
        if "effect_generation" in record and (not isinstance(record["effect_generation"], str) or re.fullmatch(r"[0-9a-f]{32}", record["effect_generation"]) is None):
            raise RecoveryRefused("conflicting effect identity")
        runtime = record["runtime"]
        if launch:
            if not isinstance(runtime, dict) or set(runtime) != {"runtime_id", "interpreter_path", "ready"} or runtime["runtime_id"] != "bootstrap" or runtime["ready"] is not None or not isinstance(runtime["interpreter_path"], str) or not Path(runtime["interpreter_path"]).is_absolute():
                raise RecoveryRefused("unsupported bootstrap runtime")
        elif runtime is not None:
            raise RecoveryRefused("stop carries another effect")
    return state


def _unreachable(path: Path) -> dict[str, Any]:
    try:
        before = path.lstat()
    except FileNotFoundError:
        return {"status": "absent"}
    if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid() or before.st_mode & 0o022:
        raise RecoveryRefused("untrusted socket endpoint")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(0.25)
        try:
            peer.connect(str(path))
        except ConnectionRefusedError:
            pass
        else:
            raise RecoveryRefused("reachable competing endpoint")
    after = path.lstat()
    if (before.st_dev, before.st_ino, before.st_ctime_ns) != (after.st_dev, after.st_ino, after.st_ctime_ns):
        raise RecoveryRefused("socket changed during probe")
    return {"status": "unreachable", "device": after.st_dev, "inode": after.st_ino, "ctime_ns": after.st_ctime_ns}


def _no_other_workers(config: SupervisorConfig) -> None:
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal() or int(entry.name) == os.getpid():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            args = (entry / "cmdline").read_bytes().split(b"\0")
            if b"process-issues" in args or b"auto_coder.worker_supervisor" in args or b"auto_coder.release_maintenance_worker" in args:
                # Inspect only scope fields in machine-owned process metadata;
                # never retain or emit the environment (which may contain secrets).
                scope = {}
                for item in (entry / "environ").read_bytes().split(b"\0"):
                    key, _, scope_value = item.partition(b"=")
                    if key in {b"AUTO_CODER_RUNTIME_ROOT", b"AUTO_CODER_REPOSITORY", b"AUTO_CODER_CHANNEL"}:
                        scope[key] = scope_value
                root = scope.get(b"AUTO_CODER_RUNTIME_ROOT")
                if root is not None and Path(os.fsdecode(root)).is_absolute() and Path(os.fsdecode(root)).resolve() != config.runtime_root.resolve():
                    continue
                raise RecoveryRefused("competing worker or supervisor process")
        except (FileNotFoundError, ProcessLookupError):
            continue


def _worker_lock_observation(config: SupervisorConfig, pid: int) -> dict[str, Any]:
    result = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=config.workspace_root, check=True, capture_output=True, text=True)
    lock = Path(result.stdout.strip()) / "auto-coder.lock"
    try:
        lock_raw = _read(lock)
    except FileNotFoundError:
        lock_fact: dict[str, Any] = {"status": "absent"}
    else:
        value = _decode(lock_raw)
        if set(value) != {"pid", "hostname", "started_at"} or type(value["pid"]) is not int or value["pid"] != pid or value["hostname"] != platform.node() or not isinstance(value["started_at"], str):
            raise RecoveryRefused("lock does not identify old local PID")
        datetime.fromisoformat(value["started_at"])
        lock_fact = {"status": "retained_pid_only_lock", "sha256": hashlib.sha256(lock_raw).hexdigest()}
    return lock_fact


def _old_pid_excluded(pid: int) -> None:
    try:
        current = WorkerSupervisor._start_token(pid)
    except (FileNotFoundError, ProcessLookupError):
        current = None
    if current is not None:
        # Reuse proves the old lifetime ended, but cannot validate a PID-only lock.
        raise RecoveryRefused("old PID is live or reused")


def _local_probe(config: SupervisorConfig, pid: int, token: str) -> dict[str, Any]:
    _old_pid_excluded(pid)
    _no_other_workers(config)
    lock_fact = _worker_lock_observation(config, pid)
    return {
        "old_lifetime": {"pid": pid, "start_token": token, "status": "exited"},
        "worker_lock": lock_fact,
        "worker_socket": _unreachable(config.runtime_root / "management.sock"),
        "control_socket": _unreachable(config.runtime_root / "supervisor" / "control.sock"),
        "process_scan": "no_visible_same_uid_worker_candidate",
    }


def prepare(config: SupervisorConfig, *, operation_id: str, expected_instance: str, expected_sha256: str, pid: int, start_token: str, generation: str) -> dict[str, Any]:
    """Retain exact bytes and point-in-time observations, without admission authority."""
    if not config.runtime_root.is_absolute() or not config.workspace_root.is_absolute():
        raise RecoveryRefused("absolute immutable runtime and workspace roots required")
    if config.repository != "outliner-online/auto-coder" or config.channel != "release" or config.instance_id != expected_instance:
        raise RecoveryRefused("repository/channel/instance fence mismatch")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", operation_id) is None or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None or re.fullmatch(r"[0-9a-f]{32}", generation) is None or not start_token.isdecimal() or type(pid) is not int or pid <= 0:
        raise RecoveryRefused("invalid recovery identity")
    directory = config.runtime_root / "supervisor"
    for path in (config.runtime_root, directory, config.workspace_root):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise RecoveryRefused("untrusted private directory")
    owner = os.open(directory / "owner.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(owner)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise RecoveryRefused("untrusted owner lock")
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        identity = {
            "operation_id": operation_id,
            "instance_id": expected_instance,
            "repository": config.repository,
            "channel": config.channel,
            "runtime_root": str(config.runtime_root.resolve()),
            "workspace_root": str(config.workspace_root.resolve()),
            "state_sha256": expected_sha256,
            "pid": pid,
            "start_token": start_token,
            "generation": generation,
        }
        raw = _read(directory / "state.json")
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise RecoveryRefused("journal digest mismatch")
        destination = directory / ("legacy-prepared-" + operation_id)
        if destination.is_symlink():
            raise RecoveryRefused("untrusted retained preparation directory")
        if destination.exists():
            info = destination.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise RecoveryRefused("untrusted retained preparation directory")
            manifest = _decode(_read(destination / "manifest.json"))
            if manifest.get("status") != "PREPARED_NOT_ACTIVATED" or manifest.get("identity") != identity or hashlib.sha256(_read(destination / "journal.bin")).hexdigest() != expected_sha256:
                raise RecoveryRefused("conflicting retained preparation")
            return manifest
        state = _legacy(raw, pid, start_token, generation)
        if state["operations"]["bootstrap-initial-start"]["runtime"]["interpreter_path"] != str(config.interpreter):
            raise RecoveryRefused("bootstrap interpreter fence mismatch")
        observations = _local_probe(config, pid, start_token)
        if _read(directory / "state.json") != raw:
            raise RecoveryRefused("journal changed during preparation")
        manifest = {
            "schema_version": 1,
            "status": "PREPARED_NOT_ACTIVATED",
            "identity": identity,
            "operator_uid": os.getuid(),
            "scope_source": "local_operator_configuration_not_historical_dispatch_proof",
            "observations": observations,
            "dispatch_state": "unknown",
            "stop_verified": False,
            "external_effects": "unresolved_not_replayed",
            "durable_work": "unresolved_not_admitted",
            "activation_blocker": "no_authoritative_legacy_effect_inventory_or_admission_quarantine",
        }
        temporary = Path(tempfile.mkdtemp(prefix=".legacy-prepared-", dir=directory))
        try:
            for name, content in (("journal.bin", raw), ("manifest.json", json.dumps(manifest, sort_keys=True).encode() + b"\n")):
                with (temporary / name).open("xb") as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
            _sync(temporary)
            os.rename(temporary, destination)
            _sync(directory)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        return manifest
    finally:
        os.close(owner)


def _sync(directory: Path) -> None:
    descriptor = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-id", required=True)
    parser.add_argument("--expected-instance", required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--pid", required=True, type=int)
    parser.add_argument("--start-token", required=True)
    parser.add_argument("--generation", required=True)
    parser.add_argument("--maintenance-authorization", help="Explicit closed v1 authorization JSON for one guidance job")
    parser.add_argument("--runtime-id", help="Independently verified staged runtime for maintenance")
    args = parser.parse_args()
    try:
        parameters = vars(args)
        authorization = parameters.pop("maintenance_authorization")
        runtime_id = parameters.pop("runtime_id")
        config = SupervisorConfig.environment()
        if authorization is not None:
            from .release_maintenance import GuidanceAuthorization, authorize

            if runtime_id is None:
                raise RecoveryRefused("staged maintenance runtime required")
            result = authorize(WorkerSupervisor(config), parameters, GuidanceAuthorization.parse(_decode(authorization.encode())), runtime_id)
        elif runtime_id is not None:
            raise RecoveryRefused("maintenance authorization required")
        else:
            result = prepare(config, **parameters)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        reason = str(error) if isinstance(error, RecoveryRefused) else type(error).__name__
        parser.exit(2, f"Legacy preparation refused: {reason}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
