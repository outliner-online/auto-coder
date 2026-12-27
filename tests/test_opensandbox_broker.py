"""Offline tests of the pinned broker protocols and lease handling."""

import asyncio
import base64
import hashlib
import json
import os
import re
from contextlib import asynccontextmanager
from dataclasses import replace
from email import policy
from email.parser import BytesParser

import httpx
import pytest

from auto_coder.opensandbox_broker import Broker, FixtureRequest, LeaseJournal, Settings, _changes, _decode_snapshot, _read_changes
from auto_coder.opensandbox_broker_payload import _emit
from auto_coder.opensandbox_broker_payload import _read_changes as read_payload
from auto_coder.opensandbox_broker_payload import _snapshot
from auto_coder.opensandbox_broker_transport import BrokerError, CodexTurn, Execd, SandboxAPI, require_executor_auth

IMAGE = "fixture.example/image@sha256:" + "a" * 64
SHA = "b" * 40
ORIGIN = "http://127.0.0.1:4900"
GATEWAY = "172.27.0.1"
EXECD_WIRE = b'{"type":"init"}\n\n{"type":"ping"}\n\n{"type":"stdout","text":"1000\\n"}\n\n{"type":"execution_complete","exit_code":0}\n\n'


def identity(content, mode="100644"):
    return mode, len(content), hashlib.sha256(content).hexdigest()


def edit(path, content):
    return {"path": path, "data": base64.b64encode(content.encode()).decode(), "executable": False}


@pytest.fixture
def settings(tmp_path):
    return Settings(tmp_path / "broker.sock", 1001, 1001, tmp_path, ORIGIN, tmp_path / "key", IMAGE, "synthetic/fixture", 51, SHA, tmp_path / "codex", tmp_path, "fixture-model", "tests/case.py", 40000, 60000, 120)


@pytest.fixture
def frame():
    return {
        "protocol": 2,
        "job_id": "c" * 64,
        "execution_incarnation": "11111111-1111-4111-8111-111111111111",
        "work_branch": "issue-51-attempt-0",
        "repository": "synthetic/fixture",
        "issue_number": 51,
        "source_commit": SHA,
        "image": IMAGE,
        "lease_seconds": 900,
        "prompt": "Implement the fixture contract",
        "source_pack": "Zml4dHVyZQ==",
    }


@pytest.mark.parametrize("field,value", [("image", "fixture:latest"), ("issue_number", 52), ("repository", "actual/repo"), ("source_commit", "0" * 40), ("work_branch", "main"), ("lease_seconds", 901)])
def test_request_must_match_operator_pins(settings, frame, field, value):
    assert FixtureRequest.parse(frame, settings).pack == b"fixture"
    with pytest.raises(BrokerError):
        FixtureRequest.parse({**frame, field: value}, settings)


def test_journal_reopens_without_allowing_replay_or_changed_authority(tmp_path, settings, frame):
    path = tmp_path / "leases.sqlite"
    job = FixtureRequest.parse(frame, settings)
    first = LeaseJournal(path, "fixture")
    lease = first.claim(job, 120)
    restored = LeaseJournal(path, "fixture")
    assert restored.active() == lease
    next_job = replace(job, job_id="d" * 64)
    with pytest.raises(BrokerError, match="cleanup is pending"):
        restored.claim(next_job, 120)
    bound = restored.bind(lease, "sandbox-1")
    assert first.active() == bound
    restored.retire(bound)
    assert first.active() is None
    with pytest.raises(BrokerError, match="already recorded"):
        first.claim(job, 120)
    with pytest.raises(BrokerError, match="another fixture"):
        LeaseJournal(path, "other fixture")
    assert restored.claim(next_job, 120).sandbox_id == ""


@pytest.mark.parametrize("address", ["public.example:42080", "localhost:42080/proxy/8080", "127.0.0.1:4900", "127.0.0.1:42080?route=public", "172.27.0.1:43264"])
def test_endpoint_must_be_a_plain_allocated_local_port(address):
    def answer(request):
        assert request.url.path == "/v1/sandboxes/sandbox-1/endpoints/8080"
        assert request.url.params["use_server_proxy"] == "false"
        assert request.headers["OPEN-SANDBOX-API-KEY"] == "fixture-control"
        return httpx.Response(200, json={"endpoint": address})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            with pytest.raises(BrokerError, match="allocated local"):
                await SandboxAPI(http, ORIGIN, "fixture-control", 40000, 60000).endpoint("sandbox-1", 8080)

    asyncio.run(run())


