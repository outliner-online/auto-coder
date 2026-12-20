"""Signed HTTP boundary against the real PID-owned Unix-socket worker."""

from __future__ import annotations

import base64
import http.client
import json
import os
import socket
import sqlite3
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import auto_coder.worker_supervisor_bridge as signed_bridge
from auto_coder.ci_ready import ReadyPage, ReadyUnavailable
from auto_coder.ci_ready_protocol import READY_BIND, READY_PATH, ReadyQuery
from auto_coder.entity_invalidation import DurableInvalidationQueue, EntityIdentity
from auto_coder.management.ci_ready_relay import CIReadyRelay
from auto_coder.management.worker_network_client import WorkerEndpointConfig, WorkerNetworkClient, configured_worker_bridge_environment, configured_worker_registry
from auto_coder.worker_network_protocol import MAX_RESPONSE_BYTES, load_machine_secret, request_mac
from auto_coder.worker_supervisor import SupervisorConfig, WorkerSupervisor
from auto_coder.worker_supervisor_bridge import SupervisorBridgeConfig, SupervisorBridgeServer, _BridgeHandler
from auto_coder.worker_versions import InstalledProvenance, PreparedEnvironment, ReadyReceipt
from tests.ci_ready_support import publish_ready


def _supervisor(tmp_path: Path, channel: str = "beta") -> WorkerSupervisor:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    fixture = Path(__file__).parent / "fixtures" / "supervisor_bridge_worker.py"
    return WorkerSupervisor(
        SupervisorConfig(
            f"{channel}-worker",
            channel,
            f"fixture/{channel}",
            tmp_path,
            workspace,
            Path(sys.executable),
            tmp_path / "versions",
            (sys.executable, str(fixture)),
            False,
            source_repository=workspace / "source",
        )
    )


def _bridge(supervisor: WorkerSupervisor, key: bytes, *, port: int = 0) -> tuple[SupervisorBridgeServer, WorkerNetworkClient]:
    # The loopback address is used only in this disposable local test fixture;
    # production environment configuration requires a private Docker IP.
    config = supervisor.config
    listener = SupervisorBridgeServer(SupervisorBridgeConfig(config.instance_id, config.channel, config.repository, "127.0.0.1", port, key), supervisor)
    port = listener._http.server_port
    client = WorkerNetworkClient(WorkerEndpointConfig(config.instance_id, config.channel, config.repository, "127.0.0.1", port, key))
    listener.start()
    return listener, client


def _raw(client: WorkerNetworkClient, path: str, *, timestamp: str | None = None, body: bytes = b"", headers: dict[str, str] | None = None) -> tuple[int, dict[str, object]]:
    nonce, request_id = uuid.uuid4().hex, uuid.uuid4().hex
    generation = client.supervisor_generation or "-"
    timestamp = timestamp or str(int(time.time()))
    signed = {
        "X-AC-Version": "1",
        "X-AC-Instance": client.config.instance_id,
        "X-AC-Supervisor-Generation": generation,
        "X-AC-Timestamp": timestamp,
        "X-AC-Nonce": nonce,
        "X-AC-Request-Id": request_id,
        "X-AC-Signature": request_mac(client.config.secret, method="GET", target=path, instance=client.config.instance_id, generation=generation, timestamp=timestamp, nonce=nonce, request_id=request_id, body=body),
    }
    signed.update(headers or {})
    conn = http.client.HTTPConnection(client.config.address, client.config.port, timeout=5)
    try:
        conn.request("GET", path, headers=signed)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def test_bridge_configuration_fails_closed_and_has_distinct_machine_key(tmp_path: Path) -> None:
    supervisor = _supervisor(tmp_path)
    key_path = tmp_path / "key"
    key_path.write_bytes(base64.b64encode(os.urandom(48)) + b"\n")
    key = load_machine_secret(key_path)
    assert len(key) == 48
    config = supervisor.config
    assert SupervisorBridgeConfig.from_supervisor(supervisor) is None
    for address in ("0.0.0.0", "127.0.0.1", "8.8.8.8", "169.254.1.2"):
        supervisor.config = replace(config, bridge_bind_address=address, bridge_port=8432, bridge_secret_file=key_path)
        with pytest.raises(ValueError):
            SupervisorBridgeConfig.from_supervisor(supervisor)
    supervisor.config = replace(config, bridge_bind_address="10.31.5.10", bridge_port=8432, bridge_secret_file=key_path)
    result = SupervisorBridgeConfig.from_supervisor(supervisor)
    assert result is not None and result.secret == key and result.instance_id == "beta-worker"
    supervisor.config = replace(config, bridge_bind_address="10.31.5.10")
    with pytest.raises(ValueError):
        SupervisorBridgeConfig.from_supervisor(supervisor)


