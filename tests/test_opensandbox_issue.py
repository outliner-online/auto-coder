"""Offline integration coverage for the Issue runner and broker contract."""

import base64
import json
import os
import socket
import struct
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from auto_coder.execution_trace import get_trace_collector
from auto_coder.issue_dispatch import IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.local_job_handoff import InvocationOutcome
from auto_coder.opensandbox_broker_payload import _prepare
from auto_coder.opensandbox_issue import OPENSANDBOX_PROVIDER
from tests.test_dashboard_observability import _mounted_detail
from tests.test_issue_job_workspace import git
from tests.test_local_issue_destination import REPO, LocalRoute

pytestmark = pytest.mark.usefixtures("_use_real_commands")
IMAGE = "registry.example.test/fixture@sha256:" + "a" * 64


@pytest.fixture
def configured_route(tmp_path, monkeypatch):
    # Long pytest directory names can exceed Linux's Unix socket path limit.
    socket_path = f"/tmp/ac-3499-{os.urandom(8).hex()}.sock"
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
def broker(path, respond):
    def handle(listener):
        with listener.accept()[0] as connection, connection.makefile("rb") as stream:
            connection.settimeout(5)
            (size,) = struct.unpack("!I", stream.read(4))
            result = respond(json.loads(stream.read(size)))
            if result is not None:
                encoded = json.dumps(result).encode()
                connection.sendall(struct.pack("!I", len(encoded)) + encoded)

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


def completed(request, changes):
    return {
        **{key: request[key] for key in ("protocol", "job_id", "execution_incarnation", "source_commit", "image")},
        "cleanup_confirmed": True,
        "uid": 1000,
        "status": "completed",
        "turn_completed": True,
        "changes": changes,
    }


def edit(path, data=b"changed\n", *, executable=False):
    return {"path": path, "data": base64.b64encode(data).decode(), "executable": executable}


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

        def respond(request):
            assert set(request) == {"protocol", "job_id", "execution_incarnation", "repository", "issue_number", "work_branch", "source_commit", "image", "lease_seconds", "prompt", "source_pack"}
            assert request["protocol"] == 2 and request["lease_seconds"] == 900
            assert (request["repository"], request["issue_number"], request["image"], request["job_id"]) == (REPO, 1, IMAGE, job_id)
            retained = route.jobs.get(job_id)
            assert retained.provider_entered and retained.execution_incarnation == request["execution_incarnation"]
            assert request["source_commit"] == route.release and route.release in request["prompt"]
            pack = tmp_path / "source.pack"
            pack.write_bytes(base64.b64decode(request["source_pack"], validate=True))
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
            return completed(request, [edit("new.sh", executable=True), {"path": "value.txt", "delete": True}])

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


@pytest.mark.parametrize("fault", ["missing", "peer", "lost", "failed", "no-turn", "no-cleanup", "wrong-revision", "root", "empty", "unchanged", "escape", "ignored"])
def test_broker_failure_cannot_publish_or_fall_back(configured_route, monkeypatch, fault):
    route, socket_path = configured_route
    job_id = route.admit()

    def respond(request):
        result = completed(request, [edit("valid.txt")])
        if fault == "lost":
            return None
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
        if fault == "unchanged":
            result["changes"] = [edit("value.txt", b"release\n")]
        if fault == "escape":
            result["changes"].append(edit(".git/config"))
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
        with broker(socket_path, respond):
            job = route.run(job_id)
    assert job.invocation_outcome is InvocationOutcome.FAILED
    result = route.jobs.get_result_artifact(job.result_reference)
    assert "OpenSandboxIssueError" in result.output
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=1)
    (invocation,) = [event for event in trace.events if event.stage_id == "llm.local-execution" and event.outcome is not None]
    assert invocation.outcome == "failed" and invocation.facts["backend_type"] == OPENSANDBOX_PROVIDER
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
