"""Unit checks of the closed pre-dispatch evidence and reconciliation fences."""

import copy
import json
import os
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pytest

from auto_coder.worker_startup_failure import StartupAccessFailure, StartupLaunchBinding, persist_startup_access_failure
from auto_coder.worker_supervisor import WorkerSupervisor
from tests.test_worker_supervisor import config

GENERATION = "a" * 32
EFFECT = "b" * 32


def launch_binding() -> dict[str, str]:
    return asdict(StartupLaunchBinding("launch", EFFECT, "owner/repo", "beta", GENERATION, "bootstrap"))


def seed_writer_launch(supervisor: WorkerSupervisor, binding: dict[str, str], monkeypatch: pytest.MonkeyPatch, phase: str = "intent") -> None:
    for name, value in {
        "AUTO_CODER_STARTUP_BINDING": json.dumps(binding),
        "AUTO_CODER_RUNTIME_ROOT": str(supervisor.config.runtime_root),
        "AUTO_CODER_REPOSITORY": binding["repository"],
        "AUTO_CODER_CHANNEL": binding["channel"],
        "AUTO_CODER_DEPLOYMENT_GENERATION": binding["deployment_generation"],
    }.items():
        monkeypatch.setenv(name, value)
    runtime = {"runtime_id": binding["runtime_id"], "ready": None}
    request = {"operation_id": binding["launch_operation_id"], "operation": "START"}
    state = supervisor.store.read()
    state.update(
        selected_runtime_id=binding["runtime_id"], operations={binding["launch_operation_id"]: {"digest": supervisor._digest(request), "request": request, "effect_generation": binding["effect_generation"], "runtime": runtime, "startup_binding": dict(binding), "result": {"status": "IN_PROGRESS"}}}
    )
    if phase == "worker":
        state["worker"] = {
            "pid": os.getpid(),
            "start_token": supervisor._start_token(os.getpid()),
            "process_run_id": None,
            "launch_operation_id": binding["launch_operation_id"],
            "deployment_generation": binding["deployment_generation"],
            "runtime_id": binding["runtime_id"],
            "ready": None,
            "ready_path": None,
        }
    else:
        state["launch_intent"] = {"generation": binding["deployment_generation"], "runtime": runtime, "startup_binding": dict(binding)}
        if phase == "published-pid":
            state["launch_intent"]["pid"] = os.getpid()
    supervisor.store.write(state)


