"""Offline tests of the pinned broker protocols and lease handling."""

import asyncio
import base64
import hashlib
import json
import os
import re
import sqlite3
import struct
import subprocess
from contextlib import asynccontextmanager
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryFile
from uuid import uuid4

import httpx
import pytest

from auto_coder.opensandbox_broker import Broker, FixtureRequest, LeaseJournal, Settings, SnapshotRecords, _changes, _file_identity, _read_changes, _validate_snapshot
from auto_coder.opensandbox_broker_payload import _emit
from auto_coder.opensandbox_broker_payload import _read_slice as read_payload
from auto_coder.opensandbox_broker_payload import _snapshot
from auto_coder.opensandbox_broker_transport import BrokerError, CodexTurn, Execd, SandboxAPI, require_executor_auth
from auto_coder.opensandbox_resources import ResourceError, ResourceProfile, initialize_pool
from auto_coder.opensandbox_session_binding import RepairSource

IMAGE = "fixture.example/image@sha256:" + "a" * 64
SHA = "b" * 40
ORIGIN = "http://127.0.0.1:4900"
GATEWAY = "172.27.0.1"
EXECD_WIRE = b'{"type":"init"}\n\n{"type":"ping"}\n\n{"type":"stdout","text":"1000\\n"}\n\n{"type":"execution_complete","exit_code":0}\n\n'


def _decode_snapshot(text):
    return _validate_snapshot({name: _file_identity(name, record) for name, record in json.loads("".join(text.splitlines())).items()})


def snapshot_wire(entries):
    return "".join(json.dumps([name, entries[name]]) + "\n" for name in sorted(entries)) + "null\n"


def identity(content, mode="100644"):
    return mode, len(content), hashlib.sha256(content).hexdigest()


def read_record(spool):
    (length,) = struct.unpack("!I", spool.read(4))
    header = json.loads(spool.read(length))
    return header["path"], spool.read(header["size"])


def resource_profile(tmp_path, monkeypatch, *, memory_gib=12):
    monkeypatch.setattr("auto_coder.opensandbox_resources._host_capacity", lambda: (8, 32, 24))
    pool = tmp_path / "pool.sqlite"
    initialize_pool(pool, 4, memory_gib, 4)
    return ResourceProfile.load(2, 6, pool)


@pytest.fixture
def settings(tmp_path, monkeypatch):
    resources = resource_profile(tmp_path, monkeypatch)
    return Settings(tmp_path / "broker.sock", 1001, 1001, tmp_path, ORIGIN, tmp_path / "key", IMAGE, "synthetic/fixture", 51, SHA, tmp_path / "codex", tmp_path, "fixture-model", "tests/case.py", 40000, 60000, 120, resources)


@pytest.fixture
def frame():
    return {
        "protocol": 6,
        "job_id": "c" * 64,
        "execution_incarnation": "11111111-1111-4111-8111-111111111111",
        "work_branch": "issue-51-attempt-0",
        "repository": "synthetic/fixture",
        "issue_number": 51,
        "source_commit": SHA,
        "image": IMAGE,
        "lease_seconds": 180,
        "prompt": "Implement the fixture contract",
        "source_size": 7,
    }


@pytest.mark.parametrize("field,value", [("image", "fixture:latest"), ("issue_number", 52), ("repository", "actual/repo"), ("source_commit", "0" * 40), ("work_branch", "main"), ("lease_seconds", 901)])
def test_request_must_match_operator_pins(settings, frame, field, value):
    assert FixtureRequest.parse(frame, settings).source_size == 7
    with pytest.raises(BrokerError):
        FixtureRequest.parse({**frame, field: value}, settings)


def test_journal_reopens_without_allowing_replay_or_changed_authority(tmp_path, settings, frame):
    path = tmp_path / "leases.sqlite"
    job = FixtureRequest.parse(frame, settings)
    first = LeaseJournal(path, "fixture", settings.resources)
    lease = first.claim(job, 120)
    restored = LeaseJournal(path, "fixture", settings.resources)
    assert restored.active() == lease
    next_job = replace(job, job_id="d" * 64)
    with pytest.raises(BrokerError, match="cleanup is pending"):
        restored.claim(next_job, 120)
    restored.prepare_create(lease, settings.resources)
    restored.begin_create(lease, job, settings.resources, durable=False)
    bound = restored.bind(lease, "sandbox-1")
    assert first.active() == bound
    restored.retire_paused(bound, settings.resources, expected="pending")
    assert first.active() is None
    with pytest.raises(BrokerError, match="already recorded"):
        first.claim(job, 120)
    with pytest.raises(BrokerError, match="another fixture"):
        LeaseJournal(path, "other fixture", settings.resources)
    assert restored.claim(next_job, 120).sandbox_id == ""


def test_resource_pin_is_distinct_from_registered_bridge_scope(settings, frame):
    from auto_coder.opensandbox_broker import _open_journal

    settings = replace(settings, retain_codex_session=True, repair_test_case="tests/repair.py", closed_bridge_receipts=settings.state / "receipts", closed_bridge_network="a" * 64, closed_bridge_subnet="10.4.0.0/24")
    expected = [ORIGIN, IMAGE, "synthetic/fixture", 51, SHA, 1001, "durable-session", str(settings.codex_home), "fixture-model", "tests/case.py", "tests/repair.py"]
    expected += ["closed-bridge", str(settings.closed_bridge_receipts), "a" * 64, "10.4.0.0/24"]
    journal = _open_journal(settings)
    resources = settings.resources
    assert journal.scope == json.dumps(expected)
    request = FixtureRequest.parse({**frame, "durable_session": True}, settings)
    lease = journal.claim(request, 120)
    journal.prepare_create(lease, resources)
    with sqlite3.connect(journal.path) as db:
        scope, pin = db.execute("SELECT identity,resources FROM broker_scope").fetchone()
        assert scope == journal.scope
        assert json.loads(pin) == ["resources-v1", str(resources.pool), 2, 6, {"identity": resources.budget.identity, "cpu": 4, "memory_gib": 12, "reserve_gib": 4}]
        db.execute("UPDATE broker_scope SET resources='invalid'")
    with pytest.raises(BrokerError, match="exact resource profile"):
        _open_journal(settings)
    with pytest.raises(ResourceError, match="scope changed"):
        journal.begin_create(lease, request, resources, durable=True)
    assert journal.active_disposition(lease) == "create-ready"
    with sqlite3.connect(resources.pool) as db:
        assert db.execute("SELECT * FROM bookings").fetchall() == [(lease.label, 2, 6, 1)]
    with sqlite3.connect(journal.path) as db:
        db.execute("UPDATE broker_scope SET resources=?", (pin,))
    assert _open_journal(settings).retire_unsent(lease, resources)
    with sqlite3.connect(resources.pool) as db:
        assert db.execute("SELECT * FROM bookings").fetchall() == []


def test_pre_profile_journal_cannot_acquire_resource_authority(settings):
    path = settings.state / "leases.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE broker_scope (slot INTEGER PRIMARY KEY CHECK(slot=1), identity TEXT NOT NULL)")
        db.execute("INSERT INTO broker_scope VALUES (1, 'fixture')")
    with pytest.raises(BrokerError, match="exact resource profile"):
        LeaseJournal(path, "fixture", settings.resources)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM broker_scope").fetchall() == [(1, "fixture")]
        assert db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == [("broker_scope",)]


def test_native_session_frames_require_broker_opt_in_and_exact_source(settings, frame):
    durable = replace(settings, retain_codex_session=True, repair_test_case="tests/repair.py")
    initial = {**frame, "durable_session": True}
    assert FixtureRequest.parse(initial, durable).repair is None
    assert FixtureRequest.parse(frame, durable) == FixtureRequest.parse(initial, durable)
    with pytest.raises(BrokerError, match="Unsupported"):
        FixtureRequest.parse(initial, settings)
    head = "e" * 40
    publication = dict(
        repository=settings.repository,
        issue=settings.issue,
        job=frame["job_id"],
        incarnation=frame["execution_incarnation"],
        source=settings.revision,
        pr=72,
        ref=frame["work_branch"],
        head=head,
    )
    repair = {**initial, "job_id": "d" * 64, "source_commit": head, "repair": publication}
    assert FixtureRequest.parse(repair, durable).repair.head == head
    with pytest.raises(BrokerError, match="Unsupported"):
        FixtureRequest.parse({key: value for key, value in repair.items() if key != "durable_session"}, durable)
    with pytest.raises(BrokerError, match="permitted fixture publication"):
        FixtureRequest.parse({**repair, "repair": {**publication, "repository": "synthetic/foreign"}}, durable)
    with pytest.raises(BrokerError, match="permitted fixture"):
        FixtureRequest.parse({**repair, "source_commit": "f" * 40}, durable)
    successor = {**repair, "source_commit": "f" * 40, "successor_tree": "d" * 40, "successor_paths": ["client/file.ts"]}
    parsed = FixtureRequest.parse(successor, durable)
    assert (parsed.repair.publication.head, parsed.repair.head, parsed.repair.successor_tree) == (head, "f" * 40, "d" * 40)
    for paths in ([], ["../escape"], ["scripts/test.sh"], [durable.test_case], [durable.repair_test_case]):
        with pytest.raises(BrokerError, match="protected successor"):
            FixtureRequest.parse({**successor, "successor_paths": paths}, durable)
    for invalid in (head, settings.revision, "short"):
        with pytest.raises(ValueError):
            FixtureRequest.parse({**successor, "source_commit": invalid}, durable)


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
                await execd.upload_source(path, BytesIO(bundle))
            else:
                with pytest.raises(BrokerError, match="did not accept the pinned source pack"):
                    await execd.upload_source(path, BytesIO(bundle))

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


