from unittest.mock import MagicMock, Mock, patch

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.pr_processor import _create_pr_analysis_prompt


class TestPRPromptGeneration:
    @patch("auto_coder.pr_processor.get_commit_log")
    def test_adopted_contract_drives_pr_prompt(self, mock_get_commit_log, tmp_path, monkeypatch):
        from tests.fixtures.review_specification import ReviewSpecifications

        ReviewSpecifications(monkeypatch, tmp_path).adopt("test/repo", 100, 123, "## Requirements\nREQ-001: Successful logins return the expected account.")
        # Setup
        config = AutomationConfig()
        repo_name = "test/repo"
        pr_data = {
            "number": 100,
            "title": "Fix bug",
            "body": "This fixes #123",
            "user": {"login": "tester"},
            "state": "open",
            "labels": [],
        }
        pr_diff = "diff content"

        # Mock GitHubClient
        mock_client = Mock()

        # Mock Issue #123
        mock_issue = Mock()
        mock_issue.title = "Bug in login"
        mock_issue.body = "Login fails with 500 error"
        mock_client.get_issue.return_value = mock_issue

        # Mock Parent Issue #456 for #123
        mock_client.get_parent_issue_details.return_value = {"number": 456, "title": "Epic: Auth Refactor"}
        mock_client.get_parent_issue_body.return_value = "Refactor the entire auth system"

        # Mock get_commit_log to prevent git command execution
        mock_get_commit_log.return_value = "No commits"

        # Execute
        prompt = _create_pr_analysis_prompt(repo_name, pr_data, pr_diff, config, mock_client)

        # Assert
        assert "REQ-001: Successful logins return the expected account." in prompt
        assert "changes/123.md" in prompt
        assert "Login fails with 500 error" not in prompt
        assert "Refactor the entire auth system" not in prompt

    @patch("auto_coder.pr_processor.get_commit_log")
    def test_no_linked_issues(self, mock_get_commit_log):
        # Setup
        config = AutomationConfig()
        repo_name = "test/repo"
        pr_data = {
            "number": 101,
            "title": "Refactor",
            "body": "Just a refactor",
            "user": {"login": "tester"},
            "state": "open",
            "labels": [],
        }
        pr_diff = "diff content"

        mock_client = Mock()

        # Mock get_commit_log to prevent git command execution
        mock_get_commit_log.return_value = "No commits"

        # Execute
        prompt = _create_pr_analysis_prompt(repo_name, pr_data, pr_diff, config, mock_client)

        # Assert
        assert "Linked Issues Context:" not in prompt
