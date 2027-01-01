"""Tests for issue_processor branch creation behavior."""

import json
from contextlib import contextmanager
from html import unescape
from unittest.mock import MagicMock, Mock, patch

import pytest

from src.auto_coder.automation_config import AutomationConfig
from src.auto_coder.dispatch_claim_store import DispatchClaimStore
from src.auto_coder.execution_trace import TraceCollector
from src.auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from src.auto_coder.issue_context import extract_lifecycle_directive_issue_references
from src.auto_coder.issue_job_finalizer import PrCreationEvidence, publication_attempt_marker
from src.auto_coder.issue_processor import _apply_issue_actions_directly, _create_pr_for_issue
from src.auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowBindingResult, WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.issue_execution_support import invoke_adopted


def _cmd_result(success=True, stdout="", stderr="", returncode=0):
    class R:
        def __init__(self):
            self.success = success
            self.stdout = stdout
            self.stderr = stderr
            self.returncode = returncode

    return R()


def test_existing_work_branch_not_recreated():
    """Test that when work branch exists locally, it should not be recreated."""
    repo_name = "owner/repo"
    issue_number = 456
    issue_data = {"number": issue_number, "title": "Test Issue"}
    config = AutomationConfig()

    # Capture calls to branch_context
    captured_calls = []

    @contextmanager
    def fake_branch_context(*args, **kwargs):
        captured_calls.append((args, kwargs))
        yield

    @contextmanager
    def fake_label_manager(*_args, **_kwargs):
        yield True

    # CommandExecutor instance in issue_processor module
    with patch("src.auto_coder.issue_processor.cmd") as mock_cmd:
        # Simulate: work branch already exists locally
        # git rev-parse --abbrev-ref HEAD (get current branch)
        # git rev-parse --verify work_branch (check if work branch exists)
        mock_cmd.run_command.side_effect = [
            _cmd_result(success=True, stdout="main", returncode=0),  # get current branch
            _cmd_result(success=True, stdout="issue-456", returncode=0),  # rev-parse work branch exists
        ]

        with patch("src.auto_coder.issue_processor.LabelManager", fake_label_manager):
            with patch("src.auto_coder.issue_processor.BranchManager", fake_branch_context):
                with patch("src.auto_coder.issue_processor.get_current_branch", return_value="main"):
                    with patch("src.auto_coder.issue_processor.get_commit_log", return_value=""):
                        # Minimal GitHub client mock
                        github_client = MagicMock()
                        github_client.get_parent_issue_details.return_value = None  # No parent issue

                        # Avoid deeper execution
                        class DummyLLM:
                            def _run_llm_cli(self, *_args, **_kwargs):
                                return None

                        with patch("src.auto_coder.issue_processor.get_llm_backend_manager", return_value=DummyLLM()):
                            invoke_adopted(
                                _apply_issue_actions_directly,
                                repo_name,
                                issue_data,
                                config,
                                github_client,
                            )

    # Verify that branch_context was called with create_new=False
    assert captured_calls, "branch_context was not called"
    first_args, first_kwargs = captured_calls[0]
    assert first_args[0] == "issue-456"
    assert first_kwargs.get("create_new") is False, "Work branch should not be recreated when it already exists"


def test_missing_work_branch_created_with_correct_base():
    """Test that when work branch doesn't exist, it's created from the correct base branch."""
    repo_name = "owner/repo"
    issue_number = 789
    issue_data = {"number": issue_number, "title": "Test Issue"}
    config = AutomationConfig()

    # Capture calls to branch_context
    captured_calls = []

    @contextmanager
    def fake_branch_context(*args, **kwargs):
        captured_calls.append((args, kwargs))
        yield

    @contextmanager
    def fake_label_manager(*_args, **_kwargs):
        yield True

    # CommandExecutor instance in issue_processor module
    with patch("src.auto_coder.issue_processor.cmd") as mock_cmd:
        # Simulate: work branch does not exist locally
        # git rev-parse --abbrev-ref HEAD (get current branch)
        # git rev-parse --verify work_branch (check if work branch exists)
        mock_cmd.run_command.side_effect = [
            _cmd_result(success=True, stdout="main", returncode=0),  # get current branch
            _cmd_result(success=False, stderr="not found", returncode=1),  # rev-parse work branch missing
        ]

        with patch("src.auto_coder.issue_processor.LabelManager", fake_label_manager):
            with patch("src.auto_coder.issue_processor.BranchManager", fake_branch_context):
                with patch("src.auto_coder.issue_processor.get_current_branch", return_value="main"):
                    with patch("src.auto_coder.issue_processor.get_commit_log", return_value=""):
                        # Minimal GitHub client mock
                        github_client = MagicMock()
                        github_client.get_parent_issue_details.return_value = None  # No parent issue

                        # Avoid deeper execution
                        class DummyLLM:
                            def _run_llm_cli(self, *_args, **_kwargs):
                                return None

                        with patch("src.auto_coder.issue_processor.get_llm_backend_manager", return_value=DummyLLM()):
                            invoke_adopted(
                                _apply_issue_actions_directly,
                                repo_name,
                                issue_data,
                                config,
                                github_client,
                            )

    # Verify that branch_context was called with create_new=True and correct base_branch
    assert captured_calls, "branch_context was not called"
    first_args, first_kwargs = captured_calls[0]
    assert first_args[0] == "issue-789"
    assert first_kwargs.get("create_new") is True, "Work branch should be created when it doesn't exist"
    assert first_kwargs.get("base_branch") == config.MAIN_BRANCH, "Work branch should be created from MAIN_BRANCH when no parent issue"


def _capture_action_prompt_for_issue(issue_number, raw_labels, config=None):
    """Run the production `_apply_issue_actions_directly` path and capture the
    exact `action_prompt` text handed to the LLM CLI, for FTR-1792 regression
    tests that compare it across issue label variants (AS-003)."""
    repo_name = "owner/repo"
    issue_data = {"number": issue_number, "title": "Test Issue", "body": "Test body", "labels": raw_labels}
    config = config or AutomationConfig()

    @contextmanager
    def fake_branch_context(*args, **kwargs):
        yield

    @contextmanager
    def fake_label_manager(*_args, **_kwargs):
        yield True

    captured_prompts = []

    class RecordingLLM:
        def _run_llm_cli(self, prompt, *_args, **_kwargs):
            captured_prompts.append(prompt)
            return None

    with patch("src.auto_coder.issue_processor.cmd") as mock_cmd:
        mock_cmd.run_command.side_effect = [
            _cmd_result(success=True, stdout="main", returncode=0),
            _cmd_result(success=True, stdout=f"issue-{issue_number}", returncode=0),
        ]
        with patch("src.auto_coder.issue_processor.LabelManager", fake_label_manager):
            with patch("src.auto_coder.issue_processor.BranchManager", fake_branch_context):
                with patch("src.auto_coder.issue_processor.get_current_branch", return_value="main"):
                    with patch("src.auto_coder.issue_processor.get_commit_log", return_value=""):
                        github_client = MagicMock()
                        github_client.get_parent_issue_details.return_value = None
                        github_client.get_all_sub_issues.return_value = []

                        with patch("src.auto_coder.issue_processor.get_llm_backend_manager", return_value=RecordingLLM()):
                            invoke_adopted(_apply_issue_actions_directly, repo_name, issue_data, config, github_client)

    assert captured_prompts, "action_prompt was never rendered/sent to the LLM"
    return captured_prompts[0]


