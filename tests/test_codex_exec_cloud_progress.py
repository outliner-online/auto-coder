"""Real subprocess -> production manager/supervisor -> durable receipt boundary."""

import contextvars
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from auto_coder.codex_exec_cloud_progress import CloudInvocationIdentity, CloudProgressStore, CloudStartObserver
from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.local_job_handoff import LocalJobClaim, LocalJobKind, LocalJobOffer, LocalJobState, LocalJobStore
from auto_coder.local_session_continuation import LocalContinuationError
from auto_coder.muse_background_observation import bind_muse_job_observation
from auto_coder.worktree_utils import isolated_local_llm_worktree
from tests.test_codex_exec_cloud_client import DONE, START, _message, client  # noqa: F401
from tests.test_codex_exec_cloud_continuation import S1, S2, SUMMARY, cumulative_responses, manager  # noqa: F401
from tests.test_codex_exec_cloud_edits import _git, repo  # noqa: F401

pytestmark = pytest.mark.usefixtures("_use_real_commands")
CLI = Path(__file__).parent / "fixtures/codex_exec_cloud/cli.py"


def _line(event):
    return json.dumps(event) + "\n"


def _plan(tmp_path, monkeypatch, lines, **options):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"lines": lines, **options}))
    monkeypatch.setenv("CLOUD_FIXTURE_PLAN", str(path))
    monkeypatch.setenv("AUTOCODER_CODEX_CLI", shlex.join([sys.executable, "-B", str(CLI)]))


def _managed_job(tmp_path):
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    guard = IssueDispatchGuard(tmp_path / "dispatch.sqlite3")
    identity = IssueAttemptIdentity("owner", "repo", 3215, "attempt")
    guard.reserve(identity, CandidateHandoff("hosted", "local"))
    offer = LocalJobOffer(LocalJobKind.ISSUE_IMPLEMENTATION, "owner/repo", 3215, "attempt", "hosted", "edit")
    assert store.offer_issue(offer, identity, guard) is not None
    claim = store.claim(offer.job_id, "controller-one")
    assert claim is not None and claim.acquired
    return store, claim.record


def _bound_job(repo, tmp_path, monkeypatch):
    from auto_coder import codex_exec_cloud_push

    store, job = _managed_job(tmp_path)
    remote = tmp_path / "remote.git"
    url = "https://github.com/owner/repo.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(remote))
    _git(repo, "remote", "add", "origin", url)
    claim = LocalJobClaim(job, True)
    assert store.bind_workspace(claim, workspace_path=repo, source_commit=_git(repo, "rev-parse", "HEAD").strip(), source_ref="refs/remotes/origin/main", work_branch="issue-3215", publication_remote=url, owner_incarnation="", owner_generation=None)
    assert store.mark_provider_entered(claim)
    git = codex_exec_cloud_push._git

    def offline(root, *args):
        if args[0] in {"ls-remote", "fetch"} and "--get-url" not in args:
            assert url in args
            args = tuple(str(remote) if arg == url else arg for arg in args)
        return git(root, *args)

    monkeypatch.setattr(codex_exec_cloud_push, "_git", offline)
    return store, store.get(job.job_id), remote