@pytest.mark.parametrize("pause_status", [202, 503])
def test_lost_create_uses_exact_metadata_and_cleanup_never_fabricates_a_receipt(tmp_path, settings, frame, pause_status):
    calls = []
    created_label = ""

    def answer(request):
        nonlocal created_label
        calls.append(request.method)
        if "OPEN-SANDBOX-API-KEY" not in request.headers:
            return httpx.Response(401)
        if request.method == "POST" and request.url.path.endswith("/pause"):
            return httpx.Response(pause_status)
        if request.method == "POST":
            sent = json.loads(request.content)
            created_label = sent["metadata"]["autocoder-lease"]
            assert sent["timeout"] is None
            assert set(sent["env"]) == {"EXECD_ACCESS_TOKEN"}
            assert re.fullmatch(r"sha256:[0-9a-f]{64}", sent["env"]["EXECD_ACCESS_TOKEN"])
            raise httpx.ReadTimeout("fixture lost create reply", request=request)
        if request.url.path.endswith("/sandboxes"):
            assert request.url.params["metadata"] == "autocoder-lease=" + created_label
            return httpx.Response(200, json={"items": [{"id": "sandbox-1", "metadata": {"autocoder-lease": created_label}}], "pagination": {"hasNextPage": False}})
        assert request.method == "GET"
        state = "Paused" if calls.count("POST") >= 2 else "Running"
        return httpx.Response(200, json={"id": "sandbox-1", "image": {"uri": IMAGE}, "metadata": {"autocoder-lease": created_label}, "status": {"state": state}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            journal = LeaseJournal(tmp_path / "leases.sqlite", "fixture", settings.resources)
            broker = Broker(settings, http, SandboxAPI(http, ORIGIN, "fixture-control", 40000, 60000), journal)
            spool = BytesIO()
            result = await broker._run(FixtureRequest.parse(frame, settings), spool, BytesIO(b"fixture"))
            assert result["status"] == "failed" and not spool.getvalue()
            assert result["cleanup_confirmed"] is False
            if pause_status == 503:
                assert journal.active().sandbox_id == "sandbox-1"
                # Restart reconciliation observes the same lease already paused.
                restarted = LeaseJournal(tmp_path / "leases.sqlite", "fixture", settings.resources)
                assert await Broker(settings, http, broker.lifecycle, restarted)._try_cleanup(restarted.active()) is False
                assert restarted.active() is None
            else:
                assert journal.active() is None
            assert "DELETE" not in calls

    asyncio.run(run())


@pytest.mark.parametrize("intent", ["pending", "retain-authorized", "delete-authorized"])
def test_restart_requires_exact_paused_readback_and_never_reuses_sibling(tmp_path, settings, frame, intent):
    path = tmp_path / "leases.sqlite"
    journal = LeaseJournal(path, "fixture", settings.resources)
    job = FixtureRequest.parse(frame, settings)
    lease = _created(journal, job, settings.resources, "sandbox-1", durable=False)
    accepted = intent != "pending"
    if intent == "retain-authorized":
        journal.authorize_retention(lease, "a" * 64)
    elif intent == "delete-authorized":
        # A broker upgrade may interrupt the previous revision after the final ACK.
        with sqlite3.connect(path) as db:
            db.execute("UPDATE leases SET disposition=?, normal_ack=?", (intent, "a" * 64))
    calls = []

    def answer(request):
        assert request.headers["OPEN-SANDBOX-API-KEY"] == "fixture-control"
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(202)
        label = "wrong-lease" if len(calls) == 3 else lease.label
        state = "Running" if len(calls) == 1 else "Paused"
        return httpx.Response(200, json={"id": lease.sandbox_id, "image": {"uri": IMAGE}, "metadata": {"autocoder-lease": label}, "status": {"state": state}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            api = SandboxAPI(http, ORIGIN, "fixture-control", 40000, 60000)
            assert await Broker(settings, http, api, journal)._try_cleanup(lease, success=accepted) is False
            restored = LeaseJournal(path, "fixture", settings.resources)
            assert restored.active() == lease
            assert restored.retention_authorized(lease) is accepted
            fresh = replace(job, job_id="d" * 64)
            with pytest.raises(BrokerError, match="cleanup is pending"):
                restored.claim(fresh, 120)
            assert await Broker(settings, http, api, restored)._try_cleanup(lease, success=restored.retention_authorized(lease)) is accepted
            assert restored.active() is None
            with sqlite3.connect(path) as db:
                assert db.execute("SELECT disposition, normal_ack FROM leases").fetchone() == (("accepted-retained", "a" * 64) if accepted else ("retained", ""))
            with pytest.raises(BrokerError, match="already recorded"):
                restored.claim(job, 120)
            next_lease = restored.claim(fresh, 120)
            restored.prepare_create(next_lease, settings.resources)
            restored.begin_create(next_lease, fresh, settings.resources, durable=False)
            with pytest.raises(BrokerError, match="already bound"):
                restored.bind(next_lease, lease.sandbox_id)
            assert restored.bind(next_lease, "sandbox-2").sandbox_id == "sandbox-2"

    asyncio.run(run())
    endpoint = "/v1/sandboxes/sandbox-1"
    assert calls == [("GET", endpoint), ("POST", endpoint + "/pause"), ("GET", endpoint), ("GET", endpoint)]


@pytest.mark.parametrize(
    "executor_exits,mutate_harness,model_timeout,test_fails,output_fails",
    [(False, False, False, False, False), (True, False, False, False, False), (False, True, False, False, False), (False, False, True, False, False), (False, False, False, True, False), (False, False, False, False, "public"), (False, False, False, False, "terminal")],
)
@pytest.mark.parametrize("require_failing_baseline", [False, True])
@pytest.mark.parametrize("job_seconds", [120, 7200])
def test_broker_returns_only_verified_fixture_changes_and_pauses(tmp_path, monkeypatch, settings, frame, executor_exits, mutate_harness, model_timeout, test_fails, output_fails, require_failing_baseline, job_seconds):
    settings = replace(settings, controller_version="codex-cli 0.180.0", require_failing_baseline=require_failing_baseline, job_seconds=job_seconds)
    if job_seconds == 7200:
        with pytest.raises(BrokerError):
            FixtureRequest.parse(frame, settings)
        for incorrect in (7259, 7261):
            with pytest.raises(BrokerError):
                FixtureRequest.parse({**frame, "lease_seconds": incorrect}, settings)
        frame = {**frame, "lease_seconds": 7260}
    profile_logs = job_seconds == 7200 and not any((executor_exits, mutate_harness, model_timeout, test_fails, output_fails))
    unexpected_log = profile_logs and not require_failing_baseline
    model_log, acceptance_log = "client/logs/test-browser.log", "server/logs/log-service.log"
    test_mode = "profile-test" if profile_logs else "test"
    if profile_logs:
        settings = replace(settings, test_script="scripts/test.sh", disposable_test_logs=(model_log, acceptance_log))
    source = {"scripts/test.sh": identity(b"test runner"), "tests/case.py": identity(b"test case"), "source.py": identity(b"before")}
    changed = {**source, "source.py": identity(b"after")}
    if mutate_harness:
        changed["tests/case.py"] = identity(b"modified harness")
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
            assert request.method != "DELETE"
            if "OPEN-SANDBOX-API-KEY" not in request.headers:
                return httpx.Response(401)
            if request.method == "POST" and path.endswith("/pause"):
                operations.append("pause")
                return httpx.Response(202)
            if request.method == "POST":
                creation = json.loads(request.content)
                assert creation["timeout"] is None
                assert creation["resourceLimits"] == {"cpu": "2", "memory": "6Gi"}
                label = creation["metadata"]["autocoder-lease"]
                assert set(creation["env"]) == {"EXECD_ACCESS_TOKEN"}
                verifier = creation["env"]["EXECD_ACCESS_TOKEN"]
                return httpx.Response(202, json={"id": "sandbox-1"})
            if path.endswith("/8080"):
                return httpx.Response(200, json={"endpoint": "172.27.0.1:43264"})
            if path.endswith("/44772"):
                return httpx.Response(200, json={"endpoint": "172.27.0.1:43220/proxy/44772"})
            return httpx.Response(200, json={"id": "sandbox-1", "status": {"state": "Paused" if "pause" in operations else "Running"}, "image": {"uri": IMAGE}, "metadata": {"autocoder-lease": label}})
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
            assert b"fixture" in request.content or b'filename="scan-policy"' in request.content
            if profile_logs and b'filename="scan-policy"' in request.content:
                assert json.dumps([3, model_log]).encode() in request.content
                assert json.dumps([3, acceptance_log]).encode() in request.content
            operations.append("policy" if b'filename="scan-policy"' in request.content else "pack")
            return httpx.Response(200)
        payload = json.loads(request.content)
        argv = payload["argv"]
        if payload["background"]:
            assert payload["timeout"] == (job_seconds + 50) * 1000
            assert payload["cwd"].endswith("/checkout") and payload["uid"] == 1000
            assert f"HOME=/home/node/.autocoder-{label}" in argv
            assert f"CODEX_HOME=/home/node/.autocoder-{label}/.codex" in argv
            assert f"TMPDIR=/tmp/ac-{label}/tmp" in argv
            assert argv[argv.index("exec-server") - 1] == "/opt/package/bin/codex"
            assert "--ws-token-sha256" in argv
            operations.append("executor")
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content='{"type":"init","id":"cmd-fixture"}\n\n{"type":"execution_complete"}\n\n')
        if argv[-1] == "--version":
            return sse("codex-cli 0.180.0")
        if argv[-2:] == ["exec-server", "--help"]:
            return sse("--listen <URL>\n--ws-auth <MODE>\n--ws-token-sha256 <HASH>")
        mode = argv[-4]
        if mode == "resources":
            assert payload["uid"] == 0 and argv[-3:] == ["/", SHA, ""]
            return sse("[200000,100000,6442450944,0,0]")
        operations.append(mode)
        assert payload["uid"] == (0 if mode in {"collect", "read-changes"} else 1000)
        if mode == "codex-distribution":
            return sse(json.dumps("/opt/package/bin/codex"))
        if mode == "prepare":
            return sse(snapshot_wire(source))
        if mode == "collect":
            if profile_logs and "model" in operations:
                workspace = tmp_path / "fixture-tree"
                (workspace / ".git").mkdir(parents=True, exist_ok=True)
                (workspace / ".git/HEAD").write_text(SHA + "\n")
                (workspace / "source.py").write_bytes(b"after")
                for name in (model_log, acceptance_log) if operations.count(test_mode) > int(require_failing_baseline) else (model_log,):
                    log = workspace / name
                    log.parent.mkdir(parents=True, exist_ok=True)
                    log.write_text("test output")
                if unexpected_log and test_mode in operations:
                    (workspace / "client/logs/test-unexpected.log").write_text("unapproved log")
                snapshot = _snapshot(workspace, SHA, frozenset(), set(), set(), set(settings.disposable_test_logs))
                return sse(snapshot_wire({**source, **snapshot}))
            return sse(snapshot_wire(changed if "model" in operations else source))
        if mode == "read-changes":
            assert json.loads(argv[-1]) == ["source.py", 0, 5]
            return sse(json.dumps(base64.b64encode(b"after").decode()))
        if mode == test_mode:
            return sse("0" if "model" in operations and not test_fails else "1")
        return sse()

    @asynccontextmanager
    async def relay(port):
        assert port == 43264
        try:
            yield "ws://127.0.0.1:45000"
        finally:
            operations.append("revocation")

    async def codex(binary, home, working, model, cwd, endpoint, bearer, prompt, public_output, *, turn_factory):
        assert (model, endpoint) == ("fixture-model", "ws://127.0.0.1:45000")
        assert prompt.startswith(frame["prompt"]) if profile_logs else prompt == frame["prompt"]
        assert bearer and cwd.endswith("/checkout")
        operations.append("model")
        if output_fails == "public":
            # Even if the controller masks the storage error, no handoff is authorized.
            with pytest.raises(OSError, match="fixture fsync"):
                public_output("unsaved public output")
            return
        public_output(f"Visible status Bearer {bearer}")
        if not model_timeout:
            public_output("large public output " + "x" * 12000)
        if model_timeout:
            raise TimeoutError
        return "ACTION_SUMMARY: Fixed source.py"

    monkeypatch.setattr("auto_coder.opensandbox_broker.executor_relay", relay)
    monkeypatch.setattr("auto_coder.opensandbox_broker.run_codex", codex)
    if output_fails:
        from auto_coder import opensandbox_broker as broker_module

        append = broker_module._append_evidence

        def fail_public_write(path, record):
            if (output_fails == "public" and record["type"] == "agent_message") or (output_fails == "terminal" and record.get("outcome") == "verified"):
                raise OSError("fixture fsync")
            append(path, record)

        monkeypatch.setattr(broker_module, "_append_evidence", fail_public_write)
    if executor_exits:
        monkeypatch.setattr("auto_coder.opensandbox_broker_transport._EXECUTOR_READY_SECONDS", 0.05)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            journal = LeaseJournal(tmp_path / "leases.sqlite", "fixture", settings.resources)
            broker = Broker(settings, http, SandboxAPI(http, ORIGIN, "fixture-control", 43220, 43320, advertised_host=GATEWAY), journal)
            spool = BytesIO()

            async def acknowledge(provisional):
                assert provisional["status"] == "provisional"
                assert not output_fails
                records = [json.loads(line) for line in (tmp_path / f"{label}.jsonl").read_text().splitlines()]
                assert records == [
                    {"type": "resource_request", "cpu": "2", "memory": "6Gi"},
                    {"type": "cgroup", "phase": "before", "quota": 200000, "period": 100000, "memory_bytes": 6442450944, "oom": 0, "oom_kill": 0},
                    {"type": "agent_message", "text": "Visible status [redacted]"},
                    {"type": "agent_message", "text": "large public output " + "x" * 12000},
                    {"type": "cgroup", "phase": "after", "quota": 200000, "period": 100000, "memory_bytes": 6442450944, "oom": 0, "oom_kill": 0},
                    {"type": "terminal", "outcome": "verified", "stage": "handoff", "deleted": False},
                ]
                return "a" * 64

            result = await broker._run(FixtureRequest.parse(frame, settings), spool, BytesIO(b"fixture"), acknowledge)
            assert operations[:4] == ["execd-warming", "execd-starting", "execd-authenticated", "execd-denied"]
            baseline = [test_mode, "collect"] if require_failing_baseline else []
            startup = ["init", "pack", "prepare", "codex-distribution", "policy", *baseline, "executor-home", "executor", "executor-close"]
            assert operations[4 : 4 + len(startup)] == startup
            downstream = operations[4 + len(startup) :]
            assert (result["cleanup_confirmed"], result["source_commit"]) == (not (executor_exits or mutate_harness or model_timeout or test_fails or output_fails or unexpected_log), SHA)
            if executor_exits:
                assert (result["status"], spool.getvalue(), result["uid"]) == ("failed", b"", None)
                assert downstream == ["executor-status", "pause"]
                assert result["turn_completed"] is False
            elif output_fails:
                assert result["status"] == "failed"
                assert downstream == ["executor-auth", "model", "revocation", *(["collect", test_mode, "collect", "read-changes"] if output_fails == "terminal" else []), "pause"]
            elif model_timeout:
                assert (result["status"], spool.getvalue(), result["uid"]) == ("failed", b"", None)
                assert downstream == ["executor-auth", "model", "revocation", "pause"]
                evidence = [json.loads(line) for line in next(tmp_path.glob("*.jsonl")).read_text().splitlines()]
                assert evidence == [
                    {"type": "resource_request", "cpu": "2", "memory": "6Gi"},
                    {"type": "cgroup", "phase": "before", "quota": 200000, "period": 100000, "memory_bytes": 6442450944, "oom": 0, "oom_kill": 0},
                    {"type": "agent_message", "text": "Visible status [redacted]"},
                    {"type": "cgroup", "phase": "after", "quota": 200000, "period": 100000, "memory_bytes": 6442450944, "oom": 0, "oom_kill": 0},
                    {"type": "terminal", "outcome": "timeout", "stage": "model", "deleted": False},
                ]
            elif test_fails:
                assert (result["status"], spool.getvalue(), result["uid"]) == ("failed", b"", None)
                assert downstream == ["executor-auth", "model", "revocation", "collect", "test", "pause"]
            elif unexpected_log:
                assert result["status"] == "failed" and not spool.getvalue()
                assert downstream == ["executor-auth", "model", "revocation", "collect", test_mode, "collect", "pause"]
            elif mutate_harness:
                assert (result["status"], spool.getvalue(), result["uid"]) == ("failed", b"", None)
                assert downstream == ["executor-auth", "model", "revocation", "collect", "pause"]
            else:
                assert (result["status"], result["ack"]) == ("completed", "a" * 64)
                assert read_record(spool) == ("source.py", b"after")
                assert spool.read() == bytes(4)
                assert downstream == ["executor-auth", "model", "revocation", "collect", test_mode, "collect", "read-changes", "pause"]
                assert result["cleanup_confirmed"] is True
                archive = (tmp_path / f"{label}.jsonl").read_text().splitlines()
                assert json.loads(archive[-1]) == {"type": "cleanup", "outcome": "verified", "stage": "handoff", "deleted": False, "retained": True}
            with sqlite3.connect(journal.path) as db:
                assert db.execute("SELECT disposition FROM leases").fetchone() == (("accepted-retained" if result["status"] == "completed" else "retained"),)
            assert journal.active() is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "workspace,status,error",
    [
        ("file:///tmp/fixture", "completed", None),
        ("file:///tmp/fixture", "failed", None),
        ("file:///tmp/fixture", "completed", {"message": "turn failed"}),
        ("file:///tmp/previous-sibling", "completed", None),
    ],
)
def test_codex_rpc_uses_matching_turn_status_independently_of_model_prose(workspace, status, error):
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
            {"id": 3, "result": {"cwd": workspace}},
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
        if workspace != "file:///tmp/fixture":
            with pytest.raises(BrokerError, match="remote executor did not confirm the job workspace"):
                await turn.implement("fixture-model", "/tmp/fixture", "ws://127.0.0.1:45000", "job-bearer", "fixture prompt")
            assert [message["method"] for message in writer.messages] == ["initialize", "initialized", "environment/add", "environment/info"]
            return
        if status == "completed" and error is None:
            assert await turn.implement("fixture-model", "/tmp/fixture", "ws://127.0.0.1:45000", "job-bearer", "fixture prompt") == "Ordinary model prose."
        else:
            with pytest.raises(BrokerError, match="did not complete"):
                await turn.implement("fixture-model", "/tmp/fixture", "ws://127.0.0.1:45000", "job-bearer", "fixture prompt")
        assert [message["method"] for message in writer.messages] == ["initialize", "initialized", "environment/add", "environment/info", "thread/start", "turn/start"]
        assert writer.messages[2]["params"]["authBearerToken"] == "job-bearer"
        assert writer.messages[4]["params"]["ephemeral"] is True
        assert writer.messages[5]["params"]["threadId"] == "thread-1"
        for message in writer.messages[-2:]:
            assert message["params"]["environments"] == [{"environmentId": "fixture", "cwd": "/tmp/fixture"}]

    asyncio.run(run())


@pytest.mark.parametrize("path", ["/elsewhere", "nested/../file", ".git/config", "nested/.GIT/config"])
def test_result_protocol_refuses_unsafe_paths(path):
    with pytest.raises(BrokerError):
        _decode_snapshot(json.dumps({path: identity(b"text")}))
    approved = _decode_snapshot(json.dumps({"source.py": identity(b"text")}))
    with pytest.raises(BrokerError, match="no file changes"):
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
        assert argv[-4] == "read-changes" and json.loads(argv[-1]) == [name, 0, 18]
        blob = read_payload(tmp_path, SHA, name, 0, 18)
        assert blob == base64.b64encode(b"one genuine change").decode()
        records = [{"type": "stdout", "text": json.dumps(blob)}, {"type": "execution_complete", "exit_code": 0}]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(f"{json.dumps(event)}\n\n" for event in records))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            execd = Execd(http, "127.0.0.1:43220/proxy/44772", "job-token")
            spool = BytesIO()
            await _read_changes(execd, ["fixed", "read-changes", str(tmp_path), SHA], changes, spool)
            assert read_record(spool) == (name, b"one genuine change")
            assert spool.read() == bytes(4)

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
        read_payload(tmp_path, SHA, "link/child", 0, 1)
    os.mkfifo(tmp_path / "unexpected-pipe")
    with pytest.raises(RuntimeError, match="special file"):
        _snapshot(tmp_path, SHA, frozenset(), set(), set())
    head.write_text("e" * 40 + "\n")
    with pytest.raises(RuntimeError, match="Pinned HEAD changed"):
        _snapshot(tmp_path, SHA, frozenset(), set(), set())


def test_broker_refuses_sparse_bytes_that_differ_from_quiesced_metadata():
    changes = _changes({}, _decode_snapshot(json.dumps({"source.py": identity(b"right")})))

    def answer(request):
        data = json.dumps(base64.b64encode(b"wrong").decode())
        stream = json.dumps({"type": "stdout", "text": data}) + '\n\n{"type":"execution_complete","exit_code":0}\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            execd = Execd(http, "127.0.0.1:43220/proxy/44772", "job-token")
            with pytest.raises(BrokerError, match="disagrees with the verified file digest"):
                await _read_changes(execd, ["fixed", "read-changes", "/tmp/ac-fixture", SHA], changes, BytesIO())

    asyncio.run(run())


@pytest.mark.usefixtures("_use_real_commands")
def test_large_sparse_result_crosses_previous_file_and_byte_limits(tmp_path):
    from auto_coder.opensandbox_issue import _import_changes

    original = tmp_path / "sandbox"
    original.mkdir()
    (original / ".git").mkdir()
    (original / ".git/HEAD").write_text(SHA + "\n")
    worker = tmp_path / "worker"
    worker.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=worker, check=True)
    small = {f"change-{number:04d}.txt": f"line {number}\n".encode() for number in range(520)}
    contents = {**small, "large.dat": b"a" * (9 * 1024 * 1024 + 17), "another.dat": b"b" * (3 * 1024 * 1024 + 31)}
    (original / "untouched").write_bytes(b"baseline")
    before = _snapshot(original, SHA, frozenset(), set(), set())
    for name, data in contents.items():
        (original / name).write_bytes(data)
    after = _snapshot(original, SHA, frozenset(), set(), set())
    changes = _changes(_decode_snapshot(json.dumps(before)), _decode_snapshot(json.dumps(after)))
    assert set(changes) == set(contents)

    class Slices:
        async def command(self, argv, *, uid, limit):
            assert uid == 0 and limit == 512 * 1024
            return json.dumps(read_payload(original, SHA, *json.loads(argv[-1])))

    with TemporaryFile(dir=tmp_path) as spool:
        asyncio.run(_read_changes(Slices(), ["read-changes"], changes, spool))

        def read(size):
            assert size <= 256 * 1024
            return spool.read(size)

        def finish():
            assert spool.read(1) == b""

        _import_changes(worker, read, finish)
    assert {item.name for item in worker.iterdir()} == {".git", *contents}
    for name, data in contents.items():
        assert (worker / name).read_bytes() == data