class TestIssueActionPromptIgnoresLegacyAutoCoderLabel:
    """FTR-1792 AS-003: the production Issue action prompt (issue_labels text
    variable, label-based template selection, and full rendered text) must be
    identical whether or not the issue also carries the exact retired
    '@auto-coder' label."""

    @pytest.mark.parametrize(
        "meaningful_labels",
        [
            [],
            ["bug"],
            ["urgent", "difficult"],
            ["enhancement", "documentation"],
        ],
    )
    def test_prompt_identical_with_and_without_legacy_label(self, meaningful_labels):
        without_legacy = _capture_action_prompt_for_issue(101, list(meaningful_labels))
        with_legacy = _capture_action_prompt_for_issue(101, list(meaningful_labels) + ["@auto-coder"])
        assert with_legacy == without_legacy

    def test_prompt_never_shows_legacy_label_in_issue_labels_text(self):
        prompt = _capture_action_prompt_for_issue(103, ["bug", "@auto-coder"])
        assert "@auto-coder" not in prompt
        assert "REQ-001: Deliver the agreed product outcome" in prompt

    def test_malicious_alias_cannot_reinterpret_legacy_label_into_prompt_choice(self):
        """AS-005 applied to the issue-side label-to-prompt selector."""
        config = AutomationConfig()
        config.label_prompt_mappings = dict(config.label_prompt_mappings)
        config.label_prompt_mappings["@auto-coder"] = "issue.urgent"
        config.label_priorities = ["@auto-coder"] + list(config.label_priorities)

        prompt = _capture_action_prompt_for_issue(104, ["@auto-coder"], config=config)
        no_labels_prompt = _capture_action_prompt_for_issue(104, [], config=config)
        assert prompt == no_labels_prompt


class TestPRMessageGeneration:
    """Tests for PR message generation with various response formats."""

    def _create_pr_with_message_response(self, repo_name, issue_data, work_branch, base_branch, message_response, github_client, config, *, summary="Test response"):
        """Helper to create PR with a specific message backend response."""

        # Mock the parse function to handle various JSON formats
        def parse_response(response):
            import json
            import re

            try:
                # Try to find JSON in the response using regex (similar to parse_llm_output_as_json)
                json_pattern = r"\{.*\}|\[.*\]"
                match = re.search(json_pattern, response, re.DOTALL)

                if match:
                    json_str = match.group(0)
                else:
                    json_str = response

                # First try to parse the response directly as JSON
                parsed = json.loads(json_str)

                # If it's a list (conversation history), get the last message
                if isinstance(parsed, list) and parsed:
                    last_message = parsed[-1]
                    if isinstance(last_message, dict) and "content" in last_message:
                        content = last_message["content"]
                        # The content might be a JSON string, so try to parse it
                        try:
                            return json.loads(content)
                        except:
                            # If content is not JSON, return it as-is or as a dict
                            return {"title": content, "body": ""}

                return parsed
            except:
                # For non-JSON responses, return a default
                return {"title": "Default", "body": "Default body"}

        with (
            patch("src.auto_coder.issue_processor.run_llm_noedit_prompt") as mock_run_prompt,
            patch("src.auto_coder.issue_processor.parse_llm_output_as_json", side_effect=parse_response),
            patch("src.auto_coder.issue_processor.get_commit_log", return_value=""),
            patch("src.auto_coder.issue_processor.get_current_branch", return_value="main"),
        ):
            mock_run_prompt.return_value = message_response

            result = invoke_adopted(
                _create_pr_for_issue,
                repo_name=repo_name,
                issue_data=issue_data,
                work_branch=work_branch,
                base_branch=base_branch,
                llm_response=summary,
                github_client=github_client,
                config=config,
            )

        return result

    def test_ordinary_fallback_keeps_terminal_pr_reference_literal(self):
        repo = "owner/repo"
        summary = "ACTION_SUMMARY: Updated review related to #42. Printed </pre> & **done**."
        github = Mock()
        github.get_issue.side_effect = lambda _repo, number: {"number": 42, "pull_request": {}} if number == 42 else {"number": 41, "title": "Owning Issue"}
        github.find_pr_by_head_branch.return_value = None
        github.get_pr_closing_issues.return_value = [41]

        with patch("src.auto_coder.issue_processor.get_ghapi_client") as get_api:
            create = get_api.return_value.pulls.create
            create.return_value = {"number": 456, "html_url": f"https://github.com/{repo}/pull/456"}
            result = self._create_pr_with_message_response(repo, {"number": 41, "title": "Owning Issue", "labels": []}, "issue-41", "main", "", github, AutomationConfig(), summary=summary)

        assert "Successfully created PR" in result
        create.assert_called_once()
        body = create.call_args.kwargs["body"]
        assert unescape(body.split("<pre>", 1)[1].split("</pre>", 1)[0]) == summary
        assert "#42" not in body
        assert extract_lifecycle_directive_issue_references(body) == [(None, 41)]

    @pytest.mark.parametrize(
        ("generated_body", "expected_non_closing"),
        (
            (
                "This closes #999 inline. FIXES owner/repo#998. " "Closes #123.\n\nRefs #997",
                ("Refs #999", "Refs owner/repo#998", "Refs #997"),
            ),
            ("Closes #123\n\nOwner-only generated body", ()),
        ),
    )
    def test_create_pr_with_simple_json_response(self, generated_body, expected_non_closing):
        """Test PR creation with a simple JSON response."""
        repo_name = "owner/repo"
        issue_number = 123
        issue_data = {
            "number": issue_number,
            "title": "Test Issue",
            "body": "Test body",
            "labels": [],
        }
        work_branch = f"issue-{issue_number}"
        base_branch = "main"

        config = AutomationConfig()

        # Mock GitHub client
        github_client = Mock()
        github_client.get_pr_closing_issues.return_value = [issue_number]
        github_client.find_pr_by_head_branch.return_value = None

        # Simple JSON response
        json_response = json.dumps({"title": "Fix bug", "body": generated_body})

        # Mock gh pr create
        # Mock gh pr create
        with patch("src.auto_coder.issue_processor.get_ghapi_client") as mock_get_ghapi:
            mock_api = Mock()
            mock_get_ghapi.return_value = mock_api
            mock_api.pulls.create.return_value = {"number": 456, "html_url": f"https://github.com/{repo_name}/pull/456"}

            result = self._create_pr_with_message_response(repo_name, issue_data, work_branch, base_branch, json_response, github_client, config)

            # Verify the PR was created
            assert "Successfully created PR" in result
            # Verify the JSON was parsed correctly
            mock_api.pulls.create.assert_called_once()
            kwargs = mock_api.pulls.create.call_args[1]
            assert kwargs["title"] == "Fix bug"
            assert kwargs["body"].count("Closes #123") == 1
            assert "closes #999" not in kwargs["body"].lower()
            assert "fixes owner/repo#998" not in kwargs["body"].lower()
            for reference in expected_non_closing:
                assert reference in kwargs["body"]

    @pytest.mark.parametrize("closing_directive", ["Closes #42", "Closes: #42", "Closes:#42"])
    def test_non_owner_closing_directive_is_normalized_at_create_boundary(self, closing_directive):
        """Only the owning Issue reaches GitHub as a closing directive."""
        repo_name = "owner/repo"
        issue_data = {
            "number": 41,
            "title": "Owning Issue",
            "body": "Test body",
            "labels": [],
        }
        github_client = Mock()
        github_client.get_issue.side_effect = lambda _repo, number: {
            "number": number,
            "title": f"Issue {number}",
        }
        github_client.get_pr_closing_issues.return_value = [41]
        github_client.find_pr_by_head_branch.return_value = None
        response = json.dumps(
            {
                "title": "Implement Issue 41",
                "body": f"Implementation details. {closing_directive}.",
            }
        )

        with patch("src.auto_coder.issue_processor.get_ghapi_client") as get_api:
            api = Mock()
            get_api.return_value = api
            api.pulls.create.return_value = {
                "number": 456,
                "html_url": f"https://github.com/{repo_name}/pull/456",
            }

            result = self._create_pr_with_message_response(
                repo_name,
                issue_data,
                "issue-41",
                "main",
                response,
                github_client,
                AutomationConfig(),
            )

        assert "Successfully created PR" in result
        api.pulls.create.assert_called_once()
        outgoing_body = api.pulls.create.call_args.kwargs["body"]
        assert extract_lifecycle_directive_issue_references(outgoing_body) == [(None, 41)]
        assert "Closes #42" not in outgoing_body
        assert "Refs #42" in outgoing_body

    def test_create_pr_with_conversation_history(self):
        """Test PR creation with conversation history (list of messages)."""
        repo_name = "owner/repo"
        issue_number = 123
        issue_data = {
            "number": issue_number,
            "title": "Test Issue",
            "body": "Test body",
            "labels": [],
        }
        work_branch = f"issue-{issue_number}"
        base_branch = "main"

        config = AutomationConfig()

        # Mock GitHub client
        github_client = Mock()
        github_client.get_pr_closing_issues.return_value = [issue_number]
        github_client.find_pr_by_head_branch.return_value = None

        # Conversation history with prompt and system messages, followed by final JSON
        # Use json.dumps to create valid JSON
        conversation_list = [
            {"role": "user", "content": "Generate a PR message for issue #123"},
            {"role": "system", "content": "You are a helpful assistant"},
            {"role": "assistant", "content": '{"title": "Fix authentication bug", "body": "Updated authentication logic to handle edge cases with special characters in passwords"}'},
        ]
        conversation_response = json.dumps(conversation_list)

        # Mock gh pr create
        # Mock gh pr create
        with patch("src.auto_coder.issue_processor.get_ghapi_client") as mock_get_ghapi:
            mock_api = Mock()
            mock_get_ghapi.return_value = mock_api
            mock_api.pulls.create.return_value = {"number": 123, "html_url": f"https://github.com/{repo_name}/pull/456"}

            result = self._create_pr_with_message_response(repo_name, issue_data, work_branch, base_branch, conversation_response, github_client, config)

            # Verify the PR was created
            assert "Successfully created PR" in result
            # Verify the JSON from the last message was parsed correctly
            mock_api.pulls.create.assert_called_once()
            kwargs = mock_api.pulls.create.call_args[1]
            assert kwargs["title"] == "Fix authentication bug"

    def test_create_pr_with_text_before_json(self):
        """Test PR creation with text before JSON response."""
        repo_name = "owner/repo"
        issue_number = 123
        issue_data = {
            "number": issue_number,
            "title": "Test Issue",
            "body": "Test body",
            "labels": [],
        }
        work_branch = f"issue-{issue_number}"
        base_branch = "main"

        config = AutomationConfig()

        # Mock GitHub client
        github_client = Mock()
        github_client.get_pr_closing_issues.return_value = [issue_number]
        github_client.find_pr_by_head_branch.return_value = None

        # Response with text before JSON
        response_with_text = 'Here is the PR message:\n{"title": "Update docs", "body": "Updated documentation"}'

        # Mock gh pr create
        # Mock gh pr create
        with patch("src.auto_coder.issue_processor.get_ghapi_client") as mock_get_ghapi:
            mock_api = Mock()
            mock_get_ghapi.return_value = mock_api
            mock_api.pulls.create.return_value = {"number": 123, "html_url": f"https://github.com/{repo_name}/pull/456"}

            result = self._create_pr_with_message_response(repo_name, issue_data, work_branch, base_branch, response_with_text, github_client, config)

            # Verify the PR was created
            assert "Successfully created PR" in result
            # Verify the JSON was extracted and parsed correctly
            mock_api.pulls.create.assert_called_once()
            kwargs = mock_api.pulls.create.call_args[1]
            assert kwargs["title"] == "Update docs"