def _read_while_alive(path, status="observed"):
    # A fresh interpreter uses the official reader: no shared client/store cache.
    code = """
import json, sqlite3, sys, time
from pathlib import Path
from dataclasses import asdict
from auto_coder.codex_exec_cloud_progress import CloudProgressStore
path = Path(sys.argv[1])
end = time.monotonic() + 15
while time.monotonic() < end:
    try:
        with sqlite3.connect(path) as db:
            ids = db.execute('SELECT execution_id, workspace FROM codex_cloud_starts').fetchall()
        for execution_id, workspace in ids:
            if (Path(workspace) / '.agent-tmp/cloud-control/alive').exists():
                receipt = CloudProgressStore(path).read(execution_id)
                if receipt.status == sys.argv[2]:
                    print(json.dumps(asdict(receipt)), flush=True)
                    sys.exit(0)
    except sqlite3.OperationalError:
        pass
    time.sleep(0.01)
raise RuntimeError('live subprocess receipt not observed')
"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    result = subprocess.run([sys.executable, "-c", code, str(path), status], env=env, text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("failure", ["nonzero", "signal", "timeout"])
@pytest.mark.parametrize("observed", [True, False])
def test_live_managed_receipt_precedes_failed_exit(manager, client, repo, tmp_path, monkeypatch, failure, observed):  # noqa: F811
    lines = [_line({"type": "thread.started", "thread_id": S1})] if observed else []
    _plan(tmp_path, monkeypatch, lines, wait=True, exit=7, signal=failure == "signal")
    client.timeout = 3 if failure == "timeout" else 20
    store, job, _ = _bound_job(repo, tmp_path, monkeypatch)
    before = _git(repo, "status", "--porcelain")
    with bind_muse_job_observation(store, job, job.runner_owner), ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(contextvars.copy_context().run, manager._run_llm_cli, "edit")
        try:
            receipt = _read_while_alive(store.path, "observed" if observed else "unobserved")
        except AssertionError:
            if future.done():
                future.result()
            raise
        workspace = Path(receipt["identity"]["workspace"])
        try:
            assert not future.done(), "CLI exited before the independent durable read"
            assert receipt["thread_id"] == (S1 if observed else None)
            assert receipt["status"] == ("observed" if observed else "unobserved")
            assert receipt["identity"]["job_id"] == job.job_id
            assert receipt["identity"]["repository"] == "owner/repo"
            assert receipt["identity"]["target_number"] == 3215
            assert receipt["identity"]["execution_incarnation"] == job.execution_incarnation
            assert receipt["identity"]["invocation_id"]
            assert receipt["identity"]["execution_id"]
            os.kill(int((workspace / ".agent-tmp/cloud-control/alive").read_text()), 0)
        finally:
            if failure != "timeout":
                (workspace / ".agent-tmp/cloud-control/release").touch()
        with pytest.raises(RuntimeError, match="created or attached" if observed else "remote creation unknown"):
            future.result(timeout=20)
    durable = CloudProgressStore(store.path).read(receipt["identity"]["execution_id"])
    assert durable.thread_id == (S1 if observed else None)
    assert client.get_last_session_id() is None
    assert manager.get_last_session_id() is None
    assert not client._sessions
    assert not manager._retained_local_sessions
    with pytest.raises(LocalContinuationError, match="no retained controller-owned binding exists for this session"):
        manager.authorize_retained_local_session_reuse(S1)
    assert _git(repo, "status", "--porcelain") == before
    assert (repo / "tracked").read_text() == "before\n"
    assert store.get(job.job_id).state is LocalJobState.RUNNING
    assert store.get_continuation(job.job_id) is None
    assert store.get_execution_result_artifact(job.job_id, job.execution_incarnation) is None


@pytest.mark.parametrize(
    "lines",
    [
        ["stray " + S1 + "\n"],
        ['{"type":"thread.started","thread_id":"' + S1],
        [_line({"type": "thread.started", "thread_id": "not-a-uuid"})],
        [_line({"type": "thread.started", "thread_id": S1}), _line({"type": "thread.started", "thread_id": S2})],
        [_line(START), _line({"type": "thread.started", "thread_id": S1})],
        ['{"type":"thread.started","thread_id":"' + S1 + '","thread_id":"' + S2 + '"}\n'],
        ['{"type":"thread.started","thread_id":"' + S1 + '","invalid":NaN}\n'],
    ],
)
def test_real_invalid_and_incomplete_identity_is_not_evidence(manager, client, tmp_path, monkeypatch, lines):  # noqa: F811
    _plan(tmp_path, monkeypatch, lines, exit=3)
    with pytest.raises(RuntimeError, match="exit 3"):
        client._run_llm_cli("read", is_noedit=True)
    receipt = client.get_cloud_start_receipt()
    assert receipt.thread_id is None
    assert receipt.status == ("unobserved" if not lines[-1].endswith("\n") else "invalid")
    assert client.get_last_session_id() is None


def test_real_fresh_and_cumulative_resume_controls(manager, client, repo, tmp_path, monkeypatch, cumulative_responses):  # noqa: F811
    first, second = cumulative_responses
    receipts = []
    for index, answer in enumerate([first, second]):
        _plan(tmp_path, monkeypatch, [_line({"type": "thread.started", "thread_id": S1}), _line(START), _line({**_message(answer), "item": {"id": "msg_0", "type": "agent_message", "text": answer}}), _line({**DONE, "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}})])
        if index:
            assert manager.authorize_retained_local_session_reuse(S1).allowed
            assert manager.continue_session(S1, "extend") == SUMMARY
        else:
            assert manager._run_llm_cli("edit") == SUMMARY
        receipts.append(client.get_cloud_start_receipt())
        assert receipts[-1].thread_id == S1
        assert receipts[-1].status == "observed"
        assert client.get_last_session_id() == S1
    assert (repo / "tracked").read_text() == "second\n"
    assert (repo / "new file").read_bytes() == b"\x00second\xff"
    assert (repo / "second file").read_text() == "second turn addition\n"
    assert receipts[0].identity.invocation_id == receipts[1].identity.invocation_id
    assert receipts[0].identity.execution_id != receipts[1].identity.execution_id
    assert receipts[1].identity.requested_thread == S1
    _plan(tmp_path, monkeypatch, [], exit=4)
    with pytest.raises(RuntimeError, match="No Cloud thread UUID observed"):
        manager._run_llm_cli("unrelated read", is_noedit=True)
    assert client.get_cloud_start_receipt().thread_id is None
    store = CloudProgressStore()
    assert all(store.read(r.identity.execution_id) == r for r in receipts)


def test_exact_identity_and_owner_fencing_and_chunk_framing(tmp_path):
    jobs, job = _managed_job(tmp_path)
    store = CloudProgressStore.for_job_store(jobs)
    identity = CloudInvocationIdentity("execution", "invocation", "workspace", job.job_id, job.repository, job.target_number, job.execution_incarnation, job.runner_owner)
    observer = CloudStartObserver(store, identity)
    event = _line({"type": "thread.started", "thread_id": S1}).encode()
    observer(event[:-1])
    assert store.read("execution").thread_id is None
    observer(event[-1:])
    accepted = store.read("execution")
    assert accepted.thread_id == S1
    with pytest.raises(sqlite3.IntegrityError):
        store.begin(identity)
    with pytest.raises(RuntimeError, match="different invocation"):
        store.record(replace(identity, invocation_id="another"), S2, "observed")
    with pytest.raises(RuntimeError, match="running job owner"):
        store.record(replace(identity, execution_incarnation="another"), S2, "observed")
    assert store.read("execution") == accepted
    assert store.read("another") is None
    resumed = replace(identity, execution_id="resume", requested_thread=S1)
    CloudStartObserver(store, resumed)(_line({"type": "thread.started", "thread_id": S2}).encode())
    assert store.read("resume").status == "invalid"
    assert store.read("resume").thread_id is None
    assert store.read("execution") == accepted


@pytest.mark.parametrize("failure", ["nonzero", "signal", "timeout"])
def test_standalone_live_subprocess_receipt(client, repo, tmp_path, monkeypatch, failure):  # noqa: F811
    """Exercise the unsupervised transport too; not confinement certification."""
    _plan(tmp_path, monkeypatch, [_line({"type": "thread.started", "thread_id": S1})], wait=True, exit=7, signal=failure == "signal")
    client.timeout = 3 if failure == "timeout" else 20
    jobs, job = _managed_job(tmp_path)
    with isolated_local_llm_worktree(repo, is_noedit=True), bind_muse_job_observation(jobs, job, job.runner_owner), ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(contextvars.copy_context().run, client._run_llm_cli, "read", True)
        receipt = _read_while_alive(jobs.path)
        workspace = Path(receipt["identity"]["workspace"])
        assert not future.done()
        assert receipt["thread_id"] == S1
        assert receipt["identity"]["execution_incarnation"] == job.execution_incarnation
        if failure != "timeout":
            (workspace / ".agent-tmp/cloud-control/release").touch()
        with pytest.raises(RuntimeError, match="created or attached"):
            future.result(timeout=10)
    assert client.get_last_session_id() is None
    assert CloudProgressStore(jobs.path).read(receipt["identity"]["execution_id"]).thread_id == S1
    assert (repo / "tracked").read_text() == "before\n"


def test_supervisor_stdout_reader_observes_before_eof(tmp_path):
    """Test the supervisor's real byte reader without installing host policies."""
    from auto_coder.invocation_process_supervisor import InvocationProcessSupervisor, _OutputCapture

    store = CloudProgressStore(tmp_path / "receipts.sqlite3")
    observer = CloudStartObserver(store, CloudInvocationIdentity("execution", "invocation"))
    read_fd, write_fd = os.pipe()
    reader = InvocationProcessSupervisor._start_reader(os.fdopen(read_fd, "rb"), _OutputCapture(None), observer)
    try:
        os.write(write_fd, _line({"type": "thread.started", "thread_id": S1}).encode())
        deadline = time.monotonic() + 3
        while store.read("execution").thread_id is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert reader.is_alive()
        assert CloudProgressStore(store.path).read("execution").thread_id == S1
    finally:
        os.close(write_fd)
        reader.join(timeout=3)
    assert not reader.is_alive()


