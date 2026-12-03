"""Scoped Release activation, native verification and credential-free private routes."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from auto_coder.issue_guidance_correction import PATH, CorrectionQueue, digest
from auto_coder.release_maintenance import GuidanceAuthorization, authorize, control
from auto_coder.release_maintenance_worker import ReleaseMaintenanceBridge
from auto_coder.worker_management_bridge import BridgeIdentity
from auto_coder.worker_supervisor import WorkerSupervisor
from auto_coder.worker_supervisor_store import exclusive_runtime_owner
from tests.fixtures.maintenance_runtime import stage_runtime
from tests.test_issue_guidance_correction import BODY, Effects
from tests.test_legacy_release_recovery import STOP, arguments, legacy  # noqa: F401
from tests.test_worker_supervisor import request

pytestmark = pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")


@pytest.fixture
def faithful(legacy, monkeypatch):
    supervisor, state = legacy
    for index, record in enumerate(state["operations"].values(), 1):
        record["digest"] = WorkerSupervisor._digest(record["request"])
        record["effect_generation"] = str(index) * 32
    state["worker"]["binding_status"] = "UNAVAILABLE"
    state["operations"][STOP]["result"]["worker"]["binding_status"] = "UNAVAILABLE"
    supervisor.store.write(state)
    monkeypatch.setenv("AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION", "1")
    authorization = GuidanceAuthorization("a" * 32, "b" * 64, 2971, digest(BODY), digest("bounded guidance finding"), int(time.time()) + 600)
    return supervisor, state, authorization


def local_request(supervisor, operation, operation_id, state=None):
    current = state or supervisor.store.read()
    worker = current.get("worker") or {}
    return {"operation": operation, "operation_id": operation_id, "expected_supervisor_incarnation": supervisor.incarnation, "expected_generation": worker.get("deployment_generation"), "expected_process_run_id": worker.get("process_run_id"), "expected_runtime_id": current["selected_runtime_id"]}


def activate(faithful):
    supervisor, original, authorization = faithful
    runtime_id, ready = stage_runtime(supervisor.config.runtime_root)
    raw = supervisor.store.path.read_bytes()
    parameters = arguments(supervisor, original)
    result = authorize(supervisor, parameters, authorization, runtime_id)
    assert result == {"status": "MAINTENANCE_AUTHORIZED", "automation_suspended": True}
    return supervisor, original, authorization, parameters, runtime_id, ready, raw


def test_authorization_retains_exact_unknowns_and_fences_all_normal_operations(faithful):
    supervisor, original, authorization, parameters, runtime_id, _, raw = activate(faithful)
    stored = supervisor.store.read()
    assert stored["operations"] == original["operations"]
    assert stored["legacy_maintenance"]["retired_worker"] == original["worker"]
    assert stored["worker"] is None
    assert stored["stop_verified"] is False
    assert stored["stopped"] is False
    assert (supervisor.store.path.parent / "legacy-prepared-authorized-preparation" / "journal.bin").read_bytes() == raw
    assert authorize(supervisor, parameters, authorization, runtime_id)["status"] == "MAINTENANCE_AUTHORIZED"
    assert supervisor.read_operation(STOP)["status"] == "UNKNOWN"
    assert supervisor.store.read()["operations"] == original["operations"]
    for operation in ("START", "RESTART_WORKER", "RECOVER_PREVIOUS", "RECONCILE_STARTUP_FAILURE", "REQUEST_GRACEFUL_STOP"):
        payload = {"operation": operation, "operation_id": "ordinary"}
        if operation == "RECONCILE_STARTUP_FAILURE":
            payload["launch_operation_id"] = "bootstrap-initial-start"
        assert supervisor.apply(payload)["status"] == "NEEDS_ATTENTION"
    assert WorkerSupervisor._unresolved(stored, "any-new-start") is True


@pytest.mark.parametrize("damage", ["unrelated", "missing-digest", "missing-effect", "changed-stop", "typed-proof", "expired", "bootstrap", "disabled", "runtime-changed"])
def test_activation_refuses_unsupported_or_unauthorized_state(faithful, damage, monkeypatch):
    supervisor, state, authorization = faithful
    runtime_id, ready = stage_runtime(supervisor.config.runtime_root)
    if damage == "unrelated":
        state["operations"]["other"] = {"result": {"status": "UNKNOWN"}}
    elif damage in {"missing-digest", "missing-effect"}:
        state["operations"][STOP].pop("digest" if damage == "missing-digest" else "effect_generation")
    elif damage == "changed-stop":
        state["operations"][STOP]["result"]["worker"]["start_token"] = "0"
    elif damage == "typed-proof":
        state["operations"]["bootstrap-initial-start"]["startup_binding"] = {}
    elif damage == "expired":
        authorization = replace(authorization, expires_at=1)
    elif damage == "bootstrap":
        runtime_id = "bootstrap"
    elif damage == "disabled":
        monkeypatch.delenv("AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION")
    elif damage == "runtime-changed":
        (ready.parent / "source" / "uv.lock").write_text("changed")
    supervisor.store.write(state)
    raw = supervisor.store.path.read_bytes()
    with pytest.raises(ValueError):
        authorize(supervisor, arguments(supervisor, state), authorization, runtime_id)
    assert supervisor.store.path.read_bytes() == raw


def test_transition_lock_excludes_activation(faithful):
    import fcntl

    supervisor, state, authorization = faithful
    path = supervisor.store.path.parent / "worker-transition.lock"
    with path.open("w") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="already owned"):
            with exclusive_runtime_owner(path.parent):
                raise AssertionError("contender admitted")


def test_scoped_production_bridge_preserves_native_proposal_publish_and_unknown(faithful):
    supervisor, state, authorization = faithful
    effects = Effects()
    root = supervisor.config.runtime_root
    global_journal = root / "issue-guidance-corrections.sqlite3"
    global_journal.write_bytes(b"unresolved global guidance journal")
    identity = BridgeIdentity(supervisor.config.repository, "release", "new-generation", root / "management.sock", root, "fixture")
    bridge = ReleaseMaintenanceBridge(identity, None, authorization)
    bridge.issue_guidance.queue = CorrectionQueue(bridge.guidance_root, effects.fetch, effects.write, effects.generate, bridge.issue_guidance._can_write)
    run = bridge.artifact.process_run_id
    payload = {
        "operation_id": authorization.operation_id,
        "number": authorization.issue_number,
        "expected_body_sha256": authorization.expected_body_sha256,
        "findings": "bounded guidance finding",
        "expires_at": int(time.time()) + 60,
        "repository": identity.repository,
        "channel": "release",
        "expected_process_run_id": run,
        "expected_deployment_generation": identity.deployment_generation,
    }

    async def exercise():
        async def heartbeat():
            while True:
                await asyncio.sleep(0.01)

        # Drive the real ASGI routes and queue worker threads without a network
        # listener or a cross-thread TestClient portal.
        ticker = asyncio.create_task(heartbeat())
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bridge.app), base_url="http://fixture") as client:
                assert (await client.post("/v1/reevaluations", json={})).status_code == 404
                for damaged in ({"number": authorization.issue_number + 1}, {"findings": "different purpose"}, {"operation_id": "c" * 64}, {"expected_body_sha256": "0" * 64}, {"expected_process_run_id": "stale"}):
                    assert (await client.post(PATH, json={**payload, **damaged})).status_code == 409
                assert (await client.post(PATH, json=payload)).status_code == 202
                bridge.issue_guidance.queue.step()
                proposal = (await client.get(PATH + "/" + authorization.operation_id)).json()
                assert proposal["status"] == "PROPOSED"
                assert effects.requests == []
                publication = {key: payload[key] for key in ("operation_id", "repository", "channel", "expected_process_run_id", "expected_deployment_generation")}
                publication.update(candidate_sha256=proposal["proposed_body_sha256"], expires_at=int(time.time()) + 20)
                effects.drop_before_write = True
                assert (await client.post(PATH + "/publish", json=publication)).json()["status"] == "UNKNOWN"
                assert len(effects.requests) == 1
                bridge.issue_guidance.queue = CorrectionQueue(bridge.guidance_root, effects.fetch, effects.write, effects.generate, bridge.issue_guidance._can_write)
                bridge.issue_guidance.queue.step()
                assert (await client.post(PATH + "/publish", json=publication)).json()["status"] == "UNKNOWN"
                assert len(effects.requests) == 1
                assert (await client.get(PATH + "/" + "c" * 64)).status_code == 404
        finally:
            await asyncio.get_running_loop().shutdown_default_executor()
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)

    asyncio.run(exercise())
    assert global_journal.read_bytes() == b"unresolved global guidance journal"
    assert supervisor.store.read()["operations"] == state["operations"]


def test_maintenance_ready_is_never_ordinary_ready(faithful):
    from auto_coder.issue_guidance_correction import Correction
    from auto_coder.management.mcp_runtime_tools import ManagementRuntime

    supervisor, _, authorization = faithful
    identity = BridgeIdentity(supervisor.config.repository, "release", "gen", supervisor.worker_socket, supervisor.config.runtime_root, "fixture")
    bridge = ReleaseMaintenanceBridge(identity, None, authorization)
    bridge.server = SimpleNamespace(started=True)
    bridge.issue_guidance.task = SimpleNamespace(done=lambda: False)
    observation = bridge._observation("nonce")
    assert observation["lifecycle"]["daemon_serving"] is False
    assert observation["lifecycle"]["startup_reconciled"] is False
    assert observation["invocations"] == {"state": "suspended", "legacy_work": "unresolved_suspended"}
    observed = {"status": "OK", "binding_status": "VERIFIED", "observation": observation}
    run = bridge.artifact.process_run_id
    assert not ManagementRuntime._ready_to_reevaluate(observed, run, "gen")
    correction = Correction(authorization.operation_id, authorization.issue_number, authorization.expected_body_sha256, "bounded guidance finding", int(time.time()) + 60)
    assert ManagementRuntime._ready_for_guidance(observed, run, "gen", authorization.operation_id, correction)
    assert not ManagementRuntime._ready_for_guidance(observed, run, "gen", "c" * 64, correction)
    assert not ManagementRuntime._ready_for_guidance({**observed, "binding_status": "UNAVAILABLE"}, run, "gen", authorization.operation_id, correction)


def test_normal_cli_and_engine_refuse_before_recovery_tasks(faithful, monkeypatch):
    from click.testing import CliRunner

    from auto_coder.automation_engine import AutomationEngine
    from auto_coder.cli import main

    supervisor, *_ = activate(faithful)
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(supervisor.config.runtime_root))
    monkeypatch.setenv("AUTO_CODER_CHANNEL", "release")
    with patch("auto_coder.cli.LockManager", side_effect=AssertionError("lock/update/auth work entered")):
        result = CliRunner().invoke(main, ["process-issues", "--repo", supervisor.config.repository])
    assert result.exit_code == 1
    assert "suspended" in result.output
    # The guard must run before touching any engine state, let alone schedulers.
    with pytest.raises(RuntimeError, match="suspended"):
        asyncio.run(AutomationEngine.start_automation(object(), supervisor.config.repository))


def test_crash_after_intent_never_launches_twice_and_old_receipts_stay_unknown(faithful):
    supervisor, original, _, _, _, _, _ = activate(faithful)
    with exclusive_runtime_owner(supervisor.store.path.parent):
        supervisor._owns_runtime = True
        command = local_request(supervisor, "START_RELEASE_MAINTENANCE", "start")
        native_popen = subprocess.Popen
        launches = []

        def ambiguous_launch(command, *args, **kwargs):
            if "auto_coder.release_maintenance_worker" in command:
                launches.append(command)
                raise OSError("ambiguous spawn")
            return native_popen(command, *args, **kwargs)

        with patch("subprocess.Popen", side_effect=ambiguous_launch):
            assert control(supervisor, command)["status"] == "UNKNOWN"
            assert control(supervisor, command)["status"] == "UNKNOWN"
            assert control(supervisor, {**command, "operation_id": "retry"})["status"] == "CONFLICT"
            assert control(supervisor, local_request(supervisor, "START_RELEASE_MAINTENANCE", "fresh-fences"))["status"] == "NEEDS_ATTENTION"
            assert len(launches) == 1
        assert supervisor.read_operation(STOP)["status"] == "UNKNOWN"
        assert supervisor.store.read()["operations"] == original["operations"]
        supervisor._owns_runtime = False


def test_native_control_warm_start_stop_restart_preserves_legacy(faithful):
    supervisor, original, _, _, _, _, _ = activate(faithful)
    ownership = supervisor.config.runtime_root.parent / "synthetic-ownership.json"
    ownership.write_text(json.dumps({supervisor.config.repository: "release"}))
    environment = dict(
        os.environ,
        AUTO_CODER_SUPERVISOR_INSTANCE_ID=supervisor.config.instance_id,
        AUTO_CODER_CHANNEL="release",
        AUTO_CODER_REPOSITORY=supervisor.config.repository,
        AUTO_CODER_RUNTIME_ROOT=str(supervisor.config.runtime_root),
        AUTO_CODER_WORKSPACE_ROOT=str(supervisor.config.workspace_root),
        AUTO_CODER_VERSION_ROOT=str(supervisor.config.version_root),
        AUTO_CODER_OWNERSHIP_FILE=str(ownership),
        AUTO_CODER_ARTIFACT_DIGEST="fixture",
        AUTO_CODER_SUPERVISOR_AUTO_START="1",
    )
    process = subprocess.Popen([sys.executable, "-m", "auto_coder.worker_supervisor"], env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        inspection = request(supervisor.control_socket, {"operation_id": "warm", "operation": "INSPECT"})
        assert inspection["worker"] is None  # no implicit launch on boot
        supervisor.incarnation = inspection["supervisor_incarnation"]
        first_command = local_request(supervisor, "START_RELEASE_MAINTENANCE", "first")
        first = request(supervisor.control_socket, first_command)
        assert first["status"] == "MAINTENANCE_STARTED"
        assert request(supervisor.control_socket, first_command) == first
        for _ in range(300):
            inspection = request(supervisor.control_socket, {"operation_id": "ready", "operation": "INSPECT"})
            if inspection["status"] == "MAINTENANCE_READY":
                break
            time.sleep(0.05)
        assert inspection["status"] == "MAINTENANCE_READY"
        assert inspection["worker"]["binding_status"] == "VERIFIED"
        old_generation = inspection["worker"]["deployment_generation"]
        assert request(supervisor.control_socket, {"operation_id": "ordinary", "operation": "START"})["status"] == "NEEDS_ATTENTION"
        stop = local_request(supervisor, "STOP_RELEASE_MAINTENANCE", "stop")
        assert request(supervisor.control_socket, stop)["status"] == "DRAINING"
        for _ in range(300):
            inspection = request(supervisor.control_socket, {"operation_id": "closed", "operation": "INSPECT"})
            if inspection["status"] == "MAINTENANCE_STOPPED":
                break
            time.sleep(0.05)
        assert inspection["status"] == "MAINTENANCE_STOPPED"
        second = request(supervisor.control_socket, local_request(supervisor, "START_RELEASE_MAINTENANCE", "second"))
        assert second["status"] == "MAINTENANCE_STARTED"
        assert second["worker"]["deployment_generation"] != old_generation
        assert request(supervisor.control_socket, {**stop, "operation_id": "stale-stop"})["status"] == "CONFLICT"
        assert supervisor.read_operation(STOP)["status"] == "UNKNOWN"
        assert supervisor.store.read()["operations"] == original["operations"]
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=20)


def test_process_scope_ignores_other_runtime_but_not_canonical(faithful):
    from auto_coder.legacy_release_recovery import RecoveryRefused, _no_other_workers

    supervisor, _, _ = faithful
    environment = dict(os.environ, AUTO_CODER_RUNTIME_ROOT=str(supervisor.config.runtime_root / "unrelated-runtime"))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "auto_coder.worker_supervisor"], env=environment)
    try:
        _no_other_workers(supervisor.config)
    finally:
        child.terminate()
        child.wait(timeout=5)
    environment["AUTO_CODER_RUNTIME_ROOT"] = str(supervisor.config.runtime_root)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "auto_coder.worker_supervisor"], env=environment)
    try:
        with pytest.raises(RecoveryRefused, match="competing"):
            _no_other_workers(supervisor.config)
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_new_maintenance_closure_never_upgrades_predecessor_unknown(faithful):
    from auto_coder.release_maintenance import reconcile, terminal_identity
    from auto_coder.worker_supervisor_store import SupervisorStore

    supervisor, original, _, _, runtime_id, _, _ = activate(faithful)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    token = supervisor._start_token(child.pid)
    child.terminate()
    child.wait(timeout=5)
    state = supervisor.store.read()
    worker = {"pid": child.pid, "start_token": token, "process_run_id": "maintenance-fixture-run", "deployment_generation": "c" * 32, "runtime_id": runtime_id, "mode": "release_maintenance"}
    state["worker"] = worker
    supervisor.store.write(state)
    receipt = terminal_identity(state, worker)
    terminal = SupervisorStore(supervisor.store.path.parent / "maintenance-terminal.json")
    terminal.write({**receipt, "deployment_generation": "d" * 32})
    reconcile(supervisor, state)
    assert state["worker"] == worker
    terminal.write(receipt)
    reconcile(supervisor, state)
    assert state["worker"] is None
    assert state["stop_verified"] is False
    assert state["stopped"] is False
    assert supervisor.read_operation(STOP)["status"] == "UNKNOWN"
    assert supervisor.store.read()["operations"] == original["operations"]


def test_unrelated_effect_added_after_authorization_blocks_maintenance_start(faithful):
    supervisor, *_ = activate(faithful)
    state = supervisor.store.read()
    state["operations"]["unrelated"] = {"request": {"operation": "RESTART_WORKER"}, "result": {"status": "UNKNOWN"}}
    supervisor.store.write(state)
    with exclusive_runtime_owner(supervisor.store.path.parent):
        supervisor._owns_runtime = True
        assert control(supervisor, local_request(supervisor, "START_RELEASE_MAINTENANCE", "start"))["status"] == "NEEDS_ATTENTION"
        assert supervisor.child is None
        supervisor._owns_runtime = False


def test_offline_authorization_cli_uses_faithful_fixture(faithful):
    from dataclasses import asdict

    supervisor, original, authorization = faithful
    runtime_id, _ = stage_runtime(supervisor.config.runtime_root)
    raw = supervisor.store.path.read_bytes()
    parameters = arguments(supervisor, original)
    command = [sys.executable, "-m", "auto_coder.legacy_release_recovery"]
    for key, value in parameters.items():
        command.extend(["--" + key.replace("_", "-"), str(value)])
    command.extend(["--maintenance-authorization", json.dumps(asdict(authorization)), "--runtime-id", runtime_id])
    environment = dict(
        os.environ,
        AUTO_CODER_SUPERVISOR_INSTANCE_ID=supervisor.config.instance_id,
        AUTO_CODER_CHANNEL="release",
        AUTO_CODER_REPOSITORY=supervisor.config.repository,
        AUTO_CODER_RUNTIME_ROOT=str(supervisor.config.runtime_root),
        AUTO_CODER_WORKSPACE_ROOT=str(supervisor.config.workspace_root),
        AUTO_CODER_VERSION_ROOT=str(supervisor.config.version_root),
    )
    first = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=15)
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout) == {"status": "MAINTENANCE_AUTHORIZED", "automation_suspended": True}
    replay = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=15)
    assert replay.returncode == 0, replay.stderr
    assert replay.stdout == first.stdout
    assert supervisor.store.read()["operations"] == original["operations"]
    assert supervisor.read_operation(STOP)["status"] == "UNKNOWN"
    assert (supervisor.store.path.parent / "legacy-prepared-authorized-preparation" / "journal.bin").read_bytes() == raw
