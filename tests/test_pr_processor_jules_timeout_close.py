"""Production regressions for retired Jules wait and timeout policy."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.pr_processor import process_pull_request
from auto_coder.speculative_jules_lifecycle import LifecycleDecision
from tests.ci_observation_fakes import authoritative_ci_status
from tests.pr_automation_fakes import install_pr_history


@pytest.mark.parametrize("ci_success", [True, False], ids=["green-control", "completed-failure"])
def test_old_wait_and_timeout_inputs_have_no_provider_or_retry_effects(ci_success):
    github = MagicMock()
    wait_comment = {
        "body": "🤖 Auto-Coder: CI checks failed. I've sent the error logs to the Jules session and requested a fix. Please wait for the updates.",
        "created_at": "2020-01-02T00:00:00Z",
    }
    github.get_pr_comments.return_value = [wait_comment]
    github.get_pr_commits.return_value = [{"commit": {"committer": {"date": "2020-01-01T12:00:00Z"}}}]
    pr = {
        "number": 4643,
        "title": "Historical provider output",
        "body": "https://jules.google.com/session/legacy\n\nCloses #4636",
        "created_at": "2020-01-01T00:00:00Z",
        "state": "open",
        "labels": [],
        "user": {"login": "google-labs-jules[bot]"},
        "head": {"ref": "issue-4636", "sha": "head"},
        "base": {"ref": "main", "sha": "base"},
        "changed_files": 1,
    }
    install_pr_history(github, "head")
    with (
        patch("auto_coder.pr_processor.evaluate_retired_jules_ingress", return_value=LifecycleDecision()),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr", return_value=SimpleNamespace(closed=False, metadata_error=None, actions=(), authoritative_pr_data=pr)),
        patch("auto_coder.pr_processor._link_codex_cloud_pr_to_issue", return_value=None),
        patch("auto_coder.pr_processor._close_empty_pr", return_value=SimpleNamespace(closed=False)),
        patch("auto_coder.pr_processor.LabelManager") as labels,
        patch(
            "auto_coder.pr_processor._check_github_actions_status",
            side_effect=authoritative_ci_status(success=ci_success, ids=[771]),
        ),
        patch("auto_coder.pr_processor._handle_pr_merge", return_value=[]) as ordinary,
        patch("auto_coder.pr_processor.increment_attempt") as increment,
    ):
        labels.return_value.__enter__.return_value = True
        result = process_pull_request(github, AutomationConfig(), "owner/repo", pr)
    ordinary.assert_called_once()
    github.close_pr.assert_not_called()
    github.add_comment_to_pr.assert_not_called()
    increment.assert_not_called()
    assert result.actions_taken == []


def test_recent_legacy_wait_and_quoted_url_do_not_block_ordinary_ingress():
    now = datetime.now(timezone.utc)
    github = MagicMock()
    github.get_pr_comments.return_value = [
        {
            "body": "🤖 Auto-Coder: CI checks failed. I've sent the error logs to the Jules session and requested a fix. Please wait for the updates.",
            "created_at": now.isoformat(),
        }
    ]
    github.get_pr_commits.return_value = [{"commit": {"committer": {"date": (now - timedelta(minutes=1)).isoformat()}}}]
    body = "> https://jules.google.com/session/session_legacy"
    pr = {
        "number": 4644,
        "title": "Ordinary change",
        "body": body,
        "state": "open",
        "labels": [],
        "user": {"login": "developer"},
        "head": {"ref": "feature", "sha": "head"},
        "base": {"ref": "main", "sha": "base"},
        "changed_files": 1,
    }
    install_pr_history(github, "head")
    with (
        patch("auto_coder.pr_processor.evaluate_retired_jules_ingress", return_value=LifecycleDecision()),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr", return_value=SimpleNamespace(closed=False, metadata_error=None, actions=(), authoritative_pr_data=pr)),
        patch("auto_coder.pr_processor._link_codex_cloud_pr_to_issue", return_value=None),
        patch("auto_coder.pr_processor._close_empty_pr", return_value=SimpleNamespace(closed=False)),
        patch("auto_coder.pr_processor.LabelManager") as labels,
        patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=False, ids=[771])),
        patch("auto_coder.pr_processor._handle_pr_merge", return_value=[]) as ordinary,
        patch("auto_coder.jules_client.JulesClient", side_effect=AssertionError("retired API accessed")),
    ):
        labels.return_value.__enter__.return_value = True
        process_pull_request(github, AutomationConfig(), "owner/repo", pr)
    ordinary.assert_called_once()
    assert pr["body"] == body
    github.get_repository.assert_not_called()


def test_aged_failed_ci_reaches_repair_gate_without_jules_send(tmp_path, monkeypatch):
    """The retired timeout input traverses the real failed-CI repair gate."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    github = MagicMock()
    github.get_pr_comments.return_value = [
        {
            "body": "🤖 Auto-Coder: CI checks failed. I've sent the error logs to the Jules session and requested a fix. Please wait for the updates.",
            "created_at": "2020-01-02T00:00:00Z",
        }
    ]
    github.get_pr_commits.return_value = [{"commit": {"committer": {"date": "2020-01-01T12:00:00Z"}}}]
    github.get_authenticated_controller_identity.return_value = None
    pr = {
        "number": 4645,
        "title": "Historical provider output",
        "body": "https://jules.google.com/session/legacy\n\nCloses #4636",
        "created_at": "2020-01-01T00:00:00Z",
        "state": "open",
        "labels": [],
        "user": {"login": "google-labs-jules[bot]"},
        "head": {"ref": "issue-4636", "sha": "head"},
        "base": {"ref": "main", "sha": "base"},
        "changed_files": 1,
    }
    install_pr_history(github, "head")
    failed_ci = authoritative_ci_status(success=False, ids=[772])
    with (
        patch("auto_coder.pr_processor.evaluate_retired_jules_ingress", return_value=LifecycleDecision()),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr", return_value=SimpleNamespace(closed=False, metadata_error=None, actions=(), authoritative_pr_data=pr)),
        patch("auto_coder.pr_processor._link_codex_cloud_pr_to_issue", return_value=None),
        patch("auto_coder.pr_processor._close_empty_pr", return_value=SimpleNamespace(closed=False)),
        patch("auto_coder.pr_processor.LabelManager") as labels,
        patch("auto_coder.pr_processor._check_github_actions_status", side_effect=failed_ci),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress"),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("auto_coder.jules_client.JulesClient") as jules_client,
        patch("auto_coder.pr_processor.increment_attempt") as increment,
    ):
        labels.return_value.__enter__.return_value = True
        result = process_pull_request(github, AutomationConfig(), "owner/repo", pr)

    assert "GitHub Actions checks failed for PR #4645: 1 failed" in result.actions_taken
    assert any("skipping fixes" in action for action in result.actions_taken)
    jules_client.assert_not_called()
    github.close_pr.assert_not_called()
    github.add_comment_to_pr.assert_not_called()
    increment.assert_not_called()
