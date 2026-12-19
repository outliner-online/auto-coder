"""Offline native history and production adapter regressions."""

from dataclasses import dataclass, field, replace
from unittest.mock import MagicMock, Mock

import grpc
import pytest

from auto_coder import codex_exec_cloud_history as history
from auto_coder.execution_trace import EventKind, get_trace_collector
from auto_coder.invocation_process_supervisor import InvocationProcessSupervisor
from auto_coder.muse_background_observation import bind_muse_job_observation
from auto_coder.utils import CommandExecutor, CommandProcessObservation
from auto_coder.worktree_utils import isolated_local_llm_worktree
from tests.test_codex_exec_cloud_client import DONE, THREAD, THREAD_ID, _message, _result, _stream_results, client  # noqa: F401
from tests.test_codex_exec_cloud_continuation import SUMMARY, cumulative_responses, manager  # noqa: F401
from tests.test_codex_exec_cloud_edits import repo  # noqa: F401
from tests.test_codex_exec_cloud_progress import _bound_job, _line, _managed_job, _plan
from tests.test_invocation_process_supervisor import TestFilesystemPolicy as FixturePolicy

pytestmark = pytest.mark.usefixtures("_use_real_commands")
ERROR = "Error: app-server stream disconnected: Cloud stream ended. Reopen the conversation to reconnect."
FAILED = replace(_result(THREAD), success=False, returncode=1, stderr=ERROR)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    metadata = Mock(side_effect=PermissionError)
    monkeypatch.setattr(history, "_metadata", metadata)
    return metadata


@pytest.mark.parametrize("intermediate, stale", [(0, False), (201, False), (201, True)])
def test_supervised_patch(manager, repo, tmp_path, monkeypatch, cumulative_responses, intermediate, stale):  # noqa: F811
    manager._local_supervisor_factory = lambda: InvocationProcessSupervisor(filesystem_policy_factory=FixturePolicy)
    _plan(tmp_path, monkeypatch, [_line(THREAD)], stderr=[ERROR + "\n"], exit=1)
    run = Mock(wraps=CommandExecutor.run_command)
    monkeypatch.setattr(CommandExecutor, "run_command", run)
    channel = MagicMock()
    monkeypatch.setattr(grpc, "secure_channel", channel)
    monkeypatch.setattr(history, "_metadata", lambda: ())

    native = EncodedHistory()

    def history_rpc(path):
        prompt = run.call_args.kwargs["stdin_text"]
        assert "implement" in prompt
        if not native.rows:
            native.rows = _history_rows(prompt + " " if stale else prompt, cumulative_responses[0], intermediate)
        return native.unary_unary(path)

    rpc = channel.return_value.__enter__.return_value.unary_unary
    rpc.side_effect = history_rpc
    collector = get_trace_collector()
    task = "implement" + (" あ" * 50000 if intermediate else "")
    with collector.start_execution("owner/repo", "issue", 3237, origin="worker") as execution:
        if stale:
            with pytest.raises(RuntimeError, match="exit 1"):
                manager._run_llm_cli(task)
        else:
            assert manager._run_llm_cli(task) == SUMMARY
    snapshot = collector.get_snapshot(repository="owner/repo", item_type="issue", item_number=3237)
    events = [event for event in snapshot.events if event.execution_id == execution.scope.execution_id and event.stage_id == "llm.local-execution"]
    assert [event.kind for event in events] == [EventKind.STAGE_STARTED.value, EventKind.STAGE_RESULT.value]
    assert events[0].facts["backend_type"] == "codex-exec-cloud"
    assert events[0].facts["invocation_id"] == events[1].facts["invocation_id"]
    assert events[1].outcome == ("failed" if stale else "completed")
    assert (repo / "tracked").read_text() == ("before\n" if stale else "first\n")
    assert sum("--cloud" in call.args[0] for call in run.call_args_list) == 1
    assert task in next(call.kwargs["stdin_text"] for call in run.call_args_list if "--cloud" in call.args[0])
    assert channel.call_args.args[0] == "codex-cloud-backend.chatgpt.com:443"
    methods = ("ListTurns", "ListItems", "ListItems") if intermediate and not stale else ("ListTurns", "ListItems")
    assert [call.args[0] for call in rpc.call_args_list] == ["/oaiproto.codex_app_server_backend.ThreadService/" + name for name in methods]
    assert native.calls == [("ListTurns", THREAD_ID, "", "", 4, 2), ("ListItems", THREAD_ID, "new", "", 50, 1)] + ([("ListItems", THREAD_ID, "new", "", 50, 2)] if intermediate and not stale else [])


