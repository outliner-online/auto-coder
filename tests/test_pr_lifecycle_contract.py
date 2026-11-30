"""Maintained production-origin contracts for PR lifecycle extraction.

These tests deliberately enter through production functions and replace only
GitHub/provider/Git effect boundaries.  They are selectable as a stable group
with ``-m pr_lifecycle_contract``.
"""

import subprocess
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.adversarial_validator import AdversarialValidationResult, format_adversarial_validation_comment
from auto_coder.automation_config import AutomationConfig, ProcessedPRResult, PRProcessingOutcome
from auto_coder.automation_engine import AutomationEngine
from auto_coder.ci_observation import (
    CIConclusion,
    CIObservationSnapshot,
    ObservationAvailability,
    ObservationRequest,
    ObservationSubject,
    WorkflowExecutionIdentity,
    WorkflowObservation,
)
from auto_coder.ci_repair_authority import CIRepairAuthority
from auto_coder.cloud_manager import CloudTaskBinding
from auto_coder.durable_repair_allowance import RepairAllowanceLedger
from auto_coder.execution_trace import Outcome, TraceCollector, get_trace_collector
from auto_coder.github_app_reviewer import ReviewPublicationResult
from auto_coder.github_ci_observer import fence_active_ci_observations
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.local_ci_repair_execution import LocalCIRepairResult
from auto_coder.local_review_repair import LocalReviewRepairRequest, admit_local_repair_allowance
from auto_coder.pr_processor import (
    ClaimedReviewThreadGateState,
    CloudTaskOrigin,
    CloudTaskOriginResolution,
    CodexCloudFeedbackResult,
    PRActionList,
    PRReviewCoordinationResult,
    TwoTierGateInputs,
    _dispatch_local_ci_failure_repair,
    _handle_pr_merge,
    _start_mergeability_remediation,
    process_pull_request,
)
from auto_coder.pr_repair_dispatch import PRRepairResult, RepairDisposition, RepairFactState, RepairOrigin
from auto_coder.pr_review_cycle import VERDICT_FINDINGS, ContractSnapshot, Finding, PrReviewCycleRepository, RoundProvenance, StrongPolicyIdentity
from auto_coder.pr_review_resumption import RetainedClosureResumption
from auto_coder.two_tier_pr_gate import TwoTierPrGate
from auto_coder.util.gh_cache import PullRequestRepairMetadata, ReviewThread, ReviewThreadComment
from auto_coder.util.github_action import GitHubActionsStatusResult, _check_github_actions_status
from auto_coder.utils import CommandResult
from tests.pr_automation_fakes import install_mock_pr_history
from tests.test_accepted_finding_bridge import _simulated_review_source

pytestmark = [pytest.mark.pr_lifecycle_contract, pytest.mark.pr_repair_contract]

REPOSITORY = "owner/repo"
PR_NUMBER = 2501
H1 = "1" * 40
H2 = "2" * 40


@contextmanager
def _simulated_pr_review_worktree(worktree: Path, head: str) -> Iterator[str]:
    """Bind declared synthetic Git evidence inside its own execution thread."""
    worktree.mkdir(exist_ok=True)
    with _simulated_review_source(worktree, head):
        yield str(worktree)


@pytest.mark.parametrize(
    ("execution", "disposition"),
    [
        (LocalCIRepairResult(("published",), True, H2, True), RepairDisposition.APPLIED),
        (LocalCIRepairResult(("push failed",), True, H2, False, failure_reason="push failed"), RepairDisposition.FAILED),
        (LocalCIRepairResult(("quota wait",), retry_not_before=4321.0, quota_deferred=True), RepairDisposition.DEFERRED),
        (LocalCIRepairResult(("no correction",)), RepairDisposition.REFUSED),
    ],
)
def test_local_ci_executor_facts_cross_typed_pr_repair_boundary(execution, disposition):
    """REQ-001/002: local executor facts, not action wording, control orchestration."""
    pr_data = {
        "number": PR_NUMBER,
        "head": {"sha": H1},
        "base": {"ref": "main"},
    }

    result = _dispatch_local_ci_failure_repair(REPOSITORY, pr_data, lambda: execution)

    assert result.disposition is disposition
    assert result.actions == execution.actions
    assert result.repository == REPOSITORY
    assert result.pr_number == PR_NUMBER
    assert result.input_head == H1
    assert result.base_ref == "main"
    assert result.resulting_head == execution.candidate_head
    assert result.retry_not_before == execution.retry_not_before
    if disposition is RepairDisposition.APPLIED:
        assert result.synchronization_state is RepairFactState.AVAILABLE
        assert result.synchronized is True


@pytest.mark.parametrize(
    "repair_result",
    [
        PRRepairResult(
            RepairDisposition.APPLIED,
            reason="published H2",
            resulting_head_state=RepairFactState.AVAILABLE,
            resulting_head=H2,
            synchronization_state=RepairFactState.AVAILABLE,
            synchronized=True,
        ),
        PRRepairResult(
            RepairDisposition.DEFERRED,
            reason="provider quota",
            retry_not_before=4321.0,
        ),
    ],
)
def test_public_processing_preserves_typed_repair_evidence(tmp_path, monkeypatch, repair_result):
    """REQ-002: public processing retains repair facts through its controller result."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    config = AutomationConfig()
    pr_data = {
        "number": PR_NUMBER,
        "title": "Typed repair",
        "body": "<!-- auto-coder:local-llm -->\n\nCloses #2501",
        "user": {"login": "local-maintainer"},
        "labels": [],
        "head": {"ref": "feature", "sha": H1},
    }
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)

    def take_actions(_client, _repo, _pr, _config, status, **_kwargs):
        status.repair_result = repair_result
        status.retry_not_before = repair_result.retry_not_before
        status.outcome = PRProcessingOutcome.DEFERRED
        actions = PRActionList(repair_result.actions)
        actions.repair_result = repair_result
        actions.retry_not_before = repair_result.retry_not_before
        return actions

    with ExitStack() as stack:
        unsafe = stack.enter_context(patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr"))
        stack.enter_context(patch("auto_coder.pr_processor._close_empty_pr", return_value=SimpleNamespace(closed=False)))
        stack.enter_context(patch("auto_coder.pr_processor._close_stale_jules_pr", return_value=SimpleNamespace(closed=False)))
        stack.enter_context(patch("auto_coder.pr_processor._should_skip_waiting_for_jules", return_value=False))
        stack.enter_context(patch("auto_coder.pr_processor._link_jules_pr_to_issue", return_value=True))
        stack.enter_context(patch("auto_coder.pr_processor._link_codex_cloud_pr_to_issue", return_value=None))
        stack.enter_context(patch("auto_coder.pr_processor._check_github_actions_status", return_value=MagicMock()))
        stack.enter_context(patch("auto_coder.pr_processor._take_pr_actions", side_effect=take_actions))
        label = stack.enter_context(patch("auto_coder.pr_processor.LabelManager"))
        label.return_value.__enter__.return_value = True
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)

        result = process_pull_request(client, config, REPOSITORY, pr_data)

    assert result.repair_result is repair_result
    assert result.retry_not_before == repair_result.retry_not_before
    assert result.repair_result.reason == repair_result.reason
    assert result.repair_result.resulting_head == repair_result.resulting_head
    assert result.repair_result.synchronization_state is repair_result.synchronization_state


@pytest.mark.parametrize(
    "base_result",
    [
        PRRepairResult(
            RepairDisposition.APPLIED,
            resulting_head_state=RepairFactState.AVAILABLE,
            resulting_head=H2,
            synchronization_state=RepairFactState.AVAILABLE,
            synchronized=True,
        ),
        PRRepairResult(
            RepairDisposition.ACCEPTED_OR_UNCERTAIN,
            reason="existing Jules session accepted conflict work",
            attempt_started=True,
        ),
    ],
)
def test_handler_preserves_terminal_optional_base_update_evidence(tmp_path, monkeypatch, base_result):
    """REQ-002: base execution facts cross the real local CI composition and handler."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    config = AutomationConfig()
    config.SKIP_MAIN_UPDATE_WHEN_CHECKS_FAIL = False
    failed = _snapshot(ObservationAvailability.KNOWN, CIConclusion.FAILURE)
    pr_data = {
        "number": PR_NUMBER,
        "body": "<!-- auto-coder:local-llm -->\nCloses #2501",
        "labels": [],
        "head": {"ref": "feature", "sha": H1},
        "base": {"ref": "main"},
    }
    update_actions = PRActionList(("base executor completed",))
    update_actions.repair_result = base_result
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)

    with (
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress"),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch(
            "auto_coder.pr_processor._check_github_actions_status",
            return_value=GitHubActionsStatusResult(success=False, ids=[701], observation=failed),
        ),
        patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("auto_coder.pr_processor.cmd.run_command", return_value=SimpleNamespace(success=True, stdout="feature\n")),
        patch("auto_coder.pr_processor.current_ci_failure_authority", return_value=nullcontext(SimpleNamespace(allowed=True))),
        patch("auto_coder.pr_processor.BranchManager", return_value=nullcontext()),
        patch("auto_coder.pr_processor._update_with_base_branch", return_value=update_actions),
        patch("auto_coder.pr_processor._apply_github_actions_fix") as correction,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})

    correction.assert_not_called()
    assert actions.repair_result is not None
    assert actions.repair_result.disposition is base_result.disposition
    assert actions.repair_result.resulting_head == base_result.resulting_head
    assert actions.repair_result.synchronized is base_result.synchronized
    assert actions.repair_result.attempt_started == base_result.attempt_started


def _snapshot(
    availability: ObservationAvailability,
    conclusion: CIConclusion | None = None,
    *,
    head_sha: str = H1,
    attempt: int = 1,
) -> CIObservationSnapshot:
    facts = ()
    if conclusion is not None:
        facts = (
            WorkflowObservation(
                WorkflowExecutionIdentity("pr-tests", "701", attempt),
                conclusion,
                "PR Tests",
                workflow_path=".github/workflows/pr-tests.yml",
            ),
        )
    return CIObservationSnapshot(
        ObservationSubject("https://api.github.test", REPOSITORY, PR_NUMBER, head_sha),
        ObservationRequest("github-actions", "checks+workflows"),
        f"cycle-{availability.value}-{attempt}",
        0,
        availability,
        facts,
        unavailable_reason="provider unavailable" if availability is ObservationAvailability.UNAVAILABLE else None,
    )


@pytest.mark.parametrize(
    ("snapshot", "success", "pending", "error", "ids"),
    [
        (_snapshot(ObservationAvailability.KNOWN, CIConclusion.SUCCESS), True, False, None, [701]),
        (_snapshot(ObservationAvailability.KNOWN, CIConclusion.PENDING), False, True, None, [701]),
        (_snapshot(ObservationAvailability.KNOWN_EMPTY), False, True, "No current CI observations", []),
        (_snapshot(ObservationAvailability.UNAVAILABLE), False, False, "provider unavailable", []),
        (_snapshot(ObservationAvailability.SUPERSEDED), False, False, "superseded", []),
    ],
)
def test_real_ci_interpreter_preserves_non_authorizing_observations(snapshot, success, pending, error, ids):
    """REQ-001/002: GitHub-shaped observations reach the real interpreter."""
    client = SimpleNamespace(token="controlled-token")
    pr_data = {"number": PR_NUMBER, "head": {"sha": H1}}

    with patch("auto_coder.util.github_action.get_ghapi_client", return_value=MagicMock()), patch("auto_coder.util.github_action.observe_ci", return_value=snapshot):
        result = _check_github_actions_status(REPOSITORY, pr_data, AutomationConfig(), client)

    assert result.success is success
    assert result.in_progress is pending
    assert result.error == error
    assert result.ids == ids
    assert result.observation is snapshot


