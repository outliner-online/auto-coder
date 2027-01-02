"""Offline integration coverage for the Issue runner and broker contract."""

import asyncio
import base64
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
from queue import Queue
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from auto_coder import opensandbox_broker as sandbox
from auto_coder import opensandbox_broker_payload as payload
from auto_coder import opensandbox_issue
from auto_coder.execution_trace import EventKind, get_trace_collector
from auto_coder.issue_dispatch import IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.local_issue_start_notification import notification_marker
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobState, StartNotificationState
from auto_coder.opensandbox_broker_payload import _prepare
from auto_coder.opensandbox_issue import OPENSANDBOX_PROVIDER, BrokerIssueScope, OpenSandboxResult, _Broker
from tests.test_dashboard_observability import _mounted_detail
from tests.test_issue_job_workspace import git
from tests.test_local_issue_destination import REPO, LocalRoute
from tests.test_local_issue_start_notification import _wait_for_state
from tests.test_opensandbox_broker import identity, resource_profile, snapshot_wire

pytestmark = pytest.mark.usefixtures("_use_real_commands")
IMAGE = "registry.example.test/fixture@sha256:" + "a" * 64
CGROUP_SAMPLE = json.dumps([200_000, 100_000, 6 << 30, 0, 0])


def broker_socket_path(tmp_path, request):
    # A short Linux path keeps the real Unix socket inside this test's private directory.
    directory = os.open(tmp_path, os.O_DIRECTORY)
    request.addfinalizer(lambda: os.close(directory))
    return Path(f"/proc/self/fd/{directory}/broker.sock")


@pytest.fixture
def configured_broker_socket(tmp_path, monkeypatch, request):
    socket_path = broker_socket_path(tmp_path, request)
    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", str(socket_path))
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_BROKER_UID", str(os.getuid()))
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_IMAGE", IMAGE)
    monkeypatch.setattr(_Broker, "issue_eligible", lambda *_: BrokerIssueScope(True))
    return socket_path


@pytest.fixture
def configured_route(tmp_path, monkeypatch, configured_broker_socket):
    get_trace_collector().clear()
    from auto_coder.llm_backend_config import get_llm_config

    route = LocalRoute(tmp_path, monkeypatch)
    route.backend_file = tmp_path / "llm_config.toml"
    route.backend_file.write_text('[backend]\norder = ["isolated"]\n[backends.isolated]\nbackend_type = "codex-opensandbox"\n')
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(route.backend_file))
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", get_llm_config)
    yield route, configured_broker_socket
    get_trace_collector().clear()


@contextmanager
def broker(path, respond, *, expect_no_ack=False):
    def handle(listener):
        with listener.accept()[0] as connection, connection.makefile("rb") as stream:
            connection.settimeout(5)
            (size,) = struct.unpack("!I", stream.read(4))
            request = json.loads(stream.read(size))
            result = respond(request, stream.read(request["source_size"]))
            if result is not None:
                started = result.pop("started", None)
                prefix = b""
                if started is not None:
                    encoded = json.dumps(started).encode()
                    prefix = struct.pack("!I", len(encoded)) + encoded
                changes = result.pop("changes")
                accepted = result["status"] == "completed" and result["cleanup_confirmed"] and result["turn_completed"] and result["uid"] != 0 and result["source_commit"] == request["source_commit"]
                missing_receipt = result.pop("missing_receipt", False)
                if result["status"] == "completed":
                    result["status"] = "provisional"
                    result["cleanup_confirmed"] = not accepted
                encoded = json.dumps(result).encode()
                connection.sendall(prefix + struct.pack("!I", len(encoded)) + encoded)
                if accepted:
                    try:
                        for change in changes:
                            data = change.pop("data", b"")
                            header = json.dumps(change).encode()
                            connection.sendall(struct.pack("!I", len(header)) + header + data)
                        nonce = b"k" * 32
                        connection.sendall(struct.pack("!I", 0) + nonce)
                        ack = stream.read(32)
                    except (BrokenPipeError, ConnectionResetError):
                        if not expect_no_ack:
                            raise
                        ack = b""
                    if expect_no_ack:
                        assert ack == b""
                        return
                    assert ack == nonce
                    if not missing_receipt:
                        receipt = {key: request[key] for key in ("protocol", "job_id", "execution_incarnation", "source_commit", "image")}
                        confirmation = b"c" * 32
                        encoded = json.dumps({**receipt, "status": "completed", "confirm": confirmation.hex(), "ack": nonce.hex()}).encode()
                        connection.sendall(struct.pack("!I", len(encoded)) + encoded)
                        assert stream.read(32) == confirmation

    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        try:
            listener.listen(1)
            listener.settimeout(5)
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(handle, listener)
                yield
                future.result(timeout=10)
        finally:
            path.unlink()


def execution_identity(request):
    return {key: request[key] for key in ("protocol", "job_id", "execution_incarnation", "source_commit", "image")}


def completed(request, changes):
    return {
        **execution_identity(request),
        "cleanup_confirmed": True,
        "uid": 1000,
        "status": "completed",
        "turn_completed": True,
        "output": "ACTION_SUMMARY: Applied fixture changes",
        "changes": changes,
    }


def edit(path, data=b"changed\n", *, executable=False):
    return {"path": path, "data": data, "size": len(data), "digest": hashlib.sha256(data).hexdigest(), "executable": executable}


def test_verified_source_pack_returns_to_the_existing_issue_handoff(configured_route, tmp_path, monkeypatch):
    route, socket_path = configured_route
    (route.source / "local-only.txt").write_text("private controller scratch")

    def no_local_manager(**_kwargs):
        pytest.fail("OpenSandbox must never construct the worker's local manager")

    with monkeypatch.context() as config:
        config.setattr("auto_coder.cli_helpers.build_backend_manager", no_local_manager)
        job_id = route.admit()
        with patch("auto_coder.dashboard.ui") as ui:
            diagram = _mounted_detail(ui, "issue", 1, REPO)
        assert "local implementation handoff" in diagram
        # A restarted worker honors the already admitted alias after a pool switch.
        route.backend_file.write_text('[backend]\norder = ["codex-exec-cloud"]\n')
        route.reopen()

        def respond(request, source):
            assert set(request) == {"protocol", "job_id", "execution_incarnation", "repository", "issue_number", "work_branch", "source_commit", "image", "lease_seconds", "prompt", "source_size"}
            assert request["protocol"] == 6 and request["lease_seconds"] == 7260
            assert (request["repository"], request["issue_number"], request["image"], request["job_id"]) == (REPO, 1, IMAGE, job_id)
            retained = route.jobs.get(job_id)
            assert retained.provider_entered and retained.execution_incarnation == request["execution_incarnation"]
            assert request["source_commit"] == route.release and route.release in request["prompt"]
            pack = tmp_path / "source.pack"
            pack.write_bytes(source)
            wrong = tmp_path / "wrong-source"
            wrong.mkdir()
            (wrong / "source.pack").write_bytes(pack.read_bytes())
            with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
                _prepare(wrong, route.main, frozenset())
            assert not (wrong / "checkout/value.txt").exists()
            _prepare(tmp_path, route.release, frozenset())
            base = tmp_path / "checkout"
            assert git(base, "rev-parse", "HEAD") == route.release
            assert git(base, "rev-parse", "HEAD^{tree}") == git(route.writer, "rev-parse", "HEAD^{tree}")
            assert git(base, "rev-list", "--count", "HEAD") == "1"
            assert git(base, "remote") == ""
            assert subprocess.run(["git", "cat-file", "-e", route.main], cwd=base, capture_output=True).returncode != 0
            assert (base / "value.txt").read_text() == "release\n"
            assert not (base / "local-only.txt").exists()
            return {
                **completed(request, [edit("new.sh", executable=True), {"path": "value.txt", "delete": True}]),
                "started": {**execution_identity(request), "status": "started", "model": "fixture-provider-model"},
            }

        with broker(socket_path, respond):
            job = route.run(job_id)

    result = route.jobs.get_result_artifact(job.result_reference)
    assert job.invocation_outcome is InvocationOutcome.COMPLETED
    manifest = json.loads(result.output)
    assert manifest["source_commit"] == route.release
    assert set(manifest["changed_files"]) == {"new.sh", "value.txt"}
    assert manifest["changed_files"]["new.sh"]["mode"] == 0o755
    assert manifest["changed_files"]["value.txt"] is None
    owner, repository = REPO.split("/")
    admission = IssueDispatchGuard().inspect_local_job_authority(IssueAttemptIdentity(owner, repository, 1, job.upstream_attempt))
    assert admission is not None and not admission.admitted
    assert (admission.provider, admission.claim_incarnation) == (OPENSANDBOX_PROVIDER, job.upstream_incarnation)
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=1)
    assert any(event.stage_id == "issue.dispatch.local-job" and event.facts["backend_name"] == "isolated" for event in trace.events)
    assert any(event.stage_id == "llm.local-execution" and event.outcome == "completed" and event.facts["backend_type"] == OPENSANDBOX_PROVIDER for event in trace.events)
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 1, REPO)
    assert "OpenSandbox Issue execution" in diagram
    assert "Local LLM call: isolated" in diagram
    assert route.creates == route.pushes == route.prompts == []
    assert git(route.source, "rev-parse", "HEAD") == route.main
    assert git(route.source, "status", "--porcelain") == "?? local-only.txt"
    assert git(route.remote, "for-each-ref", "--format=%(refname)", "refs/heads") == "refs/heads/main\nrefs/heads/release/R"


def test_sibling_rejects_a_pack_with_unrequested_history(configured_route, tmp_path):
    route, _ = configured_route
    with (tmp_path / "source.pack").open("wb") as pack:
        subprocess.run(["git", "pack-objects", "--stdout", "--revs"], cwd=route.writer, input=(route.release + "\n").encode(), stdout=pack, check=True)
    with pytest.raises(RuntimeError, match="inventory differs from the pinned commit and tree"):
        _prepare(tmp_path, route.release, frozenset())
    assert not (tmp_path / "checkout/value.txt").exists()