def test_manager_requires_distinct_registry_target_identities_and_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entries = []
    for name, channel, ip in (("release-worker", "release", "10.31.2.11"), ("beta-worker", "beta", "10.31.2.12"), ("beta-agent-table-worker", "beta", "10.31.2.13")):
        path = tmp_path / f"{name}.secret"
        path.write_bytes(base64.b64encode(os.urandom(48)))
        entries.append({"target_id": name, "supervisor_instance_id": name, "channel": channel, "repository": "fixture/" + name, "bridge_address": ip, "bridge_port": 8843, "bridge_secret_file": str(path)})

    def configure(values: list[dict[str, object]]) -> None:
        monkeypatch.setenv("AUTO_CODER_WORKER_REGISTRY", json.dumps({"workers": values}))

    configure(entries)
    assert len(configured_worker_bridge_environment()) == 1
    assert set(configured_worker_registry()) == {"release-worker", "beta-worker", "beta-agent-table-worker"}
    assert WorkerEndpointConfig.environment("beta-agent-table-worker").channel == "beta"
    assert len({entry.binding_digest for entry in configured_worker_registry().values()}) == 3
    with pytest.raises(KeyError):
        WorkerEndpointConfig.environment("unknown")

    for field, replacement in (
        ("target_id", entries[0]["target_id"]),
        ("supervisor_instance_id", entries[0]["supervisor_instance_id"]),
        ("repository", entries[0]["repository"]),
        ("bridge_address", entries[0]["bridge_address"]),
        ("bridge_secret_file", entries[0]["bridge_secret_file"]),
        ("channel", "staging"),
        ("bridge_port", 123),
    ):
        altered = [dict(entry) for entry in entries]
        altered[1][field] = replacement
        configure(altered)
        with pytest.raises(ValueError):
            configured_worker_bridge_environment()

    for changed in (dict(entries[1], bridge_address="0.0.0.0"), dict(entries[1], repository="bad\nowner/repo"), {key: value for key, value in entries[1].items() if key != "channel"}):
        configure([entries[0], changed, entries[2]])
        with pytest.raises(ValueError):
            configured_worker_bridge_environment()

    configure(entries)
    monkeypatch.setenv("AUTO_CODER_BETA_BRIDGE_ADDRESS", "10.31.2.12")
    with pytest.raises(ValueError, match="legacy"):
        configured_worker_bridge_environment()


