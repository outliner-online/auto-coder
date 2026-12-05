"""Resolved pairs gate new work, while retained receipts own recovery."""

from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.cloud_manager import CloudManager, CloudTaskBinding
from auto_coder.cloud_run import CloudRunRepository
from auto_coder.codex_cloud_client import CodexSubmissionOutcome, CodexSubmissionResult
from auto_coder.execution_trace import Outcome, get_trace_collector
from auto_coder.issue_processor import _process_issue_codex_cloud_mode
from auto_coder.retry_dispatch import RetryDispatchRepository
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_codex_retry_promotion import _authority


@pytest.mark.parametrize("retry", [False, True, "definitely-unsent"])
@pytest.mark.parametrize("pair", [{}, {"specification_repository": "owner/repo", "specification_branch": "main"}])
def test_unadmitted_pair_cannot_start_new_cloud_work(tmp_path, monkeypatch, retry, pair):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority() if retry else None
    receipts = RetryDispatchRepository("owner/repo")
    if retry == "definitely-unsent":
        receipts.claim(authority, "codex-cloud", "codex-alias", {"base_branch": "main"})
        receipts.record_outcome(authority.request_id, "definitely-not-started")
    before = receipts.get("request-1")
    with patch("auto_coder.codex_cloud_client.CodexCloudClient") as client, patch("auto_coder.issue_processor.get_current_attempt", return_value=4):
        actions = _process_issue_codex_cloud_mode("owner/repo", {"number": 2223, **pair}, AutomationConfig(), MagicMock(), "codex-alias", retry_authority=authority)
    assert actions == ["Deferred Codex Cloud task for issue #2223: " + ("specification repository must be distinct" if pair else "resolved specification repository pair is required before submission")]
    client.assert_not_called()
    assert CloudRunRepository("owner/repo").list_for_issue(2223) == []
    assert RetryDispatchRepository("owner/repo").get("request-1") == before
    assert WorkflowPrBindingRepository("owner/repo").get_active(2223, WorkflowPrPurpose.IMPLEMENTATION).binding is None


