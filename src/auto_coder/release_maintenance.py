"""Inspect and stop retained Release maintenance processes."""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import TYPE_CHECKING, Any

from .worker_supervisor_store import SupervisorStore

if TYPE_CHECKING:
    from .worker_supervisor import WorkerSupervisor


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
        if operation not in {"STOP_RELEASE_MAINTENANCE", "GET_RELEASE_MAINTENANCE"} or set(request) != fields or not isinstance(request.get("operation_id"), str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", request["operation_id"]) is None:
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
        if not isinstance(worker, dict) or worker.get("mode") != "release_maintenance":
            return {"status": "CONFLICT"}
        record = {"digest": digest, "request": dict(request), "generation": worker["deployment_generation"], "result": {"status": "DRAINING"}}
        records[operation_id] = record
        supervisor.store.write(state)
        record["result"] = supervisor._stop(state)
        supervisor.store.write(state)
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
    parser.add_argument("command", choices=("inspect", "stop", "get"))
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
    request: dict[str, Any] = {"operation_id": args.operation_id, "operation": {"inspect": "INSPECT", "stop": "STOP_RELEASE_MAINTENANCE", "get": "GET_RELEASE_MAINTENANCE"}[args.command]}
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