@pytest.mark.parametrize(
    "damage",
    [
        None,
        "missing",
        "pid",
        "start_token",
        "deployment_generation",
        "effect_generation",
        "repository",
        "channel",
        "runtime_id",
        "dispatch_state",
        "live",
        "uncertain-exit",
        "conflict",
        "other-operation",
        "restart-operation",
        "completed-stop",
        "mismatched-stop",
        "unbound-stop",
        "stop-wrong-fence",
        "stop-missing-effect",
        "stop-other-runtime",
    ],
)
def test_reconcile_requires_exact_durable_proof(tmp_path: Path, damage: str | None) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    worker = {"pid": 12345, "start_token": "123", "process_run_id": None, "deployment_generation": GENERATION, "runtime_id": "bootstrap", "launch_operation_id": "launch", "ready": None}
    launch = {"digest": "original", "request": {"operation_id": "launch", "operation": "START"}, "startup_binding": launch_binding(), "runtime": {"runtime_id": "bootstrap"}, "effect_generation": EFFECT, "result": {"status": "RUNNING", "worker": dict(worker)}}
    stop_request = {"operation_id": "stop", "operation": "REQUEST_GRACEFUL_STOP"}
    stop = {"digest": supervisor._digest(stop_request), "request": stop_request, "effect_generation": "c" * 32, "result": {"status": "UNKNOWN", "worker": dict(worker)}}
    state = supervisor.store.read()
    state.update(worker=worker, selected_runtime_id="bootstrap", operations={"launch": launch, "stop": stop})
    if damage == "other-operation":
        state["operations"]["unrelated"] = {"result": {"status": "UNKNOWN"}}
    unrelated_cases = {"restart-operation", "completed-stop", "mismatched-stop", "unbound-stop", "stop-wrong-fence", "stop-missing-effect", "stop-other-runtime"}
    if damage in unrelated_cases:
        unrelated = copy.deepcopy(stop)
        unrelated["request"]["operation_id"] = "unrelated"
        if damage == "restart-operation":
            unrelated["request"]["operation"] = "RESTART_WORKER"
            unrelated["runtime"] = {"runtime_id": "successorRuntime"}
        elif damage == "completed-stop":
            unrelated["result"]["status"] = "STOPPED"
        elif damage == "mismatched-stop":
            unrelated["result"]["worker"]["deployment_generation"] = "d" * 32
        elif damage == "unbound-stop":
            unrelated["result"].pop("worker")
        elif damage == "stop-wrong-fence":
            unrelated["request"]["expected_generation"] = "d" * 32
        elif damage == "stop-missing-effect":
            unrelated.pop("effect_generation")
        elif damage == "stop-other-runtime":
            unrelated["runtime"] = {"runtime_id": "successorRuntime"}
        unrelated["digest"] = supervisor._digest(unrelated["request"])
        state["operations"]["unrelated"] = copy.deepcopy(unrelated)
    supervisor.store.write(state)
    proof = asdict(StartupAccessFailure("launch", EFFECT, "owner/repo", "beta", GENERATION, "bootstrap", 12345, "123"))
    if damage in proof:
        proof[damage] = "conflicting"
    path = tmp_path / "supervisor" / "startup-outcomes" / (GENERATION + ".json")
    path.parent.mkdir()
    if damage != "missing":
        path.write_text(json.dumps(proof))
    request = {"operation_id": "reconcile", "operation": "RECONCILE_STARTUP_FAILURE", "launch_operation_id": "launch", "expected_generation": GENERATION, "expected_runtime_id": "bootstrap"}
    token = "123" if damage == "live" else "different-lifetime"
    error = PermissionError() if damage == "uncertain-exit" else None
    with patch.object(WorkerSupervisor, "_start_token", return_value=token, side_effect=error), patch("auto_coder.worker_supervisor.socket.socket") as socket_factory, patch("auto_coder.worker_supervisor.subprocess.Popen") as spawn:
        socket_factory.return_value.__enter__.return_value.connect.side_effect = None if damage == "conflict" else FileNotFoundError()
        result = supervisor.apply(request)
        accepted = damage in {None, "other-operation"} or damage in unrelated_cases
        assert result == {"status": "RECONCILED" if accepted else "NEEDS_ATTENTION"}
        spawn.assert_not_called()
        stored = supervisor.store.read()
        for key, original in (("launch", launch), ("stop", stop)):
            assert stored["operations"][key]["result"] == original["result"]
            assert stored["operations"][key]["request"] == original["request"]
            assert stored["operations"][key] == (dict(original, startup_reconciled_by="reconcile") if accepted else original)
        if accepted:
            assert stored["worker"] is None
            assert stored["startup_failure_history"][0]["outcome"] == proof
            assert supervisor.apply(request) == {"status": "RECONCILED"}
            assert supervisor._unresolved(stored, "retry") == (damage == "other-operation" or damage in unrelated_cases - {"completed-stop"})
            if damage in unrelated_cases:
                assert stored["operations"]["unrelated"] == unrelated
                if damage != "completed-stop":
                    assert supervisor.apply({"operation_id": "blocked-retry", "operation": "START"}) == {"status": "NEEDS_ATTENTION"}
            assert supervisor.apply({**request, "launch_operation_id": "different"}) == {"status": "CONFLICT"}
            if damage is None:
                # Reconstruction after reconciliation cannot resurrect a child.
                reconstructed = WorkerSupervisor(supervisor.config)
                assert reconstructed.child is None
                assert reconstructed.apply({"operation_id": "missing-runtime", "operation": "START", "runtime_id": "missing"}) == {"status": "UNAVAILABLE"}

                class Child:
                    pid = 54321

                spawn.return_value = Child()
                retry = {"operation_id": "retry", "operation": "START", "runtime_id": "bootstrap", "expected_runtime_id": "bootstrap"}
                assert reconstructed.apply(retry)["status"] == "RUNNING"
                assert reconstructed.apply(retry)["status"] == "RUNNING"
                assert reconstructed.apply({**retry, "operation_id": "second"}) == {"status": "CONFLICT"}
                spawn.assert_called_once()
        else:
            assert stored["worker"]["pid"] == 12345
            assert supervisor._unresolved(stored, "retry") is True


def test_startup_failure_writer_has_no_retrospective_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.delenv("AUTO_CODER_STARTUP_BINDING", raising=False)
    persist_startup_access_failure("owner/repo")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("access", [False, True, "exception"])