def _page(*rows, cursor=""):
    return history.Page.serialize(history.Page(data={"values": rows}, next_cursor=cursor))


def _entry(identity=None, **item):
    for kind, message in item.items():
        message["id"] = identity or kind
    return history.Entry.serialize(history.Entry(turn_id="new", item=item))


def _history_rows(prompt, answer, intermediate):
    user = _entry(user={"content": {"values": [{"text": {"text": prompt}}]}})
    steps = [_entry(identity=f"step-{index}", agent={"phase": {"commentary": 1}, "text": "intermediate, never final"}) for index in range(intermediate)]
    final = _entry(agent={"phase": {"final": 1}, "text": answer})
    return (user, *steps, final)


@pytest.mark.parametrize("case", ["match", "stale", "echo", "bad_phase", "wrong_turn", "in_progress", "unknown", "missing_page", "duplicate", "commentary"])
def test_resume(client, repo, monkeypatch, case):  # noqa: F811
    calls = []
    prompts = []
    responses = _stream_results(_result(THREAD, _message("first"), DONE), FAILED)

    def run(*args, **kwargs):
        prompts.append(kwargs["stdin_text"])
        return responses(*args, **kwargs)

    def read(method, body):
        calls.append(method)
        if method == "ListTurns":
            assert body == b"\x0a\x24" + THREAD_ID.encode() + b"\x18\x04\x20\x02"
            status = 9 if case == "unknown" else 4 if case == "in_progress" or len(calls) == 1 else 1
            return _page(b"\x22\x03new\x40" + bytes([status]), b"\x22\x03old\x40\x01")
        request = history.ItemsRequest.deserialize(body)
        assert (request.thread_id, request.turn_id, request.limit, request.cursor) == (THREAD_ID, "new", 50, "")
        if request.order == 1:
            text = prompts[0] if case in ("stale", "echo") else prompts[1]
            user = _entry(user={"content": {"values": [{"text": {"text": text}}]}})
            commentary = _entry(identity="commentary", agent={"phase": {"commentary": 1}, "text": prompts[1] if case == "echo" else "partial"})
            return _page(user, commentary, cursor="more")
        assert request.order == 2
        final = _entry(agent={"phase": {"final": 0 if case == "bad_phase" else 1}, "text": "second"})
        if case == "wrong_turn":
            final = final.replace(b"new", b"old")
        if case == "duplicate":
            return _page(final, final, cursor="earlier")
        if case == "commentary":
            return _page(_entry(agent={"text": "second"}), cursor="earlier")
        if case == "missing_page":
            # The terminal endpoint is missing; an earlier final cannot complete it.
            return _page(_entry(identity="latest", agent={"phase": {"commentary": 1}, "text": "partial"}), final, cursor="earlier")
        return _page(final, cursor="earlier")

    monkeypatch.setattr(CommandExecutor, "run_command", run)
    monkeypatch.setattr(history.time, "sleep", lambda _: None)
    monkeypatch.setattr(history, "recover", lambda *args: history._recover(read, *args))
    with isolated_local_llm_worktree(repo):
        assert client._run_llm_cli("same", is_noedit=True) == "first"
        assert not calls
        if case == "match":
            assert client.continue_session(THREAD_ID, "same", is_noedit=True) == "second"
        else:
            with pytest.raises(RuntimeError, match="exit 1"):
                client.continue_session(THREAD_ID, "same", is_noedit=True)
            assert client.get_last_session_id() is None
    assert len(prompts) == 2 and prompts[0].splitlines()[-1] != prompts[1].splitlines()[-1]
    if case in ("in_progress", "unknown"):
        assert calls == ["ListTurns"] * (3 if case == "in_progress" else 1)
    else:
        assert calls == ["ListTurns"] * 2 + ["ListItems"] * (1 if case in ("stale", "echo") else 2)