def test_real_ci_interpreter_uses_only_newest_workflow_attempt():
    """REQ-002: a pending H2 observation supersedes an older green attempt."""
    old = _snapshot(ObservationAvailability.KNOWN, CIConclusion.SUCCESS).facts[0]
    new = WorkflowObservation(
        WorkflowExecutionIdentity("pr-tests", "701", 2),
        CIConclusion.PENDING,
        "PR Tests",
        workflow_path=".github/workflows/pr-tests.yml",
    )
    snapshot = CIObservationSnapshot(
        ObservationSubject("https://api.github.test", REPOSITORY, PR_NUMBER, H2),
        ObservationRequest("github-actions", "checks+workflows"),
        "cycle-h2",
        0,
        ObservationAvailability.KNOWN,
        (old, new),
    )
    client = SimpleNamespace(token="controlled-token")

    with patch("auto_coder.util.github_action.get_ghapi_client", return_value=MagicMock()), patch("auto_coder.util.github_action.observe_ci", return_value=snapshot):
        result = _check_github_actions_status(REPOSITORY, {"number": PR_NUMBER, "head": {"sha": H2}}, AutomationConfig(), client)

    assert result.success is False
    assert result.in_progress is True
    assert result.ids == [701]


@pytest.mark.parametrize("obsolete", [CIConclusion.FAILURE, CIConclusion.PENDING])
def test_handler_preserves_real_interpreter_newest_attempt_semantics(tmp_path, monkeypatch, obsolete):
    """REQ-005: obsolete attempts cannot override the interpreted green route."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    old = WorkflowObservation(
        WorkflowExecutionIdentity("pr-tests", "701", 1),
        obsolete,
        "PR Tests",
        workflow_path=".github/workflows/pr-tests.yml",
    )
    newest = WorkflowObservation(
        WorkflowExecutionIdentity("pr-tests", "701", 2),
        CIConclusion.SUCCESS,
        "PR Tests",
        workflow_path=".github/workflows/pr-tests.yml",
    )
    snapshot = CIObservationSnapshot(
        ObservationSubject("https://api.github.test", REPOSITORY, PR_NUMBER, H1),
        ObservationRequest("github-actions", "checks+workflows"),
        "cycle-newest-attempt",
        0,
        ObservationAvailability.KNOWN,
        (old, newest),
    )
    config = AutomationConfig()
    config.AUTO_MERGE = False
    pr_data = {"number": PR_NUMBER, "body": "Fixes #2503", "labels": [], "head": {"ref": "feature", "sha": H1}}
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)

    with (
        patch("auto_coder.util.github_action.get_ghapi_client", return_value=MagicMock()),
        patch("auto_coder.util.github_action.observe_ci", return_value=snapshot),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.util.github_action.GitHubClient.get_instance", return_value=client),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor.get_detailed_checks_from_history") as failure_repair,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})

    assert f"All GitHub Actions checks passed for PR #{PR_NUMBER}" in actions
    assert not any("still in progress" in action for action in actions)
    failure_repair.assert_not_called()


@pytest.mark.parametrize(
    ("enabled", "exhausted", "expected_calls", "expected_text"),
    [
        (True, False, 1, "controlled repair boundary"),
        (False, False, 0, "not mergeable"),
        (True, True, 0, "repair allowance exhausted"),
    ],
)
def test_direct_processing_routes_conflicts_only_to_authorized_effect_boundary(tmp_path, monkeypatch, enabled, exhausted, expected_calls, expected_text):
    """REQ-001/002: direct processing selects the existing conflict boundary."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    config = AutomationConfig()
    config.ENABLE_MERGEABILITY_REMEDIATION = enabled
    pr_data = {
        "number": PR_NUMBER,
        "body": "Closes #2501",
        "labels": [],
        "head": {"ref": "issue-2501", "sha": H1},
    }
    exhaustion = SimpleNamespace(is_exhausted=True, exhausted_blocker_ids=("conflict",)) if exhausted else None
    client = MagicMock()
    install_mock_pr_history(client, H1)

    remediation_actions = PRActionList(("controlled repair boundary",))
    with (
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": False, "merge_state_status": "dirty"}),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=exhaustion),
        patch("auto_coder.pr_processor.publish_exhaustion_comment_deduped"),
        patch("auto_coder.pr_processor._start_mergeability_remediation", return_value=remediation_actions) as repair,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})

    assert repair.call_count == expected_calls
    assert any(expected_text in action for action in actions)


