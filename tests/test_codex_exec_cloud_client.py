"""Exercise the production exec adapter, including its actual prompt and Git origin."""

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from auto_coder.codex_exec_cloud_client import CodexExecCloudClient
from auto_coder.exceptions import LocalWriterSettlementError
from auto_coder.llm_backend_config import active_repo_context
from auto_coder.local_session_continuation import LocalContinuationError
from auto_coder.utils import CommandResult
from auto_coder.worktree_utils import WorkspaceHandoffError, bind_retained_local_workspace, get_current_local_workspace, isolated_local_llm_worktree
from tests.test_codex_exec_cloud_edits import _git, _patch, _response, repo  # noqa: F401

pytestmark = pytest.mark.usefixtures("_use_real_commands")
THREAD_ID = "11111111-1111-4111-8111-111111111111"
SECOND_THREAD_ID = "22222222-2222-4222-8222-222222222222"
THREAD = {"type": "thread.started", "thread_id": THREAD_ID}
START = {"type": "turn.started"}
DONE = {"type": "turn.completed"}


def _message(text):
    return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}


def _result(*events):
    return CommandResult(True, "".join(json.dumps(event) + "\n" for event in events), "diagnostic", 0, writer_settled=False, direct_process_complete=True)


def _stream_results(*results):
    responses = iter(results)

    def run(*args, **kwargs):
        result = next(responses)
        kwargs["stdout_observer"](result.stdout.encode("utf-8"))
        return result

    return run


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AUTOCODER_CODEX_CLI", '"/bin/other codex"')
    override = tmp_path / ".auto-coder/owner/repo/llm_config.toml"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text('[backends.hosted]\nbackend_type = "codex-exec-cloud"\nenvironment_id = "asenvcfg_example"\nmodel = "example"\ntimeout = 88\n')
    with active_repo_context("owner/repo"):
        yield CodexExecCloudClient("hosted")


def test_noedit_uses_cloud_stdin_and_last_answer_never_resumes(client):
    payload = "Only reply with the requested literal.\n" + "あ$" * 50000
    warning = {"type": "item.completed", "item": {"type": "error", "message": "model rerouted"}}
    tool = {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "wrong answer"}}
    client.use_noedit_options = True
    with patch(
        "auto_coder.codex_exec_cloud_client.CommandExecutor.run_command",
        side_effect=_stream_results(
            _result(THREAD, START, _message("partial"), warning, tool, _message("answer"), DONE),
            _result(dict(THREAD, thread_id=SECOND_THREAD_ID), _message("second"), DONE),
        ),
    ) as run:
        assert client._run_llm_cli(payload) == "answer"
        assert client.get_last_session_id() == THREAD_ID
        assert client._run_llm_cli("again") == "second"
        assert client.get_last_session_id() == SECOND_THREAD_ID
    assert run.call_count == 2
    for call in run.call_args_list:
        assert call.args[0] == ["/bin/other codex", "exec", "--cloud", "--json", "--env", "asenvcfg_example", "--model", "example", "-"]
        assert call.kwargs["timeout"] == 88
    assert payload in run.call_args_list[0].kwargs["stdin_text"]
    assert "<<<PATCH>>>" not in run.call_args_list[0].kwargs["stdin_text"]


@pytest.mark.parametrize(
    "result",
    [
        _result(THREAD, START),
        _result(THREAD, DONE),
        _result(THREAD, _message("partial")),
        _result(THREAD, _message("partial"), _message(" "), DONE),
        _result(THREAD, _message("text"), {"type": "turn.failed"}, DONE),
        _result(THREAD, {"type": "error"}, _message("text"), DONE),
        _result(THREAD, _message("text"), DONE, DONE),
        _result(THREAD, _message("text"), THREAD, DONE),
        _result(THREAD, START, START, _message("answer"), DONE),
        _result(_message("text"), DONE),
        _result(THREAD, "invalid", DONE),
        CommandResult(True, "bad json", "", 0),
        CommandResult(False, _result(THREAD, _message("text"), DONE).stdout, "denied", 0),
        CommandResult(False, _result(THREAD, _message("text"), DONE).stdout, "failed", 1),
    ],
)
def test_unconfirmed_response_cannot_reuse_previous_thread(client, result):
    with patch("auto_coder.codex_exec_cloud_client.CommandExecutor.run_command", side_effect=_stream_results(_result(THREAD, _message("first"), DONE), result)) as run:
        assert client._run_llm_cli("a", is_noedit=True) == "first"
        with pytest.raises(RuntimeError):
            client._run_llm_cli("b", is_noedit=True)
        assert run.call_count == 2
        assert client.get_last_session_id() is None