@pytest.mark.parametrize(
    "host,port,address,target",
    [
        ("localhost", 8080, "127.0.0.1:43264", "127.0.0.1:43264"),
        (GATEWAY, 44772, "172.27.0.1:43220/proxy/44772", "127.0.0.1:43220/proxy/44772"),
        (GATEWAY, 8080, "172.27.0.1:43264", "127.0.0.1:43264"),
        (GATEWAY, 8080, "172.27.0.2:43264", None),
        (GATEWAY, 8080, "172.27.0.1:43321", None),
    ],
)
def test_discovery_pins_advertisement_and_uses_only_the_loopback_allocation(host, port, address, target):
    def answer(request):
        assert request.url.path == f"/v1/sandboxes/sandbox-1/endpoints/{port}"
        return httpx.Response(200, json={"endpoint": address})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            api = SandboxAPI(http, ORIGIN, "fixture-control", 43220, 43320, advertised_host=host)
            if target is None:
                with pytest.raises(BrokerError, match="allocated local"):
                    await api.endpoint("sandbox-1", port)
            else:
                assert await api.endpoint("sandbox-1", port) == target

    asyncio.run(run())


@pytest.mark.parametrize("status_codes,message", [([401], "authenticated readiness probe"), ([404, 404], "does not enforce"), ([404, 200], "does not enforce")])
def test_readiness_requires_positive_authenticated_and_denied_anonymous_responses(status_codes, message):
    calls = []

    def answer(request):
        assert request.url.path == "/proxy/44772/command/status/autocoder-auth-check"
        calls.append(request.headers.get("X-EXECD-ACCESS-TOKEN"))
        return httpx.Response(status_codes[len(calls) - 1])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            with pytest.raises(BrokerError, match=message):
                await Execd(http, "127.0.0.1:43220/proxy/44772", "job-token").require_auth()

    asyncio.run(run())
    assert calls == ["job-token", None][: len(status_codes)]


def test_execd_readiness_deadline_is_bounded(monkeypatch):
    monkeypatch.setattr("auto_coder.opensandbox_broker_transport._EXECD_READY_SECONDS", 0.05)

    def answer(request):
        assert request.headers["X-EXECD-ACCESS-TOKEN"] == "job-token"
        return httpx.Response(503)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            with pytest.raises(BrokerError, match="ready before its deadline"):
                await Execd(http, "127.0.0.1:43220/proxy/44772", "job-token").require_auth()

    asyncio.run(run())


@pytest.mark.parametrize("wire", [EXECD_WIRE, b"\n\n".join(b"data: " + record for record in EXECD_WIRE.splitlines() if record) + b"\n\n"])
def test_execd_reads_fragmented_live_command_records(wire):
    class Fragments(httpx.AsyncByteStream):
        async def __aiter__(self):
            for offset in range(0, len(wire), 7):
                yield wire[offset : offset + 7]

    def answer(request):
        assert request.url == httpx.URL("http://127.0.0.1:43220/proxy/44772/command")
        assert request.headers["X-EXECD-ACCESS-TOKEN"] == "job-token"
        assert "OPEN-SANDBOX-API-KEY" not in request.headers
        args = json.loads(request.content)
        assert (args["uid"], args["gid"], args["argv"]) == (1000, 1000, ["id", "-u"])
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Fragments())

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            output = await Execd(http, "127.0.0.1:43220/proxy/44772", "job-token").command(["id", "-u"])
            assert output == "1000\n"

    asyncio.run(run())