def test_standalone_official_completed_shape_and_fresh_failure(client, tmp_path, monkeypatch):  # noqa: F811
    _plan(
        tmp_path,
        monkeypatch,
        [
            _line({"type": "thread.started", "thread_id": S1}),
            _line(START),
            _line({"type": "item.completed", "item": {"id": "msg_0", "type": "agent_message", "text": "answer"}}),
            _line({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}}),
        ],
    )
    assert client._run_llm_cli("read", is_noedit=True) == "answer"
    assert client.get_last_session_id() == S1
    previous = client.get_cloud_start_receipt()
    assert previous.thread_id == S1
    _plan(tmp_path, monkeypatch, [], exit=2)
    with pytest.raises(RuntimeError, match="exit 2.*No Cloud thread UUID observed"):
        client._run_llm_cli("fresh", is_noedit=True)
    current = client.get_cloud_start_receipt()
    assert current.thread_id is None
    assert current.identity.execution_id != previous.identity.execution_id
    assert client.get_last_session_id() is None
    assert CloudProgressStore().read(previous.identity.execution_id) == previous


@pytest.mark.parametrize("exit_code", [0, 7])
def test_persistence_failure_refuses_success_and_preserves_process_failure(client, tmp_path, monkeypatch, exit_code):  # noqa: F811
    _plan(tmp_path, monkeypatch, [_line({"type": "thread.started", "thread_id": S1}), _line(_message("answer")), _line(DONE)], exit=exit_code)

    def unavailable(*args):
        raise OSError("offline storage failure")

    monkeypatch.setattr(CloudProgressStore, "record", unavailable)
    with pytest.raises(RuntimeError, match="could not be validated or persisted" if exit_code == 0 else "exit 7") as failure:
        client._run_llm_cli("read", is_noedit=True)
    assert "receipt unavailable" in str(failure.value)
    assert client.get_last_session_id() is None