class TestPRLabelCopying:
    """Integration tests for PR label copying functionality."""

    def _create_pr_with_json_message(self, repo_name, issue_data, work_branch, base_branch, pr_title, pr_body, github_client, config):
        """Helper to create PR with mocked JSON message backend."""
        # Create JSON response
        json_response = '{"title": ' + f'"{pr_title}"' + ', "body": ' + f'"{pr_body}"' + "}"

        with (
            patch("src.auto_coder.issue_processor.run_llm_noedit_prompt") as mock_run_prompt,
            patch("src.auto_coder.issue_processor.parse_llm_output_as_json", return_value={"title": pr_title, "body": pr_body}),
            patch("src.auto_coder.issue_processor.get_commit_log", return_value=""),
            patch("src.auto_coder.issue_processor.get_current_branch", return_value="main"),
        ):
            mock_run_prompt.return_value = json_response

            result = invoke_adopted(
                _create_pr_for_issue,
                repo_name=repo_name,
                issue_data=issue_data,
                work_branch=work_branch,
                base_branch=base_branch,
                llm_response="Test response",
                github_client=github_client,
                config=config,
            )

        return result

    def test_create_pr_for_issue_copies_semantic_labels(self):
        """Test that PR creation copies semantic labels from issue to PR."""
        repo_name = "owner/repo"
        issue_number = 123
        issue_data = {
            "number": issue_number,
            "title": "Test Issue",
            "body": "Test body",
            "labels": ["bug", "urgent", "documentation"],
        }
        work_branch = f"issue-{issue_number}"
        base_branch = "main"
        pr_number = 456

        config = AutomationConfig()
        config.PR_LABEL_COPYING_ENABLED = True

        # Mock GitHub client
        github_client = Mock()
        github_client.get_pr_closing_issues.return_value = [issue_number]
        github_client.find_pr_by_head_branch.return_value = None

        # Mock gh pr create to return PR URL
        # Mock gh pr create to return PR URL
        with patch("src.auto_coder.issue_processor.get_ghapi_client") as mock_get_ghapi:
            mock_api = Mock()
            mock_get_ghapi.return_value = mock_api
            mock_api.pulls.create.return_value = {"number": pr_number, "html_url": f"https://github.com/{repo_name}/pull/{pr_number}"}

            # Call _create_pr_for_issue with JSON message
            result = self._create_pr_with_json_message(
                repo_name,
                issue_data,
                work_branch,
                base_branch,
                "Test PR Title",
                "Test PR body with issue details",
                github_client,
                config,
            )

            # Verify PR was created
            assert f"Successfully created PR for issue #{issue_number}" in result

            # Verify label copying - only urgent label should be propagated
            # Now using generic add_labels method with "pr"
            label_calls = []
            for call in github_client.method_calls:
                if call[0] == "add_labels":
                    label_calls.append(call)

            # Should have at least one call for urgent
            assert len(label_calls) >= 1
            # Verify the label propagated is 'urgent' with "pr"
            assert any(call[0] == "add_labels" and call[1][0] == repo_name and call[1][1] == pr_number and call[1][2] == ["urgent"] and call[2] == {"item_type": "pr"} for call in label_calls)

    def test_create_pr_for_issue_copies_labels_with_aliases(self):
        """Test that PR creation handles label aliases correctly."""
        repo_name = "owner/repo"
        issue_number = 123
        issue_data = {
            "number": issue_number,
            "title": "Test Issue",
            "body": "Test body",
            "labels": ["bugfix", "high-priority", "doc"],  # Aliases
        }
        work_branch = f"issue-{issue_number}"
        base_branch = "main"
        pr_number = 456

        config = AutomationConfig()
        config.PR_LABEL_COPYING_ENABLED = True

        # Mock GitHub client
        github_client = Mock()
        github_client.get_pr_closing_issues.return_value = [issue_number]
        github_client.find_pr_by_head_branch.return_value = None

        # Mock gh pr create to return PR URL
        # Mock gh pr create to return PR URL
        with patch("src.auto_coder.issue_processor.get_ghapi_client") as mock_get_ghapi:
            mock_api = Mock()
            mock_get_ghapi.return_value = mock_api
            mock_api.pulls.create.return_value = {"number": pr_number, "html_url": f"https://github.com/{repo_name}/pull/{pr_number}"}

            # Call _create_pr_for_issue with JSON message
            result = self._create_pr_with_json_message(
                repo_name,
                issue_data,
                work_branch,
                base_branch,
                "Test PR Title",
                "Test PR body with issue details",
                github_client,
                config,
            )

            # Verify PR was created
            assert f"Successfully created PR for issue #{issue_number}" in result

            # Should have label calls for urgent (from high-priority) - only urgent label is propagated
            label_calls = []
            for call in github_client.method_calls:
                if call[0] == "add_labels":
                    label_calls.append(call)

            # Should have at least one call for urgent
            assert len(label_calls) >= 1
            # Verify the label propagated is 'urgent' with "pr"
            assert any(call[0] == "add_labels" and call[1][0] == repo_name and call[1][1] == pr_number and call[1][2] == ["urgent"] and call[2] == {"item_type": "pr"} for call in label_calls)

    def test_create_pr_for_issue_respects_max_label_count(self):
        """Test that PR creation respects the maximum label count."""
        repo_name = "owner/repo"
        issue_number = 123
        issue_data = {
            "number": issue_number,
            "title": "Test Issue",
            "body": "Test body",
            "labels": ["bug", "urgent", "enhancement", "documentation", "breaking-change"],
        }
        work_branch = f"issue-{issue_number}"
        base_branch = "main"
        pr_number = 456

        config = AutomationConfig()
        config.PR_LABEL_COPYING_ENABLED = True
        config.PR_LABEL_MAX_COUNT = 2  # Limit to 2 labels

        # Mock GitHub client
        github_client = Mock()
        github_client.get_pr_closing_issues.return_value = [issue_number]
        github_client.find_pr_by_head_branch.return_value = None

        # Mock gh pr create to return PR URL
        # Mock gh pr create to return PR URL
        with patch("src.auto_coder.issue_processor.get_ghapi_client") as mock_get_ghapi:
            mock_api = Mock()
            mock_get_ghapi.return_value = mock_api
            mock_api.pulls.create.return_value = {"number": pr_number, "html_url": f"https://github.com/{repo_name}/pull/{pr_number}"}

            # Call _create_pr_for_issue with JSON message
            result = self._create_pr_with_json_message(
                repo_name,
                issue_data,
                work_branch,
                base_branch,
                "Test PR Title",
                "Test PR body with issue details",
                github_client,
                config,
            )

            # Verify PR was created
            assert f"Successfully created PR for issue #{issue_number}" in result

            # Should only copy urgent label (only urgent is propagated)
            label_calls = []
            for call in github_client.method_calls:
                if call[0] == "add_labels":
                    label_calls.append(call)

            # At least 1 label addition for urgent
            assert len(label_calls) >= 1
            # Verify the label propagated is 'urgent' with "pr"
            assert any(call[0] == "add_labels" and call[1][0] == repo_name and call[1][1] == pr_number and call[1][2] == ["urgent"] and call[2] == {"item_type": "pr"} for call in label_calls)

    def test_create_pr_for_issue_disabled_label_copying(self):
        """Test that PR creation skips label copying when disabled."""
        repo_name = "owner/repo"
        issue_number = 123
        issue_data = {
            "number": issue_number,
            "title": "Test Issue",
            "body": "Test body",
            "labels": ["bug", "urgent"],
        }
        work_branch = f"issue-{issue_number}"
        base_branch = "main"
        pr_number = 456

        config = AutomationConfig()
        config.PR_LABEL_COPYING_ENABLED = False  # Disabled

        # Mock GitHub client
        github_client = Mock()
        github_client.get_pr_closing_issues.return_value = [issue_number]
        github_client.find_pr_by_head_branch.return_value = None

        # Mock gh pr create to return PR URL
        # Mock gh pr create to return PR URL
        with patch("src.auto_coder.issue_processor.get_ghapi_client") as mock_get_ghapi:
            mock_api = Mock()
            mock_get_ghapi.return_value = mock_api
            mock_api.pulls.create.return_value = {"number": pr_number, "html_url": f"https://github.com/{repo_name}/pull/{pr_number}"}

            # Call _create_pr_for_issue with JSON message
            result = self._create_pr_with_json_message(
                repo_name,
                issue_data,
                work_branch,
                base_branch,
                "Test PR Title",
                "Test PR body with issue details",
                github_client,
                config,
            )

            # Verify PR was created
            assert f"Successfully created PR for issue #{issue_number}" in result

            # Should not have any label-related calls
            label_calls = []
            for call in github_client.method_calls:
                if call[0] == "add_labels":
                    label_calls.append(call)

            assert len(label_calls) == 0

    def test_create_pr_for_issue_no_semantic_labels(self):
        """Test that PR creation handles issues with no semantic labels."""
        repo_name = "owner/repo"
        issue_number = 123
        issue_data = {
            "number": issue_number,
            "title": "Test Issue",
            "body": "Test body",
            "labels": ["random-label", "another-label"],  # No semantic labels
        }
        work_branch = f"issue-{issue_number}"
        base_branch = "main"
        pr_number = 456

        config = AutomationConfig()
        config.PR_LABEL_COPYING_ENABLED = True

        # Mock GitHub client
        github_client = Mock()
        github_client.get_pr_closing_issues.return_value = [issue_number]
        github_client.find_pr_by_head_branch.return_value = None

        # Mock gh pr create to return PR URL
        # Mock gh pr create to return PR URL
        with patch("src.auto_coder.issue_processor.get_ghapi_client") as mock_get_ghapi:
            mock_api = Mock()
            mock_get_ghapi.return_value = mock_api
            mock_api.pulls.create.return_value = {"number": pr_number, "html_url": f"https://github.com/{repo_name}/pull/{pr_number}"}

            # Call _create_pr_for_issue with JSON message
            result = self._create_pr_with_json_message(
                repo_name,
                issue_data,
                work_branch,
                base_branch,
                "Test PR Title",
                "Test PR body with issue details",
                github_client,
                config,
            )

            # Verify PR was created
            assert f"Successfully created PR for issue #{issue_number}" in result

            # Should not have any label-related calls (no semantic labels to copy)
            label_calls = []
            for call in github_client.method_calls:
                if call[0] == "add_labels":
                    label_calls.append(call)

            assert len(label_calls) == 0

    def test_create_pr_for_issue_handles_label_error_gracefully(self):
        """Test that PR creation continues even if label copying fails."""
        repo_name = "owner/repo"
        issue_number = 123
        issue_data = {
            "number": issue_number,
            "title": "Test Issue",
            "body": "Test body",
            "labels": ["bug"],
        }
        work_branch = f"issue-{issue_number}"
        base_branch = "main"
        pr_number = 456

        config = AutomationConfig()
        config.PR_LABEL_COPYING_ENABLED = True

        # Mock GitHub client that raises error on label operations
        github_client = Mock()
        github_client.get_pr_closing_issues.return_value = [issue_number]
        github_client.find_pr_by_head_branch.return_value = None
        github_client.add_labels.side_effect = Exception("GitHub API error")

        # Mock gh pr create to return PR URL
        with patch("src.auto_coder.issue_processor.get_ghapi_client") as mock_get_ghapi:
            mock_api = Mock()
            mock_get_ghapi.return_value = mock_api
            mock_api.pulls.create.return_value = {"number": pr_number, "html_url": f"https://github.com/{repo_name}/pull/{pr_number}"}

            # Call _create_pr_for_issue - should not raise despite label error
            result = self._create_pr_with_json_message(
                repo_name,
                issue_data,
                work_branch,
                base_branch,
                "Test PR Title",
                "Test PR body with issue details",
                github_client,
                config,
            )

            # Verify PR was still created successfully
            assert f"Successfully created PR for issue #{issue_number}" in result