@pytest.mark.parametrize(
    ("disposition", "expected_outcome", "retry_not_before"),
    [
        (RepairDisposition.FAILED, PRProcessingOutcome.FAILED, None),
        (RepairDisposition.DEFERRED, PRProcessingOutcome.DEFERRED, 4321.0),
    ],
)
def test_public_conflict_facade_preserves_typed_remediation_result(
    tmp_path,
    monkeypatch,
    disposition,
    expected_outcome,
    retry_not_before,
):
    """REQ-006: diagnostic wording cannot replace the typed conflict outcome."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    config = AutomationConfig()
    config.ENABLE_MERGEABILITY_REMEDIATION = True
    pr_data = {"number": PR_NUMBER, "body": "Closes #2501", "labels": [], "head": {"ref": "issue-2501", "sha": H1}}
    client = MagicMock()
    install_mock_pr_history(client, H1)
    result = PRRepairResult(disposition, ("wording intentionally unrelated",), reason="typed reason", retry_not_before=retry_not_before)
    remediation = PRActionList(("arbitrary diagnostic",))
    remediation.repair_result = result
    remediation.quota_deferred = disposition is RepairDisposition.DEFERRED
    remediation.retry_not_before = retry_not_before
    status = ProcessedPRResult(pr_data=pr_data, actions_taken=[], priority="fix", analysis=None)

    with (
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": False, "merge_state_status": "dirty"}),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("auto_coder.pr_processor._start_mergeability_remediation", return_value=remediation),
        patch("auto_coder.pr_processor._merge_pr") as merge,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {}, status)

    assert actions.repair_result is result
    assert status.outcome is expected_outcome
    assert status.retry_not_before == retry_not_before
    assert status.error == ("typed reason" if disposition is RepairDisposition.FAILED else None)
    merge.assert_not_called()


@pytest.mark.parametrize(
    "publication",
    ["not-needed", "succeeds", "fails-twice", "conflict-succeeds", "conflict-fails", "conflict-unresolved"],
)
def test_base_update_publication_result_reaches_remediation_consumer(
    tmp_path,
    monkeypatch,
    _use_real_commands,
    publication,
):
    """REQ-002: real base-update publication controls remediation completion."""
    repository = tmp_path / "repository"
    remote = tmp_path / "remote.git"
    repository.mkdir()
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repository, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "tests@example.com"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "Tests"], cwd=repository, check=True)
    (repository / "shared.txt").write_text("common\n", encoding="utf-8")
    subprocess.run(["git", "add", "shared.txt"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-m", "common"], cwd=repository, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=repository, check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repository, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-b", "feature"], cwd=repository, check=True, capture_output=True)
    if publication.startswith("conflict-"):
        (repository / "shared.txt").write_text("feature\n", encoding="utf-8")
        feature_path = "shared.txt"
    else:
        (repository / "feature.txt").write_text("feature\n", encoding="utf-8")
        feature_path = "feature.txt"
    subprocess.run(["git", "add", feature_path], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-m", "feature"], cwd=repository, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "feature"], cwd=repository, check=True, capture_output=True)
    feature_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, check=True, capture_output=True, text=True).stdout.strip()

    if publication == "not-needed":
        subprocess.run(["git", "checkout", "main"], cwd=repository, check=True, capture_output=True)
        base_path = "shared.txt" if publication.startswith("conflict-") else "base.txt"
        (repository / base_path).write_text("new base\n", encoding="utf-8")
        subprocess.run(["git", "add", base_path], cwd=repository, check=True)
        subprocess.run(["git", "commit", "-m", "base advance"], cwd=repository, check=True, capture_output=True)
        subprocess.run(["git", "push", "origin", "main"], cwd=repository, check=True, capture_output=True)
        subprocess.run(["git", "checkout", "feature"], cwd=repository, check=True, capture_output=True)
        subprocess.run(["git", "merge", "origin/main"], cwd=repository, check=True, capture_output=True)
    else:
        subprocess.run(["git", "checkout", "main"], cwd=repository, check=True, capture_output=True)
        base_path = "shared.txt" if publication.startswith("conflict-") else "base.txt"
        (repository / base_path).write_text("new base\n", encoding="utf-8")
        subprocess.run(["git", "add", base_path], cwd=repository, check=True)
        subprocess.run(["git", "commit", "-m", "base advance"], cwd=repository, check=True, capture_output=True)
        subprocess.run(["git", "push", "origin", "main"], cwd=repository, check=True, capture_output=True)
        subprocess.run(["git", "checkout", "feature"], cwd=repository, check=True, capture_output=True)

    monkeypatch.chdir(repository)
    api = MagicMock()
    api.pulls.get.return_value = {
        "number": PR_NUMBER,
        "body": "<!-- auto-coder:local-llm -->\nCloses #2501" if publication.startswith("conflict-") else "Closes #2501",
        "author": {"login": "auto-coder"},
        "head": {"ref": "feature", "sha": feature_head},
        "base": {"ref": "main"},
        "baseRefName": "main",
    }
    failed_push = CommandResult(False, "", "publication rejected", 1)
    successful_push = CommandResult(True, "", "", 0)
    push_result = successful_push if publication == "succeeds" else failed_push
    github_client = MagicMock(token="controlled-token")
    install_mock_pr_history(github_client, H1)
    github_client.get_pull_request.return_value = api.pulls.get.return_value
    github_client.get_pr_details.return_value = {
        **api.pulls.get.return_value,
        "head_branch": "feature",
    }

    def resolve_conflict(_prompt):
        if publication != "conflict-unresolved":
            (repository / "shared.txt").write_text("feature and base\n", encoding="utf-8")
        return "ACTION_SUMMARY: resolved"

    with (
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("auto_coder.pr_processor.GitHubClient.get_instance", return_value=github_client),
        patch("auto_coder.conflict_resolver.GitHubClient.get_instance", return_value=github_client),
        patch("auto_coder.pr_processor.get_ghapi_client", return_value=api),
        patch("auto_coder.pr_processor._checkout_pr_branch", return_value=True),
        patch("auto_coder.pr_processor.BranchManager", return_value=nullcontext()),
        patch("auto_coder.pr_processor.git_push", return_value=push_result) as publish,
        patch(
            "auto_coder.pr_processor._dispatch_cloud_conflict_repair",
            return_value=PRRepairResult(RepairDisposition.FAILED, (), reason="no cloud owner"),
        ),
        patch("auto_coder.conflict_resolver.create_high_score_backend_manager", return_value=None),
        patch("auto_coder.conflict_resolver.get_linked_issues_context", return_value=""),
        patch("auto_coder.conflict_resolver.run_llm_prompt", side_effect=resolve_conflict),
        patch(
            "auto_coder.conflict_resolver.git_push",
            return_value=successful_push if publication == "conflict-succeeds" else failed_push,
        ) as conflict_publish,
        patch("auto_coder.conflict_resolver._trigger_fallback_for_conflict_failure") as conflict_fallback,
        patch("auto_coder.pr_processor._merge_pr") as merge,
        patch("auto_coder.pr_processor.time.sleep"),
        patch("auto_coder.pr_processor._record_pr_stage") as record_stage,
    ):
        actions = _start_mergeability_remediation(PR_NUMBER, "dirty", REPOSITORY)
        failure_stages = list(record_stage.call_args_list)
        unrelated = _start_mergeability_remediation(PR_NUMBER + 1, "dirty", REPOSITORY) if publication == "fails-twice" else None

    merge.assert_not_called()
    if publication == "not-needed":
        publish.assert_not_called()
        assert actions.repair_result is not None
        assert actions.repair_result.synchronization_state is RepairFactState.UNKNOWN
        assert actions.repair_result.synchronized is False
        assert actions.repair_result.resulting_head == subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, check=True, capture_output=True, text=True).stdout.strip()
        remote_head = subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "refs/heads/feature"], check=True, capture_output=True, text=True).stdout.strip()
        assert remote_head != actions.repair_result.resulting_head
        assert remote_head == subprocess.run(["git", "rev-parse", "HEAD^1"], cwd=repository, check=True, capture_output=True, text=True).stdout.strip()
        assert any("is up to date with main branch" in action for action in actions)
        assert not any("Mergeability remediation completed" in action for action in actions)
        assert "ACTION_FLAG:SKIP_ANALYSIS" not in actions
    elif publication == "succeeds":
        publish.assert_called_once()
        assert any("Pushed updated branch" in action for action in actions)
        assert f"Mergeability remediation completed for PR #{PR_NUMBER}" in actions
        assert "ACTION_FLAG:SKIP_ANALYSIS" in actions
    elif publication == "fails-twice":
        assert publish.call_count == 2
        assert actions.repair_result is not None
        assert actions.repair_result.disposition is RepairDisposition.FAILED
        assert actions.repair_result.synchronized is False
        assert actions.repair_result.resulting_head == subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, check=True, capture_output=True, text=True).stdout.strip()
        assert any("after two push attempts" in action for action in actions)
        assert not any(call.args[3].value == "completed" for call in failure_stages)
        assert unrelated is not None
        assert unrelated.repair_result is not None
        assert unrelated.repair_result.disposition is RepairDisposition.NO_UPDATE_NEEDED
        assert any(f"PR #{PR_NUMBER + 1} is up to date" in action for action in unrelated)
    else:
        publish.assert_not_called()
        assert actions.repair_result is not None
        assert actions.repair_result.disposition is (RepairDisposition.APPLIED if publication == "conflict-succeeds" else RepairDisposition.FAILED)
        assert conflict_publish.call_count == int(publication != "conflict-unresolved")
        assert conflict_fallback.call_count == (0 if publication == "conflict-succeeds" else 2)
        if publication == "conflict-succeeds":
            assert actions.repair_result.synchronized is True
            assert actions.repair_result.resulting_head == subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, check=True, capture_output=True, text=True).stdout.strip()
            assert f"Mergeability remediation completed for PR #{PR_NUMBER}" in actions
            assert "ACTION_FLAG:SKIP_ANALYSIS" in actions
        else:
            assert not any("Mergeability remediation completed" in action for action in actions)
            assert "ACTION_FLAG:SKIP_ANALYSIS" not in actions


def _run_ci_consumer(snapshot, *, head=H1, remote_head=None, thread_state=None, body="Fixes #99", ledger=None):
    """Enter the merge route while controlling only provider/effect boundaries."""
    config = AutomationConfig()
    config.AUTO_MERGE = True
    config.ENABLE_ADVERSARIAL_VALIDATION = ledger is not None
    config.pr_adversarial_validation = ledger is not None
    config.pr_review_thread_gate = thread_state is not None
    remote_head = head if remote_head is None else remote_head
    pr_data = {"number": PR_NUMBER, "body": body, "labels": [], "head": {"ref": "feature", "sha": head}}
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)
    client.get_authenticated_controller_identity.return_value = ControllerIdentity("controller", account_id=101)
    client.get_authenticated_user_login.return_value = "controller"
    client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = []
    client.get_pr_review_threads_strict.return_value = list(thread_state.unresolved or thread_state.blocking_unresolved) if thread_state is not None else []
    client.get_pull_request.return_value = {"head": {"sha": remote_head}}
    cycles = iter(range(20))

    def observe(*_args, **_kwargs):
        return replace(snapshot, cycle_id=f"{snapshot.cycle_id}-{next(cycles)}")

    with (
        patch("auto_coder.util.github_action.get_ghapi_client", return_value=MagicMock()),
        patch("auto_coder.util.github_action.GitHubClient.get_instance", return_value=client),
        patch("auto_coder.util.github_action.observe_ci", side_effect=observe),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=thread_state is not None),
        patch("auto_coder.pr_processor._is_pr_adversarial_validation_enabled", return_value=ledger is not None),
        patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=thread_state or ClaimedReviewThreadGateState()),
        patch("auto_coder.durable_repair_allowance.RepairAllowanceLedger", return_value=ledger),
        patch("auto_coder.pr_processor._verify_pending_local_correction") as local_verification,
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("auto_coder.pr_processor.ci_observation_merge_authority", return_value=nullcontext(True)),
        patch("auto_coder.pr_processor._merge_pr", return_value=True) as merge,
        patch("auto_coder.pr_processor.get_detailed_checks_from_history") as failure_consumer,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})
    return actions, merge, failure_consumer, local_verification


def run_public_ci_consumer(snapshot, *, head, pr_number=PR_NUMBER, thread_state=None):
    """Re-enter the public PR processor for one independently observed head."""
    snapshot = replace(snapshot, subject=replace(snapshot.subject, pr_number=pr_number))
    config = AutomationConfig()
    config.AUTO_MERGE = True
    config.pr_review_thread_gate = thread_state is not None
    pr_data = {
        "number": pr_number,
        "body": "<!-- auto-coder:local-llm -->\nFixes #99",
        "labels": [],
        "state": "open",
        "user": {"login": "human"},
        "head": {"ref": "feature", "sha": head},
        "base": {"ref": "main"},
    }
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)
    client.get_authenticated_controller_identity.return_value = ControllerIdentity("controller", account_id=101)
    client.get_authenticated_user_login.return_value = "controller"
    client.get_pr_comments.return_value = []
    client.get_pr_comments_strict.return_value = []
    client.get_pr_review_threads_strict.return_value = list(thread_state.unresolved or thread_state.blocking_unresolved) if thread_state is not None else []
    client.get_pull_request.return_value = {"head": {"sha": head}}
    cycles = iter(range(20))

    def observe(*_args, **_kwargs):
        return replace(snapshot, cycle_id=f"{snapshot.cycle_id}-{next(cycles)}")

    conclusions = {fact.conclusion for fact in snapshot.facts}
    github_checks = GitHubActionsStatusResult(
        success=snapshot.availability is ObservationAvailability.KNOWN and conclusions == {CIConclusion.SUCCESS},
        in_progress=CIConclusion.PENDING in conclusions,
        observation=snapshot,
    )

    with (
        patch("auto_coder.util.github_action.get_ghapi_client", return_value=MagicMock()),
        patch("auto_coder.util.github_action.GitHubClient.get_instance", return_value=client),
        patch("auto_coder.util.github_action.observe_ci", side_effect=observe),
        patch("auto_coder.pr_processor._check_github_actions_status", return_value=github_checks),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=thread_state is not None),
        patch("auto_coder.pr_processor._is_pr_adversarial_validation_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=thread_state or ClaimedReviewThreadGateState()),
        patch("auto_coder.pr_processor._verify_pending_local_correction"),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("auto_coder.pr_processor.ci_observation_merge_authority", return_value=nullcontext(True)),
        patch("auto_coder.pr_processor._merge_pr", return_value=True) as merge,
        patch("auto_coder.pr_processor.get_detailed_checks_from_history") as failure_consumer,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        result = process_pull_request(client, config, REPOSITORY, pr_data)
    return result, merge, failure_consumer


@pytest.mark.parametrize(
    "snapshot",
    [
        _snapshot(ObservationAvailability.KNOWN, CIConclusion.PENDING),
        _snapshot(ObservationAvailability.KNOWN_EMPTY),
        _snapshot(ObservationAvailability.UNAVAILABLE),
        _snapshot(ObservationAvailability.PARTIAL),
    ],
    ids=["pending", "known-empty", "unavailable", "partial"],
)
def test_non_authorizing_ci_reaches_consumer_without_merge_or_failure_repair(snapshot):
    """REQ-002/003: incomplete evidence is deferral, never merge or repair."""
    _, merge, failure_consumer, _ = _run_ci_consumer(snapshot)
    merge.assert_not_called()
    failure_consumer.assert_not_called()


def test_known_empty_handler_preserves_ci_wait_without_dispatch(tmp_path, monkeypatch):
    """REQ-005: real empty CI decoding retains the handler's wait/recheck."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    config = AutomationConfig()
    pr_data = {
        "number": PR_NUMBER,
        "body": "Fixes #2503",
        "labels": [],
        "head": {"ref": "issue-2503", "sha": H1},
    }
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)
    api = MagicMock()
    api.headers = {}
    api.checks.list_for_ref.return_value = {"check_runs": []}
    api.actions.list_workflow_runs_for_repo.return_value = {"workflow_runs": []}

    with (
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.util.github_action.GitHubClient.get_instance", return_value=client),
        patch("auto_coder.util.github_action.get_ghapi_client", return_value=api),
        patch("auto_coder.pr_processor.get_ghapi_client", return_value=api),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor.get_dispatch_claim_store") as claim_store,
        patch("auto_coder.util.github_action.trigger_workflow_dispatch") as dispatch,
        patch("auto_coder.pr_processor._merge_pr") as merge,
        patch("auto_coder.pr_processor.get_detailed_checks_from_history") as failure_repair,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})

    assert any(f"No current CI observations are available for PR #{PR_NUMBER}" in action for action in actions)
    assert not any("checks are still in progress" in action for action in actions)
    claim_store.assert_not_called()
    dispatch.assert_not_called()
    merge.assert_not_called()
    failure_repair.assert_not_called()
    from auto_coder.entity_invalidation import DurableInvalidationQueue

    queue = DurableInvalidationQueue(tmp_path / "invalidations.sqlite3")
    assert queue.seconds_until_next_ci(REPOSITORY) is not None


def test_genuine_pending_handler_reports_executing_ci():
    """REQ-006: an actual pending workflow retains the executing diagnostic."""
    actions, merge, failure_consumer, _ = _run_ci_consumer(_snapshot(ObservationAvailability.KNOWN, CIConclusion.PENDING))

    assert any(f"GitHub Actions checks are still in progress for PR #{PR_NUMBER}" in action for action in actions)
    assert not any("No current CI observations" in action for action in actions)
    merge.assert_not_called()
    failure_consumer.assert_not_called()


def test_green_ci_reaches_merge_but_h1_to_h2_change_fails_closed():
    """REQ-002/004: current green reaches merge; a changed remote head does not."""
    green = _snapshot(ObservationAvailability.KNOWN, CIConclusion.SUCCESS)
    current_actions, current_merge, current_failure, _ = _run_ci_consumer(green)
    stale_actions, stale_merge, stale_failure, _ = _run_ci_consumer(green, remote_head=H2)

    current_merge.assert_called_once()
    assert isinstance(current_actions, PRReviewCoordinationResult)
    assert current_actions.scope.repository == REPOSITORY
    assert current_actions.scope.pr_number == PR_NUMBER
    assert current_actions.scope.head_sha == H1
    assert current_actions.disposition.value == "MERGE_COMPLETED"
    assert any("Successfully merged" in action for action in current_actions)
    stale_merge.assert_not_called()
    assert any("head SHA changed" in action for action in stale_actions)
    current_failure.assert_not_called()
    stale_failure.assert_not_called()


def test_green_ci_with_blocking_review_thread_never_becomes_ci_failure_repair():
    """REQ-003: a review-gate deferral retains its route under green CI."""
    state = ClaimedReviewThreadGateState(
        blocking_unresolved=(ReviewThread(id="blocking-thread"),),
        has_blocking_unresolved=True,
    )

    actions, merge, failure_consumer, _ = _run_ci_consumer(
        _snapshot(ObservationAvailability.KNOWN, CIConclusion.SUCCESS),
        thread_state=state,
    )

    merge.assert_not_called()
    failure_consumer.assert_not_called()
    assert any("unresolved review threads" in action for action in actions)