@pytest.mark.parametrize(
    ("durable", "turn_outcome", "start_confirmed"),
    [(False, "completed", True), (True, "completed", True), (True, "failed", True), (False, "refused", False), (False, "completed", False)],
)
def test_verified_codex_start_reaches_the_issue_runner_and_github(configured_route, tmp_path, monkeypatch, durable, turn_outcome, start_confirmed):
    route, socket_path = configured_route
    job_id = route.admit()
    model = "broker-confirmed-model"
    release = tmp_path / "notification-observed"
    rollout = tmp_path / "rollout.jsonl"
    rollout.touch()
    app_server = tmp_path / "codex-fixture"
    app_server.write_text(f"#!{sys.executable}\n" + dedent(f"""
        import json
        import sys
        import time
        from pathlib import Path

        def send(message):
            print(json.dumps(message), flush=True)

        history = []
        for line in sys.stdin:
            request = json.loads(line)
            if "id" not in request:
                continue
            method, params = request["method"], request["params"]
            if method == "turn/start":
                assert params["threadId"] == "native-thread"
                assert params["environments"] == environments
                if {turn_outcome!r} == "refused":
                    send({{"id": request["id"], "error": {{"code": -32602}}}})
                    continue
                turn = {{"id": "native-turn"}}
                if {start_confirmed!r}:
                    turn.update(status="inProgress", error=None)
                send({{"id": request["id"], "result": {{"turn": turn}}}})
                if {start_confirmed!r}:
                    deadline = time.monotonic() + 5
                    while not Path({str(release)!r}).exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    if not Path({str(release)!r}).exists():
                        sys.exit(1)
                send({{"method": "item/completed", "params": {{"threadId": "native-thread", "turnId": "native-turn",
                      "item": {{"type": "agentMessage", "text": "ACTION_SUMMARY: Edited the fixture."}}}}}})
                history = [dict(turn, status={turn_outcome!r})]
                send({{"method": "turn/completed", "params": {{"threadId": "native-thread", "turn": history[0]}}}})
                continue
            result = {{}}
            if method == "environment/info":
                result = {{"cwd": "file://" + cwd_from_executor}}
            elif method == "environment/add":
                cwd_from_executor = Path.cwd().parent.joinpath("executor-cwd").read_text()
            elif method in ("thread/start", "thread/read"):
                if method == "thread/start":
                    cwd, environments = params["cwd"], params["environments"]
                    assert params["ephemeral"] is {not durable!r}
                    assert params["config"]["shell_environment_policy"]["inherit"] == "none"
                    assert set(params["config"]["shell_environment_policy"]["set"]) == {{"PATH", "HOME", "TMPDIR"}}
                result = {{"model": {model!r}, "cwd": cwd, "approvalPolicy": "never", "sandbox": {{"type": "dangerFullAccess"}},
                           "thread": {{"id": "native-thread", "ephemeral": {not durable!r}, "status": {{"type": "idle"}},
                                       "turns": history, "environments": environments, "path": {str(rollout)!r}}}}}
            send({{"id": request["id"], "result": result}})
    """).lstrip())
    app_server.chmod(0o700)

    def comment(repository, number, body):
        assert (repository, number) == (REPO, 1)
        assert "- Backend: `isolated`" in body
        assert f"- Model: `{model}`" in body
        assert notification_marker(job_id) in body
        assert route.jobs.get(job_id).invocation_outcome is None
        release.touch()

    route.github.add_comment_to_issue.side_effect = comment
    resources = resource_profile(tmp_path, monkeypatch)
    settings = sandbox.Settings(
        socket_path,
        os.getuid(),
        os.getuid(),
        tmp_path,
        "http://fixture.test",
        tmp_path / "unused",
        IMAGE,
        REPO,
        1,
        route.release,
        app_server,
        tmp_path,
        model,
        "case.txt",
        43000,
        44000,
        7200,
        resources,
        retain_codex_session=durable,
        repair_test_case="repair.txt",
        controller_version="codex-cli 0.180.0",
    )
    before = {name: identity(b"test") for name in ("scripts/test.sh", "case.txt", "repair.txt")}
    delta = b"verified edit\n"
    label, state = "", "Running"

    def respond(request):
        nonlocal label, state
        path = request.url.path
        if request.url.host == "fixture.test":
            if "OPEN-SANDBOX-API-KEY" not in request.headers:
                return httpx.Response(401)
            if path.endswith("/pause"):
                state = "Paused"
                return httpx.Response(202)
            if request.method == "POST":
                payload = json.loads(request.content)
                label = payload["metadata"]["autocoder-lease"]
                assert set(payload["env"]) == {"EXECD_ACCESS_TOKEN"}
                assert payload["resourceLimits"] == resources.limits
                return httpx.Response(202, json={"id": "fixture-sibling"})
            if path.endswith("/44772"):
                return httpx.Response(200, json={"endpoint": "127.0.0.1:43000/proxy/44772"})
            if path.endswith("/8080"):
                return httpx.Response(200, json={"endpoint": "127.0.0.1:43001"})
            return httpx.Response(200, json={"id": "fixture-sibling", "metadata": {"autocoder-lease": label}, "image": {"uri": IMAGE}, "status": {"state": state}})
        assert request.url.host == "127.0.0.1"
        assert "OPEN-SANDBOX-API-KEY" not in request.headers
        if request.url.port == 43001:
            return httpx.Response(401)
        assert request.url.port == 43000
        if request.method == "GET":
            return httpx.Response(404 if "X-EXECD-ACCESS-TOKEN" in request.headers else 401)
        if path.endswith("/files/upload"):
            return httpx.Response(200)
        payload = json.loads(request.content)
        argv = payload["argv"]
        if payload["background"]:
            assert argv[:2] == ["/usr/bin/env", "-i"]
            assert argv[argv.index("--ws-token-sha256") + 1].isalnum()
            (tmp_path / "executor-cwd").write_text(payload["cwd"])
            events = [{"type": "init", "id": "fixture-executor"}, {"type": "execution_complete"}]
        else:
            mode = "read-changes" if argv[-5:-4] == ["read-changes"] else argv[-4]
            output = {
                "prepare": snapshot_wire(before),
                "collect": snapshot_wire({**before, "new.txt": identity(delta)}),
                "codex-distribution": json.dumps("/fixture/codex"),
                "resources": CGROUP_SAMPLE,
                "read-changes": json.dumps(base64.b64encode(delta).decode()),
                "test": "0",
            }.get(mode, "")
            if argv[-1] == "--version":
                output = settings.controller_version
            elif argv[-1] == "--help":
                output = "--listen <URL>\n--ws-auth <MODE>\n--ws-token-sha256 <HASH>"
            events = [{"type": "stdout", "text": output}, {"type": "execution_complete", "exit_code": 0}]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(json.dumps(event) + "\n\n" for event in events))

    @asynccontextmanager
    async def executor_relay(port):
        assert port == 43001
        yield "ws://fixture-executor.test"

    monkeypatch.setattr(sandbox, "executor_relay", executor_relay)

    async def replay():
        # Replace the socket transport, keeping both production frame handlers.
        inbound = Queue()
        outbound = Queue()
        reader = asyncio.StreamReader()

        class WorkerSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.shutdown(socket.SHUT_WR)

            def settimeout(self, timeout):
                self.timeout = timeout

            def connect(self, path):
                assert path == str(socket_path)

            def getsockopt(self, level, option, size):
                assert (level, option, size) == (socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
                return struct.pack("iII", os.getpid(), os.getuid(), os.getgid())

            def sendall(self, data):
                inbound.put(bytes(data))

            def recv(self, size):
                if not self.pending:
                    self.pending = outbound.get(timeout=min(10, self.timeout))
                result, self.pending = self.pending[:size], self.pending[size:]
                return result

            def shutdown(self, how):
                assert how == socket.SHUT_WR
                inbound.put(b"")

            pending = b""

        class BrokerWriter:
            def get_extra_info(self, key):
                assert key == "socket"
                return worker_socket

            def write(self, data):
                outbound.put(data)

            def close(self):
                outbound.put(b"")

            async def drain(self):
                pass

            async def wait_closed(self):
                pass

        worker_socket = WorkerSocket()
        monkeypatch.setattr(opensandbox_issue, "socket", SimpleNamespace(socket=lambda *_: worker_socket, **{name: getattr(socket, name) for name in ("AF_UNIX", "SOCK_STREAM", "SOL_SOCKET", "SO_PEERCRED", "SHUT_WR")}))

        with ThreadPoolExecutor(max_workers=1) as worker:
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http, asyncio.TaskGroup() as tasks:
                broker = sandbox.Broker(settings, http, sandbox.SandboxAPI(http, settings.api, "fixture-control", 43000, 44000), sandbox.LeaseJournal(tmp_path / "broker.sqlite", REPO, resources))
                connection = tasks.create_task(broker.connection(reader, BrokerWriter()))
                result = worker.submit(route.run, job_id)
                async with asyncio.timeout(20):
                    while not connection.done() or not result.done():
                        while not inbound.empty():
                            data = inbound.get_nowait()
                            if data:
                                reader.feed_data(data)
                            else:
                                reader.feed_eof()
                        await asyncio.sleep(0.01)
                    return result.result()

    job = asyncio.run(replay())
    expected = InvocationOutcome.COMPLETED if turn_outcome == "completed" else InvocationOutcome.FAILED
    assert job.invocation_outcome is expected
    assert state == "Paused"
    events = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=1).events
    calls = [event for event in events if event.stage_id == "llm.local-execution"]
    if not start_confirmed:
        route.github.add_comment_to_issue.assert_not_called()
        assert route.jobs.get_start_notification(job_id) is None
        assert calls == []
        (opened,) = [event for event in events if event.stage_id == "issue.opensandbox" and event.kind == EventKind.EXECUTION_STARTED.value]
        (execution,) = [event for event in events if event.execution_id == opened.execution_id and event.kind == EventKind.EXECUTION_FINISHED.value]
        assert execution.outcome == expected.value
    else:
        _wait_for_state(route.jobs, job_id, StartNotificationState.CONFIRMED)
        route.github.add_comment_to_issue.assert_called_once()
        retained = route.jobs.get_start_notification(job_id)
        assert (retained.backend_name, retained.model_name) == ("isolated", model)
        assert [(event.kind, event.outcome, event.facts["model"], event.facts["invocation_id"]) for event in calls] == [
            (EventKind.STAGE_STARTED.value, None, model, job.execution_incarnation),
            (EventKind.STAGE_RESULT.value, expected.value, model, job.execution_incarnation),
        ]
        assert [(event.facts["backend"], event.facts["backend_type"], event.facts["provider"]) for event in calls] == [
            ("isolated", OPENSANDBOX_PROVIDER, "codex"),
            ("isolated", OPENSANDBOX_PROVIDER, "codex"),
        ]
        with patch("auto_coder.dashboard.ui") as ui:
            assert "Local LLM call: isolated" in _mounted_detail(ui, "issue", 1, REPO)
    if expected is InvocationOutcome.COMPLETED:
        assert (Path(job.workspace_path) / "new.txt").read_bytes() == delta
    assert route.creates == route.pushes == route.prompts == []