def test_receipt_does_not_limit_existing_large_final_message(tmp_path):
    store = CloudProgressStore(tmp_path / "receipts.sqlite3")
    observer = CloudStartObserver(store, CloudInvocationIdentity("execution", "invocation"))
    observer(_line({"type": "thread.started", "thread_id": S1}).encode())
    message = _line(_message("x" * (1024 * 1024 + 1))).encode()
    for offset in range(0, len(message), 65536):
        observer(message[offset : offset + 65536])
    assert not observer.invalid
    assert not observer.error
    assert store.read("execution").thread_id == S1


def test_stderr_thread_is_not_start_evidence(client, tmp_path, monkeypatch):  # noqa: F811
    _plan(tmp_path, monkeypatch, [], exit=4, stderr=[_line({"type": "thread.started", "thread_id": S1})])
    with pytest.raises(RuntimeError, match="No Cloud thread UUID observed"):
        client._run_llm_cli("read", is_noedit=True)
    assert client.get_cloud_start_receipt().status == "unobserved"
    assert client.get_cloud_start_receipt().thread_id is None


def test_preentry_resume_refusal_cannot_borrow_previous_receipt(client, tmp_path, monkeypatch):  # noqa: F811
    from auto_coder.local_session_continuation import LocalContinuationError

    _plan(tmp_path, monkeypatch, [_line({"type": "thread.started", "thread_id": S1}), _line(_message("answer")), _line(DONE)])
    assert client._run_llm_cli("read", is_noedit=True) == "answer"
    receipt = client.get_cloud_start_receipt()
    with pytest.raises(LocalContinuationError, match="retained"):
        client.continue_session(S1, "continue", is_noedit=True)
    assert client.get_cloud_start_receipt() is None
    assert CloudProgressStore().read(receipt.identity.execution_id) == receipt


def test_protocol_and_prompt_are_not_logged(client, tmp_path, monkeypatch):  # noqa: F811
    from auto_coder.codex_exec_cloud_client import logger

    _plan(tmp_path, monkeypatch, [_line({"type": "thread.started", "thread_id": S1}), _line(_message("PRIVATE_PROTOCOL_PAYLOAD")), _line(DONE)])
    logs = []
    sink = logger.add(logs.append, level="INFO")
    try:
        assert client._run_llm_cli("PRIVATE_PROMPT_PAYLOAD", is_noedit=True) == "PRIVATE_PROTOCOL_PAYLOAD"
    finally:
        logger.remove(sink)
    assert "PRIVATE_PROTOCOL_PAYLOAD" not in "".join(logs)
    assert "PRIVATE_PROMPT_PAYLOAD" not in "".join(logs)
    assert '"thread.started"' not in "".join(logs)