@pytest.mark.parametrize("case", ["auth", "denied", "unsettled", "wrong_thread", "other", "cannot_fix", "timeout", "incomplete", "no_uuid", "partial_line"])
def test_gates(client, repo, monkeypatch, offline, case):  # noqa: F811
    result = FAILED
    if case == "timeout":
        result = replace(result, process_observation=CommandProcessObservation(True, True, 1, "timed_out"))
    if case == "incomplete":
        result = replace(result, process_observation=CommandProcessObservation(True, False, 1, "completed"))
    if case == "no_uuid":
        result = replace(result, stdout="")
    if case == "partial_line":
        result = replace(result, stdout=result.stdout + '{"type":')
    if case == "unsettled":
        result = replace(result, direct_process_complete=False)
    if case == "other":
        result = replace(result, stderr="access denied")
    if case == "wrong_thread":
        result = replace(result, stdout=result.stdout + result.stdout.replace(THREAD_ID, "22222222-2222-4222-8222-222222222222"))
    if case == "denied":
        monkeypatch.setattr(history, "recover", Mock(side_effect=RuntimeError("private RPC detail")))
    if case == "cannot_fix":
        monkeypatch.setattr(history, "recover", Mock(return_value="CANNOT_FIX"))
    run = Mock(side_effect=_stream_results(result))
    monkeypatch.setattr(CommandExecutor, "run_command", run)
    with isolated_local_llm_worktree(repo):
        if case == "cannot_fix":
            assert client._run_llm_cli("edit") == "CANNOT_FIX"
        else:
            with pytest.raises(RuntimeError) as error:
                client._run_llm_cli("edit")
            assert "private RPC detail" not in str(error.value)
            assert client.get_last_session_id() is None
    assert (repo / "tracked").read_text() == "before\n"
    assert offline.call_count == int(case == "auth")
    run.assert_called_once()


@dataclass
class EncodedHistory:
    """Immutable chronological native rows, served at the actual RPC boundary."""

    rows: tuple[bytes, ...] = ()
    turns: bytes = b"\x22\x03new\x40\x01"
    case: str = "match"
    calls: list[tuple[str, str, str, str, int, int]] = field(default_factory=list)
    delivered: list[tuple[int, ...]] = field(default_factory=list)

    def unary_unary(self, path):
        prefix = "/oaiproto.codex_app_server_backend.ThreadService/"
        assert path.startswith(prefix)
        method = path.removeprefix(prefix)
        assert method in ("ListTurns", "ListItems")

        def read(body, *, metadata, timeout):
            assert metadata == () and timeout == 5
            if method == "ListTurns":
                request = history.TurnsRequest.deserialize(body)
                assert body == b"\x0a\x24" + THREAD_ID.encode() + b"\x18\x04\x20\x02"
                self.calls.append((method, request.thread_id, "", "", request.limit, request.order))
                if self.case == "turn_transport":
                    raise RuntimeError("controlled history transport failure")
                extra = [self.turns] if self.case == "duplicate_turn" else [b"\x22\x03old\x40\x01"] if self.case == "other_turn" else []
                return _page(self.turns, *extra, cursor="unread" if self.case == "turn_cursor" else "")
            request = history.ItemsRequest.deserialize(body)
            assert body == b"\x0a\x24" + THREAD_ID.encode() + b"\x12\x03new\x20\x32\x28" + bytes([request.order])
            self.calls.append((method, request.thread_id, request.turn_id, request.cursor, request.limit, request.order))
            assert request.thread_id == THREAD_ID and request.turn_id == "new"
            assert request.cursor == "" and request.limit == 50
            assert request.order in (1, 2)
            if self.case == "item_transport" or (self.case == "tail_transport" and request.order == 2):
                raise RuntimeError("controlled history transport failure")
            indices = tuple(range(len(self.rows)))
            if request.order == 2:
                indices = indices[::-1]
            selected = indices[: request.limit]
            self.delivered.append(selected)
            rows = [self.rows[index] for index in selected]
            if request.order == 2 and self.case == "empty_tail":
                rows = []
            if request.order == 2 and self.case == "oversized_tail":
                rows.append(rows[-1])
            if request.order == 2 and self.case == "malformed_tail":
                rows[0] = b"\xff"
            if request.order == 2 and self.case == "inconsistent_overlap":
                entry = history.Entry.deserialize(rows[-1])
                entry.item.agent.text = "changed overlapping row"
                rows[-1] = history.Entry.serialize(entry)
            cursor = "unread" if len(indices) > request.limit else ""
            if request.order == 1 and self.case == "contradictory_cursor":
                cursor = "unread"
            if request.order == 2 and self.case == "incomplete_tail":
                cursor = ""
            return _page(*rows, cursor=cursor)

        return read