def _provide_offline_no_change_verification(route, job, monkeypatch):
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts
    from auto_coder.specification_product_verification import ProductVerificationService

    def review(role, prompt):
        evidence = json.loads(prompt.split("Exact verification input:\n", 1)[1])
        assert role == "pr"
        assert evidence["product"]["sha"] == job.source_commit
        assert evidence["product_files"]["value.txt"] == "admitted\n"
        assert [item["requirement_id"] for item in evidence["requirements"]] == ["REQ-001"]
        return json.dumps({"requirements": [{"requirement_id": "REQ-001", "disposition": "verified", "observed_behavior": "The product already contains the admitted value.", "anchors": [{"path": "value.txt", "start_line": 1, "end_line": 1}], "test_target": None}]})

    def check_ci(github, target, **_kwargs):
        assert github is route.github
        assert (target.repository, target.branch, target.sha, target.pr_number) == (REPO, job.implementation_target_branch, job.source_commit, None)

    fixture_api = route.github.api_for.side_effect

    def api_for(repository, **kwargs):
        api = fixture_api(repository, **kwargs)
        if repository == REPO:
            api.git.get_ref = lambda owner, name, ref: {"ref": "refs/" + ref, "object": {"type": "commit", "sha": git(route.remote, "rev-parse", "refs/" + ref)}}
        return api

    route.github.api_for.side_effect = api_for
    monkeypatch.setattr("auto_coder.specification_product_review.parse_github_repo_from_url", lambda url: REPO if url == job.publication_remote else None)
    monkeypatch.setattr("auto_coder.specification_product_verification.reviewer_policy", lambda: ("fixture", False))
    monkeypatch.setattr("auto_coder.specification_product_verification.check_product_ci", check_ci)
    monkeypatch.setattr("auto_coder.managed_no_change.product_verifier", lambda github, checkout: ProductVerificationService(github, ManagedImplementationContracts(github), checkout, reviewer=review))


@pytest.mark.parametrize(
    "case,output,changed,durable,expected",
    [
        ("refusal", "CANNOT_FIX", False, True, InvocationOutcome.CANNOT_FIX),
        pytest.param("refusal-with-edits", "CANNOT_FIX", True, True, InvocationOutcome.CANNOT_FIX, id="refusal-with-edits"),
        ("success", "ACTION_SUMMARY: Updated value.txt", True, False, InvocationOutcome.COMPLETED),
        ("malformed", "ACTION_SUMMARY: Updated value.txt\nExtra summary line", True, False, InvocationOutcome.FAILED),
        ("multiline-redaction", "ACTION_SUMMARY: Updated. Bearer\nCANNOT_FIX", True, False, InvocationOutcome.FAILED),
        ("blank-final", " \t", True, False, InvocationOutcome.FAILED),
        pytest.param("empty-success", "ACTION_SUMMARY: Already implemented", False, False, InvocationOutcome.COMPLETED, id="empty-success"),
        ("empty-acceptance-fails", "ACTION_SUMMARY: Already implemented", False, False, InvocationOutcome.FAILED),
        ("empty-baseline-passes", "ACTION_SUMMARY: Already implemented", False, False, InvocationOutcome.FAILED),
        ("empty-malformed", "ACTION_SUMMARY:", False, False, InvocationOutcome.FAILED),
        ("no-final", None, False, False, InvocationOutcome.FAILED),
        ("failed-turn", "CANNOT_FIX", False, False, InvocationOutcome.FAILED),
        ("lost-turn", "CANNOT_FIX", False, False, InvocationOutcome.FAILED),
        ("lost-receipt", "CANNOT_FIX", False, False, InvocationOutcome.FAILED),
    ],
)
def test_terminal_outcome_from_app_server_through_issue_job(configured_route, tmp_path, monkeypatch, case, output, changed, durable, expected):
    route, socket_path = configured_route
    (route.writer / "scripts").mkdir()
    accepted_value = "admitted" if case in {"empty-success", "empty-baseline-passes", "empty-malformed"} else "implemented"
    (route.writer / "scripts/test.sh").write_text(f'test "$(cat value.txt)" = {accepted_value}\n')
    git(route.writer, "add", "scripts/test.sh")
    route.advance("admitted")
    if durable:
        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SESSION_ISSUE", f"{REPO}#1")
    job_id = route.admit()
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    checkout = sibling / "checkout"
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    codex = tmp_path / "fixture-app-server"
    codex.write_text(f"#!{sys.executable}\n" + f"case, output, changed, checkout = {(case, output, changed, str(checkout))!r}\n" + """\
import json
import os
import sys
from pathlib import Path

def send(value):
    print(json.dumps(value), flush=True)

def message(text, *, thread="thread-1", turn="turn-1", phase="final_answer"):
    send({"method": "item/completed", "params": {"threadId": thread, "turnId": turn,
          "item": {"type": "agentMessage", "text": text, "phase": phase}}})

for line in sys.stdin:
    request = json.loads(line)
    method, params = request["method"], request.get("params", {})
    reply = {}
    if method == "initialized":
        continue
    if method == "environment/add":
        bearer = params["authBearerToken"]
    if method == "environment/info":
        reply = {"cwd": "file://" + Path(checkout).with_name("remote-cwd").read_text()}
    if method == "thread/start":
        thread = dict(id="thread-1", ephemeral=params["ephemeral"], turns=[], status={"type": "idle"},
                      environments=params["environments"])
        reply = dict(thread=thread, cwd=params["cwd"], model=params["model"], approvalPolicy="never",
                     sandbox={"type": "dangerFullAccess"})
    if method == "thread/read":
        rollout = Path(os.environ["CODEX_HOME"]) / "rollout-fixture.jsonl"
        rollout.touch()
        reply = {"thread": dict(thread, path=str(rollout), turns=[completed])}
    if method == "turn/start":
        if changed:
            value = "partial" if case == "refusal-with-edits" else "implemented"
            Path(checkout, "value.txt").write_text(value + "\\n")
        message("Earlier progress", phase="commentary")
        if case == "blank-final":
            message("ACTION_SUMMARY: Earlier plausible summary", phase=None)
        if output is not None:
            message(output if case != "success" else output + " Bearer " + bearer)
        if case == "blank-final":
            message("ACTION_SUMMARY: Later phase-less summary", phase=None)
        message("CANNOT_FIX", phase="commentary")
        message("ACTION_SUMMARY: Wrong turn", turn="turn-2")
        message("ACTION_SUMMARY: Wrong thread", thread="thread-2")
        send({"method": "item/agentMessage/delta", "params": {"threadId": "thread-1", "turnId": "turn-1", "delta": "CANNOT_FIX"}})
        send({"id": request["id"], "result": {"turn": {"id": "turn-1", "status": "inProgress", "error": None}}})
        if case == "lost-turn":
            break
        completed = dict(id="turn-1", status="failed" if case == "failed-turn" else "completed", error=None)
        send({"method": "turn/completed", "params": {"threadId": "thread-1", "turn": completed}})
        continue
    send({"id": request["id"], "result": reply})
""")
    codex.chmod(0o700)
    events = []

    async def offline(*_args, **_kwargs):
        pass

    class Lifecycle:
        require_auth = wait_ready = staticmethod(offline)

        async def create(self, *_args):
            return "sandbox-1"

        async def endpoint(self, _identifier, port):
            return "127.0.0.1:43000/proxy/44772" if port == 44772 else "127.0.0.1:43001"

        async def pause(self, identifier, image, _label):
            assert (identifier, image) == ("sandbox-1", IMAGE)
            events.append("pause")

    class Execd:
        def __init__(self, *_args):
            pass

        require_auth = start_background = staticmethod(offline)

        async def upload_source(self, name, pack):
            if name.endswith("/source.pack"):
                (sibling / "source.pack").write_bytes(pack.read())
                (sibling / "remote-cwd").write_text(str(Path(name).parent / "checkout"))

        async def snapshot(self, argv, emit, *, uid):
            mode, _root, revision, arg = argv[-4:]
            assert revision == route.release
            with redirect_stdout(StringIO()) as wire:
                if mode == "prepare":
                    assert uid == 1000
                    payload._prepare(sibling, revision, frozenset(json.loads(arg)), wire=True)
                else:
                    assert mode == "collect" and uid == 0
                    events.append("collect")
                    payload._emit_snapshot(payload._snapshot(checkout, revision, frozenset(), set(), set()))
            emit(wire.getvalue())

        async def command(self, argv, **_options):
            if argv[-1] == "--version":
                return "codex-cli 0.180.0"
            if argv[-1] == "--help":
                return "--listen <URL>\n--ws-auth <MODE>\n--ws-token-sha256 <HASH>"
            mode, _root, revision, arg = argv[-4:]
            if mode == "resources":
                return CGROUP_SAMPLE
            if mode == "codex-distribution":
                return json.dumps("/usr/local/bin/codex")
            if mode == "test":
                events.append("acceptance")
                return str(subprocess.run(["bash", "scripts/test.sh", arg], cwd=checkout).returncode)
            if mode == "read-changes":
                return json.dumps(payload._read_slice(checkout, revision, *json.loads(arg)))
            assert mode in {"init", "executor-home", "seal-instance"}

    @asynccontextmanager
    async def relay(_port):
        yield "ws://fixture"

    monkeypatch.setattr(sandbox, "Execd", Execd)
    monkeypatch.setattr(sandbox, "executor_relay", relay)
    monkeypatch.setattr(sandbox, "require_executor_auth", offline)
    resources = resource_profile(tmp_path, monkeypatch)
    settings = sandbox.Settings(
        socket_path,
        os.getuid(),
        os.getuid(),
        tmp_path,
        "offline",
        tmp_path / "unused",
        IMAGE,
        REPO,
        1,
        route.release,
        codex,
        codex_home,
        "fixture",
        "scripts/test.sh",
        40000,
        60000,
        7200,
        resources,
        retain_codex_session=durable,
        require_failing_baseline=case == "empty-baseline-passes",
        repair_test_case="scripts/test.sh",
        controller_version="codex-cli 0.180.0",
    )
    journal = sandbox.LeaseJournal(tmp_path / "leases.sqlite", "fixture", resources)

    async def run():
        service = sandbox.Broker(settings, None, Lifecycle(), journal)
        loop = asyncio.get_running_loop()
        incoming = asyncio.StreamReader()
        outgoing = Queue()

        class Peer:
            def getsockopt(self, level, option, size):
                assert (level, option, size) == (socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                return struct.pack("iII", os.getpid(), os.getuid(), os.getgid())

        class BrokerWriter(Peer):
            disconnected = False

            def get_extra_info(self, name):
                assert name == "socket"
                return self

            def write(self, data):
                if case == "lost-receipt" and b'"status": "completed"' in data:
                    self.disconnected = True
                if self.disconnected:
                    raise BrokenPipeError("fixture disconnect before the completion receipt")
                outgoing.put(data)

            drain = offline

            def close(self):
                outgoing.put(b"")

        class WorkerSocket(Peer):
            buffered = b""

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                self.shutdown(socket.SHUT_WR)

            def connect(self, path):
                assert path == str(socket_path)

            def settimeout(self, _seconds):
                pass

            def sendall(self, data):
                loop.call_soon_threadsafe(incoming.feed_data, data)

            def recv(self, size):
                if not self.buffered:
                    self.buffered = outgoing.get(timeout=10)
                data, self.buffered = self.buffered[:size], self.buffered[size:]
                return data

            def shutdown(self, how):
                assert how == socket.SHUT_WR
                loop.call_soon_threadsafe(incoming.feed_eof)

        class SocketModule:
            def __getattr__(self, name):
                return getattr(socket, name)

            def socket(self, family, kind):
                assert (family, kind) == (socket.AF_UNIX, socket.SOCK_STREAM)
                return WorkerSocket()

        # Replace socket I/O while running the actual broker and client framing.
        monkeypatch.setattr(opensandbox_issue, "socket", SocketModule())
        # Join the worker directly so shutdown also works when the loop's
        # socket wakeup is restricted.
        with ThreadPoolExecutor(max_workers=1) as executor:
            operation = asyncio.create_task(service.connection(incoming, BrokerWriter()))
            worker = executor.submit(route.run, job_id)
            try:
                while not worker.done():
                    await asyncio.sleep(0.01)
                return worker.result()
            finally:
                incoming.feed_eof()
                await asyncio.wait_for(operation, 5)

    job = asyncio.run(run())
    result = route.jobs.get_result_artifact(job.result_reference)
    assert job.invocation_outcome is result.outcome is expected
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=1)
    invocations = [event for event in trace.events if event.stage_id == "llm.local-execution" and event.outcome is not None]
    malformed_cases = {"malformed", "multiline-redaction"}
    if case == "empty-baseline-passes":
        assert invocations == []
    else:
        (invocation,) = invocations
        assert invocation.outcome == ("completed" if expected is not InvocationOutcome.FAILED or case in malformed_cases else "failed")
    assert journal.active() is None
    if case in {"no-final", "blank-final", "failed-turn", "lost-turn"}:
        assert events == ["pause"]
    elif case == "empty-baseline-passes":
        assert events == ["acceptance", "pause"]
    elif case == "empty-acceptance-fails":
        assert events == ["collect", "acceptance", "pause"]
    elif (changed or case == "empty-success") and expected is not InvocationOutcome.CANNOT_FIX:
        assert events == ["collect", "acceptance", "collect", "pause"]
    else:
        assert events == ["collect", "pause"]
    archive = [json.loads(line) for line in next(tmp_path.glob("*.jsonl")).read_text().splitlines()]
    if expected is InvocationOutcome.CANNOT_FIX:
        assert result.output == "CANNOT_FIX"
        assert archive[-1]["outcome"] == "cannot_fix"
        workspace = Path(job.workspace_path)
        assert git(workspace, "status", "--porcelain") == ("M value.txt" if changed else "")
        if changed:
            assert (workspace / "value.txt").read_text() == (checkout / "value.txt").read_text() == "partial\n"
            assert subprocess.run(["bash", "scripts/test.sh"], cwd=checkout, check=False).returncode == 1
            assert (codex_home / "rollout-fixture.jsonl").is_file()
        route.finalize(job_id)
    elif case == "empty-success":
        manifest = json.loads(result.output)
        assert manifest["output"] == output
        assert manifest["changed_files"] == {}
        assert git(Path(job.workspace_path), "status", "--porcelain") == ""
        remote_refs = git(route.remote, "show-ref")
        _provide_offline_no_change_verification(route, job, monkeypatch)
        finalized = route.finalize(job_id)
        assert finalized.disposition == "no_change", finalized.diagnostic
        assert finalized.verification_id and finalized.pr_number is None
        settled = route.jobs.get(job_id)
        assert (settled.state, settled.diagnostic) == (LocalJobState.SETTLED, "no_change")
        for name in ("commit", "publication"):
            assert route.jobs.get_effect_strict(job_id, job.execution_incarnation, name).state == "skipped"
        assert route.jobs.get_effect_strict(job_id, job.execution_incarnation, "push") is None
        trace_events = get_trace_collector().get_snapshot().events
        (finalization,) = [event for event in trace_events if event.stage_id == "issue.local-publication-finalization" and event.facts["job_id"] == job_id]
        assert (finalization.outcome, finalization.facts["disposition"], finalization.facts["pr_number"]) == ("completed", "no_change", None)
        assert git(route.remote, "show-ref") == remote_refs
    elif expected is InvocationOutcome.COMPLETED:
        manifest = json.loads(result.output)
        assert manifest["output"] == output + " [redacted]"
        assert manifest["opensandbox_durable_session"] is False
        assert set(manifest["changed_files"]) == {"value.txt"}
        assert Path(job.workspace_path, "value.txt").read_text() == "implemented\n"
    else:
        assert ("IssueJobWorkspaceError" if case in malformed_cases else "OpenSandboxIssueError") in result.output
        if case == "malformed":
            assert "Extra summary line" in result.output
        elif case == "multiline-redaction":
            assert "ACTION_SUMMARY: Updated. [redacted]\n[redacted]" in result.output
        elif case == "lost-receipt":
            assert archive[-1]["outcome"] == "failed"
            assert "OpenSandbox broker disconnected before returning a result" in result.output
        else:
            assert "OpenSandbox broker reported a failed job" in result.output
    assert route.creates == route.pushes == route.prompts == []