@pytest.mark.parametrize("receipt", [{"type": "execution_complete"}, {"type": "execution_complete", "exit_code": 1}, {"type": "execution_complete", "exit_code": False}, {"type": "error"}, {"type": "stdout", "text": "1000\n"}])
def test_execd_ordinary_command_requires_positive_exit(receipt):
    def answer(request):
        assert request.headers["X-EXECD-ACCESS-TOKEN"] == "job-token"
        assert "OPEN-SANDBOX-API-KEY" not in request.headers
        assert json.loads(request.content)["uid"] == 1000
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=f"{json.dumps(receipt)}\n\n")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            with pytest.raises(BrokerError, match="terminal command receipt|did not complete"):
                await Execd(http, "127.0.0.1:42072/proxy/44772", "job-token").command(["fixed", "argv"])

    asyncio.run(run())


@pytest.mark.parametrize("status", [200, 400])
def test_execd_sends_metadata_as_the_first_scoped_multipart_file(status):
    calls = []
    path = "/tmp/ac-fixture/source.pack"
    bundle = b"fixture bundle\x00"

    def answer(request):
        calls.append(request.url.path)
        assert request.method == "POST"
        assert request.headers["X-EXECD-ACCESS-TOKEN"] == "job-token"
        content_type = request.headers["content-type"].encode()
        message = BytesParser(policy=policy.default).parsebytes(b"Content-Type: " + content_type + b"\r\n\r\n" + request.content)
        metadata, source = list(message.iter_parts())
        assert (metadata.get_param("name", header="content-disposition"), metadata.get_filename(), metadata.get_content_type()) == ("metadata", "metadata.json", "application/json")
        assert json.loads(metadata.get_payload(decode=True)) == {"path": path}
        assert (source.get_param("name", header="content-disposition"), source.get_filename(), source.get_content_type()) == ("file", "source.pack", "application/octet-stream")
        assert source.get_payload(decode=True) == bundle
        return httpx.Response(status)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            execd = Execd(http, "127.0.0.1:43220/proxy/44772", "job-token")
            if status == 200:
                await execd.upload_source(path, bundle)
            else:
                with pytest.raises(BrokerError, match="did not accept the pinned source pack"):
                    await execd.upload_source(path, bundle)

    asyncio.run(run())
    assert calls == ["/proxy/44772/v1/filesystem/1000/1000/files/upload"]


def test_execd_uses_a_background_acknowledgment_without_accepting_a_nonzero_exit():
    replies = [{"type": "execution_complete"}, {"type": "execution_complete", "exit_code": 1}]

    def answer(request):
        assert json.loads(request.content)["background"] is True
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=f'{{"type":"init","text":"cmd-fixture"}}\n\n{json.dumps(replies.pop(0))}\n\n')

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            execd = Execd(http, "127.0.0.1:43220/proxy/44772", "job-token")
            assert await execd.start_background(["fixed", "argv"], cwd="/") == "cmd-fixture"
            with pytest.raises(BrokerError, match="did not complete"):
                await execd.start_background(["fixed", "argv"], cwd="/")

    asyncio.run(run())


@pytest.mark.parametrize("status", [101, 200, 503])
def test_executor_requires_an_explicit_auth_rejection(status):
    probes = []

    def answer(request):
        probes.append(request.url)
        return httpx.Response(status)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            with pytest.raises(BrokerError, match=rf"unauthenticated connection \(HTTP {status}\)"):
                await require_executor_auth(http, 43264)

    asyncio.run(run())
    assert probes == [httpx.URL("http://127.0.0.1:43264/")]


