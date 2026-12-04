"""Transport-boundary regressions for supported cloud prompt composition."""

from unittest.mock import MagicMock, patch

import pytest
import yaml

from auto_coder import prompt_loader
from auto_coder.claude_routine_client import ClaudeRoutineClient
from auto_coder.claude_usage_checker import ClaudeStrictUsageObservation
from auto_coder.codex_cloud_client import CodexCloudClient


@pytest.fixture
def configured_provider_prompts(tmp_path, monkeypatch):
    prompts = yaml.safe_load(prompt_loader.DEFAULT_PROMPTS_PATH.read_text(encoding="utf-8"))
    prompts["cloud_provider_instructions"] = {
        "claude-routine": {"initial": "CLAUDE-TRANSPORT-SENTINEL"},
        "codex-cloud": {"initial": "CODEX-TRANSPORT-SENTINEL"},
    }
    path = tmp_path / "prompts.yaml"
    path.write_text(yaml.safe_dump(prompts, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(prompt_loader, "DEFAULT_PROMPTS_PATH", path)
    monkeypatch.setattr("auto_coder.managed_prompts.Path.home", lambda: tmp_path)
    prompt_loader.clear_prompt_cache()
    yield
    prompt_loader.clear_prompt_cache()


def test_claude_new_task_composes_at_outgoing_http_transport(configured_provider_prompts):
    client = ClaudeRoutineClient()
    client.url = "https://example.test/routines/1"
    client.token = "token"
    with patch("auto_coder.claude_routine_client.check_claude_usage_or_raise"), patch.object(client.session, "post") as post:
        post.return_value = MagicMock(status_code=200, json=lambda: {"claude_code_session_id": "session-1"})
        client.start_task("original task", repo_name="owner/repo", base_branch="main")

    outgoing = post.call_args.kwargs["json"]["text"]
    assert outgoing.startswith("original task\n\n")
    assert outgoing.count("CLAUDE-TRANSPORT-SENTINEL") == 1
    assert "CODEX-TRANSPORT-SENTINEL" not in outgoing


def test_codex_new_task_composes_at_outgoing_cli_transport(configured_provider_prompts):
    client = CodexCloudClient()
    client.environment_id = "environment-1"
    with patch("auto_coder.codex_cloud_client.codex_cloud_quota_allows_task", return_value=True), patch("auto_coder.codex_cloud_client.CommandExecutor.run_command") as run_command:
        run_command.return_value = MagicMock(returncode=0, stdout="https://chatgpt.com/codex/tasks/task_e_transport1", stderr="")
        client.start_task("original task")

    outgoing = run_command.call_args.args[0][-1]
    assert outgoing.startswith("original task\n\n")
    assert outgoing.count("CODEX-TRANSPORT-SENTINEL") == 1
    assert "CLAUDE-TRANSPORT-SENTINEL" not in outgoing


def test_claude_followup_does_not_add_initial_instruction(configured_provider_prompts):
    client = ClaudeRoutineClient()
    with (
        patch("auto_coder.claude_routine_client.resolve_claude_oauth_token_non_inference", return_value="oauth"),
        patch(
            "auto_coder.claude_routine_client.observe_claude_usage_strict",
            return_value=ClaudeStrictUsageObservation(available=True, detail="eligible"),
        ),
        patch("auto_coder.claude_routine_client.CommandExecutor.run_command") as run_command,
    ):
        run_command.return_value = MagicMock(returncode=0, stdout="", stderr="")
        assert client.send_followup("session-1", "repair this PR") is True

    assert run_command.call_args.args[0][-1] == "repair this PR"


def test_codex_followup_does_not_add_initial_instruction(configured_provider_prompts):
    client = CodexCloudClient(repo_name="owner/repo")
    wham = MagicMock()
    wham.resolve_latest_assistant_turn.return_value = "turn-1"
    wham.send_follow_up.return_value = MagicMock(delivered=True, outcome=None)
    client.wham_client = wham

    assert client.send_followup("task_e_transport2", "repair this PR") is True
    assert wham.send_follow_up.call_args.kwargs["prompt"] == "repair this PR"
