"""Explicit local predecessor retirement and suspended Release maintenance control."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from loguru import logger

from .worker_supervisor_store import SupervisorStore, exclusive_runtime_owner

if TYPE_CHECKING:
    from .worker_supervisor import WorkerSupervisor


@dataclass(frozen=True)
class GuidanceAuthorization:
    authorization_id: str
    operation_id: str
    issue_number: int
    expected_body_sha256: str
    findings_sha256: str
    expires_at: int
    version: int = 1

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version != 1 or type(self.issue_number) is not int or not 0 < self.issue_number <= 2**31 - 1 or type(self.expires_at) is not int:
            raise ValueError("invalid maintenance authorization")
        for value, length in ((self.authorization_id, 32), (self.operation_id, 64), (self.expected_body_sha256, 64), (self.findings_sha256, 64)):
            if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{" + str(length) + "}", value) is None:
                raise ValueError("invalid maintenance authorization identity")

    @classmethod
    def parse(cls, value: object) -> GuidanceAuthorization:
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise ValueError("closed maintenance authorization required")
        return cls(**value)

    def permits(self, value: dict[str, Any]) -> bool:
        return (
            value.get("operation_id") == self.operation_id
            and time.time() < self.expires_at
            and ("number" not in value or (value["number"] == self.issue_number and value.get("expected_body_sha256") == self.expected_body_sha256 and isinstance(value.get("findings"), str) and hashlib.sha256(value["findings"].encode()).hexdigest() == self.findings_sha256))
        )


def authorize(supervisor: WorkerSupervisor, recovery: dict[str, Any], authorization: GuidanceAuthorization, runtime_id: str) -> dict[str, Any]:
    """Offline same-UID operation; retain UNKNOWN effects and authorize no scheduler."""
    from .legacy_release_recovery import RecoveryRefused, _decode, _legacy, _local_probe, _read, prepare
    from .worker_supervisor import _OPERATION_ID

    if not isinstance(recovery.get("operation_id"), str) or _OPERATION_ID.fullmatch(recovery["operation_id"]) is None or not supervisor.config.runtime_root.is_absolute() or not supervisor.config.workspace_root.is_absolute():
        raise RecoveryRefused("bounded operation and absolute configured roots required")
    if os.environ.get("AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION") != "1" or runtime_id == "bootstrap" or not time.time() < authorization.expires_at <= time.time() + 3600:
        raise RecoveryRefused("explicit bounded maintenance authorization and guidance opt-in required")
    state = supervisor.store.read()
    existing = state.get("legacy_maintenance")
    if existing is None:
        prepare(supervisor.config, **recovery)
    with exclusive_runtime_owner(supervisor.store.path.parent):
        state = supervisor.store.read()
        existing = state.get("legacy_maintenance")
        archive = "legacy-prepared-" + recovery["operation_id"]
        if (supervisor.store.path.parent / archive).is_symlink():
            raise RecoveryRefused("untrusted retained archive")
        original = _read(supervisor.store.path.parent / archive / "journal.bin")
        if hashlib.sha256(original).hexdigest() != recovery["expected_sha256"]:
            raise RecoveryRefused("retained journal digest mismatch")
        legacy = _legacy(original, recovery["pid"], recovery["start_token"], recovery["generation"])
        manifest = _decode(_read(supervisor.store.path.parent / archive / "manifest.json"))
        identity = manifest.get("identity", {})
        if (
            supervisor.config.channel != "release"
            or supervisor.config.repository != "outliner-online/auto-coder"
            or identity.get("instance_id") != recovery["expected_instance"]
            or supervisor.config.instance_id != recovery["expected_instance"]
            or identity.get("runtime_root") != str(supervisor.config.runtime_root.resolve())
            or identity.get("workspace_root") != str(supervisor.config.workspace_root.resolve())
        ):
            raise RecoveryRefused("canonical preparation scope mismatch")
        if existing is not None:
            if existing.get("authorization") != asdict(authorization) or existing.get("archive") != archive or existing.get("runtime", {}).get("runtime_id") != runtime_id or state["operations"] != legacy["operations"]:
                raise RecoveryRefused("maintenance authorization conflict")
            return {"status": "MAINTENANCE_AUTHORIZED", "automation_suspended": True}
        if _read(supervisor.store.path) != original or any(not {"digest", "effect_generation"} <= record.keys() for record in legacy["operations"].values()):
            raise RecoveryRefused("exact observed legacy operation profile required")
        runtime = supervisor._resolve_runtime(runtime_id)
        if runtime is None or supervisor._verify_runtime(runtime) != runtime:
            raise RecoveryRefused("verified staged maintenance runtime required")
        observations = _local_probe(supervisor.config, recovery["pid"], recovery["start_token"])
        if _read(supervisor.store.path) != original:
            raise RecoveryRefused("journal changed during authorization")
        state["legacy_maintenance"] = {
            "authorization": asdict(authorization),
            "archive": archive,
            "state_sha256": recovery["expected_sha256"],
            "retained_operations": legacy["operations"],
            "retired_worker": legacy["worker"],
            "observations": observations,
            "scope": {"repository": supervisor.config.repository, "channel": supervisor.config.channel, "instance_id": supervisor.config.instance_id},
            "runtime": runtime,
            "records": {},
            "pending_launch": None,
            "automation_suspended": True,
        }
        # This is local ownership retirement, never successful stop/reconciliation.
        state["worker"] = None
        supervisor.store.write(state)
        logger.info("Release local predecessor retired; automation suspended; maintenance authorization={}", authorization.authorization_id)
        return {"status": "MAINTENANCE_AUTHORIZED", "automation_suspended": True}


def reconcile(supervisor: WorkerSupervisor, state: dict[str, Any]) -> None:
    """Only a genuine maintenance closure plus OS exit clears that new lifetime."""
    from .legacy_release_recovery import _decode, _read

    worker = state.get("worker")
    maintenance = state["legacy_maintenance"]
    if not isinstance(worker, dict) or worker.get("mode") != "release_maintenance":
        return
    try:
        if supervisor._start_token(worker["pid"]) == worker["start_token"]:
            return
    except (FileNotFoundError, ProcessLookupError):
        pass
    except (OSError, ValueError):
        return
    try:
        receipt = _decode(_read(supervisor.store.path.parent / "maintenance-terminal.json"))
        expected = terminal_identity(state, worker)
        if receipt != expected or not worker.get("process_run_id"):
            return
    except (OSError, ValueError, KeyError):
        return
    maintenance["closed_generation"] = worker["deployment_generation"]
    for record in maintenance["records"].values():
        if record.get("generation") == worker["deployment_generation"] and record["request"]["operation"] == "STOP_RELEASE_MAINTENANCE":
            record["result"] = {"status": "MAINTENANCE_STOPPED", "automation_suspended": True}
    state["worker"] = None
    state["stop_verified"] = False
    supervisor.store.write(state)


def terminal_identity(state: dict[str, Any], worker: dict[str, Any]) -> dict[str, Any]:
    return {
        **state["legacy_maintenance"]["scope"],
        "schema_version": 1,
        "outcome": "maintenance_closed",
        "automation_suspended": True,
        "authorization_id": state["legacy_maintenance"]["authorization"]["authorization_id"],
        **{key: worker[key] for key in ("pid", "start_token", "process_run_id", "deployment_generation", "runtime_id")},
    }


def control(supervisor: WorkerSupervisor, request: dict[str, Any]) -> dict[str, Any]:
    """Private local control only; the signed remote operation enum is unchanged."""
    with supervisor._lock:
        if not supervisor._owns_runtime:
            return {"status": "CONFLICT"}
        operation = request.get("operation")
        fields = {"operation_id", "operation", "expected_supervisor_incarnation", "expected_generation", "expected_process_run_id", "expected_runtime_id"}
        if operation not in {"START_RELEASE_MAINTENANCE", "STOP_RELEASE_MAINTENANCE", "GET_RELEASE_MAINTENANCE"} or set(request) != fields or not isinstance(request.get("operation_id"), str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", request["operation_id"]) is None:
            return {"status": "UNSUPPORTED"}
        if request["expected_supervisor_incarnation"] != supervisor.incarnation:
            return {"status": "CONFLICT"}
        state = supervisor.store.read()
        maintenance = state.get("legacy_maintenance")
        if (
            not isinstance(maintenance, dict)
            or maintenance.get("automation_suspended") is not True
            or state["operations"] != maintenance["retained_operations"]
            or state.get("stop_verified") is not False
            or state.get("stopped") is not False
            or maintenance.get("scope") != {"repository": supervisor.config.repository, "channel": supervisor.config.channel, "instance_id": supervisor.config.instance_id}
        ):
            return {"status": "NEEDS_ATTENTION"}
        authorization = GuidanceAuthorization.parse(maintenance["authorization"])
        reconcile(supervisor, state)
        records = maintenance["records"]
        operation_id = request["operation_id"]
        if operation == "GET_RELEASE_MAINTENANCE":
            return records.get(operation_id, {}).get("result", {"status": "NOT_FOUND"})
        digest = hashlib.sha256(json.dumps({key: value for key, value in request.items() if key != "expected_supervisor_incarnation"}, sort_keys=True).encode()).hexdigest()
        if operation_id in records:
            return records[operation_id]["result"] if records[operation_id]["digest"] == digest else {"status": "CONFLICT"}
        if operation_id in state["operations"] or operation_id in state.get("preparations", {}):
            return {"status": "CONFLICT"}
        worker = state.get("worker")
        if request["expected_generation"] != (worker.get("deployment_generation") if worker else None) or request["expected_process_run_id"] != (worker.get("process_run_id") if worker else None) or request["expected_runtime_id"] != state["selected_runtime_id"]:
            return {"status": "CONFLICT"}
        if operation == "STOP_RELEASE_MAINTENANCE":
            if not isinstance(worker, dict) or worker.get("mode") != "release_maintenance":
                return {"status": "CONFLICT"}
            record = {"digest": digest, "request": dict(request), "generation": worker["deployment_generation"], "result": {"status": "DRAINING"}}
            records[operation_id] = record
            supervisor.store.write(state)
            record["result"] = supervisor._stop(state)
            supervisor.store.write(state)
            return record["result"]
        if worker is not None or maintenance.get("pending_launch") is not None or any(record["result"].get("status") in {"IN_PROGRESS", "DRAINING", "UNKNOWN"} for record in records.values()) or time.time() >= authorization.expires_at:
            return {"status": "NEEDS_ATTENTION"}
        runtime = maintenance["runtime"]
        if runtime.get("runtime_id") == "bootstrap" or supervisor._verify_runtime(runtime) != runtime:
            return {"status": "UNAVAILABLE"}
        # No ordinary scheduler, runtime arguments, CWD, or paths are accepted.
        from .legacy_release_recovery import _no_other_workers, _old_pid_excluded, _read, _unreachable, _worker_lock_observation

        if _unreachable(supervisor.worker_socket)["status"] != "absent":
            return {"status": "CONFLICT"}
        if hashlib.sha256(_read(supervisor.store.path.parent / maintenance["archive"] / "journal.bin")).hexdigest() != maintenance["state_sha256"]:
            return {"status": "NEEDS_ATTENTION"}
        _old_pid_excluded(maintenance["retired_worker"]["pid"])
        _no_other_workers(supervisor.config)
        _worker_lock_observation(supervisor.config, maintenance["retired_worker"]["pid"])
        generation = uuid.uuid4().hex
        record = {"digest": digest, "request": dict(request), "generation": generation, "result": {"status": "IN_PROGRESS"}}
        records[operation_id] = record
        maintenance["pending_launch"] = {"operation_id": operation_id, "generation": generation, "supervisor_pid": os.getpid(), "supervisor_start_token": supervisor._start_token(os.getpid())}
        maintenance.pop("closed_generation", None)
        state["selected_runtime_id"] = runtime["runtime_id"]
        supervisor.store.write(state)
        environment = os.environ.copy()
        environment.pop("PYTHONPATH", None)
        environment.pop("PYTHONHOME", None)
        environment.pop("AUTO_CODER_STARTUP_BINDING", None)
        environment.update(
            AUTO_CODER_SUPERVISOR_INSTANCE_ID=supervisor.config.instance_id,
            AUTO_CODER_RUNTIME_ROOT=str(supervisor.config.runtime_root),
            AUTO_CODER_WORKSPACE_ROOT=str(supervisor.config.workspace_root),
            AUTO_CODER_REPOSITORY=supervisor.config.repository,
            AUTO_CODER_CHANNEL=supervisor.config.channel,
            AUTO_CODER_DEPLOYMENT_GENERATION=generation,
            AUTO_CODER_MANAGEMENT_SOCKET=str(supervisor.worker_socket),
            VIRTUAL_ENV=runtime["ready"]["environment_path"],
        )
        environment["PATH"] = str(runtime["ready"]["environment_path"]) + "/bin" + os.pathsep + environment.get("PATH", "")
        try:
            import subprocess

            supervisor.child = subprocess.Popen([runtime["interpreter_path"], "-I", "-m", "auto_coder.release_maintenance_worker"], cwd=supervisor.config.workspace_root, env=environment)
            pid = supervisor.child.pid
            worker = {
                "pid": pid,
                "start_token": supervisor._start_token(pid),
                "process_run_id": None,
                "deployment_generation": generation,
                "runtime_id": runtime["runtime_id"],
                "ready": runtime["ready"],
                "ready_path": runtime["ready_path"],
                "started_at": time.time(),
                "launch_operation_id": operation_id,
                "mode": "release_maintenance",
            }
        except (OSError, ValueError):
            record["result"] = {"status": "UNKNOWN", "reason": "maintenance_launch_ambiguous"}
            supervisor.store.write(state)
            return record["result"]
        state["worker"] = worker
        maintenance["pending_launch"] = None
        record["result"] = {"status": "MAINTENANCE_STARTED", "worker": dict(worker), "automation_suspended": True}
        supervisor.store.write(state)
        logger.info("Release maintenance process started generation={}; automation suspended", generation)
        return record["result"]


def automation_suspended() -> bool:
    """The normal CLI and engine must refuse before pre-barrier recovery work."""
    from pathlib import Path

    root = os.environ.get("AUTO_CODER_RUNTIME_ROOT")
    if os.environ.get("AUTO_CODER_CHANNEL") != "release" or not root:
        return False
    return SupervisorStore(Path(root) / "supervisor" / "state.json").read().get("legacy_maintenance") is not None


def main() -> None:
    """Operate only the configured canonical private socket, never a supplied path."""
    import argparse
    import socket
    import stat
    import struct

    from .legacy_release_recovery import _decode
    from .worker_supervisor import SupervisorConfig, WorkerSupervisor

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("inspect", "start", "stop", "get"))
    parser.add_argument("--operation-id", required=True)
    parser.add_argument("--expected-incarnation")
    parser.add_argument("--expected-generation")
    parser.add_argument("--expected-process-run-id")
    parser.add_argument("--expected-runtime-id")
    args = parser.parse_args()
    config = SupervisorConfig.environment()
    if config.channel != "release" or config.repository != "outliner-online/auto-coder" or not config.runtime_root.is_absolute():
        parser.error("canonical Release configuration required")
    if args.command != "inspect" and not args.expected_incarnation:
        parser.error("current Supervisor incarnation required")
    path = config.runtime_root / "supervisor" / "control.sock"
    endpoint = path.lstat()
    if not stat.S_ISSOCK(endpoint.st_mode) or endpoint.st_uid != os.getuid() or endpoint.st_mode & 0o077:
        parser.error("untrusted local control socket")
    request: dict[str, Any] = {"operation_id": args.operation_id, "operation": {"inspect": "INSPECT", "start": "START_RELEASE_MAINTENANCE", "stop": "STOP_RELEASE_MAINTENANCE", "get": "GET_RELEASE_MAINTENANCE"}[args.command]}
    if args.command != "inspect":
        request.update(expected_supervisor_incarnation=args.expected_incarnation, expected_generation=args.expected_generation, expected_process_run_id=args.expected_process_run_id, expected_runtime_id=args.expected_runtime_id)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(10)
        connection.connect(str(path))
        peer_pid, peer_uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        if peer_uid != os.getuid():
            parser.error("control socket owner mismatch")
        lifetime = WorkerSupervisor._start_token(peer_pid)
        connection.sendall(json.dumps(request).encode() + b"\n")
        response = _decode(connection.makefile("rb").readline(256 * 1024))
        after = path.lstat()
        if WorkerSupervisor._start_token(peer_pid) != lifetime or (after.st_dev, after.st_ino) != (endpoint.st_dev, endpoint.st_ino):
            parser.error("control socket lifetime changed")
    print(json.dumps(response, sort_keys=True))
    if response.get("status") not in {"MAINTENANCE_AUTHORIZED", "MAINTENANCE_STARTED", "MAINTENANCE_READY", "MAINTENANCE_STARTING", "MAINTENANCE_DRAINING", "MAINTENANCE_SUSPENDED", "MAINTENANCE_STOPPED", "DRAINING"}:
        parser.exit(2)


if __name__ == "__main__":
    main()