def test_executor_diagnosis_retains_only_the_verified_process_status():
    def answer(request):
        assert request.url.path == "/proxy/44772/command/status/cmd-fixture"
        assert request.headers["X-EXECD-ACCESS-TOKEN"] == "job-token"
        return httpx.Response(200, json={"id": "cmd-fixture", "running": False, "exit_code": 2, "content": "untrusted command", "error": "untrusted detail"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            execd = Execd(http, "127.0.0.1:43220/proxy/44772", "job-token")
            assert await execd.background_diagnosis("cmd-fixture") == "Execd reports the launcher exited with status 2"
            assert await execd.background_diagnosis("../unrelated") == "Execd supplied no usable launcher command ID"

    asyncio.run(run())


@pytest.mark.parametrize("delete_status", [204, 404, 503])
def test_lost_create_uses_exact_metadata_and_cleanup_never_fabricates_a_receipt(tmp_path, settings, frame, delete_status):
    calls = []
    created_label = ""

    def answer(request):
        nonlocal created_label
        calls.append(request.method)
        if "OPEN-SANDBOX-API-KEY" not in request.headers:
            return httpx.Response(401)
        if request.method == "POST":
            sent = json.loads(request.content)
            created_label = sent["metadata"]["autocoder-lease"]
            assert sent["timeout"] == 150
            assert set(sent["env"]) == {"EXECD_ACCESS_TOKEN"}
            assert re.fullmatch(r"sha256:[0-9a-f]{64}", sent["env"]["EXECD_ACCESS_TOKEN"])
            raise httpx.ReadTimeout("fixture lost create reply", request=request)
        if request.url.path.endswith("/sandboxes"):
            assert request.url.params["metadata"] == "autocoder-lease=" + created_label
            return httpx.Response(200, json={"items": [{"id": "sandbox-1", "metadata": {"autocoder-lease": created_label}}], "pagination": {"hasNextPage": False}})
        if request.method == "DELETE":
            return httpx.Response(delete_status)
        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            journal = LeaseJournal(tmp_path / "leases.sqlite", "fixture")
            broker = Broker(settings, http, SandboxAPI(http, ORIGIN, "fixture-control", 40000, 60000), journal)
            result = await broker._run(FixtureRequest.parse(frame, settings))
            assert result["status"] == "failed" and result["changes"] == []
            assert result["cleanup_confirmed"] == (delete_status == 204)
            if delete_status == 503:
                assert journal.active().sandbox_id == "sandbox-1"
                assert calls == ["GET", "POST", "GET", "DELETE"]
            else:
                assert journal.active() is None
                assert calls == ["GET", "POST", "GET", "DELETE", "GET"]

    asyncio.run(run())


@pytest.mark.parametrize("executor_exits", [False, True])
@pytest.mark.parametrize("require_failing_baseline", [False, True])
def test_broker_returns_only_cleaned_fixture_changes(tmp_path, monkeypatch, settings, frame, executor_exits, require_failing_baseline):
    settings = replace(settings, require_failing_baseline=require_failing_baseline)
    source = {"scripts/test.sh": identity(b"test runner"), "tests/case.py": identity(b"test case"), "source.py": identity(b"before")}
    changed = {**source, "source.py": identity(b"after")}
    operations = []
    label = ""
    verifier = ""

    def sse(stdout=""):
        events = [{"type": "stdout", "text": stdout}, {"type": "execution_complete", "exit_code": 0}]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(f"{json.dumps(event)}\n\n" for event in events))

    def answer(request):
        nonlocal label, verifier
        path = request.url.path
        if request.url.port == 4900:
            assert "X-EXECD-ACCESS-TOKEN" not in request.headers
            if request.method == "DELETE":
                operations.append("delete")
                return httpx.Response(204)
            if "OPEN-SANDBOX-API-KEY" not in request.headers:
                return httpx.Response(401)
            if request.method == "POST":
                creation = json.loads(request.content)
                label = creation["metadata"]["autocoder-lease"]
                assert set(creation["env"]) == {"EXECD_ACCESS_TOKEN"}
                verifier = creation["env"]["EXECD_ACCESS_TOKEN"]
                return httpx.Response(202, json={"id": "sandbox-1"})
            if path.endswith("/8080"):
                return httpx.Response(200, json={"endpoint": "172.27.0.1:43264"})
            if path.endswith("/44772"):
                return httpx.Response(200, json={"endpoint": "172.27.0.1:43220/proxy/44772"})
            if operations and operations[-1] == "delete":
                operations.append("readback")
                return httpx.Response(404)
            return httpx.Response(200, json={"id": "sandbox-1", "status": {"state": "Running"}, "image": {"uri": IMAGE}, "metadata": {"autocoder-lease": label}})
        assert request.url.host == "127.0.0.1"
        if request.url.port == 43264:
            assert request.headers["upgrade"] == "websocket" and "authorization" not in request.headers and "OPEN-SANDBOX-API-KEY" not in request.headers
            if "executor-close" not in operations:
                operations.append("executor-close")
                raise httpx.RemoteProtocolError("fixture connection closed without a response", request=request)
            operations.append("executor-auth")
            return httpx.Response(401)
        assert request.url.port == 43220 and "OPEN-SANDBOX-API-KEY" not in request.headers
        token = request.headers.get("X-EXECD-ACCESS-TOKEN")
        if token is not None:
            assert verifier == "sha256:" + hashlib.sha256(token.encode()).hexdigest()
        if request.method == "GET":
            if path == "/proxy/44772/command/status/cmd-fixture":
                assert executor_exits and token is not None
                operations.append("executor-status")
                return httpx.Response(200, json={"id": "cmd-fixture", "running": False, "exit_code": 2})
            assert path == "/proxy/44772/command/status/autocoder-auth-check"
            if "execd-warming" not in operations:
                assert "X-EXECD-ACCESS-TOKEN" in request.headers
                operations.append("execd-warming")
                raise httpx.ConnectError("fixture endpoint not listening", request=request)
            if "execd-starting" not in operations:
                assert "X-EXECD-ACCESS-TOKEN" in request.headers
                operations.append("execd-starting")
                return httpx.Response(503)
            if "X-EXECD-ACCESS-TOKEN" in request.headers:
                operations.append("execd-authenticated")
                return httpx.Response(404)
            operations.append("execd-denied")
            return httpx.Response(401)
        if "X-EXECD-ACCESS-TOKEN" not in request.headers:
            return httpx.Response(401)
        if path.endswith("/files/upload"):
            assert b"fixture" in request.content
            operations.append("pack")
            return httpx.Response(200)
        payload = json.loads(request.content)
        argv = payload["argv"]
        if payload["background"]:
            assert payload["cwd"].endswith("/checkout") and payload["uid"] == 1000
            assert f"HOME=/home/node/.autocoder-{label}" in argv
            assert f"CODEX_HOME=/home/node/.autocoder-{label}/.codex" in argv
            assert f"TMPDIR=/tmp/ac-{label}/tmp" in argv
            assert "--ws-token-sha256" in argv
            operations.append("executor")
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content='{"type":"init","id":"cmd-fixture"}\n\n{"type":"execution_complete"}\n\n')
        if argv[-1] == "--version":
            return sse("codex-cli 0.179.0")
        mode = argv[-4]
        operations.append(mode)
        assert payload["uid"] == (0 if mode in {"collect", "read-changes"} else 1000)
        if mode == "prepare":
            return sse(json.dumps(source))
        if mode == "collect":
            return sse(json.dumps(changed if "model" in operations else source))
        if mode == "read-changes":
            assert json.loads(argv[-1]) == ["source.py"]
            return sse(json.dumps({"source.py": edit("source.py", "after")["data"]}))
        if mode == "test":
            return sse("0" if "model" in operations else "1")
        return sse()

    @asynccontextmanager
    async def relay(port):
        assert port == 43264
        yield "ws://127.0.0.1:45000"
        operations.append("revocation")

    async def codex(binary, home, working, model, cwd, endpoint, bearer, prompt):
        assert (model, endpoint, prompt) == ("fixture-model", "ws://127.0.0.1:45000", frame["prompt"])
        assert bearer and cwd.endswith("/checkout")
        operations.append("model")

    monkeypatch.setattr("auto_coder.opensandbox_broker.executor_relay", relay)
    monkeypatch.setattr("auto_coder.opensandbox_broker.run_codex", codex)
    if executor_exits:
        monkeypatch.setattr("auto_coder.opensandbox_broker_transport._EXECUTOR_READY_SECONDS", 0.05)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            journal = LeaseJournal(tmp_path / "leases.sqlite", "fixture")
            broker = Broker(settings, http, SandboxAPI(http, ORIGIN, "fixture-control", 43220, 43320, advertised_host=GATEWAY), journal)
            result = await broker._run(FixtureRequest.parse(frame, settings))
            assert operations[:4] == ["execd-warming", "execd-starting", "execd-authenticated", "execd-denied"]
            baseline = ["test", "collect"] if require_failing_baseline else []
            startup = ["init", "pack", "prepare", *baseline, "executor-home", "executor", "executor-close"]
            assert operations[4 : 4 + len(startup)] == startup
            downstream = operations[4 + len(startup) :]
            assert (result["cleanup_confirmed"], result["source_commit"]) == (True, SHA)
            if executor_exits:
                assert (result["status"], result["changes"], result["uid"]) == ("failed", [], None)
                assert downstream == ["executor-status", "delete", "readback"]
                assert result["turn_completed"] is False
            else:
                assert (result["status"], result["changes"], result["uid"]) == ("completed", [edit("source.py", "after")], 1000)
                assert downstream == ["executor-auth", "model", "revocation", "collect", "test", "collect", "read-changes", "delete", "readback"]
                assert result["turn_completed"] is True
            assert journal.active() is None

    asyncio.run(run())