@pytest.mark.parametrize("intermediate", [0, 49, 50, 75, 98, 99, 149, 150, 151, 201, 1001])
def test_endpoint_recovery_through_disconnect(client, monkeypatch, intermediate):  # noqa: F811
    native = EncodedHistory()
    answer = "ACTION_SUMMARY: retained original answer\nexact Unicode content: あ\npatch body"
    submitted = []

    def run(*args, **kwargs):
        prompt = kwargs["stdin_text"]
        submitted.append(prompt)
        native.rows = _history_rows(prompt, answer, intermediate)
        return _stream_results(FAILED)(*args, **kwargs)

    channel = MagicMock()
    channel.return_value.__enter__.return_value = native
    monkeypatch.setattr(grpc, "secure_channel", channel)
    monkeypatch.setattr(history, "_metadata", lambda: ())
    runner = Mock(side_effect=run)
    monkeypatch.setattr(CommandExecutor, "run_command", runner)
    task = "あ$" * 50000 if intermediate == 201 else "read original content"
    assert client._run_llm_cli(task, is_noedit=True) == answer
    assert task in submitted[0]
    assert client.get_last_session_id() == THREAD_ID
    assert client.get_cloud_start_receipt().thread_id == THREAD_ID
    runner.assert_called_once()
    assert "auto-coder-invocation:" in submitted[0]
    assert native.calls == [("ListTurns", THREAD_ID, "", "", 4, 2), ("ListItems", THREAD_ID, "new", "", 50, 1)] + ([("ListItems", THREAD_ID, "new", "", 50, 2)] if intermediate + 2 > 50 else [])
    assert native.delivered[0] == tuple(range(min(intermediate + 2, 50)))
    if intermediate + 2 > 50:
        assert native.delivered[1] == tuple(range(intermediate + 1, intermediate - 49, -1))
    if intermediate > 150:
        assert set(range(50, intermediate - 48)).isdisjoint(index for page in native.delivered for index in page)
    assert channel.call_args.args[0] == "codex-cloud-backend.chatgpt.com:443"
    assert ("grpc.enable_retries", 0) in channel.call_args.kwargs["options"]


@pytest.mark.parametrize(
    "case",
    [
        "wrong_prompt",
        "similar_prompt",
        "long_mismatch",
        "wrong_turn",
        "failed",
        "running",
        "turn_error",
        "duplicate_turn",
        "other_turn",
        "turn_cursor",
        "commentary",
        "missing_final",
        "duplicate_final",
        "distinct_final",
        "prefix_final",
        "missing_input",
        "foreign_prefix",
        "duplicate_user",
        "blank_final",
        "bad_phase",
        "missing_id",
        "terminal_commentary",
        "empty_tail",
        "oversized_tail",
        "malformed_tail",
        "incomplete_tail",
        "contradictory_cursor",
        "turn_transport",
        "item_transport",
        "tail_transport",
        "inconsistent_overlap",
    ],
)
def test_endpoint_evidence_fail_closed_at_disconnect(client, monkeypatch, case):  # noqa: F811
    native = EncodedHistory(case=case)

    def run(*args, **kwargs):
        prompt = kwargs["stdin_text"]
        if case == "wrong_prompt":
            prompt = "another attempt"
        if case == "long_mismatch":
            prompt = prompt.replace("あ$" * 50000, "あ$" * 49999 + "あ!")
        if case == "similar_prompt":
            prompt += " "
        user = _entry(user={"content": {"values": [{"text": {"text": prompt}}]}})
        final = _entry(agent={"phase": {"commentary" if case == "commentary" else "final": 0 if case == "bad_phase" else 1}, "text": " " if case == "blank_final" else "original final"})
        if case == "wrong_turn":
            final = final.replace(b"new", b"old")
        if case == "missing_id":
            entry = history.Entry.deserialize(final)
            entry.item.agent.id = ""
            final = history.Entry.serialize(entry)
        intermediate = 48 if case == "contradictory_cursor" else 60 if case == "inconsistent_overlap" else 201
        rows = [user] + [_entry(identity=f"step-{index}", agent={"phase": {"commentary": 1}, "text": "original final"}) for index in range(intermediate)]
        if case != "missing_final":
            rows.append(final)
        if case == "duplicate_final":
            rows.insert(-1, final)
        if case in ("distinct_final", "prefix_final"):
            rows.insert(1 if case == "prefix_final" else -1, _entry(identity="extra", agent={"phase": {"final": 1}, "text": "conflicting answer"}))
        if case == "missing_input":
            rows.pop(0)
        if case == "foreign_prefix":
            rows[1] = rows[1].replace(b"new", b"old")
        if case == "duplicate_user":
            rows.insert(-1, user)
        if case == "terminal_commentary":
            rows.append(_entry(identity="terminal", agent={"phase": {"commentary": 1}, "text": "original final"}))
        native.rows = tuple(rows)
        if case in ("failed", "running"):
            native.turns = b"\x22\x03new\x40" + bytes([3 if case == "failed" else 4])
        if case == "turn_error":
            native.turns += b"\x1a\x00"
        return _stream_results(FAILED)(*args, **kwargs)

    channel = MagicMock()
    channel.return_value.__enter__.return_value = native
    monkeypatch.setattr(grpc, "secure_channel", channel)
    monkeypatch.setattr(history, "_metadata", lambda: ())
    sleeps = Mock()
    monkeypatch.setattr(history.time, "sleep", sleeps)
    runner = Mock(side_effect=run)
    monkeypatch.setattr(CommandExecutor, "run_command", runner)
    with pytest.raises(RuntimeError, match="exit 1"):
        client._run_llm_cli("あ$" * 50000 if case == "long_mismatch" else "read original content", is_noedit=True)
    assert client.get_last_session_id() is None
    runner.assert_called_once()
    assert len(native.calls) <= 3
    if case == "running":
        assert native.calls == [("ListTurns", THREAD_ID, "", "", 4, 2)] * 3
        assert [call.args for call in sleeps.call_args_list] == [(5,), (15,)]
    else:
        sleeps.assert_not_called()
        if case in ("failed", "turn_error", "duplicate_turn", "other_turn", "turn_cursor", "turn_transport"):
            item_reads = 0
        elif case in ("item_transport", "wrong_prompt", "similar_prompt", "long_mismatch", "contradictory_cursor", "prefix_final", "missing_input", "foreign_prefix"):
            item_reads = 1
        else:
            item_reads = 2
        assert native.calls == [("ListTurns", THREAD_ID, "", "", 4, 2)] + [("ListItems", THREAD_ID, "new", "", 50, order) for order in range(1, item_reads + 1)]


