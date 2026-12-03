"""
Tests for create-feature-issues CLI command.
"""

from unittest.mock import Mock, patch

import click
from click.testing import CliRunner

from src.auto_coder.backend_manager import BackendManager
from src.auto_coder.cli import create_feature_issues


class TestCLICreateFeatureIssues:
    """Test cases for create-feature-issues CLI command."""

    @patch("src.auto_coder.cli_helpers.check_codex_cli_or_fail")
    @patch("src.auto_coder.cli_commands_main.AutomationEngine")
    @patch("src.auto_coder.codex_client.CodexClient")
    @patch("src.auto_coder.cli_commands_main.create_controller_client")
    @patch("src.auto_coder.cli_commands_main.check_github_sub_issue_or_setup")
    def test_create_feature_issues_codex_with_model_warns_and_ignores(
        self,
        mock_check_github_sub_issue,
        mock_create_controller_client,
        mock_codex_client_class,
        mock_automation_engine_class,
        mock_check_cli,
    ):
        """Test create-feature-issues with codex backend via config."""
        mock_create_controller_client.return_value = Mock()
        mock_codex_client_class.return_value = Mock()
        automation_engine = Mock()
        automation_engine.create_feature_issues.return_value = []
        mock_automation_engine_class.return_value = automation_engine
        mock_check_cli.return_value = None

        runner = CliRunner()
        result = runner.invoke(
            create_feature_issues,
            [
                "--repo",
                "test/repo",
                "--github-token",
                "test_token",
            ],
        )

        assert result.exit_code == 0
        assert "Backends" in result.output
        assert "codex (default: codex)" in result.output

    @patch("src.auto_coder.cli_helpers.check_codex_cli_or_fail")
    @patch("src.auto_coder.cli_commands_main.AutomationEngine")
    @patch("src.auto_coder.codex_client.CodexClient")
    @patch("src.auto_coder.cli_commands_main.create_controller_client")
    @patch("src.auto_coder.cli_commands_main.check_github_sub_issue_or_setup")
    def test_create_feature_issues_success_default_codex(
        self,
        mock_check_github_sub_issue,
        mock_create_controller_client,
        mock_codex_client_class,
        mock_automation_engine_class,
        mock_check_cli,
    ):
        """create-feature-issues uses codex by default."""
        mock_github_client = Mock()
        mock_create_controller_client.return_value = mock_github_client
        # Make get_instance return the same object
        mock_create_controller_client.return_value = mock_github_client
        mock_codex_client = Mock()
        mock_codex_client_class.return_value = mock_codex_client
        mock_automation_engine = Mock()
        mock_automation_engine.create_feature_issues.return_value = []
        mock_automation_engine_class.return_value = mock_automation_engine
        mock_check_cli.return_value = None

        runner = CliRunner()
        result = runner.invoke(
            create_feature_issues,
            [
                "--repo",
                "test/repo",
                "--github-token",
                "test_token",
            ],
        )

        assert result.exit_code == 0
        # GitHubClient is now a singleton using get_instance()
        mock_create_controller_client.assert_called_once_with("test/repo", provided_token="test_token", disable_labels=False)
        mock_codex_client_class.assert_called_once_with(
            backend_name="codex",
            api_key=None,
            base_url=None,
            openai_api_key=None,
            openai_base_url=None,
            use_noedit_options=False,
        )
        assert mock_automation_engine_class.call_count == 1
        args, kwargs = mock_automation_engine_class.call_args
        assert args[0] is mock_github_client
        # After refactor, AutomationEngine no longer receives the backend manager as a positional arg
        assert len(args) == 1
        mock_automation_engine.create_feature_issues.assert_called_once_with("test/repo")

    @patch("src.auto_coder.cli_commands_main.check_github_sub_issue_or_setup")
    @patch("src.auto_coder.cli_commands_main.create_controller_client")
    def test_create_feature_issues_missing_github_token(self, create_client, _check_sub_issue):
        """Legacy selection still reports a missing token when no App is configured."""
        create_client.side_effect = click.ClickException("GitHub token is required")
        runner = CliRunner()

        result = runner.invoke(create_feature_issues, ["--repo", "test/repo"])

        assert result.exit_code != 0
        assert "GitHub token is required" in result.output

    @patch("src.auto_coder.cli_helpers.check_codex_cli_or_fail")
    def test_create_feature_issues_missing_codex_cli(self, mock_check_cli):
        """Default backend codex missing should error."""
        mock_check_cli.side_effect = click.ClickException("Codex CLI missing")
        runner = CliRunner()

        result = runner.invoke(
            create_feature_issues,
            ["--repo", "test/repo", "--github-token", "test_token"],
        )

        assert result.exit_code != 0
        assert "Codex CLI" in result.output

    @patch.dict("os.environ", {"GITHUB_TOKEN": "env_github_token"})
    @patch("src.auto_coder.cli_helpers.check_codex_cli_or_fail")
    @patch("src.auto_coder.cli_commands_main.AutomationEngine")
    @patch("src.auto_coder.codex_client.CodexClient")
    @patch("src.auto_coder.cli_commands_main.create_controller_client")
    @patch("src.auto_coder.cli_commands_main.check_github_sub_issue_or_setup")
    def test_create_feature_issues_with_env_vars_default_codex(
        self,
        mock_check_github_sub_issue,
        mock_create_controller_client,
        mock_codex_client_class,
        mock_automation_engine_class,
        mock_check_cli,
    ):
        """create-feature-issues uses env GITHUB_TOKEN and default codex backend."""
        # Setup
        mock_github_client = Mock()
        mock_codex_client = Mock()
        mock_automation_engine = Mock()
        mock_automation_engine.create_feature_issues.return_value = []

        mock_create_controller_client.return_value = mock_github_client
        # Make get_instance return the same object
        mock_create_controller_client.return_value = mock_github_client
        mock_codex_client_class.return_value = mock_codex_client
        mock_automation_engine_class.return_value = mock_automation_engine
        mock_check_cli.return_value = None

        runner = CliRunner()

        # Execute
        result = runner.invoke(create_feature_issues, ["--repo", "test/repo"])

        # Assert
        assert result.exit_code == 0
        # GitHubClient is now a singleton using get_instance()
        mock_create_controller_client.assert_called_once_with("test/repo", provided_token="env_github_token", disable_labels=False)
        mock_codex_client_class.assert_called_once()

    @patch("src.auto_coder.cli_helpers.check_codex_cli_or_fail")
    @patch("src.auto_coder.cli_commands_main.AutomationEngine")
    @patch("src.auto_coder.codex_client.CodexClient")
    @patch("src.auto_coder.cli_commands_main.create_controller_client")
    @patch("src.auto_coder.cli_commands_main.check_github_sub_issue_or_setup")
    def test_create_feature_issues_with_configured_backend(
        self,
        mock_check_github_sub_issue,
        mock_create_controller_client,
        mock_codex_client_class,
        mock_automation_engine_class,
        mock_check_cli,
    ):
        """Test create-feature-issues uses default backend from configuration."""
        mock_create_controller_client.return_value = Mock()
        mock_codex_client_class.return_value = Mock()
        automation_engine = Mock()
        automation_engine.create_feature_issues.return_value = []
        mock_automation_engine_class.return_value = automation_engine
        mock_check_cli.return_value = None

        runner = CliRunner()
        result = runner.invoke(
            create_feature_issues,
            [
                "--repo",
                "test/repo",
                "--github-token",
                "test_token",
            ],
        )

        assert result.exit_code == 0
        # With the new configuration system, the default backend (codex) should be used
        mock_codex_client_class.assert_called_once()