@pytest.mark.parametrize("pair", [{}, {"specification_repository": "owner/repo", "specification_branch": "main"}])
def test_pair_gate_cannot_reacquire_retry_when_another_worker_records_unsent(tmp_path, monkeypatch, pair):
    """Settle the old claim at the boundary after any caller-side snapshot."""
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    writer = RetryDispatchRepository("owner/repo")
    claimed, may_create = writer.claim(authority, "codex-cloud", "codex-alias", {"base_branch": "main"})
    assert may_create
    original_claim = RetryDispatchRepository.claim
    settled = []

    def settle_before_claim(self, *args, **kwargs):
        assert writer.get(authority.request_id) == claimed
        settled.append(writer.record_outcome(authority.request_id, "definitely-not-started", diagnostic="worker observed a pre-send refusal"))
        return original_claim(self, *args, **kwargs)

    with (
        patch.object(RetryDispatchRepository, "claim", settle_before_claim),
        patch("auto_coder.codex_cloud_client.CodexCloudClient") as client,
        patch("auto_coder.issue_processor.get_current_attempt", return_value=4),
        patch("auto_coder.issue_processor.increment_attempt") as increment,
        patch.object(RetryDispatchRepository, "allocate_numeric_attempt") as allocate,
        patch.object(WorkflowPrBindingRepository, "reserve") as reserve,
    ):
        actions = _process_issue_codex_cloud_mode("owner/repo", {"number": 2223, **pair}, AutomationConfig(), MagicMock(), "codex-alias", retry_authority=authority)

    assert len(settled) == 1
    assert writer.get(authority.request_id) == settled[0]
    assert settled[0].creation_id == claimed.creation_id
    assert settled[0].outcome == "definitely-not-started"
    assert settled[0].numeric_attempt is None
    assert actions == ["Deferred Codex Cloud task for issue #2223: " + ("specification repository must be distinct" if pair else "resolved specification repository pair is required before submission")]
    allocate.assert_not_called()
    increment.assert_not_called()
    reserve.assert_not_called()
    client.assert_not_called()
    assert CloudRunRepository("owner/repo").list_for_issue(2223) == []


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("outcome", [CodexSubmissionOutcome.ACCEPTED, CodexSubmissionOutcome.INDETERMINATE])
def test_retained_cloud_attempt_recovers_without_current_pair(tmp_path, monkeypatch, retry, outcome):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority() if retry else None
    issue = {"number": 2223, "title": "Implement", "specification_repository": "owner/spec", "specification_branch": "planning"}
    config = AutomationConfig()
    config.MAIN_BRANCH = "release"
    with (
        patch("auto_coder.codex_cloud_client.CodexCloudClient") as client_type,
        patch("auto_coder.issue_processor.get_current_attempt", return_value=4),
        patch("auto_coder.issue_processor.increment_attempt", return_value=5),
        patch("auto_coder.issue_processor.get_commit_log", return_value=""),
    ):
        client = client_type.return_value
        client.environment_id = "environment-retained"

        def submit(_prompt, *, repo_name, base_branch, title):
            reserved = WorkflowPrBindingRepository(repo_name).get_active(2223, WorkflowPrPurpose.IMPLEMENTATION)
            assert reserved.binding is not None
            assert (reserved.binding.repository, reserved.binding.target_branch, reserved.binding.specification_repository, reserved.binding.specification_branch) == ("owner/repo", base_branch, "owner/spec", "planning")
            return CodexSubmissionResult(outcome, "task_e_Retained" if outcome is CodexSubmissionOutcome.ACCEPTED else "", "https://chatgpt.com/remote/task_e_Retained" if outcome is CodexSubmissionOutcome.ACCEPTED else "", diagnostic="response lost")

        client.submit_task.side_effect = submit
        first = _process_issue_codex_cloud_mode("owner/repo", issue, config, MagicMock(), "codex-alias", retry_authority=authority)
        attempt = 5 if retry else 4
        retained = CloudRunRepository("owner/repo").get(2223, attempt)
        assert retained is not None
        role = WorkflowPrBindingRepository("owner/repo").get_active(2223, WorkflowPrPurpose.IMPLEMENTATION)
        assert role.binding is not None
        assert (role.binding.repository, role.binding.target_branch, role.binding.specification_repository, role.binding.specification_branch) == ("owner/repo", "release", "owner/spec", "planning")
        if outcome is CodexSubmissionOutcome.ACCEPTED:
            assert first == ["Started Codex Cloud task 'task_e_Retained' for issue #2223"]
            # A restart must repair this projection from the receipt, without
            # replacing the role or guessing a pair from current configuration.
            CloudManager("owner/repo").cloud_file_path.unlink()
        else:
            assert "indeterminate" in first[0]
        if outcome is CodexSubmissionOutcome.ACCEPTED:
            config.MAIN_BRANCH = "changed"
        client_type.reset_mock()
        collector = get_trace_collector()
        with collector.start_execution("owner/repo", "issue", 2223, origin="worker"):
            second = _process_issue_codex_cloud_mode("owner/repo", {"number": 2223}, config, MagicMock(), "codex-alias", retry_authority=authority)
        client_type.assert_not_called()
    recovered = CloudRunRepository("owner/repo").get(2223, attempt)
    assert recovered == retained
    assert WorkflowPrBindingRepository("owner/repo").get_active(2223, WorkflowPrPurpose.IMPLEMENTATION) == role
    if outcome is CodexSubmissionOutcome.ACCEPTED:
        assert "skipped duplicate dispatch" in second[0]
        assert CloudManager("owner/repo").read_bindings_strict()["2223"] == CloudTaskBinding("codex-cloud", "task_e_Retained", "codex-alias")
        if retry:
            assert RetryDispatchRepository("owner/repo").get(authority.request_id).tracking_complete
        else:
            events = [event for event in collector.get_snapshot(repository="owner/repo", item_type="issue", item_number=2223).events if event.stage_id == "issue.dispatch.codex-cloud"]
            assert len(events) == 1
            assert events[0].outcome == Outcome.SKIPPED.value
            assert events[0].facts["task_id"] == "task_e_Retained"
    else:
        assert "indeterminate" in second[0]