def test_snapshot_stream_exceeds_previous_inventory_envelope():
    records = SnapshotRecords()
    transferred = 0
    for index in range(5000):
        name = f"{index:05d}/" + "/".join(["a" * 190] * 14)
        line = json.dumps([name, identity(b"tracked")]) + "\n"
        transferred += len(line)
        records.feed(line[:100])
        records.feed(line[100:])
    records.feed("null\n")
    assert transferred > 12 * 1024 * 1024
    assert len(records.finish()) == 5000


@pytest.mark.parametrize("suffix", ["", "null", "null\nnull\n", '["a",["100644",0,"bad"]]\n'])
def test_snapshot_stream_rejects_incomplete_or_invalid_records(suffix):
    records = SnapshotRecords()
    records.feed(json.dumps(["a", identity(b"file")]) + "\n")
    with pytest.raises(BrokerError):
        records.feed(suffix)
        records.finish()


def test_scan_policy_exceeds_previous_argv_budget_and_rejects_tampering(tmp_path):
    from auto_coder.opensandbox_broker_payload import _load_policy

    paths = {f"vendor/tracked-{index:06d}-{'a' * 100}" for index in range(600)}
    content = b"".join(json.dumps([1, path]).encode() + b"\n" for path in sorted(paths))
    assert len(content) > 64 * 1024
    file = tmp_path / "scan-policy"
    file.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    assert _load_policy(file, digest) == [set(), paths, set(), set()]
    file.write_bytes(content[:-1])
    with pytest.raises(RuntimeError, match="framing"):
        _load_policy(file, digest)
    file.write_bytes(content.replace(b"vendor/", b"another/"))
    with pytest.raises(RuntimeError, match="digest mismatch"):
        _load_policy(file, digest)


@pytest.mark.parametrize(
    "options",
    [
        {"test_args": ("server/case.ts",)},
        {"test_script": "../outside"},
        {"test_script": "scripts/server.sh", "test_args": ("--grep",)},
        {"test_script": "scripts/server.sh", "test_args": ("server/*.ts",)},
        {"test_script": "scripts/server.sh", "test_seconds": 181},
        {"test_script": "scripts/server.sh", "test_seconds": 115},
    ],
)
def test_prepared_test_profile_rejects_unscoped_options(settings, options):
    from auto_coder.opensandbox_broker import _validate_test_profile

    with pytest.raises(ValueError):
        _validate_test_profile(replace(settings, **options))