class TestLabelBasedIssueProcessing:
    """Test label-based issue processing functionality."""

    def test_breaking_change_issue_detection(self):
        """Test detection and processing of breaking-change labeled issues."""
        from src.auto_coder.prompt_loader import _is_breaking_change_issue

        # Test breaking-change label detection
        issue_labels = ["breaking-change", "bug"]
        assert _is_breaking_change_issue(issue_labels) is True

        # Test api-change label
        issue_labels = ["api-change", "enhancement"]
        assert _is_breaking_change_issue(issue_labels) is True

        # Test deprecation label
        issue_labels = ["deprecation", "documentation"]
        assert _is_breaking_change_issue(issue_labels) is True

        # Test version-major label
        issue_labels = ["version-major", "feature"]
        assert _is_breaking_change_issue(issue_labels) is True

        # Test non-breaking labels
        issue_labels = ["bug", "enhancement", "documentation"]
        assert _is_breaking_change_issue(issue_labels) is False

    def test_label_based_prompt_selection_in_issue_processing(self):
        """Test label-based prompt selection in issue processing."""
        from src.auto_coder.prompt_loader import get_label_specific_prompt

        # Test urgent label priority
        labels = ["urgent", "bug", "feature"]
        mappings = {
            "urgent": "issue.urgent",
            "bug": "issue.bug",
            "feature": "issue.feature",
        }
        priorities = ["urgent", "bug", "feature"]
        result = get_label_specific_prompt(labels, mappings, priorities)
        assert result == "issue.urgent"

        # Test bug label handling
        labels = ["bug", "feature"]
        priorities = ["urgent", "bug", "feature"]
        result = get_label_specific_prompt(labels, mappings, priorities)
        assert result == "issue.bug"

        # Test feature label handling
        labels = ["feature", "documentation"]
        priorities = ["urgent", "bug", "feature", "documentation"]
        result = get_label_specific_prompt(labels, mappings, priorities)
        assert result == "issue.feature"

        # Test priority resolution with multiple labels
        labels = ["urgent", "breaking-change"]
        mappings["breaking-change"] = "issue.breaking_change"
        priorities = ["breaking-change", "urgent", "bug", "feature"]
        result = get_label_specific_prompt(labels, mappings, priorities)
        assert result == "issue.breaking_change"

    def test_issue_processing_with_different_label_types(self, tmp_path):
        """Test issue processing with different label types."""
        from src.auto_coder.prompt_loader import clear_prompt_cache, render_prompt

        # Create test prompt file
        prompt_file = tmp_path / "prompts.yaml"
        prompt_file.write_text(
            'issue:\n  action: "Default: $issue_number"\n' '  bug: "Bug fix: $issue_number"\n' '  feature: "Feature: $issue_number"\n' '  breaking_change: "Breaking: $issue_number"\n' '  urgent: "Urgent: $issue_number"\n' '  documentation: "Docs: $issue_number"\n',
            encoding="utf-8",
        )

        # Test bug label
        clear_prompt_cache()
        labels = ["bug"]
        mappings = {"bug": "issue.bug"}
        priorities = ["bug"]
        result = render_prompt(
            "issue.action",
            path=str(prompt_file),
            labels=labels,
            label_prompt_mappings=mappings,
            label_priorities=priorities,
            issue_number="123",
        )
        assert "Bug fix: 123" in result

        # Test feature label
        clear_prompt_cache()
        labels = ["feature"]
        mappings = {"feature": "issue.feature"}
        priorities = ["feature"]
        result = render_prompt(
            "issue.action",
            path=str(prompt_file),
            labels=labels,
            label_prompt_mappings=mappings,
            label_priorities=priorities,
            issue_number="456",
        )
        assert "Feature: 456" in result

        # Test urgent label
        clear_prompt_cache()
        labels = ["urgent"]
        mappings = {"urgent": "issue.urgent"}
        priorities = ["urgent"]
        result = render_prompt(
            "issue.action",
            path=str(prompt_file),
            labels=labels,
            label_prompt_mappings=mappings,
            label_priorities=priorities,
            issue_number="789",
        )
        assert "Urgent: 789" in result

        # Test breaking-change label
        clear_prompt_cache()
        labels = ["breaking-change"]
        mappings = {"breaking-change": "issue.breaking_change"}
        priorities = ["breaking-change"]
        result = render_prompt(
            "issue.action",
            path=str(prompt_file),
            labels=labels,
            label_prompt_mappings=mappings,
            label_priorities=priorities,
            issue_number="999",
        )
        assert "Breaking: 999" in result

    def test_label_processing_error_handling(self):
        """Test error handling in label-based processing."""
        from src.auto_coder.prompt_loader import get_label_specific_prompt

        # Test missing label-specific prompts
        labels = ["custom-label"]
        mappings = {"bug": "issue.bugfix"}
        priorities = ["bug"]
        result = get_label_specific_prompt(labels, mappings, priorities)
        assert result is None

        # Test invalid label configurations - should handle gracefully
        labels = []
        mappings = {"bug": "issue.bugfix"}
        priorities = ["bug"]
        result = get_label_specific_prompt(labels, mappings, priorities)
        assert result is None

        # Test None inputs
        result = get_label_specific_prompt(None, None, None)
        assert result is None

    def test_issue_with_multiple_labels_uses_highest_priority(self, tmp_path):
        """Test that issue with multiple labels uses the highest priority label."""
        from src.auto_coder.prompt_loader import clear_prompt_cache, render_prompt

        prompt_file = tmp_path / "prompts.yaml"
        prompt_file.write_text(
            'issue:\n  action: "Default"\n' '  bug: "Bug prompt"\n' '  feature: "Feature prompt"\n' '  urgent: "Urgent prompt"\n',
            encoding="utf-8",
        )

        clear_prompt_cache()
        labels = ["bug", "feature", "urgent"]
        mappings = {
            "bug": "issue.bug",
            "feature": "issue.feature",
            "urgent": "issue.urgent",
        }
        priorities = ["urgent", "bug", "feature"]

        result = render_prompt(
            "issue.action",
            path=str(prompt_file),
            labels=labels,
            label_prompt_mappings=mappings,
            label_priorities=priorities,
        )

        # Urgent should be selected (highest priority)
        assert "Urgent prompt" in result

    def test_issue_without_labels_falls_back_to_default(self, tmp_path):
        """Test that issue without labels falls back to default prompt."""
        from src.auto_coder.prompt_loader import clear_prompt_cache, render_prompt

        prompt_file = tmp_path / "prompts.yaml"
        prompt_file.write_text(
            'issue:\n  action: "Default prompt"\n',
            encoding="utf-8",
        )

        clear_prompt_cache()
        labels = []
        mappings = {"bug": "issue.bug"}
        priorities = ["bug"]

        result = render_prompt(
            "issue.action",
            path=str(prompt_file),
            labels=labels,
            label_prompt_mappings=mappings,
            label_priorities=priorities,
        )

        # Should fall back to default
        assert "Default prompt" in result

    def test_case_insensitive_label_matching(self):
        """Test that label matching is case-insensitive."""
        from src.auto_coder.prompt_loader import _is_breaking_change_issue

        # Test breaking-change detection with different cases
        assert _is_breaking_change_issue(["BREAKING-CHANGE"]) is True
        assert _is_breaking_change_issue(["Breaking-Change"]) is True
        assert _is_breaking_change_issue(["breaking-change"]) is True

        # Test that non-breaking labels are correctly identified
        assert _is_breaking_change_issue(["bug"]) is False
        assert _is_breaking_change_issue(["FEATURE"]) is False