def test_unsettled_process_and_old_cli_are_not_retried(client):
    with patch("auto_coder.codex_exec_cloud_client.CommandExecutor.run_command", side_effect=[CommandResult(False, "", "timeout", -1, direct_process_complete=False), CommandResult(False, "", "error: unexpected argument '--cloud' found", 2)]) as run:
        with pytest.raises(LocalWriterSettlementError):
            client._run_llm_cli("a", is_noedit=True)
        with pytest.raises(RuntimeError, match="0.175.0"):
            client._run_llm_cli("b", is_noedit=True)
        assert run.call_count == 2


def test_edit_requires_private_workspace_and_rejects_legacy_options(client):
    with patch("auto_coder.codex_exec_cloud_client.CommandExecutor.run_command") as run:
        with pytest.raises(RuntimeError, match="isolated"):
            client._run_llm_cli("edit")
        client.set_extra_args(["resume", "--last"])
        with pytest.raises(ValueError, match="extra CLI"):
            client._run_llm_cli("read", is_noedit=True)
        run.assert_not_called()


def test_edit_uses_original_github_project_and_delivers_only_summary(client, repo, monkeypatch):  # noqa: F811
    client = CodexExecCloudClient()
    base = _git(repo, "rev-parse", "HEAD").strip()
    original = "git@github.com:example/team.git"
    _git(repo, "remote", "add", "origin", original)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "ac.test")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "kept")
    reply = _response(base, _patch(repo))
    with isolated_local_llm_worktree(repo) as directory:
        workspace = Path(directory)
        with patch("auto_coder.codex_exec_cloud_client.CommandExecutor.run_command", side_effect=_stream_results(_result(THREAD, START, _message(reply), DONE))) as run:
            assert client._run_llm_cli("edit task") == "ACTION_SUMMARY: Apply cloud edit"
        assert run.call_args.args[0] == ["/bin/other codex", "exec", "--cloud", "--json", "-"]
        submitted = run.call_args.kwargs["stdin_text"]
        assert base in submitted and "edit task" in submitted and "<<<PATCH>>>" in submitted
        env = {**os.environ, **run.call_args.kwargs["env_overrides"]}
        assert subprocess.check_output(["git", "remote", "get-url", "origin"], text=True, cwd=workspace, env=env).strip() == "https://github.com/example/team"
        assert _git(workspace, "remote", "get-url", "origin").strip() == str(repo)
        assert (repo / "tracked").read_text() == "before\n"
    assert _git(repo, "remote", "get-url", "origin").strip() == original
    assert (repo / "tracked").read_text() == "after\n"


def test_edit_rejects_missing_project_or_summary_only(client, repo):  # noqa: F811
    with isolated_local_llm_worktree(repo), patch("auto_coder.codex_exec_cloud_client.CommandExecutor.run_command", side_effect=_stream_results(_result(THREAD, _message("ACTION_SUMMARY: done"), DONE))) as run:
        with pytest.raises(ValueError, match="GitHub origin"):
            CodexExecCloudClient()._run_llm_cli("edit")
        run.assert_not_called()
        with pytest.raises(WorkspaceHandoffError):
            client._run_llm_cli("edit")
        assert client.get_last_session_id() is None
        assert run.call_count == 1
    assert not _git(repo, "status", "--porcelain")


def test_noedit_names_the_bound_revision_and_has_no_patch_channel(client, repo):  # noqa: F811
    base = _git(repo, "rev-parse", "HEAD").strip()
    with isolated_local_llm_worktree(repo, is_noedit=True), patch("auto_coder.codex_exec_cloud_client.CommandExecutor.run_command", side_effect=_stream_results(_result(THREAD, _message("read"), DONE))) as run:
        assert client._run_llm_cli("read task", is_noedit=True) == "read"
        request = run.call_args.kwargs["stdin_text"]
        assert base in request and "read task" in request and "<<<PATCH>>>" not in request
    assert not _git(repo, "status", "--porcelain")