@pytest.mark.parametrize("status,error", [("completed", None), ("failed", None), ("completed", {"message": "turn failed"})])
def test_codex_rpc_uses_matching_turn_status_independently_of_model_prose(status, error):
    class Writer:
        def __init__(self):
            self.messages = []

        def write(self, data):
            self.messages.append(json.loads(data))

        async def drain(self):
            pass

    async def run():
        stream = asyncio.StreamReader()
        response = [
            {"id": 1, "result": {}},
            {"id": 2, "result": {}},
            {"id": 3, "result": {"cwd": "file:///tmp/fixture"}},
            {"id": 4, "result": {"thread": {"id": "thread-1"}, "cwd": "/tmp/fixture", "model": "fixture-model", "approvalPolicy": "never"}},
            {"method": "item/completed", "params": {"threadId": "thread-1", "turnId": "turn-1", "item": {"type": "agentMessage", "text": "Ordinary model prose."}}},
            {"id": 5, "result": {"turn": {"id": "turn-1"}}},
            {"method": "turn/completed", "params": {"threadId": "other", "turn": {"id": "turn-1", "status": "failed"}}},
            {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1", "status": status, "error": error}}},
        ]
        stream.feed_data(b"".join(json.dumps(item).encode() + b"\n" for item in response))
        stream.feed_eof()
        writer = Writer()
        turn = CodexTurn(stream, writer)
        if status == "completed" and error is None:
            assert await turn.implement("fixture-model", "/tmp/fixture", "ws://127.0.0.1:45000", "job-bearer", "fixture prompt") is None
        else:
            with pytest.raises(BrokerError, match="did not complete"):
                await turn.implement("fixture-model", "/tmp/fixture", "ws://127.0.0.1:45000", "job-bearer", "fixture prompt")
        assert [message["method"] for message in writer.messages] == ["initialize", "initialized", "environment/add", "environment/info", "thread/start", "turn/start"]
        assert writer.messages[2]["params"]["authBearerToken"] == "job-bearer"
        for message in writer.messages[-2:]:
            assert message["params"]["environments"] == [{"environmentId": "fixture", "cwd": "/tmp/fixture"}]

    asyncio.run(run())


@pytest.mark.parametrize("path", ["/elsewhere", "nested/../file", ".git/config", "nested/.GIT/config"])
def test_result_protocol_refuses_unsafe_paths(path):
    with pytest.raises(BrokerError):
        _decode_snapshot(json.dumps({path: identity(b"text")}))
    approved = _decode_snapshot(json.dumps({"source.py": identity(b"text")}))
    with pytest.raises(BrokerError, match="no bounded file changes"):
        _changes(approved, approved)


def test_snapshot_uses_the_file_tree_without_reading_git_config(tmp_path, capsys):
    metadata = tmp_path / ".git"
    metadata.mkdir()
    (metadata / "HEAD").write_text(SHA + "\n")
    (metadata / "config").write_text("Fixture placeholder. This is deliberately not Git syntax.\n")
    binary = b"fixture\x00\n" * 4096
    (tmp_path / "source.bin").write_bytes(binary)
    reports = tmp_path / "test-results"
    reports.mkdir()
    (reports / "log").write_text("Disposable fixture output")
    _emit(_snapshot(tmp_path, SHA, frozenset({"test-results"}), set(), set()))
    stdout = capsys.readouterr().out
    assert all(len(line) <= 16 * 1024 for line in stdout.splitlines())
    (result,) = _decode_snapshot(stdout).values()
    assert (result.mode, result.size, result.digest) == identity(binary)
    assert base64.b64encode(binary).decode() not in stdout


def test_real_size_scan_transfers_only_the_one_changed_file(tmp_path, capsys):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_text(SHA + "\n")
    (tmp_path / "files").mkdir()
    original = b"fixture data\x00" * 560
    for index in range(3500):
        (tmp_path / "files" / f"{index:04d}.bin").write_bytes(original)
    (tmp_path / "unchanged-link").symlink_to("files/0000.bin")
    (tmp_path / "submodule").mkdir()
    disposable = frozenset({"test-results"})
    (tmp_path / "test-results").mkdir()
    (tmp_path / "test-results/tracked.txt").write_bytes(b"tracked fixture")
    retained = {"test-results/tracked.txt"}
    gitlinks = {"submodule"}

    def metadata():
        _emit(_snapshot(tmp_path, SHA, disposable, retained, gitlinks))
        return _decode_snapshot(capsys.readouterr().out)

    before = metadata()
    assert len(before) == 3503 and sum(entry.size for entry in before.values()) > 4 * 1024 * 1024
    assert before["unchanged-link"].mode == "120000" and before["submodule"].mode == "160000"
    name = "files/3499.bin"
    (tmp_path / name).write_bytes(b"one genuine change")
    (tmp_path / "test-results/temporary.log").write_text("Untracked test output")
    changes = _changes(before, metadata())
    assert list(changes) == [name]

    def answer(request):
        argv = json.loads(request.content)["argv"]
        assert argv[-4] == "read-changes" and json.loads(argv[-1]) == [name]
        blob = read_payload(tmp_path, SHA, [name])
        assert blob == {name: base64.b64encode(b"one genuine change").decode()}
        records = [{"type": "stdout", "text": json.dumps(blob)}, {"type": "execution_complete", "exit_code": 0}]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(f"{json.dumps(event)}\n\n" for event in records))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            execd = Execd(http, "127.0.0.1:43220/proxy/44772", "job-token")
            result = await _read_changes(execd, ["fixed", "read-changes", str(tmp_path), SHA], changes)
            assert result == [edit(name, "one genuine change")]

    asyncio.run(run())


