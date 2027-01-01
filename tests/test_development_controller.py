"""Drive the operator and a fresh socket-activated service as separate processes."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
from configparser import ConfigParser
from contextlib import chdir
from dataclasses import replace
from pathlib import Path
from string import Template
from unittest.mock import MagicMock, Mock, call

import pytest

from auto_coder import development_controller as controller
from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobStore
from auto_coder.specification_work_state import WorkStateStore
from tests.test_specification_work_state import PRODUCT, RESULT, binding, register, seed

pytestmark = pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")

ROOT = Path(__file__).resolve().parents[1]
COMMAND = [sys.executable, "-B", "-P", "-m", "auto_coder.development_controller"]
HEAD = "a" * 40


ROUTE = dict(AUTO_CODER_OPENSANDBOX_SOCKET="/run/fixture.sock", AUTO_CODER_OPENSANDBOX_BROKER_UID="1001", AUTO_CODER_OPENSANDBOX_IMAGE="fixture@sha256:" + "e" * 64)


@pytest.fixture
def assigned(monkeypatch):
    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)
    for key, value in ROUTE.items():
        monkeypatch.setenv(key, value)


def _exchange(tmp_path, *args, packet=None, expected=0, enrolled=None, route=ROUTE):
    """Emulate Accept=yes with an actual pathname socket, preserving service cwd and HOME."""
    env = {
        **route,
        "HOME": str(Path.home()),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": os.pathsep.join([str(Path(controller.__file__).resolve().parents[1]), str(ROOT)]),
        "AUTO_CODER_DISABLE_AUTO_UPDATE": "1",
    }
    client_dir = tmp_path / "operator"
    client_dir.mkdir(exist_ok=True)
    service_dir = tmp_path / "workspace"
    service_dir.mkdir(exist_ok=True)
    service = [*COMMAND, "serve", "--repo", PRODUCT, "--operator-uid", str(os.getuid() if enrolled is None else enrolled)]
    with socket.socket(socket.AF_UNIX) as listener:
        # AF_UNIX has a short pathname limit even with a deep pytest temp root.
        with chdir(client_dir):
            listener.bind("controller.sock")
            os.chmod("controller.sock", 0o660)
        listener.settimeout(10)
        listener.listen()
        try:
            with socket.socket(socket.AF_UNIX) as raw:
                if packet is None:
                    client = subprocess.Popen([*COMMAND, *args], cwd=client_dir, env=dict(env, HOME=str(client_dir), AUTO_CODER_CHANNEL="beta", AUTO_CODER_REPOSITORY="foreign/project"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                else:
                    with chdir(client_dir):
                        raw.connect("controller.sock")
                    raw.sendall(packet)
                    raw.shutdown(socket.SHUT_WR)
                conn, _ = listener.accept()
                with conn:
                    completed = subprocess.run(service, env=env, cwd=service_dir, stdin=conn, capture_output=True, timeout=30)
                assert (completed.returncode, completed.stdout, completed.stderr) == (0, b"", b"")
                if packet is not None:
                    return json.loads(raw.recv(4096))
                output, error = client.communicate(timeout=10)
                assert (client.returncode, error) == (expected, b""), output
                return json.loads(output)
        finally:
            (client_dir / "controller.sock").unlink()


@pytest.mark.parametrize("operator", [False, True], ids=["local", "operator"])
@pytest.mark.parametrize("state", ["matching", "mismatch", "absent", "stale"])
def test_socket_ready_authenticates_without_sending(tmp_path, operator, state):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    route = dict(ROUTE, AUTO_CODER_OPENSANDBOX_SOCKET="/proc/self/cwd/broker.sock", AUTO_CODER_OPENSANDBOX_BROKER_UID=str(os.getuid() + (state == "mismatch")))
    expected = 0 if state == "matching" else 1
    outcome = "ready" if state == "matching" else "unavailable"
    with socket.socket(socket.AF_UNIX) as listener:
        if state != "absent":
            with chdir(workspace):
                listener.bind("broker.sock")
            if state == "stale":
                listener.close()
            else:
                listener.listen()
                listener.settimeout(3)
        if operator:
            assert _exchange(tmp_path, "ready", route=route, expected=expected) == dict(action="ready", outcome=outcome)
        else:
            env = dict(route, HOME=str(workspace), PYTHONPATH=str(Path(controller.__file__).resolve().parents[1]), LLM_LOGGING_DISABLED="1")
            result = subprocess.run([*COMMAND, "ready-local"], cwd=workspace, env=env, timeout=15, capture_output=True)
            assert (result.returncode, json.loads(result.stdout)) == (expected, {"outcome": outcome})
            assert not list(workspace.rglob("*.sqlite*"))
        if state in ("matching", "mismatch"):
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(3)
                assert conn.recv(1) == b""
            listener.setblocking(False)
            with pytest.raises(BlockingIOError):
                listener.accept()


@pytest.mark.parametrize("args", [("ready",), ("review-pr", "17")])
def test_socket_requires_enrollment_for_new_actions(tmp_path, args):
    assert _exchange(tmp_path, *args, enrolled=os.getuid() + 1, expected=1) == {"outcome": "operator_unavailable"}


@pytest.mark.parametrize("packet", [b"ready\n", b"review-pr 17\n"])
def test_unenrolled_peer_cannot_reach_dispatch(monkeypatch, packet):
    peer = Mock(spec=socket.socket)
    peer.getsockopt.return_value = struct.pack("iII", 0, 1002, 1001)
    peer.recv.side_effect = [packet, b""]
    monkeypatch.setattr(controller, "_dispatch", Mock(side_effect=AssertionError("unexpected dispatch")))
    assert controller._request(peer, PRODUCT, {1001}) == {"outcome": "operator_unavailable"}


def test_socket_review_requires_retained_assignment(tmp_path):
    assert _exchange(tmp_path, "review-pr", "17", expected=1) == dict(action="review-pr", repository=PRODUCT, pr=17, outcome="route_unavailable")


@pytest.mark.parametrize("packet", [b"ready 1\n", b"ready-local\n", b"ready\nsubmit 1\n", b"review-pr 01\n", b"review-pr 17 --retry\n", b"review-pr 17 " + HEAD.encode() + b"\n", b"review-pr 9223372036854775808\n"])
def test_reject_extended_requests(packet):
    assert controller._dispatch(PRODUCT, os.getuid(), packet) == {"outcome": "invalid_request"}


def _offer(store, repo, number, attempt, *, backend="codex-opensandbox", provider="local", route=""):
    guard = IssueDispatchGuard()
    identity = IssueAttemptIdentity(*repo.split("/"), number, attempt)
    assert guard.reserve(identity, CandidateHandoff(backend, provider)).admitted
    offer = LocalJobOffer(LocalJobKind.ISSUE_IMPLEMENTATION, repo, number, attempt, backend, "private prompt", opensandbox_route=route)
    assert store.offer_issue(offer, identity, guard)
    return offer.job_id


def _retain_pr(repo, pr, *, provider="codex-opensandbox", attempt="0"):
    from auto_coder.opensandbox_issue import _Broker

    store = LocalJobStore()
    route = _Broker.configured().route(repo) if provider == "codex-opensandbox" else ""
    job = _offer(store, repo, 42, attempt, backend="retained-alias", provider=provider, route=route)
    claim = store.claim(job)
    assert claim and store.mark_provider_entered(claim)
    result = store.persist_result_artifact(claim, InvocationOutcome.COMPLETED, "private output")
    assert result and store.record_result(claim, InvocationOutcome.COMPLETED, result.artifact_id)
    assert store.mark_downstream_pending(claim)
    assert store.record_effect(claim, "pr_dispatch", "completed", f"accepted:{pr}")
    assert store.settle(claim, f"pr:{pr}")
    return claim.record


@pytest.mark.parametrize("via_socket", [False, True], ids=["direct", "socket"])
def test_inspect_retained_attempts_and_amendment(tmp_path, via_socket):
    work = WorkStateStore()
    seed(work, 42, op="e" * 32)
    register(work, binding("private-amendment", (42,)))
    store = LocalJobStore()
    first = _offer(store, PRODUCT, 42, "0")
    claim = store.claim(first)
    assert claim and store.mark_provider_entered(claim)
    result = store.persist_result_artifact(claim, InvocationOutcome.COMPLETED, "private output")
    assert result and store.record_result(claim, InvocationOutcome.COMPLETED, result.artifact_id)
    assert store.mark_downstream_pending(claim)
    assert store.record_effect(claim, "push", "completed", HEAD)
    assert store.record_effect(claim, "pr_dispatch", "completed", "accepted:17")
    assert store.record_effect(claim, "association", "completed", "17")
    assert store.settle(claim, "private diagnostic")
    retry = "a" * 32
    second = _offer(store, PRODUCT, 42, retry, backend="private-alias", provider="codex-opensandbox")
    _offer(store, "foreign/project", 42, "0")
    _offer(store, PRODUCT, 43, "0")
    before = {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in (work.path, store.path)}
    expected = {
        "outcome": "inspected",
        "work": {"generation": work.work(PRODUCT, 42).generation, "adoption": "e" * 32, "held": True, "specification_pr": 31, "result_sha": RESULT},
        "jobs": [
            dict(job_id=first, execution_incarnation=claim.record.execution_incarnation, attempt="0", state="settled", backend="codex-opensandbox", invocation_outcome="completed", pushed_head=HEAD, pr=17, pr_dispatch="completed"),
            dict(job_id=second, execution_incarnation=None, attempt=retry, state="pending", backend="codex-opensandbox", invocation_outcome=None, pushed_head=None, pr=None, pr_dispatch=None),
        ],
    }
    actual = _exchange(tmp_path, "inspect", "42") if via_socket else controller._dispatch(PRODUCT, os.getuid(), b"inspect 42\n")
    assert actual == dict(expected, repository=PRODUCT, issue=42, action="inspect")
    assert before == {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in before}


def test_socket_absent_stores_are_not_created(tmp_path):
    work = WorkStateStore()
    jobs = work.path.parent / "local_jobs.sqlite3"
    assert _exchange(tmp_path, "inspect", "42", expected=1) == dict(repository=PRODUCT, action="inspect", issue=42, work=None, jobs="unavailable", outcome="unavailable")
    assert not jobs.exists()
    LocalJobStore()
    assert _exchange(tmp_path, "inspect", "42") == dict(repository=PRODUCT, action="inspect", issue=42, work=None, jobs=[], outcome="inspected")


@pytest.mark.parametrize("packet", [b"inspect ../42\n", b"inspect 0\n", b"submit 1\nsubmit 2\n", b"submit 42 --force\n", b"retry-pr 42\n", b"retry-pr 42 " + b"a" * 39 + b"\n", b"submit 42 " + HEAD.encode() + b"\n", b"shell " + b"x" * 128])
def test_reject_noncanonical_wire_input(packet):
    assert controller._dispatch(PRODUCT, os.getuid(), packet) == {"outcome": "invalid_request"}


def test_reject_multiple_requests_on_socket(tmp_path):
    assert _exchange(tmp_path, packet=b"inspect 42\nsubmit 43\n") == {"outcome": "invalid_request"}


def test_socket_peer_requires_enrollment(tmp_path):
    assert _exchange(tmp_path, "inspect", "42", enrolled=os.getuid() + 1, expected=1) == {"outcome": "operator_unavailable"}
    assert _exchange(tmp_path, packet=f"inspect 42 {os.getuid()}\n".encode()) == {"outcome": "invalid_request"}


@pytest.mark.parametrize("uid", [1001, 1002, 0, 2**32 - 1])
def test_host_peer_outside_pid_namespace(uid):
    WorkStateStore()
    LocalJobStore()
    peer = Mock(spec=socket.socket)
    peer.getsockopt.return_value = struct.pack("iII", 0, uid, 1001)
    peer.recv.side_effect = [b"inspect 42\n", b""]
    result = controller._request(peer, PRODUCT, {1001, 0, 2**32 - 1})
    peer.getsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    if uid == 1001:
        assert result == dict(repository=PRODUCT, action="inspect", issue=42, work=None, jobs=[], outcome="inspected")
    else:
        assert result == {"outcome": "operator_unavailable"}


def test_service_example_enrolls_configured_operator(monkeypatch):
    examples = ROOT / "examples/development-controller"
    unit = ConfigParser(interpolation=None)
    unit.read(examples / "ac-operator@.service")
    env = dict(line.split("=", 1) for line in (examples / "controller.env.example").read_text().splitlines() if line and not line.startswith("#"))
    command = Template(unit["Service"]["ExecStart"]).substitute(env).split()
    serve = Mock(return_value=0)
    monkeypatch.setattr(controller, "_serve", serve)
    monkeypatch.setattr(sys, "argv", command[command.index("-m") + 1 :])
    assert controller.main() == 0
    serve.assert_called_once_with(env["PRODUCT_REPOSITORY"], {int(env["OPERATOR_UID"])})


def test_socket_cli_refusals_never_report_success(tmp_path):
    config = Path.home() / ".auto-coder/config.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text('[github-app-auto-coder-controller]\napp_id="private malformed configuration"\n')
    assert _exchange(tmp_path, "submit", "42", expected=1)["outcome"] == "unconfirmed"
    from auto_coder.issue_job_finalizer import IssueJobFinalizer

    expected = "unconfirmed" if hasattr(IssueJobFinalizer, "retry_pr_creation") else "retry_unavailable"
    assert _exchange(tmp_path, "retry-pr", "42", "--expected-head", HEAD, expected=1)["outcome"] == expected


@pytest.mark.parametrize("review", [False, True], ids=["issue", "pr"])
@pytest.mark.parametrize("outcome", ["blocked", "success", "deferred", "failed", "skipped", "unexpected"])
def test_native_target_arguments_and_outcome(monkeypatch, assigned, outcome, review):
    calls = []
    target = ["https://github.com/org/app/pull/17", "--review-without-merge"] if review else ["https://github.com/org/app/issues/42"]

    class Provider:
        def credential_for(self, repo, permissions):
            assert (repo, permissions) == (PRODUCT, {"contents": "read", "issues": "read", "pull_requests": "read"})
            return ControllerCredential("installation", mode="app")

    def native(*, args, prog_name, standalone_mode):
        calls.append(args)
        assert (prog_name, standalone_mode) == ("auto-coder", False)
        assert sys.argv == ["auto-coder", *args[:-1], "[redacted]"]
        assert args[:-3] == ["process-issues", "--repo", PRODUCT, "--only", *target, "--no-auto-merge", "--disable-webhook", "--result-file"]
        assert args[-2:] == ["--github-token", "installation"]
        Path(args[-3]).write_text(json.dumps(dict(repository=PRODUCT, target_number=17 if review else 42, target_type="pr" if review else "issue", execution_origin="ordinary-explicit-process-issues", target_outcome=outcome, target_reason="sensitive")))

    monkeypatch.setattr("auto_coder.github_controller_auth.select_controller_auth", lambda repo, *, require_app: Provider() if require_app else pytest.fail("App required"))
    monkeypatch.setattr("auto_coder.cli.main", native)
    monkeypatch.setattr(sys, "argv", [])
    expected = "unconfirmed" if outcome == "unexpected" else outcome
    if review:
        _retain_pr(PRODUCT, 17)
        monkeypatch.setenv("AUTO_CODER_DEVELOPMENT_CONTROLLER", "0")
        monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
        assert controller._dispatch(PRODUCT, os.getuid(), b"review-pr 17\n") == dict(repository=PRODUCT, action="review-pr", pr=17, outcome=expected)
        assert os.environ["AUTO_CODER_DEVELOPMENT_CONTROLLER"] == "1"
    else:
        assert controller._submit(PRODUCT, 42) == expected
    assert len(calls) == 1 and not Path(calls[0][-3]).exists()


@pytest.mark.parametrize("changed", [dict(repository="other/app"), dict(target_number=2), dict(target_number=True), dict(target_type="issue"), dict(execution_origin="worker")])
def test_review_rejects_foreign_success(monkeypatch, assigned, changed):
    _retain_pr(PRODUCT, 1)
    provider = Mock()
    provider.credential_for.return_value = ControllerCredential("installation", mode="app")
    monkeypatch.setattr("auto_coder.github_controller_auth.select_controller_auth", Mock(return_value=provider))

    def native(args, token):
        result = dict(repository=PRODUCT, target_number=1, target_type="pr", execution_origin="ordinary-explicit-process-issues", target_outcome="success")
        Path(args[-1]).write_text(json.dumps({**result, **changed}))

    monkeypatch.setattr(controller, "_invoke", native)
    assert controller._review_pr(PRODUCT, 1) == "unconfirmed"


@pytest.mark.parametrize("case", ["absent", "foreign", "other-pr", "local-provider", "ambiguous", "invalid-image", "changed-route"])
def test_review_route_unavailable_before_credentials(monkeypatch, assigned, case):
    if case != "absent":
        _retain_pr("other/app" if case == "foreign" else PRODUCT, 18 if case == "other-pr" else 17, provider="local" if case == "local-provider" else "codex-opensandbox")
    if case == "ambiguous":
        _retain_pr(PRODUCT, 17, attempt="1")
    if case == "invalid-image":
        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_IMAGE", "fixture:latest")
    if case == "changed-route":
        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", "/run/different.sock")
    monkeypatch.setattr("auto_coder.github_controller_auth.select_controller_auth", Mock(side_effect=AssertionError("credential lookup")))
    assert controller._review_pr(PRODUCT, 17) == "route_unavailable"


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("peer", [None, 1001, 1002])
def test_ready_only_connects_and_checks_peer(monkeypatch, capsys, assigned, peer, local):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    client = MagicMock(spec=socket.socket)
    client.__enter__.return_value = client
    if peer is None:
        client.connect.side_effect = ConnectionRefusedError
    else:
        client.getsockopt.return_value = struct.pack("iII", 0, peer, 1000)
    monkeypatch.setattr(socket, "socket", Mock(return_value=client))
    monkeypatch.setattr("auto_coder.github_controller_auth.select_controller_auth", Mock(side_effect=AssertionError("credential lookup")))
    monkeypatch.setattr("sqlite3.connect", Mock(side_effect=AssertionError("database access")))
    outcome = "ready" if peer == 1001 else "unavailable"
    if local:
        monkeypatch.setattr(sys, "argv", ["controller", "ready-local"])
        assert controller.main() == (0 if peer == 1001 else 1)
        assert json.loads(capsys.readouterr().out) == {"outcome": outcome}
    else:
        assert controller._dispatch(PRODUCT, os.getuid(), b"ready\n") == dict(action="ready", outcome=outcome)
    expected = [call.settimeout(5), call.connect("/run/fixture.sock")]
    if peer is not None:
        expected.append(call.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    assert client.method_calls == expected
    client.__exit__.assert_called_once()


@pytest.mark.parametrize("invalid", ["root", "channel", "missing_uid"])
def test_ready_rejects_invalid_environment(monkeypatch, assigned, invalid):
    monkeypatch.setattr(os, "geteuid", lambda: 0 if invalid == "root" else 1000)
    if invalid == "channel":
        monkeypatch.setenv("AUTO_CODER_CHANNEL", "beta")
    elif invalid == "missing_uid":
        monkeypatch.delenv("AUTO_CODER_OPENSANDBOX_BROKER_UID")
    monkeypatch.setattr(socket, "socket", Mock(side_effect=AssertionError("unexpected connection")))
    assert controller._ready() == "unavailable"


def test_retry_without_finalizer_is_unavailable(monkeypatch):
    from auto_coder.issue_job_finalizer import IssueJobFinalizer

    monkeypatch.delattr(IssueJobFinalizer, "retry_pr_creation", raising=False)
    assert controller._retry(PRODUCT, 42, HEAD, os.getuid()) == {"outcome": "retry_unavailable"}


def _pushed(store, attempt):
    job_id = _offer(store, PRODUCT, 42, attempt)
    claim = store.claim(job_id)
    assert claim and store.mark_provider_entered(claim)
    result = store.persist_result_artifact(claim, InvocationOutcome.COMPLETED, "private")
    assert result and store.record_result(claim, InvocationOutcome.COMPLETED, result.artifact_id)
    assert store.mark_downstream_pending(claim)
    assert store.record_effect(claim, "push", "completed", HEAD)
    assert store.record_effect(claim, "pr_dispatch", "indeterminate", "private diagnostic")
    return store.get(job_id)


def test_host_decision_bound_to_one_retained_execution():
    store = LocalJobStore()
    job = _pushed(store, "0")
    assert controller._pushed_job(store, PRODUCT, 42, HEAD) == job
    decision = controller._HostDecision(123, store, job, HEAD)
    for wrong in (replace(decision, uid=0), replace(decision, head="e" * 40), replace(decision, job=replace(job, execution_incarnation="other")), replace(decision, job=replace(job, job_id="other")), replace(decision, job=replace(job, target_number=43))):
        with pytest.raises(ValueError):
            wrong.issue_publication_operator_strict(PRODUCT)
    with pytest.raises(ValueError):
        decision.issue_publication_operator_strict("foreign/repo")
    payload = f'["retry-pr",123,"org/app",42,"{job.job_id}","{job.execution_incarnation}","{HEAD}"]'
    assert decision.issue_publication_operator_strict(PRODUCT) == "host-operator:123:" + hashlib.sha256(payload.encode()).hexdigest()
    with pytest.raises(ValueError):
        decision.issue_publication_operator_strict(PRODUCT)
    _pushed(store, "1")
    with pytest.raises(ValueError, match="one exact"):
        controller._pushed_job(store, PRODUCT, 42, HEAD)


def test_private_values_never_returned():
    work = WorkStateStore()
    seed(work, 42, op="private-adoption")
    store = LocalJobStore()
    job = _pushed(store, "private-attempt")
    result = controller._inspect(PRODUCT, 42)
    assert result["work"] == dict(generation=2, adoption=None, held=False, specification_pr=31, result_sha=RESULT)
    assert result["jobs"] == [dict(job_id=job.job_id, execution_incarnation=job.execution_incarnation, attempt=None, backend="codex-opensandbox", state="downstream_effects_pending", invocation_outcome="completed", pushed_head=HEAD, pr=None, pr_dispatch="indeterminate")]
    assert "private" not in json.dumps(result)


def test_deployment_channel_refuses_development_submit(assigned, monkeypatch):
    monkeypatch.setenv("AUTO_CODER_CHANNEL", "production")
    assert controller._submit(PRODUCT, 42) == "route_unavailable"


def test_assignment_checks_broker_and_lease(assigned, monkeypatch):
    from auto_coder.opensandbox_issue import OpenSandboxIssueError

    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_JOB_SECONDS", "7201")
    with pytest.raises(OpenSandboxIssueError, match="bounded job seconds"):
        controller._submit(PRODUCT, 42)
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_IMAGE", "fixture:latest")
    with pytest.raises(OpenSandboxIssueError, match="digest-pinned"):
        controller._submit(PRODUCT, 42)


@pytest.mark.parametrize("name", [".env", ".auto-coder/config.toml", ".auto-coder/llm_config.toml"])
def test_reject_checkout_overrides(tmp_path, monkeypatch, assigned, name):
    monkeypatch.chdir(tmp_path)
    path = Path(name)
    path.parent.mkdir(exist_ok=True)
    path.touch()
    assert controller._dispatch(PRODUCT, os.getuid(), b"submit 42\n") == dict(action="submit", issue=42, repository=PRODUCT, outcome="unconfirmed")


def test_controller_forbids_fallback_even_for_nested_repository(monkeypatch):
    from auto_coder.github_controller_auth import ControllerAppReadSelection, ControllerAuthError, select_controller_auth

    monkeypatch.setenv("AUTO_CODER_DEVELOPMENT_CONTROLLER", "1")
    monkeypatch.setattr("auto_coder.github_controller_auth.get_github_token", lambda: pytest.fail("Personal discovery"))
    with pytest.raises(ControllerAuthError, match="controller_app_missing"):
        select_controller_auth("org/spec")
    with pytest.raises(ControllerAuthError, match="controller_app_missing"):
        ControllerAppReadSelection().select("org/spec")


@pytest.mark.parametrize("case", ["pr", "ordinary", "difficult"])
def test_native_product_entry(tmp_path, monkeypatch, assigned, case):
    """The ordinary CLI still owns the checkout lock, lookup and target type gate."""
    from unittest.mock import MagicMock, patch

    from auto_coder.execution_trace import get_trace_collector
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
    from auto_coder.issue_dispatch import DispatchOutcome, DispatchResult
    from auto_coder.issue_processor import IssueDispatchExecution
    from auto_coder.issue_stage_routing import IssueStageRoutingStore
    from auto_coder.lock_manager import LockManager
    from auto_coder.managed_family_admission import registered_issue_gate
    from auto_coder.util.gh_cache import GitHubClient
    from tests.issue_execution_support import adopt_issue
    from tests.test_controller_issue_pr_auth import RenewableProvider
    from tests.test_dashboard_observability import _mounted_detail

    monkeypatch.chdir(tmp_path)
    routing_path = tmp_path / "routing.sqlite3"
    monkeypatch.setenv("AUTO_CODER_ISSUE_STAGE_ROUTING_DB", str(routing_path))
    monkeypatch.setenv("AUTO_CODER_DEVELOPMENT_CONTROLLER", "0")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "0")
    subprocess.run(["git", "init", "-q", "-b", "main"], check=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/test.sh").touch()
    calls = []

    def lookup(self, repo, number):
        calls.append((repo, number, LockManager().is_locked()))
        return {"number": number, "pull_request": {}}

    def no_backend(**kwargs):
        raise RuntimeError("No offline provider")

    monkeypatch.setattr(sys, "argv", [])
    monkeypatch.setattr("auto_coder.github_controller_auth.select_controller_auth", lambda repo, **kw: RenewableProvider())
    monkeypatch.setattr(GitHubClient, "get_issue_dispatch_snapshot_strict", lookup)
    monkeypatch.setattr("auto_coder.cli_commands_main.check_backend_prerequisites", lambda *_: None)
    monkeypatch.setattr("auto_coder.cli_commands_main.build_backend_manager_from_config", no_backend)
    monkeypatch.setattr("auto_coder.cli_commands_main.build_message_backend_manager", no_backend)
    monkeypatch.setattr("auto_coder.cli_commands_main.start_health_monitoring", lambda: None)
    if case == "pr":
        assert controller._dispatch(PRODUCT, os.getuid(), b"submit 42\n") == dict(repository=PRODUCT, issue=42, action="submit", outcome="unconfirmed")
        assert calls == [(PRODUCT, 42, True)]
    else:
        github = adopt_issue(PRODUCT, 42, delegate=MagicMock()).github
        github.get_issue_details = lambda snapshot: snapshot
        github.get_item_type_strict = lambda *_: "issue"
        github.issues[42]["labels"] = [{"name": "difficult"}] if case == "difficult" else []
        monkeypatch.setattr("auto_coder.cli_commands_main.create_controller_client", lambda *a, **kw: github)
        collector = get_trace_collector()
        collector.clear()
        dispatch = IssueDispatchExecution(DispatchResult(IssueAttemptIdentity("org", "app", 42, "0"), DispatchOutcome.DEFERRED, tracking_complete=False), [])

        config = tmp_path / "operator-llm.toml"
        config.write_text('[backend]\norder = ["codex-opensandbox"]\n')
        monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(config))
        with patch("auto_coder.automation_engine.LabelManager"), patch("auto_coder.issue_processor._dispatch_issue_candidates", return_value=dispatch) as send:
            response = controller._dispatch(PRODUCT, os.getuid(), b"submit 42\n")
        assert response == dict(repository=PRODUCT, issue=42, action="submit", outcome="deferred")
        if case == "ordinary":
            send.assert_called_once()
            assert send.call_args.args[4] == ["codex-opensandbox"]
        else:
            send.assert_not_called()

        events = [event for event in collector.get_snapshot(repository=PRODUCT, item_type="issue", item_number=42).events if event.stage_id == "issue.dispatch-route"]
        assert [(e.outcome, e.facts["route"]) for e in events] == [("completed", "ordinary" if case == "ordinary" else "high-score-cloud")]
        with patch("auto_coder.dashboard.ui") as ui:
            diagram = _mounted_detail(ui, "issue", 42, PRODUCT)
        (route_node,) = [line for line in diagram.splitlines() if "dispatch route" in line]
        assert f"outcome: {events[0].outcome}" in route_node
        if case == "difficult":
            generation = registered_issue_gate(github, PRODUCT, 42, check_dependencies=True).generation
            routing = IssueStageRoutingStore(routing_path)
            assert routing.implementation_not_started(PRODUCT, 42, generation)
            receipts = [event for event in collector.get_snapshot(repository=PRODUCT, item_type="issue", item_number=42).events if event.stage_id == "issue.implementation-not-started"]
            assert [(event.outcome, event.facts["generation"], event.facts["provider_started"]) for event in receipts] == [("deferred", generation, False)]
            assert ImplementationOwner("issue", 42) not in ImplementationSlotRepository(PRODUCT, 1).active_owners()
            assert LocalJobStore().issue_job_evidence(PRODUCT, 42) == ()
            github.issues[42]["labels"] = []
            assert registered_issue_gate(github, PRODUCT, 42, check_dependencies=True).generation == generation
            with patch("auto_coder.automation_engine.LabelManager"), patch("auto_coder.issue_processor._dispatch_issue_candidates", return_value=dispatch) as send:
                response = controller._dispatch(PRODUCT, os.getuid(), b"submit 42\n")
            assert response == dict(repository=PRODUCT, issue=42, action="submit", outcome="deferred")
            send.assert_called_once()
            assert send.call_args.args[4] == ["codex-opensandbox"]
            assert routing.is_implementation_owned(PRODUCT, 42, generation)
            assert not routing.implementation_not_started(PRODUCT, 42, generation)
        collector.clear()
    assert not LockManager().is_locked()
    assert LocalJobStore().issue_job_evidence(PRODUCT, 42) == ()
