"""Tests for automatic issue closing when PR is merged."""

from unittest.mock import Mock, patch

import pytest

from src.auto_coder.automation_config import AutomationConfig
from src.auto_coder.issue_context import extract_linked_issues_from_pr_body
from src.auto_coder.pr_processor import _close_linked_issues, _finalize_merge_success, _merge_pr
from src.auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.pr_automation_fakes import install_pr_history


@pytest.fixture(autouse=True)
def isolated_closure_store(tmp_path, monkeypatch):
    from src.auto_coder.linked_issue_closure import LinkedIssueClosureStore

    store = LinkedIssueClosureStore(tmp_path / "linked-issue-closure.db")
    monkeypatch.setattr("src.auto_coder.linked_issue_closure.LinkedIssueClosureStore", lambda: store)
    return store


class TestExtractLinkedIssues:
    """Test extraction of linked issues from PR body."""

    def test_extract_closes_keyword(self):
        """Test extraction with 'closes' keyword."""
        pr_body = "This PR closes #123"
        result = extract_linked_issues_from_pr_body(pr_body)
        assert result == [123]

    def test_extract_fixes_keyword(self):
        """Test extraction with 'fixes' keyword."""
        pr_body = "This PR fixes #456"
        result = extract_linked_issues_from_pr_body(pr_body)
        assert result == [456]

    def test_extract_resolves_keyword(self):
        """Test extraction with 'resolves' keyword."""
        pr_body = "This PR resolves #789"
        result = extract_linked_issues_from_pr_body(pr_body)
        assert result == [789]

    def test_extract_multiple_keywords(self):
        """Test extraction with multiple keywords."""
        pr_body = "This PR closes #123 and fixes #456"
        result = extract_linked_issues_from_pr_body(pr_body)
        assert result == [123, 456]

    def test_extract_case_insensitive(self):
        """Test extraction is case insensitive."""
        pr_body = "This PR Closes #123 and FIXES #456"
        result = extract_linked_issues_from_pr_body(pr_body)
        assert result == [123, 456]

    def test_extract_all_keyword_variants(self):
        """Test all supported keyword variants."""
        pr_body = """
        close #1
        closes #2
        closed #3
        fix #4
        fixes #5
        fixed #6
        resolve #7
        resolves #8
        resolved #9
        relates to #10
        related to #11
        """
        result = extract_linked_issues_from_pr_body(pr_body)
        assert result == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]

    def test_extract_relates_to_keyword(self):
        """Test extraction with 'relates to' keyword (e.g. from Claude Code PR)."""
        pr_body = "- Relates to #5032 (leaving it open per the task instructions)"
        result = extract_linked_issues_from_pr_body(pr_body)
        assert result == [5032]

    def test_extract_with_cross_repo_reference(self):
        """Test extraction with cross-repo reference (owner/repo#123)."""
        pr_body = "This PR closes owner/repo#123"
        result = extract_linked_issues_from_pr_body(pr_body)
        # We extract the issue number even for cross-repo references
        assert result == [123]

    def test_extract_removes_duplicates(self):
        """Test that duplicate issue numbers are removed."""
        pr_body = "This PR closes #123 and fixes #123"
        result = extract_linked_issues_from_pr_body(pr_body)
        assert result == [123]

    def test_extract_empty_body(self):
        """Test extraction with empty body."""
        result = extract_linked_issues_from_pr_body("")
        assert result == []

    def test_extract_none_body(self):
        """Test extraction with None body."""
        result = extract_linked_issues_from_pr_body(None)
        assert result == []

    def test_extract_no_keywords(self):
        """Test extraction with no keywords."""
        pr_body = "This is a regular PR description without any issue links"
        result = extract_linked_issues_from_pr_body(pr_body)
        assert result == []

    def test_extract_preserves_order(self):
        """Test that issue order is preserved."""
        pr_body = "Closes #789, fixes #123, resolves #456"
        result = extract_linked_issues_from_pr_body(pr_body)
        assert result == [789, 123, 456]