def test_prepared_test_profile_dispatches_literal_files(tmp_path, monkeypatch, settings):
    from auto_coder import opensandbox_broker_payload as payload
    from auto_coder.opensandbox_broker import _validate_test_profile

    script = "scripts/server.sh"
    cases = ["server/tests/one.ts", "server/tests/two.ts"]
    _validate_test_profile(replace(settings, test_script=script, test_case=cases[0], test_args=(cases[1],), test_seconds=90, server_test_files_only=True))
    workspace = tmp_path / "checkout"
    (workspace / ".git").mkdir(parents=True)
    (workspace / ".git/HEAD").write_text(SHA + "\n")
    monkeypatch.setattr(payload, "_verify_mounts", lambda: None)
    monkeypatch.setattr(payload.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(payload.sys, "argv", ["payload", "profile-test", str(tmp_path), SHA, json.dumps([script, cases, 90, True, []])])

    def run(argv, **options):
        assert argv == ["/bin/bash", str(workspace / script), *(str(workspace / case) for case in cases)]
        assert options["cwd"] == workspace and options["timeout"] == 90
        assert options["env"]["SERVER_TEST_FILES_ONLY"] == "1"
        assert options["env"]["NODE_ENV"] == "test"
        assert options["env"]["npm_config_offline"] == "true"
        assert Path(options["env"]["HOME"]).parent == tmp_path
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(payload.subprocess, "run", run)
    payload.main()


@pytest.mark.parametrize("name", ["GITHUB_TOKEN", "NODE_OPTIONS", "LD_PRELOAD", "PATH", "NODE_ENV", "AWS_REGION", "NPM_CONFIG_USERCONFIG"])
def test_image_environment_rejects_reserved_names(settings, name):
    from auto_coder.opensandbox_broker import _validate_test_profile

    with pytest.raises(ValueError):
        _validate_test_profile(replace(settings, test_script="scripts/server.sh", image_test_env=(name,)))


def test_image_environment_only_accepts_exact_synthetic_entries(tmp_path, monkeypatch):
    from auto_coder import opensandbox_broker_payload as payload

    path = tmp_path / "test-env.json"
    monkeypatch.setattr(payload, "_require_image_owned", lambda item: None)
    names = ["OAUTH_ISSUER", "VITE_FIREBASE_API_KEY"]
    values = {"OAUTH_ISSUER": "http://localhost:2222", "VITE_FIREBASE_API_KEY": "dummy-fixture"}
    path.write_text(json.dumps(values))
    assert payload._test_environment(path, names) == values
    for invalid in ('{"OAUTH_ISSUER":"one","OAUTH_ISSUER":"two"}', json.dumps({**values, "PATH": "/tmp"}), json.dumps({**values, "VITE_FIREBASE_API_KEY": "nonfixture"})):
        path.write_text(invalid)
        with pytest.raises(RuntimeError):
            payload._test_environment(path, names)


def test_profile_prompt_names_exact_harness_and_offline_test_command(settings):
    from auto_coder.opensandbox_broker import _test_profile_prompt

    harness = {"scripts/run-server.sh", "server/tests/main.ts", "server/tests/other.ts", "server/package-lock.json"}
    profile = replace(
        settings,
        test_script="scripts/run-server.sh",
        test_case="server/tests/main.ts",
        test_args=("server/tests/other.ts",),
        test_protect=("server/package-lock.json",),
        server_test_files_only=True,
        image_test_env=("OAUTH_ISSUER",),
    )
    assert _test_profile_prompt("Adopted contract", settings, harness) == "Adopted contract"
    text = _test_profile_prompt("Adopted contract", profile, harness)
    assert text.startswith("Adopted contract\n\n")
    assert {line.removeprefix("- `").removesuffix("`") for line in text.splitlines() if line.startswith("- `")} == harness
    assert 'env NODE_ENV=test npm_config_offline=true SERVER_TEST_FILES_ONLY=1 /bin/bash scripts/run-server.sh "$PWD/server/tests/main.ts" "$PWD/server/tests/other.ts"' in text
    assert "add them in new files" in text and "Do not run npm ci" in text
    assert "OAUTH_ISSUER" in text
    outliner = replace(profile, repository="outliner-online/outliner", image_test_setup=True)
    assert _test_profile_prompt("Adopted contract", outliner, harness) == text
    assert _test_profile_prompt("Adopted contract", replace(profile, stock_runtime_image=IMAGE), harness) == text
    prepared = _test_profile_prompt("Adopted contract", replace(outliner, stock_runtime_image=IMAGE), harness)
    assert prepared.startswith(text + "\n\n")
    assert "/opt/auto-coder/prepare-tests" in prepared
    assert "bash scripts/ci-e2e-start.sh" in prepared
    assert "SKIP_AUTO_SETUP=1 bash scripts/test.sh" in prepared


def test_codex_evidence_admits_only_public_messages():
    messages = []
    turn = CodexTurn(None, None, messages.append)
    turn.thread_id = "thread-fixture"
    for item in (
        {"type": "reasoning", "text": "private reasoning"},
        {"type": "commandExecution", "text": "tool auth"},
        {"type": "agentMessage", "text": "User-facing answer"},
    ):
        turn.record({"method": "item/completed", "params": {"threadId": "thread-fixture", "item": item}})
    assert messages == ["User-facing answer"]


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("fault", ["success", "ignored", "early", "invalid", "no-final", "lost-confirmation", "terminal-fsync"])
def test_unix_provisional_handoff_controls_accepted_retention(tmp_path, settings, frame, monkeypatch, fault):
    import socket
    from tempfile import TemporaryDirectory

    from auto_coder.opensandbox_issue import OpenSandboxIssueError, _Broker

    events = []
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    (workspace / ".gitignore").write_text("ignored.txt\n")

    class Lifecycle:
        async def require_auth(self):
            pass

        async def create(self, *_args):
            return "sandbox-1"

        async def wait_ready(self, *_args):
            pass

        async def endpoint(self, _identifier, port):
            return "127.0.0.1:43000/proxy/44772" if port == 44772 else "127.0.0.1:43001"

        async def pause(self, identifier, image, label):
            assert (identifier, image) == ("sandbox-1", IMAGE)
            events.append("pause")
            if fault == "success":
                evidence = (tmp_path / f"{label}.jsonl").read_text()
                assert "visible fixture output" in evidence and '"outcome": "verified"' in evidence

    async def require_auth(_execd):
        pass

    async def implement(_broker, _execd, _port, _request, _lease, spool, _pack, _progress):
        from auto_coder.opensandbox_broker import _append_evidence

        _append_evidence(tmp_path / f"{_lease.label}.jsonl", {"type": "agent_message", "text": "visible fixture output"})
        _progress.output = "ACTION_SUMMARY: Added fixture"
        content = b"valid edit"
        name = "ignored.txt" if fault == "ignored" else "new.txt"
        header = json.dumps({"path": name, "size": len(content), "digest": hashlib.sha256(content).hexdigest(), "executable": False}).encode()
        spool.write(struct.pack("!I", len(header)) + header + content + bytes(4))
        spool.seek(0)
        if fault == "early":
            await asyncio.sleep(0.1)

    monkeypatch.setattr(Execd, "require_auth", require_auth)
    monkeypatch.setattr(Broker, "_implement", implement)
    if fault == "terminal-fsync":
        from auto_coder import opensandbox_broker as module

        append = module._append_evidence

        def fail_terminal(path, record):
            if record.get("outcome") == "verified":
                raise OSError("fixture terminal fsync")
            append(path, record)

        monkeypatch.setattr(module, "_append_evidence", fail_terminal)
    settings = replace(settings, worker_uid=os.getuid())
    identity = {key: frame[key] for key in ("protocol", "job_id", "execution_incarnation", "source_commit", "image")}

    async def run(path):
        async with httpx.AsyncClient() as client:
            journal = LeaseJournal(tmp_path / "leases.sqlite", "fixture", settings.resources)
            service_broker = Broker(settings, client, Lifecycle(), journal)
            done = asyncio.Event()

            async def handle(reader, writer):
                if fault == "no-final":
                    original_write = writer.write

                    def drop_completion(data):
                        if b'"status": "completed"' in data:
                            writer.close()
                            raise BrokenPipeError
                        original_write(data)

                    writer.write = drop_completion
                try:
                    await service_broker.connection(reader, writer)
                finally:
                    done.set()

            async with await asyncio.start_unix_server(handle, path):

                def worker():
                    if fault in {"early", "invalid", "lost-confirmation"}:
                        with socket.socket(socket.AF_UNIX) as peer:
                            peer.settimeout(5)
                            peer.connect(path)
                            data = json.dumps(frame).encode()
                            peer.sendall(struct.pack("!I", len(data)) + data + b"fixture")
                            if fault != "early":
                                with peer.makefile("rb") as stream:
                                    size = struct.unpack("!I", stream.read(4))[0]
                                    assert json.loads(stream.read(size))["status"] == "provisional"
                                    size = struct.unpack("!I", stream.read(4))[0]
                                    stream.read(size + len(b"valid edit") + 4)
                                    challenge = stream.read(32)
                                    if fault == "lost-confirmation":
                                        peer.sendall(challenge)
                                        size = struct.unpack("!I", stream.read(4))[0]
                                        receipt = json.loads(stream.read(size))
                                        assert (receipt["status"], receipt["ack"]) == ("completed", challenge.hex())
                                        return
                            peer.sendall(b"x" * 32)
                        return
                    caller = _Broker(path, os.getuid(), IMAGE)
                    if fault == "ignored":
                        with pytest.raises(OpenSandboxIssueError, match="ignored"):
                            caller.execute(frame, workspace, identity, BytesIO(b"fixture"), 180)
                    elif fault in {"no-final", "terminal-fsync"}:
                        with pytest.raises(OpenSandboxIssueError):
                            caller.execute(frame, workspace, identity, BytesIO(b"fixture"), 180)
                    else:
                        caller.execute(frame, workspace, identity, BytesIO(b"fixture"), 180)

                await asyncio.to_thread(worker)
                await asyncio.wait_for(done.wait(), 5)
            if fault == "early":
                assert events in ([], ["pause"])
            else:
                assert events == ["pause"]
                with sqlite3.connect(journal.path) as db:
                    assert db.execute("SELECT disposition FROM leases").fetchone() == (("accepted-retained" if fault == "success" else "retained"),)
            assert journal.active() is None

    with TemporaryDirectory(prefix="ac-ack-", dir="/tmp") as directory:
        asyncio.run(run(directory + "/broker.sock"))


def test_partial_public_text_is_streamed_and_redacted_across_chunks():
    from tempfile import TemporaryFile

    from auto_coder.opensandbox_broker_transport import _emit_partial_public_output

    messages = []
    with TemporaryFile() as spool:
        turn = CodexTurn(None, None, messages.append, spool)
        turn.thread_id = "fixture"
        prefix = "界" * 24000
        for delta in (prefix, " Bear", "er ", "secret-", "value ", "tail"):
            turn.record({"method": "item/agentMessage/delta", "params": {"threadId": "fixture", "delta": delta}})
        _emit_partial_public_output(spool, "secret-value", messages.append)
    assert "".join(messages) == prefix + " [redacted] tail"
    assert len(messages) > 3


@pytest.mark.parametrize(
    "message,bearer,expected",
    [
        ("Bearer \r\nfixture-value", "", "[redacted]\r\n[redacted]"),
        ("api_key:\n\nfixture-value", "", "[redacted]\n\n[redacted]"),
        ("Bearer \u2028fixture-value", "", "[redacted]\u2028[redacted]"),
        ("fixture\nvalue", "fixture\nvalue", "[redacted]\n[redacted]"),
    ],
)
def test_terminal_redaction_preserves_line_boundaries(message, bearer, expected):
    from auto_coder.opensandbox_broker_transport import redact_public_output

    assert redact_public_output(message, bearer, preserve_lines=True) == expected


def test_codex_cleanup_and_partial_write_do_not_mask_original_failure(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from auto_coder import opensandbox_broker_transport as transport

    async def communicate():
        raise OSError("close failed")

    async def launch(*_args, **kwargs):
        assert kwargs["env"] == {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path), "CODEX_EXEC_SERVER_URL": "none"}
        return SimpleNamespace(stdin=object(), stdout=object(), pid=42, communicate=communicate)

    async def implement(turn, *_args):
        turn.partial_output.write(b"partial public text")
        raise BrokerError("initial failure")

    def failed_write(_text):
        raise OSError("evidence write failed")

    monkeypatch.setattr(transport.asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(transport.os, "killpg", lambda *_args: None)
    monkeypatch.setattr(transport.CodexTurn, "implement", implement)
    with pytest.raises(BrokerError, match="initial failure"):
        asyncio.run(transport.run_codex(tmp_path / "codex", tmp_path, str(tmp_path), "model", "/checkout", "endpoint", "bearer", "prompt", failed_write))


@pytest.mark.parametrize("kind", ["tracked", "unexpected", "symlink", "hardlink", "executable", "parent-symlink"])
def test_disposable_log_constraints(tmp_path, kind):
    from auto_coder.opensandbox_broker import _check_test_log_source

    name = "client/logs/test-browser.log"
    if kind == "tracked":
        with pytest.raises(BrokerError, match="overlaps pinned source"):
            _check_test_log_source((name,), _decode_snapshot(json.dumps({name: identity(b"pinned")})))
        return
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_text(SHA + "\n")
    log = tmp_path / name
    log.parent.mkdir(parents=True)
    if kind == "unexpected":
        other = log.with_name("test-unexpected.log")
        other.write_text("not declared")
        assert set(_snapshot(tmp_path, SHA, frozenset(), set(), set(), {name})) == {"client/logs/test-unexpected.log"}
        return
    if kind == "symlink":
        log.symlink_to("missing")
    elif kind == "hardlink":
        other = log.with_name("other")
        other.write_text("shared")
        os.link(other, log)
    elif kind == "parent-symlink":
        log.parent.rmdir()
        log.parent.symlink_to("missing")
    else:
        log.write_text("executable")
        log.chmod(0o650)
    with pytest.raises((RuntimeError, OSError)):
        _snapshot(tmp_path, SHA, frozenset(), set(), set(), {name})


@pytest.mark.parametrize("version", ["codex-cli 0.179.0", "codex-cli 0.180.0", "codex-cli 0.181.0"])
def test_stable_codex_version_is_diagnostic(version):
    from auto_coder.opensandbox_broker_transport import codex_version, require_codex_options

    assert codex_version(version) == version
    require_codex_options("  --listen <URL>\n  --ws-auth <MODE>\n  --ws-token-sha256 <HASH>", "--listen", "--ws-auth", "--ws-token-sha256")
    with pytest.raises(BrokerError, match="lacks required"):
        require_codex_options("  --listen <URL>\n  --ws-auth <MODE>", "--listen", "--ws-auth", "--ws-token-sha256")


@pytest.mark.parametrize("version", ["", "other 0.180.0", "codex-cli 0.180.0-beta.1"])
def test_mislabeled_codex_version_refuses(version):
    from auto_coder.opensandbox_broker_transport import codex_version

    with pytest.raises(BrokerError, match="stable Codex"):
        codex_version(version)


@pytest.mark.parametrize("fault,reason", [("companion", "distribution readiness"), ("path", "native executable"), ("mismatch", "release differs"), ("capability", "lacks required")])
def test_executor_readiness_refuses_before_model_entry(tmp_path, settings, frame, fault, reason):
    from auto_coder.opensandbox_broker import ExecutionProgress

    class FixtureExecd:
        async def upload_source(self, path, pack):
            pass

        async def snapshot(self, argv, consume, *, uid):
            assert (argv[-4], uid) == ("prepare", 1000)
            consume(snapshot_wire({"scripts/test.sh": identity(b"runner"), "tests/case.py": identity(b"case")}))

        async def command(self, argv, **kwargs):
            if argv[-4] == "resources":
                return "[200000,100000,6442450944,0,0]"
            if argv[-4] == "init":
                return ""
            if argv[-4] == "codex-distribution":
                if fault == "companion":
                    raise BrokerError("Unavailable companion")
                return json.dumps("relative/codex" if fault == "path" else "/opt/native/codex")
            if argv[-1] == "--version":
                assert argv[-2] == "/opt/native/codex"
                return "codex-cli 0.181.0" if fault == "mismatch" else "codex-cli 0.180.0"
            assert argv[-3:] == ["/opt/native/codex", "exec-server", "--help"]
            return "--listen <URL>\n--ws-auth <MODE>\n--ws-token-sha256-other <HASH>"

    settings = replace(settings, controller_version="codex-cli 0.180.0")
    job = FixtureRequest.parse(frame, settings)
    journal = LeaseJournal(tmp_path / "leases.sqlite", "fixture", settings.resources)
    lease = _created(journal, job, settings.resources, "sandbox-1", durable=False)
    broker = Broker(settings, None, None, journal)
    with pytest.raises(BrokerError, match=reason):
        asyncio.run(broker._implement(FixtureExecd(), 43000, job, lease, BytesIO(), BytesIO(), ExecutionProgress()))


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("package", ["full", "standalone", "not-executable", "broken", "outside", "missing-listener"])
def test_broker_startup_requires_usable_official_package_layout(tmp_path, monkeypatch, settings, package, broker_argv):
    from auto_coder import opensandbox_broker as broker

    native = tmp_path / "platform" / "bin" / "codex"
    native.parent.mkdir(parents=True)
    options = "--other" if package == "missing-listener" else "--listen <URL>"
    native.write_text(f'#!/bin/sh\nif [ "$1" = "--version" ]; then echo "codex-cli 0.180.0"; else echo "  {options}"; fi\n')
    native.chmod(0o755)
    entry = tmp_path / "codex"
    entry.symlink_to(native)
    if package != "standalone":
        companion = native.with_name("codex-code-mode-host")
        if package == "outside":
            companion.symlink_to(tmp_path / "elsewhere")
        companion.write_text("#!/bin/sh\nexit " + ("1" if package == "broken" else "0") + "\n")
        companion.chmod(0o644 if package == "not-executable" else 0o755)

    tmp_path.chmod(0o700)
    settings.key_file.write_text("fixture-key")
    settings.key_file.chmod(0o600)
    import sys

    broker_argv[broker_argv.index("--codex") + 1] = str(entry)
    monkeypatch.setattr(sys, "argv", broker_argv)
    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)
    served = []

    async def serve(ready, key, journal):
        assert ready.resources == settings.resources
        served.append((ready.codex, ready.controller_version))

    monkeypatch.setattr(broker, "_serve", serve)
    previous = os.umask(0o077)
    try:
        if package == "full":
            broker.main()
            broker.main()
            for option, changed in [("--sandbox-cpu", "3"), ("--sandbox-memory-gib", "8")]:
                index = sys.argv.index(option) + 1
                original = sys.argv[index]
                sys.argv[index] = changed
                with pytest.raises(SystemExit, match="another fixture"):
                    broker.main()
                sys.argv[index] = original
            with sqlite3.connect(settings.resources.pool) as db:
                db.execute("UPDATE budget SET reserve_gib=5")
            with pytest.raises(SystemExit, match="another fixture"):
                broker.main()
            assert served == [(native, "codex-cli 0.180.0")] * 2
            with pytest.raises(RuntimeError, match="runnable code-mode host"):
                broker.check_codex_distribution(entry, tmp_path, tmp_path, immutable_to_caller=True)
        else:
            with pytest.raises(SystemExit, match="lacks required" if package == "missing-listener" else "runnable code-mode host"):
                broker.main()
            assert served == []
    finally:
        os.umask(previous)


def test_definite_lifecycle_failure_preserves_first_continuation(tmp_path, settings, frame):
    from auto_coder.opensandbox_native_session import Evidence
    from auto_coder.opensandbox_session_binding import SessionPublication

    async def run():
        durable = replace(settings, retain_codex_session=True)
        ledger = LeaseJournal(tmp_path / "repair.sqlite", "fixture", settings.resources)
        initial = FixtureRequest.parse(frame, settings)
        first = _created(ledger, initial, settings.resources, "original")
        ledger.complete_session(initial, first, Evidence("original", "thread-1", "turn-1"))
        ledger.retain_execd_token(first, "fixture-capability")
        ledger.authorize_retention(first, "ack")
        ledger.retire_paused(first, settings.resources, expected="retain-authorized")
        publication = SessionPublication(settings.repository, settings.issue, initial.job_id, initial.incarnation, SHA, 72, initial.branch, "f" * 40)
        ledger.bind_session(publication)

        class Lifecycle:
            calls = 0

            async def require_auth(self):
                self.calls += 1
                raise BrokerError("definite lifecycle rejection")

        lifecycle = Lifecycle()
        broker = Broker(durable, None, lifecycle, ledger)
        pending = ledger.claim(replace(initial, job_id="9" * 64), 120)
        with pytest.raises(BrokerError, match="cleanup is pending"):
            await broker._run(replace(initial, job_id="8" * 64, incarnation=str(uuid4()), repair=RepairSource(publication, publication.head)), BytesIO(), BytesIO())
        assert lifecycle.calls == 0
        assert ledger.retire_unsent(pending, settings.resources)
        for job_id in ("d" * 64, "e" * 64):
            repair = replace(initial, job_id=job_id, incarnation=str(uuid4()), repair=RepairSource(publication, publication.head))
            assert (await broker._run(repair, BytesIO(), BytesIO()))["status"] == "failed"
            assert ledger.active() is None
        assert lifecycle.calls == 2
        # A distinct, admitted execution can enter exactly once. An uncertain
        # resume transport failure after this checkpoint cannot reopen it.
        from auto_coder.opensandbox_native_session import PersistentTurn

        prior = ledger.available_session(publication)
        lease, _ = ledger.attach_repair(ledger.claim(replace(initial, job_id="7" * 64, incarnation=str(uuid4()), repair=RepairSource(publication, publication.head)), 120), publication, prior, settings.resources)
        ledger.begin_resume(lease, settings.resources)
        ledger.confirm_reactivation(lease)

        class FailingResume(PersistentTurn):
            async def attach_executor(self, cwd, endpoint, bearer):
                return [{"environmentId": "fixture", "cwd": cwd}]

            async def call(self, method, params):
                assert method == "thread/resume" and params["threadId"] == "thread-1"
                with pytest.raises(BrokerError, match="consumed"):
                    ledger.available_session(publication)
                raise OSError("resume send outcome unknown")

        turn = FailingResume(None, None, tmp_path, lambda _: None, Evidence("original"), prior, before_resume=lambda: ledger.consume_session(publication, lease))
        with pytest.raises(OSError, match="outcome unknown"):
            await turn.implement("fixture-model", "/fixture", "endpoint", "bearer", "repair")
        ledger.retire_paused(lease, settings.resources, expected="pending")
        with pytest.raises(BrokerError, match="consumed"):
            await broker._run(replace(initial, job_id="6" * 64, incarnation=str(uuid4()), repair=RepairSource(publication, publication.head)), BytesIO(), BytesIO())
        assert lifecycle.calls == 2

    asyncio.run(run())


def _created(journal, request, profile, sandbox, *, durable=True):
    lease = journal.claim(request, 120)
    journal.prepare_create(lease, profile)
    journal.begin_create(lease, request, profile, durable=durable)
    return journal.bind(lease, sandbox)


@pytest.mark.parametrize("case", ["accepted", "missing-capability", "capacity", "uncertain-resume", "pre-native-retry", "pre-native-restart", "pre-native-merge", "spent", "pause-failed"])
def test_retained_session_reattaches_without_allocating(tmp_path, settings, frame, monkeypatch, case):
    from auto_coder.opensandbox_native_session import Evidence
    from auto_coder.opensandbox_session_binding import SessionPublication

    async def run():
        durable = replace(settings, retain_codex_session=True)
        ledger = LeaseJournal(tmp_path / "repair.sqlite", "fixture", settings.resources)
        initial = FixtureRequest.parse(frame, settings)
        first = _created(ledger, initial, settings.resources, "original")
        if case != "missing-capability":
            ledger.retain_execd_token(first, "private-fixture-token")
        ledger.complete_session(initial, first, Evidence("original", "thread-1", "turn-1"))
        ledger.authorize_retention(first, "ack")
        ledger.retire_paused(first, settings.resources, expected="retain-authorized")
        if case == "capacity":
            other = ResourceProfile.load(4, 6, settings.resources.pool)
            competing = LeaseJournal(tmp_path / "other.sqlite", "other", other)
            competing.prepare_create(competing.claim(initial, 120), other)
        publication = SessionPublication(settings.repository, settings.issue, initial.job_id, initial.incarnation, SHA, 72, initial.branch, "f" * 40)
        ledger.bind_session(publication)
        resume_calls = []
        pause_calls = []

        class Lifecycle:
            async def require_auth(self):
                pass

            async def resume(self, identifier, image, label):
                resume_calls.append((identifier, image, label))
                if case == "uncertain-resume":
                    raise TimeoutError

            async def endpoint(self, identifier, port):
                assert identifier == "original"
                return "127.0.0.1:43111/proxy/44772" if port == 44772 else "127.0.0.1:43112"

            async def pause(self, identifier, image, label):
                assert (identifier, image, label) == ("original", settings.image, first.label)
                pause_calls.append(identifier)
                if case == "pause-failed" or (case == "pre-native-restart" and len(pause_calls) == 1):
                    raise BrokerError("Pause unconfirmed")

        async def authenticated(execd):
            if case in {"pre-native-retry", "pre-native-restart", "pre-native-merge", "pause-failed"} and len(resume_calls) == 1:
                raise BrokerError("Executor authentication refused")

        async def implement(_execd, port, request, lease, spool, pack, progress):
            assert (lease.sandbox_id, lease.lifecycle_label, port) == ("original", first.label, 43112)
            assert progress.prior == Evidence("original", "thread-1", "turn-1")
            assert request.repair.head == "f" * 40
            ledger.consume_session(request.repair.publication, lease)
            if case == "spent":
                raise TimeoutError
            progress.native = Evidence("original", "thread-1", "turn-2")

        async def acknowledge(result):
            assert result["source_commit"] == "f" * 40
            return "repair-ack"

        broker = Broker(durable, None, Lifecycle(), ledger)
        monkeypatch.setattr(Execd, "require_auth", authenticated)
        monkeypatch.setattr(broker, "_implement", implement)
        result = await broker._run(replace(initial, job_id="d" * 64, incarnation="22222222-2222-4222-8222-222222222222", repair=RepairSource(publication, publication.head)), BytesIO(), BytesIO(), acknowledge)
        if case == "pre-native-restart":
            reopened = LeaseJournal(ledger.path, "fixture", settings.resources)
            pending = reopened.active()
            assert pending is not None
            broker.journal = reopened
            await broker._try_cleanup(pending)
            assert reopened.active() is None
            with pytest.raises(BrokerError, match="no longer owns"):
                reopened.retire_paused(pending, settings.resources, expected="pending")
        if case in {"pre-native-retry", "pre-native-restart", "pre-native-merge"}:
            assert result["status"] == "failed" and ledger.active() is None
            reopened = LeaseJournal(ledger.path, "fixture", settings.resources)
            if case == "pre-native-merge":
                reopened.authorize_merge_cleanup(dict(repository=settings.repository, pr=72, publication_attempt=initial.job_id, head=publication.head, merge="e" * 40))
                assert reopened.merge_cleanup() == ("original", first.label, "pending")
                return
            broker.journal = reopened
            with pytest.raises(BrokerError, match="cleanup is pending"):
                await broker._run(replace(initial, job_id="d" * 64, incarnation="22222222-2222-4222-8222-222222222222", repair=RepairSource(publication, publication.head)), BytesIO(), BytesIO(), acknowledge)
            result = await broker._run(replace(initial, job_id="e" * 64, incarnation="33333333-3333-4333-8333-333333333333", repair=RepairSource(publication, publication.head)), BytesIO(), BytesIO(), acknowledge)
            assert result["status"] == "completed"
            assert resume_calls == [("original", settings.image, first.label)] * 2
        elif case == "spent":
            assert result["status"] == "failed"
            with pytest.raises(BrokerError, match="consumed"):
                ledger.available_session(publication)
        elif case == "pause-failed":
            assert result["status"] == "failed" and ledger.active() is not None
        elif case == "capacity":
            assert not resume_calls and not pause_calls and result["status"] == "failed"
            assert ledger.active() is None and ledger.available_session(publication) == Evidence("original", "thread-1", "turn-1")
            with sqlite3.connect(ledger.path) as db:
                assert db.execute("SELECT disposition FROM leases WHERE label=?", (first.label,)).fetchone() == ("accepted-retained",)
            with sqlite3.connect(settings.resources.pool) as db:
                assert db.execute("SELECT active FROM bookings WHERE label=?", (first.label,)).fetchone() == (0,)
        elif case == "missing-capability":
            assert not resume_calls and ledger.active() is None and result["status"] == "failed"
        elif case == "uncertain-resume":
            active = ledger.active()
            assert resume_calls == [("original", settings.image, first.label)]
            assert active and ledger.active_disposition(active) == "resume-pending" and result["status"] == "failed"
        else:
            assert result["status"] == "completed" and result["cleanup_confirmed"] is True
            assert ledger.active() is None and resume_calls == [("original", settings.image, first.label)]
            with pytest.raises(BrokerError, match="consumed"):
                ledger.available_session(publication)

    asyncio.run(run())


@pytest.mark.parametrize("foreign", [False, True])
def test_resume_verifies_same_lifecycle_identity(foreign):
    async def run():
        calls = []

        def wire(request):
            calls.append((request.method, request.url.path))
            if request.method == "POST":
                return httpx.Response(202)
            resumed = len(calls) == 3
            return httpx.Response(
                200,
                json={
                    "id": "other" if resumed and foreign else "original",
                    "image": {"uri": IMAGE},
                    "metadata": {"autocoder-lease": "initial"},
                    "status": {"state": "Running" if resumed else "Paused"},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            api = SandboxAPI(client, ORIGIN, "key", 40000, 60000)
            if foreign:
                with pytest.raises(BrokerError, match="contradicts"):
                    await api.resume("original", IMAGE, "initial")
            else:
                await api.resume("original", IMAGE, "initial")
        assert [method for method, _ in calls] == ["GET", "POST", "GET"]
        assert calls[1][1].endswith("/original/resume")

    asyncio.run(run())


@pytest.mark.parametrize("case", ["deleted", "unknown", "running", "wrong-image", "auth-outage", "read-outage", "release-outage"])
def test_merge_cleanup_is_exact_durable_and_never_replays_delete(tmp_path, settings, frame, case):
    from auto_coder.opensandbox_native_session import Evidence
    from auto_coder.opensandbox_session_binding import SessionPublication

    async def run():
        journal = LeaseJournal(tmp_path / "cleanup.sqlite", "fixture", settings.resources)
        initial = FixtureRequest.parse(frame, settings)
        lease = _created(journal, initial, settings.resources, "original")
        journal.retain_execd_token(lease, "capability")
        journal.complete_session(initial, lease, Evidence("original", "thread-1", "turn-1"))
        journal.authorize_retention(lease, "ack")
        journal.retire_paused(lease, settings.resources, expected="retain-authorized")
        publication = SessionPublication(settings.repository, settings.issue, initial.job_id, initial.incarnation, SHA, 72, initial.branch, "f" * 40)
        journal.bind_session(publication)
        proof = dict(repository=settings.repository, pr=72, publication_attempt=initial.job_id, head=publication.head, merge="e" * 40)
        archive = tmp_path / f"{lease.label}.jsonl"
        archive.write_text("redacted evidence")
        with pytest.raises(BrokerError, match="accepted lease"):
            journal.authorize_merge_cleanup({**proof, "head": SHA})
        journal.authorize_merge_cleanup(proof)
        calls = []

        class Lifecycle:
            absent = False
            preflight_fault = case in {"auth-outage", "read-outage"}

            async def require_auth(self):
                if case == "auth-outage" and self.preflight_fault:
                    raise BrokerError("Lifecycle authentication unavailable")

            async def lease_state(self, identifier, image, label, *, allow_absent):
                assert (identifier, image, label, allow_absent) == (lease.sandbox_id, settings.image, lease.label, True)
                if case == "read-outage" and self.preflight_fault:
                    raise TimeoutError
                if self.absent:
                    return None
                if case == "wrong-image":
                    raise BrokerError("image changed")
                return "Running" if case == "running" else "Paused"

            async def remove(self, identifier):
                calls.append(identifier)
                if case == "unknown":
                    raise TimeoutError
                self.absent = True

        lifecycle = Lifecycle()
        reopened = LeaseJournal(journal.path, "fixture", settings.resources)
        broker = Broker(settings, None, lifecycle, reopened)
        if case == "release-outage":
            with sqlite3.connect(settings.resources.pool) as db:
                db.execute("CREATE TRIGGER fail_release AFTER DELETE ON bookings BEGIN SELECT RAISE(ABORT,'fixture'); END")
        await broker._reconcile_merge_cleanup()
        if case == "release-outage":
            assert calls == ["original"] and lifecycle.absent
            assert reopened.merge_cleanup() == ("original", lease.label, "quarantined")
            with sqlite3.connect(settings.resources.pool) as db:
                assert db.execute("SELECT * FROM bookings").fetchall() == [(lease.label, 2, 6, 0)]
                db.execute("DROP TRIGGER fail_release")
        if lifecycle.preflight_fault:
            assert reopened.merge_cleanup() == ("original", lease.label, "pending") and not calls
            lifecycle.preflight_fault = False
        reopened = LeaseJournal(journal.path, "fixture", settings.resources)
        broker = Broker(settings, None, lifecycle, reopened)
        reopened.authorize_merge_cleanup(proof)
        await broker._reconcile_merge_cleanup()
        assert calls == (["original"] if case in {"deleted", "unknown", "auth-outage", "read-outage", "release-outage"} else [])
        if case in {"unknown", "running", "wrong-image"}:
            assert reopened.merge_cleanup() == ("original", lease.label, "quarantined" if case == "unknown" else "pending")
            lifecycle.absent = True
            await broker._reconcile_merge_cleanup()
        assert reopened.merge_cleanup() is None
        assert archive.read_text() == "redacted evidence"
        with sqlite3.connect(settings.resources.pool) as db:
            assert db.execute("SELECT * FROM bookings").fetchall() == []
        with sqlite3.connect(journal.path) as db:
            assert db.execute("SELECT thread,turn FROM codex_session").fetchone() == ("thread-1", "turn-1")
            assert db.execute("SELECT execd_token FROM leases").fetchone() == ("",)
        with pytest.raises(BrokerError, match="conflicts"):
            reopened.authorize_merge_cleanup({**proof, "merge": "d" * 40})

    asyncio.run(run())


def test_closed_bridge_admission_and_pause_intent_survive_restart(tmp_path, settings):
    from auto_coder.opensandbox_broker import Lease
    from auto_coder.opensandbox_broker_transport import BrokerError

    path = tmp_path / "bridge.sqlite"
    lease = Lease("initial", 0, "assigned-sandbox")
    journal = LeaseJournal(path, "closed-bridge", settings.resources)
    with pytest.raises(BrokerError, match="admission changed"):
        journal.bind_closed_bridge(lease, "receipt", fresh=False)
    journal.bind_closed_bridge(lease, "receipt", fresh=True)
    journal.reserve_closed_bridge_pause(lease)

    reopened = LeaseJournal(path, "closed-bridge", settings.resources)
    reopened.bind_closed_bridge(Lease("repair", 0, lease.sandbox_id, lease.label), "receipt", fresh=False)
    with pytest.raises(BrokerError, match="admission changed"):
        reopened.bind_closed_bridge(lease, "changed", fresh=False)
    with pytest.raises(BrokerError, match="admission changed"):
        reopened.bind_closed_bridge(Lease("foreign", 0, "another"), "receipt", fresh=True)
    with pytest.raises(BrokerError, match="already requested"):
        reopened.reserve_closed_bridge_pause(lease)


@pytest.mark.parametrize("changed", ["", "creation", "label", "state"])
def test_closed_bridge_requires_matching_native_readback(changed):
    from auto_coder.opensandbox_closed_bridge import verify_attachment

    receipt = {"sandbox": "sandbox", "label": "label", "image": IMAGE, "created_at": "created", "ip": "10.4.0.3"}

    async def run():
        def lifecycle(request):
            assert request.method == "GET" and request.url.path.endswith("/sandbox")
            return httpx.Response(
                200,
                json={
                    "id": "sandbox",
                    "createdAt": "changed" if changed == "creation" else "created",
                    "metadata": {"autocoder-lease": "foreign" if changed == "label" else "label"},
                    "image": {"uri": IMAGE},
                    "status": {"state": "Paused" if changed == "state" else "Running"},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(lifecycle)) as client:
            api = SandboxAPI(client, ORIGIN, "fixture-key", 40000, 60000)
            if changed:
                with pytest.raises(BrokerError, match="contradicts"):
                    await verify_attachment(api, receipt, "sandbox", "label", IMAGE, "Running")
            else:
                assert await verify_attachment(api, receipt, "sandbox", "label", IMAGE, "Running") == "10.4.0.3"

    asyncio.run(run())


def test_closed_bridge_unknown_pause_is_not_resent(tmp_path, settings, frame):
    from auto_coder.opensandbox_broker import Lease

    class Lifecycle:
        state = "Running"
        sends = 0

        async def lease_state(self, identifier, image, label):
            return self.state

        async def pause(self, identifier, image, label):
            self.sends += 1
            raise BrokerError("unknown response")

    lifecycle = Lifecycle()
    journal = LeaseJournal(tmp_path / "bridge.sqlite", "closed-bridge", settings.resources)
    broker = Broker(replace(settings, closed_bridge_receipts=tmp_path), None, lifecycle, journal)
    lease = _created(journal, FixtureRequest.parse(frame, settings), settings.resources, "sandbox")

    async def execute():
        with pytest.raises(BrokerError, match="unknown response"):
            await broker._cleanup(lease)
        with pytest.raises(BrokerError, match="already requested"):
            await broker._cleanup(lease)
        lifecycle.state = "Paused"
        assert await broker._cleanup(lease) is False
        assert lifecycle.sends == 1

    asyncio.run(execute())


@pytest.mark.parametrize("changed", [False, True])
def test_closed_bridge_ordinary_runner_gates_both_data_plane_routes(tmp_path, monkeypatch, settings, frame, changed):
    from auto_coder import opensandbox_broker as native

    real_client = httpx.AsyncClient
    settings = replace(settings, retain_codex_session=True, closed_bridge_receipts=tmp_path, closed_bridge_network="a" * 64, closed_bridge_subnet="10.4.0.0/24")
    frame["durable_session"] = True
    calls = []
    label = ""
    state = "Running"

    def answer(request):
        nonlocal label, state
        if request.url.host == "10.4.0.3":
            if request.url.port == native.EXECD_PORT:
                calls.append("execd")
                return httpx.Response(404 if "X-EXECD-ACCESS-TOKEN" in request.headers else 401)
            assert request.url.port == native.EXEC_SERVER_PORT and "X-EXECD-ACCESS-TOKEN" not in request.headers
            calls.append("executor")
            return httpx.Response(401)
        if "OPEN-SANDBOX-API-KEY" not in request.headers:
            return httpx.Response(401)
        if request.method == "POST" and request.url.path.endswith("/pause"):
            state = "Paused"
            calls.append("pause")
        elif request.method == "POST":
            label = json.loads(request.content)["metadata"]["autocoder-lease"]
            calls.append("create")
            return httpx.Response(202, json={"id": "sandbox"})
        return httpx.Response(200, json={"id": "sandbox", "createdAt": "created", "metadata": {"autocoder-lease": label}, "image": {"uri": IMAGE}, "status": {"state": state}})

    def read_receipt(*args):
        assert (tmp_path / "closed-bridge-request.jsonl").is_file()
        return {"sandbox": "sandbox", "label": label, "image": IMAGE, "created_at": "foreign" if changed else "created", "ip": "10.4.0.3"}, "receipt"

    def data_client(**kwargs):
        return real_client(transport=httpx.MockTransport(answer), **kwargs)

    async def implement(execd, port, request, lease, spool, pack, progress, *, executor_host, authorize_executor):
        assert executor_host == await authorize_executor()
        await native.require_executor_auth(client, port, host=executor_host)
        with pytest.raises(BrokerError, match="escaped"):
            await execd.client.get(f"http://10.4.0.3:{port}/")
        raise BrokerError("fixture stops before model")

    monkeypatch.setattr(native, "load_attachment", read_receipt)
    monkeypatch.setattr(native.httpx, "AsyncClient", data_client)

    async def execute():
        nonlocal client
        async with real_client(transport=httpx.MockTransport(answer)) as client:
            journal = LeaseJournal(tmp_path / "bridge.sqlite", "fixture", settings.resources)
            broker = Broker(settings, client, SandboxAPI(client, ORIGIN, "fixture-control", 43220, 43320), journal)
            monkeypatch.setattr(broker, "_implement", implement)
            result = await broker._run(FixtureRequest.parse(frame, settings), BytesIO(), BytesIO(b"fixture"))
            assert result["status"] == "failed"
            assert calls == (["create", "pause"] if changed else ["create", "execd", "execd", "executor", "pause"])

    client = None
    asyncio.run(execute())


def test_closed_bridge_initial_and_repair_pause_have_separate_intents(tmp_path, settings, frame):
    from auto_coder.opensandbox_native_session import Evidence
    from auto_coder.opensandbox_session_binding import SessionPublication

    class Lifecycle:
        state = "Running"
        sends = []

        async def lease_state(self, identifier, image, label):
            assert identifier == "sandbox" and label == initial.label
            return self.state

        async def pause(self, identifier, image, label):
            self.sends.append((identifier, label))
            self.state = "Paused"

    lifecycle = Lifecycle()
    journal = LeaseJournal(tmp_path / "bridge.sqlite", "fixture", settings.resources)
    request = FixtureRequest.parse(frame, settings)
    initial = _created(journal, request, settings.resources, "sandbox")
    journal.retain_execd_token(initial, "fixture-token")
    journal.complete_session(request, initial, Evidence("sandbox", "thread", "first"))
    publication = SessionPublication(settings.repository, settings.issue, request.job_id, request.incarnation, SHA, 72, request.branch, "f" * 40)
    broker = Broker(replace(settings, retain_codex_session=True, closed_bridge_receipts=tmp_path), None, lifecycle, journal)

    async def execute():
        journal.authorize_retention(initial, "initial-ack")
        assert await broker._cleanup(initial, success=True)
        journal.bind_session(publication)
        waiting = journal.claim(replace(request, job_id="d" * 64, incarnation=str(uuid4()), repair=RepairSource(publication, publication.head)), 120)
        with pytest.raises(BrokerError, match="already bound"):
            journal.bind(waiting, "sandbox")
        repair, token = journal.attach_repair(waiting, publication, journal.available_session(publication), settings.resources)
        journal.begin_resume(repair, settings.resources)
        assert (repair.sandbox_id, repair.lifecycle_label, token) == ("sandbox", initial.label, "fixture-token")
        lifecycle.state = "Running"
        journal.confirm_reactivation(repair)
        journal.consume_session(publication, repair)
        journal.complete_repair(publication, Evidence("sandbox", "thread", "second"), repair)
        journal.authorize_retention(repair, "repair-ack")
        assert await broker._cleanup(repair, success=True)
        assert lifecycle.sends == [("sandbox", initial.label), ("sandbox", initial.label)]

    asyncio.run(execute())


def test_closed_bridge_relay_reauthorizes_before_each_dial(monkeypatch):
    from types import SimpleNamespace

    from auto_coder.opensandbox_broker_transport import executor_relay

    dialed = []
    callbacks = []
    addresses = iter(("10.4.0.3", "10.4.0.4"))

    async def authorize():
        return next(addresses)

    async def start_server(callback, host, port, **kwargs):
        assert (host, port) == ("127.0.0.1", 0)
        callbacks.append(callback)
        return SimpleNamespace(sockets=[SimpleNamespace(getsockname=lambda: ("127.0.0.1", 49001))], close=lambda: None, wait_closed=lambda: asyncio.sleep(0))

    async def dial(host, port):
        dialed.append((host, port))
        raise OSError("offline connection fixture")

    async def execute():
        async with executor_relay(8080, host="10.4.0.3", authorize=authorize):
            for _ in range(2):
                closed = asyncio.Event()
                callbacks[0](None, SimpleNamespace(transport=SimpleNamespace(abort=closed.set)))
                await asyncio.wait_for(closed.wait(), 1)
        assert dialed == [("10.4.0.3", 8080)]

    monkeypatch.setattr(asyncio, "start_server", start_server)
    monkeypatch.setattr(asyncio, "open_connection", dial)
    asyncio.run(execute())


@pytest.mark.parametrize("case", ["fresh", "initial-only", "replay", "foreign", "missing-running"])
def test_closed_bridge_repair_requires_fresh_operator_attachment(tmp_path, settings, frame, monkeypatch, case):
    from auto_coder import opensandbox_broker as native
    from auto_coder import opensandbox_closed_bridge as transport
    from auto_coder.opensandbox_native_session import Evidence
    from auto_coder.opensandbox_session_binding import SessionPublication

    ledger = LeaseJournal(tmp_path / "repair.sqlite", "fixture", settings.resources)
    initial = FixtureRequest.parse(frame, settings)
    first = _created(ledger, initial, settings.resources, "original")
    ledger.retain_execd_token(first, "fixture-token")
    ledger.complete_session(initial, first, Evidence("original", "thread", "first"))
    ledger.authorize_retention(first, "ack")
    ledger.retire_paused(first, settings.resources, expected="retain-authorized")
    publication = SessionPublication(settings.repository, settings.issue, initial.job_id, initial.incarnation, SHA, 72, initial.branch, "f" * 40)
    ledger.bind_session(publication)
    original = {
        "sandbox": "original",
        "label": first.label,
        "image": IMAGE,
        "created_at": "created",
        "container": "b" * 64,
        "network": "a" * 64,
        "ip": "10.4.0.3",
        "isolated": True,
    }
    ledger.bind_closed_bridge(first, "original-digest", fresh=True)
    settings = replace(settings, retain_codex_session=True, closed_bridge_receipts=tmp_path, closed_bridge_network="a" * 64, closed_bridge_subnet="10.4.0.0/24", job_seconds=1)
    events = []

    class Lifecycle:
        state = "Paused"

        async def require_auth(self):
            pass

        async def _json(self, method, url, status):
            assert (method, url, status) == ("GET", "/original", 200)
            if case == "missing-running" and self.state == "Running":
                raise BrokerError("Authenticated readback unavailable")
            return {"id": "original", "createdAt": "created", "metadata": {"autocoder-lease": first.label}, "image": {"uri": IMAGE}, "status": {"state": self.state}}

        async def resume(self, identifier, image, label):
            assert (identifier, image, label) == ("original", IMAGE, first.label)
            self.state = "Running"
            events.append("resume")

        async def lease_state(self, identifier, image, label):
            assert (identifier, image, label) == ("original", IMAGE, first.label)
            return self.state

        async def pause(self, identifier, image, label):
            assert (identifier, image, label) == ("original", IMAGE, first.label)
            self.state = "Paused"
            events.append("pause")

    def read_receipt(directory, name):
        if name == "attachment.json":
            return original.copy(), "original-digest"
        assert events[0] == "resume"
        request = json.loads((tmp_path / "closed-bridge-repair-request.jsonl").read_text())
        assert name == f"repair-{request['repair_generation']}.json"
        if case == "initial-only":
            raise FileNotFoundError
        record = {**request, "loopback_checks_passed": True}
        if case == "replay":
            record["repair_generation"] = "0" * 32
        elif case == "foreign":
            record["container"] = "c" * 64
        return record, "repair-digest"

    async def authenticated(execd):
        events.append("execd")

    async def implement(_execd, port, request, lease, spool, pack, progress, *, executor_host, authorize_executor):
        assert (executor_host, port) == ("10.4.0.3", native.EXEC_SERVER_PORT)
        assert await authorize_executor() == executor_host
        assert lease.sandbox_id == first.sandbox_id and lease.lifecycle_label == first.label
        events.append("repair")
        ledger.consume_session(publication, lease)
        progress.native = Evidence("original", "thread", "second")

    async def handoff(result):
        events.append("handoff")
        return "repair-ack"

    monkeypatch.setattr(transport, "_read_receipt", read_receipt)
    monkeypatch.setattr(Execd, "require_auth", authenticated)
    broker = Broker(settings, None, Lifecycle(), ledger)
    monkeypatch.setattr(broker, "_implement", implement)
    result = asyncio.run(broker._run(replace(initial, job_id="d" * 64, incarnation="22222222-2222-4222-8222-222222222222", repair=RepairSource(publication, publication.head)), BytesIO(), BytesIO(), handoff))
    if case == "fresh":
        assert result["status"] == "completed"
        assert events == ["resume", "execd", "repair", "handoff", "pause"]
    else:
        assert result["status"] == "failed"
        assert events == ["resume", "pause"]
        assert ledger.available_session(publication).turn == "first"


@pytest.mark.parametrize("selected,fault", [("fixture", ""), ("local", ""), ("fixture", "missing"), ("fixture", "reordered"), ("fixture", "unknown"), ("fixture", "reused"), ("fixture", "post")])
def test_native_resume_requires_explicit_remote_host_before_turn(tmp_path, selected, fault):
    from auto_coder.opensandbox_native_session import Evidence, PersistentTurn

    rollout = tmp_path / "rollout.jsonl"
    rollout.touch()
    cwd = "/tmp/ac-job/checkout"
    calls = []
    completed = Evidence("retained-sibling")

    class NativeFixture(PersistentTurn):
        async def call(self, method, params):
            calls.append((method, params))
            if method == "environment/info":
                return {"cwd": "file://" + cwd}
            if method == "turn/start":
                assert params["environments"] == [{"environmentId": "fixture", "cwd": cwd}]
                new = "initial" if fault == "reused" else "new-turn"
                self.finished[new] = True
                return {"turn": {"id": new}}
            if method in {"thread/resume", "thread/read"}:
                turns = [{"id": name, "status": "completed", "error": None} for name in ("initial", "prior-turn")]
                if fault == "missing":
                    turns.pop(0)
                if fault == "reordered":
                    turns.reverse()
                if fault == "unknown":
                    turns[1]["status"] = "inProgress"
                if self.finished:
                    turns.append({"id": "different" if fault == "post" else "new-turn", "status": "completed", "error": None})
                return {
                    "cwd": cwd,
                    "model": "model",
                    "approvalPolicy": "never",
                    "sandbox": {"type": "dangerFullAccess"},
                    "thread": {"id": "thread", "ephemeral": False, "status": {"type": "idle"}, "path": str(rollout), "turns": turns, "environments": [{"environmentId": selected, "cwd": cwd}]},
                }
            return {}

        async def send(self, message):
            pass

    async def execute():
        turn = NativeFixture(None, None, tmp_path, lambda _: None, completed, Evidence("retained-sibling", "thread", "prior-turn", ("initial",)))
        if fault:
            with pytest.raises(BrokerError, match="reused" if fault == "reused" else "completed turn history"):
                await turn.implement("model", cwd, "ws://127.0.0.1:45000", "fixture-token", "prompt")
            assert completed == Evidence("retained-sibling")
            assert ("turn/start" in dict(calls)) == (fault in ("post", "reused"))
            assert "thread/start" not in dict(calls)
            assert dict(calls)["thread/resume"]["threadId"] == "thread"
            return
        if selected == "fixture":
            await turn.implement("model", cwd, "ws://127.0.0.1:45000", "fixture-token", "prompt")
            assert (completed.thread, completed.turn) == ("thread", "new-turn")
        else:
            with pytest.raises(BrokerError, match="did not bind"):
                await turn.implement("model", cwd, "ws://127.0.0.1:45000", "fixture-token", "prompt")
            assert "turn/start" not in dict(calls)
        assert dict(calls)["thread/settings/update"]["environments"] == [{"environmentId": "fixture", "cwd": cwd}]

    asyncio.run(execute())


@pytest.fixture
def broker_argv(settings):
    return [
        "opensandbox-broker",
        "--socket",
        str(settings.socket_path),
        "--socket-gid",
        str(os.getgid()),
        "--worker-uid",
        str(os.geteuid() + 1),
        "--state-dir",
        str(settings.state),
        "--opensandbox-origin",
        settings.api,
        "--api-key-file",
        str(settings.key_file),
        "--image",
        settings.image,
        "--repository",
        settings.repository,
        "--issue",
        str(settings.issue),
        "--revision",
        settings.revision,
        "--codex",
        str(settings.codex),
        "--codex-home",
        str(settings.codex_home),
        "--model",
        settings.model,
        "--test-case",
        settings.test_case,
        "--retain-failed-sandboxes",
        "--resource-pool",
        str(settings.resources.pool),
        "--sandbox-cpu",
        "2",
        "--sandbox-memory-gib",
        "6",
    ]


@pytest.mark.parametrize(
    "flag,value",
    [
        ("--sandbox-memory-gib", None),
        ("--sandbox-memory-gib", "duplicate"),
        ("--sandbox-memory-gib", "0"),
        ("--sandbox-memory-gib", "13"),
        ("--sandbox-memory-gib", "6Gi"),
        ("--sandbox-cpu", "-1"),
        ("--sandbox-cpu", "5"),
        ("--resource-pool", "relative.sqlite"),
        ("--resource-pool", "missing"),
        ("--resource-pool", "unsafe"),
        ("--resource-pool", "corrupt"),
    ],
)
def test_resource_profile_must_be_explicit_valid_and_available(settings, broker_argv, monkeypatch, flag, value):
    from auto_coder import opensandbox_broker as broker

    index = broker_argv.index(flag)
    if value is None:
        del broker_argv[index : index + 2]
    elif value == "duplicate":
        broker_argv.extend([flag, "2"])
    elif value == "unsafe":
        settings.resources.pool.chmod(0o666)
    elif value == "corrupt":
        settings.resources.pool.write_bytes(b"invalid")
    else:
        broker_argv[index + 1] = str(settings.state / "missing") if value == "missing" else value
    monkeypatch.setattr("sys.argv", broker_argv)
    with pytest.raises(SystemExit) as refused:
        broker._settings()
    assert refused.value.code == 2
    assert not (settings.state / "missing").exists()


@pytest.mark.parametrize("fault", ["cpu", "physical", "unavailable", "changed", "missing"])
def test_resource_preflight_denial_does_not_create_or_spend_native_session(settings, frame, monkeypatch, fault):
    settings = replace(settings, retain_codex_session=True)
    if fault == "missing":
        settings.resources.pool.unlink()
    elif fault == "changed":
        with sqlite3.connect(settings.resources.pool) as db:
            db.execute("UPDATE budget SET memory_gib=16")
    elif fault == "unavailable":

        def unavailable():
            raise ResourceError("Host resource measurements unavailable")

        monkeypatch.setattr("auto_coder.opensandbox_resources._host_capacity", unavailable)
    else:
        monkeypatch.setattr("auto_coder.opensandbox_resources._host_capacity", lambda: (3, 32, 24) if fault == "cpu" else (4, 15, 15))

    def answer(request):
        assert request.method == "GET" and "OPEN-SANDBOX-API-KEY" not in request.headers
        return httpx.Response(401)

    journal = LeaseJournal(settings.state / "leases.sqlite", "fixture", settings.resources)

    async def execute():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            broker = Broker(settings, client, SandboxAPI(client, ORIGIN, "fixture", 40000, 60000), journal)
            return await broker._run(FixtureRequest.parse({**frame, "durable_session": True}, settings), BytesIO(), BytesIO())

    assert asyncio.run(execute())["status"] == "failed"
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT * FROM codex_session").fetchall() == []
        assert db.execute("SELECT active,disposition FROM leases").fetchall() == [(0, "no-sandbox")]
    terminal = json.loads(next(settings.state.glob("*.jsonl")).read_text().splitlines()[-1])
    assert terminal["outcome"] == "resource_unavailable" and terminal["stage"] == "lifecycle"
    if fault == "missing":
        assert not settings.resources.pool.exists()


@pytest.mark.parametrize("clean_merge", [False, True])
def test_repaired_merge_requires_durable_publication_over_broker_socket(tmp_path, settings, frame, clean_merge):
    from tempfile import TemporaryDirectory

    from auto_coder.opensandbox_issue import OpenSandboxIssueError, _Broker
    from auto_coder.opensandbox_native_session import Evidence
    from auto_coder.opensandbox_session_binding import RepairPublication, SessionPublication

    settings = replace(settings, worker_uid=os.getuid(), retain_codex_session=True)
    initial = FixtureRequest.parse({**frame, "durable_session": True}, settings)
    journal = LeaseJournal(tmp_path / "publication.sqlite", "fixture", settings.resources)
    original = _created(journal, initial, settings.resources, "original")
    journal.retain_execd_token(original, "fixture-token")
    journal.complete_session(initial, original, Evidence("original", "thread", "first"))
    journal.authorize_retention(original, "initial-ack")
    journal.retire_paused(original, settings.resources, expected="retain-authorized")
    publication = SessionPublication(settings.repository, settings.issue, initial.job_id, initial.incarnation, SHA, 72, initial.branch, "f" * 40)
    request = replace(initial, job_id="d" * 64, incarnation=str(uuid4()), repair=RepairSource(publication, publication.head))
    receipt = RepairPublication(settings.repository, publication.pr, initial.branch, request.job_id, request.incarnation, publication.head, "e" * 40)
    proof = dict(repository=settings.repository, pr=publication.pr, publication_attempt=initial.job_id, head=receipt.resulting_head, merge="a" * 40)

    async def execute(path):
        client = _Broker(path, os.getuid(), IMAGE)
        broker = Broker(settings, None, None, journal)
        async with await asyncio.start_unix_server(broker.connection, path):
            await asyncio.to_thread(client.bind_session, publication)
            if not clean_merge:
                repair, _ = journal.attach_repair(journal.claim(request, 120), publication, journal.available_session(publication), settings.resources)
                journal.begin_resume(repair, settings.resources)
                journal.confirm_reactivation(repair)
                journal.consume_session(publication, repair)
                journal.complete_repair(publication, Evidence("original", "thread", "second"), repair)
                journal.authorize_retention(repair, "repair-ack")
                journal.retire_paused(repair, settings.resources, expected="retain-authorized")
            with pytest.raises(OpenSandboxIssueError, match="disconnected"):
                await asyncio.to_thread(client.authorize_merge_cleanup, proof)
            assert journal.merge_cleanup() is None
            if clean_merge:
                await asyncio.to_thread(client.record_clean_merge_publication, receipt)
                await asyncio.to_thread(client.record_clean_merge_publication, receipt)
                with pytest.raises(OpenSandboxIssueError, match="disconnected"):
                    await asyncio.to_thread(client.record_clean_merge_publication, replace(receipt, resulting_head="b" * 40))
                assert journal.available_session(publication) == Evidence("original", "thread", "first")
            else:
                await asyncio.to_thread(client.record_repair_publication, receipt)
            with pytest.raises(OpenSandboxIssueError, match="disconnected"):
                await asyncio.to_thread(client.authorize_merge_cleanup, {**proof, "head": publication.head})
            assert journal.merge_cleanup() is None
            await asyncio.to_thread(client.authorize_merge_cleanup, proof)
            await asyncio.to_thread(client.authorize_merge_cleanup, proof)

    with TemporaryDirectory(prefix="ac-publication-", dir="/tmp") as directory:
        asyncio.run(execute(directory + "/broker.sock"))
    assert LeaseJournal(journal.path, "fixture", settings.resources).merge_cleanup() == ("original", original.label, "pending")


@pytest.mark.parametrize("repair", [False, True])
def test_durable_instance_marker_precedes_any_workload_command(tmp_path, settings, frame, repair):
    from auto_coder.opensandbox_broker import ExecutionProgress, Lease
    from auto_coder.opensandbox_session_binding import SessionPublication

    settings = replace(settings, retain_codex_session=True)
    request = FixtureRequest.parse({**frame, "durable_session": True}, settings)
    original = "a" * 32
    lease = Lease(original, 0, "original")
    if repair:
        publication = SessionPublication(settings.repository, settings.issue, request.job_id, request.incarnation, SHA, 72, request.branch, "f" * 40)
        request = replace(request, job_id="d" * 64, incarnation=str(uuid4()), repair=RepairSource(publication, publication.head))
        lease = Lease("b" * 32, 0, "original", original)
    calls = []

    class MarkerExecutor:
        async def command(self, argv, *, uid, **kwargs):
            calls.append((uid, *argv[-4:]))
            if argv[-4] == "resources":
                return "[200000,100000,6442450944,0,0]"
            raise BrokerError("Instance marker unavailable")

    broker = Broker(settings, None, None, LeaseJournal(tmp_path / "marker.sqlite", "fixture", settings.resources))
    with pytest.raises(BrokerError, match="Instance marker unavailable"):
        asyncio.run(broker._implement(MarkerExecutor(), 43000, request, lease, BytesIO(), BytesIO(), ExecutionProgress()))
    revision = "f" * 40 if repair else SHA
    probe = (0, "resources", "/", revision, "")
    assert calls == [probe, (0, "verify-instance" if repair else "seal-instance", f"/tmp/ac-{lease.label}", revision, original), probe]


@pytest.mark.parametrize("field", ["resourceLimits", "resources", "resource_pool", "sandbox_cpu", "memory_gib"])
def test_request_cannot_claim_resource_authority(settings, frame, field):
    with pytest.raises(BrokerError, match="Unsupported fixture request"):
        FixtureRequest.parse({**frame, field: {"cpu": "16", "memory": "64Gi"}}, settings)


@pytest.mark.parametrize("fault", ["memory", "excess-memory", "cpu", "missing", "invalid", "oom", "failed-oom", "old-oom"])
def test_broker_checks_effective_resources_before_work_and_before_handoff(settings, frame, monkeypatch, fault):
    from auto_coder.opensandbox_broker_payload import _resource_sample

    settings = replace(settings, resources=ResourceProfile.load(3, 8, settings.resources.pool))
    frame["prompt"] = "Use 16 CPUs and 32 GiB"
    calls = []
    label = ""
    cgroup = settings.state / "sample"
    cgroup.mkdir()
    (cgroup / "cpu.max").write_text("200000 100000" if fault == "cpu" else "300000 100000")
    (cgroup / "memory.max").write_text(str({"memory": 2, "excess-memory": 12}.get(fault, 8) << 30))
    (cgroup / "memory.events").write_text("low 0\noom 7\noom_kill 3\n")

    def answer(request):
        nonlocal label
        if request.url.port == 43220:
            assert "OPEN-SANDBOX-API-KEY" not in request.headers
            if request.method == "GET":
                return httpx.Response(404 if "X-EXECD-ACCESS-TOKEN" in request.headers else 401)
            payload = json.loads(request.content)
            assert payload["uid"] == payload["gid"] == 0
            assert payload["argv"][-4:] == ["resources", "/", SHA, ""]
            calls.append("sample")
            if fault == "missing":
                return httpx.Response(503, text="untrusted text")
            sample = _resource_sample(cgroup)
            if fault == "invalid":
                sample[-1] = True
            output = json.dumps({"type": "stdout", "text": json.dumps(sample)})
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=output + '\n\n{"type":"execution_complete","exit_code":0}\n\n')
        if "OPEN-SANDBOX-API-KEY" not in request.headers:
            return httpx.Response(401)
        if request.method == "POST":
            if request.url.path.endswith("/pause"):
                calls.append("pause")
                return httpx.Response(202)
            creation = json.loads(request.content)
            label = creation["metadata"]["autocoder-lease"]
            assert creation == {
                "image": {"uri": IMAGE},
                "entrypoint": ["/bin/sleep", "infinity"],
                "timeout": None,
                "resourceLimits": {"cpu": "3", "memory": "8Gi"},
                "metadata": {"autocoder-lease": label},
                "env": {"EXECD_ACCESS_TOKEN": creation["env"]["EXECD_ACCESS_TOKEN"]},
            }
            calls.append("create")
            return httpx.Response(202, json={"id": "sandbox-1"})
        if "/endpoints/" in request.url.path:
            return httpx.Response(200, json={"endpoint": "localhost:43220/proxy/44772" if request.url.path.endswith("/44772") else "localhost:43264"})
        return httpx.Response(200, json={"id": "sandbox-1", "image": {"uri": IMAGE}, "metadata": {"autocoder-lease": label}, "status": {"state": "Paused" if "pause" in calls else "Running"}})

    async def workload(*args, **kwargs):
        calls.append("work")
        if fault in {"oom", "failed-oom"}:
            (cgroup / "memory.events").write_text("oom 8\noom_kill 4\n")
            if fault == "failed-oom":
                raise BrokerError("Configured acceptance test did not pass after implementation")

    async def handoff(_result):
        calls.append("handoff")
        return "ack"

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            journal = LeaseJournal(settings.state / "leases.sqlite", "fixture", settings.resources)
            broker = Broker(settings, http, SandboxAPI(http, ORIGIN, "fixture-control", 40000, 60000), journal)
            monkeypatch.setattr(broker, "_workload", workload)
            return await broker._run(FixtureRequest.parse(frame, settings), BytesIO(), BytesIO(), handoff)

    result = asyncio.run(run())
    archive = (settings.state / f"{label}.jsonl").read_text()
    assert "untrusted text" not in archive and "fixture-control" not in archive
    records = [json.loads(line) for line in archive.splitlines()]
    assert records[0] == {"type": "resource_request", "cpu": "3", "memory": "8Gi"}
    if fault == "old-oom":
        assert result["status"] == "completed"
        assert calls == ["create", "sample", "work", "sample", "handoff", "pause"]
    else:
        assert result["status"] == "failed" and result["turn_completed"] is False
        assert records[-1]["outcome"] == "resource_unavailable"
        if fault in {"oom", "failed-oom"}:
            assert calls == ["create", "sample", "work", "sample", "pause"]
            assert [record["oom_kill"] for record in records if record["type"] == "cgroup"] == [3, 4]
        else:
            assert calls == ["create", "sample", "pause"]
            if fault in {"missing", "invalid"}:
                assert records[1] == {"type": "cgroup_unavailable", "phase": "before", "reason": "readback_failed" if fault == "missing" else "invalid_readback"}


@pytest.mark.parametrize("cpu,memory,available,expected", [(2, 4, 24, 2), (1, 6, 24, 2), (1, 4, 12, 2), (1, 4, 7, 0)])
def test_concurrent_brokers_reserve_before_create_and_hold_uncertain_allocations(settings, frame, monkeypatch, cpu, memory, available, expected):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    monkeypatch.setattr("auto_coder.opensandbox_resources._host_capacity", lambda: (8, 32, available))
    ready = Barrier(3, timeout=10)

    def dispatch(index):
        state = settings.state / str(index)
        state.mkdir()
        profile = ResourceProfile.load(cpu, memory, settings.resources.pool)
        local = replace(settings, state=state, resources=profile, issue=index)
        job = FixtureRequest.parse({**frame, "issue_number": index, "work_branch": f"issue-{index}-attempt-0", "job_id": str(index) * 64}, local)
        journal = LeaseJournal(state / "leases.sqlite", str(index), profile)
        calls = []

        def answer(request):
            if "OPEN-SANDBOX-API-KEY" not in request.headers:
                ready.wait()
                return httpx.Response(401)
            if request.method == "POST":
                calls.append("create")
                raise httpx.ReadTimeout("lost create")
            calls.append("find")
            return httpx.Response(200, json={"items": [], "pagination": {"hasNextPage": False}})

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
                broker = Broker(local, http, SandboxAPI(http, ORIGIN, "fixture-control", 40000, 60000), journal)
                result = await broker._run(job, BytesIO(), BytesIO())
                assert result["status"] == "failed"

        asyncio.run(run())
        terminal = json.loads(next(state.glob("*.jsonl")).read_text().splitlines()[-1])
        active = LeaseJournal(journal.path, str(index), profile).active()
        if active:
            assert calls == ["create", "find"] and terminal["outcome"] == "failed"
            return active.label
        assert not calls and terminal["outcome"] == "resource_unavailable"
        assert terminal["reason"].startswith("Insufficient host memory" if available < 24 else "Sandbox budget exhausted")
        return None

    with ThreadPoolExecutor(3) as workers:
        labels = [label for label in workers.map(dispatch, (1, 2, 3)) if label]
    assert len(labels) == expected
    with sqlite3.connect(settings.resources.pool) as db:
        assert sorted(db.execute("SELECT * FROM bookings")) == sorted((label, cpu, memory, 1) for label in labels)


def test_paused_memory_stays_booked_and_repair_requires_exact_profile(settings):
    profile = settings.resources
    journal = LeaseJournal(settings.state / "leases.sqlite", "fixture", settings.resources)
    other = ResourceProfile.load(4, 6, profile.pool)
    competing = LeaseJournal(settings.state / "other.sqlite", "other", other)
    with profile.transaction(journal.path, journal.scope) as db:
        profile.reserve(db, "one")
        profile.paused(db, "one")
    with other.transaction(competing.path, competing.scope) as db:
        other.reserve(db, "two")
    with pytest.raises(ResourceError, match="budget exhausted"), profile.transaction(journal.path, journal.scope) as db:
        profile.reserve(db, "one", resume=True)
    with other.transaction(competing.path, competing.scope) as db:
        other.paused(db, "two")
    with pytest.raises(ResourceError, match="budget exhausted"), profile.transaction(journal.path, journal.scope) as db:
        profile.reserve(db, "three")
    with pytest.raises(ResourceError, match="incompatible"), other.transaction(competing.path, competing.scope) as db:
        other.reserve(db, "one", resume=True)
    with profile.transaction(journal.path, journal.scope) as db:
        profile.reserve(db, "one", resume=True)
    with sqlite3.connect(profile.pool) as db:
        assert sorted(db.execute("SELECT * FROM bookings")) == [("one", 2, 6, 1), ("two", 4, 6, 0)]


@pytest.mark.parametrize("repair", [False, True], ids=["create", "resume"])
@pytest.mark.parametrize("boundary", ["in-transaction", "reserved", "send-intent"])
def test_resource_crash_recovery(settings, frame, repair, boundary):
    """Exit without Python cleanup on either side of durable booking and send intent."""
    import multiprocessing

    from auto_coder.opensandbox_native_session import Evidence
    from auto_coder.opensandbox_session_binding import SessionPublication

    path = settings.state / "leases.sqlite"
    journal = LeaseJournal(path, "fixture", settings.resources)
    profile = settings.resources
    request = FixtureRequest.parse(frame, settings)
    settings = replace(settings, retain_codex_session=True)
    if repair:
        first = _created(journal, request, profile, "original")
        journal.retain_execd_token(first, "fixture-capability")
        prior = Evidence("original", "thread", "turn")
        journal.complete_session(request, first, prior)
        journal.authorize_retention(first, "ack")
        journal.retire_paused(first, profile, expected="retain-authorized")
        publication = SessionPublication(settings.repository, settings.issue, request.job_id, request.incarnation, SHA, 72, request.branch, "f" * 40)
        journal.bind_session(publication)
        request = replace(request, job_id="d" * 64, incarnation=str(uuid4()), repair=RepairSource(publication, publication.head))

    def crash():
        class Lifecycle:
            async def require_auth(self):
                pass

        if boundary == "in-transaction":
            reserve = ResourceProfile.reserve

            def interrupted(*args, **kwargs):
                reserve(*args, **kwargs)
                os._exit(73)

            ResourceProfile.reserve = interrupted
        else:
            method = "begin_resume" if repair else "begin_create"
            original = getattr(journal, method)

            def interrupted(*args, **kwargs):
                if boundary == "send-intent":
                    original(*args, **kwargs)
                os._exit(73)

            setattr(journal, method, interrupted)
        asyncio.run(Broker(settings, None, Lifecycle(), journal)._run(request, BytesIO(), BytesIO()))

    child = multiprocessing.get_context("fork").Process(target=crash)
    child.start()
    child.join(10)
    assert child.exitcode == 73

    def bookings():
        with sqlite3.connect(profile.pool) as db:
            return db.execute("SELECT * FROM bookings").fetchall()

    def reopen():
        return LeaseJournal(path, "fixture", settings.resources)

    active = reopen().active()
    assert active is not None
    label = first.label if repair else active.label
    calls = []

    async def sweep(state="Paused"):
        def answer(message):
            assert message.method == "GET"
            if "OPEN-SANDBOX-API-KEY" not in message.headers:
                return httpx.Response(401)
            calls.append(message.url.path)
            if not repair:
                assert message.url.params["metadata"] == "autocoder-lease=" + label
                return httpx.Response(200, json={"items": [], "pagination": {"hasNextPage": False}})
            assert message.url.path == "/v1/sandboxes/original"
            observed = "foreign" if state == "foreign" else label
            return httpx.Response(200, json={"id": "original", "image": {"uri": IMAGE}, "metadata": {"autocoder-lease": observed}, "status": {"state": "Paused" if state == "foreign" else state}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            restarted = replace(settings, resources=ResourceProfile.load(2, 6, profile.pool))
            await Broker(restarted, client, SandboxAPI(client, ORIGIN, "fixture", 40000, 60000), reopen()).reconcile()

    paused = [(label, 2, 6, 0)] if repair else []
    charged = [(label, 2, 6, 1)]
    if boundary == "send-intent":
        # Neither empty discovery nor a paused read after a possible send
        # proves that a delayed create or resume cannot still take effect.
        for _ in range(2):
            asyncio.run(sweep())
            assert reopen().active() == active and bookings() == charged
        assert len(calls) == 2
        return

    if boundary == "in-transaction":
        assert reopen().active_disposition(active) == "claimed"
        assert bookings() == paused
    else:
        assert reopen().active_disposition(active) == ("resume-ready" if repair else "create-ready")
        assert bookings() == charged
        with sqlite3.connect(profile.pool) as db:
            db.execute("UPDATE bookings SET cpu=1")
        with pytest.raises(ResourceError, match="reservation unavailable before send"):
            if repair:
                reopen().begin_resume(active, profile)
            else:
                reopen().begin_create(active, request, profile, durable=True)
        with sqlite3.connect(profile.pool) as db:
            db.execute("UPDATE bookings SET cpu=2")
        if repair:
            for invalid in ("foreign", "Running"):
                asyncio.run(sweep(invalid))
                assert reopen().active() == active and bookings() == charged
        # Fail after the pool mutation. The journal retirement must roll
        # back too, so a restarted sweep still owns the retry.
        with sqlite3.connect(profile.pool) as db:
            operation = "UPDATE" if repair else "DELETE"
            db.execute(f"CREATE TRIGGER fail_release AFTER {operation} ON bookings BEGIN SELECT RAISE(ABORT,'fixture'); END")
        asyncio.run(sweep())
        assert reopen().active() == active and bookings() == charged
        with sqlite3.connect(profile.pool) as db:
            db.execute("DROP TRIGGER fail_release")

    asyncio.run(sweep())
    assert reopen().active() is None and bookings() == paused
    assert len(calls) == (4 if repair and boundary == "reserved" else 0)
    asyncio.run(sweep())
    assert reopen().active() is None and bookings() == paused
    with pytest.raises(BrokerError, match="already recorded"):
        reopen().claim(request, 120)

    retry = replace(request, job_id="e" * 64, incarnation=str(uuid4()))
    journal = reopen()
    if repair:
        assert journal.available_session(publication) == prior
        waiting = journal.claim(retry, 120)
        replacement, _ = journal.attach_repair(waiting, publication, prior, profile)
        assert replacement.lifecycle_label == label
        with pytest.raises(BrokerError, match="lost the active lease"):
            asyncio.run(Broker(settings, None, None, journal)._cleanup(active))
        assert bookings() == charged
    else:
        replacement = _created(journal, retry, profile, "new")
        assert bookings() == [(replacement.label, 2, 6, 1)]


@pytest.mark.parametrize("database", ["journal", "pool"])
def test_resource_transaction_refuses_non_atomic_wal(settings, frame, database):
    journal = LeaseJournal(settings.state / "leases.sqlite", "fixture", settings.resources)
    profile = settings.resources
    with sqlite3.connect(profile.pool if database == "pool" else journal.path) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    lease = journal.claim(FixtureRequest.parse(frame, settings), 120)
    with pytest.raises(ResourceError, match="DELETE journaling"):
        journal.prepare_create(lease, profile)
    assert journal.active_disposition(lease) == "claimed"
    with sqlite3.connect(profile.pool) as db:
        assert db.execute("SELECT * FROM bookings").fetchall() == []


def test_unreserved_claim_cannot_release_another_booking(settings, frame):
    journal = LeaseJournal(settings.state / "leases.sqlite", "fixture", settings.resources)
    profile = settings.resources
    lease = journal.claim(FixtureRequest.parse(frame, settings), 120)
    with sqlite3.connect(profile.pool) as db:
        db.execute("INSERT INTO bookings VALUES (?,2,6,1)", (lease.label,))
    with pytest.raises(ResourceError, match="pool unavailable"):
        journal.prepare_create(lease, profile)
    asyncio.run(Broker(settings, None, None, journal).reconcile())
    assert journal.active() is None
    with sqlite3.connect(profile.pool) as db:
        assert db.execute("SELECT * FROM bookings").fetchall() == [(lease.label, 2, 6, 1)]


@pytest.mark.parametrize("interrupt", ["cancel", "deadline"])
@pytest.mark.parametrize("point", ["workload", "final-read", "failed-workload-read"])
def test_interrupted_cgroup_evidence_preserves_lease(settings, frame, monkeypatch, interrupt, point):
    # Exercise the actual broker timeout context and Task.cancel(), including
    # cancellation while a successful or failed workload's last read is in flight.
    settings = replace(settings, job_seconds=1 if interrupt == "deadline" else 120)
    request = FixtureRequest.parse({**frame, "lease_seconds": settings.job_seconds + 60}, settings)
    journal = LeaseJournal(settings.state / "leases.sqlite", "fixture", settings.resources)
    blocked = asyncio.Event()
    calls = []
    marker = {"type": "cgroup_unavailable", "phase": "after", "reason": "cancelled"}

    def records(label):
        return [json.loads(line) for line in (settings.state / f"{label}.jsonl").read_text().splitlines()]

    def booking():
        with sqlite3.connect(settings.resources.pool) as db:
            return db.execute("SELECT * FROM bookings").fetchall()

    class Lifecycle:
        async def require_auth(self):
            pass

        async def create(self, *_args):
            calls.append("create")
            return "sandbox-1"

        async def wait_ready(self, *_args):
            pass

        async def endpoint(self, identifier, port):
            return "127.0.0.1:43000/proxy/44772" if port == 44772 else "127.0.0.1:43001"

        async def pause(self, identifier, image, label):
            assert (identifier, image) == ("sandbox-1", IMAGE)
            assert booking() == [(label, 2, 6, 1)]
            if "pause" not in calls:
                assert records(label)[-1] == marker
                calls.append("pause")
                if interrupt == "cancel":
                    raise BrokerError("Unconfirmed pause")
            else:
                calls.append("reconcile")

    async def authenticated(execd):
        pass

    async def command(execd, argv, *, uid, limit, seconds):
        assert argv[-4:] == ["resources", "/", SHA, ""] and uid == 0
        calls.append("sample")
        if calls.count("sample") == 1:
            return "[200000,100000,6442450944,7,3]"
        assert point != "workload" and calls.count("sample") == 2
        blocked.set()
        await asyncio.Event().wait()

    async def workload(execd, port, job, lease, spool, pack, progress, **kwargs):
        calls.append("work")
        progress.stage = "model"
        if point == "workload":
            blocked.set()
            await asyncio.Event().wait()
        elif point == "failed-workload-read":
            raise BrokerError("Fixture workload failed")

    monkeypatch.setattr(Execd, "require_auth", authenticated)
    monkeypatch.setattr(Execd, "command", command)
    broker = Broker(settings, None, Lifecycle(), journal)
    monkeypatch.setattr(broker, "_workload", workload)

    async def run():
        async with asyncio.timeout(5):
            task = asyncio.create_task(broker._run(request, BytesIO(), BytesIO()))
            await blocked.wait()
            lease = journal.active()
            assert lease is not None and lease.sandbox_id == "sandbox-1"
            if interrupt == "cancel":
                task.cancel("private cancellation detail")
                with pytest.raises(asyncio.CancelledError, match="private cancellation detail"):
                    await task
                assert task.cancelled()
            else:
                result = await task
                assert result["status"] == "failed" and result["turn_completed"] is False

            assert calls == ["create", "sample", "work", *([] if point == "workload" else ["sample"]), "pause"]
            assert records(lease.label) == [
                {"type": "resource_request", "cpu": "2", "memory": "6Gi"},
                {"type": "cgroup", "phase": "before", "quota": 200000, "period": 100000, "memory_bytes": 6442450944, "oom": 7, "oom_kill": 3},
                marker,
                {"type": "terminal", "outcome": "interrupted" if interrupt == "cancel" else "timeout", "stage": "model", "deleted": False},
            ]
            reopened = LeaseJournal(journal.path, "fixture", settings.resources)
            if interrupt == "cancel":
                assert reopened.active() == lease and booking() == [(lease.label, 2, 6, 1)]
                await Broker(settings, None, Lifecycle(), reopened).reconcile()
                assert calls[-1] == "reconcile"
            assert reopened.active() is None and booking() == [(lease.label, 2, 6, 0)]

    asyncio.run(run())


def test_unwritable_cgroup_marker_cannot_replace_cancellation(settings, frame):
    from auto_coder.opensandbox_broker import ExecutionProgress, Lease

    journal = LeaseJournal(settings.state / "leases.sqlite", "fixture", settings.resources)
    broker = Broker(settings, None, None, journal)
    lease = Lease("fixture", 0, "sandbox-1")
    # Force the actual archive open to fail when the first read is interrupted.
    (settings.state / "fixture.jsonl").mkdir()
    started = asyncio.Event()

    class Executor:
        async def command(self, argv, **kwargs):
            assert argv[-4] == "resources"
            started.set()
            await asyncio.Event().wait()

    async def run():
        async with asyncio.timeout(5):
            task = asyncio.create_task(broker._implement(Executor(), 43001, FixtureRequest.parse(frame, settings), lease, BytesIO(), BytesIO(), ExecutionProgress()))
            await started.wait()
            task.cancel("original cancellation")
            with pytest.raises(asyncio.CancelledError, match="original cancellation"):
                await task
            assert task.cancelled()

    asyncio.run(run())


@pytest.mark.parametrize("continuous", [False, True])
@pytest.mark.parametrize("authorized,number_delta", [(True, 0), (True, 1), (False, 1)])
def test_issue_scope_read_uses_peer_and_fixture_pins_even_during_an_active_job(settings, authorized, number_delta, continuous):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    request = {"protocol": 6, "issue_scope": {"repository": settings.repository, "issue_number": settings.issue + number_delta, "image": settings.image}}
    settings = replace(settings, continuous=continuous, issue=0 if continuous else settings.issue)
    wire = json.dumps(request).encode()
    uid = settings.worker_uid if authorized else settings.worker_uid + 1
    peer = SimpleNamespace(getsockopt=lambda *_: struct.pack("iII", 15, uid, 1001))
    writer = SimpleNamespace(get_extra_info=lambda _: peer, write=Mock(), drain=AsyncMock(), close=Mock())
    journal = Mock(continuous=continuous)
    broker = Broker(settings, None, Mock(), journal)
    broker.busy = True

    async def exchange():
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack("!I", len(wire)) + wire)
        reader.feed_eof()
        await broker.connection(reader, writer)

    asyncio.run(exchange())

    if authorized:
        writer.write.assert_called_once()
        response = writer.write.call_args.args[0]
        assert struct.unpack("!I", response[:4]) == (len(response) - 4,)
        assert json.loads(response[4:]) == {**request, "eligible": continuous or number_delta == 0, "continuous": continuous}
    else:
        writer.write.assert_not_called()
    writer.close.assert_called_once()
    assert broker.busy and not journal.mock_calls


def test_issue_scope_client_requires_a_matching_boolean_response(settings, monkeypatch):
    from auto_coder.opensandbox_issue import BrokerIssueScope, _Broker

    worker = _Broker(str(settings.socket_path), settings.worker_uid, settings.image)
    request = {"protocol": 6, "issue_scope": {"repository": settings.repository, "issue_number": settings.issue, "image": settings.image}}
    replies = iter(
        (
            {**request, "eligible": False, "continuous": False},
            {**request, "eligible": 0, "continuous": False},
            {**request, "issue_scope": {**request["issue_scope"], "issue_number": settings.issue + 1}, "eligible": False, "continuous": False},
        )
    )

    def control(_self, actual, timeout):
        assert actual == request and timeout == 2
        return next(replies)

    monkeypatch.setattr(_Broker, "_control", control)
    assert worker.issue_eligible(settings.repository, settings.issue) == BrokerIssueScope(False)
    assert worker.issue_eligible(settings.repository, settings.issue) is None
    assert worker.issue_eligible(settings.repository, settings.issue) is None