def test_cli_access_boundary_emits_only_early_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, access: object) -> None:
    from click.testing import CliRunner

    from auto_coder import cli

    binding = launch_binding()
    supervisor = WorkerSupervisor(config(tmp_path))
    seed_writer_launch(supervisor, binding, monkeypatch)
    monkeypatch.setenv("AUTO_CODER_STARTUP_BINDING", json.dumps(binding))
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("AUTO_CODER_REPOSITORY", "owner/repo")
    monkeypatch.setattr(cli, "record_startup_options", lambda *_args: None)
    monkeypatch.setattr(cli, "check_for_updates_and_restart", lambda: None)
    events = []

    def dispatch(**_kwargs):
        events.append("dispatch")
        # An error after dispatch must not be reclassified as early failure.
        import os

        assert "AUTO_CODER_STARTUP_BINDING" not in os.environ
        raise RuntimeError("after dispatch")

    monkeypatch.setattr(cli.process_issues, "callback", dispatch)
    failure = RuntimeError("secret response text") if access == "exception" else None
    with patch("auto_coder.auth_utils.verify_github_access", return_value=access, side_effect=failure):
        result = CliRunner().invoke(cli.main, ["process-issues", "--repo", "owner/repo"])
    assert result.exit_code == 1
    path = tmp_path / "supervisor" / "startup-outcomes" / (GENERATION + ".json")
    if access is True:
        assert events == ["dispatch"]
        assert not path.exists()
    else:
        assert events == []
        proof = json.loads(path.read_text())
        assert proof["outcome"] == "startup_access_failed"
        assert proof["dispatch_state"] == "not_entered"
        assert proof["launch_operation_id"] == "launch"
        assert "secret response text" not in path.read_text()


def test_existing_operation_digest_and_receipt_remain_replayable(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    state = supervisor.store.read()
    # Fixed synthetic receipt using the original operation digest format.
    state["operations"]["original"] = {"digest": "2ce99c68462011feed4f2a1e5638f746d1382adb90d5b4215c7ff03a0bcc5ddd", "request": {"operation_id": "original", "operation": "START"}, "result": {"status": "UNAVAILABLE"}}
    supervisor.store.write(state)
    before = supervisor.store.path.read_bytes()
    assert supervisor.apply({"operation_id": "original", "operation": "START"}) == {"status": "UNAVAILABLE"}
    assert supervisor.store.path.read_bytes() == before


@pytest.mark.parametrize("phase", ["intent", "published-pid", "worker"])
def test_writer_corroborates_original_launch_across_spawn_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    seed_writer_launch(supervisor, launch_binding(), monkeypatch, phase)
    original = supervisor.store.path.read_bytes()
    persist_startup_access_failure("owner/repo")
    path = tmp_path / "supervisor" / "startup-outcomes" / (GENERATION + ".json")
    assert json.loads(path.read_text()) == asdict(StartupAccessFailure("launch", EFFECT, "owner/repo", "beta", GENERATION, "bootstrap", os.getpid(), supervisor._start_token(os.getpid())))
    assert supervisor.store.path.read_bytes() == original
    if phase == "intent":
        state = supervisor.store.read()
        assert state["worker"] is None
        assert "pid" not in state["launch_intent"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("deployment_generation", "../outside"),
        ("deployment_generation", "/tmp/outside"),
        ("deployment_generation", "A" * 32),
        ("deployment_generation", "a" * 31),
        ("deployment_generation", None),
        ("effect_generation", "effect"),
        ("launch_operation_id", "../operation"),
        ("launch_operation_id", "x" * 129),
        ("runtime_id", "../runtime"),
        ("runtime_id", "é"),
        ("runtime_id", "x" * 129),
        ("repository", None),
        ("repository", ""),
        ("repository", "owner/../repo"),
        ("repository", "owner/.."),
        ("repository", "repo"),
        ("channel", ""),
        ("channel", None),
        ("channel", "arbitrary"),
        ("extra", "unrecognized"),
    ],
)
def test_writer_rejects_invalid_closed_scope_before_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    binding = launch_binding()
    seed_writer_launch(supervisor, binding, monkeypatch)
    invalid: dict[str, object] = dict(binding)
    invalid[field] = value
    monkeypatch.setenv("AUTO_CODER_STARTUP_BINDING", json.dumps(invalid))
    # Missing caller/configured repository must never match a missing scope.
    if field == "repository" and value is None:
        monkeypatch.delenv("AUTO_CODER_REPOSITORY")
    original = supervisor.store.path.read_bytes()
    persist_startup_access_failure(None if value is None else "owner/repo")
    assert not (tmp_path / "supervisor" / "startup-outcomes").exists()
    assert supervisor.store.path.read_bytes() == original


