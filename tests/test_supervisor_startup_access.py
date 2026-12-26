"""Local subprocess acceptance for pre-dispatch startup reconciliation."""

import http.client
import json
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from auto_coder.management.worker_network_client import WorkerNetworkClient
from auto_coder.worker_network_protocol import request_mac
from auto_coder.worker_supervisor import SupervisorConfig, WorkerSupervisor
from tests.test_worker_supervisor_bridge import _bridge


def send_reconciliation_without_reading_response(client: WorkerNetworkClient, generation: str) -> None:
    """Lose the actual authenticated POST response; recover via signed GET."""
    body = json.dumps({"operation_id": "reconcile", "operation": "RECONCILE_STARTUP_FAILURE", "expected_process_run_id": None, "expected_deployment_generation": generation, "expected_runtime_id": "bootstrap", "launch_operation_id": "first"}).encode()
    incarnation = client.supervisor_generation
    assert isinstance(incarnation, str)
    nonce, request_id, timestamp = uuid.uuid4().hex, uuid.uuid4().hex, str(int(time.time()))
    target = "/v1/worker-operations"
    headers = {
        "Content-Type": "application/json",
        "X-AC-Version": "1",
        "X-AC-Instance": client.config.instance_id,
        "X-AC-Supervisor-Generation": incarnation,
        "X-AC-Timestamp": timestamp,
        "X-AC-Nonce": nonce,
        "X-AC-Request-Id": request_id,
        "X-AC-Signature": request_mac(client.config.secret, method="POST", target=target, instance=client.config.instance_id, generation=incarnation, timestamp=timestamp, nonce=nonce, request_id=request_id, body=body),
    }
    connection = http.client.HTTPConnection(client.config.address, client.config.port, timeout=5)
    try:
        connection.request("POST", target, body=body, headers=headers)
        # Do not call getresponse: the authoritative ledger must survive a
        # disconnected caller without making it send another mutating request.
    finally:
        connection.close()