def test_settled_local_job_waits_for_independent_validation_at_green_ci(tmp_path):
    """REQ-003: local completion alone is never final merge authority."""
    ledger = RepairAllowanceLedger(tmp_path / "allowance.sqlite3")
    request = LocalReviewRepairRequest(
        repository=REPOSITORY,
        pr_number=PR_NUMBER,
        head_repository=REPOSITORY,
        head_ref="feature",
        head_sha=H1,
        feedback_identities=("blocking-thread",),
        prompt="repair the bounded finding",
    )
    authority, reason = admit_local_repair_allowance(request, ledger)
    assert reason == ""
    assert authority is not None
    authority.mark_invocation()
    authority.mark_completion(code_changed=True, evidence="published local correction")

    actions, merge, failure_consumer, local_verification = _run_ci_consumer(
        _snapshot(ObservationAvailability.KNOWN, CIConclusion.SUCCESS),
        body="<!-- auto-coder:local-llm -->\nFixes #99",
        ledger=ledger,
    )

    local_verification.assert_called_once()
    merge.assert_not_called()
    failure_consumer.assert_not_called()
    assert not any("Successfully merged" in action for action in actions)


@pytest.mark.parametrize("strong_state", ["accepted-finding", "pending-audit"])
def test_green_ci_retains_durable_strong_review_gate(tmp_path, monkeypatch, strong_state):
    """REQ-003: accepted findings and pending Strong work remain merge gates."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    cycle = PrReviewCycleRepository(REPOSITORY, tmp_path / "review-cycle.json")
    gate = TwoTierPrGate(REPOSITORY, cycle)
    contract = ContractSnapshot(("#2501",), "Issue #2501 REQ-003: Retain independent review gates.")
    policy = StrongPolicyIdentity("strong-review", "model=controlled", "v1")
    inputs = TwoTierGateInputs(gate, contract, policy, H1, "base-1")
    gate.ordinary_pass(
        PR_NUMBER,
        H1,
        "base-1",
        contract,
        opening_token="created:2026-11-01T00:00:00Z",
    )

    if strong_state == "accepted-finding":
        claim = cycle.claim_strong_audit(PR_NUMBER, RoundProvenance(H1, "base-1"), contract, policy)
        finding = Finding(
            finding_id="finding-contract",
            origin_round_id=claim.claim_id,
            requirement_ids=("#2501/REQ-003",),
            requirement_texts=("Retain independent review gates.",),
            counterexample="Merge while an accepted finding remains open.",
            expected_behavior="The accepted finding blocks merge.",
            actual_behavior="An extraction could bypass the finding store.",
            evidence="controlled production review state",
            affected_boundary="final merge admission",
            focused_regression_scenario="Process green CI with an open accepted finding.",
        )
        strong_round = cycle.record_strong_result(PR_NUMBER, claim.claim_id, VERDICT_FINDINGS, "strong/controlled", [finding])
        cycle.acknowledge_publication(PR_NUMBER, strong_round.round_id)

    config = AutomationConfig()
    config.AUTO_MERGE = True
    config.ENABLE_ADVERSARIAL_VALIDATION = True
    pr_data = {
        "number": PR_NUMBER,
        "body": "Fixes #2501",
        "labels": [],
        "head": {"ref": "feature", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)
    client.get_pr_review_threads_strict.return_value = []
    client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [{"body": format_adversarial_validation_comment(AdversarialValidationResult(result="PASS"), H1)}]
    client.get_pull_request.return_value = {"head": {"sha": H1}, "base": {"sha": "base-1"}}
    client.get_pull_request_metadata_strict.return_value = {
        **pr_data,
        "state": "open",
        "created_at": "2026-11-01T00:00:00Z",
    }
    client.get_issue_timeline_strict.return_value = []
    green = _snapshot(ObservationAvailability.KNOWN, CIConclusion.SUCCESS)

    with (
        patch("auto_coder.util.github_action.get_ghapi_client", return_value=MagicMock()),
        patch("auto_coder.util.github_action.observe_ci", return_value=green),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._is_pr_adversarial_validation_enabled", return_value=True),
        patch(
            "auto_coder.pr_processor._get_adversarial_validation_eligibility",
            return_value=SimpleNamespace(is_applicable=True, issue_numbers=(2501,), lookup_error=None),
        ),
        patch("auto_coder.pr_processor._two_tier_gate_inputs", return_value=inputs),
        patch(
            "auto_coder.pr_processor._resume_retained_closure",
            return_value=RetainedClosureResumption(reason="accepted finding remains open"),
        ),
        patch("auto_coder.pr_processor._execute_pending_strong_audit", return_value=(False, "strong audit remains pending")) as strong_audit,
        patch("auto_coder.pr_processor._consume_pending_two_tier_publication", return_value=(False, "no effect is ready")),
        patch("auto_coder.pr_processor._merge_pr") as merge,
        patch("auto_coder.pr_processor.get_detailed_checks_from_history") as failure_consumer,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})

    assert any("All GitHub Actions checks passed" in action for action in actions)
    merge.assert_not_called()
    failure_consumer.assert_not_called()
    if strong_state == "accepted-finding":
        assert any("Strong audit findings" in action for action in actions)
        strong_audit.assert_not_called()
        assert cycle.snapshot(PR_NUMBER).open_findings == (finding,)
    else:
        assert any("Two-tier review" in action for action in actions), actions
        strong_audit.assert_called_once()
        assert cycle.snapshot(PR_NUMBER).waiting_reason == "ordinary PASS recorded; strong audit required"


def test_head_change_crosses_observable_final_boundary_before_merge():
    """REQ-004: a head mutation ordered at the final checkpoint fences merge."""
    green = _snapshot(ObservationAvailability.KNOWN, CIConclusion.SUCCESS)
    reached_checkpoint = Event()
    release_checkpoint = Event()
    remote = {"head": H1}
    config = AutomationConfig()
    config.AUTO_MERGE = True
    config.ENABLE_ADVERSARIAL_VALIDATION = False
    config.pr_adversarial_validation = False
    config.pr_review_thread_gate = False
    pr_data = {"number": PR_NUMBER, "body": "Closes #2501", "labels": [], "head": {"ref": "issue-2501", "sha": H1}}
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)
    cycles = iter(range(20))

    def observe_remote(*_args):
        reached_checkpoint.set()
        assert release_checkpoint.wait(timeout=5)
        return {"head": {"sha": remote["head"]}}

    client.get_pull_request.side_effect = observe_remote
    outcome = []
    with (
        patch("auto_coder.util.github_action.get_ghapi_client", return_value=MagicMock()),
        patch("auto_coder.util.github_action.GitHubClient.get_instance", return_value=client),
        patch("auto_coder.util.github_action.observe_ci", side_effect=lambda *_args, **_kwargs: replace(green, cycle_id=f"{green.cycle_id}-{next(cycles)}")),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._is_pr_adversarial_validation_enabled", return_value=False),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("auto_coder.pr_processor.ci_observation_merge_authority", return_value=nullcontext(True)),
        patch("auto_coder.pr_processor._merge_pr", return_value=True) as merge,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        worker = Thread(target=lambda: outcome.extend(_handle_pr_merge(client, REPOSITORY, pr_data, config, {})))
        worker.start()
        assert reached_checkpoint.wait(timeout=5)
        remote["head"] = H2
        release_checkpoint.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    merge.assert_not_called()
    assert any("head SHA changed" in action for action in outcome)


@pytest.mark.parametrize("register_newer", [True, False], ids=["newer-attempt", "current-attempt"])
def test_final_attempt_admission_serializes_newer_and_current_work(tmp_path, register_newer):
    """REQ-004: the final serialized attempt gate fences only stale work."""
    repository = AdversarialValidationAttemptRepository(REPOSITORY, tmp_path / "attempts.json")
    reached_checkpoint = Event()
    release_checkpoint = Event()

    class CheckpointRepository:
        def __init__(self, delegate):
            self.delegate = delegate
            self.transition_count = 0

        def __getattr__(self, name):
            return getattr(self.delegate, name)

        @contextmanager
        def serialized_transition(self):
            self.transition_count += 1
            if self.transition_count == 2:
                reached_checkpoint.set()
                assert release_checkpoint.wait(timeout=5)
            with self.delegate.serialized_transition():
                yield

    checkpoint_repository = CheckpointRepository(repository)
    config = AutomationConfig()
    config.AUTO_MERGE = True
    config.ENABLE_ADVERSARIAL_VALIDATION = True
    pr_data = {"number": PR_NUMBER, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": H1}}
    client = MagicMock()
    install_mock_pr_history(client, H1)
    client.get_pr_review_threads_strict.return_value = []
    client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [{"body": format_adversarial_validation_comment(AdversarialValidationResult(result="PASS"), H1)}]
    client.get_pull_request.return_value = {"head": {"sha": H1}}
    result = AdversarialValidationResult(result="PASS", summary="current gates passed")

    outcome = []
    ci_reads = iter(range(20))

    def current_ci_status(*_args, **_kwargs):
        snapshot = _snapshot(ObservationAvailability.KNOWN, CIConclusion.SUCCESS)
        return SimpleNamespace(
            success=True,
            ids=[701],
            in_progress=False,
            error=None,
            observation=replace(snapshot, cycle_id=f"{snapshot.cycle_id}-{next(ci_reads)}"),
        )

    with (
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_adversarial_validation_enabled", return_value=True),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor.AdversarialValidationAttemptRepository", return_value=checkpoint_repository),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor._check_github_actions_status", side_effect=current_ci_status),
        patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False),
        patch("auto_coder.pr_processor.run_adversarial_validation", return_value=result),
        patch(
            "auto_coder.pr_processor.publish_adversarial_review",
            return_value=ReviewPublicationResult(True, "APPROVE", ""),
        ),
        patch("auto_coder.pr_processor.ci_observation_merge_authority", return_value=nullcontext(True)),
        patch("auto_coder.pr_processor.isolated_pr_head_worktree", return_value=_simulated_pr_review_worktree(tmp_path / "review-worktree", H1)),
        patch("auto_coder.pr_processor._merge_pr", return_value=True) as merge,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        worker = Thread(target=lambda: outcome.extend(_handle_pr_merge(client, REPOSITORY, pr_data, config, {}, force_adversarial_validation=True)))
        worker.start()
        assert reached_checkpoint.wait(timeout=5)
        if register_newer:
            newer = repository.start(PR_NUMBER, H1)
            repository.finish(newer.attempt_id, "PASS")
        release_checkpoint.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    if register_newer:
        merge.assert_not_called()
        assert any("newer adversarial-validation attempt is applicable" in action for action in outcome), outcome
    else:
        assert merge.call_count == 1, outcome
        assert any("Successfully merged" in action for action in outcome)


def test_terminal_ci_failure_retains_cloud_owner_without_local_repair(tmp_path, monkeypatch):
    """REQ-003: current terminal CI failure continues through its cloud route."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    failed = _snapshot(ObservationAvailability.KNOWN, CIConclusion.FAILURE)
    config = AutomationConfig()
    pr_data = {
        "number": PR_NUMBER,
        "body": "Fixes #2501\nhttps://chatgpt.com/codex/tasks/task_e_ci_owner",
        "labels": [],
        "user": {"login": "chatgpt-codex-connector[bot]"},
        "head": {"ref": "cloud/feature", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)

    requests = []

    def capture_dispatch(request, operation):
        requests.append(request)
        return operation(request)

    with (
        patch("auto_coder.util.github_action.get_ghapi_client", return_value=MagicMock()),
        patch(
            "auto_coder.pr_processor._check_github_actions_status",
            return_value=GitHubActionsStatusResult(success=False, ids=[701], observation=failed),
        ),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch(
            "auto_coder.pr_processor._resolve_cloud_task_origin",
            return_value=CloudTaskOriginResolution(CloudTaskOrigin("codex-cloud", "task_e_ci_owner", MagicMock())),
        ),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])),
        patch(
            "auto_coder.pr_processor._send_codex_cloud_error_feedback",
            return_value=CodexCloudFeedbackResult(delivered=True, actions=("controlled cloud CI continuation",)),
        ) as cloud_continuation,
        patch("auto_coder.pr_processor.dispatch_pr_repair", side_effect=capture_dispatch),
        patch("auto_coder.pr_processor._apply_github_actions_fix") as local_repair,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})

    cloud_continuation.assert_called_once()
    assert len(requests) == 1
    assert requests[0].origin is RepairOrigin.CODEX_CLOUD
    assert requests[0].owner_identity == "task_e_ci_owner"
    local_repair.assert_not_called()
    assert any("GitHub Actions checks failed" in action for action in actions)
    assert "controlled cloud CI continuation" in actions
    assert any("Codex Cloud will handle fixing" in action for action in actions)


