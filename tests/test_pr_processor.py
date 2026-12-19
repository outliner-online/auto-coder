"""Tests for PR processor backend switching logic.

This module contains tests to verify that backend switching occurs correctly
during PR processing, specifically in the _fix_pr_issues_with_testing function.
"""

from contextlib import contextmanager
from unittest.mock import ANY, MagicMock, Mock, patch

import httpx
import pytest

from src.auto_coder.automation_config import AutomationConfig
from src.auto_coder.pr_processor import _fix_pr_issues_with_testing
from tests.ci_observation_fakes import authoritative_ci_status
from tests.pr_automation_fakes import install_pr_history

# A focused runner result for the single reported failed file.
_RUN = {"command": "bash scripts/test.sh tests/test_foo.py", "test_file": "tests/test_foo.py", "return_code": 1}


@pytest.fixture(autouse=True)
def reported_failed_test_file(tmp_path, monkeypatch):
    """Focused verification only selects reported failed test files that exist."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_foo.py").write_text("")
    monkeypatch.chdir(tmp_path)


class TestPRProcessorBackendSwitching:
    """Test cases for backend switching in PR processor."""

    def setup_method(self):
        # Mock GitHubClient.get_instance to avoid ValueError due to missing token
        self.github_client_patcher = patch("src.auto_coder.util.gh_cache.GitHubClient")
        self.mock_github_client = self.github_client_patcher.start()
        mock_instance = MagicMock()
        mock_instance.token = "fake-token"
        self.mock_github_client.get_instance.return_value = mock_instance

    def teardown_method(self):
        self.github_client_patcher.stop()

    @patch("src.auto_coder.pr_processor._apply_github_actions_fix")
    @patch("src.auto_coder.pr_processor.run_local_tests")
    @patch("src.auto_coder.pr_processor._apply_local_test_fix")
    @patch("src.auto_coder.pr_processor.create_high_score_backend_manager")
    @patch("src.auto_coder.pr_processor.git_push")
    @patch("src.auto_coder.pr_processor.git_commit_with_retry")
    @patch("src.auto_coder.pr_processor.cmd")
    @patch("src.auto_coder.pr_processor.get_llm_backend_manager")
    @patch("src.auto_coder.pr_processor.commit_and_push_changes")
    def test_backend_switching_on_attempt_2(
        self,
        mock_commit,
        mock_get_default_manager,
        mock_cmd,
        mock_git_commit,
        mock_git_push,
        mock_create_high_score_manager,
        mock_apply_local_fix,
        mock_run_tests,
        mock_github_actions_fix,
    ):
        """Test that backend switching occurs when attempt >= 2."""
        # Setup
        config = AutomationConfig()
        config.MAX_FIX_ATTEMPTS = 10  # Set a high limit to allow multiple attempts

        pr_data = {
            "number": 123,
            "title": "Test PR",
            "body": "Test description",
            "head": {"ref": "test-branch"},
            "base": {"ref": "main"},
        }

        repo_name = "test/repo"

        # Mock managers
        default_manager = Mock(name="default_manager")
        high_score_manager = Mock(name="high_score_manager")
        mock_get_default_manager.return_value = default_manager
        mock_create_high_score_manager.return_value = high_score_manager
        mock_cmd.run_command.return_value = MagicMock(success=True, stdout="")
        mock_git_commit.return_value = MagicMock(success=True)
        mock_git_push.return_value = MagicMock(success=True)

        # Mock the test results - fail first, pass on third
        # Use dicts with .get() method since the code uses test_result.get("success")
        fail_result_1 = {**_RUN, "success": False, "output": "Test failed", "errors": "Error details"}
        fail_result_2 = {**_RUN, "success": False, "output": "Test failed again", "errors": "More errors"}
        pass_result = {**_RUN, "success": True, "output": "All tests passed", "errors": ""}

        mock_run_tests.side_effect = [
            fail_result_1,  # attempt 1
            fail_result_2,  # attempt 2
            pass_result,  # attempt 3
        ]

        # Mock local fix to return empty actions and no response
        mock_apply_local_fix.return_value = ([], "")

        # Mock GitHub Actions fix to return empty actions
        mock_github_actions_fix.return_value = []

        # Execute
        actions = _fix_pr_issues_with_testing(repo_name, pr_data, config, "FAILED tests/test_foo.py")

        # Assert
        # Check calls to _apply_local_test_fix
        assert mock_apply_local_fix.call_count == 2

        # First call (attempt 1) should use default manager
        call_args_1 = mock_apply_local_fix.call_args_list[0]
        assert call_args_1.kwargs["backend_manager"] == default_manager

        # Second call (attempt 2) should use high_score manager
        call_args_2 = mock_apply_local_fix.call_args_list[1]
        assert call_args_2.kwargs["backend_manager"] == high_score_manager

    @patch("src.auto_coder.pr_processor._apply_github_actions_fix")
    @patch("src.auto_coder.pr_processor.run_local_tests")
    @patch("src.auto_coder.pr_processor._apply_local_test_fix")
    @patch("src.auto_coder.pr_processor.create_high_score_backend_manager")
    @patch("src.auto_coder.pr_processor.git_push")
    @patch("src.auto_coder.pr_processor.git_commit_with_retry")
    @patch("src.auto_coder.pr_processor.cmd")
    @patch("src.auto_coder.pr_processor.get_llm_backend_manager")
    @patch("src.auto_coder.pr_processor.commit_and_push_changes")
    def test_no_backend_switching_on_attempt_1(
        self,
        mock_commit,
        mock_get_default_manager,
        mock_cmd,
        mock_git_commit,
        mock_git_push,
        mock_create_high_score_manager,
        mock_apply_local_fix,
        mock_run_tests,
        mock_github_actions_fix,
    ):
        """Test that backend switching does NOT occur for attempt 1."""
        # Setup
        config = AutomationConfig()
        config.MAX_FIX_ATTEMPTS = 10

        pr_data = {
            "number": 456,
            "title": "Test PR",
            "body": "Test description",
            "head": {"ref": "test-branch"},
            "base": {"ref": "main"},
        }

        repo_name = "test/repo"

        # Mock managers
        default_manager = Mock(name="default_manager")
        high_score_manager = Mock(name="high_score_manager")
        mock_get_default_manager.return_value = default_manager
        mock_create_high_score_manager.return_value = high_score_manager
        mock_cmd.run_command.return_value = MagicMock(success=True, stdout="")
        mock_git_commit.return_value = MagicMock(success=True)
        mock_git_push.return_value = MagicMock(success=True)

        # Mock test to pass on first attempt
        mock_run_tests.return_value = {**_RUN, "success": True, "output": "Tests passed", "errors": ""}

        # Mock local fix to return empty actions and no response
        mock_apply_local_fix.return_value = ([], "")

        # Mock GitHub Actions fix to return empty actions
        mock_github_actions_fix.return_value = []

        # Execute
        actions = _fix_pr_issues_with_testing(repo_name, pr_data, config, "FAILED tests/test_foo.py")

        # Assert
        # Should NOT have called _apply_local_test_fix since test passed
        mock_apply_local_fix.assert_not_called()

    @patch("src.auto_coder.pr_processor._apply_github_actions_fix")
    @patch("src.auto_coder.pr_processor.run_local_tests")
    @patch("src.auto_coder.pr_processor._apply_local_test_fix")
    @patch("src.auto_coder.pr_processor.create_high_score_backend_manager")
    @patch("src.auto_coder.pr_processor.git_push")
    @patch("src.auto_coder.pr_processor.git_commit_with_retry")
    @patch("src.auto_coder.pr_processor.cmd")
    @patch("src.auto_coder.pr_processor.get_llm_backend_manager")
    @patch("src.auto_coder.pr_processor.commit_and_push_changes")
    def test_backend_switching_on_multiple_attempts(
        self,
        mock_commit,
        mock_get_default_manager,
        mock_cmd,
        mock_git_commit,
        mock_git_push,
        mock_create_high_score_manager,
        mock_apply_local_fix,
        mock_run_tests,
        mock_github_actions_fix,
    ):
        """Test that backend switching occurs when attempt >= 2."""
        # Setup
        config = AutomationConfig()
        config.MAX_FIX_ATTEMPTS = 10

        pr_data = {
            "number": 789,
            "title": "Test PR",
            "body": "Test description",
            "head": {"ref": "test-branch"},
            "base": {"ref": "main"},
        }

        repo_name = "test/repo"

        # Mock managers
        default_manager = Mock(name="default_manager")
        high_score_manager = Mock(name="high_score_manager")
        mock_get_default_manager.return_value = default_manager
        mock_create_high_score_manager.return_value = high_score_manager
        mock_cmd.run_command.return_value = MagicMock(success=True, stdout="")
        mock_git_commit.return_value = MagicMock(success=True)
        mock_git_push.return_value = MagicMock(success=True)

        # Mock test results - fail multiple times
        # Use dicts with .get() method since the code uses test_result.get("success")
        fail_1 = {**_RUN, "success": False, "output": "Test failed", "errors": "Error 1"}
        fail_2 = {**_RUN, "success": False, "output": "Test failed", "errors": "Error 2"}
        fail_3 = {**_RUN, "success": False, "output": "Test failed", "errors": "Error 3"}
        pass_res = {**_RUN, "success": True, "output": "Tests passed", "errors": ""}

        mock_run_tests.side_effect = [
            fail_1,  # attempt 1
            fail_2,  # attempt 2 (switch here)
            fail_3,  # attempt 3 (switch here too)
            pass_res,  # attempt 4 (switch here too)
        ]

        # Mock local fix to return empty actions and no response
        mock_apply_local_fix.return_value = ([], "")

        # Mock GitHub Actions fix to return empty actions
        mock_github_actions_fix.return_value = []

        # Execute
        actions = _fix_pr_issues_with_testing(repo_name, pr_data, config, "FAILED tests/test_foo.py")

        # Assert
        # Check calls to _apply_local_test_fix
        assert mock_apply_local_fix.call_count == 3

        # Attempt 1: default manager
        assert mock_apply_local_fix.call_args_list[0].kwargs["backend_manager"] == default_manager
        # Attempt 2: high_score manager
        assert mock_apply_local_fix.call_args_list[1].kwargs["backend_manager"] == high_score_manager
        # Attempt 3: high_score manager
        assert mock_apply_local_fix.call_args_list[2].kwargs["backend_manager"] == high_score_manager

    @patch("src.auto_coder.pr_processor._apply_github_actions_fix")
    @patch("src.auto_coder.pr_processor.run_local_tests")
    @patch("src.auto_coder.pr_processor._apply_local_test_fix")
    @patch("src.auto_coder.pr_processor.create_high_score_backend_manager")
    @patch("src.auto_coder.pr_processor.git_push")
    @patch("src.auto_coder.pr_processor.git_commit_with_retry")
    @patch("src.auto_coder.pr_processor.cmd")
    @patch("src.auto_coder.pr_processor.get_llm_backend_manager")
    @patch("src.auto_coder.pr_processor.commit_and_push_changes")
    def test_backend_switching_with_finite_attempts_limit(
        self,
        mock_commit,
        mock_get_default_manager,
        mock_cmd,
        mock_git_commit,
        mock_git_push,
        mock_create_high_score_manager,
        mock_apply_local_fix,
        mock_run_tests,
        mock_github_actions_fix,
    ):
        """Test that backend switching works correctly with finite attempts limit."""
        # Setup - use finite limit of 3
        config = AutomationConfig()
        config.MAX_FIX_ATTEMPTS = 3

        pr_data = {
            "number": 321,
            "title": "Test PR",
            "body": "Test description",
            "head": {"ref": "test-branch"},
            "base": {"ref": "main"},
        }

        repo_name = "test/repo"

        # Mock managers
        default_manager = Mock(name="default_manager")
        high_score_manager = Mock(name="high_score_manager")
        mock_get_default_manager.return_value = default_manager
        mock_create_high_score_manager.return_value = high_score_manager
        mock_cmd.run_command.return_value = MagicMock(success=True, stdout="")
        mock_git_commit.return_value = MagicMock(success=True)
        mock_git_push.return_value = MagicMock(success=True)

        # Mock test results - always fail
        # Use dict with .get() method since the code uses test_result.get("success")
        mock_run_tests.return_value = {**_RUN, "success": False, "output": "Test failed", "errors": "Errors"}

        # Mock local fix to return empty actions and no response
        mock_apply_local_fix.return_value = ([], "")

        # Mock GitHub Actions fix to return empty actions
        mock_github_actions_fix.return_value = []

        # Execute
        actions = _fix_pr_issues_with_testing(repo_name, pr_data, config, "FAILED tests/test_foo.py")

        # Assert
        # Check calls to _apply_local_test_fix
        # Should run 3 times because limit is 3 and it fails everytime
        assert mock_apply_local_fix.call_count == 3

        # Attempt 1: default manager
        assert mock_apply_local_fix.call_args_list[0].kwargs["backend_manager"] == default_manager
        # Attempt 2: high_score manager
        assert mock_apply_local_fix.call_args_list[1].kwargs["backend_manager"] == high_score_manager
        # Attempt 3: high_score manager
        assert mock_apply_local_fix.call_args_list[2].kwargs["backend_manager"] == high_score_manager


class TestKeepLabelOnPRMerge:
    """Test that keep_label() is called on successful PR merge."""

    def test_merge_handler_propagates_caught_internal_error_structurally(self):
        """A caught merge exception is both diagnostic and machine-readable."""
        from unittest.mock import Mock, patch

        from src.auto_coder.automation_config import AutomationConfig, ProcessedPRResult, PRProcessingOutcome
        from src.auto_coder.pr_processor import _handle_pr_merge

        pr_data = {"number": 5266, "head": {"ref": "feature-5266"}}
        status = ProcessedPRResult(pr_data=pr_data)

        with patch(
            "src.auto_coder.pr_processor.retry_pending_stale_review_thread_rollbacks",
            side_effect=RuntimeError("Failed to switch to branch 'work'"),
        ):
            actions = _handle_pr_merge(Mock(), "owner/repo", pr_data, AutomationConfig(), {}, status)

        assert status.outcome is PRProcessingOutcome.FAILED
        assert status.error == "Failed to switch to branch 'work'"
        assert actions == ["Error handling PR merge for PR #5266: Failed to switch to branch 'work'"]

    def test_process_pr_for_merge_calls_keep_label_on_successful_merge(self):
        """Test that _process_pr_for_merge calls keep_label when PR is successfully merged."""
        from contextlib import contextmanager
        from unittest.mock import Mock, patch

        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.pr_processor import PRActionList, _process_pr_for_merge

        repo_name = "owner/repo"
        pr_data = {"number": 123, "title": "Test PR", "body": "Test body", "head": {"ref": "feature-123"}}
        config = AutomationConfig()

        # Track if keep_label was called
        keep_label_called = []

        # Create a mock LabelManagerContext that tracks keep_label calls
        class MockLabelManagerContext:
            def __init__(self, should_process):
                self._should_process = should_process

            def __bool__(self):
                return self._should_process

            def keep_label(self):
                keep_label_called.append(True)

        @contextmanager
        def fake_label_manager(*_args, **_kwargs):
            yield MockLabelManagerContext(True)

        # Mock the shared merge workflow to return a successful merge.
        with patch("src.auto_coder.pr_processor.LabelManager", fake_label_manager):
            with patch("src.auto_coder.pr_processor._handle_pr_merge", return_value=PRActionList(("Successfully merged PR #123",))):
                with patch("src.auto_coder.pr_processor.GitHubClient") as mock_client_class:
                    mock_client = Mock()
                    mock_client_class.get_instance.return_value = mock_client

                    result = _process_pr_for_merge(repo_name, pr_data, config)

        # Verify keep_label was called
        assert len(keep_label_called) == 1, "keep_label should be called once on successful PR merge"
        assert "Successfully merged" in result.actions_taken[0]

    def test_process_pr_for_merge_does_not_call_keep_label_on_failed_merge(self):
        """Test that _process_pr_for_merge does not call keep_label when merge fails."""
        from contextlib import contextmanager
        from unittest.mock import Mock, patch

        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.pr_processor import PRActionList, _process_pr_for_merge

        repo_name = "owner/repo"
        pr_data = {"number": 456, "title": "Test PR", "body": "Test body", "head": {"ref": "feature-456"}}
        config = AutomationConfig()

        # Track if keep_label was called
        keep_label_called = []

        # Create a mock LabelManagerContext that tracks keep_label calls
        class MockLabelManagerContext:
            def __init__(self, should_process):
                self._should_process = should_process

            def __bool__(self):
                return self._should_process

            def keep_label(self):
                keep_label_called.append(True)

        @contextmanager
        def fake_label_manager(*_args, **_kwargs):
            yield MockLabelManagerContext(True)

        # Mock the shared merge workflow to return a failed merge.
        with patch("src.auto_coder.pr_processor.LabelManager", fake_label_manager):
            with patch("src.auto_coder.pr_processor._handle_pr_merge", return_value=PRActionList(("Failed to merge PR #456",))):
                with patch("src.auto_coder.pr_processor.GitHubClient") as mock_client_class:
                    mock_client = Mock()
                    mock_client_class.get_instance.return_value = mock_client

                    result = _process_pr_for_merge(repo_name, pr_data, config)

        # Verify keep_label was NOT called
        assert len(keep_label_called) == 0, "keep_label should not be called when merge fails"
        assert "Failed to merge" in result.actions_taken[0]

    def test_process_pr_for_fixes_calls_keep_label_on_successful_merge(self):
        """Test that _process_pr_for_fixes calls keep_label when PR is successfully merged."""
        from contextlib import contextmanager
        from unittest.mock import Mock, patch

        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.pr_processor import _process_pr_for_fixes

        repo_name = "owner/repo"
        pr_data = {"number": 789, "title": "Test PR", "body": "Test body", "head": {"ref": "feature-789"}}
        config = AutomationConfig()
        mock_github_client = Mock()

        # Track if keep_label was called
        keep_label_called = []

        # Create a mock LabelManagerContext that tracks keep_label calls
        class MockLabelManagerContext:
            def __init__(self, should_process):
                self._should_process = should_process

            def __bool__(self):
                return self._should_process

            def keep_label(self):
                keep_label_called.append(True)

        @contextmanager
        def fake_label_manager(*_args, **_kwargs):
            yield MockLabelManagerContext(True)

        # Mock _take_pr_actions to return actions indicating successful merge
        with patch("src.auto_coder.pr_processor.LabelManager", fake_label_manager):
            with patch("src.auto_coder.pr_processor.ProgressStage"):
                with patch("src.auto_coder.pr_processor._take_pr_actions") as mock_take_actions:
                    mock_take_actions.return_value = ["Successfully merged PR #789"]

                    result = _process_pr_for_fixes(mock_github_client, repo_name, pr_data, config)

        # Verify keep_label was called
        assert len(keep_label_called) == 1, "keep_label should be called once on successful PR merge"
        assert "Successfully merged" in result.actions_taken[0]

    def test_process_pr_for_fixes_does_not_call_keep_label_on_no_merge(self):
        """Test that _process_pr_for_fixes does not call keep_label when no merge occurs."""
        from contextlib import contextmanager
        from unittest.mock import Mock, patch

        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.pr_processor import _process_pr_for_fixes

        repo_name = "owner/repo"
        pr_data = {"number": 101, "title": "Test PR", "body": "Test body"}
        config = AutomationConfig()
        mock_github_client = Mock()

        # Track if keep_label was called
        keep_label_called = []

        # Create a mock LabelManagerContext that tracks keep_label calls
        class MockLabelManagerContext:
            def __init__(self, should_process):
                self._should_process = should_process

            def __bool__(self):
                return self._should_process

            def keep_label(self):
                keep_label_called.append(True)

        @contextmanager
        def fake_label_manager(*_args, **_kwargs):
            yield MockLabelManagerContext(True)

        # Mock _take_pr_actions to return actions WITHOUT merge
        with patch("src.auto_coder.pr_processor.LabelManager", fake_label_manager):
            with patch("src.auto_coder.pr_processor.ProgressStage"):
                with patch("src.auto_coder.pr_processor._take_pr_actions") as mock_take_actions:
                    mock_take_actions.return_value = ["GitHub Actions checks are still in progress"]

                    result = _process_pr_for_fixes(mock_github_client, repo_name, pr_data, config)

        # Verify keep_label was NOT called
        assert len(keep_label_called) == 0, "keep_label should not be called when no merge occurs"


class TestPRProcessorMerge:
    """Test cases for PR merge functionality, including auto-approval and fallback methods.

    Merging goes through the durable per-effect merge operation and typed
    adapter (Issue #1939), so ``get_ghapi_client`` must be patched both where
    ``pr_processor`` itself calls it and where ``merge_operation_adapter``
    calls it (the adapter binds its own module-level reference at import
    time), and ``MergeOperationStore`` is redirected to an isolated on-disk
    store per test so state never leaks between tests or real usage.
    """

    def _patch_merge_operation_store(self, tmp_path):
        from src.auto_coder.merge_operation_state import MergeOperationStore

        store = MergeOperationStore(db_path=tmp_path / "merge_ops.db")
        return patch("src.auto_coder.merge_operation_state.get_merge_operation_store", return_value=store)

    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    def test_merge_pr_blocks_stale_selected_jules_authority(self, mock_get_ghapi_client, tmp_path):
        """The final sender consumes fresh selected-pair currency, not classification alone."""
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.jules_candidate_observation import ArtifactClassification
        from src.auto_coder.pr_processor import _merge_pr
        from src.auto_coder.speculative_jules_lifecycle import LifecycleDecision

        client = MagicMock(token="token")
        client.get_issue.return_value = {"state": "open", "body": "requirements-v2"}
        install_pr_history(client, "head-b")
        api = MagicMock()
        api.pulls.get.return_value = {
            "number": 123,
            "head": {"sha": "head-b"},
            "base": {"sha": "base-a", "ref": "main"},
        }
        mock_get_ghapi_client.return_value = api
        lifecycle = MagicMock()
        lifecycle.evaluate_merge_authority.return_value = LifecycleDecision(
            ArtifactClassification.BLOCKED,
            False,
            False,
            "selected acceptance is stale or invalidated",
        )

        with (
            self._patch_merge_operation_store(tmp_path),
            patch("src.auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
            patch("src.auto_coder.pr_processor.get_speculative_jules_lifecycle", return_value=lifecycle),
            patch("src.auto_coder.pr_processor._resolve_pr_issue_numbers", return_value=[2074]),
        ):
            assert _merge_pr("owner/repo", 123, {}, AutomationConfig(), github_client=client) is False

        lifecycle.evaluate_merge_authority.assert_called_once_with("owner/repo", 123, api.pulls.get.return_value, {"state": "open", "body": "requirements-v2"}, (2074,))
        api.pulls.merge.assert_not_called()

    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    @patch("src.auto_coder.pr_processor._get_allowed_merge_methods")
    def test_merge_pr_auto_approve_dependabot(self, mock_get_allowed_methods, mock_github_client_class, mock_get_ghapi_client, mock_get_ghapi_client_adapter, tmp_path):
        """Test that _merge_pr auto-approves Dependabot PRs before merging."""
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.pr_processor import _merge_pr

        # Setup config
        config = AutomationConfig()
        config.MERGE_METHOD = "--squash"

        # Mock GitHubClient
        mock_instance = MagicMock()
        mock_instance.token = "fake-token"
        mock_github_client_class.get_instance.return_value = mock_instance

        # Mock GhApi client, shared by pr_processor and the adapter
        mock_api = MagicMock()
        mock_get_ghapi_client.return_value = mock_api
        mock_get_ghapi_client_adapter.return_value = mock_api

        head_sha = "a" * 40
        install_pr_history(mock_instance, head_sha)

        # Mock Dependabot PR info
        mock_pr_info = {"number": 123, "user": {"login": "dependabot[bot]"}, "head": {"ref": "dependabot/npm_and_yarn/some-package-1.0.0", "sha": head_sha}}
        mock_api.pulls.get.return_value = mock_pr_info
        mock_api.pulls.list_reviews.return_value = []
        mock_api.pulls.create_review.return_value = {"id": 1, "state": "APPROVED", "commit_id": head_sha, "user": {"login": "auto-coder-reviewer[bot]"}}

        # Mock successful merge
        mock_api.pulls.merge.return_value = {"merged": True, "sha": "mergedsha"}

        with (
            self._patch_merge_operation_store(tmp_path),
            patch("src.auto_coder.pr_processor.resolve_reviewer_app_identity") as mock_reviewer_identity,
            patch("src.auto_coder.pr_processor._close_linked_issues") as mock_close,
        ):
            mock_reviewer_identity.return_value.login = "auto-coder-reviewer[bot]"
            mock_reviewer_identity.return_value.app_id = 1

            result = _merge_pr("owner/repo", 123, {}, config)

            # Assertions
            assert result is True
            # Verify auto-approval review was created for the expected head
            mock_api.pulls.create_review.assert_called_once_with("owner", "repo", 123, event="APPROVE", commit_id=head_sha)
            # Verify merge was called for the expected head
            mock_api.pulls.merge.assert_called_once_with("owner", "repo", 123, merge_method="squash", sha=head_sha)
            mock_close.assert_called_once_with("owner/repo", 123, mock_instance, confirmed_merge_commit_sha="mergedsha")

    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    @patch("src.auto_coder.pr_processor._get_allowed_merge_methods")
    def test_legacy_not_needed_requires_current_approval_before_merge(
        self,
        mock_get_allowed_methods,
        mock_github_client_class,
        mock_get_ghapi_client,
        mock_get_ghapi_client_adapter,
        tmp_path,
    ):
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.merge_operation_state import (
            EffectName,
            EffectState,
            MergeOperationIdentity,
            MergeOperationStore,
        )
        from src.auto_coder.pr_processor import _merge_pr

        config = AutomationConfig()
        config.MERGE_METHOD = "--squash"
        client = MagicMock(token="personal-token")
        mock_github_client_class.get_instance.return_value = client
        head_sha = "c" * 40
        install_pr_history(client, head_sha)
        api = MagicMock()
        api.pulls.get.return_value = {
            "number": 123,
            "user": {"login": "dependabot[bot]"},
            "head": {"ref": "dependabot/pip/pkg-2", "sha": head_sha},
        }
        api.pulls.list_reviews.return_value = []
        api.pulls.merge.return_value = {"merged": True, "sha": "merge-sha"}
        mock_get_ghapi_client.return_value = api
        mock_get_ghapi_client_adapter.return_value = api

        store = MergeOperationStore(db_path=tmp_path / "merge_ops.db")
        identity = MergeOperationIdentity("https://api.github.com", "owner/repo", 123)
        legacy = store.get_or_create(
            identity,
            expected_head_sha=head_sha,
            merge_method="squash",
            approval_credential_role="legacy",
            reviewer_identity="auto-coder-reviewer[bot]",
            needs_approval=False,
        )
        assert legacy.effect(EffectName.APPROVAL).state is EffectState.NOT_NEEDED

        with (
            patch(
                "src.auto_coder.merge_operation_state.get_merge_operation_store",
                return_value=store,
            ),
            patch(
                "src.auto_coder.pr_processor._is_pr_review_thread_gate_enabled",
                return_value=False,
            ),
            patch("src.auto_coder.pr_processor._close_linked_issues"),
        ):
            # A retained legacy settlement cannot be treated as currently
            # inapplicable when the authoritative author evidence is absent.
            api.pulls.get.return_value = {
                "number": 123,
                "user": {},
                "head": {"ref": "dependabot/pip/pkg-2", "sha": head_sha},
            }
            assert _merge_pr("owner/repo", 123, {}, config) is False
            api.pulls.merge.assert_not_called()

            api.pulls.get.return_value["user"] = {"login": "dependabot[bot]"}
            assert _merge_pr("owner/repo", 123, {}, config) is False
            api.pulls.create_review.assert_not_called()
            api.pulls.merge.assert_not_called()
            assert store.get(identity).effect(EffectName.APPROVAL).state is EffectState.NOT_NEEDED

            api.pulls.list_reviews.return_value = [
                {
                    "id": 77,
                    "state": "APPROVED",
                    "commit_id": head_sha,
                    "user": {"login": "auto-coder-reviewer[bot]"},
                }
            ]
            assert _merge_pr("owner/repo", 123, {}, config) is True

        api.pulls.create_review.assert_not_called()
        api.pulls.merge.assert_called_once_with("owner", "repo", 123, merge_method="squash", sha=head_sha)
        assert store.get(identity).effect(EffectName.APPROVAL).state is EffectState.NOT_NEEDED

    @pytest.mark.parametrize("late_effect", ["approval", "merge"])
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_production_merge_coordinator_rejects_late_old_head_completion(
        self,
        mock_github_client_class,
        late_effect,
        tmp_path,
    ):
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.merge_operation_state import EffectName, EffectState, MergeOperationIdentity, MergeOperationStore
        from src.auto_coder.pr_processor import _merge_pr
        from tests.test_merge_operation_adapter import routing_handler

        config = AutomationConfig()
        config.MERGE_METHOD = "--squash"
        client = MagicMock(token="personal-token")
        mock_github_client_class.get_instance.return_value = client
        old_head, new_head = "a" * 40, "b" * 40
        author = "dependabot[bot]" if late_effect == "approval" else "human"
        pr = {"number": 123, "user": {"login": author}, "head": {"ref": "topic", "sha": old_head}}
        install_pr_history(client, old_head)
        store = MergeOperationStore(db_path=tmp_path / "merge_ops.db")
        identity = MergeOperationIdentity("https://api.github.com", "owner/repo", 123)
        stale_correlation = {}

        def advance_head(request):
            effect_name = EffectName.APPROVAL if late_effect == "approval" else EffectName.MERGE
            reserved = store.get(identity).effect(effect_name)
            stale_correlation.update(attempt_id=reserved.attempt_id, generation=reserved.generation)
            current = store.get_or_create(
                identity,
                expected_head_sha=new_head,
                merge_method="squash",
                approval_credential_role="auto-coder-bot",
                reviewer_identity="auto-coder-reviewer[bot]" if late_effect == "approval" else "",
                needs_approval=late_effect == "approval",
            )
            assert current.expected_head_sha == new_head
            stale_correlation["current_generation"] = current.generation
            assert current.effect(effect_name).state is EffectState.NOT_ATTEMPTED
            assert current.effect(effect_name).attempt_id == ""
            assert current.effect(effect_name).receipt is None
            if late_effect == "approval":
                return httpx.Response(
                    200,
                    json={"id": 9, "state": "APPROVED", "commit_id": old_head, "user": {"login": "auto-coder-reviewer[bot]"}},
                    request=request,
                )
            return httpx.Response(200, json={"merged": True, "sha": "old-merge"}, request=request)

        @contextmanager
        def production_wire(handler):
            client_transport = httpx.Client(transport=httpx.MockTransport(handler))
            with (
                patch("auto_coder.util.gh_cache.get_caching_client", return_value=client_transport),
                patch("src.auto_coder.util.gh_cache.get_caching_client", return_value=client_transport),
            ):
                yield

        old_handler, old_calls = routing_handler(
            on_list_reviews=lambda request, _page: httpx.Response(200, json=[], request=request),
            on_create_review=advance_head,
            on_merge=advance_head,
            on_get_pr=lambda request: httpx.Response(200, json=pr, request=request),
        )

        with (
            patch("src.auto_coder.merge_operation_state.get_merge_operation_store", return_value=store),
            patch("src.auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
            patch("src.auto_coder.pr_processor.get_speculative_jules_lifecycle", return_value=None),
            patch("src.auto_coder.pr_processor._close_linked_issues") as close_linked,
        ):
            with production_wire(old_handler):
                assert _merge_pr("owner/repo", 123, {}, config) is False
            close_linked.assert_not_called()
            assert len(old_calls["merge"]) == (1 if late_effect == "merge" else 0)
            effect_name = EffectName.APPROVAL if late_effect == "approval" else EffectName.MERGE
            active = store.get(identity)
            assert active.expected_head_sha == new_head
            assert active.effect(effect_name).state is EffectState.NOT_ATTEMPTED
            assert active.effect(effect_name).attempt_id == ""
            assert active.effect(effect_name).receipt is None
            with store._connect() as connection:
                historical = connection.execute(
                    "SELECT outcome FROM merge_operation_attempt_history " "WHERE op_key=? AND effect_name=? AND generation=? AND attempt_id=? " "ORDER BY history_id DESC LIMIT 1",
                    (
                        identity.key(),
                        effect_name.value,
                        stale_correlation["generation"],
                        stale_correlation["attempt_id"],
                    ),
                ).fetchone()
            assert historical is not None
            assert historical[0] == "stale_confirmed_complete"

            pr["head"]["sha"] = new_head
            install_pr_history(client, new_head)
            current_order = []
            if late_effect == "approval":

                def approve_new_head(request):
                    current_order.append("approval")
                    return httpx.Response(
                        200,
                        json={"id": 10, "state": "APPROVED", "commit_id": new_head, "user": {"login": "auto-coder-reviewer[bot]"}},
                        request=request,
                    )

                def merge_after_approval(request):
                    current_order.append("merge")
                    return httpx.Response(200, json={"merged": True, "sha": "new-merge"}, request=request)

                current_handler, current_calls = routing_handler(
                    on_list_reviews=lambda request, _page: httpx.Response(200, json=[], request=request),
                    on_create_review=approve_new_head,
                    on_merge=merge_after_approval,
                    on_get_pr=lambda request: httpx.Response(200, json=pr, request=request),
                )
            else:

                def merge_current_head(request):
                    current_order.append("merge")
                    return httpx.Response(200, json={"merged": True, "sha": "new-merge"}, request=request)

                current_handler, current_calls = routing_handler(
                    on_merge=merge_current_head,
                    on_get_pr=lambda request: httpx.Response(200, json=pr, request=request),
                )
            with production_wire(current_handler):
                current_completed = _merge_pr("owner/repo", 123, {}, config)
            if late_effect == "approval":
                assert current_completed is True
                assert len(current_calls["create_review"]) == 1
                assert len(current_calls["merge"]) == 1
                assert current_order == ["approval", "merge"]
            else:
                assert current_completed is True
                assert current_order == ["merge"]
            close_linked.assert_called_once()
            assert len(current_calls["merge"]) == 1
            settled = store.get(identity)
            effect = settled.effect(effect_name)
            assert effect.generation == stale_correlation["current_generation"]
            assert effect.state is EffectState.CONFIRMED_COMPLETE
            assert effect.attempt_id
            assert effect.receipt is not None
            assert effect.receipt.target_head_sha == new_head
            with store._connect() as connection:
                attempt_count = connection.execute(
                    "SELECT COUNT(*) FROM merge_operation_effect_attempts " "WHERE op_key=? AND effect_name=? AND generation=?",
                    (
                        identity.key(),
                        effect_name.value,
                        stale_correlation["current_generation"],
                    ),
                ).fetchone()
            assert attempt_count == (1,)
            if late_effect == "approval":
                assert effect.receipt.review_id == "10"
                assert effect.receipt.reviewer_identity == "auto-coder-reviewer[bot]"
                merge_effect = settled.effect(EffectName.MERGE)
                assert merge_effect.state is EffectState.CONFIRMED_COMPLETE
                assert merge_effect.receipt is not None
                assert merge_effect.receipt.target_head_sha == new_head
            else:
                assert effect.receipt.merge_commit_sha == "new-merge"

    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_stale_approval_reservation_cannot_finalize_newer_merge(
        self,
        mock_github_client_class,
        mock_get_ghapi_client,
        mock_get_ghapi_client_adapter,
        tmp_path,
    ):
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.merge_operation_adapter import attempt_approval as real_attempt_approval
        from src.auto_coder.merge_operation_state import ConfirmationSource, EffectName, EffectReceipt, MergeOperationIdentity, MergeOperationStore
        from src.auto_coder.pr_processor import _merge_pr

        config = AutomationConfig()
        config.MERGE_METHOD = "--squash"
        client = MagicMock(token="personal-token")
        mock_github_client_class.get_instance.return_value = client
        old_head, new_head = "a" * 40, "b" * 40
        install_pr_history(client, old_head)
        api = MagicMock()
        pr = {
            "number": 123,
            "user": {"login": "dependabot[bot]"},
            "head": {"ref": "dependabot/pip/pkg", "sha": old_head},
        }
        api.pulls.get.return_value = pr
        mock_get_ghapi_client.return_value = api
        mock_get_ghapi_client_adapter.return_value = api
        store = MergeOperationStore(db_path=tmp_path / "merge_ops.db")
        identity = MergeOperationIdentity("https://api.github.com", "owner/repo", 123)
        transitioned = False

        def settle_new_head_before_reservation(*args, **kwargs):
            nonlocal transitioned
            if transitioned:
                return real_attempt_approval(*args, **kwargs)
            transitioned = True
            store.get_or_create(
                identity,
                expected_head_sha=new_head,
                merge_method="squash",
                approval_credential_role="auto-coder-bot",
                reviewer_identity="auto-coder-reviewer[bot]",
                needs_approval=True,
            )
            approval = store.reserve_attempt(identity, EffectName.APPROVAL)
            assert approval.granted
            assert store.record_confirmed_complete(
                identity,
                EffectName.APPROVAL,
                approval.attempt_id,
                approval.generation,
                EffectReceipt(
                    ConfirmationSource.STATE_OBSERVATION,
                    review_id="new-review",
                    reviewer_identity="auto-coder-reviewer[bot]",
                    target_head_sha=new_head,
                ),
            )
            merge = store.reserve_attempt(identity, EffectName.MERGE)
            assert merge.granted
            assert store.record_confirmed_complete(
                identity,
                EffectName.MERGE,
                merge.attempt_id,
                merge.generation,
                EffectReceipt(
                    ConfirmationSource.STATE_OBSERVATION,
                    target_head_sha=new_head,
                    merge_commit_sha="new-merge",
                ),
            )
            return real_attempt_approval(*args, **kwargs)

        with (
            patch("src.auto_coder.merge_operation_state.get_merge_operation_store", return_value=store),
            patch("src.auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
            patch("src.auto_coder.pr_processor.get_speculative_jules_lifecycle", return_value=None),
            patch("src.auto_coder.merge_operation_adapter.attempt_approval", side_effect=settle_new_head_before_reservation),
            patch("src.auto_coder.pr_processor._close_linked_issues") as close_linked,
        ):
            assert _merge_pr("owner/repo", 123, {}, config) is False
            api.pulls.create_review.assert_not_called()
            api.pulls.merge.assert_not_called()
            close_linked.assert_not_called()

            pr["head"]["sha"] = new_head
            install_pr_history(client, new_head)
            assert _merge_pr("owner/repo", 123, {}, config) is True

        close_linked.assert_called_once_with("owner/repo", 123, client, confirmed_merge_commit_sha="new-merge")
        api.pulls.create_review.assert_not_called()
        api.pulls.merge.assert_not_called()

    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_stale_invocation_cannot_reserve_new_head_approval(
        self,
        mock_github_client_class,
        mock_get_ghapi_client,
        mock_get_ghapi_client_adapter,
        tmp_path,
    ):
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.merge_operation_adapter import attempt_approval as real_attempt_approval
        from src.auto_coder.merge_operation_state import EffectName, EffectState, MergeOperationIdentity, MergeOperationStore
        from src.auto_coder.pr_processor import _merge_pr

        config = AutomationConfig()
        config.MERGE_METHOD = "--squash"
        client = MagicMock(token="personal-token")
        mock_github_client_class.get_instance.return_value = client
        old_head, new_head = "a" * 40, "b" * 40
        install_pr_history(client, old_head)
        api = MagicMock()
        pr = {
            "number": 123,
            "user": {"login": "dependabot[bot]"},
            "head": {"ref": "dependabot/pip/pkg", "sha": old_head},
        }
        api.pulls.get.return_value = pr
        api.pulls.list_reviews.return_value = []
        api.pulls.merge.return_value = {"merged": True, "sha": "new-merge"}
        mock_get_ghapi_client.return_value = api
        mock_get_ghapi_client_adapter.return_value = api
        store = MergeOperationStore(db_path=tmp_path / "merge_ops.db")
        identity = MergeOperationIdentity("https://api.github.com", "owner/repo", 123)
        transitioned = False

        def advance_head_before_approval_reservation(*args, **kwargs):
            nonlocal transitioned
            if not transitioned:
                transitioned = True
                store.get_or_create(
                    identity,
                    expected_head_sha=new_head,
                    merge_method="squash",
                    approval_credential_role="auto-coder-bot",
                    reviewer_identity="auto-coder-reviewer[bot]",
                    needs_approval=True,
                )
            return real_attempt_approval(*args, **kwargs)

        with (
            patch("src.auto_coder.merge_operation_state.get_merge_operation_store", return_value=store),
            patch("src.auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
            patch("src.auto_coder.pr_processor.get_speculative_jules_lifecycle", return_value=None),
            patch(
                "src.auto_coder.merge_operation_adapter.attempt_approval",
                side_effect=advance_head_before_approval_reservation,
            ),
            patch("src.auto_coder.pr_processor._close_linked_issues") as close_linked,
        ):
            assert _merge_pr("owner/repo", 123, {}, config) is False
            active = store.get(identity)
            assert active.expected_head_sha == new_head
            assert active.effect(EffectName.APPROVAL).state is EffectState.NOT_ATTEMPTED
            assert active.effect(EffectName.APPROVAL).attempt_id == ""
            assert active.effect(EffectName.MERGE).state is EffectState.NOT_ATTEMPTED
            api.pulls.create_review.assert_not_called()
            api.pulls.merge.assert_not_called()
            close_linked.assert_not_called()

            pr["head"]["sha"] = new_head
            install_pr_history(client, new_head)
            api.pulls.list_reviews.return_value = [
                {
                    "id": 12,
                    "state": "APPROVED",
                    "commit_id": new_head,
                    "user": {"login": "auto-coder-reviewer[bot]"},
                }
            ]
            assert _merge_pr("owner/repo", 123, {}, config) is True

        api.pulls.create_review.assert_not_called()
        api.pulls.merge.assert_called_once_with("owner", "repo", 123, merge_method="squash", sha=new_head)
        close_linked.assert_called_once_with("owner/repo", 123, client, confirmed_merge_commit_sha="new-merge")

    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    def test_stale_approved_invocation_cannot_reserve_new_head_merge(
        self,
        mock_github_client_class,
        mock_get_ghapi_client,
        mock_get_ghapi_client_adapter,
        tmp_path,
    ):
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.merge_operation_adapter import attempt_merge as real_attempt_merge
        from src.auto_coder.merge_operation_state import EffectName, EffectState, MergeOperationIdentity, MergeOperationStore
        from src.auto_coder.pr_processor import _merge_pr

        config = AutomationConfig()
        config.MERGE_METHOD = "--squash"
        client = MagicMock(token="personal-token")
        mock_github_client_class.get_instance.return_value = client
        old_head, new_head = "a" * 40, "b" * 40
        install_pr_history(client, old_head)
        api = MagicMock()
        pr = {
            "number": 123,
            "user": {"login": "dependabot[bot]"},
            "head": {"ref": "dependabot/pip/pkg", "sha": old_head},
        }
        api.pulls.get.return_value = pr
        api.pulls.list_reviews.return_value = [
            {
                "id": 11,
                "state": "APPROVED",
                "commit_id": old_head,
                "user": {"login": "auto-coder-reviewer[bot]"},
            }
        ]
        api.pulls.merge.return_value = {"merged": True, "sha": "new-merge"}
        mock_get_ghapi_client.return_value = api
        mock_get_ghapi_client_adapter.return_value = api
        store = MergeOperationStore(db_path=tmp_path / "merge_ops.db")
        identity = MergeOperationIdentity("https://api.github.com", "owner/repo", 123)
        store.get_or_create(
            identity,
            expected_head_sha=old_head,
            merge_method="squash",
            approval_credential_role="auto-coder-bot",
            reviewer_identity="auto-coder-reviewer[bot]",
            needs_approval=False,
        )
        transitioned = False

        def advance_head_before_merge_reservation(*args, **kwargs):
            nonlocal transitioned
            if not transitioned:
                transitioned = True
                store.get_or_create(
                    identity,
                    expected_head_sha=new_head,
                    merge_method="squash",
                    approval_credential_role="auto-coder-bot",
                    reviewer_identity="auto-coder-reviewer[bot]",
                    needs_approval=True,
                )
            return real_attempt_merge(*args, **kwargs)

        with (
            patch("src.auto_coder.merge_operation_state.get_merge_operation_store", return_value=store),
            patch("src.auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
            patch("src.auto_coder.pr_processor.get_speculative_jules_lifecycle", return_value=None),
            patch(
                "src.auto_coder.merge_operation_adapter.attempt_merge",
                side_effect=advance_head_before_merge_reservation,
            ),
            patch("src.auto_coder.pr_processor._close_linked_issues") as close_linked,
        ):
            assert _merge_pr("owner/repo", 123, {}, config) is False
            active = store.get(identity)
            assert active.expected_head_sha == new_head
            assert active.effect(EffectName.APPROVAL).state is EffectState.NOT_NEEDED
            assert active.effect(EffectName.MERGE).state is EffectState.NOT_ATTEMPTED
            assert active.effect(EffectName.MERGE).attempt_id == ""
            api.pulls.create_review.assert_not_called()
            api.pulls.merge.assert_not_called()
            close_linked.assert_not_called()

            pr["head"]["sha"] = new_head
            install_pr_history(client, new_head)
            api.pulls.list_reviews.return_value = [
                {
                    "id": 12,
                    "state": "APPROVED",
                    "commit_id": new_head,
                    "user": {"login": "auto-coder-reviewer[bot]"},
                }
            ]
            assert _merge_pr("owner/repo", 123, {}, config) is True

        api.pulls.create_review.assert_not_called()
        api.pulls.merge.assert_called_once_with("owner", "repo", 123, merge_method="squash", sha=new_head)
        close_linked.assert_called_once_with("owner/repo", 123, client, confirmed_merge_commit_sha="new-merge")

    def test_ordinary_controller_merge_rejects_same_reviewer_app(self, tmp_path):
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.github_controller_auth import ControllerIdentity
        from src.auto_coder.pr_processor import _merge_pr
        from src.auto_coder.util.gh_cache import GitHubClient

        api = MagicMock()
        head_sha = "d" * 40
        api.pulls.get.return_value = {
            "number": 123,
            "user": {"login": "human"},
            "head": {"ref": "topic", "sha": head_sha},
        }
        client = GitHubClient(auth_provider=MagicMock(), repository="owner/repo")
        client.api_for = MagicMock(return_value=api)
        client.get_authenticated_controller_identity = MagicMock(return_value=ControllerIdentity("controller[bot]", account_id=1, app_id=77))
        install_pr_history(client, head_sha)

        with (
            self._patch_merge_operation_store(tmp_path),
            patch("src.auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
            patch("src.auto_coder.pr_processor.get_speculative_jules_lifecycle", return_value=None),
            patch("src.auto_coder.pr_processor.resolve_reviewer_app_identity") as reviewer,
        ):
            reviewer.return_value.login = "reviewer[bot]"
            reviewer.return_value.app_id = 77
            assert _merge_pr("owner/repo", 123, {}, AutomationConfig(), github_client=client) is False

        api.pulls.merge.assert_not_called()

    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    @patch("src.auto_coder.pr_processor._get_allowed_merge_methods")
    def test_merge_pr_no_approve_regular_user(self, mock_get_allowed_methods, mock_github_client_class, mock_get_ghapi_client, mock_get_ghapi_client_adapter, tmp_path):
        """Test that _merge_pr does not auto-approve PRs from regular users."""
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.pr_processor import _merge_pr

        # Setup config
        config = AutomationConfig()
        config.MERGE_METHOD = "--squash"

        # Mock GitHubClient
        mock_instance = MagicMock()
        mock_instance.token = "fake-token"
        mock_github_client_class.get_instance.return_value = mock_instance

        # Mock GhApi client
        mock_api = MagicMock()
        mock_get_ghapi_client.return_value = mock_api
        mock_get_ghapi_client_adapter.return_value = mock_api

        head_sha = "b" * 40
        install_pr_history(mock_instance, head_sha)

        # Mock regular user PR info
        mock_pr_info = {"number": 124, "body": "<!-- auto-coder:local-llm -->", "user": {"login": "some-developer"}, "head": {"ref": "feature/some-feature", "sha": head_sha}}
        mock_api.pulls.get.return_value = mock_pr_info

        # Mock successful merge
        mock_api.pulls.merge.return_value = {"merged": True, "sha": "mergedsha"}

        with self._patch_merge_operation_store(tmp_path), patch("src.auto_coder.pr_processor._close_linked_issues"):

            result = _merge_pr("owner/repo", 124, {}, config)

            # Assertions
            assert result is True
            # Verify auto-approval review was NOT created
            mock_api.pulls.create_review.assert_not_called()
            # Verify merge was called for the expected head
            mock_api.pulls.merge.assert_called_once_with("owner", "repo", 124, merge_method="squash", sha=head_sha)

    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    @patch("src.auto_coder.pr_processor._get_allowed_merge_methods")
    def test_merge_pr_fallback_methods(self, mock_get_allowed_methods, mock_github_client_class, mock_get_ghapi_client, mock_get_ghapi_client_adapter, tmp_path):
        """A definitive, cause-specified rejection may fall back to a currently allowed alternate method."""
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.pr_processor import _merge_pr

        # Setup config
        config = AutomationConfig()
        config.MERGE_METHOD = "--squash"

        # Mock GitHubClient
        mock_instance = MagicMock()
        mock_instance.token = "fake-token"
        mock_github_client_class.get_instance.return_value = mock_instance

        # Mock GhApi client
        mock_api = MagicMock()
        mock_get_ghapi_client.return_value = mock_api
        mock_get_ghapi_client_adapter.return_value = mock_api

        head_sha = "c" * 40
        install_pr_history(mock_instance, head_sha)

        # Mock PR info: squash is disallowed by current repo settings, so
        # 405 is a definitive, cause-specified rejection that may fall back
        # to the currently allowed --merge method (REQ-007). It remains
        # mergeable throughout (no conflict).
        mock_pr_info = {"number": 125, "body": "<!-- auto-coder:local-llm -->", "user": {"login": "some-developer"}, "head": {"ref": "feature/some-feature", "sha": head_sha}, "mergeable": True}
        mock_api.pulls.get.return_value = mock_pr_info

        # Mock allowed merge methods: squash (the selected method) is no
        # longer allowed; merge is.
        mock_get_allowed_methods.return_value = ["--merge"]

        from src.auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, GitHubRequestContext, GitHubRequestError, GitHubRequestOutcome, GitHubResponseMetadata, RequestProvenance

        def make_405() -> GitHubRequestError:
            context = GitHubRequestContext(operation_id="op", attempt_id="attempt", subsystem="test", api_origin="https://api.github.com", method="PUT", kind="mutation", endpoint_template="/pulls/{n}/merge")
            outcome = GitHubRequestOutcome(context=context, status=405, classification=GitHubApiOutcome.REMOTE_ERROR, provenance=RequestProvenance.NETWORK, delivery=DeliveryCertainty.HTTP_RESPONSE_RECEIVED, metadata=GitHubResponseMetadata(), elapsed_ms=1.0, message="Method Not Allowed")
            return GitHubRequestError(outcome)

        def fake_merge(owner, repo, pr_number, merge_method, sha):
            if merge_method == "squash":
                raise make_405()
            elif merge_method == "merge":
                return {"merged": True, "sha": "mergedsha"}
            return {"merged": False}

        mock_api.pulls.merge.side_effect = fake_merge

        with (
            self._patch_merge_operation_store(tmp_path),
            patch("src.auto_coder.pr_processor._close_linked_issues"),
        ):
            result = _merge_pr("owner/repo", 125, {}, config)

        # Assertions
        assert result is True
        # Verify primary method was tried
        mock_api.pulls.merge.assert_any_call("owner", "repo", 125, merge_method="squash", sha=head_sha)
        # Verify fallback method was tried and succeeded
        mock_api.pulls.merge.assert_any_call("owner", "repo", 125, merge_method="merge", sha=head_sha)

    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    @patch("src.auto_coder.pr_processor._get_allowed_merge_methods")
    def test_merge_pr_skips_conflict_resolution_for_dependabot(self, mock_get_allowed_methods, mock_github_client_class, mock_get_ghapi_client, mock_get_ghapi_client_adapter, tmp_path):
        """Merge conflicts of Dependabot PRs must not trigger conflict resolution."""
        from src.auto_coder.automation_config import AutomationConfig, PRProcessingOutcome
        from src.auto_coder.pr_processor import MergeRouteDisposition, _merge_pr

        config = AutomationConfig()
        config.MERGE_METHOD = "--squash"

        mock_instance = MagicMock()
        mock_instance.token = "fake-token"
        mock_github_client_class.get_instance.return_value = mock_instance

        mock_api = MagicMock()
        mock_get_ghapi_client.return_value = mock_api
        mock_get_ghapi_client_adapter.return_value = mock_api

        head_sha = "d" * 40
        install_pr_history(mock_instance, head_sha)

        # Dependabot PR that cannot be merged because of conflicts (409, a
        # definitive rejection that supersedes the operation and is then
        # observed to be a real conflict on a fresh re-check).
        mock_api.pulls.get.return_value = {
            "number": 126,
            "user": {"login": "dependabot[bot]"},
            "head": {"ref": "dependabot/pip/requests-2.32.0", "sha": head_sha},
            "mergeable": False,
        }
        mock_api.pulls.list_reviews.return_value = []
        mock_api.pulls.create_review.return_value = {
            "id": 1,
            "state": "APPROVED",
            "commit_id": head_sha,
            "user": {"login": "auto-coder-reviewer[bot]"},
        }

        from src.auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, GitHubRequestContext, GitHubRequestError, GitHubRequestOutcome, GitHubResponseMetadata, RequestProvenance

        context = GitHubRequestContext(operation_id="op", attempt_id="attempt", subsystem="test", api_origin="https://api.github.com", method="PUT", kind="mutation", endpoint_template="/pulls/{n}/merge")
        outcome = GitHubRequestOutcome(context=context, status=405, classification=GitHubApiOutcome.REMOTE_ERROR, provenance=RequestProvenance.NETWORK, delivery=DeliveryCertainty.HTTP_RESPONSE_RECEIVED, metadata=GitHubResponseMetadata(), elapsed_ms=1.0, message="Method Not Allowed")
        mock_api.pulls.merge.side_effect = GitHubRequestError(outcome)
        mock_get_allowed_methods.return_value = []

        with (
            self._patch_merge_operation_store(tmp_path),
            patch("src.auto_coder.pr_processor._resolve_pr_merge_conflicts") as mock_resolve,
            patch("src.auto_coder.pr_processor._close_linked_issues"),
        ):
            disposition = MergeRouteDisposition()
            result = _merge_pr("owner/repo", 126, {}, config, route_disposition=disposition)

        assert result is False
        assert disposition.outcome is PRProcessingOutcome.FAILED
        assert disposition.reason == "Definitive merge rejection"
        mock_resolve.assert_not_called()

    @patch("src.auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    @patch("src.auto_coder.pr_processor._get_allowed_merge_methods", return_value=[])
    def test_definitive_rejection_never_messages_historical_jules_session(
        self,
        _allowed_methods,
        github_client_class,
        get_ghapi_client,
        get_ghapi_client_adapter,
        tmp_path,
    ):
        """The production merge sender leaves a conflicted Jules session inert."""
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.pr_processor import _merge_pr
        from src.auto_coder.util.github_request_outcome import (
            DeliveryCertainty,
            GitHubApiOutcome,
            GitHubRequestContext,
            GitHubRequestError,
            GitHubRequestOutcome,
            GitHubResponseMetadata,
            RequestProvenance,
        )

        github_client_class.get_instance.return_value.token = "token"
        api = MagicMock()
        get_ghapi_client.return_value = api
        get_ghapi_client_adapter.return_value = api
        head_sha = "e" * 40
        install_pr_history(github_client_class.get_instance.return_value, head_sha)
        api.pulls.get.return_value = {
            "number": 127,
            "user": {"login": "google-labs-jules"},
            "body": "https://jules.google.com/session/historical-conflict",
            "head": {"sha": head_sha},
            "mergeable": False,
        }
        context = GitHubRequestContext(
            operation_id="op",
            attempt_id="attempt",
            subsystem="test",
            api_origin="https://api.github.com",
            method="PUT",
            kind="mutation",
            endpoint_template="/pulls/{n}/merge",
        )
        outcome = GitHubRequestOutcome(
            context=context,
            status=405,
            classification=GitHubApiOutcome.REMOTE_ERROR,
            provenance=RequestProvenance.NETWORK,
            delivery=DeliveryCertainty.HTTP_RESPONSE_RECEIVED,
            metadata=GitHubResponseMetadata(),
            elapsed_ms=1.0,
            message="Method Not Allowed",
        )
        api.pulls.merge.side_effect = GitHubRequestError(outcome)

        with (
            self._patch_merge_operation_store(tmp_path),
            patch("src.auto_coder.pr_processor.get_speculative_jules_lifecycle", return_value=None),
            patch("src.auto_coder.pr_processor._extract_session_id_from_pr_body", side_effect=AssertionError("historical session binding read")),
        ):
            assert _merge_pr("owner/repo", 127, {}, AutomationConfig()) is False

        api.pulls.merge.assert_called_once()


class TestUpdateWithBaseBranchDependabot:
    """Dependency-bot PRs must never have their merge conflicts resolved."""

    @patch("src.auto_coder.pr_processor.cmd")
    def test_update_with_base_branch_skips_dependabot_conflicts(self, mock_cmd):
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.pr_processor import _update_with_base_branch
        from src.auto_coder.utils import CommandResult

        mock_cmd.run_command.side_effect = [
            CommandResult(True, "", "", 0),  # git fetch origin
            CommandResult(True, "3\n", "", 0),  # rev-list --count
            CommandResult(False, "CONFLICT", "", 1),  # git merge
            CommandResult(True, "", "", 0),  # git merge --abort
        ]

        pr_data = {
            "number": 4242,
            "base_branch": "main",
            "title": "Bump requests from 2.31.0 to 2.32.0",
            "body": "",
            "author": {"login": "dependabot[bot]"},
        }

        client = Mock()
        install_pr_history(client, "controlled-dependabot-head")
        with patch("src.auto_coder.conflict_resolver._perform_base_branch_merge_and_conflict_resolution") as mock_perform:
            actions = _update_with_base_branch("owner/repo", pr_data, AutomationConfig(), github_client=client)

        mock_perform.assert_not_called()
        assert any("Skipping conflict resolution" in action for action in actions)
        assert "ACTION_FLAG:SKIP_ANALYSIS" in actions
        assert mock_cmd.run_command.call_args_list[-1][0][0] == ["git", "merge", "--abort"]


class TestResolvePRMergeConflictsDependabot:
    """_resolve_pr_merge_conflicts must bail out for dependency-bot PRs."""

    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("src.auto_coder.pr_processor.GitHubClient")
    @patch("src.auto_coder.pr_processor.cmd")
    def test_resolve_pr_merge_conflicts_skips_dependabot(self, mock_cmd, mock_github_client_class, mock_get_ghapi_client):
        from src.auto_coder.automation_config import AutomationConfig
        from src.auto_coder.pr_processor import _resolve_pr_merge_conflicts
        from src.auto_coder.utils import CommandResult

        mock_instance = MagicMock()
        mock_instance.token = "fake-token"
        mock_github_client_class.get_instance.return_value = mock_instance

        mock_api = MagicMock()
        mock_get_ghapi_client.return_value = mock_api
        mock_api.pulls.get.return_value = {
            "number": 4242,
            "user": {"login": "dependabot[bot]"},
            "base": {"ref": "main"},
        }

        mock_cmd.run_command.return_value = CommandResult(True, "", "", 0)

        with patch("src.auto_coder.pr_processor._checkout_pr_branch") as mock_checkout:
            assert _resolve_pr_merge_conflicts("owner/repo", 4242, AutomationConfig()) is False

        mock_checkout.assert_not_called()


class TestPRMergeChecksInProgress:
    """Normal CI waiting retains durable fallback and webhook wake ownership."""

    @pytest.mark.parametrize("receipts,wake", [((), 400), ((130,), 132), ((130, 131, 131.5), 133.5), (tuple(range(130, 141)), 140)])
    @patch("src.auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=False)
    @patch("src.auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "CLEAN"})
    @patch("src.auto_coder.pr_processor._reject_unsafe_codex_cloud_pr")
    def test_checks_in_progress_retains_durable_ci_wake(self, mock_unsafe, mock_merge_status, mock_should_continue, tmp_path, receipts, wake):
        import os

        from src.auto_coder.automation_config import AutomationConfig, ProcessedPRResult, PRProcessingOutcome
        from src.auto_coder.entity_invalidation import CIWebhookDelivery, DurableInvalidationQueue
        from src.auto_coder.github_controller_auth import ControllerIdentity
        from src.auto_coder.pr_processor import _handle_pr_merge

        mock_unsafe.return_value = MagicMock(metadata_error=None, closed=False, authoritative_pr_data=None, actions=[])
        mock_gh = MagicMock()
        mock_gh.get_authenticated_controller_identity.return_value = ControllerIdentity("controller", account_id=701)
        mock_gh.get_pr_review_threads_strict.return_value = []

        db_path = tmp_path / "invalidation.sqlite3"
        queue = DurableInvalidationQueue(db_path)
        head_sha = "c" * 40
        queue.ensure_ci_watch("owner/repo", 55, head_sha, "", now=100)
        assert queue.promote_due_ci_watches("owner/repo", now=100) == 1
        claim = queue.claim("owner/repo")
        assert claim is not None and queue.begin_processing(claim)

        config = AutomationConfig()
        pr_data = {"number": 55, "head": {"sha": head_sha}}
        status = ProcessedPRResult(pr_data=pr_data)

        with patch.dict(os.environ, {"AUTO_CODER_INVALIDATION_DB": str(db_path)}):
            with (
                patch("src.auto_coder.entity_invalidation.time.time", return_value=120),
                patch(
                    "src.auto_coder.pr_processor._check_github_actions_status",
                    side_effect=authoritative_ci_status(success=False, ids=[1], in_progress=True),
                ) as ci_read,
                patch("src.auto_coder.pr_processor._merge_pr") as merge,
            ):
                actions = _handle_pr_merge(mock_gh, "owner/repo", pr_data, config, {}, processing_status=status)
                assert any("GitHub Actions checks are still in progress for PR #55" in a for a in actions)
                assert status.outcome == PRProcessingOutcome.DEFERRED
                assert queue.complete(claim) is False
                assert ci_read.call_count == 1
                merge.assert_not_called()
                assert queue._connection.execute("SELECT last_attempt_at, next_reconcile_at FROM ci_watches").fetchone() == (100, 400)

                # Reopen the real database: elapsed time and restart must not
                # manufacture another evaluation before the retained deadline.
                queue = DurableInvalidationQueue(db_path)
                queue.recover("owner/repo")
                for index, receipt in enumerate(receipts):
                    assert queue.accept_ci_delivery(CIWebhookDelivery("owner/repo", str(index), "check_run", "completed", (55,), head_sha), now=receipt)
                assert queue._connection.execute("SELECT next_reconcile_at FROM ci_watches").fetchone() == (wake,)
                with patch("src.auto_coder.entity_invalidation.time.time", return_value=wake - 0.01):
                    assert queue.promote_due_ci("owner/repo") == 0
                    assert queue.promote_due_ci_watches("owner/repo") == 0
                    assert queue.claim("owner/repo") is None
                assert ci_read.call_count == 1
                with patch("src.auto_coder.entity_invalidation.time.time", return_value=wake):
                    assert queue.promote_due_ci("owner/repo") == int(bool(receipts))
                    assert queue.promote_due_ci_watches("owner/repo") == int(not receipts)
                    followup = queue.claim("owner/repo")
                    assert followup is not None and queue.begin_processing(followup)
                    _handle_pr_merge(mock_gh, "owner/repo", pr_data, config, {}, processing_status=status)
                    assert queue.complete(followup) is False
                assert ci_read.call_count == 2
                merge.assert_not_called()
                assert queue._connection.execute("SELECT last_attempt_at, next_reconcile_at FROM ci_watches").fetchone() == (wake, wake + 300)
                queue = DurableInvalidationQueue(db_path)
                queue.recover("owner/repo")
                assert queue.promote_due_ci_watches("owner/repo", now=wake + 299.99) == 0
                assert queue.claim("owner/repo") is None


def test_controller_branch_origin_reaches_local_conflict_repair():
    from src.auto_coder.automation_config import AutomationConfig
    from src.auto_coder.github_controller_auth import ControllerIdentity
    from src.auto_coder.pr_processor import PRRepairResult, RepairDisposition, _update_with_base_branch
    from src.auto_coder.utils import CommandResult

    client = Mock()
    install_pr_history(client, "a" * 40)
    client.get_authenticated_controller_identity.return_value = ControllerIdentity("auto-coder[bot]", account_id=101, app_id=7)
    pr_data = {
        "number": 4243,
        "base_branch": "main",
        "body": "",
        "user": {"login": "auto-coder[bot]", "id": 101},
        "head": {"ref": "issue-123", "sha": "a" * 40},
    }
    commands = [
        CommandResult(True, "", "", 0),
        CommandResult(True, "3\n", "", 0),
        CommandResult(False, "CONFLICT", "", 1),
    ]

    with (
        patch("src.auto_coder.pr_processor.cmd.run_command", side_effect=commands),
        patch(
            "src.auto_coder.pr_processor._dispatch_cloud_conflict_repair",
            return_value=PRRepairResult(RepairDisposition.REFUSED, reason="not cloud"),
        ),
        patch(
            "src.auto_coder.conflict_resolver._perform_base_branch_merge_and_conflict_resolution",
            return_value=True,
        ) as perform,
        patch(
            "src.auto_coder.pr_processor._dispatch_local_conflict_repair",
            side_effect=lambda _repo, _pr, operation: PRRepairResult(RepairDisposition.APPLIED if operation() else RepairDisposition.FAILED),
        ),
    ):
        actions = _update_with_base_branch("owner/repo", pr_data, AutomationConfig(), client)

    perform.assert_called_once()
    assert not any("dependency-bot PR" in action for action in actions)


def test_controller_branch_origin_reaches_definitive_merge_conflict_route():
    from unittest.mock import MagicMock, patch

    from src.auto_coder.automation_config import AutomationConfig
    from src.auto_coder.github_controller_auth import ControllerIdentity
    from src.auto_coder.pr_processor import (
        PRRepairResult,
        RepairDisposition,
        _handle_definitive_merge_rejection,
    )

    client = MagicMock()
    client.get_authenticated_controller_identity.return_value = ControllerIdentity("auto-coder[bot]", account_id=101, app_id=7)
    api = MagicMock()
    api.pulls.get.return_value = {
        "number": 127,
        "user": {"login": "auto-coder[bot]", "id": 101},
        "body": "",
        "head": {"ref": "issue-123", "sha": "d" * 40},
        "mergeable": False,
    }
    admitted = PRRepairResult(RepairDisposition.ACCEPTED_OR_UNCERTAIN, reason="queued")
    with (
        patch(
            "src.auto_coder.pr_processor._dispatch_cloud_conflict_repair",
            return_value=PRRepairResult(RepairDisposition.REFUSED, reason="not cloud"),
        ),
        patch(
            "src.auto_coder.pr_processor._offer_selected_local_pr_repair",
            return_value=admitted,
        ) as local_offer,
    ):
        assert (
            _handle_definitive_merge_rejection(
                "owner/repo",
                127,
                AutomationConfig(),
                client,
                api,
                "owner",
                "repo",
                MagicMock(),
                MagicMock(),
                MagicMock(),
                "d" * 40,
            )
            is False
        )

    local_offer.assert_called_once()


def test_participating_dependabot_reaches_definitive_merge_conflict_handoff(tmp_path):
    from src.auto_coder.github_controller_auth import ControllerIdentity
    from src.auto_coder.local_job_handoff import DependabotRepairParticipation, LocalJobStore
    from src.auto_coder.pr_processor import (
        LocalPRRepairContext,
        PRRepairResult,
        RepairDisposition,
        _handle_definitive_merge_rejection,
        local_pr_repair_context,
    )

    repository = "owner/repo"
    pr_number = 129
    head = "e" * 40
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    store.record_dependabot_repair_participation(DependabotRepairParticipation(repository, pr_number, repository, "dependabot/pip/pkg-2", head, repository, "main", "base", "check:9"))
    client = MagicMock()
    client.get_authenticated_controller_identity.return_value = ControllerIdentity("auto-coder[bot]", account_id=101, app_id=7)
    api = MagicMock()
    api.pulls.get.return_value = {
        "number": pr_number,
        "user": {"login": "dependabot[bot]"},
        "body": "",
        "head": {"ref": "dependabot/pip/pkg-2", "sha": head, "repo": {"full_name": repository}},
        "base": {"ref": "main", "sha": "base", "repo": {"full_name": repository}},
        "mergeable": False,
    }
    admitted = PRRepairResult(RepairDisposition.ACCEPTED_OR_UNCERTAIN, reason="queued")
    with (
        local_pr_repair_context(LocalPRRepairContext(store, "execution-1")),
        patch("src.auto_coder.pr_processor._dispatch_cloud_conflict_repair", return_value=PRRepairResult(RepairDisposition.REFUSED, reason="not cloud")),
        patch("src.auto_coder.pr_processor._offer_selected_local_pr_repair", return_value=admitted) as local_offer,
    ):
        assert _handle_definitive_merge_rejection(repository, pr_number, AutomationConfig(), client, api, "owner", "repo", MagicMock(), MagicMock(), MagicMock(), head) is False

    local_offer.assert_called_once()
    assert local_offer.call_args.args[2].value == "merge_conflict"


def test_participating_dependabot_reaches_durable_mergeability_remediation(tmp_path):
    from src.auto_coder.local_job_handoff import DependabotRepairParticipation, LocalJobStore
    from src.auto_coder.pr_processor import LocalPRRepairContext, PRRepairResult, RepairDisposition, _start_mergeability_remediation, local_pr_repair_context

    repository = "owner/repo"
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    store.record_dependabot_repair_participation(DependabotRepairParticipation(repository, 128, repository, "dependabot/pkg", "head", repository, "main", "base", "check:1"))
    client = Mock()
    client.get_authenticated_controller_identity.return_value = None
    client.api_for.return_value.pulls.get.return_value = {
        "number": 128,
        "user": {"login": "dependabot[bot]"},
        "head": {"ref": "dependabot/pkg", "sha": "head", "repo": {"full_name": repository}},
        "base": {"ref": "main", "sha": "base", "repo": {"full_name": repository}},
    }
    admitted = PRRepairResult(RepairDisposition.ACCEPTED_OR_UNCERTAIN, reason="queued")
    with (
        local_pr_repair_context(LocalPRRepairContext(store, "execution-1")),
        patch("src.auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("src.auto_coder.pr_processor._admit_ordinary_cloud_conflict_handoff", return_value=None),
        patch("src.auto_coder.pr_processor._offer_selected_local_pr_repair", return_value=admitted) as offer,
        patch("src.auto_coder.pr_processor._checkout_pr_branch") as checkout,
    ):
        actions = _start_mergeability_remediation(128, "DIRTY", repository, client)
    offer.assert_called_once()
    checkout.assert_not_called()
    assert actions.repair_result is admitted


def test_controller_branch_origin_reaches_durable_mergeability_remediation():
    from src.auto_coder.github_controller_auth import ControllerIdentity
    from src.auto_coder.pr_processor import (
        PRRepairResult,
        RepairDisposition,
        _start_mergeability_remediation,
    )

    client = Mock(token="unused-personal-token")
    client.get_authenticated_controller_identity.return_value = ControllerIdentity("auto-coder[bot]", account_id=101, app_id=7)
    api = Mock()
    client.api_for.return_value = api
    api.pulls.get.return_value = {
        "number": 128,
        "user": {"login": "auto-coder[bot]", "id": 101},
        "body": "",
        "head": {
            "ref": "issue-123",
            "sha": "d" * 40,
            "repo": {"full_name": "owner/repo"},
        },
        "base": {
            "ref": "main",
            "sha": "e" * 40,
            "repo": {"full_name": "owner/repo"},
        },
    }
    admitted = PRRepairResult(RepairDisposition.ACCEPTED_OR_UNCERTAIN, reason="queued")

    with (
        patch("src.auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("src.auto_coder.pr_processor.GitHubClient.get_instance") as singleton,
        patch(
            "src.auto_coder.pr_processor._offer_selected_local_pr_repair",
            return_value=admitted,
        ) as local_offer,
    ):
        actions = _start_mergeability_remediation(
            128,
            "DIRTY",
            "owner/repo",
            client,
        )

    singleton.assert_not_called()
    local_offer.assert_called_once_with(
        "owner/repo",
        {**api.pulls.get.return_value, "number": 128},
        ANY,
        client,
        conflict_eligible=True,
    )
    assert actions.repair_result is admitted