@pytest.mark.parametrize(
    "result, diagnostic",
    [
        ({"status": "failed", "uid": None, "turn_completed": False}, "broker reported a failed job"),
        ({"status": "interrupted", "uid": None, "turn_completed": False}, "Invalid OpenSandbox result status"),
        ({"status": "provisional", "uid": None, "turn_completed": False}, "no verified turn completion"),
        ({"status": "provisional", "uid": 0, "turn_completed": True}, "did not complete as a non-root user"),
    ],
)
def test_result_status_and_turn_completion_have_distinct_diagnostics(result, diagnostic):
    from auto_coder.opensandbox_issue import OpenSandboxIssueError, _validate_result

    identity = {"protocol": opensandbox_issue._PROTOCOL, "job_id": "fixture"}
    with pytest.raises(OpenSandboxIssueError, match=diagnostic):
        _validate_result({**identity, "cleanup_confirmed": False, **result}, identity)


@pytest.mark.parametrize("fault", ["missing", "peer", "lost", "foreign-start", "failed", "no-turn", "no-cleanup", "wrong-revision", "root", "empty", "unchanged", "escape", "ignored", "missing-receipt"])
def test_broker_failure_cannot_publish_or_fall_back(configured_route, monkeypatch, fault):
    route, socket_path = configured_route
    route.backend_file.write_text('[backend]\norder = ["isolated", "codex-exec-cloud"]\n[backends.isolated]\nbackend_type = "codex-opensandbox"\n')
    job_id = route.admit()
    post_start = fault in {"empty", "unchanged", "escape", "ignored", "missing-receipt"}

    def respond(request, source):
        result = completed(request, [edit("valid.txt")])
        if fault == "lost":
            return None
        if post_start:
            result["started"] = {**execution_identity(request), "status": "started", "model": "fixture-provider-model"}
        if fault == "foreign-start":
            result["started"] = {**execution_identity(request), "execution_incarnation": "foreign", "status": "started", "model": "fixture-provider-model"}
        if fault == "failed":
            result["status"] = "failed"
        if fault == "no-turn":
            result["turn_completed"] = False
        if fault == "no-cleanup":
            result["cleanup_confirmed"] = False
        if fault == "wrong-revision":
            result["source_commit"] = "0" * 40
        if fault == "root":
            result["uid"] = 0
        if fault == "empty":
            result["changes"] = []
            result["output"] = "ACTION_SUMMARY:"
        if fault == "unchanged":
            result["changes"] = [edit("value.txt", b"release\n")]
        if fault == "escape":
            result["changes"].append(edit(".git/config"))
        if fault == "missing-receipt":
            result["missing_receipt"] = True
        if fault == "ignored":
            result["changes"] = [edit(".gitignore", b"valid.txt\n"), edit("valid.txt")]
        return result

    if fault == "missing":
        job = route.run(job_id)
    elif fault == "peer":
        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_BROKER_UID", str(os.getuid() + 1))
        with socket.socket(socket.AF_UNIX) as listener:
            listener.settimeout(5)
            listener.bind(str(socket_path))
            try:
                listener.listen(1)
                job = route.run(job_id)
                with listener.accept()[0] as connection:
                    assert connection.recv(1) == b""
            finally:
                socket_path.unlink()
    else:
        with broker(socket_path, respond, expect_no_ack=fault in {"foreign-start", "empty", "unchanged", "escape", "ignored"}):
            job = route.run(job_id)
    assert job.invocation_outcome is InvocationOutcome.FAILED
    result = route.jobs.get_result_artifact(job.result_reference)
    assert "OpenSandboxIssueError" in result.output
    if fault == "failed":
        assert "OpenSandbox broker reported a failed job" in result.output
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=1)
    (execution,) = [event for event in trace.events if event.stage_id == "issue.opensandbox"]
    (finished,) = [event for event in trace.events if event.execution_id == execution.execution_id and event.kind == EventKind.EXECUTION_FINISHED.value]
    assert finished.outcome == "failed"
    calls = [event for event in trace.events if event.stage_id == "llm.local-execution"]
    if post_start:
        assert [(event.kind, event.outcome, event.facts["model"]) for event in calls] == [
            (EventKind.STAGE_STARTED.value, None, "fixture-provider-model"),
            (EventKind.STAGE_RESULT.value, "failed", "fixture-provider-model"),
        ]
    else:
        assert calls == []
        assert route.jobs.get_start_notification(job_id) is None
    if fault == "escape":
        assert not (Path(job.workspace_path) / "valid.txt").exists()
    route.finalize(job_id)
    assert route.creates == route.pushes == route.prompts == []
    assert git(route.source, "status", "--porcelain") == ""