def test_explicit_resume_uses_saved_cloud_settings_and_stdin(client, repo):  # noqa: F811
    prompt = "Continue the existing thread.\n" + "あ$" * 10000
    with (
        isolated_local_llm_worktree(repo, is_noedit=True),
        patch(
            "auto_coder.codex_exec_cloud_client.CommandExecutor.run_command",
            side_effect=_stream_results(_result(THREAD, _message("first"), DONE), _result(THREAD, _message("continued"), DONE)),
        ) as run,
    ):
        assert client._run_llm_cli("first", is_noedit=True) == "first"
        assert client.continue_session(THREAD_ID, prompt, is_noedit=True) == "continued"
        assert client.get_last_session_id() == THREAD_ID
        assert run.call_count == 2
        fresh, resumed = run.call_args_list
        assert "--env" in fresh.args[0] and "--model" in fresh.args[0]
        assert resumed.args[0] == ["/bin/other codex", "exec", "--cloud", "--json", "resume", THREAD_ID, "-"]
        assert resumed.kwargs["env_overrides"] == {}
        assert resumed.kwargs["timeout"] == 88
        assert prompt in resumed.kwargs["stdin_text"]
        assert "read-only request" in resumed.kwargs["stdin_text"]
        assert "<<<PATCH>>>" not in resumed.kwargs["stdin_text"]


def test_diagnostic_thread_without_retained_workspace_cannot_resume(client):
    with patch("auto_coder.codex_exec_cloud_client.CommandExecutor.run_command", side_effect=_stream_results(_result(THREAD, _message("answer"), DONE))) as run:
        assert client._run_llm_cli("read", is_noedit=True) == "answer"
        with pytest.raises(LocalContinuationError, match="retained"):
            client.continue_session(THREAD_ID, "continue", is_noedit=True)
        assert run.call_count == 1
        assert client.get_last_session_id() is None


@pytest.mark.parametrize("changed", ["invocation", "workspace", "base"])
def test_adapter_rejects_changed_retained_binding_before_provider(client, repo, changed):  # noqa: F811
    with patch("auto_coder.codex_exec_cloud_client.CommandExecutor.run_command", side_effect=_stream_results(_result(THREAD, _message("answer"), DONE))) as run:
        with isolated_local_llm_worktree(repo, is_noedit=True):
            assert client._run_llm_cli("read", is_noedit=True) == "answer"
            binding = get_current_local_workspace()
            assert binding is not None
            binding.ownership.retain_session()
        try:
            if changed == "invocation":
                stale = replace(binding, invocation_id="different-generation")
            elif changed == "workspace":
                stale = replace(binding, workspace=repo)
            else:
                stale = replace(binding, initial_commit="f" * 40)
            with bind_retained_local_workspace(stale, is_noedit=True):
                with pytest.raises(LocalContinuationError, match="does not match"):
                    client.continue_session(THREAD_ID, "continue", is_noedit=True)
            assert run.call_count == 1
            assert client.get_last_session_id() is None
        finally:
            binding.ownership.release_session()


@pytest.mark.parametrize(
    "failure",
    [
        _result(dict(THREAD, thread_id="other-thread"), _message("wrong thread"), DONE),
        _result(THREAD, _message("incomplete")),
        CommandResult(False, "", "resume rejected", 1, direct_process_complete=True),
        CommandResult(False, "", "timeout", -1, direct_process_complete=False),
    ],
    ids=["wrong-thread", "incomplete", "nonzero", "unsettled"],
)
def test_failed_resume_consumes_session_without_automatic_retransmission(client, repo, failure):  # noqa: F811
    with (
        isolated_local_llm_worktree(repo, is_noedit=True),
        patch(
            "auto_coder.codex_exec_cloud_client.CommandExecutor.run_command",
            side_effect=_stream_results(_result(THREAD, _message("first"), DONE), failure),
        ) as run,
    ):
        assert client._run_llm_cli("first", is_noedit=True) == "first"
        with pytest.raises(RuntimeError):
            client.continue_session(THREAD_ID, "continue", is_noedit=True)
        assert client.get_last_session_id() is None
        with pytest.raises(LocalContinuationError, match="retained"):
            client.continue_session(THREAD_ID, "retry", is_noedit=True)
        assert run.call_count == 2
        assert run.call_args.args[0] == ["/bin/other codex", "exec", "--cloud", "--json", "resume", THREAD_ID, "-"]