@pytest.mark.parametrize(
    ("owner", "feedback", "expected_disposition", "expected_reason"),
    [
        (
            "codex",
            CodexCloudFeedbackResult(delivered=True, actions=("accepted continuation",)),
            RepairDisposition.ACCEPTED_OR_UNCERTAIN,
            "",
        ),
        (
            "codex",
            CodexCloudFeedbackResult(deferred=True, retryable=True, actions=("temporary provider wait",)),
            RepairDisposition.DEFERRED,
            "temporary provider wait",
        ),
    ],
)
def test_public_processing_preserves_cloud_ci_executor_result(
    tmp_path,
    monkeypatch,
    owner,
    feedback,
    expected_disposition,
    expected_reason,
):
    """REQ-002: cloud CI evidence crosses the handler into ProcessedPRResult."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    failed = _snapshot(ObservationAvailability.KNOWN, CIConclusion.FAILURE)
    config = AutomationConfig()
    pr_data = {
        "number": PR_NUMBER,
        "title": "Cloud repair result",
        "body": "Fixes #2501\nhttps://chatgpt.com/codex/tasks/task_result_owner",
        "labels": [],
        "user": {"login": "cloud-owner"},
        "head": {"ref": "cloud/feature", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    github = MagicMock(token="controlled-token")
    install_mock_pr_history(github, H1)

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "auto_coder.pr_processor._record_non_jules_pr_attribution",
                side_effect=lambda _repo, data, _client=None: data.__setitem__(
                    "_verified_non_jules_pr_origin",
                    "codex-cloud:task_result_owner",
                ),
            )
        )
        unsafe = stack.enter_context(patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr"))
        stack.enter_context(patch("auto_coder.pr_processor._close_empty_pr", return_value=SimpleNamespace(closed=False)))
        stack.enter_context(patch("auto_coder.pr_processor._close_stale_jules_pr", return_value=SimpleNamespace(closed=False)))
        stack.enter_context(patch("auto_coder.pr_processor._should_skip_waiting_for_jules", return_value=False))
        stack.enter_context(patch("auto_coder.pr_processor._link_jules_pr_to_issue", return_value=True))
        stack.enter_context(patch("auto_coder.pr_processor._link_codex_cloud_pr_to_issue", return_value=None))
        stack.enter_context(patch("auto_coder.pr_processor._check_github_actions_status", return_value=GitHubActionsStatusResult(success=False, ids=[701], observation=failed)))
        stack.enter_context(patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True))
        stack.enter_context(patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}))
        stack.enter_context(patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False))
        stack.enter_context(patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])))
        stack.enter_context(patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None))
        stack.enter_context(patch("auto_coder.pr_processor._is_codex_pr", return_value=owner == "codex"))
        stack.enter_context(patch("auto_coder.pr_processor._is_jules_pr", return_value=owner == "jules"))
        stack.enter_context(patch("auto_coder.pr_processor._is_dependabot_pr", return_value=False))
        if owner == "codex":
            stack.enter_context(
                patch(
                    "auto_coder.pr_processor._resolve_cloud_task_origin",
                    return_value=CloudTaskOriginResolution(CloudTaskOrigin("codex-cloud", "task_result_owner", MagicMock())),
                )
            )
            stack.enter_context(patch("auto_coder.pr_processor._send_codex_cloud_error_feedback", return_value=feedback))
        else:
            stack.enter_context(
                patch(
                    "auto_coder.pr_processor._send_jules_error_feedback",
                    return_value=PRRepairResult(
                        RepairDisposition.ACCEPTED_OR_UNCERTAIN,
                        ("accepted Jules continuation",),
                        reason="Jules producer does not expose delivery certainty",
                        attempt_started=True,
                    ),
                )
            )
        label = stack.enter_context(patch("auto_coder.pr_processor.LabelManager"))
        label.return_value.__enter__.return_value = True
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)

        result = process_pull_request(github, config, REPOSITORY, pr_data)

    assert result.repair_result is not None
    assert result.repair_result.disposition is expected_disposition
    assert result.repair_result.reason == expected_reason
    assert result.repair_result.actions


def test_controller_reentry_carries_cloud_repair_to_new_head_and_final_merge(tmp_path, monkeypatch):
    """REQ-004/005: discovery, worker handoff, durable ownership and H2 merge stay joined."""
    from auto_coder.cloud_run import CloudRun, CloudRunRepository

    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    pr_data = {
        "number": PR_NUMBER,
        "title": "Cloud implementation",
        "body": "Closes #2501\nhttps://chatgpt.com/codex/tasks/task_joined_lifecycle",
        "labels": [],
        "user": {"login": "chatgpt-codex-connector[bot]"},
        "head": {"repo": {"full_name": REPOSITORY}, "ref": "issue-2501", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
        "created_at": "2026-01-01T00:00:00Z",
        "mergeable": True,
    }
    CloudRunRepository(REPOSITORY).save(
        CloudRun(
            REPOSITORY,
            2501,
            0,
            "codex-cloud",
            task_id="task_joined_lifecycle",
            backend_name="codex-cloud",
            submission_outcome="accepted",
            launch_identity="joined-lifecycle-launch",
            publication_head_repository=REPOSITORY,
            publication_head_ref="issue-2501",
        )
    )
    github = MagicMock(token="controlled-token")
    install_mock_pr_history(github, H1)
    github.get_open_prs_json.side_effect = lambda _repo: [dict(pr_data, head=dict(pr_data["head"]))]
    github.get_open_issues_json.return_value = []
    github.get_issue.return_value = {"number": 2501}
    github.get_pr_review_threads_strict.return_value = []
    github.get_pr_comments.return_value = []
    github.get_pull_request.side_effect = lambda *_args: {"head": {"sha": pr_data["head"]["sha"]}}
    config = AutomationConfig()
    config.AUTO_MERGE = True
    config.pr_review_thread_gate = False
    slots_path = tmp_path / "slots.json"
    slots = ImplementationSlotRepository(REPOSITORY, 1, slots_path)
    owner = ImplementationOwner("issue", 2501)
    assert slots.reserve(owner, implementation_pr=PR_NUMBER)
    assert slots.record_provider_session(owner, "task_joined_lifecycle")
    engine = AutomationEngine(github, config=config)
    engine.implementation_slots = slots
    continuations = []
    ci_reads = iter(range(40))

    class ControlledCodexCloudClient:
        def continue_if_paused(self, task_id, **kwargs):
            continuations.append((task_id, pr_data["head"]["sha"], kwargs))
            # The provider effect is the visible checkpoint after which the
            # controlled GitHub boundary exposes the repaired head.
            pr_data["head"]["sha"] = H2
            return True

    cloud_client = ControlledCodexCloudClient()

    def ci_status(_repo, candidate, *_args, **_kwargs):
        head = candidate["head"]["sha"]
        conclusion = CIConclusion.FAILURE if head == H1 else CIConclusion.SUCCESS
        snapshot = replace(
            _snapshot(ObservationAvailability.KNOWN, conclusion, head_sha=head),
            cycle_id=f"joined-{head}-{next(ci_reads)}",
        )
        return GitHubActionsStatusResult(success=head == H2, ids=[701], observation=snapshot)

    with ExitStack() as stack:
        collection_label = stack.enter_context(patch("auto_coder.automation_engine.LabelManager"))
        worker_label = stack.enter_context(patch("auto_coder.label_manager.LabelManager"))
        stack.enter_context(patch("auto_coder.util.github_action.preload_github_actions_status"))
        stack.enter_context(patch("auto_coder.util.github_action._check_github_actions_status", side_effect=ci_status))
        stack.enter_context(patch("auto_coder.pr_processor._check_github_actions_status", side_effect=ci_status))
        stack.enter_context(patch("auto_coder.util.github_action.check_github_actions_and_exit_if_in_progress", return_value=True))
        stack.enter_context(patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True))
        unsafe = stack.enter_context(patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr"))
        stack.enter_context(patch("auto_coder.pr_processor._close_empty_pr", return_value=SimpleNamespace(closed=False, actions=[], issue_numbers=[])))
        stack.enter_context(patch("auto_coder.pr_processor._close_stale_jules_pr", return_value=SimpleNamespace(closed=False, actions=[], issue_numbers=[])))
        stack.enter_context(patch("auto_coder.pr_processor._should_skip_waiting_for_jules", return_value=False))
        stack.enter_context(patch("auto_coder.pr_processor._is_jules_pr", return_value=False))
        stack.enter_context(patch("auto_coder.pr_processor._is_dependabot_pr", return_value=False))
        stack.enter_context(patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}))
        stack.enter_context(patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])))
        stack.enter_context(patch("auto_coder.pr_processor._resolve_cloud_task_origin", return_value=CloudTaskOriginResolution(CloudTaskOrigin("codex-cloud", "task_joined_lifecycle", cloud_client))))
        stack.enter_context(
            patch(
                "auto_coder.pr_processor.current_ci_failure_authority",
                return_value=nullcontext(CIRepairAuthority(True, "current exact-head CI failure", H1, _snapshot(ObservationAvailability.KNOWN, CIConclusion.FAILURE))),
            )
        )
        stack.enter_context(patch("auto_coder.pr_processor._revalidate_cloud_origin", return_value=None))
        stack.enter_context(patch("auto_coder.pr_processor.new_work_allowed", return_value=True))
        stack.enter_context(patch("auto_coder.pr_processor._add_unique_pr_comment", return_value=True))
        stack.enter_context(patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False))
        stack.enter_context(patch("auto_coder.pr_processor._is_pr_adversarial_validation_enabled", return_value=True))
        stack.enter_context(
            patch(
                "auto_coder.pr_processor._get_adversarial_validation_eligibility",
                return_value=SimpleNamespace(lookup_error=None, is_applicable=True, issue_numbers=(2501,)),
            )
        )
        strong_review = stack.enter_context(patch("auto_coder.pr_processor.run_adversarial_validation", return_value=AdversarialValidationResult(result="PASS", summary="independent strong pass")))
        stack.enter_context(patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "APPROVE", "")))
        stack.enter_context(patch("auto_coder.pr_processor.ci_observation_merge_authority", return_value=nullcontext(True)))
        stack.enter_context(patch("auto_coder.pr_processor.isolated_pr_head_worktree", return_value=_simulated_pr_review_worktree(tmp_path / "review-worktree", H2)))
        merge = stack.enter_context(patch("auto_coder.pr_processor._merge_pr", return_value=True))
        stack.enter_context(patch.object(slots, "reconcile"))
        collection_label.return_value.__enter__.return_value = True
        worker_label.return_value.__enter__.return_value = True
        unsafe.side_effect = lambda _client, _repo, candidate, _config, **_kwargs: SimpleNamespace(closed=False, metadata_error=None, actions=[], authoritative_pr_data=candidate)
        first = next(candidate for candidate in engine._get_candidates(REPOSITORY) if candidate.type == "pr")
        first_result = engine._process_single_candidate_unified(REPOSITORY, first, config)
        reopened = ImplementationSlotRepository(REPOSITORY, 1, slots_path)
        assert reopened.active_owners() == (owner,)
        assert reopened.has_provider_sessions(owner)
        assert merge.call_count == 0

        assert continuations[0][0:2] == ("task_joined_lifecycle", H1)
        assert pr_data["head"]["sha"] == H2
        second = next(candidate for candidate in engine._get_candidates(REPOSITORY) if candidate.type == "pr")
        second_result = engine._process_single_candidate_unified(REPOSITORY, second, config)

    assert first_result.outcome is PRProcessingOutcome.DEFERRED
    assert second_result.outcome is PRProcessingOutcome.SUCCESS, second_result.actions
    assert len(continuations) == 1
    assert continuations[0][0:2] == ("task_joined_lifecycle", H1)
    strong_review.assert_called_once()
    assert merge.call_count == 1
    assert merge.call_args.kwargs["expected_head_sha"] == H2


def test_terminal_ci_head_change_defers_codex_dispatch_without_provider_effect(tmp_path, monkeypatch):
    """REQ-003: exact-head authority loss is a wait, not an execution failure."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    failed = _snapshot(ObservationAvailability.KNOWN, CIConclusion.FAILURE)
    config = AutomationConfig()
    pr_data = {
        "number": PR_NUMBER,
        "body": "Fixes #2501\nhttps://chatgpt.com/codex/tasks/task_e_ci_owner",
        "labels": [],
        "user": {"login": "chatgpt-codex-connector[bot]"},
        "head": {"ref": "cloud/feature", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    github = MagicMock(token="controlled-token")
    install_mock_pr_history(github, H1)
    provider = MagicMock()
    origin = CloudTaskOrigin("codex-cloud", "task_e_ci_owner", provider)
    dispatched = []

    def capture_dispatch(request, operation):
        result = operation(request)
        dispatched.append(result)
        return result

    status = ProcessedPRResult(pr_data=pr_data, actions_taken=[], priority="fix", analysis=None)
    denied = SimpleNamespace(allowed=False, reason="current PR head changed to H2", failure_identities=())
    with (
        patch("auto_coder.pr_processor._check_github_actions_status", return_value=GitHubActionsStatusResult(success=False, ids=[701], observation=failed)),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])),
        patch("auto_coder.pr_processor._resolve_cloud_task_origin", return_value=CloudTaskOriginResolution(origin)),
        patch("auto_coder.pr_processor.current_ci_failure_authority", return_value=nullcontext(denied)),
        patch("auto_coder.pr_processor.dispatch_pr_repair", side_effect=capture_dispatch),
        patch("auto_coder.pr_processor._merge_pr") as merge,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        _handle_pr_merge(github, REPOSITORY, pr_data, config, {}, status)

    assert len(dispatched) == 1
    assert dispatched[0].disposition is RepairDisposition.DEFERRED
    assert dispatched[0].attempt_started is None
    assert status.outcome is PRProcessingOutcome.DEFERRED
    provider.continue_if_paused.assert_not_called()
    merge.assert_not_called()


