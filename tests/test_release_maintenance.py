"""Upgrade safety and retained lifecycle evidence for the retired Release writer."""

import asyncio
import json
import os
import subprocess
import sys
import time
from copy import deepcopy
from unittest.mock import patch

import pytest

from auto_coder.legacy_release_recovery import prepare
from auto_coder.release_maintenance import control
from auto_coder.worker_supervisor import WorkerSupervisor
from tests.test_issue_guidance_correction import BODY, digest, retained_queue
from tests.test_legacy_release_recovery import STOP, arguments, legacy  # noqa: F401

pytestmark = pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")


@pytest.fixture
def faithful(legacy, monkeypatch):
    """Reproduce the original activation record on an actual retained journal."""
    supervisor, original = legacy
    for index, record in enumerate(original["operations"].values(), 1):
        record["digest"] = WorkerSupervisor._digest(record["request"])
        record["effect_generation"] = str(index) * 32
    original["worker"]["binding_status"] = "UNAVAILABLE"
    original["operations"][STOP]["result"]["worker"]["binding_status"] = "UNAVAILABLE"
    supervisor.store.write(original)
    monkeypatch.setenv("AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION", "1")
    params = arguments(supervisor, original)
    manifest = prepare(supervisor.config, **params)
    authorization = {"version": 1, "authorization_id": "a" * 32, "operation_id": "1" * 64, "issue_number": 2971, "expected_body_sha256": digest(BODY), "findings_sha256": digest("Use the current source cap."), "expires_at": int(time.time()) + 600}
    state = deepcopy(original)
    state["worker"] = None
    state["legacy_maintenance"] = {
        "authorization": authorization,
        "archive": "legacy-prepared-" + params["operation_id"],
        "state_sha256": params["expected_sha256"],
        "retained_operations": original["operations"],
        "retired_worker": original["worker"],
        "observations": manifest["observations"],
        "scope": {"repository": supervisor.config.repository, "channel": "release", "instance_id": supervisor.config.instance_id},
        "runtime": {"runtime_id": "d" * 32},
        "records": {},
        "pending_launch": None,
        "automation_suspended": True,
    }
    supervisor.store.write(state)
    return supervisor, original, authorization


def local_request(supervisor, operation, operation_id):
    state = supervisor.store.read()
    worker = state.get("worker") or {}
    return {"operation": operation, "operation_id": operation_id, "expected_supervisor_incarnation": supervisor.incarnation, "expected_generation": worker.get("deployment_generation"), "expected_process_run_id": worker.get("process_run_id"), "expected_runtime_id": state["selected_runtime_id"]}


@pytest.mark.parametrize("pending", [False, True])
def test_retained_authorization_and_pending_launch_never_reactivate(faithful, monkeypatch, pending):
    from auto_coder.release_maintenance_worker import main as old_entrypoint
    from tests.fixtures.maintenance_runtime import stage_runtime

    supervisor, original, authorization = faithful
    runtime_id, _ = stage_runtime(supervisor.config.runtime_root)
    state = supervisor.store.read()
    maintenance = state["legacy_maintenance"]
    maintenance["runtime"] = supervisor._resolve_runtime(runtime_id)
    assert supervisor._verify_runtime(maintenance["runtime"]) == maintenance["runtime"]
    old_command = local_request(supervisor, "START_RELEASE_MAINTENANCE", "historical-start")
    previous = {"status": "IN_PROGRESS"} if pending else {"status": "MAINTENANCE_STARTED"}
    maintenance["records"]["historical-start"] = {"digest": digest(json.dumps({k: v for k, v in old_command.items() if k != "expected_supervisor_incarnation"}, sort_keys=True)), "request": old_command, "generation": "c" * 32, "result": previous}
    if pending:
        maintenance["pending_launch"] = {"operation_id": "historical-start", "generation": "c" * 32, "supervisor_pid": os.getpid(), "supervisor_start_token": supervisor._start_token(os.getpid())}
    supervisor.store.write(state)
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(supervisor.config.runtime_root))
    monkeypatch.setenv("AUTO_CODER_CHANNEL", "release")
    journal, _, _ = retained_queue(supervisor.store.path.parent / ("maintenance-" + authorization["authorization_id"]))
    original_queue, original_state = journal.read_bytes(), supervisor.store.path.read_bytes()
    supervisor._owns_runtime = True
    with patch("subprocess.Popen") as launch, patch("auto_coder.util.gh_cache.create_controller_client") as controller, patch("auto_coder.codex_client.CodexClient") as provider:
        for command in (old_command, {**old_command, "operation_id": "new-start"}):
            assert control(supervisor, command) == {"status": "UNSUPPORTED"}
        assert control(supervisor, local_request(supervisor, "GET_RELEASE_MAINTENANCE", "historical-start")) == previous
        with pytest.raises(SystemExit, match="retired"):
            old_entrypoint()
        launch.assert_not_called()
        controller.assert_not_called()
        provider.assert_not_called()
    assert supervisor.store.path.read_bytes() == original_state
    assert journal.read_bytes() == original_queue
    assert supervisor.read_operation(STOP)["status"] == "UNKNOWN"
    assert supervisor.store.read()["operations"] == original["operations"]
    assert supervisor.inspect()["status"] == "NEEDS_ATTENTION"


def test_ordinary_launch_stays_suspended_and_historical_worker_can_still_stop(faithful):
    supervisor, original, _ = faithful
    assert supervisor.inspect()["status"] == "MAINTENANCE_SUSPENDED"
    for operation in ("START", "RESTART_WORKER", "RECOVER_PREVIOUS", "REQUEST_GRACEFUL_STOP"):
        assert supervisor.apply({"operation": operation, "operation_id": "ordinary"})["status"] == "NEEDS_ATTENTION"
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        state = supervisor.store.read()
        worker = {"pid": child.pid, "start_token": supervisor._start_token(child.pid), "process_run_id": "old-run", "deployment_generation": "c" * 32, "runtime_id": "d" * 32, "mode": "release_maintenance"}
        state.update(worker=worker, selected_runtime_id=worker["runtime_id"])
        supervisor.store.write(state)
        supervisor._owns_runtime = True
        stop = local_request(supervisor, "STOP_RELEASE_MAINTENANCE", "stop-old")
        assert control(supervisor, {**stop, "expected_process_run_id": "another"}) == {"status": "CONFLICT"}
        assert child.poll() is None
        assert control(supervisor, stop)["status"] == "DRAINING"
        child.wait(timeout=5)
        assert child.returncode == -15
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
    assert supervisor.store.read()["operations"] == original["operations"]


def test_normal_cli_and_engine_refuse_before_recovery_tasks(faithful, monkeypatch):
    from click.testing import CliRunner

    from auto_coder.automation_engine import AutomationEngine
    from auto_coder.cli import main

    supervisor, _, _ = faithful
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(supervisor.config.runtime_root))
    monkeypatch.setenv("AUTO_CODER_CHANNEL", "release")
    with patch("auto_coder.cli.LockManager", side_effect=AssertionError("lock/update/auth work entered")):
        result = CliRunner().invoke(main, ["process-issues", "--repo", supervisor.config.repository])
    assert result.exit_code == 1
    assert "suspended" in result.output
    # The guard must run before touching any engine state, let alone schedulers.
    with pytest.raises(RuntimeError, match="suspended"):
        asyncio.run(AutomationEngine.start_automation(object(), supervisor.config.repository))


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

    supervisor, original, _ = faithful
    runtime_id = "d" * 32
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
