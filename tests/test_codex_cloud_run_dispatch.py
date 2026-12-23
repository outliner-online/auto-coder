"""
Unit tests for routing Codex Cloud Issue dispatch through CloudRun (issue #1606).

These tests cover the acceptance scenarios from the issue:
- AC-001: initial Codex dispatch persists a durable CloudRun.
- AC-002: reprocessing the same attempt must not call start_task() again.
- AC-003: a missing @auto-coder label does not authorize duplicate dispatch.
- AC-004: duplicate protection survives a simulated process restart.
- AC-005/AC-006: CodexCloudRunPolicy allows only explicit manual retries.
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from auto_coder import codex_work_fence
from auto_coder.automation_config import AutomationConfig
from auto_coder.cloud_run import CloudRun, CloudRunEvent, CloudRunRepository
from auto_coder.cloud_run_policies import MANUAL_RETRY_REASON, CodexCloudRunPolicy
from auto_coder.codex_cloud_client import CodexSubmissionOutcome, CodexSubmissionResult
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_processor import _process_issue_codex_cloud_mode
from auto_coder.issue_stage_routing import ImplementationRetryRequest, IssueStageRoutingStore
from auto_coder.retry_dispatch import RetryDispatchRepository
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.issue_execution_support import invoke_adopted


def _issue_data(number: int = 100) -> dict:
    return {"specification_repository": "owner/spec", "specification_branch": "planning", "number": number, "title": "Fix it", "body": "Please fix", "labels": []}


class TestCodexCloudDispatchDuplicateProtection:
    """AC-001, AC-002, AC-003: durable CloudRun guards Codex Cloud dispatch."""

    @pytest.fixture(autouse=True)
    def _active_issue_slot(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        self.slots = ImplementationSlotRepository("owner/repo", 2)
        assert self.slots.reserve(ImplementationOwner("issue", 100))

    @patch("auto_coder.issue_processor.CloudManager")
    @patch("auto_coder.codex_cloud_client.CodexCloudClient")
    def test_initial_dispatch_persists_cloud_run(self, mock_client_type, mock_cloud_manager_type, tmp_path, monkeypatch):
        """AC-001: exactly one task is started and durably associated with the attempt."""
        monkeypatch.setenv("HOME", str(tmp_path))
        client = mock_client_type.return_value
        client.environment_id = "env-test"
        client.submit_task.return_value = CodexSubmissionResult(CodexSubmissionOutcome.ACCEPTED, "task-A", "https://chatgpt.com/codex/tasks/task-A")
        github_client = MagicMock()

        with patch("auto_coder.issue_processor.get_commit_log", return_value=""), patch("auto_coder.issue_processor.get_current_attempt", return_value=0):
            actions = invoke_adopted(
                _process_issue_codex_cloud_mode,
                "owner/repo",
                _issue_data(100),
                AutomationConfig(),
                github_client,
                backend_name="codex-cloud-luna",
                implementation_slots=self.slots,
            )

        client.submit_task.assert_called_once()
        assert actions == ["Started Codex Cloud task 'task-A' for issue #100"]

        run = CloudRunRepository("owner/repo").get(issue_number=100, attempt=0)
        assert run is not None
        assert run.provider == "codex-cloud"
        assert run.task_id == "task-A"

    @patch("auto_coder.issue_processor.CloudManager")
    @patch("auto_coder.codex_cloud_client.CodexCloudClient")
    def test_reprocessing_same_attempt_does_not_start_duplicate_task(self, mock_client_type, mock_cloud_manager_type, tmp_path, monkeypatch):
        """AC-002: task-A remains the run for attempt 0; start_task() is not called again."""
        monkeypatch.setenv("HOME", str(tmp_path))
        CloudRunRepository("owner/repo").save(CloudRun(repo_name="owner/repo", issue_number=100, attempt=0, provider="codex-cloud", task_id="task-A"))
        client = mock_client_type.return_value
        github_client = MagicMock()
        label_context = MagicMock()

        with patch("auto_coder.issue_processor.get_commit_log", return_value=""), patch("auto_coder.issue_processor.get_current_attempt", return_value=0):
            actions = invoke_adopted(
                _process_issue_codex_cloud_mode,
                "owner/repo",
                _issue_data(100),
                AutomationConfig(),
                github_client,
                backend_name="codex-cloud-luna",
                label_context=label_context,
            )

        client.submit_task.assert_not_called()
        github_client.add_comment_to_issue.assert_not_called()
        label_context.keep_label.assert_not_called()
        assert "historical run lacks" in actions[0]

        run = CloudRunRepository("owner/repo").get(issue_number=100, attempt=0)
        assert run.task_id == "task-A"

    @patch("auto_coder.issue_processor.CloudManager")
    @patch("auto_coder.codex_cloud_client.CodexCloudClient")
    def test_missing_label_does_not_authorize_duplicate_dispatch(self, mock_client_type, mock_cloud_manager_type, tmp_path, monkeypatch):
        """AC-003: no replacement task is created solely because @auto-coder is absent.

        The dispatch guard never inspects the issue's labels, so it behaves
        identically whether or not @auto-coder is present.
        """
        monkeypatch.setenv("HOME", str(tmp_path))
        CloudRunRepository("owner/repo").save(CloudRun(repo_name="owner/repo", issue_number=100, attempt=0, provider="codex-cloud", task_id="task-A"))
        client = mock_client_type.return_value
        issue_data = _issue_data(100)
        issue_data["labels"] = []  # @auto-coder absent

        with patch("auto_coder.issue_processor.get_commit_log", return_value=""), patch("auto_coder.issue_processor.get_current_attempt", return_value=0):
            actions = invoke_adopted(
                _process_issue_codex_cloud_mode,
                "owner/repo",
                issue_data,
                AutomationConfig(),
                MagicMock(),
                backend_name="codex-cloud-luna",
                implementation_slots=self.slots,
            )

        client.submit_task.assert_not_called()
        assert "historical run lacks" in actions[0]

    @patch("auto_coder.issue_processor.CloudManager")
    @patch("auto_coder.codex_cloud_client.CodexCloudClient")
    def test_restart_recovery_prevents_new_task_without_in_memory_state(self, mock_client_type, mock_cloud_manager_type, tmp_path, monkeypatch):
        """AC-004: a fresh CloudRunRepository (simulated restart) still blocks a new task."""
        monkeypatch.setenv("HOME", str(tmp_path))

        # A previous process persisted task-A and then exited.
        first_process_repo = CloudRunRepository("owner/repo")
        first_process_repo.save(CloudRun(repo_name="owner/repo", issue_number=100, attempt=0, provider="codex-cloud", task_id="task-A"))
        del first_process_repo

        client = mock_client_type.return_value

        with patch("auto_coder.issue_processor.get_commit_log", return_value=""), patch("auto_coder.issue_processor.get_current_attempt", return_value=0):
            actions = invoke_adopted(
                _process_issue_codex_cloud_mode,
                "owner/repo",
                _issue_data(100),
                AutomationConfig(),
                MagicMock(),
                backend_name="codex-cloud-luna",
                implementation_slots=self.slots,
            )

        client.submit_task.assert_not_called()
        assert "historical run lacks" in actions[0]

    @patch("auto_coder.issue_processor.CloudManager")
    @patch("auto_coder.codex_cloud_client.CodexCloudClient")
    def test_manual_new_attempt_is_not_blocked_by_old_run(self, mock_client_type, mock_cloud_manager_type, tmp_path, monkeypatch):
        """AC-006: a human-authorized new attempt is not prevented by the old run.

        A manual retry increments the Issue attempt (e.g. via
        attempt_manager.increment_attempt), so the new attempt has no
        CloudRun yet and dispatch proceeds normally.
        """
        monkeypatch.setenv("HOME", str(tmp_path))
        CloudRunRepository("owner/repo").save(CloudRun(repo_name="owner/repo", issue_number=100, attempt=0, provider="codex-cloud", task_id="task-A"))
        client = mock_client_type.return_value
        client.environment_id = "env-test"
        client.submit_task.return_value = CodexSubmissionResult(CodexSubmissionOutcome.ACCEPTED, "task-B")

        with patch("auto_coder.issue_processor.get_commit_log", return_value=""), patch("auto_coder.issue_processor.get_current_attempt", return_value=1):
            actions = invoke_adopted(
                _process_issue_codex_cloud_mode,
                "owner/repo",
                _issue_data(100),
                AutomationConfig(),
                MagicMock(),
                backend_name="codex-cloud-luna",
                implementation_slots=self.slots,
            )

        client.submit_task.assert_called_once()
        assert actions == ["Started Codex Cloud task 'task-B' for issue #100"]

        # The old run for attempt 0 is untouched; the new attempt owns task-B.
        repo = CloudRunRepository("owner/repo")
        assert repo.get(issue_number=100, attempt=0).task_id == "task-A"
        assert repo.get(issue_number=100, attempt=1).task_id == "task-B"

    @patch("auto_coder.issue_processor.CloudManager")
    @patch("auto_coder.codex_cloud_client.CodexCloudClient")
    def test_owned_retry_replay_reuses_attempt_and_accepted_receipt(self, mock_client_type, mock_cloud_manager_type, tmp_path, monkeypatch):
        """The production adapter consumes R/A once and reconstructs its receipt."""
        monkeypatch.setenv("HOME", str(tmp_path))
        mock_cloud_manager_type.return_value.ensure_binding.return_value = True
        mock_cloud_manager_type.return_value.promote_retry_binding.return_value = "current"
        mock_cloud_manager_type.return_value.confirm_retry_binding.side_effect = lambda issue, binding, may_confirm, mark_current: (mark_current(), "current")[1]
        client = mock_client_type.return_value
        client.environment_id = "env-production"
        client.submit_task.return_value = CodexSubmissionResult(CodexSubmissionOutcome.ACCEPTED, "task-retry", "https://example.test/task-retry")
        routing = IssueStageRoutingStore(Path.home() / ".auto-coder" / "issue-stage-routing.sqlite3")
        routing.accept_retry_request("request-2185", "owner/repo", 100, "generation-1")
        routing.capture_retry_predecessor("request-2185", None, None, None)
        retry = routing.mark_retry_owned("request-2185", "execution-1")

        with (
            patch("auto_coder.issue_processor.get_commit_log", return_value=""),
            patch("auto_coder.issue_processor.get_current_attempt", return_value=2),
            patch("auto_coder.issue_processor.increment_attempt", return_value=3) as increment,
        ):
            first = invoke_adopted(_process_issue_codex_cloud_mode, "owner/repo", _issue_data(100), AutomationConfig(), MagicMock(), "codex-alias", retry_authority=retry, implementation_slots=self.slots)
            second = invoke_adopted(_process_issue_codex_cloud_mode, "owner/repo", _issue_data(100), AutomationConfig(), MagicMock(), "codex-alias", retry_authority=retry, implementation_slots=self.slots)

        client.submit_task.assert_called_once()
        increment.assert_called_once_with("owner/repo", 100, attempt_number=3)
        assert first == ["Started Codex Cloud task 'task-retry' for issue #100"]
        assert "already accepted" in second[0]
        handoff = RetryDispatchRepository("owner/repo").get("request-2185")
        assert handoff is not None
        assert handoff.numeric_attempt == 3
        assert handoff.external_id == "task-retry"
        assert handoff.tracking_complete is True
        run = CloudRunRepository("owner/repo").get(100, 3)
        assert run is not None
        assert (run.task_id, run.publication_head_repository, run.publication_head_ref) == (
            "task-retry",
            "owner/repo",
            "issue-100-attempt-3-codex-cloud",
        )

    @patch("auto_coder.codex_cloud_client.CodexCloudClient")
    def test_concurrent_production_dispatch_crosses_submission_once(self, mock_client_type, tmp_path, monkeypatch):
        """Two supported processors coordinate through the repository lock and claim."""
        monkeypatch.setenv("HOME", str(tmp_path))
        client = mock_client_type.return_value
        client.environment_id = "env-production"
        client.submit_task.return_value = CodexSubmissionResult(CodexSubmissionOutcome.ACCEPTED, "task_e_123")

        from tests.issue_execution_support import adopt_issue

        adopt_issue("owner/repo", 100).provider("direct-provider")

        def dispatch() -> list[str]:
            return invoke_adopted(_process_issue_codex_cloud_mode, "owner/repo", _issue_data(), AutomationConfig(), MagicMock(), "codex-cloud-luna", implementation_slots=self.slots)

        with patch("auto_coder.issue_processor.get_commit_log", return_value=""), patch("auto_coder.issue_processor.get_current_attempt", return_value=0), ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: dispatch(), range(2)))

        client.submit_task.assert_called_once()
        run = CloudRunRepository("owner/repo").get(100, 0)
        assert run is not None
        assert run.task_id == "task_e_123"
        assert run.backend_name == "codex-cloud-luna"
        assert run.environment_id == "env-production"
        assert any("Started Codex Cloud" in result[0] for result in results)

    @pytest.mark.parametrize("retry", [False, True])
    @pytest.mark.parametrize("refusal", ["setup", "publication"])
    @patch("auto_coder.codex_cloud_client.CodexCloudClient")
    def test_direct_pre_send_refusal_returns_actions(self, mock_client_type, refusal, retry, monkeypatch):
        roles = WorkflowPrBindingRepository("owner/repo")
        authority = None
        if retry:
            routing = IssueStageRoutingStore(Path.home() / ".auto-coder" / "issue-stage-routing.sqlite3")
            routing.accept_retry_request("direct-retry", "owner/repo", 100, "generation-1")
            routing.capture_retry_predecessor("direct-retry", None, None, None)
            authority = routing.mark_retry_owned("direct-retry", "execution-1")

        def refuse(*args, **kwargs):
            raise RuntimeError("setup refused")

        if refusal == "setup":
            monkeypatch.setattr(codex_work_fence, "production_codex_issue_fence", refuse)
        else:
            rival = roles.reserve(target_branch="main", head_repository="owner/repo", head_ref="older", members=(100,), purpose=WorkflowPrPurpose.IMPLEMENTATION, publication_attempt="prior", specification_repository="owner/specifications", specification_branch="main")
            assert rival.binding is not None
        with (
            patch("auto_coder.issue_processor.get_current_attempt", return_value=0),
            patch("auto_coder.issue_processor.increment_attempt", return_value=1),
        ):
            actions = invoke_adopted(_process_issue_codex_cloud_mode, "owner/repo", _issue_data(), AutomationConfig(), MagicMock(), "named", implementation_slots=self.slots, retry_authority=authority)
        if refusal == "setup":
            assert actions == ["Deferred Codex Cloud task for issue #100: retirement accounting is unavailable: setup refused"]
            assert roles.pending_implementation_bindings() == ()
        else:
            assert actions == [f"Codex Cloud attempt {int(retry)} not submitted for issue #100: implementation role {rival.binding.binding_id} is reserved for prior"]
            assert roles.pending_implementation_bindings() == (rival.binding,)
        mock_client_type.return_value.submit_task.assert_not_called()
        assert CloudRunRepository("owner/repo").list_all() == []
        if retry:
            assert RetryDispatchRepository("owner/repo").get("direct-retry").outcome == "definitely-not-started"

    @patch("auto_coder.codex_cloud_client.CodexCloudClient")
    def test_direct_failure_after_entry_cannot_prove_non_delivery(self, mock_client_type):
        client = mock_client_type.return_value
        client.submit_task.side_effect = RuntimeError("Codex reconstruction receipt is stale")
        with patch("auto_coder.issue_processor.get_current_attempt", return_value=0):
            first, replay = [invoke_adopted(_process_issue_codex_cloud_mode, "owner/repo", _issue_data(), AutomationConfig(), MagicMock(), "named", implementation_slots=self.slots) for _ in range(2)]
        client.submit_task.assert_called_once()
        assert first == ["Deferred Codex Cloud task for issue #100: fenced submission failed: Codex reconstruction receipt is stale"]
        assert "operator attention" in replay[0]
        (run,) = CloudRunRepository("owner/repo").list_all()
        assert run.submission_outcome == "indeterminate" and not run.task_id
        (role,) = WorkflowPrBindingRepository("owner/repo").pending_implementation_bindings()
        assert role.publication_attempt == run.product_publication_attempt

    @pytest.mark.parametrize("lost", [False, True])
    @patch("auto_coder.codex_cloud_client.CodexCloudClient")
    def test_direct_stale_registration_preserves_winning_submission(self, mock_client_type, monkeypatch, lost):
        """Let a competitor finish after reconstruction but before registration."""
        client = mock_client_type.return_value
        client.environment_id = "env-production"
        outcome = CodexSubmissionOutcome.INDETERMINATE if lost else CodexSubmissionOutcome.ACCEPTED
        client.submit_task.return_value = CodexSubmissionResult(outcome, task_id="" if lost else "winner")
        prepare = codex_work_fence.production_codex_issue_fence
        winners = []

        def dispatch():
            return invoke_adopted(_process_issue_codex_cloud_mode, "owner/repo", _issue_data(), AutomationConfig(), MagicMock(), "named", implementation_slots=self.slots)

        def interleave(*args, **kwargs):
            prepared = prepare(*args, **kwargs)
            monkeypatch.setattr(codex_work_fence, "production_codex_issue_fence", prepare)
            dispatch()
            winners.append(CloudRunRepository("owner/repo").get(100, 0))
            return prepared

        monkeypatch.setattr(codex_work_fence, "production_codex_issue_fence", interleave)
        with patch("auto_coder.issue_processor.get_current_attempt", return_value=0):
            loser = dispatch()
            replay = dispatch()

        assert loser == ["Deferred Codex Cloud task for issue #100: accounting fence refused entry: Codex reconstruction receipt is stale"]
        client.submit_task.assert_called_once()
        (winner,) = winners
        assert CloudRunRepository("owner/repo").list_all() == [winner]
        assert winner.submission_outcome == outcome.value
        assert winner.task_id == ("" if lost else "winner")
        (role,) = WorkflowPrBindingRepository("owner/repo").pending_implementation_bindings()
        assert role.publication_attempt == winner.product_publication_attempt
        assert ("operator attention" if lost else "skipped duplicate dispatch") in replay[0]

    @patch("auto_coder.codex_cloud_client.CodexCloudClient")
    def test_indeterminate_submission_survives_restart_and_suppresses_retry(self, mock_client_type, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        client = mock_client_type.return_value
        client.environment_id = "env-production"
        client.submit_task.return_value = CodexSubmissionResult(CodexSubmissionOutcome.INDETERMINATE, diagnostic="response lost")
        common = patch("auto_coder.issue_processor.get_commit_log", return_value="")
        attempt = patch("auto_coder.issue_processor.get_current_attempt", return_value=0)
        with common, attempt:
            first = invoke_adopted(_process_issue_codex_cloud_mode, "owner/repo", _issue_data(), AutomationConfig(), MagicMock(), "named", implementation_slots=self.slots)
        with patch("auto_coder.issue_processor.get_commit_log", return_value=""), patch("auto_coder.issue_processor.get_current_attempt", return_value=0):
            second = invoke_adopted(_process_issue_codex_cloud_mode, "owner/repo", _issue_data(), AutomationConfig(), MagicMock(), "changed", implementation_slots=self.slots)

        client.submit_task.assert_called_once()
        assert "indeterminate" in first[0]
        assert "operator attention" in second[0]
        assert CloudRunRepository("owner/repo").list_all()[0].backend_name == "named"


class TestCodexCloudRunPolicy:
    """AC-005, AC-006: manual-only retry policy."""

    def _run(self) -> CloudRun:
        return CloudRun(repo_name="owner/repo", issue_number=100, attempt=0, provider="codex-cloud", task_id="task-A")

    def test_automatic_reasons_never_allow_a_new_attempt(self):
        policy = CodexCloudRunPolicy()
        for reason in ("failed", "paused", "unknown", "stalled-timeout", "no-pr", "running"):
            event = CloudRunEvent(run=self._run(), reason=reason, proposed_attempt=1)
            assert policy.allow_new_attempt(event) is False

    def test_explicit_manual_reason_allows_a_new_attempt(self):
        policy = CodexCloudRunPolicy()
        event = CloudRunEvent(run=self._run(), reason=MANUAL_RETRY_REASON, proposed_attempt=1)
        assert policy.allow_new_attempt(event) is True