def test_terminal_ci_jules_owner_enters_typed_dispatch_once(tmp_path, monkeypatch):
    """REQ-001: public Jules CI repair preserves its existing session owner."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    failed = _snapshot(ObservationAvailability.KNOWN, CIConclusion.FAILURE)
    config = AutomationConfig()
    pr_data = {
        "number": PR_NUMBER,
        "body": "Jules session: session_jules_ci",
        "_jules_session_id": "session_jules_ci",
        "labels": [],
        "user": {"login": "google-labs-jules[bot]"},
        "head": {"ref": "jules/feature", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    github = MagicMock(token="controlled-token")
    install_mock_pr_history(github, H1)
    requests = []

    def capture_dispatch(request, operation):
        requests.append(request)
        return operation(request)

    with (
        patch("auto_coder.pr_processor._check_github_actions_status", return_value=GitHubActionsStatusResult(success=False, ids=[701], observation=failed)),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])),
        patch("auto_coder.pr_processor._is_codex_pr", return_value=False),
        patch("auto_coder.pr_processor._is_jules_pr", return_value=True),
        patch("auto_coder.pr_processor.cmd.run_command", return_value=CommandResult(True, "main\n", "", 0)),
        patch("auto_coder.pr_processor._close_stale_jules_pr", return_value=SimpleNamespace(closed=False, actions=[])),
        patch("auto_coder.pr_processor._send_jules_error_feedback", return_value=PRRepairResult(RepairDisposition.ACCEPTED_OR_UNCERTAIN, ("existing Jules helper sent feedback",), attempt_started=True)) as producer,
        patch("auto_coder.pr_processor.dispatch_pr_repair", side_effect=capture_dispatch),
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(github, REPOSITORY, pr_data, config, {})

    producer.assert_not_called()
    assert requests == []
    assert actions.repair_result is not None
    assert actions.repair_result.disposition is RepairDisposition.REFUSED
    assert actions.repair_attempt_started is False
    assert "Jules CI repair was not sent" in " ".join(actions)


def _retire_public_jules_session(repo_name: str, session_id: str) -> None:
    """Build a real persisted retired-owner refusal for the outbound sender."""
    from auto_coder.implementation_retirement import (
        ContinuingObligations,
        ImplementationPRObservation,
        ImplementationRetirementObservation,
        ProviderSessionObservation,
        PRTerminalState,
        SessionTerminalState,
    )

    owner = ImplementationOwner("issue", 777)
    slots = ImplementationSlotRepository(repo_name, 2)
    execution_id = slots.start_execution(owner, generation="jules-repair-regression")
    slots.record_implementation_pr(owner, PR_NUMBER)
    slots.record_provider_session(owner, session_id)
    slots.finish_execution(owner, execution_id)
    observation = ImplementationRetirementObservation(
        repository=repo_name,
        owner=owner,
        reservation_incarnation=slots.owner_incarnation(owner),
        activity_revision=slots.owner_activity_revision(owner),
        implementation_prs=(ImplementationPRObservation(PR_NUMBER, PRTerminalState.CLOSED, merged=True),),
        provider_sessions=(ProviderSessionObservation(session_id, "jules", SessionTerminalState.ENDED),),
        continuing_obligations=ContinuingObligations(),
    )
    assert slots.retire_owner(observation).status.value == "RELEASED"


@pytest.mark.parametrize("force", [False, True], ids=["ordinary", "explicit-force"])
@pytest.mark.parametrize(
    ("scenario", "expected_disposition", "expected_attempt", "expected_outcome"),
    [("retired", RepairDisposition.REFUSED, False, Outcome.SKIPPED)],
)
def test_public_jules_ci_repair_retains_actual_send_boundary(tmp_path, monkeypatch, force, scenario, expected_disposition, expected_attempt, expected_outcome):
    """Issue #2771: public PR routes preserve real no-send and attempted-send evidence."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr(TraceCollector, "_instance", None)
    session_id = "session_jules_ci_2771"
    if scenario == "retired":
        _retire_public_jules_session(REPOSITORY, session_id)

    failed = _snapshot(ObservationAvailability.KNOWN, CIConclusion.FAILURE)
    config = AutomationConfig()
    config.MAX_CONCURRENT_IMPLEMENTATIONS = 2
    pr_data = {
        "number": PR_NUMBER,
        "title": "Jules CI correction",
        "body": f"Jules session: {session_id}",
        "_jules_session_id": session_id,
        "labels": [],
        "user": {"login": "google-labs-jules[bot]"},
        "head": {"ref": "jules/feature", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    github = MagicMock(token="controlled-token")
    install_mock_pr_history(github, H1)
    github.get_pull_request_metadata_strict.return_value = {
        "number": PR_NUMBER,
        "state": "open",
        "merged_at": None,
        "head": {"sha": H2 if scenario.startswith("changed-head") else H1},
    }
    ready = [True]

    def load_logs(*_args):
        if scenario == "draining":
            ready[0] = False
        if scenario == "preparation-failed":
            raise ValueError("unavailable CI log input")
        return "failed CI evidence"

    with ExitStack() as stack:
        unsafe = stack.enter_context(patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr"))
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        stack.enter_context(patch("auto_coder.pr_processor.get_speculative_jules_lifecycle", return_value=None))
        stack.enter_context(patch("auto_coder.pr_processor._close_empty_pr", return_value=SimpleNamespace(closed=False)))
        stack.enter_context(patch("auto_coder.pr_processor._close_stale_jules_pr", return_value=SimpleNamespace(closed=False)))
        stack.enter_context(patch("auto_coder.pr_processor._should_skip_waiting_for_jules", return_value=False))
        stack.enter_context(patch("auto_coder.pr_processor._link_jules_pr_to_issue", return_value=True))
        stack.enter_context(patch("auto_coder.pr_processor._link_codex_cloud_pr_to_issue", return_value=None))
        stack.enter_context(patch("auto_coder.pr_processor._check_github_actions_status", return_value=GitHubActionsStatusResult(success=False, ids=[701], observation=failed)))
        stack.enter_context(patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True))
        stack.enter_context(patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False))
        stack.enter_context(patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}))
        stack.enter_context(patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])))
        stack.enter_context(patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None))
        stack.enter_context(patch("auto_coder.pr_processor._is_codex_pr", return_value=False))
        stack.enter_context(patch("auto_coder.pr_processor._is_jules_pr", return_value=True))
        stack.enter_context(patch("auto_coder.pr_processor._is_dependabot_pr", return_value=False))
        stack.enter_context(patch("auto_coder.pr_processor.cmd.run_command", return_value=CommandResult(True, "main\n", "", 0)))
        stack.enter_context(patch("auto_coder.pr_processor._get_github_actions_logs", side_effect=load_logs))
        stack.enter_context(patch("auto_coder.pr_processor.new_work_allowed", side_effect=lambda: ready[0]))
        if scenario == "changed-head-wording":
            from auto_coder import pr_processor

            sender = pr_processor._send_jules_error_feedback

            def misleading_actions(*args, **kwargs):
                return replace(sender(*args, **kwargs), actions=("Sent Jules repair successfully",))

            stack.enter_context(patch("auto_coder.pr_processor._send_jules_error_feedback", side_effect=misleading_actions))
        stack.enter_context(patch("auto_coder.ci_repair_authority.get_ghapi_client"))
        observe = stack.enter_context(patch("auto_coder.ci_repair_authority.observe_ci", return_value=failed))
        stack.enter_context(patch("auto_coder.ci_repair_authority.ci_observation_merge_authority", return_value=nullcontext(True)))
        manager = stack.enter_context(patch("auto_coder.pr_processor.CloudManager"))
        manager.return_value.get_issue_by_session.return_value = 777 if scenario == "retired" else None
        jules = stack.enter_context(patch("auto_coder.jules_client.JulesClient"))
        if scenario == "response-unknown":
            jules.return_value.send_message.side_effect = TimeoutError("provider response lost")
        if scenario == "notice-failed":
            github.add_comment_to_pr.side_effect = OSError("notice not accepted")
        label = stack.enter_context(patch("auto_coder.pr_processor.LabelManager"))
        label.return_value.__enter__.return_value = True

        with get_trace_collector().start_execution(REPOSITORY, "pr", PR_NUMBER, origin="public-pr"):
            result = process_pull_request(github, config, REPOSITORY, pr_data, force_adversarial_validation=force)

    assert result.repair_result is not None
    assert result.repair_result.disposition is expected_disposition
    assert result.repair_result.attempt_started is expected_attempt
    assert result.repair_result.receipt_state is RepairFactState.UNKNOWN
    assert result.repair_result.receipt == ""
    assert result.outcome is (PRProcessingOutcome.FAILED if scenario == "preparation-failed" else PRProcessingOutcome.DEFERRED)
    assert not any("Jules will handle fixing" in text for text in result.actions_taken)
    assert not any("Successfully merged" in text for text in result.actions_taken)
    if scenario.startswith("changed-head"):
        assert "head changed" in result.repair_result.reason
        observe.assert_not_called()
    if scenario == "changed-head-wording":
        assert result.repair_result.actions == ("Sent Jules repair successfully",)
    if scenario == "draining":
        assert "graceful shutdown" in result.repair_result.reason
    if scenario == "retired":
        assert result.repair_result.reason == "Jules CI repair is retired; historical sessions cannot authorize provider work"
    if scenario == "notice-failed":
        assert any("Failed to post comment" in action for action in result.repair_result.actions)
    if scenario == "response-unknown":
        assert "response is unavailable" in result.repair_result.reason
    if scenario == "preparation-failed":
        assert result.repair_result.reason == "Jules CI feedback preparation failed"
    assert jules.return_value.send_message.call_count == int(expected_attempt)
    assert github.add_comment_to_pr.call_count == int(scenario in {"sent", "notice-failed"})

    snapshot = get_trace_collector().get_snapshot(repository=REPOSITORY, item_type="pr", item_number=PR_NUMBER)
    events = [event for event in snapshot.events if event.stage_id == "pr.repair-delegation"]
    assert len(events) == 1
    assert events[0].outcome == expected_outcome.value
    assert events[0].facts["disposition"] == expected_disposition.value
    assert events[0].facts["reason"] == result.repair_result.reason
    assert events[0].facts["attempt_started"] is expected_attempt
    assert not any(event.stage_id == "pr.merge-delivery" for event in snapshot.events)