@pytest.mark.parametrize(
    "damage",
    [
        "missing-repo",
        "missing-channel",
        "missing-generation",
        "missing-scope-repo",
        "duplicate-field",
        "missing-journal",
        "missing-binding",
        "record-effect",
        "record-runtime",
        "record-operation",
        "record-repo",
        "record-channel",
        "record-generation",
        "intent-generation",
        "intent-runtime",
        "intent-binding",
        "foreign-pid",
        "worker-pid",
        "worker-run",
    ],
)
def test_writer_requires_configured_scope_and_original_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))
    binding = launch_binding()
    seed_writer_launch(supervisor, binding, monkeypatch, "worker" if damage.startswith("worker-") else "intent")
    state = supervisor.store.read()
    launch = state["operations"]["launch"]
    if damage.startswith("missing-") and damage.split("-", 1)[1] in {"repo", "channel", "generation"}:
        monkeypatch.delenv({"missing-repo": "AUTO_CODER_REPOSITORY", "missing-channel": "AUTO_CODER_CHANNEL", "missing-generation": "AUTO_CODER_DEPLOYMENT_GENERATION"}[damage])
    elif damage == "missing-scope-repo":
        binding.pop("repository")
        monkeypatch.delenv("AUTO_CODER_REPOSITORY")
        monkeypatch.setenv("AUTO_CODER_STARTUP_BINDING", json.dumps(binding))
    elif damage == "duplicate-field":
        monkeypatch.setenv("AUTO_CODER_STARTUP_BINDING", json.dumps(binding)[:-1] + ',"channel":"beta"}')
    elif damage == "missing-binding":
        launch.pop("startup_binding")
    elif damage == "record-effect":
        launch["effect_generation"] = "c" * 32
    elif damage == "record-runtime":
        launch["runtime"]["runtime_id"] = "otherRuntime"
    elif damage == "record-operation":
        launch["request"]["operation_id"] = "other-operation"
    elif damage in {"record-repo", "record-channel", "record-generation"}:
        launch["startup_binding"][{"record-repo": "repository", "record-channel": "channel", "record-generation": "deployment_generation"}[damage]] = "different"
    elif damage == "intent-generation":
        state["launch_intent"]["generation"] = "c" * 32
    elif damage == "intent-runtime":
        state["launch_intent"]["runtime"]["ready"] = {"different": True}
    elif damage == "intent-binding":
        state["launch_intent"].pop("startup_binding")
    elif damage == "foreign-pid":
        state["launch_intent"]["pid"] = os.getpid() + 1
    elif damage == "worker-pid":
        state["worker"]["pid"] += 1
    elif damage == "worker-run":
        state["worker"]["process_run_id"] = "observed-run"
    supervisor.store.write(state)
    if damage == "missing-journal":
        supervisor.store.path.unlink()
    original = supervisor.store.path.read_bytes() if supervisor.store.path.exists() else None
    persist_startup_access_failure(None if damage == "missing-scope-repo" else "owner/repo")
    assert not (tmp_path / "supervisor" / "startup-outcomes").exists()
    assert (supervisor.store.path.read_bytes() if supervisor.store.path.exists() else None) == original


def test_supervisor_persists_corroborating_scope_before_popen_returns(tmp_path: Path) -> None:
    supervisor = WorkerSupervisor(config(tmp_path))

    class Child:
        pid = os.getpid()

    def fail_during_spawn(_command, **kwargs):
        state = supervisor.store.read()
        assert state["worker"] is None
        assert "pid" not in state["launch_intent"]
        assert state["launch_intent"]["startup_binding"] == state["operations"]["launch"]["startup_binding"]
        with patch.dict(os.environ, kwargs["env"], clear=True):
            persist_startup_access_failure(supervisor.config.repository)
        return Child()

    with patch("auto_coder.worker_supervisor.subprocess.Popen", side_effect=fail_during_spawn) as spawn:
        assert supervisor.apply({"operation_id": "launch", "operation": "START"})["status"] == "RUNNING"
        spawn.assert_called_once()
    state = supervisor.store.read()
    generation = state["worker"]["deployment_generation"]
    proof = json.loads((tmp_path / "supervisor" / "startup-outcomes" / (generation + ".json")).read_text())
    assert proof == asdict(StartupAccessFailure(**state["operations"]["launch"]["startup_binding"], pid=os.getpid(), start_token=supervisor._start_token(os.getpid())))
