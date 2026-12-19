"""Supported-provider correction acceptance and settlement regressions."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from auto_coder import pr_processor as processor
from auto_coder.pr_processor import CloudTaskOrigin, CloudTaskOriginResolution
from auto_coder.util.gh_cache import GitHubClient, PullRequestRepairMetadata, ReviewThread, ReviewThreadComment
from tests.pr_automation_fakes import install_pr_history

REPOSITORY = "owner/repo"
PR_NUMBER = 42
HEAD = "a" * 40
FINDING = "### Auto-Coder adversarial finding\n\nPreserve accepted correction evidence."


@pytest.mark.parametrize("provider_name", ["codex-cloud", "claude-routine"])
def test_provider_rechecks_controller_after_credential_preparation(tmp_path, monkeypatch, provider_name):
    """A changed controller history cannot authorize a native provider send."""
    from auto_coder.controller_identity_history import ControllerIdentityHistoryError, controller_authority_scope

    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    history = tmp_path / ".auto-coder" / "owner" / "repo" / "config.toml"
    history.parent.mkdir(parents=True)
    history.write_text('[github-controller-identity-history]\nprior_logins = ["previous"]\n')
    github = GitHubClient("token")

    class Accounts:
        def __init__(self, token):
            pass

        def __call__(self, path, **kwargs):
            if path == "/user":
                return {"login": "current", "id": 20}
            return {"login": "previous", "id": 10}

    monkeypatch.setattr("auto_coder.util.gh_cache.get_ghapi_client", Accounts)
    sends = []

    def change_authority():
        history.write_text("[github-controller-identity-history]\nprior_logins = []\n")
        return "provider-token"

    if provider_name == "codex-cloud":
        from auto_coder.codex_wham_client import CodexWhamClient

        provider = CodexWhamClient()
        monkeypatch.setattr(provider, "_get_headers", lambda: {"Authorization": change_authority()})
        monkeypatch.setattr("auto_coder.codex_wham_client.httpx.post", lambda *_args, **_kwargs: sends.append("post"))
        dispatch = lambda: provider.send_follow_up("task_e_fixture", "turn-fixture", "Repair")
    else:
        from auto_coder.claude_routine_client import ClaudeRoutineClient

        provider = ClaudeRoutineClient()
        monkeypatch.setattr("auto_coder.claude_routine_client.resolve_claude_oauth_token_non_inference", lambda *_: change_authority())
        monkeypatch.setattr("auto_coder.claude_routine_client.observe_claude_usage_strict", lambda *_args, **_kwargs: SimpleNamespace(available=True, insufficient=False))
        monkeypatch.setattr("auto_coder.claude_routine_client.CommandExecutor.run_command", lambda *_args, **_kwargs: sends.append("cli"))
        dispatch = lambda: provider.send_followup("session-fixture", "Repair")

    with pytest.raises(ControllerIdentityHistoryError):
        with controller_authority_scope(github, REPOSITORY):
            dispatch()
    assert sends == []


@pytest.mark.parametrize("provider_name", ["codex-cloud", "claude-routine"])
@pytest.mark.parametrize("boundary", ["record-acceptance", "after-serialization"])
@pytest.mark.parametrize("entrypoint", ["ordinary", "adversarial"])
def test_supported_correction_settles_after_authority_change_without_resend(tmp_path, monkeypatch, provider_name, boundary, entrypoint):
    """A provider acceptance survives stale authority and settles on reentry."""
    from auto_coder.pr_no_commit_recovery import NoCommitRecovery

    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    history = tmp_path / ".auto-coder" / "owner" / "repo" / "config.toml"
    history.parent.mkdir(parents=True)
    history.write_text('[github-app-auto-coder-controller]\napp_id = 77\n[github-controller-identity-history]\nprior_logins = ["previous"]\n')

    github = GitHubClient("current-token")
    install_pr_history(github, HEAD)
    thread = ReviewThread(
        id="PRRT_feedback",
        is_resolved=False,
        comments=[ReviewThreadComment(database_id=501, author_login="reviewer[bot]", author_id=90, body=FINDING)],
    )
    state_path = tmp_path / "feedback.json"
    sends: list[str] = []
    publications: list[str] = []

    class Accounts:
        def __init__(self, token):
            self.token = token

        def __call__(self, path, **kwargs):
            assert kwargs["headers"]["Cache-Control"] == "no-cache"
            if path == "/user":
                return {"login": "current", "id": 20}
            assert path == "/users/previous"
            return {"login": "previous", "id": 10}

    def conversation(method, url, **kwargs):
        assert method == "GET"
        assert url.endswith(f"/issues/{PR_NUMBER}/comments")
        return httpx.Response(200, json=[], request=httpx.Request("GET", url))

    monkeypatch.setattr("auto_coder.util.gh_cache.get_ghapi_client", Accounts)
    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", conversation)
    monkeypatch.setattr(
        github,
        "get_pull_request_repair_metadata_strict",
        lambda *_: PullRequestRepairMetadata(head_ref="feature", head_sha=HEAD, base_ref="main"),
    )
    monkeypatch.setattr(github, "get_pr_review_threads_strict", lambda *_: [thread])
    monkeypatch.setattr(github, "add_comment_to_pr", lambda _repo, _pr, body: publications.append(body))
    monkeypatch.setattr(processor, "_read_review_repair_routing_metadata", lambda *_: None)
    monkeypatch.setattr(processor, "_cloud_review_repair_state_path", lambda *_: state_path)

    if provider_name == "codex-cloud":
        from auto_coder.codex_cloud_client import CodexCloudClient
        from auto_coder.codex_wham_client import CodexWhamClient, WhamTurn

        task_id = "task_e_historyfixture"
        provider = CodexCloudClient(repo_name=REPOSITORY)
        provider.wham_client = CodexWhamClient()
        monkeypatch.setattr(provider.wham_client, "_get_headers", lambda: {"Authorization": "Bearer provider-token"})
        monkeypatch.setattr(
            provider.wham_client,
            "get_task_turns",
            lambda *_: [WhamTurn(id="assistant-turn", role="assistant", status="completed", created_at="1")],
        )
        monkeypatch.setattr(
            "auto_coder.codex_wham_client.httpx.post",
            lambda *_args, **_kwargs: sends.append("post") or SimpleNamespace(status_code=200),
        )
    else:
        from auto_coder.claude_routine_client import ClaudeRoutineClient

        task_id = "session-history-fixture"
        provider = ClaudeRoutineClient(repo_name=REPOSITORY)
        monkeypatch.setattr("auto_coder.claude_routine_client.resolve_claude_oauth_token_non_inference", lambda *_: "provider-token")
        monkeypatch.setattr(
            "auto_coder.claude_routine_client.observe_claude_usage_strict",
            lambda *_args, **_kwargs: SimpleNamespace(available=True, insufficient=False),
        )
        monkeypatch.setattr(
            "auto_coder.claude_routine_client.CommandExecutor.run_command",
            lambda *_args, **_kwargs: sends.append("cli") or SimpleNamespace(returncode=0, stderr="", stdout="accepted"),
        )
        monkeypatch.setattr(provider, "get_task", lambda *_: None)

    monkeypatch.setattr(
        processor,
        "_resolve_cloud_task_origin",
        lambda *_, review_route: CloudTaskOriginResolution(origin=CloudTaskOrigin(provider_name, task_id, provider, review_route=review_route)),
    )

    changed = False

    def change_authority():
        nonlocal changed
        if not changed:
            changed = True
            history.write_text("[github-app-auto-coder-controller]\napp_id = 77\n[github-controller-identity-history]\nprior_logins = []\n")

    if boundary == "record-acceptance":
        original_accept = NoCommitRecovery.record_acceptance

        def at_acceptance(store, *args, **kwargs):
            change_authority()
            return original_accept(store, *args, **kwargs)

        monkeypatch.setattr(NoCommitRecovery, "record_acceptance", at_acceptance)
    else:
        original_dump = json.dump

        def after_serialization(document, stream, *args, **kwargs):
            result = original_dump(document, stream, *args, **kwargs)
            if isinstance(document, dict) and document.get("no_commit_series"):
                change_authority()
            return result

        monkeypatch.setattr("auto_coder.pr_no_commit_recovery.json.dump", after_serialization)

    pr_data = {
        "number": PR_NUMBER,
        "state": "open",
        "body": "",
        "head": {"ref": "feature", "sha": HEAD},
        "base": {"ref": "main"},
        "user": {"login": "implementer"},
    }

    def invoke():
        if entrypoint == "ordinary":
            return processor._delegate_cloud_review_thread_repair(
                REPOSITORY,
                pr_data,
                github_client=github,
                unresolved_threads=(thread,),
            )
        return processor._send_adversarial_validation_feedback_to_cloud_task(
            REPOSITORY,
            pr_data,
            HEAD,
            "NEEDS_FIX\n" + FINDING,
            github,
            (FINDING,),
        )

    first = invoke()
    state = json.loads(state_path.read_text())
    assert sends == ["post" if provider_name == "codex-cloud" else "cli"]
    assert changed
    assert state["delivered_feedback"] == []
    assert state["observed_feedback"]
    assert set(state["observed_feedback"]).issubset(state["pending_feedback"])
    assert state["no_commit_series"] == {}
    assert not getattr(first, "delivered", False)
    assert publications == []

    invoke()
    settled = json.loads(state_path.read_text())
    identity = processor._review_feedback_identity(f"{REPOSITORY}#{PR_NUMBER}:{provider_name}:{task_id}:", thread, 0)
    assert sends == ["post" if provider_name == "codex-cloud" else "cli"]
    assert identity in settled["delivered_feedback"]
    assert settled["pending_feedback"] == []
    assert settled["observed_feedback"] == []
