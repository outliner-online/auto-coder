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
from auto_coder.opensandbox_issue import OPENSANDBOX_PROVIDER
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
def configured_route(tmp_path, monkeypatch, request):
    socket_path = str(broker_socket_path(tmp_path, request))
    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_ISSUE", f"{REPO}#1")
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", socket_path)
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_BROKER_UID", str(os.getuid()))
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_IMAGE", IMAGE)
    get_trace_collector().clear()
    route = LocalRoute(tmp_path, monkeypatch)
    yield route, Path(socket_path)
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
        # A restart without the selector must honor the retained provider claim.
        config.delenv("AUTO_CODER_OPENSANDBOX_ISSUE")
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
    assert any(event.stage_id == "issue.dispatch.local-job" and event.facts["backend_name"] == OPENSANDBOX_PROVIDER for event in trace.events)
    assert any(event.stage_id == "llm.local-execution" and event.outcome == "completed" and event.facts["backend_type"] == OPENSANDBOX_PROVIDER for event in trace.events)
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 1, REPO)
    assert "OpenSandbox Issue execution" in diagram
    assert f"Local LLM call: {OPENSANDBOX_PROVIDER}" in diagram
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
    if durable:
        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SESSION_ISSUE", f"{REPO}#1")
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
        assert f"- Backend: `{OPENSANDBOX_PROVIDER}`" in body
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
        assert (retained.backend_name, retained.model_name) == (OPENSANDBOX_PROVIDER, model)
        assert [(event.kind, event.outcome, event.facts["model"], event.facts["invocation_id"]) for event in calls] == [
            (EventKind.STAGE_STARTED.value, None, model, job.execution_incarnation),
            (EventKind.STAGE_RESULT.value, expected.value, model, job.execution_incarnation),
        ]
        with patch("auto_coder.dashboard.ui") as ui:
            assert f"Local LLM call: {OPENSANDBOX_PROVIDER}" in _mounted_detail(ui, "issue", 1, REPO)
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


@pytest.mark.parametrize("fault", ["missing", "peer", "lost", "foreign-start", "failed", "no-turn", "no-cleanup", "wrong-revision", "root", "empty", "unchanged", "escape", "ignored", "missing-receipt"])
def test_broker_failure_cannot_publish_or_fall_back(configured_route, monkeypatch, fault):
    route, socket_path = configured_route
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


def test_selector_does_not_intercept_other_issues(configured_route):
    route, _ = configured_route
    job = route.run(route.admit(2))
    assert job.backend_name == "controlled-local"
    assert job.invocation_outcome is InvocationOutcome.COMPLETED
    assert len(route.prompts) == 1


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


def test_difficult_opt_in_rejects_deployment_channel(monkeypatch):
    from auto_coder.opensandbox_issue import opensandbox_difficult_issue_selected

    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_DIFFICULT_ISSUE", "owner/repo#101")
    monkeypatch.setenv("AUTO_CODER_CHANNEL", "beta")
    assert not opensandbox_difficult_issue_selected("owner/repo", 101)


@pytest.mark.parametrize(
    "duration,selector,channel,expected",
    [
        (None, None, None, 7260),
        ("2100", "owner/repo#1", None, 2160),
        ("7200", "owner/repo#1", None, 7260),
        ("7201", "owner/repo#1", None, None),
        ("180", "owner/repo#1", None, 240),
        ("59", "owner/repo#1", None, None),
        ("2100", "owner/repo#2", None, None),
        ("2100", "owner/repo#1", "beta", None),
    ],
)
def test_worker_extended_handoff_is_bounded_and_exact(monkeypatch, duration, selector, channel, expected):
    from auto_coder.opensandbox_issue import OpenSandboxIssueError, _worker_handoff_seconds

    for key, value in {
        "AUTO_CODER_OPENSANDBOX_JOB_SECONDS": duration,
        "AUTO_CODER_OPENSANDBOX_ISSUE": selector,
        "AUTO_CODER_CHANNEL": channel,
    }.items():
        monkeypatch.delenv(key, raising=False)
        if value is not None:
            monkeypatch.setenv(key, value)
    if expected is None:
        with pytest.raises(OpenSandboxIssueError, match="exact development Issue"):
            _worker_handoff_seconds("owner/repo", 1)
    else:
        assert _worker_handoff_seconds("owner/repo", 1) == expected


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