@pytest.mark.parametrize("continuous", [False, True], ids=["fixture", "continuous"])
@pytest.mark.parametrize("explicit", [False, True], ids=["worker", "explicit"])
def test_pool_switch_selects_new_jobs_and_keeps_previous_cloud_owner(configured_route, monkeypatch, continuous, explicit):
    from auto_coder.automation_engine import Candidate
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.opensandbox_session_binding import Admission, admission_digest

    route, _ = configured_route
    executing = []
    monkeypatch.setattr(_Broker, "issue_eligible", lambda *_: BrokerIssueScope(True, continuous))
    route.github.get_branch_tip_sha_strict.side_effect = lambda _, branch: git(route.remote, "rev-parse", f"refs/heads/{branch}")

    def admit(number):
        result = route.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(route.snapshots[number]), 0), route.engine.config, explicit_only=explicit, origin="worker")
        assert result.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED, result
        return result.dispatch_result.provider_reference

    def execute(_broker, request, workspace, identity, pack, _seconds, **_kwargs):
        assert request["source_commit"] == identity["source_commit"]
        assert pack.read(4) == b"PACK"
        executing.append(request["job_id"])
        if continuous:
            assignment = Admission(**request["admission"])
            assert identity["admission_digest"] == admission_digest(request)
            assert (assignment.backend, assignment.provider, assignment.kind) == ("isolated", OPENSANDBOX_PROVIDER, "issue_implementation")
        else:
            assert "admission" not in request
        (workspace / "job.txt").write_text("implemented " + request["work_branch"] + "\n")
        return OpenSandboxResult("ACTION_SUMMARY: Implemented fixture", continuous)

    monkeypatch.setattr(_Broker, "execute", execute)
    for selector in ("ISSUE", "DIFFICULT_ISSUE", "SESSION_ISSUE", "SESSION_PR", "REPOSITORY"):
        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_" + selector, f"{REPO}#1")
    route.backend_file.write_text('[backend]\norder = ["codex-exec-cloud"]\n')
    cloud_id = admit(1)
    assert route.jobs.get(cloud_id).backend_name == "codex-exec-cloud"

    route.backend_file.write_text('[backend]\norder = ["isolated"]\n[backends.isolated]\nbackend_type = "codex-opensandbox"\n')
    route.reopen()
    sandbox_id = admit(2)
    assert route.jobs.get(sandbox_id).backend_name == "isolated"
    assert bool(route.jobs.get(sandbox_id).opensandbox_route) is continuous
    cloud = route.run(cloud_id)

    route.backend_file.write_text('[backend]\norder = ["codex-exec-cloud"]\n')
    route.reopen()
    sandbox = route.run(sandbox_id)
    assert executing == [sandbox_id], sandbox

    assert cloud.invocation_outcome is sandbox.invocation_outcome is InvocationOutcome.COMPLETED
    assert cloud.backend_name == "codex-exec-cloud"
    assert len(route.prompts) == 1
    for job in (cloud, sandbox):
        trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=job.target_number)
        (handoff,) = [event for event in trace.events if event.stage_id == "issue.dispatch.local-job"]
        assert (handoff.facts["backend_name"], handoff.facts["backend_type"]) == (job.backend_name, OPENSANDBOX_PROVIDER if job == sandbox else "codex-exec-cloud")
        assert set(json.loads(route.jobs.get_result_artifact(job.result_reference).output)["changed_files"]) == {"job.txt"}


@pytest.mark.parametrize("difficult,explicit", [(False, False), (True, False), (True, True)])
def test_admitted_opensandbox_job_executes_after_default_changes(configured_route, monkeypatch, difficult, explicit):
    from dataclasses import replace

    from auto_coder.automation_engine import Candidate
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.local_job_handoff import LocalJobKind, LocalJobState
    from auto_coder.opensandbox_ci_repair import original_publication

    route, _ = configured_route
    if difficult:
        route.snapshots[1]["labels"].append({"name": "difficult"})
        route.backend_file.write_text('[backend]\norder = ["codex"]\n[backend_with_high_score_cloud]\norder = ["isolated"]\n' '[backends.isolated]\nbackend_type = "codex-opensandbox"\n')
    monkeypatch.setattr(_Broker, "issue_eligible", lambda *_: BrokerIssueScope(True))
    result = route.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(route.snapshots[1]), 0), route.engine.config, explicit_only=explicit, origin="worker")
    assert result.dispatch_result and result.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED, result.actions
    job_id = result.dispatch_result.provider_reference
    accepted = route.jobs.get(job_id)
    assert accepted.backend_name == "isolated"
    route.backend_file.write_text('[backend]\norder = ["codex-exec-cloud"]\n')
    route.reopen()

    def execute(_broker, request, workspace, identity, pack, _seconds, **_kwargs):
        assert request["job_id"] == job_id
        assert request["source_commit"] == identity["source_commit"] == route.release
        assert pack.read(4) == b"PACK"
        (workspace / "job.txt").write_text("implemented " + request["work_branch"] + "\n")
        if start := _kwargs.get("on_started"):
            start("fixture-model")
        return OpenSandboxResult("ACTION_SUMMARY: Implemented fixture", True)

    monkeypatch.setattr(_Broker, "execute", execute)
    job = route.run(job_id)
    assert (job.backend_name, job.upstream_incarnation) == ("isolated", accepted.upstream_incarnation)
    assert job.invocation_outcome is InvocationOutcome.COMPLETED
    assert route.prompts == []
    manifest = json.loads(route.jobs.get_result_artifact(job.result_reference).output)
    assert (manifest["output"], manifest["opensandbox_durable_session"]) == ("ACTION_SUMMARY: Implemented fixture", True)
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=1)
    assert any(event.stage_id == "llm.local-execution" and event.outcome == "completed" and event.facts["backend_type"] == OPENSANDBOX_PROVIDER for event in trace.events)
    publications = []
    monkeypatch.setattr(_Broker, "bind_session", lambda _broker, publication: publications.append(publication))
    published = route.finalize(job_id)
    assert published.disposition == "published", published
    assert route.jobs.get(job_id).state is LocalJobState.SETTLED
    repair = replace(job, kind=LocalJobKind.PR_CI_FAILURE, backend_name=OPENSANDBOX_PROVIDER, target_number=published.pr_number)
    assert publications == [original_publication(route.jobs, repair, REPO, job.work_branch)]


@pytest.mark.parametrize("difficult,hosted", [(False, False), (True, False), (True, True)])
def test_operator_retry_uses_the_configured_backend_within_its_policy(tmp_path, monkeypatch, configured_broker_socket, difficult, hosted):
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.opensandbox_issue import _Broker
    from tests.test_ordinary_cloud_read_deferral import PRODUCT, _operator_scenario

    scenario, _, old, operations, roles, reservation = _operator_scenario(tmp_path, monkeypatch, difficult)
    pool = '[backend]\norder = ["isolated"]\n[backends.isolated]\nbackend_type = "codex-opensandbox"\n'
    if difficult:
        order = ["isolated", "hosted"] if hosted else ["isolated"]
        pool += "[backend_with_high_score_cloud]\norder = " + json.dumps(order) + "\n"
    if hosted:
        pool += '[backends.hosted]\nbackend_type = "codex-exec-cloud"\nenvironment_id = "fixture-env"\n'
    (Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml").write_text(pool)

    with patch.object(_Broker, "issue_eligible", return_value=BrokerIssueScope(True)) as probe:
        result = scenario.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id="implementation-retry-operator")
    if difficult:
        probe.assert_not_called()
    else:
        probe.assert_called_once_with(PRODUCT, 17)
    dispatch = result.dispatch_result
    if difficult and not hosted:
        assert dispatch and dispatch.outcome is DispatchOutcome.FAILED, result
        assert dispatch.diagnostic == "provider_unavailable"
        assert scenario.jobs.issue_job_evidence(PRODUCT, 17) == ()
    else:
        assert dispatch and dispatch.outcome is DispatchOutcome.LOCAL_ACCEPTED, result
        assert (dispatch.backend_name, dispatch.provider) == (("hosted", "codex-exec-cloud") if hosted else ("isolated", OPENSANDBOX_PROVIDER))
        job = scenario.jobs.get(dispatch.provider_reference)
        (retry,) = scenario.routing.retry_requests(PRODUCT, 17)
        assert (job.upstream_attempt, job.implementation_execution_id) == (retry.attempt_id, retry.ownership_reference)
    assert roles.pending_implementation_bindings() == (reservation,)
    assert scenario.operations() == operations
    from auto_coder.cloud_run import CloudRunRepository

    assert CloudRunRepository(PRODUCT).list_for_issue(17) == [old]