class TestKeepLabelOnPRCreation:
    """Test that keep_label() is called on successful PR creation."""

    @pytest.mark.parametrize(
        ("commit_action", "fetch_ok", "diff_code", "push_ok", "pr_result", "expects_pr", "keeps_label", "expected_outcome"),
        [
            ("Successfully committed and pushed changes: issue", True, 0, True, "Successfully created PR", True, True, "completed"),
            ("Failed to commit and push changes: rejected", True, 1, True, "Successfully created PR", False, False, "failed"),
            ("No changes to commit", True, 1, True, "Successfully created PR", True, True, "completed"),
            ("No changes to commit", True, 1, True, "PR already exists", True, False, "completed"),
            ("No changes to commit", True, 0, True, "Successfully created PR", False, False, "skipped"),
            ("No changes to commit", True, 1, False, "Successfully created PR", False, False, "failed"),
            ("No changes to commit", False, 1, True, "Successfully created PR", False, False, "failed"),
            ("No changes to commit", True, 128, True, "Successfully created PR", False, False, "failed"),
        ],
    )
    def test_apply_issue_actions_creates_pr_only_after_published_change(self, tmp_path, monkeypatch, commit_action, fetch_ok, diff_code, push_ok, pr_result, expects_pr, keeps_label, expected_outcome):
        repo_name = "owner/repo"
        issue_number = 123
        issue_data = {
            "number": issue_number,
            "title": "Test Issue",
            "body": "Test body",
            "specification_repository": "owner/specifications",
            "specification_branch": "main",
        }
        config = AutomationConfig()
        collector = TraceCollector()
        monkeypatch.setenv("HOME", str(tmp_path))
        dispatch_store = DispatchClaimStore(tmp_path / "dispatch.db")

        # Track if keep_label was called
        keep_label_called = []

        @contextmanager
        def fake_branch_context(*args, **kwargs):
            yield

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

        with patch("src.auto_coder.issue_processor.cmd") as mock_cmd:
            # Simulate: work branch does not exist locally
            mock_cmd.run_command.side_effect = [
                _cmd_result(success=True, stdout="main", returncode=0),  # get current branch
                _cmd_result(success=False, stderr="not found", returncode=1),  # rev-parse work branch missing
                _cmd_result(success=fetch_ok, stderr="fetch rejected" if not fetch_ok else ""),
                _cmd_result(success=diff_code == 0, returncode=diff_code, stderr="bad revision" if diff_code == 128 else ""),
                _cmd_result(success=True, stdout="a" * 40),
            ]

            with patch("src.auto_coder.issue_processor.LabelManager", fake_label_manager):
                with patch("src.auto_coder.issue_processor.BranchManager", fake_branch_context):
                    with patch("src.auto_coder.issue_processor.get_commit_log", return_value=""):
                        with patch("src.auto_coder.issue_processor.commit_and_push_changes", return_value=commit_action):
                            with patch("src.auto_coder.issue_processor.get_current_branch", return_value="main"):
                                with patch("src.auto_coder.issue_processor.get_current_attempt", return_value=0):
                                    # Mock _create_pr_for_issue to return success message
                                    with (
                                        patch("src.auto_coder.issue_processor._create_pr_for_issue") as mock_create_pr,
                                        patch("src.auto_coder.issue_processor.get_dispatch_claim_store", return_value=dispatch_store),
                                        patch("src.auto_coder.issue_processor.git_push", return_value=_cmd_result(success=push_ok, stderr="push rejected")) as mock_push,
                                        patch("src.auto_coder.issue_processor.get_trace_collector", return_value=collector),
                                        collector.start_execution(repo_name, "issue", issue_number, origin="worker") as execution,
                                    ):
                                        disposition = "accepted" if pr_result.startswith("Successfully") else "preexisting"
                                        mock_create_pr.return_value = PrCreationEvidence(
                                            disposition,
                                            f"{pr_result} for issue #{issue_number}: Test PR",
                                            321,
                                        )

                                        # Mock GitHub client
                                        github_client = MagicMock()
                                        github_client.get_parent_issue_details.return_value = None
                                        github_client.get_all_sub_issues.return_value = []

                                        # Mock LLM response
                                        class DummyLLM:
                                            def _run_llm_cli(self, *_args, **_kwargs):
                                                return "Already implemented; no changes needed. Invalid input is now handled."

                                        with patch("src.auto_coder.issue_processor.get_llm_backend_manager", return_value=DummyLLM()):
                                            actions = invoke_adopted(
                                                _apply_issue_actions_directly,
                                                repo_name,
                                                issue_data,
                                                config,
                                                github_client,
                                                implementation_attempt="dispatch-attempt-123",
                                            )

        assert mock_create_pr.called is expects_pr
        assert len(keep_label_called) == (1 if keeps_label else 0)
        github_client.close_issue.assert_not_called()
        assert not any(action.startswith(("Closed issue", "Added analysis comment")) for action in actions)
        snapshot = collector.get_snapshot(item_type="issue", item_number=issue_number)
        events = [event for event in snapshot.events if event.execution_id == execution.scope.execution_id]
        commit_stages = [event for event in events if event.stage_id == "issue.local-commit-push"]
        if commit_action == "No changes to commit" and diff_code == 0 and fetch_ok:
            assert not expects_pr and not keeps_label
            assert any("no-change" in action.lower() for action in actions)
            return
        assert len(commit_stages) == 1
        assert commit_stages[0].outcome == expected_outcome
        if commit_action == "No changes to commit":
            mock_cmd.run_command.assert_any_call(["git", "fetch", "origin", "main"])
            if fetch_ok:
                mock_cmd.run_command.assert_any_call(["git", "diff", "--quiet", "FETCH_HEAD...HEAD", "--"])
            if fetch_ok and diff_code == 1:
                mock_push.assert_called_once_with(branch="issue-123")
            else:
                mock_push.assert_not_called()
            if fetch_ok and diff_code == 0:
                assert actions[-1] == "Cannot create PR for issue #123: no changes against main; issue remains open"
                blocked = [event for event in events if event.stage_id == "issue.pr-publication"]
                assert len(blocked) == 1
                assert blocked[0].outcome == "blocked"
                assert blocked[0].facts == {"issue_number": issue_number, "reason": actions[-1]}
        else:
            mock_push.assert_not_called()
        if expects_pr:
            assert mock_create_pr.call_count == 1
            assert mock_create_pr.call_args.kwargs["work_branch"] == "issue-123"
            assert mock_create_pr.call_args.kwargs["base_branch"] == "main"
            assert mock_create_pr.call_args.kwargs["publication_attempt"] == "dispatch-attempt-123"
            assert mock_create_pr.call_args.kwargs["implementation_slots"] is None
            assert mock_create_pr.call_args.kwargs["return_publication_evidence"] is True

            from src.auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose

            retained = WorkflowPrBindingRepository(repo_name).get_active(issue_number, WorkflowPrPurpose.IMPLEMENTATION)
            expected_disposition = WorkflowBindingDisposition.CONFIRMED if pr_result.startswith("Successfully") else WorkflowBindingDisposition.RESERVED
            assert retained.disposition is expected_disposition
            assert retained.binding is not None
            assert retained.binding.publication_attempt == "dispatch-attempt-123"
            assert retained.binding.specification_repository == "owner/specifications"
            assert retained.binding.specification_branch == "main"

    @pytest.mark.parametrize("publication_mode", ("accepted", "confirmation-unavailable", "unknown-then-reconciled", "unknown-with-conflicting-coordinates"))
    def test_synchronous_publisher_confirms_binding_before_slot_association(self, tmp_path, monkeypatch, publication_mode):
        """The synchronous production entry cannot expose an unconfirmed PR as slot membership."""
        repo_name = "owner/repo"
        issue_number = 123
        issue_data = {
            "number": issue_number,
            "title": "Test Issue",
            "body": "Test body",
            "labels": [],
            "specification_repository": "owner/specifications",
            "specification_branch": "main",
        }
        config = AutomationConfig()
        object.__setattr__(config, "PR_LABEL_COPYING_ENABLED", False)
        monkeypatch.setenv("HOME", str(tmp_path))
        slots = ImplementationSlotRepository(repo_name, 1, storage_path=tmp_path / "slots.json")
        owner = ImplementationOwner("issue", issue_number)
        assert slots.reserve(owner)
        binding_store = WorkflowPrBindingRepository(
            repo_name,
            storage_path=tmp_path / "bindings.json",
            member_claims_path=tmp_path / "claims.json",
        )
        dispatch_store = DispatchClaimStore(tmp_path / "dispatch.db")
        original_record = slots.record_implementation_pr
        association_states = []

        def record_after_confirmation(record_owner, pr_number):
            association_states.append(binding_store.get_active(issue_number, WorkflowPrPurpose.IMPLEMENTATION).disposition)
            return original_record(record_owner, pr_number)

        slots.record_implementation_pr = MagicMock(side_effect=record_after_confirmation)
        if publication_mode == "confirmation-unavailable":
            binding_store.confirm = MagicMock(return_value=WorkflowBindingResult(WorkflowBindingDisposition.UNAVAILABLE, diagnostic="ledger unavailable"))

        @contextmanager
        def fake_branch_context(*_args, **_kwargs):
            yield

        @contextmanager
        def fake_label_manager(*_args, **_kwargs):
            class LabelContext:
                def __bool__(self):
                    return True

                def keep_label(self):
                    return None

            yield LabelContext()

        api = MagicMock()
        accepted_pr = {
            "number": 321,
            "html_url": "https://github.com/owner/repo/pull/321",
            "user": {"login": "controller[bot]", "id": 99},
            "body": publication_attempt_marker("dispatch-attempt-123"),
            "base": {"ref": "main", "repo": {"full_name": repo_name}},
            "head": {"ref": "issue-123", "repo": {"full_name": repo_name}},
        }
        remote_pr = {"value": None}

        def create_pr(*_args, **_kwargs):
            if publication_mode in {"unknown-then-reconciled", "unknown-with-conflicting-coordinates"}:
                if publication_mode == "unknown-with-conflicting-coordinates":
                    accepted_pr["base"] = {"ref": "release", "repo": {"full_name": repo_name}}
                remote_pr["value"] = accepted_pr
                raise TimeoutError("receipt lost after acceptance")
            remote_pr["value"] = accepted_pr
            return accepted_pr

        api.pulls.create.side_effect = create_pr
        github_client = MagicMock()
        github_client.token = "token"
        github_client.find_pr_by_head_branch.side_effect = lambda *_args: remote_pr["value"]
        github_client.get_pr_closing_issues.return_value = [issue_number]

        class DummyLLM:
            def _run_llm_cli(self, *_args, **_kwargs):
                return "Implemented the issue"

        invocation_count = 2 if publication_mode in {"unknown-then-reconciled", "unknown-with-conflicting-coordinates"} else 1
        command_results = [
            result
            for _ in range(invocation_count)
            for result in (
                _cmd_result(success=True, stdout="main", returncode=0),
                _cmd_result(success=False, stderr="not found", returncode=1),
            )
        ]
        with (
            patch("src.auto_coder.issue_processor.cmd") as mock_cmd,
            patch("src.auto_coder.issue_processor.LabelManager", fake_label_manager),
            patch("src.auto_coder.issue_processor.BranchManager", fake_branch_context),
            patch("src.auto_coder.issue_processor.commit_and_push_changes", return_value="Successfully committed and pushed changes: issue"),
            patch("src.auto_coder.issue_processor.get_current_branch", return_value="main"),
            patch("src.auto_coder.issue_processor.get_current_attempt", return_value=0),
            patch("src.auto_coder.issue_processor.get_llm_backend_manager", return_value=DummyLLM()),
            patch("src.auto_coder.issue_processor.WorkflowPrBindingRepository", return_value=binding_store),
            patch("src.auto_coder.issue_processor.get_dispatch_claim_store", return_value=dispatch_store),
            patch("src.auto_coder.issue_processor.get_ghapi_client", return_value=api),
            patch("src.auto_coder.issue_processor.run_llm_noedit_prompt", return_value='{"title":"Test PR","body":"Implemented"}'),
            patch("src.auto_coder.issue_processor.validate_issue_references"),
            patch("time.sleep"),
        ):
            mock_cmd.run_command.side_effect = command_results
            actions = []
            for _ in range(invocation_count):
                actions = invoke_adopted(
                    _apply_issue_actions_directly,
                    repo_name,
                    issue_data,
                    config,
                    github_client,
                    implementation_slots=slots,
                    implementation_attempt="dispatch-attempt-123",
                )

        api.pulls.create.assert_called_once()
        active = binding_store.get_active(issue_number, WorkflowPrPurpose.IMPLEMENTATION)
        if publication_mode in {"accepted", "unknown-then-reconciled"}:
            assert active.disposition is WorkflowBindingDisposition.CONFIRMED
            assert association_states == [WorkflowBindingDisposition.CONFIRMED]
            assert slots.has_qualifying_implementation_activity(owner)
            expected_prefix = "PR already exists" if publication_mode == "unknown-then-reconciled" else "Successfully created PR"
            assert any(action.startswith(expected_prefix) for action in actions)
        elif publication_mode == "confirmation-unavailable":
            assert active.disposition is WorkflowBindingDisposition.RESERVED
            assert association_states == []
            assert not slots.has_qualifying_implementation_activity(owner)
            assert actions[-1] == "Cannot associate PR #321 with issue #123: workflow PR role confirmation is unavailable: ledger unavailable"
        else:
            assert active.disposition is WorkflowBindingDisposition.RESERVED
            assert association_states == []
            assert not slots.has_qualifying_implementation_activity(owner)
            assert "contradict reserved coordinates" in actions[-1]

    def test_apply_issue_actions_does_not_call_keep_label_on_failed_pr(self):
        """Test that _apply_issue_actions_directly does not call keep_label when PR creation fails."""
        repo_name = "owner/repo"
        issue_number = 456
        issue_data = {"number": issue_number, "title": "Test Issue", "body": "Test body"}
        config = AutomationConfig()

        # Track if keep_label was called
        keep_label_called = []

        @contextmanager
        def fake_branch_context(*args, **kwargs):
            yield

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

        with patch("src.auto_coder.issue_processor.cmd") as mock_cmd:
            # Simulate: work branch does not exist locally
            mock_cmd.run_command.side_effect = [
                _cmd_result(success=True, stdout="main", returncode=0),  # get current branch
                _cmd_result(success=False, stderr="not found", returncode=1),  # rev-parse work branch missing
            ]

            with patch("src.auto_coder.issue_processor.LabelManager", fake_label_manager):
                with patch("src.auto_coder.issue_processor.BranchManager", fake_branch_context):
                    with patch("src.auto_coder.issue_processor.get_commit_log", return_value=""):
                        with patch("src.auto_coder.issue_processor.get_current_branch", return_value="main"):
                            with patch(
                                "src.auto_coder.issue_processor.commit_and_push_changes",
                                return_value="Successfully committed and pushed changes: issue",
                            ):
                                # Mock _create_pr_for_issue to return failure message
                                with patch("src.auto_coder.issue_processor._create_pr_for_issue") as mock_create_pr:
                                    mock_create_pr.return_value = f"Failed to create PR for issue #{issue_number}: Error"

                                    # Mock GitHub client
                                    github_client = MagicMock()
                                    github_client.get_parent_issue_details.return_value = None
                                    github_client.get_all_sub_issues.return_value = []

                                    # Mock LLM response
                                    class DummyLLM:
                                        def _run_llm_cli(self, *_args, **_kwargs):
                                            return "Made some changes to fix the issue"

                                    with patch("src.auto_coder.issue_processor.get_llm_backend_manager", return_value=DummyLLM()):
                                        invoke_adopted(
                                            _apply_issue_actions_directly,
                                            repo_name,
                                            issue_data,
                                            config,
                                            github_client,
                                        )

        # Verify keep_label was NOT called
        assert len(keep_label_called) == 0, "keep_label should not be called when PR creation fails"

    def test_apply_issue_actions_does_not_call_keep_label_for_pr_item(self):
        """Test that _apply_issue_actions_directly does not call keep_label for PR items (they have head_branch)."""
        repo_name = "owner/repo"
        issue_number = 789
        # PR items have head_branch set
        issue_data = {"number": issue_number, "title": "Test PR", "body": "Test body", "head_branch": "feature-branch"}
        config = AutomationConfig()

        # Track if keep_label was called
        keep_label_called = []

        @contextmanager
        def fake_branch_context(*args, **kwargs):
            yield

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

        with patch("src.auto_coder.issue_processor.cmd") as mock_cmd:
            # Simulate PR branch exists
            mock_cmd.run_command.side_effect = [
                _cmd_result(success=True, stdout="feature-branch", returncode=0),
            ]

            with patch("src.auto_coder.issue_processor.LabelManager", fake_label_manager):
                with patch("src.auto_coder.issue_processor.BranchManager", fake_branch_context):
                    with patch("src.auto_coder.issue_processor.get_commit_log", return_value=""):
                        with patch("src.auto_coder.issue_processor.get_current_branch", return_value="main"):
                            with patch("src.auto_coder.issue_processor.commit_and_push_changes", return_value="Committed"):
                                # Mock GitHub client
                                github_client = MagicMock()
                                github_client.get_parent_issue_details.return_value = None
                                github_client.get_all_sub_issues.return_value = []

                                # Mock LLM response
                                class DummyLLM:
                                    def _run_llm_cli(self, *_args, **_kwargs):
                                        return "Made some changes to fix the issue"

                                with patch("src.auto_coder.issue_processor.get_llm_backend_manager", return_value=DummyLLM()):
                                    invoke_adopted(
                                        _apply_issue_actions_directly,
                                        repo_name,
                                        issue_data,
                                        config,
                                        github_client,
                                    )

        # Verify keep_label was NOT called (no PR creation for PR items)
        assert len(keep_label_called) == 0, "keep_label should not be called for PR items (head_branch set)"
