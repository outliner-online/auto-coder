"""Supported provider PR-to-Issue linking after Jules PR retirement."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.cloud_manager import CloudManager, CloudTaskBinding
from auto_coder.codex_pr_attribution import AttributionDisposition, AttributionResult
from auto_coder.pr_processor import PRIngressDecision, _link_supported_provider_pr_to_issue, process_pull_request
from tests.pr_automation_fakes import install_pr_history


def test_claude_binding_adds_issue_reference():
    github = MagicMock()
    github.get_repository.return_value.get_pull.return_value = MagicMock()
    pr = {"number": 17, "body": "https://claude.ai/code/session_supported", "user": {"login": "claude[bot]"}}
    with patch("auto_coder.pr_processor.CloudManager") as manager:
        manager.return_value.get_issues_by_session.return_value = [2898]
        manager.return_value.get_binding.return_value = CloudTaskBinding(provider="claude-routine", task_id="session_supported")
        assert _link_supported_provider_pr_to_issue("owner/repo", pr, github)
    assert "close #2898" in pr["body"]


def test_retired_url_does_not_enter_supported_linker():
    github = MagicMock()
    original = "Quoted: https://jules.google.com/session/legacy"
    pr = {"number": 18, "body": original, "user": {"login": "human"}}
    assert _link_supported_provider_pr_to_issue("owner/repo", pr, github)
    assert pr["body"] == original
    github.get_repository.assert_not_called()


def test_ordinary_ingress_does_not_attribute_schemeless_retired_url(tmp_path):
    repo_name = "owner/repo"
    manager = CloudManager(repo_name, cloud_file_path=tmp_path / "cloud.csv")
    manager.add_session(42, "session_legacy", provider="claude-routine")
    body = "> jules.google.com/session/session_legacy"
    pr = {
        "number": 142,
        "body": body,
        "user": {"login": "claude[bot]"},
        "head": {"ref": "claude/feature", "sha": "head"},
        "base": {"ref": "main", "sha": "base"},
        "state": "open",
        "labels": [],
        "changed_files": 1,
    }
    github = MagicMock()
    install_pr_history(github, "head")
    with (
        patch("auto_coder.pr_processor.evaluate_pr_ingress", return_value=PRIngressDecision()),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr", return_value=SimpleNamespace(closed=False, metadata_error=None, actions=(), authoritative_pr_data=pr)),
        patch("auto_coder.pr_processor._record_pr_attribution"),
        patch("auto_coder.pr_processor._link_codex_cloud_pr_to_issue", return_value=None),
        patch("auto_coder.pr_processor.CloudManager", return_value=manager),
        patch("auto_coder.pr_processor._close_empty_pr", return_value=SimpleNamespace(closed=True, actions=(), issue_numbers=())),
    ):
        process_pull_request(github, AutomationConfig(), repo_name, pr)
    assert pr["body"] == body
    assert "_provider_task_id" not in pr
    github.get_repository.return_value.get_pull.return_value.edit.assert_not_called()


def test_ordinary_ingress_keeps_codex_prose_out_of_claude_recovery():
    """Codex context is not reassigned to Claude, while a Claude URL recovers."""

    def process(body, issue_number):
        github = MagicMock()
        github._auth_provider = None
        github.search_issues_strict.return_value = [{"number": issue_number}]
        github.get_issue_strict.return_value = {"number": issue_number, "body": body}
        github.get_issue.return_value = {"number": issue_number, "body": body}
        install_pr_history(github, "head")
        pr = {
            "number": issue_number + 100,
            "title": "Claude implementation with provider context",
            "body": body,
            "state": "open",
            "labels": [],
            "user": {"login": "claude[bot]"},
            "head": {"ref": f"claude/issue-{issue_number}", "sha": "head"},
            "base": {"ref": "main", "sha": "base"},
            "changed_files": 1,
        }
        with (
            patch("auto_coder.pr_processor.evaluate_pr_ingress", return_value=PRIngressDecision()),
            patch(
                "auto_coder.pr_processor._reject_unsafe_codex_cloud_pr",
                return_value=SimpleNamespace(closed=False, metadata_error=None, actions=(), authoritative_pr_data=pr),
            ),
            patch("auto_coder.pr_processor._record_pr_attribution"),
            patch("auto_coder.pr_processor._link_codex_cloud_pr_to_issue", return_value=None),
            patch("auto_coder.pr_processor.CloudManager") as manager,
            patch(
                "auto_coder.pr_processor._close_empty_pr",
                return_value=SimpleNamespace(closed=True, actions=(), issue_numbers=()),
            ),
        ):
            manager.return_value.get_issues_by_session.return_value = []
            process_pull_request(github, AutomationConfig(), "owner/repo", pr)
        return github, pr

    codex_body = "Older context: https://chatgpt.com/remote/task_e_codex_history"
    codex_github, codex_pr = process(codex_body, 41)
    assert codex_pr["body"] == codex_body
    assert "_provider_task_id" not in codex_pr
    codex_github.search_issues_strict.assert_not_called()
    codex_github.get_repository.return_value.get_pull.return_value.edit.assert_not_called()

    codex_field = "Session ID: task_e_codex_history"
    field_github, field_pr = process(codex_field, 43)
    assert field_pr["body"] == codex_field
    assert "_provider_task_id" not in field_pr
    field_github.get_repository.return_value.get_pull.return_value.edit.assert_not_called()

    codex_url_field = "Session ID: https://chatgpt.com/remote/task_e_codex_history"
    url_github, url_pr = process(codex_url_field, 44)
    assert url_pr["body"] == codex_url_field
    assert "_provider_task_id" not in url_pr
    url_github.get_repository.return_value.get_pull.return_value.edit.assert_not_called()

    for issue_number, wrapped_codex_field in (
        (45, "Session ID: https://chatgpt.com/remote/task_e_codex_history/"),
        (46, "Session ID: [older Codex task](https://chatgpt.com/remote/task_e_codex_history)"),
    ):
        wrapped_github, wrapped_pr = process(wrapped_codex_field, issue_number)
        assert wrapped_pr["body"] == wrapped_codex_field
        assert "_provider_task_id" not in wrapped_pr
        wrapped_github.get_repository.return_value.get_pull.return_value.edit.assert_not_called()

    claude_body = "https://claude.ai/code/session_claude_recovery"
    claude_github, claude_pr = process(claude_body, 42)
    assert claude_pr["_provider_task_id"] == "session_claude_recovery"
    assert "close #42" in claude_pr["body"]
    claude_github.get_repository.return_value.get_pull.return_value.edit.assert_called_once()


@pytest.mark.parametrize(
    "attribution",
    [None, AttributionResult(AttributionDisposition.CONFLICT, boundary="incompatible qualifying accepted-task origins")],
    ids=["no-codex-attribution", "non-managed-codex-conflict"],
)
def test_ordinary_ingress_ignores_unrelated_retired_binding_ambiguity(tmp_path, attribution):
    """Retired ambiguity cannot veto a separately evidenced Claude session."""
    repo_name = "owner/repo"
    issue_number = 5314
    manager = CloudManager(repo_name, cloud_file_path=tmp_path / "cloud.csv")
    manager.add_session(7001, "legacy-42", provider="jules")
    manager.add_session(7002, "legacy-42", provider="jules")

    body = "Session ID: legacy-42\nhttps://claude.ai/code/session_Genuine"
    pr = {
        "number": 5414,
        "title": "Claude implementation after recovery",
        "body": body,
        "state": "open",
        "labels": [],
        "user": {"login": "claude[bot]"},
        "head": {"ref": "claude/issue-5314", "sha": "head"},
        "base": {"ref": "main", "sha": "base"},
        "changed_files": 1,
    }
    github = MagicMock()
    github._auth_provider = None
    github.search_issues_strict.side_effect = lambda query, **_kwargs: [{"number": issue_number}] if "session_Genuine" in query else []
    github.get_issue_strict.return_value = {"number": issue_number, "body": "Recovered Claude work"}
    github.get_issue_comments_strict.return_value = [{"body": "Claude Routine started\nSession ID: session_Genuine"}]
    github.get_issue.return_value = {"number": issue_number, "body": "Recovered Claude work"}
    install_pr_history(github, "head")

    with (
        patch("auto_coder.pr_processor.evaluate_pr_ingress", return_value=PRIngressDecision()),
        patch(
            "auto_coder.pr_processor._reject_unsafe_codex_cloud_pr",
            return_value=SimpleNamespace(closed=False, metadata_error=None, actions=(), authoritative_pr_data=pr),
        ),
        patch("auto_coder.pr_processor._record_pr_attribution", return_value=attribution),
        patch("auto_coder.pr_processor._link_codex_cloud_pr_to_issue", return_value=None),
        patch("auto_coder.pr_processor.CloudManager", return_value=manager),
        patch(
            "auto_coder.pr_processor._close_empty_pr",
            return_value=SimpleNamespace(closed=True, actions=(), issue_numbers=()),
        ),
    ):
        result = process_pull_request(github, AutomationConfig(), repo_name, pr)
    if attribution is not None:
        assert result.actions_taken == ["Deferred PR origin: incompatible qualifying accepted-task origins"]
        assert pr["body"] == body
        github.get_repository.return_value.get_pull.return_value.edit.assert_not_called()
        return

    assert pr["_provider_task_id"] == "session_Genuine"
    assert f"close #{issue_number}" in pr["body"]
    assert "close #7001" not in pr["body"]
    assert "close #7002" not in pr["body"]
    github.get_repository.return_value.get_pull.return_value.edit.assert_called_once()


def test_ordinary_ingress_does_not_link_issue_from_retired_url_token(tmp_path):
    manager = CloudManager("owner/repo", cloud_file_path=tmp_path / "cloud.csv")
    body = "Session ID: legacy-42"
    pr = {"number": 51, "body": body, "user": {"login": "claude[bot]"}, "head": {"ref": "claude/feature", "sha": "head"}, "base": {"ref": "main", "sha": "base"}, "state": "open", "labels": [], "changed_files": 1}
    github = MagicMock()
    github._auth_provider = None
    github.search_issues_strict.return_value = [{"number": 42}]
    github.get_issue_strict.return_value = {"number": 42, "body": "https://jules.google.com/session/legacy-42"}
    github.get_issue_comments_strict.return_value = []
    install_pr_history(github, "head")
    with (
        patch("auto_coder.pr_processor.evaluate_pr_ingress", return_value=PRIngressDecision()),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr", return_value=SimpleNamespace(closed=False, metadata_error=None, actions=(), authoritative_pr_data=pr)),
        patch("auto_coder.pr_processor._record_pr_attribution"),
        patch("auto_coder.pr_processor._link_codex_cloud_pr_to_issue", return_value=None),
        patch("auto_coder.pr_processor.CloudManager", return_value=manager),
        patch("auto_coder.pr_processor._close_empty_pr", return_value=SimpleNamespace(closed=True, actions=(), issue_numbers=())),
    ):
        process_pull_request(github, AutomationConfig(), "owner/repo", pr)
    assert pr["body"] == body
    assert "_provider_task_id" not in pr
    github.get_repository.return_value.get_pull.return_value.edit.assert_not_called()