def test_terminal_ci_failure_enters_typed_synchronous_local_repair(tmp_path, monkeypatch):
    """REQ-001/006: the public handler preserves the local producer's typed result."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    failed = _snapshot(ObservationAvailability.KNOWN, CIConclusion.FAILURE)
    config = AutomationConfig()
    config.SKIP_MAIN_UPDATE_WHEN_CHECKS_FAIL = True
    pr_data = {
        "number": PR_NUMBER,
        "body": "<!-- auto-coder:local-llm -->\nFixes #2501",
        "labels": [],
        "user": {"login": "local-owner"},
        "head": {"ref": "local/feature", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)
    produced = PRActionList(("local candidate failed to synchronize",))
    produced.repair_attempt_started = True
    produced.resulting_head = H2
    produced.synchronized = False

    def initial_correction(*_args, on_invocation_started=None, **_kwargs):
        assert on_invocation_started is not None
        on_invocation_started()
        return ["local correction invoked"]

    status = ProcessedPRResult(pr_data=pr_data, actions_taken=[], priority="fix", analysis=None)
    with (
        patch("auto_coder.util.github_action.get_ghapi_client", return_value=MagicMock()),
        patch("auto_coder.util.github_action.observe_ci", return_value=failed),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])),
        patch("auto_coder.pr_processor.cmd.run_command", return_value=CommandResult(True, "main\n", "", 0)),
        patch("auto_coder.pr_processor.current_ci_failure_authority", return_value=nullcontext(SimpleNamespace(allowed=True, reason="", failure_identities=("PR Tests",)))),
        patch("auto_coder.pr_processor._checkout_pr_branch", return_value=True),
        patch("auto_coder.pr_processor.BranchManager", return_value=nullcontext()),
        patch("auto_coder.pr_processor._create_github_action_log_summary", return_value=("failed logs", ["tests/test_pr.py"])),
        patch("auto_coder.pr_processor._apply_github_actions_fix", side_effect=initial_correction) as local_repair,
        patch(
            "auto_coder.pr_processor._offer_selected_local_pr_repair",
            return_value=PRRepairResult(RepairDisposition.ACCEPTED_OR_UNCERTAIN, reason="durable local CI handoff"),
        ),
        patch(
            "auto_coder.pr_processor._submit_ci_repair_candidate",
            return_value=SimpleNamespace(actions=tuple(produced), resulting_head=H2, synchronized=False),
        ),
        patch("auto_coder.pr_processor._merge_pr") as merge,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {}, status)

    local_repair.assert_not_called()
    merge.assert_not_called()
    assert actions.repair_attempt_started is False
    assert status.outcome is PRProcessingOutcome.DEFERRED
    assert "durable local CI handoff" in actions


@pytest.mark.parametrize("invalidate_final_read", [True, False], ids=["invalidated", "fresh-exact-head"])
@pytest.mark.parametrize("already_checked_out", [False, True], ids=["checkout-required", "already-checked-out"])
def test_public_local_ci_repair_real_authority_fences_first_checkout_mutation(tmp_path, monkeypatch, invalidate_final_read, already_checked_out):
    """REQ-006: public repair uses the real final observation/fence before mutation."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    marker = worktree / "checkout-prepared"
    marker.write_text("clean", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=worktree, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "tests@example.com"], cwd=worktree, check=True)
    subprocess.run(["git", "config", "user.name", "Tests"], cwd=worktree, check=True)
    subprocess.run(["git", "add", marker.name], cwd=worktree, check=True)
    subprocess.run(["git", "commit", "-m", "clean checkout"], cwd=worktree, check=True, capture_output=True)
    monkeypatch.chdir(worktree)
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))

    failed = _snapshot(ObservationAvailability.KNOWN, CIConclusion.FAILURE)
    config = AutomationConfig()
    config.SKIP_MAIN_UPDATE_WHEN_CHECKS_FAIL = True
    pr_data = {
        "number": PR_NUMBER,
        "body": "<!-- auto-coder:local-llm -->\nFixes #2541",
        "labels": [],
        "user": {"login": "local-owner"},
        "head": {"ref": "local/feature", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)
    client.get_pull_request_metadata_strict.return_value = {
        "number": PR_NUMBER,
        "state": "open",
        "merged_at": None,
        "head": {"sha": H1},
    }
    effects = {"prepare": 0, "branch": 0, "backend": 0}

    def final_checks(_owner, _repo, *, ref, **_kwargs):
        if invalidate_final_read:
            fence_active_ci_observations("controlled newer CI delivery")
        return {
            "check_runs": [
                {
                    "id": 901,
                    "name": "PR Tests",
                    "status": "completed",
                    "conclusion": "failure",
                    "head_sha": ref,
                    "app": {"id": 1},
                }
            ]
        }

    api = SimpleNamespace(
        checks=SimpleNamespace(list_for_ref=final_checks),
        actions=SimpleNamespace(list_workflow_runs_for_repo=lambda *_args, **_kwargs: {"workflow_runs": []}),
    )

    def prepare_branch(*_args, **_kwargs):
        effects["prepare"] += 1
        marker.write_text("mutated", encoding="utf-8")
        return True

    @contextmanager
    def branch_context(_branch):
        effects["branch"] += 1
        yield

    def repair(*_args, on_invocation_started=None, **_kwargs):
        assert on_invocation_started is not None
        on_invocation_started()
        effects["backend"] += 1
        marker.write_text("corrected", encoding="utf-8")
        return ["controlled local correction"]

    with (
        patch(
            "auto_coder.pr_processor._check_github_actions_status",
            return_value=GitHubActionsStatusResult(success=False, ids=[701], observation=failed),
        ),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])),
        patch("auto_coder.pr_processor._is_codex_pr", return_value=False),
        patch("auto_coder.pr_processor._is_jules_pr", return_value=False),
        patch("auto_coder.pr_processor._is_dependabot_pr", return_value=False),
        patch("auto_coder.pr_processor._is_local_llm_pr", return_value=True),
        patch("auto_coder.pr_processor.cmd.run_command", return_value=CommandResult(True, ("local/feature" if already_checked_out else "main") + "\n", "", 0)),
        patch("auto_coder.ci_repair_authority.get_ghapi_client", return_value=api),
        patch("auto_coder.pr_processor._checkout_pr_branch", side_effect=prepare_branch),
        patch("auto_coder.pr_processor.BranchManager", side_effect=branch_context),
        patch("auto_coder.pr_processor._create_github_action_log_summary", return_value=("failed logs", ["tests/test_pr.py"])),
        patch("auto_coder.pr_processor._apply_github_actions_fix", side_effect=repair),
        patch(
            "auto_coder.pr_processor._offer_selected_local_pr_repair",
            return_value=PRRepairResult(RepairDisposition.ACCEPTED_OR_UNCERTAIN, reason="durable local CI handoff"),
        ),
        patch("auto_coder.pr_processor._submit_ci_repair_candidate", return_value=SimpleNamespace(actions=("candidate published",), resulting_head=H2, synchronized=True)),
        patch("auto_coder.pr_processor._merge_pr") as merge,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})

    merge.assert_not_called()
    client.get_pull_request_metadata_strict.assert_called_once_with(REPOSITORY, PR_NUMBER)
    if invalidate_final_read:
        assert effects == {"prepare": 0, "branch": 0, "backend": 0}
        assert marker.read_text(encoding="utf-8") == "clean"
        assert subprocess.run(["git", "status", "--porcelain"], cwd=worktree, check=True, capture_output=True, text=True).stdout == ""
        assert any("CI evidence is superseded" in action for action in actions)
    else:
        assert effects == {"prepare": 0, "branch": 0, "backend": 0}
        assert marker.read_text(encoding="utf-8") == "clean"
        assert "durable local CI handoff" in actions