class TestCloseLinkedIssues:
    """Test closing of linked issues."""

    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_close_single_issue(self, mock_github_client, mock_get_ghapi_client):
        """Test closing a single linked issue."""
        # Mock API
        mock_api = Mock()
        mock_get_ghapi_client.return_value = mock_api
        mock_github_client.get_instance.return_value.token = "token"
        mock_github_client.get_instance.return_value.api_for.return_value = mock_api
        mock_api.issues.create_comment.return_value = {"id": 1001}

        # Mock PR body retrieval
        mock_api.pulls.get.return_value = {"body": "Closes #123", "merge_commit_sha": "a" * 40, "merged": True}

        _close_linked_issues("test/repo", 456, confirmed_merge_commit_sha="a" * 40)

        # Verify PR view
        mock_api.pulls.get.assert_called_once_with("test", "repo", 456)

        # Verify issue comment and close
        mock_api.issues.create_comment.assert_called_once_with("test", "repo", 123, body="Closed by PR #456")
        mock_api.issues.update.assert_called_once_with("test", "repo", 123, state="closed")

    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_close_multiple_issues(self, mock_github_client, mock_get_ghapi_client):
        """Test closing multiple linked issues."""
        mock_api = Mock()
        mock_get_ghapi_client.return_value = mock_api
        mock_github_client.get_instance.return_value.token = "token"
        mock_github_client.get_instance.return_value.api_for.return_value = mock_api
        mock_api.issues.create_comment.return_value = {"id": 1001}

        # Mock PR body
        mock_api.pulls.get.return_value = {"body": "Closes #123 and fixes #456", "merge_commit_sha": "b" * 40, "merged": True}

        _close_linked_issues("test/repo", 789, confirmed_merge_commit_sha="b" * 40)

        # Verify both issues were processed
        assert mock_api.issues.create_comment.call_count == 2
        assert mock_api.issues.update.call_count == 2

        # Verify calls for #123
        mock_api.issues.create_comment.assert_any_call("test", "repo", 123, body="Closed by PR #789")
        mock_api.issues.update.assert_any_call("test", "repo", 123, state="closed")

        # Verify calls for #456
        mock_api.issues.create_comment.assert_any_call("test", "repo", 456, body="Closed by PR #789")
        mock_api.issues.update.assert_any_call("test", "repo", 456, state="closed")

    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_no_linked_issues(self, mock_github_client, mock_get_ghapi_client):
        """Test when PR has no linked issues."""
        mock_api = Mock()
        mock_get_ghapi_client.return_value = mock_api
        mock_github_client.get_instance.return_value.token = "token"
        mock_github_client.get_instance.return_value.api_for.return_value = mock_api
        mock_api.issues.create_comment.return_value = {"id": 1001}

        mock_api.pulls.get.return_value = {"body": "Regular PR description", "merge_commit_sha": "c" * 40, "merged": True}

        _close_linked_issues("test/repo", 456, confirmed_merge_commit_sha="a" * 40)

        mock_api.issues.create_comment.assert_not_called()
        mock_api.issues.update.assert_not_called()

    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_pr_view_failure(self, mock_github_client, mock_get_ghapi_client):
        """Test when PR view fails."""
        mock_api = Mock()
        mock_get_ghapi_client.return_value = mock_api
        mock_github_client.get_instance.return_value.token = "token"
        mock_github_client.get_instance.return_value.api_for.return_value = mock_api
        mock_api.issues.create_comment.return_value = {"id": 1001}

        mock_api.pulls.get.side_effect = Exception("PR not found")

        # Should not raise exception
        _close_linked_issues("test/repo", 456, confirmed_merge_commit_sha="a" * 40)

        mock_api.issues.create_comment.assert_not_called()

    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_issue_close_failure(self, mock_github_client, mock_get_ghapi_client):
        """Test when issue close fails."""
        mock_api = Mock()
        mock_get_ghapi_client.return_value = mock_api
        mock_github_client.get_instance.return_value.token = "token"
        mock_github_client.get_instance.return_value.api_for.return_value = mock_api
        mock_api.issues.create_comment.return_value = {"id": 1001}

        mock_api.pulls.get.return_value = {"body": "Closes #123", "merge_commit_sha": "a" * 40, "merged": True}

        # Mock comment failure (should continue to try close)
        mock_api.issues.create_comment.side_effect = Exception("Comment failed")
        # Mock close failure
        mock_api.issues.update.side_effect = Exception("Close failed")

        # Should not raise exception
        _close_linked_issues("test/repo", 456, confirmed_merge_commit_sha="a" * 40)

        mock_api.issues.create_comment.assert_called_once()
        mock_api.issues.update.assert_called_once()

    @pytest.mark.parametrize(
        ("purpose", "members", "expected"),
        [
            (WorkflowPrPurpose.SPECIFICATION, (123, 456), ()),
            (WorkflowPrPurpose.CANCELLATION_CLEANUP, (123,), ()),
            (WorkflowPrPurpose.IMPLEMENTATION, (123,), (123,)),
        ],
    )
    def test_confirmed_managed_role_authorizes_exact_closure_set(self, tmp_path, purpose, members, expected):
        ledger = WorkflowPrBindingRepository("test/repo", tmp_path / "bindings.json")
        qualified_role = (
            {
                "implementation_repository": "test/repo",
                "specification_repository": "test/spec",
                "specification_branch": "main",
            }
            if purpose is WorkflowPrPurpose.IMPLEMENTATION
            else {
                "implementation_repository": "test/product",
                "specification_repository": "test/repo",
                "specification_branch": "main",
                "family_issue": 100 if len(members) > 1 else None,
            }
        )
        reserved = ledger.reserve(
            target_branch="main",
            head_repository="test/repo",
            head_ref="managed",
            purpose=purpose,
            members=members,
            publication_attempt=f"attempt-{purpose.value}",
            member_family_issues=(tuple((member, 100) for member in members) if purpose is WorkflowPrPurpose.SPECIFICATION and len(members) > 1 else ()),
            **qualified_role,
        )
        assert reserved.binding is not None
        assert (
            ledger.confirm(
                reserved.binding.binding_id,
                789,
                repository="test/repo",
                target_branch="main",
                head_repository="test/repo",
                head_ref="managed",
            ).binding
            is not None
        )
        api = Mock()
        api.pulls.get.return_value = {"body": "Closes #123 and fixes #456", "merge_commit_sha": "b" * 40, "merged": True}
        client = Mock()
        client.api_for.return_value = api

        with (
            patch("src.auto_coder.pr_processor.WorkflowPrBindingRepository", return_value=ledger),
            patch("src.auto_coder.pr_processor._confirmed_merge_commit_sha", return_value="b" * 40),
        ):
            assert _finalize_merge_success("test/repo", 789, "squash", client)

        closed = tuple(call.args[2] for call in api.issues.update.call_args_list)
        assert closed == expected