def test_snapshot_refuses_changed_symlinks_and_wrong_head(tmp_path):
    (tmp_path / ".git").mkdir()
    head = tmp_path / ".git/HEAD"
    head.write_text(SHA + "\n")
    link = tmp_path / "link"
    link.symlink_to("original")
    before = _decode_snapshot(json.dumps(_snapshot(tmp_path, SHA, frozenset(), set(), set())))
    link.unlink()
    link.symlink_to("replacement")
    after = _decode_snapshot(json.dumps(_snapshot(tmp_path, SHA, frozenset(), set(), set())))
    with pytest.raises(BrokerError, match="changed a symlink"):
        _changes(before, after)
    with pytest.raises(RuntimeError, match="unsafe parent"):
        read_payload(tmp_path, SHA, ["link/child"])
    os.mkfifo(tmp_path / "unexpected-pipe")
    with pytest.raises(RuntimeError, match="special file"):
        _snapshot(tmp_path, SHA, frozenset(), set(), set())
    head.write_text("e" * 40 + "\n")
    with pytest.raises(RuntimeError, match="Pinned HEAD changed"):
        _snapshot(tmp_path, SHA, frozenset(), set(), set())


def test_broker_refuses_sparse_bytes_that_differ_from_quiesced_metadata():
    changes = _changes({}, _decode_snapshot(json.dumps({"source.py": identity(b"right")})))

    def answer(request):
        data = json.dumps({"source.py": edit("source.py", "wrong")["data"]})
        stream = json.dumps({"type": "stdout", "text": data}) + '\n\n{"type":"execution_complete","exit_code":0}\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            execd = Execd(http, "127.0.0.1:43220/proxy/44772", "job-token")
            with pytest.raises(BrokerError, match="disagrees with the verified file digest"):
                await _read_changes(execd, ["fixed", "read-changes", "/tmp/ac-fixture", SHA], changes)

    asyncio.run(run())