@pytest.mark.parametrize("eligibility", [False, None], ids=["excluded", "unknown"])
def test_ordinary_operator_retry_uses_hosted_after_confirmed_fixture_exclusion(tmp_path, monkeypatch, eligibility):
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.opensandbox_issue import OpenSandboxIssueError
    from tests.test_ordinary_cloud_read_deferral import PRODUCT, _operator_scenario

    get_trace_collector().clear()
    scenario, *_ = _operator_scenario(tmp_path, monkeypatch, False)
    (Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml").write_text('[backend]\norder = ["isolated", "hosted"]\n[backends.isolated]\nbackend_type = "codex-opensandbox"\n' '[backends.hosted]\nbackend_type = "codex-exec-cloud"\nenvironment_id = "fixture-env"\n')
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", str(tmp_path / "synthetic.sock"))
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_BROKER_UID", str(os.getuid()))
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_IMAGE", IMAGE)
    checked = []

    def probe(_broker, repository, number):
        checked.append((repository, number))
        if eligibility is None:
            raise OpenSandboxIssueError("fixture scope read unavailable")
        return BrokerIssueScope(eligibility)

    monkeypatch.setattr(_Broker, "issue_eligible", probe)
    result = scenario.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id="implementation-retry-scope")
    assert checked == [(PRODUCT, 17)]
    dispatch = result.dispatch_result
    assert dispatch
    if eligibility is None:
        assert dispatch.outcome is DispatchOutcome.DEFERRED and dispatch.diagnostic == "OpenSandbox broker scope unavailable"
        assert scenario.jobs.issue_job_evidence(PRODUCT, 17) == ()
    else:
        assert (dispatch.outcome, dispatch.provider, dispatch.backend_name) == (DispatchOutcome.LOCAL_ACCEPTED, "codex-exec-cloud", "hosted"), result
    trace = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17)
    exclusions = [event for event in trace.events if event.stage_id == "issue.dispatch.opensandbox-scope"]
    if eligibility is False:
        (exclusion,) = exclusions
        assert exclusion.outcome == "skipped" and exclusion.facts["provider_started"] is False
    else:
        assert not exclusions
        return
    (offered,) = scenario.jobs.issue_job_evidence(PRODUCT, 17)
    (retry,) = scenario.routing.retry_requests(PRODUCT, 17)
    assert (offered.job.upstream_attempt, offered.job.implementation_execution_id) == (retry.attempt_id, retry.ownership_reference)


@pytest.mark.parametrize("isolated", [True, False])
def test_conflict_admission_requires_positive_provider_evidence_for_published_alias(configured_route, monkeypatch, isolated):
    from auto_coder.opensandbox_issue import _Broker
    from auto_coder.pr_processor import _conflict_ownership_deferral
    from auto_coder.pr_repair_dispatch import RepairDisposition

    route, _ = configured_route
    if not isolated:
        route.backend_file.write_text('[backend]\norder = ["local-alias"]\n[backends.local-alias]\nbackend_type = "codex"\n')

    def execute(_broker, request, workspace, *_, **_kwargs):
        (workspace / "job.txt").write_text("implementation\n")
        if start := _kwargs.get("on_started"):
            start("fixture-model")
        return OpenSandboxResult("ACTION_SUMMARY: Implemented fixture", True)

    monkeypatch.setattr(_Broker, "execute", execute)
    job = route.run(route.admit())
    with patch.object(_Broker, "bind_session"):
        published = route.finalize(job.job_id)
    assert published.disposition == "published", published
    assert (_conflict_ownership_deferral(REPO, published.pr_number, route.jobs) is not None) is isolated
    if isolated:
        route.backend_file.write_text('[backend]\norder = ["isolated"]\n[backends.isolated]\nbackend_type = "codex-exec-cloud"\n')
        with patch.object(IssueDispatchGuard, "inspect_local_job_authority", return_value=None):
            blocked = _conflict_ownership_deferral(REPO, published.pr_number, route.jobs)
        assert blocked and blocked.disposition is RepairDisposition.DEFERRED


def test_dispatch_read_loss_after_checkpoint_never_starts_reassigned_alias(configured_route, monkeypatch):
    from auto_coder.issue_local_job import IssueLocalJobAdapter

    route, _ = configured_route
    job_id = route.admit()
    route.backend_file.write_text('[backend]\norder = ["isolated"]\n[backends.isolated]\nbackend_type = "codex-exec-cloud"\n')
    read = IssueLocalJobAdapter._dispatch_authority
    observed = []

    def dispatch(job):
        observed.append(job.provider_entered)
        return None if job.provider_entered else read(job)

    monkeypatch.setattr(IssueLocalJobAdapter, "_dispatch_authority", staticmethod(dispatch))
    with patch.object(_Broker, "execute") as send:
        job = route.run(job_id)
        send.assert_not_called()
    assert observed[-1] is True and False in observed
    assert not route.prompts
    assert job.provider_entered and job.invocation_outcome is InvocationOutcome.FAILED


def test_empty_ordinary_pool_recovers_retained_opensandbox_job(configured_route, monkeypatch):
    from auto_coder.opensandbox_issue import retained_issue_handoff

    route, _ = configured_route
    monkeypatch.setattr(_Broker, "issue_eligible", lambda *_: BrokerIssueScope(True, continuous=True))
    job_id = route.admit()
    queued = route.jobs.get(job_id)
    assert queued.opensandbox_route == _Broker.configured().route(REPO)

    route.backend_file.write_text('[backend]\norder = []\n[backend_for_noedit]\norder = ["codex"]\n')
    route.reopen()
    route.github.get_branch_tip_sha_strict.side_effect = lambda _, branch: git(route.remote, "rev-parse", f"refs/heads/{branch}")

    def execute(request, workspace, _identity, _pack, _seconds, *, on_started):
        assert request["job_id"] == job_id and request["issue_number"] == queued.target_number
        assert request["admission"]["upstream_incarnation"] == queued.upstream_incarnation
        on_started("fixture-model")
        (workspace / "job.txt").write_text("recovered implementation\n")
        return OpenSandboxResult("ACTION_SUMMARY: Recovered implementation", True)

    with patch.object(_Broker, "execute", side_effect=execute) as send:
        job = route.run(job_id)

    send.assert_called_once()
    assert job.invocation_outcome is InvocationOutcome.COMPLETED
    assert (job.backend_name, job.upstream_incarnation, job.opensandbox_route) == ("isolated", queued.upstream_incarnation, queued.opensandbox_route)
    assert retained_issue_handoff(job).provider == OPENSANDBOX_PROVIDER
    assert route.prompts == []
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=job.target_number)
    (opened,) = [event for event in trace.events if event.stage_id == "issue.opensandbox" and event.kind == EventKind.EXECUTION_STARTED.value]
    assert opened.facts["job_id"] == job_id
    (finished,) = [event for event in trace.events if event.execution_id == opened.execution_id and event.kind == EventKind.EXECUTION_FINISHED.value]
    assert finished.outcome == "completed"


def test_dispatch_read_loss_at_association_leaves_durable_result_pending(configured_route, monkeypatch):
    from auto_coder.implementation_slots import ImplementationSlotRepository
    from auto_coder.local_job_handoff import LocalJobState

    route, _ = configured_route
    job_id = route.admit()

    def execute(_broker, request, workspace, *_, **_kwargs):
        (workspace / "job.txt").write_text("implemented " + request["work_branch"] + "\n")
        if start := _kwargs.get("on_started"):
            start("fixture-model")
        return OpenSandboxResult("ACTION_SUMMARY: Implemented fixture", True)

    monkeypatch.setattr(_Broker, "execute", execute)
    job = route.run(job_id)
    assert job.invocation_outcome is InvocationOutcome.COMPLETED
    associate = ImplementationSlotRepository.record_implementation_pr_if_current

    def lose_authority(self, *args):
        result = associate(self, *args)
        assert result
        fault.setattr(IssueDispatchGuard, "inspect_local_job_authority", lambda *_: None)
        return result

    with patch.object(_Broker, "bind_session") as bind:
        with monkeypatch.context() as fault:
            fault.setattr(ImplementationSlotRepository, "record_implementation_pr_if_current", lose_authority)
            pending = route.finalize(job_id)
        bind.assert_not_called()
        assert pending.disposition == "pending", pending
        assert route.jobs.get(job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
        assert route.jobs.get_effect(job_id, job.execution_incarnation, "opensandbox_session").state != "completed"
        published = route.finalize(job_id)
        assert published.disposition == "published", published
        bind.assert_called_once()
    assert len(route.creates) == 1
    assert route.jobs.get_effect(job_id, job.execution_incarnation, "opensandbox_session").state == "completed"
    assert route.jobs.get(job_id).state is LocalJobState.SETTLED


@pytest.mark.parametrize("fallback", [True, False])
def test_fixture_scope_rejection_precedes_local_job_transfer(configured_route, monkeypatch, fallback):
    from auto_coder.automation_engine import Candidate
    from auto_coder.issue_dispatch import DispatchOutcome

    route, _ = configured_route
    if fallback:
        route.backend_file.write_text('[backend]\norder = ["isolated", "codex-exec-cloud"]\n[backends.isolated]\nbackend_type = "codex-opensandbox"\n')
    probed = []

    def issue_eligible(_broker, repository, issue):
        probed.append((repository, issue))
        return BrokerIssueScope(issue == 1)

    monkeypatch.setattr(_Broker, "issue_eligible", issue_eligible, raising=False)
    first = route.jobs.get(route.admit(1))
    result = route.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(route.snapshots[2]), 0), route.engine.config, origin="worker")
    dispatch = result.dispatch_result
    assert probed == [(REPO, 1), (REPO, 2)]
    assert route.jobs.get(first.job_id) == first
    assert dispatch
    if fallback:
        assert (dispatch.outcome, dispatch.provider) == (DispatchOutcome.LOCAL_ACCEPTED, "codex-exec-cloud")
        assert route.jobs.get(dispatch.provider_reference).backend_name == "codex-exec-cloud"
    else:
        assert dispatch.outcome is DispatchOutcome.DEFERRED
        assert route.jobs.issue_job_evidence(REPO, 2) == ()
        assert IssueDispatchGuard().inspect(dispatch.identity, import_legacy=False) is None
    assert first.backend_name == "isolated" and not route.prompts
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=2)
    (refusal,) = [event for event in trace.events if event.stage_id == "issue.dispatch.opensandbox-scope"]
    assert refusal.outcome == "skipped" and refusal.facts["provider_started"] is False


def test_uncertain_execution_delivery_does_not_advance_the_candidate_pool(configured_route, monkeypatch):
    from auto_coder.opensandbox_issue import OpenSandboxIssueError

    route, _ = configured_route
    route.backend_file.write_text('[backend]\norder = ["isolated", "codex-exec-cloud"]\n[backends.isolated]\nbackend_type = "codex-opensandbox"\n')
    monkeypatch.setattr(_Broker, "issue_eligible", lambda *_: BrokerIssueScope(True))
    job_id = route.admit()

    def disconnect(_broker, request, *_):
        assert request["job_id"] == job_id
        raise OpenSandboxIssueError("Broker delivery outcome unavailable")

    monkeypatch.setattr(_Broker, "execute", disconnect)
    job = route.run(job_id)
    assert job.provider_entered and job.invocation_outcome is InvocationOutcome.FAILED
    route.finalize(job_id)
    (retained,) = route.jobs.issue_job_evidence(REPO, 1)
    assert retained.job.job_id == job_id and retained.job.backend_name == "isolated"
    assert not route.prompts and not route.creates