@pytest.mark.parametrize("damage", [None, "missing", "lifetime", "generation", "dispatched", "live-socket"])
def test_startup_access_reconciliation(tmp_path: Path, damage: str | None, _use_real_commands: None, _use_real_sleep: None) -> None:
    class Access(BaseHTTPRequestHandler):
        status = 403

        def do_GET(self):
            self.send_response(self.status)
            self.end_headers()

        def log_message(self, *_args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Access)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    (tmp_path / "access-url").write_text(f"http://127.0.0.1:{http.server_port}/user")
    workspace = tmp_path / "workspace"
    subprocess.run(["git", "init", "--quiet", "--template=", str(workspace)], check=True, timeout=10)
    fixture = Path(__file__).parent / "fixtures" / "supervisor_startup_access.py"
    config = SupervisorConfig("fixture-worker", "beta", "fixture/repo", tmp_path, workspace, Path(sys.executable), child_command=(sys.executable, str(fixture)))
    supervisor = WorkerSupervisor(config)
    bridge, client = _bridge(supervisor, b"fixture-key" * 8)
    peer = None
    try:
        assert client.inspect_supervisor().result_code == "OK"
        if damage == "dispatched":
            Access.status = 200
        first = supervisor.apply({"operation_id": "first", "operation": "START", "runtime_id": "bootstrap"})
        assert first["status"] == "RUNNING"
        assert supervisor.child is not None
        assert supervisor.child.wait(timeout=30) == (0 if damage == "dispatched" else 1)
        worker = supervisor.store.read()["worker"]
        trace = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
        assert [row["event"] for row in trace] == (["child", "access", "dispatch", "exit"] if damage == "dispatched" else ["child", "access", "exit"])
        assert {row["pid"] for row in trace} == {worker["pid"]}
        assert trace[0]["runtime"] == "bootstrap"
        proof = tmp_path / "supervisor" / "startup-outcomes" / (worker["deployment_generation"] + ".json")
        if damage != "dispatched":
            outcome = json.loads(proof.read_text())
            assert outcome["outcome"] == "startup_access_failed"
            assert "controlled-fixture-token" not in proof.read_text()
            if damage == "missing":
                proof.unlink()
            elif damage in {"lifetime", "generation"}:
                outcome["start_token" if damage == "lifetime" else "deployment_generation"] = "conflicting"
                proof.write_text(json.dumps(outcome))
        if damage == "live-socket":
            import socket

            peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            peer.bind(str(supervisor.worker_socket))
            peer.listen()
        # Record the same unresolved shutdown the operator can encounter.
        stop = supervisor.apply({"operation_id": "stop", "operation": "REQUEST_GRACEFUL_STOP"})
        assert stop["status"] == "UNKNOWN"
        original = supervisor.store.read()["operations"]
        failed_worker = supervisor.store.read()["worker"]
        bridge.close()
        supervisor = WorkerSupervisor(config)
        bridge, client = _bridge(supervisor, b"fixture-key" * 8)
        assert client.inspect_supervisor().result_code == "OK"
        if damage is None:
            send_reconciliation_without_reading_response(client, worker["deployment_generation"])
            for _ in range(300):
                reconciled = client.read_worker_operation("reconcile")
                if reconciled.result_code == "RECONCILED":
                    break
                assert reconciled.result_code == "NOT_FOUND"
                time.sleep(0.01)
            else:
                raise AssertionError("lost-response reconciliation was not durably readable")
            history = supervisor.store.read()["startup_failure_history"]
            receipt = supervisor.store.read()["operations"]["reconcile"]
            assert receipt["resolved_operations"] == ["first", "stop"]
            assert history == [{"worker": failed_worker, "outcome": outcome, "reconciliation_operation_id": "reconcile"}]
            assert supervisor.child is None
            bridge.close()
            supervisor = WorkerSupervisor(config)
            bridge, client = _bridge(supervisor, b"fixture-key" * 8)
            assert client.inspect_supervisor().result_code == "OK"
            recovered = client.read_worker_operation("reconcile")
            assert recovered.result_code == "RECONCILED"
            assert recovered.data == {"status": "RECONCILED", "operation_id": "reconcile", "intent_digest": receipt["digest"]}
            assert supervisor.store.read()["startup_failure_history"] == history
            assert supervisor.store.read()["operations"]["reconcile"] == receipt
            # Existing worker fences remain mandatory for POST, even for an
            # exact replay whose original failed worker has been cleared.
            assert client.dispatch_worker_operation("reconcile", "RECONCILE_STARTUP_FAILURE", process_run_id=None, deployment_generation=worker["deployment_generation"], selected_runtime_id="bootstrap", launch_operation_id="first").result_code == "CONFLICT"
            assert client.read_worker_operation("first").result_code == "RUNNING"
            assert client.read_worker_operation("stop").result_code == "UNKNOWN"
        else:
            reconciled = client.dispatch_worker_operation("reconcile", "RECONCILE_STARTUP_FAILURE", process_run_id=None, deployment_generation=worker["deployment_generation"], selected_runtime_id="bootstrap", launch_operation_id="first")
            assert reconciled.result_code == "NEEDS_ATTENTION"
            assert client.read_worker_operation("reconcile").result_code == "NOT_FOUND"
        assert supervisor.child is None
        assert [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()] == trace
        for key, record in original.items():
            stored = supervisor.store.read()["operations"][key]
            assert stored["request"] == record["request"]
            assert stored["result"] == record["result"]
            assert stored == (dict(record, startup_reconciled_by="reconcile") if damage is None else record)
        Access.status = 200
        retry = client.dispatch_worker_operation("retry", "START", process_run_id=None, deployment_generation=None if damage is None else worker["deployment_generation"], selected_runtime_id="bootstrap", runtime_id="bootstrap")
        if damage is None:
            assert retry.result_code == "RUNNING"
            assert supervisor.child is not None
            retry_pid = supervisor.child.pid
            assert supervisor.child.wait(timeout=30) == 0
            assert client.read_worker_operation("retry").result_code == "RUNNING"
            assert client.dispatch_worker_operation("retry", "START", process_run_id=None, deployment_generation=None, selected_runtime_id="bootstrap", runtime_id="bootstrap").result_code == "CONFLICT"
            assert supervisor.child.pid == retry_pid
        else:
            # The ordinary bridge also refuses admission of a dead unfenced worker.
            assert retry.result_code == "CONFLICT"
            assert supervisor.child is None
        trace = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
        assert [row["event"] for row in trace].count("child") == (2 if damage is None else 1)
        assert [row["event"] for row in trace].count("dispatch") == (1 if damage in {None, "dispatched"} else 0)
    finally:
        if peer is not None:
            peer.close()
        bridge.close()
        http.shutdown()
        http.server_close()