class TestMergePRWithIssueClosing:
    """Test that _merge_pr closes linked issues after successful merge."""

    @patch("src.auto_coder.pr_processor._close_linked_issues")
    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_merge_pr_closes_issues_without_mutating_historical_jules_session(self, mock_github_client, mock_get_ghapi_client, mock_get_ghapi_client_adapter, mock_close_issues, tmp_path):
        """A confirmed historical Jules merge never archives or restarts its session."""
        from src.auto_coder.merge_operation_state import MergeOperationStore

        config = AutomationConfig()
        config.MERGE_AUTO = False
        config.MERGE_METHOD = "--squash"

        mock_api = Mock()
        mock_get_ghapi_client.return_value = mock_api
        mock_get_ghapi_client_adapter.return_value = mock_api
        mock_github_client.get_instance.return_value.token = "token"
        mock_github_client.get_instance.return_value.api_for.return_value = mock_api
        mock_api.issues.create_comment.return_value = {"id": 1001}

        head_sha = "e" * 40
        install_pr_history(mock_github_client.get_instance.return_value, head_sha)
        mock_api.pulls.get.return_value = {
            "number": 123,
            "user": {"login": "google-labs-jules"},
            "body": "https://jules.google.com/session/historical-session",
            "head": {"sha": head_sha},
        }
        # Mock successful merge
        mock_api.pulls.merge.return_value = {"merged": True, "sha": "mergedsha"}

        store = MergeOperationStore(db_path=tmp_path / "merge_ops.db")
        with (
            patch("src.auto_coder.merge_operation_state.get_merge_operation_store", return_value=store),
            patch("src.auto_coder.pr_processor.get_speculative_jules_lifecycle", return_value=None),
        ):
            result = _merge_pr("test/repo", 123, {}, config)

        assert result is True
        mock_close_issues.assert_called_once_with("test/repo", 123, mock_github_client.get_instance.return_value, confirmed_merge_commit_sha="mergedsha")

    @patch("src.auto_coder.pr_processor._close_linked_issues")
    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_merge_pr_does_not_close_issues_on_failure(self, mock_github_client, mock_get_ghapi_client, mock_get_ghapi_client_adapter, mock_close_issues, tmp_path):
        """Test that failed merge does not trigger issue closing."""
        from src.auto_coder.merge_operation_state import MergeOperationStore

        config = AutomationConfig()
        config.MERGE_AUTO = False
        config.MERGE_METHOD = "--squash"

        mock_api = Mock()
        mock_get_ghapi_client.return_value = mock_api
        mock_get_ghapi_client_adapter.return_value = mock_api
        mock_github_client.get_instance.return_value.token = "token"
        mock_github_client.get_instance.return_value.api_for.return_value = mock_api
        mock_api.issues.create_comment.return_value = {"id": 1001}

        # Mock failed merge (API failure): a body-read failure is
        # indeterminate delivery, never a fabricated success.
        mock_api.pulls.merge.side_effect = Exception("Merge failed")

        # Not a conflict; a real head SHA is present.
        head_sha = "1" * 40
        install_pr_history(mock_github_client.get_instance.return_value, head_sha)
        mock_api.pulls.get.return_value = {"number": 123, "user": {"login": "some-developer"}, "head": {"sha": head_sha}, "mergeable": True}

        store = MergeOperationStore(db_path=tmp_path / "merge_ops.db")
        with patch("src.auto_coder.merge_operation_state.get_merge_operation_store", return_value=store):
            result = _merge_pr("test/repo", 123, {}, config)

        assert result is False
        mock_close_issues.assert_not_called()

    @patch("src.auto_coder.pr_processor._close_linked_issues")
    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_merge_pr_auto_merge_closes_issues(self, mock_github_client, mock_get_ghapi_client, mock_get_ghapi_client_adapter, mock_close_issues, tmp_path):
        """Test that auto-merge success triggers issue closing."""
        from src.auto_coder.merge_operation_state import MergeOperationStore

        config = AutomationConfig()
        config.MERGE_AUTO = True
        config.MERGE_METHOD = "--squash"

        mock_api = Mock()
        mock_get_ghapi_client.return_value = mock_api
        mock_get_ghapi_client_adapter.return_value = mock_api
        mock_github_client.get_instance.return_value.token = "token"
        mock_github_client.get_instance.return_value.api_for.return_value = mock_api
        mock_api.issues.create_comment.return_value = {"id": 1001}

        head_sha = "f" * 40
        install_pr_history(mock_github_client.get_instance.return_value, head_sha)
        mock_api.pulls.get.return_value = {"number": 123, "body": "<!-- auto-coder:local-llm -->", "user": {"login": "some-developer"}, "head": {"sha": head_sha}}
        # Mock successful merge (API handles it same as direct now)
        mock_api.pulls.merge.return_value = {"merged": True, "sha": "mergedsha"}

        store = MergeOperationStore(db_path=tmp_path / "merge_ops.db")
        with patch("src.auto_coder.merge_operation_state.get_merge_operation_store", return_value=store):
            result = _merge_pr("test/repo", 123, {}, config)

        assert result is True
        mock_close_issues.assert_called_once_with("test/repo", 123, mock_github_client.get_instance.return_value, confirmed_merge_commit_sha="mergedsha")