@pytest.mark.parametrize("fault", ["short-header", "short-body", "missing-end", "extra-data", "duplicate", "wrong-digest"])
def test_stream_rejects_incomplete_or_invalid_artifacts_before_import(tmp_path, fault):
    from io import BytesIO

    from auto_coder.opensandbox_issue import OpenSandboxIssueError, _import_changes

    workspace = tmp_path / "checkout"
    workspace.mkdir()
    original = workspace / "tracked.txt"
    original.write_bytes(b"before")
    change = edit("tracked.txt", b"after")
    body = change.pop("data")
    if fault == "wrong-digest":
        change["digest"] = "0" * 64
    header = json.dumps(change).encode()
    record = struct.pack("!I", len(header)) + header + body
    artifact = {
        "short-header": record[:10],
        "short-body": record[:-1],
        "missing-end": record,
        "extra-data": record + bytes(4) + b"extra",
        "duplicate": record * 2 + bytes(4),
        "wrong-digest": record + bytes(4),
    }[fault]
    spool = BytesIO(artifact)

    def read_exact(size):
        data = spool.read(size)
        if len(data) != size:
            raise OpenSandboxIssueError("truncated transfer")
        return data

    def finish():
        if spool.read(1):
            raise OpenSandboxIssueError("trailing bytes")

    with pytest.raises(OpenSandboxIssueError):
        _import_changes(workspace, read_exact, finish)
    assert original.read_bytes() == b"before"


def test_exact_pinned_source_pack_can_exceed_previous_wire_limit(tmp_path):
    import random
    from types import SimpleNamespace

    from auto_coder.opensandbox_issue import _source_pack

    workspace = tmp_path / "checkout"
    workspace.mkdir()
    git(workspace, "init", "--quiet", "-b", "issue-1-attempt-0")
    random_bytes = random.Random(3499)
    digest = hashlib.sha256()
    with (workspace / "large.bin").open("wb") as blob:
        for _ in range(65):
            block = random_bytes.randbytes(1024 * 1024)
            digest.update(block)
            blob.write(block)
    git(workspace, "add", "large.bin")
    git(workspace, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "Pinned fixture")
    revision = git(workspace, "rev-parse", "HEAD")
    job = SimpleNamespace(work_branch="issue-1-attempt-0", source_commit=revision)
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    with (sibling / "source.pack").open("w+b") as pack:
        assert _source_pack(job, workspace, pack) > 64 * 1024 * 1024
    _prepare(sibling, revision, frozenset())
    assert git(sibling / "checkout", "rev-parse", "HEAD") == revision
    with (sibling / "checkout/large.bin").open("rb") as imported:
        assert hashlib.file_digest(imported, "sha256").hexdigest() == digest.hexdigest()


@pytest.mark.parametrize("duration,expected", [(None, 7260), ("2100", 2160), ("7200", 7260), ("7201", None), ("180", 240), ("59", None)])
def test_worker_extended_handoff_is_bounded(monkeypatch, duration, expected):
    from auto_coder.opensandbox_issue import OpenSandboxIssueError, _worker_handoff_seconds

    monkeypatch.delenv("AUTO_CODER_OPENSANDBOX_JOB_SECONDS", raising=False)
    if duration is not None:
        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_JOB_SECONDS", duration)
    if expected is None:
        with pytest.raises(OpenSandboxIssueError, match="bounded job seconds"):
            _worker_handoff_seconds()
    else:
        assert _worker_handoff_seconds() == expected


@pytest.mark.parametrize("fault", ["parent", "tree", "merge"])
def test_successor_checkout_checks_raw_commit_before_materialization(tmp_path, fault):
    from types import SimpleNamespace

    from auto_coder.opensandbox_issue import _source_pack
    from tests.test_issue_job_workspace import repository

    workspace, original = repository(tmp_path)
    (workspace / "value.txt").write_text("formatted\n")
    git(workspace, "add", "value.txt")
    if fault == "merge":
        tree = git(workspace, "write-tree")
        other = git(workspace, "commit-tree", tree, "-m", "different history")
        merge = git(workspace, "commit-tree", tree, "-p", original, "-p", other, "-m", "ambiguous")
        git(workspace, "switch", "--detach", merge)
    else:
        git(workspace, "commit", "-m", "direct")
    revision = git(workspace, "rev-parse", "HEAD")
    tree = git(workspace, "rev-parse", "HEAD^{tree}")
    with (tmp_path / "source.pack").open("wb") as pack:
        _source_pack(SimpleNamespace(work_branch="main", source_commit=revision), workspace, pack, detached=True)
    with pytest.raises(RuntimeError, match="contradicts the native successor"):
        _prepare(tmp_path, revision, frozenset(), parent="e" * 40 if fault == "parent" else original, successor_tree="f" * 40 if fault == "tree" else tree)
    assert not (tmp_path / "checkout/value.txt").exists()


