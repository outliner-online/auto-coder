"""
Unit and integration tests for backend_with_high_score_cloud and difficult label handling.
"""

from unittest.mock import ANY, MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine, Candidate
from auto_coder.cli_helpers import create_high_score_cloud_backend_manager
from auto_coder.cloud_manager import CloudManager
from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.issue_processor import _process_issue_claude_routine_mode, _process_issue_high_score_cloud
from auto_coder.llm_backend_config import BackendConfig, LLMBackendConfiguration
from auto_coder.pr_processor import _resolve_cloud_task_origin
from tests.issue_execution_support import invoke_adopted
from tests.objective_submission_fakes import record_owner_submission


class TestHighScoreCloudBackendConfig:
    """Test configuration parsing and helpers for backend_with_high_score_cloud."""

    def test_create_high_score_cloud_backend_manager_no_config(self):
        """Test create_high_score_cloud_backend_manager when not configured."""
        with patch("auto_coder.cli_helpers.get_llm_config") as mock_get_config:
            mock_get_config.return_value.get_backend_with_high_score_cloud.return_value = None
            mock_get_config.return_value.backend_with_high_score_cloud_order = []
            manager = create_high_score_cloud_backend_manager()
            assert manager is None

    def test_create_high_score_cloud_backend_manager_with_order(self):
        """Test create_high_score_cloud_backend_manager with order list."""
        with patch("auto_coder.cli_helpers.get_llm_config") as mock_get_config, patch("auto_coder.cli_helpers.build_backend_manager") as mock_build:
            mock_config = MagicMock(spec=LLMBackendConfiguration)
            mock_config.backend_with_high_score_cloud_order = ["claude-opus", "codex"]
            mock_config.get_backend_with_high_score_cloud.return_value = None
            mock_config.get_model_for_backend.side_effect = lambda b: "opus" if b == "claude-opus" else "codex"
            mock_get_config.return_value = mock_config

            mock_manager = MagicMock()
            mock_build.return_value = mock_manager

            manager = create_high_score_cloud_backend_manager()
            assert manager == mock_manager
            mock_build.assert_called_once()
            call_args = mock_build.call_args[1]
            assert call_args["selected_backends"] == ["claude-opus", "codex"]
            assert call_args["primary_backend"] == "claude-opus"

    def test_parse_backend_with_high_score_cloud_from_dict(self):
        """Test parsing [backend_with_high_score_cloud] from dictionary/TOML."""
        data = {
            "backend_with_high_score_cloud": {
                "order": ["claude-opus-routine"],
            },
            "backends": {
                "claude-opus-routine": {
                    "backend_type": "claude-routine",
                    "url": "https://api.anthropic.com/v1/claude_code/routines/trig_abc/fire",
                    "claude_code_routine_token": "sk-test",
                }
            },
        }

        config = LLMBackendConfiguration.load_from_dict(data)
        assert config.backend_with_high_score_cloud_order == ["claude-opus-routine"]
        assert "claude-opus-routine" in config.backends
        backend = config.backends["claude-opus-routine"]
        assert backend.backend_type == "claude-routine"
        assert backend.url == "https://api.anthropic.com/v1/claude_code/routines/trig_abc/fire"
        assert backend.claude_code_routine_token == "sk-test"


