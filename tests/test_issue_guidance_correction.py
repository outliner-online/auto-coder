"""Upgrade coverage for stored Issue guidance requests and old private endpoints."""

import asyncio
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from auto_coder.worker_management_bridge import BridgeIdentity, WorkerManagementBridge
from auto_coder.worker_supervisor_bridge import _BridgeHandler
from tests.test_worker_supervisor_bridge import _bridge, _supervisor

PATH = "/v1/issue-guidance-corrections"
BODY = "## Objective\nObserve the current cap.\n\n## Requirements\nREQ-001: Report the source cap.\n\n## Initial Implementation Prompt\nRead the 12-shard cap.\n"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def retained_queue(directory):
    """Create committed records in the schema shipped before the migration."""
    directory.mkdir(exist_ok=True, parents=True)
    path = directory / "issue-guidance-corrections.sqlite3"
    expected, revised, finding = digest(BODY), BODY.replace("12-shard", "18-shard"), "Use the current source cap."
    expiry = int(time.time()) + 600
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE corrections (operation_id TEXT PRIMARY KEY, number INTEGER NOT NULL, fingerprint TEXT NOT NULL, expected TEXT NOT NULL, findings TEXT NOT NULL, expires INTEGER NOT NULL, status TEXT NOT NULL, candidate TEXT, reason TEXT, proposed_body TEXT, pinned_revision TEXT)")
        db.execute("CREATE UNIQUE INDEX one_pending_correction_per_issue ON corrections(number) WHERE status IN ('QUEUED','GENERATING','PROPOSED','PUBLISHING','UNKNOWN')")
        for i, status in enumerate(("QUEUED", "GENERATING", "PROPOSED", "PUBLISHING", "UNKNOWN", "SAVED"), 1):
            number = 2970 + i
            fingerprint = digest(json.dumps([number, expected, finding], ensure_ascii=False))
            candidate = None if status in {"QUEUED", "GENERATING"} else digest(revised)
            proposed = revised if status in {"PROPOSED", "PUBLISHING"} else None
            pinned = "2026-01-01T00:00:00Z" if candidate else None
            reason = "write_unverified" if status == "UNKNOWN" else None
            db.execute("INSERT INTO corrections VALUES (?,?,?,?,?,?,?,?,?,?,?)", (str(i) * 64, number, fingerprint, expected, "" if status == "SAVED" else finding, expiry, status, candidate, reason, proposed, pinned))
    return path, {"number": 2971, "findings": finding, "operation_id": "1" * 64, "expected_body_sha256": expected, "expires_at": expiry}, digest(revised)


@pytest.mark.usefixtures("_use_real_sleep", "_use_real_commands")
@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["beta", "release"])
async def test_worker_boot_reboot_and_stale_requests_leave_legacy_queue_untouched(tmp_path, monkeypatch, channel):
    from auto_coder import codex_client, worker_management_bridge

    monkeypatch.setenv("AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION", "1")
    monkeypatch.setattr(worker_management_bridge, "observe_controller_artifact", lambda: SimpleNamespace(process_run_id="current-run"))
    monkeypatch.setattr(codex_client, "CodexClient", provider := Mock(side_effect=AssertionError("unexpected generation")))
    github = Mock()
    journal, command, candidate = retained_queue(tmp_path)
    original = journal.read_bytes()
    identity = BridgeIdentity("owner/repo", channel, "current-deployment", tmp_path / "worker.sock", tmp_path, "digest")

    # Exercise the installed bridge's start/stop hooks and ASGI handlers. The
    # Supervisor suite separately exercises signed HTTP and Unix socket ownership.
    listener = Mock()
    listener.bind.side_effect = lambda _: identity.socket_path.touch()
    monkeypatch.setattr(worker_management_bridge, "socket", SimpleNamespace(socket=lambda *_: listener, AF_UNIX=1, SOCK_STREAM=1))

    async def serve(server, *, sockets):
        server.started = True
        while not server.should_exit:
            await asyncio.sleep(0.01)

    monkeypatch.setattr("uvicorn.Server.serve", serve)
    fences = {"expected_process_run_id": "current-run", "expected_deployment_generation": "current-deployment", "repository": "owner/repo", "channel": channel}
    for _ in range(2):
        bridge = WorkerManagementBridge(identity, SimpleNamespace(github=github, is_draining=False))
        await bridge.start()
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bridge.app), base_url="http://worker") as client:
                assert (await client.post(PATH, json={**fences, **command})).status_code == 404
                assert (await client.get(PATH + "/" + "3" * 64)).status_code == 404
                assert (await client.post(PATH + "/publish", json={**fences, "operation_id": "3" * 64, "candidate_sha256": candidate, "expires_at": int(time.time()) + 20})).status_code == 404
        finally:
            await bridge.close()
        assert journal.read_bytes() == original
    assert github.mock_calls == []
    provider.assert_not_called()


@pytest.mark.usefixtures("_use_real_sleep", "_use_real_commands")
@pytest.mark.parametrize("channel", ["beta", "release"])
def test_signed_supervisor_cannot_forward_old_requests_to_pinned_worker(tmp_path, monkeypatch, channel):
    supervisor = _supervisor(tmp_path, channel)
    listener, client = _bridge(supervisor, b"k" * 48)
    forward = Mock(side_effect=AssertionError("retired command forwarded"))
    monkeypatch.setattr(_BridgeHandler, "_worker_request", forward)
    try:
        assert client.inspect_supervisor().result_code == "OK"
        for fences, expected in (({}, "NOT_FOUND"), ({"worker_run": "previous-run", "worker_generation": "previous-generation"}, "UNSUPPORTED")):
            for method, path, body in (("POST", PATH, {"operation_id": "1" * 64}), ("POST", PATH + "/publish", {"operation_id": "3" * 64}), ("GET", PATH + "/" + "3" * 64, None)):
                assert client._call(method, path, body, **fences).result_code == expected
        forward.assert_not_called()
    finally:
        listener.close()


@pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")
def test_supervisor_cannot_reenable_pinned_older_worker_by_inheriting_opt_in(tmp_path, monkeypatch):
    import sys
    from dataclasses import replace

    from auto_coder.worker_supervisor import WorkerSupervisor
    from tests.test_worker_supervisor import config

    settings = config(tmp_path)
    marker = tmp_path / "old-opt-in"
    program = "import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(str(os.environ.get('AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION') == '1'))"
    supervisor = WorkerSupervisor(replace(settings, child_command=(sys.executable, "-c", program, str(marker))))
    monkeypatch.setenv("AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION", "1")
    journal, _, _ = retained_queue(supervisor.config.runtime_root)
    original = journal.read_bytes()
    result = supervisor.apply({"operation": "START", "operation_id": "existing-config"})
    assert result["status"] == "RUNNING", result
    supervisor.child.wait(timeout=5)
    assert marker.read_text() == "False" and journal.read_bytes() == original