def test_real_http_signature_replay_identity_and_wrong_generation(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    supervisor = _supervisor(tmp_path)
    key = os.urandom(48)
    listener, client = _bridge(supervisor, key)
    try:
        result = client.inspect_supervisor()
        assert result.result_code == "OK"
        assert result.data is not None and result.data["status"] == "UNKNOWN"
        assert client.supervisor_generation == supervisor.incarnation
        assert client.observe_worker().result_code == "UNAVAILABLE"
        assert _raw(client, "/v1/supervisor")[0] == 200
        assert _raw(client, "/v1/supervisor", headers={"X-AC-Version": "2"})[0] == 401
        assert _raw(client, "/v1/supervisor", timestamp=str(int(time.time()) - 1000))[0] == 401

        wrong = WorkerNetworkClient(WorkerEndpointConfig("release-worker", "release", "fixture/release", "127.0.0.1", client.config.port, key))
        assert wrong.inspect_supervisor().result_code == "UNKNOWN"
        assert WorkerNetworkClient(WorkerEndpointConfig("beta-worker", "beta", "fixture/beta", "127.0.0.1", client.config.port, os.urandom(48))).inspect_supervisor().result_code == "UNKNOWN"

        nonce, request_id = uuid.uuid4().hex, uuid.uuid4().hex
        timestamp = str(int(time.time()))
        headers = {
            "X-AC-Version": "1",
            "X-AC-Instance": "beta-worker",
            "X-AC-Supervisor-Generation": supervisor.incarnation,
            "X-AC-Timestamp": timestamp,
            "X-AC-Nonce": nonce,
            "X-AC-Request-Id": request_id,
            "X-AC-Signature": request_mac(key, method="GET", target="/v1/supervisor", instance="beta-worker", generation=supervisor.incarnation, timestamp=timestamp, nonce=nonce, request_id=request_id, body=b""),
        }
        statuses = []
        for _ in range(2):
            connection = http.client.HTTPConnection("127.0.0.1", client.config.port, timeout=5)
            try:
                connection.request("GET", "/v1/supervisor", headers=headers)
                response = connection.getresponse()
                statuses.append(response.status)
                response.read()
            finally:
                connection.close()
        assert statuses == [200, 401]
        client.supervisor_generation = "stale-supervisor"
        assert client._call("GET", "/v1/worker-operations/nonexistent").result_code == "UNKNOWN"
        assert client.inspect_supervisor().result_code == "OK"
    finally:
        listener.close()


def test_authenticated_log_envelope_budget_keeps_real_worker_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _use_real_commands: None, _use_real_sleep: None) -> None:
    monkeypatch.setenv("AUTO_CODER_TEST_SEEDED_LOGS", "500")
    monkeypatch.setenv("AUTO_CODER_TEST_OMITTED_LOGS", "3")
    encoded_responses: list[bytes] = []
    original_read = http.client.HTTPResponse.read

    def record_encoded_response(response: http.client.HTTPResponse, amount: int | None = None) -> bytes:
        raw = original_read(response, amount)
        encoded_responses.append(raw)
        return raw

    monkeypatch.setattr(http.client.HTTPResponse, "read", record_encoded_response)
    supervisor = _supervisor(tmp_path)
    supervisor.config = replace(
        supervisor.config,
        instance_id="i" * 200,
        repository="owner/" + "r" * 194,
    )
    listener, client = _bridge(supervisor, os.urandom(48))
    worker_pid = None
    try:
        client.inspect_supervisor()
        started = supervisor.apply({"operation_id": "start-budget-worker", "operation": "START"})
        worker_pid = started["worker"]["pid"]
        result = None
        for _ in range(100):
            candidate = client.diagnostics("logs", {"limit": "500"})
            if candidate.result_code == "OK":
                result = candidate
                break
            threading.Event().wait(0.05)
        assert result is not None and result.http_status == 200 and result.data is not None
        assert result.data["result"] == "events"
        assert result.data["response"]["truncated"] is True
        assert result.data["events"][-1]["sequence"] == 500
        assert "fixture-secret" not in json.dumps(result.data)

        # A one-record page is not over-fitted merely because the private
        # transport reserves its envelope; it is the same newest source record.
        small = client.diagnostics("logs", {"limit": "1"})
        assert small.result_code == "OK" and small.data is not None
        assert small.data["events"] == [result.data["events"][-1]]

        run_id = result.data["process_run_id"]
        pages = []
        params = {"after_sequence": "0", "process_run_id": run_id, "limit": "500"}
        while True:
            page_result = client.diagnostics("logs", params)
            assert page_result.result_code == "OK" and page_result.data is not None
            page = page_result.data
            pages.append(page)
            if not page["has_more"]:
                break
            params = {"cursor": page["next_cursor"], "limit": "500"}
        delivered = [event["sequence"] for page in pages for event in page["events"]]
        assert delivered == list(range(1, 501))
        assert pages[-1]["omissions"] == [{"reason": "identity_unrepresentable", "count": 3, "first_sequence": 501, "last_sequence": 503}]
        assert pages[-1]["next_after_sequence"] == 503 and pages[-1]["has_more"] is False
        for previous, following in zip(pages, pages[1:]):
            assert previous["next_after_sequence"] == previous["events"][-1]["sequence"]
            assert following["after_sequence"] == previous["next_after_sequence"]

        omitted_result = client.diagnostics("logs", {"after_sequence": "500", "process_run_id": run_id, "limit": "1"})
        assert omitted_result.result_code == "OK" and omitted_result.data is not None
        assert omitted_result.data["result"] == "omitted_only" and omitted_result.data["events"] == []
        assert omitted_result.data["omissions"] == pages[-1]["omissions"]
        assert omitted_result.data["next_after_sequence"] == 503 and omitted_result.data["has_more"] is False

        no_match = client.diagnostics("logs", {"item_type": "pr", "item_number": "999"})
        assert no_match.result_code == "OK" and no_match.data is not None
        assert no_match.data["result"] == "no_retained_match" and no_match.data["events"] == []
        changed = client.diagnostics("logs", {"after_sequence": "0", "process_run_id": "stale-run"})
        assert changed.http_status == 409 and changed.data is not None
        assert changed.data["error"]["code"] == "process_run_changed"

        # Reproduce the old source-only budgeting: the otherwise valid page is
        # replaced by UNAVAILABLE once its unreserved envelope crosses the cap.
        with patch.object(_BridgeHandler, "_response_data_budget", return_value=MAX_RESPONSE_BYTES):
            prior_behavior = client.diagnostics("logs", {"limit": "500"})
        assert prior_behavior.http_status == 503 and prior_behavior.result_code == "UNAVAILABLE"

        invalid_signature = _raw(
            client,
            "/v1/diagnostics/logs?limit=1",
            headers={
                "X-AC-Worker-Process-Run-Id": client.worker_process_run_id or "",
                "X-AC-Worker-Deployment-Generation": client.worker_deployment_generation or "",
            },
        )
        assert invalid_signature[0] == 401

        private_envelopes = []
        for raw in encoded_responses:
            try:
                envelope = json.loads(raw)
            except (TypeError, ValueError, UnicodeDecodeError):
                continue
            if isinstance(envelope, dict) and envelope.get("schema_version") == 1 and envelope.get("instance_id") == client.config.instance_id:
                private_envelopes.append((raw, envelope))
        successful = [(raw, envelope) for raw, envelope in private_envelopes if envelope.get("result_code") == "OK"]
        assert successful and all(len(raw) <= MAX_RESPONSE_BYTES for raw, _ in successful)
        assert any(envelope.get("data", {}).get("result") == "omitted_only" for _, envelope in successful)
    finally:
        if worker_pid is not None:
            (tmp_path / "fixture-release").write_text("release")
            try:
                os.kill(worker_pid, 15)
            except ProcessLookupError:
                pass
        listener.close()