def exchange_broker_control(service, frame):
    """Run the broker's control handler over an in-memory framed connection."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    wire = json.dumps(frame).encode()
    peer = SimpleNamespace(getsockopt=lambda *_: struct.pack("iII", 1, service.settings.worker_uid, 1001))
    writer = SimpleNamespace(get_extra_info=lambda _: peer, write=Mock(), drain=AsyncMock(), close=Mock())

    async def exchange():
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack("!I", len(wire)) + wire)
        reader.feed_eof()
        await service.connection(reader, writer)

    asyncio.run(exchange())
    writer.close.assert_called_once()
    writer.write.assert_called_once()
    response = writer.write.call_args.args[0]
    assert struct.unpack("!I", response[:4]) == (len(response) - 4,)
    return json.loads(response[4:])


def test_generated_ordinary_retry_reaches_broker_and_publication(configured_route, monkeypatch, tmp_path):
    from dataclasses import asdict
    from types import SimpleNamespace

    from auto_coder.automation_engine import Candidate
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.opensandbox_broker import Broker, BrokerError, FixtureRequest, LeaseJournal
    from auto_coder.opensandbox_issue import _Broker
    from auto_coder.opensandbox_native_session import Evidence
    from auto_coder.opensandbox_session_binding import RepairPublication, SessionPublication

    route, _ = configured_route
    route.backend_file.write_text('[backend]\norder = ["isolated"]\n[backends.isolated]\nbackend_type = "nested"\n' '[backends.nested]\nbackend_type = "codex-opensandbox"\n')
    resources = resource_profile(tmp_path, monkeypatch)
    settings = SimpleNamespace(repository=REPO, issue=1, revision=route.release, image=IMAGE, job_seconds=7200, worker_uid=os.getuid(), retain_codex_session=True, continuous=False)
    journal = LeaseJournal(route.source.parent / "retry-broker.sqlite", "fixture", resources)
    headers = []
    frames = []
    publications = []

    def execute(_broker, request, workspace, _identity, pack, _seconds, **_kwargs):
        assert pack.read(4) == b"PACK"
        parsed = FixtureRequest.parse(request, settings)
        lease = journal.claim(parsed, settings.job_seconds)
        journal.prepare_create(lease, resources)
        journal.begin_create(lease, parsed, resources, durable=True)
        lease = journal.bind(lease, "fixture-sandbox")
        journal.complete_session(parsed, lease, Evidence(lease.sandbox_id, "fixture-thread", "fixture-turn"))
        journal.authorize_retention(lease, "fixture-ack")
        journal.retire_paused(lease, resources, expected="retain-authorized")
        headers.append(request)
        frames.append(parsed)
        (workspace / "job.txt").write_text("ordinary retry\n")
        return OpenSandboxResult("ACTION_SUMMARY: Implemented retry", True)

    def control(_broker, frame):
        response = exchange_broker_control(Broker(settings, None, None, journal), frame)
        publications.append(SessionPublication.parse(response["bind_session"]))
        return response

    monkeypatch.setattr(_Broker, "issue_eligible", lambda *_: BrokerIssueScope(True))
    monkeypatch.setattr(_Broker, "execute", execute)
    monkeypatch.setattr(_Broker, "_control", control)
    result = route.engine._process_single_candidate_unified(
        REPO,
        Candidate("issue", dict(route.snapshots[1]), 0),
        route.engine.config,
        explicit_only=True,
        force=True,
        retry=True,
        retry_request_id="implementation-retry-generated",
    )
    dispatch = result.dispatch_result
    assert dispatch and (dispatch.outcome, dispatch.backend_name, dispatch.provider) == (DispatchOutcome.LOCAL_ACCEPTED, "isolated", OPENSANDBOX_PROVIDER), result
    job = route.run(dispatch.provider_reference)
    assert len(job.upstream_attempt) == 32
    (request,) = frames
    assert (request.job_id, request.incarnation, request.branch) == (job.job_id, job.execution_incarnation, f"issue-1-attempt-{job.upstream_attempt}")
    final = route.finalize(job.job_id)
    assert final.disposition == "published", final
    (publication,) = publications
    assert asdict(publication) == {
        "repository": REPO,
        "issue": 1,
        "job": job.job_id,
        "incarnation": job.execution_incarnation,
        "source": route.release,
        "pr": 101,
        "ref": request.branch,
        "head": git(route.remote, "rev-parse", request.branch),
    }
    correction = RepairPublication(REPO, 101, request.branch, "d" * 64, job.execution_incarnation, publication.head, "e" * 40)
    assert RepairPublication.parse(asdict(correction)) == correction

    (header,) = headers
    for bad in (request.branch[:-1], "issue-1-attempt-" + "A" * 32, "issue-1-attempt-01"):
        with pytest.raises(BrokerError, match="Invalid fixture work branch"):
            FixtureRequest.parse({**header, "work_branch": bad}, settings)
        with pytest.raises(ValueError, match="Invalid OpenSandbox publication work branch"):
            SessionPublication.parse({**asdict(publication), "ref": bad})
        with pytest.raises(ValueError, match="Invalid repair publication target"):
            RepairPublication.parse({**asdict(correction), "ref": bad})
    with pytest.raises(ValueError, match="Invalid OpenSandbox publication work branch"):
        SessionPublication.parse({**asdict(publication), "ref": request.branch.replace("issue-1-", "issue-2-")})


def test_difficult_retry_rechecks_cloud_provider_after_alias_reload(tmp_path, monkeypatch):
    from auto_coder import issue_processor
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.opensandbox_issue import _Broker
    from tests.test_ordinary_cloud_read_deferral import PRODUCT, _operator_scenario

    scenario, *_ = _operator_scenario(tmp_path, monkeypatch, True)
    config = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
    policy = '[backend]\norder = ["hosted"]\n[backend_with_high_score_cloud]\norder = ["hosted"]\n[backends.hosted]\n'
    config.write_text(policy + 'backend_type = "codex-exec-cloud"\nenvironment_id = "fixture-env"\n')
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", str(tmp_path / "synthetic.sock"))
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_BROKER_UID", str(os.getuid()))
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_IMAGE", IMAGE)
    monkeypatch.setattr(_Broker, "issue_eligible", lambda *_: BrokerIssueScope(True))
    select = issue_processor.operator_issue_candidates

    def reassign_after_selection(*args, **kwargs):
        selected = select(*args, **kwargs)
        assert selected == ["hosted"]
        config.write_text(policy + 'backend_type = "codex-opensandbox"\n')
        return selected

    monkeypatch.setattr(issue_processor, "operator_issue_candidates", reassign_after_selection)
    result = scenario.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id="implementation-retry-alias")
    assert result.dispatch_result and result.dispatch_result.outcome is DispatchOutcome.DEFERRED, result
    assert scenario.jobs.issue_job_evidence(PRODUCT, 17) == ()


@pytest.mark.parametrize("change", ["local", "local-at-factory", "removed", "isolated-chain"])
def test_queued_difficult_retry_defers_after_alias_reload(tmp_path, monkeypatch, change):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from auto_coder import llm_backend_config
    from auto_coder.backend_manager import BackendManager
    from auto_coder.cli_helpers import _ClientFactories
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.local_job_handoff import LocalJobState
    from tests.test_ordinary_cloud_read_deferral import PRODUCT, _operator_scenario, _poll_issue

    scenario, *_ = _operator_scenario(tmp_path, monkeypatch, True)
    config = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
    policy = '[backend]\norder = ["hosted"]\n[backend_with_high_score_cloud]\norder = ["hosted"]\n[backends.hosted]\n'
    hosted = policy + 'backend_type = "codex-exec-cloud"\nenvironment_id = "fixture-env"\n'
    config.write_text(hosted)
    cloud = Mock(return_value=SimpleNamespace())
    local = Mock(return_value=SimpleNamespace())
    invoke = Mock(return_value="CANNOT_FIX")
    monkeypatch.setattr(_ClientFactories, "codex_exec_cloud", cloud)
    monkeypatch.setattr(_ClientFactories, "codex", local)
    monkeypatch.setattr(BackendManager, "_run_llm_cli", invoke)
    result = scenario.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id="implementation-retry-queued-alias")
    dispatch = result.dispatch_result
    assert dispatch and (dispatch.outcome, dispatch.provider) == (DispatchOutcome.LOCAL_ACCEPTED, "codex-exec-cloud"), result
    queued = scenario.jobs.get(dispatch.provider_reference)
    replacement = {
        "local": policy + 'backend_type = "codex"\n',
        "local-at-factory": policy + 'backend_type = "codex"\n',
        "removed": '[backend]\norder = ["codex"]\n',
        "isolated-chain": policy + 'backend_type = "isolated"\n[backends.isolated]\nbackend_type = "codex-opensandbox"\n',
    }[change]
    read_factory_config = llm_backend_config.get_llm_config

    def reassign_on_factory_read(*, repo_name):
        config.write_text(replacement)
        return read_factory_config(repo_name=repo_name)

    with monkeypatch.context() as factory_patch:
        if change == "local-at-factory":
            factory_read = Mock(side_effect=reassign_on_factory_read)
            factory_patch.setattr(llm_backend_config, "get_llm_config", factory_read)
        else:
            config.write_text(replacement)
        _poll_issue(scenario)
        if change == "local-at-factory":
            factory_read.assert_called_once_with(repo_name=PRODUCT)
            assert config.read_text() == replacement

    local.assert_not_called()
    invoke.assert_not_called()
    pending = scenario.jobs.get(queued.job_id)
    assert pending.state is LocalJobState.PENDING and not pending.provider_entered
    assert (pending.backend_name, pending.upstream_incarnation, pending.implementation_execution_id) == (queued.backend_name, queued.upstream_incarnation, queued.implementation_execution_id)

    assert not pending.workspace_path
    config.write_text(hosted)
    _poll_issue(scenario)
    local.assert_not_called()
    finished = scenario.jobs.get(queued.job_id)
    assert finished.provider_entered and finished.invocation_outcome is InvocationOutcome.CANNOT_FIX, finished
    invoke.assert_called_once()


@pytest.mark.parametrize("fallback", [False, True])
def test_ineligible_worker_releases_opensandbox_claim_before_transfer(configured_route, monkeypatch, fallback):
    from auto_coder.automation_engine import Candidate
    from auto_coder.issue_dispatch import DispatchOutcome

    route, _ = configured_route
    if fallback:
        route.backend_file.write_text('[backend]\norder = ["isolated", "codex-exec-cloud"]\n[backends.isolated]\nbackend_type = "codex-opensandbox"\n')
    worker = route.source.parent
    assignments = worker / "fixture-assignments.json"
    assignments.write_text(json.dumps({REPO: "release"}))
    monkeypatch.setenv("AUTO_CODER_CHANNEL", "release")
    monkeypatch.setenv("AUTO_CODER_ARTIFACT_DIGEST", "fixture-artifact")
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(Path.home() / ".auto-coder" / "runtime"))
    monkeypatch.setenv("AUTO_CODER_OWNERSHIP_FILE", str(assignments))
    with patch.object(_Broker, "issue_eligible") as probe:
        result = route.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(route.snapshots[1]), 0), route.engine.config, origin="worker")
    probe.assert_not_called()
    dispatch = result.dispatch_result
    assert dispatch
    evidence = route.jobs.issue_job_evidence(REPO, 1)
    if fallback:
        assert (dispatch.outcome, dispatch.provider) == (DispatchOutcome.LOCAL_ACCEPTED, "codex-exec-cloud")
        (accepted,) = evidence
        assert accepted.job.backend_name == "codex-exec-cloud" and not accepted.job.provider_entered
    else:
        assert dispatch.outcome is DispatchOutcome.DEFERRED and evidence == ()
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=1)
    (refusal,) = [event for event in trace.events if event.stage_id == "issue.dispatch.opensandbox-scope"]
    assert refusal.outcome == "skipped"
    assert refusal.facts["provider_started"] is False
    assert refusal.facts["reason"] == "OpenSandbox requires a development worker"


@pytest.mark.parametrize(
    "setting,value,reason",
    [
        ("AUTO_CODER_OPENSANDBOX_SOCKET", None, "OpenSandbox requires an absolute broker socket and an explicit broker UID"),
        ("AUTO_CODER_OPENSANDBOX_BROKER_UID", "invalid", "OpenSandbox requires an absolute broker socket and an explicit broker UID"),
        ("AUTO_CODER_OPENSANDBOX_IMAGE", "untagged", "OpenSandbox requires a digest-pinned job image"),
        ("AUTO_CODER_OPENSANDBOX_JOB_SECONDS", "7201", "Custom OpenSandbox lease requires bounded job seconds"),
    ],
)
def test_invalid_broker_settings_allow_ordinary_fallback(configured_route, monkeypatch, setting, value, reason):
    from auto_coder.automation_engine import Candidate
    from auto_coder.issue_dispatch import DispatchOutcome

    route, _ = configured_route
    route.backend_file.write_text('[backend]\norder = ["codex-opensandbox", "codex"]\n')
    if value is None:
        monkeypatch.delenv(setting)
    else:
        monkeypatch.setenv(setting, value)

    with patch.object(_Broker, "issue_eligible", return_value=BrokerIssueScope(True)) as probe:
        result = route.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(route.snapshots[1]), 0), route.engine.config, origin="worker")
    probe.assert_not_called()
    dispatch = result.dispatch_result
    assert dispatch and (dispatch.outcome, dispatch.provider, dispatch.backend_name) == (DispatchOutcome.LOCAL_ACCEPTED, "codex", "codex"), result
    (offered,) = route.jobs.issue_job_evidence(REPO, 1)
    assert offered.job.job_id == dispatch.provider_reference and offered.job.backend_name == "codex" and not offered.job.provider_entered
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=1)
    (refusal,) = [event for event in trace.events if event.stage_id == "issue.dispatch.opensandbox-scope"]
    assert refusal.outcome == "skipped" and refusal.facts["provider_started"] is False and refusal.facts["reason"] == reason


@pytest.mark.parametrize("change", ["disabled", "removed-from-order"])
def test_ranked_opensandbox_alias_rechecks_ordinary_eligibility_before_transfer(configured_route, monkeypatch, change):
    from auto_coder import issue_processor
    from auto_coder.automation_engine import Candidate
    from auto_coder.issue_dispatch import DispatchOutcome

    route, _ = configured_route
    declaration = '[backends.isolated]\nbackend_type = "codex-opensandbox"\n'
    order = '[backend]\norder = ["isolated", "codex"]\n'
    route.backend_file.write_text(order + declaration)
    rank = issue_processor._ordinary_issue_candidates

    def change_after_ranking(*args, **kwargs):
        ranked = rank(*args, **kwargs)
        assert ranked == ["isolated", "codex"]
        replacement = order + declaration + "enabled = false\n" if change == "disabled" else '[backend]\norder = ["codex"]\n' + declaration
        route.backend_file.write_text(replacement)
        return ranked

    monkeypatch.setattr(issue_processor, "_ordinary_issue_candidates", change_after_ranking)
    with patch.object(_Broker, "issue_eligible", return_value=BrokerIssueScope(True)) as probe:
        result = route.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(route.snapshots[1]), 0), route.engine.config, origin="worker")

    dispatch = result.dispatch_result
    assert dispatch and (dispatch.outcome, dispatch.provider, dispatch.backend_name) == (DispatchOutcome.LOCAL_ACCEPTED, "codex", "codex"), result
    probe.assert_not_called()
    (offered,) = route.jobs.issue_job_evidence(REPO, 1)
    assert offered.job.job_id == dispatch.provider_reference and not offered.job.provider_entered
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=1)
    (refusal,) = [event for event in trace.events if event.stage_id == "issue.dispatch.opensandbox-scope"]
    assert refusal.outcome == "skipped" and refusal.facts["provider_started"] is False
    assert refusal.facts["reason"] == "OpenSandbox alias is no longer selected by the ordinary backend pool"