class TestDifficultIssueHandling:
    """Test handling and routing of issues with the 'difficult' label."""

    @patch("auto_coder.issue_processor.get_commit_log", return_value="feat: initial commit")
    @patch("auto_coder.claude_routine_client.ClaudeRoutineClient")
    @patch("auto_coder.issue_processor.CloudManager")
    def test_process_issue_claude_routine_mode(self, mock_cloud_mgr_cls, mock_routine_client_cls, mock_get_commit_log):
        """Test _process_issue_claude_routine_mode fires routine and records session."""
        mock_routine_client = MagicMock()
        mock_routine_client.fire_routine.return_value = ("session_999", "https://claude.ai/code/session_999")
        mock_routine_client_cls.return_value = mock_routine_client

        mock_cloud_mgr = MagicMock()
        mock_cloud_mgr.add_session.return_value = True
        mock_cloud_mgr_cls.return_value = mock_cloud_mgr

        mock_github = MagicMock()
        mock_github.get_parent_issue_details.return_value = None

        mock_label_ctx = MagicMock()

        config = AutomationConfig()
        issue_data = {
            "number": 42,
            "title": "Complex Algorithm Fix",
            "body": "This is very difficult.",
            "labels": [{"name": "difficult"}, {"name": "bug"}],
            "state": "open",
        }

        actions = invoke_adopted(
            _process_issue_claude_routine_mode,
            "owner/repo",
            issue_data,
            config,
            mock_github,
            backend_name="claude-opus-routine",
            label_context=mock_label_ctx,
        )

        mock_routine_client.fire_routine.assert_called_once()
        mock_cloud_mgr.add_session.assert_called_once_with(
            42,
            "session_999",
            provider="claude-routine",
            backend_name="claude-opus-routine",
        )
        mock_github.add_comment_to_issue.assert_called_once()
        comment_text = mock_github.add_comment_to_issue.call_args[0][2]
        assert "Session ID: session_999" in comment_text
        assert "https://claude.ai/code/session_999" in comment_text
        mock_label_ctx.keep_label.assert_called_once()
        assert any("Started Claude Routine session" in a for a in actions)

    def test_named_claude_backend_persists_through_dispatch_and_restart(self, tmp_path):
        """The production dispatch and PR-origin path retain named configuration."""
        backend_a = BackendConfig(
            name="claude-a",
            backend_type="claude-routine",
            url="https://claude-a.example/fire",
            api_key="token-a",
            options=["--profile=a"],
        )
        backend_b = BackendConfig(
            name="claude-b",
            backend_type="claude-routine",
            url="https://claude-b.example/fire",
            api_key="token-b",
            options=["--profile=b"],
        )
        llm_config = MagicMock()
        llm_config.get_backend_config.side_effect = {"claude-a": backend_a, "claude-b": backend_b, "claude-routine": backend_b}.get
        github = MagicMock()
        issue = {"number": 1748, "title": "Preserve backend", "body": "Details", "labels": [], "state": "open"}

        with (
            patch("auto_coder.cloud_manager.Path.home", return_value=tmp_path),
            patch("auto_coder.claude_routine_client.get_llm_config", return_value=llm_config),
            patch("auto_coder.claude_routine_client.ClaudeRoutineClient.fire_routine", return_value=("session-a", None)),
            patch("auto_coder.issue_processor.get_commit_log", return_value="initial"),
        ):
            invoke_adopted(_process_issue_claude_routine_mode, "owner/repo", issue, AutomationConfig(), github, backend_name="claude-a")

            persisted = CloudManager("owner/repo").get_binding(1748)
            external = {"number": 99, "body": "Closes #1748"}
            assert _resolve_cloud_task_origin("owner/repo", external, github).origin is None
            assert CloudManager("owner/repo").add_session(99, persisted.task_id, persisted.provider, persisted.backend_name)
            resolution = _resolve_cloud_task_origin("owner/repo", external, github)

        assert persisted is not None
        assert persisted.provider == "claude-routine"
        assert persisted.backend_name == "claude-a"
        assert resolution.origin is not None
        reconstructed = resolution.origin.client
        assert reconstructed.backend_name == "claude-a"
        assert reconstructed.url == "https://claude-a.example/fire"
        assert reconstructed.token == "token-a"
        assert reconstructed.options == ["--profile=a"]

    @patch("auto_coder.issue_processor._process_issue_claude_routine_mode")
    @pytest.mark.usefixtures("admitted_specification_repository_pair")
    def test_process_issue_high_score_cloud_delegates_to_routine(self, mock_routine_mode):
        """Test _process_issue_high_score_cloud delegates to routine mode when configured."""
        mock_routine_mode.return_value = ["Fired routine"]

        config = AutomationConfig()
        issue_data = {"number": 55, "labels": ["difficult"]}
        mock_github = MagicMock()

        llm_config = LLMBackendConfiguration(
            backend_with_high_score_cloud_order=["claude-opus-routine"],
            backends={
                "claude-opus-routine": BackendConfig(
                    name="claude-opus-routine",
                    backend_type="claude-routine",
                    url="https://api.anthropic.com/fire",
                )
            },
        )

        with patch("auto_coder.llm_backend_config.get_llm_config", return_value=llm_config):
            actions = invoke_adopted(
                _process_issue_high_score_cloud,
                "owner/repo",
                issue_data,
                config,
                mock_github,
            )

        assert actions == ["Fired routine"]
        mock_routine_mode.assert_called_once_with(
            "owner/repo",
            issue_data,
            config,
            ANY,
            backend_name="claude-opus-routine",
            label_context=None,
            acceptance_observer=ANY,
            specification_pair=ANY,
            managed_contract=ANY,
            implementation_attempt=ANY,
            implementation_incarnation=ANY,
        )

    @patch("auto_coder.issue_processor._process_issue_codex_cloud_mode")
    @pytest.mark.usefixtures("admitted_specification_repository_pair")
    def test_process_issue_high_score_cloud_delegates_to_codex_cloud(self, mock_codex_cloud_mode):
        """Codex Cloud uses the asynchronous task path instead of local LLM execution."""
        mock_codex_cloud_mode.return_value = ["Started task"]
        config = AutomationConfig()
        issue_data = {"number": 56, "labels": ["difficult"]}
        mock_github = MagicMock()
        llm_config = LLMBackendConfiguration(
            backend_with_high_score_cloud_order=["codex-cloud"],
            backends={
                "codex-cloud": BackendConfig(
                    name="codex-cloud",
                    backend_type="codex-cloud",
                    environment_id="env_12345",
                )
            },
        )

        with patch("auto_coder.llm_backend_config.get_llm_config", return_value=llm_config):
            actions = invoke_adopted(_process_issue_high_score_cloud, "owner/repo", issue_data, config, mock_github)

        assert actions == ["Started task"]
        mock_codex_cloud_mode.assert_called_once_with(
            "owner/repo",
            issue_data,
            config,
            ANY,
            backend_name="codex-cloud",
            ordinary_dispatch=True,
            label_context=None,
            specification_pair=ANY,
            managed_contract=ANY,
            implementation_attempt=ANY,
            implementation_incarnation=ANY,
        )

    @pytest.mark.parametrize("active_dispatch", [False, True])
    def test_unconfigured_high_score_fallback_defers_before_local_action(self, tmp_path, monkeypatch, active_dispatch):
        """The difficult-Issue fallback crosses managed pair admission."""
        monkeypatch.setenv("HOME", str(tmp_path))
        issue_number = 57
        if active_dispatch:
            identity = IssueAttemptIdentity("owner", "repo", issue_number, "0")
            assert IssueDispatchGuard().reserve(identity, CandidateHandoff("local", "default")).admitted

        llm_config = LLMBackendConfiguration()
        with (
            patch("auto_coder.llm_backend_config.get_llm_config", return_value=llm_config),
            patch("auto_coder.cli_helpers.create_high_score_cloud_backend_manager", return_value=None),
            patch("auto_coder.cli_helpers.create_high_score_backend_manager", return_value=None),
            patch("auto_coder.issue_processor._take_issue_actions") as take_actions,
        ):
            actions = _process_issue_high_score_cloud(
                "owner/repo",
                {"number": issue_number, "labels": ["difficult"]},
                AutomationConfig(),
                MagicMock(),
            )

        expected = "recorded specification repository pair is missing" if active_dispatch else "specification repository is not configured"
        assert len(actions) == 1 and expected in actions[0]
        take_actions.assert_not_called()

    @pytest.mark.parametrize("selection,explicit", [(None, False), ("owner/repo#101", False), ("owner/repo#102", True), ("owner/repo#101", True)])
    @patch("auto_coder.automation_engine.LabelManager")
    @patch("auto_coder.issue_processor._process_issue_high_score_cloud")
    def test_automation_engine_routes_difficult_issue_to_high_score_cloud(self, mock_high_score_cloud, mock_label_manager, monkeypatch, selection, explicit):
        """Test that candidate with difficult label skips cloud mode and routes to high score cloud."""
        from unittest.mock import patch

        from auto_coder.issue_dispatch import DispatchOutcome, DispatchResult, IssueAttemptIdentity
        from auto_coder.issue_processor import IssueDispatchExecution

        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_ISSUE", "owner/repo#101")
        monkeypatch.delenv("AUTO_CODER_OPENSANDBOX_DIFFICULT_ISSUE", raising=False)
        monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)
        if selection:
            monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_DIFFICULT_ISSUE", selection)
        mock_high_score_cloud.return_value = ["High score cloud action"]
        mock_ctx = MagicMock()
        mock_ctx.__bool__.return_value = True
        mock_label_manager.return_value.__enter__.return_value = mock_ctx

        mock_github = MagicMock()
        mock_github.get_item_type_strict.return_value = "issue"
        mock_github.get_issue_dispatch_snapshot_strict.side_effect = lambda _repo, number: {
            "number": number,
            "body": "## Objective\n\nPreserve the tested issue behavior.\n\n## Requirements\nREQ-001: Preserve the tested dispatch behavior.",
            "labels": [{"name": "implementation-ready"}, {"name": "difficult"}],
        }
        mock_github.get_all_sub_issues.return_value = []

        config = AutomationConfig()
        engine = AutomationEngine(mock_github, config)

        candidate = Candidate(
            type="issue",
            priority=100,
            data={
                "body": "## Objective\n\nPreserve the tested issue behavior.\n\n## Requirements\nREQ-001: Preserve the tested dispatch behavior.",
                "number": 101,
                "title": "Difficult problem",
                "labels": [{"name": "difficult"}],
            },
        )
        from tests.issue_execution_support import use_adopted_engine_issue

        use_adopted_engine_issue(engine, candidate)

        dispatch = IssueDispatchExecution(DispatchResult(IssueAttemptIdentity("owner", "repo", 101, "0"), DispatchOutcome.DEFERRED), [])
        with patch("auto_coder.issue_processor._dispatch_issue_candidates", return_value=dispatch) as sibling:
            result = engine._process_single_candidate_unified("owner/repo", candidate, config, cloud_mode=True, explicit_only=explicit)
        if explicit and selection == "owner/repo#101":
            mock_high_score_cloud.assert_not_called()
            sibling.assert_called_once()
            assert sibling.call_args.args[4] == ["codex-opensandbox"]
            assert sibling.call_args.kwargs["opensandbox"] is True
        else:
            sibling.assert_not_called()
            mock_high_score_cloud.assert_called_once()
            assert result.success is True

    @patch("auto_coder.automation_engine.LabelManager")
    def test_difficult_issue_production_route_defers_before_unconfigured_local_fallback(self, mock_label_manager, tmp_path, monkeypatch):
        """The engine route preserves pair admission when cloud configuration is absent."""
        monkeypatch.setenv("HOME", str(tmp_path))
        mock_ctx = MagicMock()
        mock_ctx.__bool__.return_value = True
        mock_label_manager.return_value.__enter__.return_value = mock_ctx

        issue_body = "## Objective\n\nPreserve the tested issue behavior.\n\n## Requirements\nREQ-001: Preserve the tested dispatch behavior."
        mock_github = MagicMock()
        mock_github.get_item_type_strict.return_value = "issue"
        mock_github.get_issue_dispatch_snapshot_strict.return_value = {
            "number": 102,
            "body": issue_body,
            "labels": [{"name": "implementation-ready"}, {"name": "difficult"}],
        }
        mock_github.get_all_sub_issues.return_value = []

        config = AutomationConfig()
        engine = AutomationEngine(mock_github, config)
        candidate = Candidate(
            type="issue",
            priority=100,
            data={
                "body": issue_body,
                "number": 102,
                "title": "Difficult problem without cloud configuration",
                "labels": [{"name": "difficult"}],
            },
        )

        with (
            patch("auto_coder.llm_backend_config.get_llm_config", return_value=LLMBackendConfiguration()),
            patch("auto_coder.cli_helpers.create_high_score_cloud_backend_manager", return_value=None),
            patch("auto_coder.cli_helpers.create_high_score_backend_manager", return_value=None),
            patch("auto_coder.issue_processor._take_issue_actions") as take_actions,
        ):
            result = engine._process_single_candidate_unified("owner/repo", candidate, config, cloud_mode=False)

        assert result.success is False
        assert result.target_outcome.value == "deferred" and result.actions
        take_actions.assert_not_called()

    @patch("auto_coder.automation_engine.LabelManager")
    @patch("auto_coder.issue_processor._process_issue_high_score_cloud")
    @patch("auto_coder.automation_engine.AutomationEngine._take_issue_actions")
    def test_automation_engine_routes_difficult_issue_to_high_score_cloud_even_when_cloud_mode_is_false(self, mock_take_actions, mock_high_score_cloud, mock_label_manager):
        """Difficult issues always delegate to high score cloud, regardless of cloud_mode."""
        mock_high_score_cloud.return_value = ["High score cloud action"]
        mock_ctx = MagicMock()
        mock_ctx.__bool__.return_value = True
        mock_label_manager.return_value.__enter__.return_value = mock_ctx

        mock_github = MagicMock()
        mock_github.get_item_type_strict.return_value = "issue"
        mock_github.get_issue_dispatch_snapshot_strict.side_effect = lambda _repo, number: {
            "number": number,
            "body": "## Objective\n\nPreserve the tested issue behavior.\n\n## Requirements\nREQ-001: Preserve the tested dispatch behavior.",
            "labels": [{"name": "implementation-ready"}, {"name": "difficult"}],
        }
        mock_github.get_all_sub_issues.return_value = []

        config = AutomationConfig()
        engine = AutomationEngine(mock_github, config)

        candidate = Candidate(
            type="issue",
            priority=100,
            data={
                "body": "## Objective\n\nPreserve the tested issue behavior.\n\n## Requirements\nREQ-001: Preserve the tested dispatch behavior.",
                "number": 101,
                "title": "Difficult problem",
                "labels": [{"name": "difficult"}],
            },
        )
        from tests.issue_execution_support import use_adopted_engine_issue

        use_adopted_engine_issue(engine, candidate)

        result = engine._process_single_candidate_unified(
            "owner/repo",
            candidate,
            config,
            cloud_mode=False,  # cloud mode is OFF
        )

        # Should still route to high score cloud, not fall back to local processing
        mock_high_score_cloud.assert_called_once()
        mock_take_actions.assert_not_called()
        assert result.success is True
        assert result.actions == ["High score cloud action"]

    @patch("auto_coder.automation_engine.LabelManager")
    @patch("auto_coder.issue_processor._process_issue_high_score_cloud")
    @patch("auto_coder.automation_engine.AutomationEngine._take_issue_actions")
    def test_automation_engine_never_routes_parent_issue_through_cloud_lifecycle(self, mock_take_actions, mock_high_score_cloud, mock_label_manager):
        """A container parent is stopped before every implementation backend."""
        mock_ctx = MagicMock()
        mock_ctx.__bool__.return_value = True
        mock_label_manager.return_value.__enter__.return_value = mock_ctx

        mock_github = MagicMock()
        mock_github.get_item_type_strict.return_value = "issue"
        mock_github.get_issue_dispatch_snapshot_strict.side_effect = lambda _repo, number: {
            "number": number,
            "body": "## Requirements\nREQ-001: Preserve the tested dispatch behavior.",
            "state": "open",
            "labels": [],
        }
        mock_github.get_direct_sub_issues_strict.return_value = [{"number": 201, "state": "open"}]

        config = AutomationConfig()
        engine = AutomationEngine(mock_github, config)

        candidate = Candidate(
            type="issue",
            priority=100,
            data={
                "number": 200,
                "title": "Parent Issue",
                "labels": [],
            },
        )

        result = engine._process_single_candidate_unified(
            "owner/repo",
            candidate,
            config,
            cloud_mode=True,
        )

        mock_high_score_cloud.assert_not_called()
        mock_take_actions.assert_not_called()
        assert result.success is False
        assert "submission" in result.actions[0].lower() or "attributed" in result.actions[0].lower() or "unavailable" in result.actions[0].lower()