def test_private_incremental_retention_gap_remains_typed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _use_real_commands: None, _use_real_sleep: None) -> None:
    monkeypatch.setenv("AUTO_CODER_TEST_SEEDED_LOGS", "4005")
    monkeypatch.setenv("AUTO_CODER_TEST_SEEDED_LOG_SIZE", "1")
    supervisor = _supervisor(tmp_path)
    listener, client = _bridge(supervisor, os.urandom(48))
    worker_pid = None
    try:
        client.inspect_supervisor()
        started = supervisor.apply({"operation_id": "start-gap-worker", "operation": "START"})
        worker_pid = started["worker"]["pid"]
        recent = None
        for _ in range(100):
            candidate = client.diagnostics("logs", {"limit": "1"})
            if candidate.result_code == "OK":
                recent = candidate
                break
            threading.Event().wait(0.05)
        assert recent is not None and recent.data is not None
        gap = client.diagnostics("logs", {"after_sequence": "0", "process_run_id": recent.data["process_run_id"]})
        assert gap.http_status == 409 and gap.result_code == "CONFLICT" and gap.data is not None
        assert gap.data["error"]["code"] == "retention_gap"
        assert "events" not in gap.data and "next_cursor" not in gap.data
    finally:
        if worker_pid is not None:
            (tmp_path / "fixture-release").write_text("release")
            try:
                os.kill(worker_pid, 15)
            except ProcessLookupError:
                pass
        listener.close()