def test_managed_push_disconnect_cannot_use_history(client, repo, tmp_path, monkeypatch, offline):  # noqa: F811
    store, job, remote = _bound_job(repo, tmp_path, monkeypatch)
    run = Mock(side_effect=_stream_results(FAILED))
    monkeypatch.setattr(CommandExecutor, "run_command", run)
    with isolated_local_llm_worktree(repo), bind_muse_job_observation(store, job, job.runner_owner):
        with pytest.raises(RuntimeError, match="exit 1"):
            client._run_llm_cli("implement")
    run.assert_called_once()
    assert run.call_args.args[0][4:6] == ["--env", "asenvcfg_example"]
    assert "Reserved new ref:" in run.call_args.kwargs["stdin_text"]
    assert not run.call_args.kwargs["stdout_observer"].allow_recovery
    offline.assert_not_called()
    assert client.get_last_session_id() is None
    assert (repo / "tracked").read_text() == "before\n"
    assert not (remote / "refs/heads/auto-coder").exists()


@pytest.mark.parametrize("when", ["before", "during"])
def test_disconnect_loses_managed_owner(client, tmp_path, monkeypatch, when):  # noqa: F811
    store, job = _managed_job(tmp_path)

    def revoke():
        with store._connect() as db:
            db.execute("UPDATE local_jobs SET runner_owner='replacement' WHERE job_id=?", (job.job_id,))

    def submit(*args, **kwargs):
        result = _stream_results(FAILED)(*args, **kwargs)
        if when == "before":
            revoke()
        return result

    def recover(*args):
        revoke()
        return "verified answer"

    run = Mock(side_effect=submit)
    lookup = Mock(side_effect=recover)
    monkeypatch.setattr(CommandExecutor, "run_command", run)
    monkeypatch.setattr(history, "recover", lookup)
    with bind_muse_job_observation(store, job, job.runner_owner):
        with pytest.raises(RuntimeError, match="exit 1"):
            client._run_llm_cli("read", is_noedit=True)
    run.assert_called_once()
    assert lookup.call_count == int(when == "during")
    assert client.get_last_session_id() is None


def test_changed_candidate_during_completion_check(client, monkeypatch):  # noqa: F811
    run = Mock(side_effect=_stream_results(FAILED))
    monkeypatch.setattr(CommandExecutor, "run_command", run)
    monkeypatch.setattr(history, "_metadata", lambda: ())
    channel = MagicMock()
    monkeypatch.setattr(grpc, "secure_channel", channel)
    rpc = channel.return_value.__enter__.return_value.unary_unary
    read = Mock(side_effect=[_page(b"\x22\x03new\x40\x04"), _page(b"\x22\x03old\x40\x01")])
    rpc.return_value = read
    with pytest.raises(RuntimeError, match="exit 1"):
        client._run_llm_cli("read", is_noedit=True)
    run.assert_called_once()
    assert [call.args[0] for call in rpc.call_args_list] == ["/oaiproto.codex_app_server_backend.ThreadService/ListTurns"] * 2
    assert [call.args[0] for call in read.call_args_list] == [b"\x0a\x24" + THREAD_ID.encode() + b"\x18\x04\x20\x02"] * 2
    assert client.get_last_session_id() is None
