"""
Tests for GitHub client functionality.
"""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import httpx
import pytest

from src.auto_coder.util.gh_cache import GitHubClient, PullRequestRepairMetadata, PullRequestRoutingMetadata


class AttrDict(dict):
    """Helper class to mock GhApi's AttrDict behavior."""

    def __getattr__(self, key):
        try:
            return self[key]
        except KeyError:
            raise AttributeError(key)

    def __setattr__(self, key, value):
        self[key] = value


class TestGitHubClient:
    """Test cases for GitHubClient class."""

    @pytest.mark.parametrize("record", [dict, AttrDict, SimpleNamespace])
    @pytest.mark.parametrize("repository", [None, "fork/repo"])
    def test_pr_details_preserve_only_native_repository_name(self, mock_github_token, record, repository):
        client = GitHubClient.get_instance(mock_github_token)
        head_repo = record(full_name=repository, id=7) if repository is not None else None
        pr = record(
            number=456,
            head=record(ref="feature", sha="abc", repo=head_repo),
            base=record(ref="main", sha="def", repo=record(full_name="test/repo", id=8)),
        )

        result = client.get_pr_details(pr)

        assert result["head"] == {"ref": "feature", "sha": "abc", "repo": {"full_name": repository}}
        assert result["base"] == {"ref": "main", "sha": "def", "repo": {"full_name": "test/repo"}}
        assert (result["head_branch"], result["head_sha"], result["base_branch"]) == ("feature", "abc", "main")

    def test_init(self, mock_github_token):
        """Test GitHubClient initialization."""
        client = GitHubClient.get_instance(mock_github_token)
        assert client.token == mock_github_token

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_get_authenticated_user_login(self, mock_get_client, mock_github_token):
        mock_api = Mock()
        mock_api.users.get_authenticated.return_value = AttrDict({"login": "auto-coder[bot]"})
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        assert client.get_authenticated_user_login() == "auto-coder[bot]"
        mock_api.users.get_authenticated.assert_called_once_with()

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_get_authenticated_user_login_rejects_missing_login(self, mock_get_client, mock_github_token):
        mock_api = Mock()
        mock_api.users.get_authenticated.return_value = AttrDict({})
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        with pytest.raises(RuntimeError, match="authenticated user's login"):
            client.get_authenticated_user_login()

    @patch("src.auto_coder.util.gh_cache.httpx.get")
    def test_get_pull_request_head_sha_strict_bypasses_cached_client(self, mock_get, mock_github_token):
        response = Mock()
        response.json.return_value = {"head": {"sha": "live-head-sha"}}
        mock_get.return_value = response
        client = GitHubClient.get_instance(mock_github_token)

        head_sha = client.get_pull_request_head_sha_strict("owner/repo", 42)

        assert head_sha == "live-head-sha"
        mock_get.assert_called_once_with(
            "https://api.github.com/repos/owner/repo/pulls/42",
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Authorization": f"Bearer {mock_github_token}",
            },
            follow_redirects=False,
            timeout=30,
        )
        response.raise_for_status.assert_called_once_with()

    @patch("src.auto_coder.util.gh_cache.httpx.get")
    def test_get_pull_request_head_sha_strict_rejects_missing_sha(self, mock_get, mock_github_token):
        response = Mock()
        response.json.return_value = {"head": {}}
        mock_get.return_value = response
        client = GitHubClient.get_instance(mock_github_token)

        with pytest.raises(RuntimeError, match="current head SHA"):
            client.get_pull_request_head_sha_strict("owner/repo", 42)

    @patch("src.auto_coder.util.gh_cache.httpx.get")
    def test_get_pull_request_repair_metadata_strict_returns_live_branches(self, mock_get, mock_github_token):
        response = Mock()
        response.json.return_value = {
            "head": {"ref": "live-repair-branch", "sha": "live-head-sha"},
            "base": {"ref": "main"},
        }
        mock_get.return_value = response
        client = GitHubClient.get_instance(mock_github_token)

        metadata = client.get_pull_request_repair_metadata_strict("owner/repo", 42)

        assert metadata == PullRequestRepairMetadata(
            head_ref="live-repair-branch",
            head_sha="live-head-sha",
            base_ref="main",
        )
        mock_get.assert_called_once_with(
            "https://api.github.com/repos/owner/repo/pulls/42",
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Authorization": f"Bearer {mock_github_token}",
            },
            follow_redirects=False,
            timeout=30,
        )
        response.raise_for_status.assert_called_once_with()

    @patch("src.auto_coder.util.gh_cache.httpx.get")
    def test_get_pull_request_repair_metadata_strict_rejects_partial_payload(self, mock_get, mock_github_token):
        response = Mock()
        response.json.return_value = {"head": {"ref": "branch", "sha": "sha"}, "base": {}}
        mock_get.return_value = response
        client = GitHubClient.get_instance(mock_github_token)

        with pytest.raises(RuntimeError, match="complete current repair metadata"):
            client.get_pull_request_repair_metadata_strict("owner/repo", 42)

    @patch("src.auto_coder.util.gh_cache.httpx.get")
    def test_get_pull_request_routing_metadata_strict_returns_live_identity(self, mock_get, mock_github_token):
        response = Mock()
        response.json.return_value = {
            "state": "open",
            "body": "<!-- auto-coder:local-llm -->",
            "head": {"ref": "issue-7", "sha": "live-sha", "repo": {"full_name": "owner/fork"}},
        }
        mock_get.return_value = response
        client = GitHubClient.get_instance(mock_github_token)

        metadata = client.get_pull_request_routing_metadata_strict("owner/repo", 42)

        assert metadata == PullRequestRoutingMetadata(
            api_origin="https://api.github.com",
            repository="owner/repo",
            number=42,
            state="open",
            body="<!-- auto-coder:local-llm -->",
            head_repository="owner/fork",
            head_ref="issue-7",
            head_sha="live-sha",
        )
        response.raise_for_status.assert_called_once_with()

    @patch("src.auto_coder.util.gh_cache.httpx.get")
    def test_get_pull_request_routing_metadata_strict_normalizes_null_body(self, mock_get, mock_github_token):
        response = Mock()
        response.json.return_value = {
            "state": "open",
            "body": None,
            "head": {"ref": "cloud-work", "sha": "live-sha", "repo": {"full_name": "owner/repo"}},
        }
        mock_get.return_value = response
        client = GitHubClient.get_instance(mock_github_token)

        metadata = client.get_pull_request_routing_metadata_strict("owner/repo", 42)

        assert metadata.body == ""
        assert metadata.head_ref == "cloud-work"

    def test_resolve_review_thread_rejects_wrong_returned_thread_id(self, mock_github_token):
        client = GitHubClient.get_instance(mock_github_token)
        response = {"data": {"resolveReviewThread": {"thread": {"id": "other-thread", "isResolved": True}}}}

        with patch.object(client, "graphql_query", return_value=response):
            with pytest.raises(RuntimeError, match="did not confirm review thread requested-thread"):
                client.resolve_review_thread("requested-thread")

    def test_resolve_review_thread_rejects_missing_returned_thread_id(self, mock_github_token):
        client = GitHubClient.get_instance(mock_github_token)
        response = {"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}

        with patch.object(client, "graphql_query", return_value=response):
            with pytest.raises(RuntimeError, match="did not confirm review thread requested-thread"):
                client.resolve_review_thread("requested-thread")

    def test_resolve_review_thread_rejects_missing_resolved_state(self, mock_github_token):
        client = GitHubClient.get_instance(mock_github_token)
        response = {"data": {"resolveReviewThread": {"thread": {"id": "requested-thread"}}}}

        with patch.object(client, "graphql_query", return_value=response):
            with pytest.raises(RuntimeError, match="did not confirm review thread requested-thread"):
                client.resolve_review_thread("requested-thread")

    def test_resolve_review_thread_rejects_false_resolved_state(self, mock_github_token):
        client = GitHubClient.get_instance(mock_github_token)
        response = {"data": {"resolveReviewThread": {"thread": {"id": "requested-thread", "isResolved": False}}}}

        with patch.object(client, "graphql_query", return_value=response):
            with pytest.raises(RuntimeError, match="did not confirm review thread requested-thread"):
                client.resolve_review_thread("requested-thread")

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_get_repository_success(self, mock_get_client, mock_github_token):
        """Test successful repository retrieval."""
        # Setup
        mock_api = Mock()
        mock_repo = AttrDict({"name": "repo", "owner": {"login": "test"}})
        mock_api.repos.get.return_value = mock_repo
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        # Execute
        result = client.get_repository("test/repo")

        # Assert
        assert result == mock_repo
        mock_api.repos.get.assert_called_once_with("test", "repo")

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_get_repository_failure(self, mock_get_client, mock_github_token):
        """Test repository retrieval failure."""
        # Setup
        mock_api = Mock()
        mock_api.repos.get.side_effect = Exception("Not Found")
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        # Execute & Assert
        with pytest.raises(Exception):
            client.get_repository("test/nonexistent")

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_get_open_issues_success(self, mock_get_client, mock_github_token):
        """Test successful open issues retrieval."""
        # Setup
        mock_api = Mock()

        # Issue 1 - Regular issue
        issue1 = AttrDict({"number": 1, "title": "Issue 1", "created_at": "2024-01-01T00:00:00Z"})

        # Issue 2 - Pull Request (should be filtered)
        issue2 = AttrDict({"number": 2, "title": "PR 1", "pull_request": {}, "created_at": "2024-01-02T00:00:00Z"})

        # Issue 3 - Regular issue
        issue3 = AttrDict({"number": 3, "title": "Issue 3", "created_at": "2024-01-03T00:00:00Z"})

        mock_api.issues.list_for_repo.return_value = [issue1, issue2, issue3]
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        # Execute
        result = client.get_open_issues("test/repo", limit=10)

        # Assert
        assert len(result) == 2
        assert issue1 in result
        assert issue3 in result
        assert issue2 not in result
        mock_api.issues.list_for_repo.assert_called_once_with("test", "repo", state="open", sort="created", direction="asc", per_page=10)

    @patch("src.auto_coder.util.gh_cache.get_caching_client")
    def test_get_open_pull_requests_success(self, mock_get_caching, mock_github_token):
        """Test successful open pull requests retrieval."""
        # Setup
        pr1 = {"number": 1, "title": "PR 1"}
        pr2 = {"number": 2, "title": "PR 2"}

        url = "https://api.github.com/repos/test/repo/pulls?state=open&sort=created&direction=asc&per_page=1"
        request = httpx.Request("GET", url)
        mock_response = httpx.Response(200, json=[pr1, pr2], request=request)
        mock_client = Mock()
        mock_client.request.return_value = mock_response
        mock_get_caching.return_value = mock_client

        client = GitHubClient.get_instance(mock_github_token)

        # Execute
        result = client.get_open_pull_requests("test/repo", limit=1)

        # Assert
        # Limit handled manually in python
        assert len(result) == 1
        assert result[0] == pr1
        args, kwargs = mock_client.request.call_args
        assert args[0] == "GET"
        assert args[1] == "https://api.github.com/repos/test/repo/pulls?state=open&sort=created&direction=asc&per_page=1"
        assert kwargs["headers"]["X-GitHub-Api-Version"] == "2022-11-28"

    @patch("src.auto_coder.util.gh_cache.get_caching_client")
    def test_get_open_pull_requests_follows_pagination(self, mock_get_caching, mock_github_token):
        first_url = "https://api.github.com/repos/test/repo/pulls?state=open&sort=created&direction=asc&per_page=100"
        second_url = f"{first_url}&page=2"
        first_response = httpx.Response(200, headers={"Link": f'<{second_url}>; rel="next"'}, json=[{"number": 1}], request=httpx.Request("GET", first_url))
        second_response = httpx.Response(200, json=[{"number": 108, "head": {"ref": "issue-100-work"}}], request=httpx.Request("GET", second_url))
        mock_client = Mock()
        mock_client.request.side_effect = [first_response, second_response]
        mock_get_caching.return_value = mock_client

        client = GitHubClient.get_instance(mock_github_token)

        assert client.get_open_pull_requests("test/repo") == [
            {"number": 1},
            {"number": 108, "head": {"ref": "issue-100-work"}},
        ]
        assert [call.args[1] for call in mock_client.request.call_args_list] == [first_url, second_url]

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_find_pr_by_head_branch_found(self, mock_get_client, mock_github_token):
        """Test finding PR by head branch when PR exists."""
        # Setup
        client = GitHubClient.get_instance(mock_github_token)

        # Mock open PRs
        pr1 = AttrDict({"number": 123, "title": "Feature", "head": AttrDict({"ref": "feature-branch"}), "base": AttrDict({"ref": "main"}), "state": "open", "body": "", "html_url": "url", "user": AttrDict({"login": "user"}), "created_at": "date", "updated_at": "date"})

        pr2 = AttrDict({"number": 456, "title": "Other", "head": AttrDict({"ref": "other"}), "base": AttrDict({"ref": "main"}), "state": "open"})

        # Mock get_open_pull_requests calls
        with patch.object(client, "get_open_pull_requests", return_value=[pr1, pr2]):

            # Execute
            result = client.find_pr_by_head_branch("test/repo", "feature-branch")

            # Assert
            assert result is not None
            assert result["number"] == 123
            assert result["head_branch"] == "feature-branch"

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_find_pr_by_head_branch_not_found(self, mock_get_client, mock_github_token):
        """Test finding PR by head branch when PR does not exist."""
        client = GitHubClient.get_instance(mock_github_token)

        with patch.object(client, "get_open_pull_requests", return_value=[]):
            result = client.find_pr_by_head_branch("test/repo", "non-existent")
            assert result is None

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_strict_head_lookup_includes_closed_prs_and_propagates_failure(self, mock_get_client, mock_github_token):
        client = GitHubClient.get_instance(mock_github_token)
        closed = AttrDict(
            {
                "number": 321,
                "title": "Retained attempt",
                "head": AttrDict({"ref": "issue-47"}),
                "base": AttrDict({"ref": "main"}),
                "state": "closed",
                "body": "Closes #47",
            }
        )
        mock_get_client.return_value.pulls.list.return_value = [closed]

        found = client.find_pr_by_head_branch_strict("test/repo", "issue-47")

        assert found is not None
        assert found["number"] == 321
        assert found["state"] == "closed"
        mock_get_client.assert_called_once_with(mock_github_token, extra_headers={"Cache-Control": "no-cache"})
        mock_get_client.return_value.pulls.list.assert_called_once_with("test", "repo", state="all", head="test:issue-47", per_page=100, page=1)

        mock_get_client.return_value.pulls.list.side_effect = RuntimeError("GitHub unavailable")
        with pytest.raises(RuntimeError, match="GitHub unavailable"):
            client.find_pr_by_head_branch_strict("test/repo", "issue-47")

    def test_get_issue_details(self, mock_github_token):
        """Test issue details extraction."""
        client = GitHubClient.get_instance(mock_github_token)

        mock_issue = AttrDict(
            {
                "number": 123,
                "title": "Test Issue",
                "body": "Test body",
                "state": "open",
                "labels": [AttrDict({"name": "bug"}), AttrDict({"name": "high-priority"})],
                "assignees": [AttrDict({"login": "testuser"})],
                "created_at": "2024-01-01T00:00:00Z",
                "updated_at": "2024-01-01T00:00:00Z",
                "html_url": "https://github.com/test/repo/issues/123",
                "user": AttrDict({"login": "author"}),
                "comments": 5,
            }
        )

        result = client.get_issue_details(mock_issue)

        expected = {
            "id": None,
            "number": 123,
            "title": "Test Issue",
            "body": "Test body",
            "state": "open",
            "labels": ["bug", "high-priority"],
            "assignees": ["testuser"],
            "created_at": "2024-01-01T00:00:00Z",
            "updated_at": "2024-01-01T00:00:00Z",
            "url": "https://github.com/test/repo/issues/123",
            "author": "author",
            "author_id": None,
            "comments_count": 5,
            "sub_issues_summary": None,
            "has_open_sub_issues": False,
            "open_sub_issue_numbers": [],
            "parent_issue_number": None,
        }
        assert result == expected

    def test_get_pr_details(self, mock_github_token):
        """Test PR details extraction."""
        client = GitHubClient.get_instance(mock_github_token)

        mock_pr = AttrDict(
            {
                "number": 456,
                "title": "Test PR",
                "body": "Test PR body",
                "state": "open",
                "labels": [AttrDict({"name": "feature"})],
                "assignees": [AttrDict({"login": "testuser"})],
                "created_at": "2024-01-01T00:00:00Z",
                "updated_at": "2024-01-01T00:00:00Z",
                "html_url": "https://github.com/test/repo/pull/456",
                "user": AttrDict({"login": "author"}),
                "head": AttrDict({"ref": "feature-branch", "sha": "abcdef1234567890", "repo": AttrDict({"full_name": "fork/repo", "id": 7})}),
                "base": AttrDict({"ref": "main", "repo": AttrDict({"full_name": "test/repo", "id": 8})}),
                "mergeable": True,
                "draft": False,
                "comments": 2,
                "review_comments": 1,
                "commits": 3,
                "additions": 50,
                "deletions": 10,
                "changed_files": 2,
            }
        )

        result = client.get_pr_details(mock_pr)

        expected = {
            "number": 456,
            "title": "Test PR",
            "body": "Test PR body",
            "state": "open",
            "labels": ["feature"],
            "assignees": ["testuser"],
            "created_at": "2024-01-01T00:00:00Z",
            "updated_at": "2024-01-01T00:00:00Z",
            "url": "https://github.com/test/repo/pull/456",
            "author": "author",
            "author_id": None,
            "user": {"login": "author", "id": None},
            "head": {"ref": "feature-branch", "sha": "abcdef1234567890", "repo": {"full_name": "fork/repo"}},
            "base": {"ref": "main", "sha": None, "repo": {"full_name": "test/repo"}},
            "head_branch": "feature-branch",
            "head_sha": "abcdef1234567890",
            "base_branch": "main",
            "mergeable": True,
            "draft": False,
            "comments_count": 2,
            "review_comments_count": 1,
            "commits_count": 3,
            "additions": 50,
            "deletions": 10,
            "changed_files": 2,
        }
        assert result == expected

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_create_issue_success(self, mock_get_client, mock_github_token):
        """Test successful issue creation."""
        mock_api = Mock()
        created_issue = AttrDict({"number": 789, "title": "New Issue"})
        mock_api.issues.create.return_value = created_issue
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        result = client.create_issue("test/repo", "New Issue", "Issue body", ["bug"])

        assert result == created_issue
        mock_api.issues.create.assert_called_once_with("test", "repo", title="New Issue", body="Issue body", labels=["bug"])

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_add_comment_to_issue_success(self, mock_get_client, mock_github_token):
        """Test successful comment addition to issue."""
        mock_api = Mock()
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        client.add_comment_to_issue("test/repo", 123, "Test comment")

        mock_api.issues.create_comment.assert_called_once_with("test", "repo", 123, body="Test comment")

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_close_issue_success(self, mock_get_client, mock_github_token):
        """Test successful issue closure."""
        mock_api = Mock()
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        client.close_issue("test/repo", 123, "Closing comment")

        # Verify comment created
        mock_api.issues.create_comment.assert_called_once_with("test", "repo", 123, body="Closing comment")
        # Verify issue closed
        mock_api.issues.update.assert_called_once_with("test", "repo", 123, state="closed")

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_add_labels(self, mock_get_client, mock_github_token):
        """Test successful label addition."""
        mock_api = Mock()
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        client.add_labels("test/repo", 123, ["feature", "priority"])

        mock_api.issues.add_labels.assert_called_once_with("test", "repo", 123, labels=["feature", "priority"])

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_try_add_labels_success(self, mock_get_client, mock_github_token):
        """Test try_add_labels adds labels if new."""
        mock_api = Mock()
        # Mock current labels
        mock_api.issues.get.return_value = AttrDict({"labels": [{"name": "bug"}]})
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        result = client.try_add_labels("test/repo", 123, ["feature"])

        assert result is True
        mock_api.issues.add_labels.assert_called_once_with("test", "repo", 123, labels=["feature"])

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_try_add_labels_skip_existing(self, mock_get_client, mock_github_token):
        """Test try_add_labels skips if label exists."""
        mock_api = Mock()
        # Mock current labels
        mock_api.issues.get.return_value = AttrDict({"labels": [{"name": "feature"}]})
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        result = client.try_add_labels("test/repo", 123, ["feature"])

        assert result is False
        mock_api.issues.add_labels.assert_not_called()

    @patch("src.auto_coder.util.gh_cache.GitHubClient.get_connected_prs")
    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_has_linked_pr_with_linked_pr(self, mock_get_client, mock_get_linked, mock_github_token):
        """Test has_linked_pr returns True when a native connection is open."""
        mock_get_linked.return_value = [456]

        mock_api = Mock()
        # Mock PR details check (must be open)
        mock_api.pulls.get.return_value = AttrDict({"state": "open"})
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        result = client.has_linked_pr("test/repo", 123)

        assert result is True
        mock_get_linked.assert_called_once_with("test/repo", 123, strict=True)
        mock_api.pulls.get.assert_called_once_with("test", "repo", 456)

    @patch("src.auto_coder.util.gh_cache.GitHubClient.get_open_pull_requests")
    @patch("src.auto_coder.util.gh_cache.GitHubClient.get_connected_prs")
    def test_has_linked_pr_ignores_ordinary_mention_with_no_fallback(self, mock_get_linked, mock_get_open_prs, mock_github_token):
        """An ordinary title/body mention must never substitute for a native connection."""
        mock_get_linked.return_value = []

        pr = AttrDict({"number": 789, "title": "Fixes #123", "body": "description"})
        mock_get_open_prs.return_value = [pr]

        client = GitHubClient.get_instance(mock_github_token)

        result = client.has_linked_pr("test/repo", 123)

        assert result is False
        mock_get_open_prs.assert_not_called()

    @patch("src.auto_coder.util.gh_cache.GitHubClient.get_connected_prs")
    def test_has_linked_pr_defers_on_unavailable_native_connection(self, mock_get_linked, mock_github_token):
        """An unavailable strict lookup must raise rather than report no linked PR."""
        mock_get_linked.side_effect = RuntimeError("connection lookup offline")

        client = GitHubClient.get_instance(mock_github_token)

        with pytest.raises(RuntimeError, match="connection lookup offline"):
            client.has_linked_pr("test/repo", 123)

    @patch("src.auto_coder.util.gh_cache.GitHubClient._get_issue_timeline")
    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_find_closing_pr_success(self, mock_get_client, mock_get_timeline, mock_github_token):
        """Test find_closing_pr finds open closing PR."""
        mock_get_timeline.return_value = [{"event": "connected", "source": {"issue": {"number": 200, "pull_request": {}}}}]

        mock_api = Mock()
        # Check if PR open
        mock_api.pulls.get.return_value = AttrDict({"state": "open"})
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        result = client.find_closing_pr("test/repo", 123)

        assert result == 200

    @patch("src.auto_coder.util.gh_cache.GitHubClient._get_issue_timeline")
    @patch("src.auto_coder.util.gh_cache.GitHubClient.get_open_pull_requests")
    def test_find_closing_pr_fallback(self, mock_get_open_prs, mock_get_timeline, mock_github_token):
        """Test find_closing_pr falls back to text search."""
        mock_get_timeline.return_value = []

        pr = AttrDict({"number": 789, "title": "Closes #123"})
        mock_get_open_prs.return_value = [pr]

        client = GitHubClient.get_instance(mock_github_token)

        result = client.find_closing_pr("test/repo", 123)

        assert result == 789

    @patch("src.auto_coder.util.gh_cache.get_ghapi_client")
    def test_search_issues(self, mock_get_client, mock_github_token):
        """Test search_issues call."""
        mock_api = Mock()
        mock_api.search.issues_and_pull_requests.return_value = {"items": [AttrDict({"number": 1, "title": "Found"})]}
        mock_get_client.return_value = mock_api

        client = GitHubClient.get_instance(mock_github_token)

        result = client.search_issues("query")

        assert len(result) == 1
        assert result[0].number == 1
        mock_api.search.issues_and_pull_requests.assert_called_once_with(q="query", sort="updated", order="desc")

    @patch("src.auto_coder.util.gh_cache.GitHubClient.get_issue")
    @patch("src.auto_coder.util.gh_cache.GitHubClient.get_issue_details")
    def test_check_issue_dependencies_resolved(self, mock_details, mock_get_issue, mock_github_token):
        """Test check_issue_dependencies_resolved."""
        client = GitHubClient.get_instance(mock_github_token)

        # Mock get_issue to return something
        mock_get_issue.return_value = Mock()

        # Mock details: 100 closed, 200 open
        mock_details.side_effect = [{"number": 100, "state": "closed"}, {"number": 200, "state": "open"}]

        result = client.check_issue_dependencies_resolved("test/repo", [100, 200])

        assert result == [200]