def test_worker_lifecycle_live_uds_loss_recovery_and_stopped_observation(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    supervisor = _supervisor(tmp_path)
    listener, client = _bridge(supervisor, os.urandom(48))
    worker_pid = None
    try:
        client.inspect_supervisor()
        started = supervisor.apply({"operation_id": "start-worker", "operation": "START"})
        assert started["status"] == "RUNNING"
        worker_pid = started["worker"]["pid"]
        observation = None
        for _ in range(100):
            result = client.observe_worker("nonce-bridge-acceptance")
            if result.result_code == "OK":
                observation = result.data
                break
            threading.Event().wait(0.05)
        assert observation is not None
        seen = observation["observation"]
        assert seen["nonce"] == "nonce-bridge-acceptance"
        assert seen["process_run_id"]
        assert seen["deployment_generation"] == started["worker"]["deployment_generation"]
        escaped_nonce = client.observe_worker("nonce with & separator")
        assert escaped_nonce.result_code == "OK"
        assert escaped_nonce.data is not None
        assert escaped_nonce.data["observation"]["nonce"] == "nonce with & separator"
        assert observation["binding_status"] == "UNAVAILABLE"  # Bootstrap has no staged READY.
        assert observation["runtime_binding"] is None

        fresh = client.inspect_supervisor()
        assert fresh.data is not None and fresh.data["status"] == "RUNNING"
        assert "interpreter_path" not in json.dumps(fresh.data)
        assert "environment_path" not in json.dumps(fresh.data)
        # The upstream reevaluation UDS producer accepts namespaced IDs; its
        # test engine has no reevaluation sink, so forwarding yields 503 rather
        # than a transport-level 422 for a valid existing protocol identity.
        forwarded = client.accept_reevaluation(
            "management:2602:1",
            process_run_id=seen["process_run_id"],
            deployment_generation=seen["deployment_generation"],
            target_type="issue",
            number=2611,
        )
        assert forwarded.result_code == "UNAVAILABLE"
        assert client.read_reevaluation("management:2602:1").result_code == "UNAVAILABLE"
        with pytest.raises(ValueError, match="reevaluation operation"):
            client.read_reevaluation("management/invalid")
        client.worker_process_run_id = "stale-process-run"
        assert client.diagnostics("status").result_code == "CONFLICT"
        client.inspect_supervisor()

        generation = seen["deployment_generation"]
        run_id = seen["process_run_id"]
        assert client.dispatch_worker_operation("bad-stop", "REQUEST_GRACEFUL_STOP", process_run_id=run_id, deployment_generation="stale-generation", selected_runtime_id="bootstrap").result_code == "CONFLICT"
        accepted = client.dispatch_worker_operation("held-stop", "REQUEST_GRACEFUL_STOP", process_run_id=run_id, deployment_generation=generation, selected_runtime_id="bootstrap")
        assert accepted.result_code == "DRAINING"
        assert (tmp_path / "fixture-draining").exists() or client.read_worker_operation("held-stop").result_code == "DRAINING"
        assert client.read_worker_operation("held-stop").result_code == "DRAINING"
        assert client.dispatch_worker_operation("held-stop", "START", process_run_id=run_id, deployment_generation=generation, selected_runtime_id="bootstrap").result_code == "CONFLICT"

        (tmp_path / "fixture-release").write_text("release")
        for _ in range(100):
            if client.read_worker_operation("held-stop").result_code == "STOPPED":
                break
            threading.Event().wait(0.05)
        else:
            pytest.fail("real child did not gracefully finish")
        state = client.inspect_supervisor()
        assert state.data is not None and state.data["status"] == "STOPPED"
        assert client.observe_worker().result_code == "UNAVAILABLE"
        assert client.read_worker_operation("held-stop").result_code == "STOPPED"
        assert client.read_worker_operation("unknown-operation").result_code == "NOT_FOUND"
    finally:
        if worker_pid is not None and supervisor.child is not None and supervisor.child.poll() is None:
            supervisor.child.terminate()
            supervisor.child.wait(timeout=5)
        listener.close()


def test_observation_keeps_signed_worker_generation_across_authentication_dispatch_race(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    supervisor = _supervisor(tmp_path)
    listener, client = _bridge(supervisor, os.urandom(48))
    release = threading.Event()
    entered = threading.Event()
    original_dispatch = _BridgeHandler._dispatch
    try:
        started = supervisor.apply({"operation_id": "race-first-start", "operation": "START"})
        assert started["status"] == "RUNNING"
        first = None
        for _ in range(100):
            inspected = client.inspect_supervisor()
            if inspected.data is not None and isinstance(inspected.data.get("worker"), dict) and inspected.data["worker"].get("process_run_id"):
                first = inspected.data["worker"]
                break
            time.sleep(0.02)
        assert first is not None

        def pause_after_authentication(handler: _BridgeHandler, method: str, body: bytes):
            if handler.path.startswith("/v1/worker-observation?"):
                entered.set()
                assert release.wait(timeout=8), "observation dispatch barrier was not released"
            return original_dispatch(handler, method, body)

        with patch.object(_BridgeHandler, "_dispatch", pause_after_authentication), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.observe_worker, "signed-first-run")
            assert entered.wait(timeout=5)
            try:
                stop = supervisor.apply({"operation_id": "race-first-stop", "operation": "REQUEST_GRACEFUL_STOP", "expected_process_run_id": first["process_run_id"], "expected_generation": first["deployment_generation"]})
                assert stop["status"] in {"DRAINING", "STOPPED"}
                (tmp_path / "fixture-release").write_text("release")
                deadline = time.monotonic() + 3
                while supervisor.inspect()["status"] != "STOPPED" and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert supervisor.inspect()["status"] == "STOPPED"
                assert supervisor.read_operation("race-first-stop")["status"] == "STOPPED"
                successor = supervisor.apply({"operation_id": "race-second-start", "operation": "START"})
                assert successor["status"] == "RUNNING"
                assert successor["worker"]["deployment_generation"] != first["deployment_generation"]
                assert supervisor.inspect()["worker"]["deployment_generation"] != first["deployment_generation"]
            finally:
                release.set()
            stale = pending.result(timeout=5)
            assert stale.result_code == "CONFLICT"
            assert stale.http_status == 409
        for _ in range(100):
            assert client.inspect_supervisor().result_code == "OK"
            if client.observe_worker("new-run-observation").result_code == "OK":
                break
            time.sleep(0.02)
        else:
            pytest.fail("new worker did not expose its own real observation")
    finally:
        release.set()
        if supervisor.child is not None and supervisor.child.poll() is None:
            supervisor.child.terminate()
            supervisor.child.wait(timeout=5)
        listener.close()


def _wait_for_ready_socket(supervisor):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        worker = supervisor.ready_worker()
        if worker and supervisor._observation(worker):
            return
        time.sleep(0.04)
    pytest.fail("worker socket not available")


@contextmanager
def _live_ready(tmp_path, monkeypatch, name, registry, *, target_id=None, repository=None):
    """Keep the actual PID-owned UDS and signed HTTP inside a loopback fixture."""
    root = tmp_path / name
    supervisor = _supervisor(root)
    repository = repository or "fixture/" + name
    supervisor.config = replace(supervisor.config, instance_id="beta-" + name, repository=repository)
    listener, client = _bridge(supervisor, os.urandom(48))
    db = root / "invalidations.sqlite3"
    target = target_id or "target-" + uuid.uuid4().hex
    client.config = replace(client.config, target_id=target)
    registry[target] = client.config
    monkeypatch.setattr("auto_coder.management.worker_network_client.configured_worker_registry", lambda: registry)
    monkeypatch.setenv("AUTO_CODER_CI_READY_ENABLED", "1")
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(db))
    try:
        first = publish_ready(db, repository, 1, "1" * 40)
        assert supervisor.apply({"operation_id": "ready-start", "operation": "START"})["status"] == "RUNNING"
        _wait_for_ready_socket(supervisor)
        yield supervisor, client, CIReadyRelay(target), db, first
    finally:
        (root / "fixture-release").write_text("release")
        if supervisor.child is not None and supervisor.child.poll() is None:
            supervisor.child.terminate()
            supervisor.child.wait(timeout=10)
        listener.close()


@pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")
def test_readiness_retains_exact_page_after_response_loss_and_fences_only_invalidated_pr(tmp_path, monkeypatch):
    with _live_ready(tmp_path, monkeypatch, "a", {}) as (supervisor, client, relay, db, first):
        state = supervisor.store.path.read_bytes()
        # No scheduler, operation or inspection can install a run identity for these reads.
        assert supervisor.store.read()["worker"]["process_run_id"] is None
        observed = []
        original = supervisor.worker_http

        def record(worker, method, target, body=b"", headers=None):
            observed.append((method, target.split("?")[0], set(headers or {}), body))
            return original(worker, method, target, body, headers)

        monkeypatch.setattr(supervisor, "worker_http", record)
        for target in ("https://other.invalid", "fixture/a", "unknown"):
            with pytest.raises(ReadyUnavailable):
                CIReadyRelay(target).watermark()
        assert not observed
        start = relay.watermark()
        assert start == ReadyPage(start.source_id, 1, ())
        assert len(observed) == 3
        for invalid in (dict(after=False), dict(after=-1), dict(after=0, limit=51), dict(after=0, wait_ms=1001)):
            with pytest.raises(ReadyUnavailable):
                relay.read(start.source_id, **invalid)
        with pytest.raises(ReadyUnavailable):
            relay.current(start.source_id, replace(first, repository="other/repo"))
        assert len(observed) == 3
        events = tuple(publish_ready(db, first.repository, n, f"{n:040x}") for n in (2, 3, 4))

        def database():
            return [path.read_bytes() for path in (db, db.with_name(db.name + "-wal")) if path.exists()]

        retained = database()
        page = relay.read(start.source_id, start.watermark, limit=2)
        assert page == ReadyPage(start.source_id, 4, events[:2])
        cursor = tmp_path / "committed"
        cursor.write_text(str(page.events[-1].sequence))

        original_send = _BridgeHandler._send
        lost = []

        def lose_answer(handler, status, code, data=None, **kwargs):
            if handler.path.startswith(READY_PATH + "?operation=read") and status == 200:
                lost.append(data["events"][0]["event_id"])
                return
            return original_send(handler, status, code, data, **kwargs)

        with patch.object(_BridgeHandler, "_send", lose_answer), pytest.raises(ReadyUnavailable):
            relay.read(start.source_id, int(cursor.read_text()), limit=2)
        assert lost == [events[-1].event_id]
        restarted = CIReadyRelay(relay.target_id)
        assert restarted.read(start.source_id, int(cursor.read_text()), limit=2) == ReadyPage(start.source_id, 4, events[-1:])
        assert restarted.read(start.source_id, 4, wait_ms=10) == ReadyPage(start.source_id, 4, ())
        assert restarted.current(start.source_id, events[0]) is True
        with pytest.raises(ReadyUnavailable):
            restarted.current(start.source_id, replace(events[0], event_id=events[-1].event_id))
        with pytest.raises(ReadyUnavailable):
            restarted.read(start.source_id, 5)
        assert database() == retained
        queue = DurableInvalidationQueue(db)
        try:
            seen = []

            def fence_on_return(handler, status, code, data=None, **kwargs):
                if handler.path.startswith(READY_PATH + "?operation=current") and status == 200:
                    seen.append(data["current"])
                    if len(seen) == 1:
                        assert queue.invalidate(EntityIdentity(first.repository, "pr", events[0].pr_number))
                return original_send(handler, status, code, data, **kwargs)

            with patch.object(_BridgeHandler, "_send", fence_on_return):
                assert restarted.current(start.source_id, events[0]) is False
            assert seen == [True, False]
            assert restarted.current(start.source_id, events[1]) is True
            assert restarted.read(start.source_id, 1).events == events
        finally:
            queue._connection.close()
        assert supervisor.store.path.read_bytes() == state
        assert all(row == ("GET", READY_PATH, {"Auto-Coder-Ready-Request-Id", "Auto-Coder-Ready-Process-Run-Id", "Auto-Coder-Ready-Deployment-Generation"}, b"") for row in observed)
        assert _raw(client, READY_BIND, headers={"X-AC-Signature": "0" * 64})[0] == 401
        assert _raw(client, READY_PATH + "?operation=watermark")[0] == 409
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute("DELETE FROM ci_ready_events WHERE sequence=?", (2,))
        # Even a reader asking for an intact tail cannot skip a retention gap.
        with pytest.raises(ReadyUnavailable):
            restarted.read(start.source_id, 3)
        with pytest.raises(ReadyUnavailable):
            restarted.current(start.source_id, events[-1])


@pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")
def test_readiness_signed_frames_refuse_replay_forgery_truncation_and_unknown_versions(tmp_path, monkeypatch):
    registry = {}
    with _live_ready(tmp_path, monkeypatch, "a", registry) as (supervisor, client, relay, db, first):
        source = relay.watermark().source_id
        frames = []
        sign = signed_bridge.response_mac

        def capture(key, **fields):
            signature = sign(key, **fields)
            payload = json.loads(fields["body"])
            if payload["data"]["operation"] == "read":
                frames.append((fields["body"], signature))
            return signature

        with patch.object(signed_bridge, "response_mac", capture):
            assert relay.read(source, 0).events == (first,)
        (saved,) = frames
        original = _BridgeHandler._send
        fault = ""

        def corrupt(handler, status, code, data=None, **kwargs):
            if handler.path.startswith(READY_PATH + "?operation=read"):
                if fault == "gap":
                    return original(handler, status, code, dict(data, events=[]), **kwargs)
                if fault == "foreign":
                    return original(handler, status, code, dict(data, channel="release"), **kwargs)
                if fault == "old_supervisor":
                    return original(handler, 404, "NOT_FOUND", None, **kwargs)
                if fault == "new_incarnation":
                    supervisor.incarnation = uuid.uuid4().hex
                    return original(handler, status, code, data, **kwargs)
                if fault == "rebound":
                    registry[relay.target_id] = replace(client.config, secret_file=tmp_path / "replacement")
                    return original(handler, status, code, data, **kwargs)
                raw, signature = saved
                if fault == "tampered":
                    raw = raw.replace(first.head_sha.encode(), b"c" * 40)
                handler.send_response(200)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(raw)))
                handler.send_header("X-AC-Response-Signature", signature)
                handler.end_headers()
                handler.wfile.write(raw[:-1] if fault == "truncated" else raw)
                return
            return original(handler, status, code, data, **kwargs)

        with patch.object(_BridgeHandler, "_send", corrupt):
            for fault in ("replay", "tampered", "truncated", "foreign", "gap", "old_supervisor", "new_incarnation", "rebound"):
                with pytest.raises(ReadyUnavailable):
                    relay.read(source, 0)
        with pytest.raises(ReadyUnavailable):
            relay.read(source, 0)
        registry[relay.target_id] = client.config
        with patch.object(supervisor, "worker_http", return_value=(404, {"detail": "Not Found"})), pytest.raises(ReadyUnavailable):
            relay.read(source, 0)
        with patch.object(signed_bridge, "response_mac", return_value="0" * 64), pytest.raises(ReadyUnavailable):
            relay.read(source, 0)
        old_clock = SimpleNamespace(now=lambda _: datetime.fromtimestamp(time.time() - 120, timezone.utc))
        with patch.object(signed_bridge, "datetime", old_clock), pytest.raises(ReadyUnavailable):
            relay.read(source, 0)
        with ThreadPoolExecutor(max_workers=4) as callers:
            pages = list(callers.map(lambda _: CIReadyRelay(relay.target_id).read(source, 0), range(4)))
        assert [page.events for page in pages] == [(first,)] * 4

        # Idle socket timeouts alone could hold this signed read indefinitely.
        sent = threading.Event()

        def trickle(handler, status, code, data=None, **kwargs):
            handler.send_response(200)
            handler.send_header("Content-Length", "100")
            handler.end_headers()
            try:
                for _ in range(100):
                    handler.wfile.write(b"x")
                    sent.set()
                    time.sleep(0.04)
            except OSError:
                pass

        with patch.object(_BridgeHandler, "_send", trickle):
            began = time.monotonic()
            with pytest.raises(ReadyUnavailable):
                client.ready_operation(ReadyQuery("bind"), deadline=began + 0.5)
            assert sent.is_set() and time.monotonic() - began < 2


@pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")
def test_readiness_rechecks_empty_read_across_replacement_and_isolates_same_channel(tmp_path, monkeypatch):
    registry = {}
    with _live_ready(tmp_path, monkeypatch, "a", registry) as (supervisor, client, relay, db, first), _live_ready(tmp_path, monkeypatch, "b", registry) as (_, peer, other, _, second):
        source = relay.watermark().source_id
        other_source = other.watermark().source_id
        assert source != other_source
        for target, cursor in ((relay, other_source), (other, source)):
            with pytest.raises(ReadyUnavailable):
                target.read(cursor, 0)
        entered, release = threading.Event(), threading.Event()
        original = supervisor.worker_http

        def held(worker, method, target, body=b"", headers=None):
            result = original(worker, method, target, body, headers)
            if target.startswith(READY_PATH + "?operation=read"):
                assert result is not None and result[0] == 200 and result[1]["events"] == []
                entered.set()
                assert release.wait(6)
            return result

        monkeypatch.setattr(supervisor, "worker_http", held)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(relay.read, source, 1)
            try:
                assert entered.wait(timeout=5)
                # The blocked slot belongs to readiness alone. Neither this
                # worker's status/stop nor the other beta worker depends on it.
                with pytest.raises(ReadyUnavailable):
                    client.ready_operation(ReadyQuery("bind"), deadline=time.monotonic() + 2)
                assert other.read(other_source, 0).events == (second,)
                assert other.current(other_source, second)
                inspection = client.inspect_supervisor()
                assert inspection.result_code == "OK"
                child = inspection.data["worker"]
                stop = supervisor.apply({"operation_id": "ready-stop", "operation": "REQUEST_GRACEFUL_STOP", "expected_process_run_id": child["process_run_id"], "expected_generation": child["deployment_generation"]})
                assert stop["status"] in {"DRAINING", "STOPPED"}
                (tmp_path / "a" / "fixture-release").write_text("release")
                supervisor.child.wait(timeout=3)
                assert supervisor.inspect()["status"] == "STOPPED"
                assert supervisor.read_operation("ready-stop")["status"] == "STOPPED"
                monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(db))
                restart = supervisor.apply({"operation_id": "ready-restart", "operation": "START"})
                assert restart["status"] == "RUNNING"
                assert restart["worker"]["deployment_generation"] != child["deployment_generation"]
            finally:
                release.set()
            with pytest.raises(ReadyUnavailable):
                pending.result(timeout=5)
        monkeypatch.setattr(supervisor, "worker_http", original)
        _wait_for_ready_socket(supervisor)
        assert CIReadyRelay(relay.target_id).read(source, 0).events == (first,)
        assert peer.inspect_supervisor().data["status"] == "RUNNING"