@pytest.mark.parametrize("preexisting_dirty", [False, True], ids=["clean", "preexisting-dirty"])
def test_public_local_ci_repair_shutdown_refusal_never_publishes_existing_diff(tmp_path, monkeypatch, preexisting_dirty):
    """REQ-005: refused backend admission cannot create attempt or publication facts."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    tracked = worktree / "tracked.txt"
    tracked.write_text("clean", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "local-feature"], cwd=worktree, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "tests@example.com"], cwd=worktree, check=True)
    subprocess.run(["git", "config", "user.name", "Tests"], cwd=worktree, check=True)
    subprocess.run(["git", "add", tracked.name], cwd=worktree, check=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=worktree, check=True, capture_output=True)
    if preexisting_dirty:
        tracked.write_text("unrelated dirty change", encoding="utf-8")
    monkeypatch.chdir(worktree)

    failed = _snapshot(ObservationAvailability.KNOWN, CIConclusion.FAILURE)
    pr_data = {
        "number": PR_NUMBER,
        "body": "<!-- auto-coder:local-llm -->",
        "labels": [],
        "user": {"login": "local-owner"},
        "head": {"ref": "local-feature", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)
    client.get_pull_request_metadata_strict.return_value = {
        "state": "open",
        "merged_at": None,
        "head": {"sha": H1},
    }
    api = SimpleNamespace(
        checks=SimpleNamespace(list_for_ref=lambda _owner, _repo, *, ref, **_kwargs: {"check_runs": [{"id": 901, "name": "PR Tests", "status": "completed", "conclusion": "failure", "head_sha": ref, "app": {"id": 1}}]}),
        actions=SimpleNamespace(list_workflow_runs_for_repo=lambda *_args, **_kwargs: {"workflow_runs": []}),
    )
    config = AutomationConfig()
    config.SKIP_MAIN_UPDATE_WHEN_CHECKS_FAIL = True

    with (
        patch("auto_coder.pr_processor._check_github_actions_status", return_value=GitHubActionsStatusResult(success=False, ids=[701], observation=failed)),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True}),
        patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])),
        patch("auto_coder.pr_processor._is_codex_pr", return_value=False),
        patch("auto_coder.pr_processor._is_jules_pr", return_value=False),
        patch("auto_coder.pr_processor._is_dependabot_pr", return_value=False),
        patch("auto_coder.pr_processor._is_local_llm_pr", return_value=True),
        patch("auto_coder.pr_processor.cmd.run_command", return_value=CommandResult(True, "local-feature\n", "", 0)),
        patch("auto_coder.ci_repair_authority.get_ghapi_client", return_value=api),
        patch("auto_coder.pr_processor.BranchManager", return_value=nullcontext()),
        patch("auto_coder.pr_processor._create_github_action_log_summary", return_value=("lint failed", [])),
        patch("auto_coder.pr_processor.new_work_allowed", return_value=False),
        patch("auto_coder.pr_processor.run_llm_prompt") as backend,
        patch("auto_coder.pr_processor._submit_ci_repair_candidate") as submit,
        patch("auto_coder.pr_processor.git_commit_with_retry") as commit,
        patch("auto_coder.pr_processor.git_push") as push,
        patch("auto_coder.pr_processor._merge_pr") as merge,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})

    backend.assert_not_called()
    submit.assert_not_called()
    commit.assert_not_called()
    push.assert_not_called()
    merge.assert_not_called()
    assert actions.repair_attempt_started is False
    assert actions.resulting_head == ""
    assert actions.synchronized is None
    assert tracked.read_text(encoding="utf-8") == ("unrelated dirty change" if preexisting_dirty else "clean")


@pytest.mark.parametrize("push_succeeds", [True, False], ids=["applied", "synchronization-failed"])
def test_public_local_ci_repair_uses_real_h1_to_h2_git_result(tmp_path, monkeypatch, push_succeeds, _use_real_commands):
    """REQ-007: a real new commit is not merge authority and failed publication is not APPLIED."""
    from auto_coder import pr_processor

    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-b", "local-feature"], cwd=repository, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "tests@example.com"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "Tests"], cwd=repository, check=True)
    tracked = repository / "app.txt"
    tracked.write_text("H1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.txt"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-m", "H1"], cwd=repository, check=True, capture_output=True)
    h1 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, check=True, capture_output=True, text=True).stdout.strip()
    monkeypatch.chdir(repository)
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))

    failed = _snapshot(ObservationAvailability.KNOWN, CIConclusion.FAILURE, head_sha=h1)
    config = AutomationConfig()
    config.SKIP_MAIN_UPDATE_WHEN_CHECKS_FAIL = True
    pr_data = {
        "number": PR_NUMBER,
        "body": "<!-- auto-coder:local-llm -->\nFixes #2501",
        "labels": [],
        "user": {"login": "local-owner"},
        "head": {"ref": "local-feature", "sha": h1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)

    def real_git_repair(*_args, on_invocation_started=None, **_kwargs):
        assert on_invocation_started is not None
        on_invocation_started()
        tracked.write_text("H2\n", encoding="utf-8")
        return ["local correction invoked"]

    with (
        patch("auto_coder.util.github_action.get_ghapi_client", return_value=MagicMock()),
        patch(
            "auto_coder.pr_processor._check_github_actions_status",
            return_value=GitHubActionsStatusResult(success=False, ids=[701], observation=failed),
        ),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor.get_detailed_checks_from_history", return_value=SimpleNamespace(failed_checks=[{"name": "PR Tests"}])),
        patch("auto_coder.pr_processor.current_ci_failure_authority", return_value=nullcontext(SimpleNamespace(allowed=True, reason="", failure_identities=("PR Tests",)))),
        patch("auto_coder.pr_processor._is_automatic_test_fix_enabled", return_value=True),
        patch("auto_coder.pr_processor._is_codex_pr", return_value=False),
        patch("auto_coder.pr_processor._is_jules_pr", return_value=False),
        patch("auto_coder.pr_processor._is_local_llm_pr", return_value=True),
        patch("auto_coder.pr_processor._checkout_pr_branch", return_value=True),
        patch("auto_coder.pr_processor.BranchManager", return_value=nullcontext()),
        patch("auto_coder.pr_processor._create_github_action_log_summary", return_value=("failed logs", ["tests/test_pr.py"])),
        patch("auto_coder.pr_processor._apply_github_actions_fix", side_effect=real_git_repair),
        patch(
            "auto_coder.pr_processor._offer_selected_local_pr_repair",
            return_value=PRRepairResult(RepairDisposition.ACCEPTED_OR_UNCERTAIN, reason="durable local CI handoff"),
        ),
        patch("auto_coder.pr_processor.GitHubClient.get_instance", return_value=client),
        patch("auto_coder.util.github_action.is_item_closed_on_github", return_value=False),
        patch("auto_coder.pr_processor.git_push", return_value=CommandResult(push_succeeds, "", "push rejected" if not push_succeeds else "", 0 if push_succeeds else 1)),
        patch("auto_coder.pr_processor._merge_pr") as merge,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})

    h2 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, check=True, capture_output=True, text=True).stdout.strip()
    assert actions
    assert h2 == h1
    assert "durable local CI handoff" in actions
    merge.assert_not_called()


def test_durable_cloud_conflict_receipt_governs_replay_without_local_substitute(tmp_path):
    """REQ-003: real remediation retains cloud ownership across replay."""

    class ControlledCloudClient:
        def __init__(self):
            self.messages = []
            self.backend_name = "claude-routine"

        def send_followup(self, task_id, message):
            self.messages.append((task_id, message))
            return True

    cloud = ControlledCloudClient()
    state_path = tmp_path / "conflict-repairs.json"
    pr_data = {
        "number": PR_NUMBER,
        "body": "Closes #2501",
        "head": {"ref": "cloud/issue-2501", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    github = MagicMock()
    install_mock_pr_history(github, H1)
    github.get_pr_comments.return_value = []
    github.token = "controlled-token"
    api = MagicMock()
    api.pulls.get.return_value = pr_data
    github.api_for.return_value = api
    config = AutomationConfig()
    config.ENABLE_MERGEABILITY_REMEDIATION = True

    def git_effect(command, **_kwargs):
        if command[:2] == ["git", "rev-list"]:
            return CommandResult(True, "1\n", "", 0)
        if command[:2] == ["git", "merge"] and "--abort" not in command:
            return CommandResult(False, "", "controlled conflict", 1)
        return CommandResult(True, "", "", 0)

    requests = []
    results = []

    def capture_dispatch(request, operation):
        requests.append(request)
        result = operation(request)
        results.append(result)
        return result

    with (
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": False, "merge_state_status": "dirty"}),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("auto_coder.pr_processor.GitHubClient.get_instance", return_value=github),
        patch("auto_coder.pr_processor._checkout_pr_branch", return_value=True),
        patch("auto_coder.pr_processor.BranchManager"),
        patch("auto_coder.pr_processor.cmd.run_command", side_effect=git_effect),
        patch("auto_coder.pr_processor._resolve_cloud_conflict_origin", return_value=(cloud, "task-existing")),
        patch("auto_coder.pr_processor.dispatch_pr_repair", side_effect=capture_dispatch),
        patch("auto_coder.pr_processor._cloud_conflict_state_path", return_value=state_path),
        patch("auto_coder.conflict_resolver._perform_base_branch_merge_and_conflict_resolution") as local_repair,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        first = _handle_pr_merge(github, REPOSITORY, pr_data, config, {})
        replay = _handle_pr_merge(github, REPOSITORY, pr_data, config, {})

    assert any("accepted merge-conflict-repair" in action for action in first)
    assert any("accepted merge-conflict-repair" in action for action in replay)
    assert len(cloud.messages) == 1
    assert [request.origin for request in requests] == [RepairOrigin.CLAUDE_ROUTINE, RepairOrigin.CLAUDE_ROUTINE]
    assert [request.owner_identity for request in requests] == ["task-existing", "task-existing"]
    assert [result.disposition for result in results] == [RepairDisposition.ACCEPTED_OR_UNCERTAIN] * 2
    assert [result.attempt_started for result in results] == [True, False]
    assert [result.receipt_state for result in results] == [RepairFactState.UNKNOWN, RepairFactState.UNKNOWN]
    local_repair.assert_not_called()
    assert state_path.exists()


@pytest.mark.parametrize("prior_delivery", ["unsent", "indeterminate", "untyped", "pending_missing"])
def test_durable_review_repair_receipt_replays_through_pr_entry_without_local_effect(tmp_path, monkeypatch, prior_delivery):
    """REQ-003: a fresh handoff replays once; uncertain evidence never authorizes it."""
    import json

    from auto_coder.codex_wham_client import FollowUpDeliveryOutcome
    from auto_coder.pr_processor import _record_review_feedback_state, _review_feedback_identity

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    state_path = tmp_path / "review-repairs.json"
    green = _snapshot(ObservationAvailability.KNOWN, CIConclusion.SUCCESS)
    thread = ReviewThread(
        id="PRRT_repair",
        is_resolved=False,
        comments=[ReviewThreadComment(database_id=201, body="Repair this finding", author_login="reviewer")],
    )
    state = ClaimedReviewThreadGateState(
        unresolved=(thread,),
        blocking_unresolved=(thread,),
        has_blocking_unresolved=True,
    )
    config = AutomationConfig()
    config.AUTO_MERGE = True
    config.ENABLE_ADVERSARIAL_VALIDATION = False
    pr_data = {
        "number": PR_NUMBER,
        "body": "Fixes #99\nhttps://chatgpt.com/codex/tasks/task-contract",
        "labels": [],
        "head": {"ref": "cloud/feature", "sha": H1},
        "base": {"ref": "main", "sha": "base-1"},
    }
    client = MagicMock(token="controlled-token")
    install_mock_pr_history(client, H1)
    client.get_authenticated_controller_identity.return_value = ControllerIdentity("controller", account_id=101)
    client.get_authenticated_user_login.return_value = "controller"
    client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = []
    client.get_pull_request_repair_metadata_strict.return_value = PullRequestRepairMetadata(head_ref="cloud/feature", head_sha=H1, base_ref="main")
    provider = MagicMock()
    provider.send_followup.return_value = True
    # This controlled provider port must supply a real typed receipt. An
    # invented MagicMock method is unclassified evidence, not proof of unsent.
    provider.get_followup_delivery.return_value = {
        "unsent": FollowUpDeliveryOutcome.NOT_DELIVERED,
        "indeterminate": FollowUpDeliveryOutcome.INDETERMINATE,
        "untyped": MagicMock(name="unclassified-receipt"),
        "pending_missing": FollowUpDeliveryOutcome.NOT_DELIVERED,
    }[prior_delivery]
    identity = _review_feedback_identity(f"{REPOSITORY}#{PR_NUMBER}:codex-cloud:task-contract:", thread, 0)
    if prior_delivery == "pending_missing":
        # Explicit older durable claim plus a missing native lookup: absence
        # cannot erase the original uncertainty or mint a fresh handoff.
        _record_review_feedback_state(state_path, set(), {identity})

    with (
        patch("auto_coder.util.github_action.get_ghapi_client", return_value=MagicMock()),
        patch("auto_coder.util.github_action.observe_ci", return_value=green),
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr") as unsafe,
        patch("auto_coder.pr_processor.retry_pending_stale_review_thread_rollbacks", return_value=()),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=True),
        patch("auto_coder.pr_processor._is_pr_adversarial_validation_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=state),
        patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=state_path),
        patch("auto_coder.pr_processor.CloudManager.get_binding", return_value=CloudTaskBinding(provider="codex-cloud", task_id="task-contract")),
        patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=provider),
        patch("auto_coder.pr_processor._revalidate_local_review_repair_route") as local_effect,
        patch("auto_coder.pr_processor._merge_pr") as merge,
        patch("auto_coder.pr_processor.get_detailed_checks_from_history") as failure_consumer,
    ):
        unsafe.return_value = SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=pr_data, closed=False)
        first = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})
        replay = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})

    assert any("All GitHub Actions checks passed" in action for action in first)
    assert any("All GitHub Actions checks passed" in action for action in replay)
    assert state_path.exists()
    receipt = json.loads(state_path.read_text())
    if prior_delivery == "unsent":
        provider.send_followup.assert_called_once()
        assert identity in receipt["delivered_feedback"]
        assert identity not in receipt["pending_feedback"]
        assert any("Requested Codex Cloud task" in action and "unresolved review threads" in action for action in first)
    else:
        provider.send_followup.assert_not_called()
        assert identity in receipt["pending_feedback"]
        assert identity not in receipt["delivered_feedback"]
        assert all(any("unconfirmed durable receipt" in action for action in actions) for actions in (first, replay))
    local_effect.assert_not_called()
    merge.assert_not_called()
    failure_consumer.assert_not_called()