def test_async_stage_operation_has_one_intent_and_only_producer_ready_evidence(tmp_path: Path, _use_real_commands: None, _use_real_sleep: None) -> None:
    supervisor = _supervisor(tmp_path)
    listener, client = _bridge(supervisor, os.urandom(48))
    source_sha = "a" * 40
    entered, release = threading.Event(), threading.Event()
    receipt = ReadyReceipt(
        schema_version=1,
        source_sha=source_sha,
        resolved_commit=source_sha,
        environment_path="/private/installed/venv",
        interpreter_path="/private/installed/venv/bin/python",
        distribution_version="1.0",
        lock_sha256="b" * 64,
        attempt_id="prepared-attempt",
        runtime_profile="python-3.12",
        installed_runtime_id="c" * 32,
        content_identity="d" * 64,
        installed_provenance=InstalledProvenance(source_sha, "1.0"),
        installed_at="2026-10-27T00:00:00Z",
    )

    class ControlledPreparer:
        def prepare(self, intent):
            assert intent.source_sha == source_sha
            assert entered.set() is None
            assert release.wait(timeout=5)
            return PreparedEnvironment(replace(receipt, attempt_id=intent.attempt_id))

    try:
        client.inspect_supervisor()
        with patch.object(supervisor, "_version_preparer", return_value=ControlledPreparer()):
            accepted = client.prepare_version("prepare-1", source_sha)
            assert accepted.result_code == "IN_PROGRESS"
            assert entered.wait(timeout=5)
            assert client.read_preparation("prepare-1").result_code == "IN_PROGRESS"
            assert client.prepare_version("prepare-1", "e" * 40).result_code == "CONFLICT"
            assert client.prepare_version("prepare-2", source_sha).result_code == "CONFLICT"
            assert client.prepare_version("prepare-3", "branch/main").result_code == "UNSUPPORTED"
            assert client._call("POST", "/v1/worker-version-preparations", {"operation_id": "bad-fields", "source_sha": source_sha, "command": "anything"}).result_code == "UNSUPPORTED"
            release.set()
            for _ in range(100):
                ready = client.read_preparation("prepare-1")
                if ready.result_code == "READY":
                    break
                threading.Event().wait(0.05)
            else:
                pytest.fail("no terminal stage receipt")
            assert ready.data is not None
            assert ready.data["source_sha"] == source_sha
            assert ready.data["content_identity"] == receipt.content_identity
            assert ready.data["lock_sha256"] == receipt.lock_sha256
            assert ready.data["operation_id"] == "prepare-1"
            assert "/private/" not in json.dumps(ready.data)
            assert client.prepare_version("prepare-1", source_sha).result_code == "READY"
            assert WorkerSupervisor(supervisor.config).read_preparation("prepare-1")["status"] == "READY"
    finally:
        release.set()
        listener.close()


@pytest.mark.parametrize("mismatch", [None, "beta", "run", "generation", "runtime", "exited"])
def test_signed_reboot_route_requires_exact_live_release_candidate(tmp_path: Path, mismatch) -> None:
    """Real signed HTTP with a controlled Supervisor inspection, not host acceptance."""
    supervisor = _supervisor(tmp_path, "beta" if mismatch == "beta" else "release")
    state = supervisor.store.read()
    state["selected_runtime_id"] = "preparedNew"
    supervisor.store.write(state)
    worker = {"process_run_id": None, "deployment_generation": "candidate-generation", "runtime_id": "preparedNew"}
    inspection = {"supervisor_incarnation": supervisor.incarnation, "status": "RUNNING", "alive": mismatch != "exited", "worker": worker, "selected_runtime_id": "preparedNew"}
    listener, client = _bridge(supervisor, os.urandom(48))
    try:
        with patch.object(supervisor, "inspect", return_value=inspection), patch.object(supervisor, "apply", return_value={"status": "RESTARTING"}) as apply:
            assert client.inspect_supervisor().result_code == "OK"
            result = client.dispatch_worker_operation(
                "original-reboot",
                "RECOVER_PREVIOUS_REBOOT",
                process_run_id="different-run" if mismatch == "run" else None,
                deployment_generation="different-generation" if mismatch == "generation" else "candidate-generation",
                selected_runtime_id="different-runtime" if mismatch == "runtime" else "preparedNew",
                runtime_id="preparedOld",
            )
            if mismatch is not None:
                assert result.result_code == "CONFLICT"
                apply.assert_not_called()
            else:
                assert result.result_code == "RESTARTING"
                apply.assert_called_once_with(
                    {
                        "operation_id": "original-reboot",
                        "operation": "RECOVER_PREVIOUS_REBOOT",
                        "expected_supervisor_incarnation": supervisor.incarnation,
                        "expected_process_run_id": None,
                        "expected_generation": "candidate-generation",
                        "expected_runtime_id": "preparedNew",
                        "runtime_id": "preparedOld",
                    }
                )
    finally:
        listener.close()
