"""Integration tests for adversarial validation in the PR processor flow."""

import hashlib
import json
import time
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread, get_ident
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, Mock, patch

import pytest

from auto_coder.adversarial_validator import (
    ADVERSARIAL_VALIDATION_CACHE_VERSION,
    ADVERSARIAL_VALIDATION_COMMENT_LIMIT,
    AdversarialValidationFinding,
    AdversarialValidationResult,
    RequirementCoverageEntry,
    adversarial_validation_codex_feedback_marker,
    format_adversarial_finding_comment,
    format_adversarial_validation_comment,
)
from auto_coder.automation_config import AutomationConfig, ProcessedPRResult, PRProcessingOutcome
from auto_coder.cloud_manager import CloudManager, CloudTaskBinding
from auto_coder.cloud_task_client_base import CloudTask, CloudTaskState
from auto_coder.codex_cloud_client import CodexCloudClient
from auto_coder.codex_wham_client import CodexWhamClient, FollowUpDeliveryOutcome, FollowUpDeliveryResult, WhamTurn
from auto_coder.github_app_reviewer import ReviewPublicationResult
from auto_coder.github_ci_observer import accept_and_fence_ci_delivery, fence_active_ci_observations, observe_ci
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.pr_processor import (
    AdversarialValidationEligibility,
    ClaimedReviewThreadGateState,
    CloudReviewRepairResult,
    CodexReviewState,
    PRActionList,
    _adversarial_validation_snapshot_identity,
    _delegate_cloud_review_thread_repair,
    _enforce_unresolved_provenance_gate,
    _find_authoritative_adversarial_review,
    _get_adversarial_validation_eligibility,
    _get_claimed_review_thread_state,
    _get_codex_review_state,
    _get_published_adversarial_validation_status,
    _handle_pr_merge,
    _observe_codex_cloud_remediation_activity,
    _record_review_validation_snapshot,
    _review_feedback_identity,
    _send_adversarial_validation_feedback_to_cloud_task,
    _take_pr_actions,
    _two_tier_gate_inputs,
)
from auto_coder.util.gh_cache import GitHubClient, ReviewThread, ReviewThreadComment
from auto_coder.util.github_action import GitHubActionsStatusResult
from auto_coder.utils import CommandResult
from tests.ci_observation_fakes import authoritative_ci_status
from tests.codex_review_fakes import completed_request
from tests.fixtures.review_specification import ReviewSpecifications
from tests.pr_automation_fakes import install_mock_pr_history, install_pr_history
from tests.test_accepted_finding_bridge import _simulated_review_source
from tests.test_review_thread_closure_receipt import BASE, HEAD, PR_NUMBER, REPOSITORY, THREAD_ID
from tests.test_review_thread_closure_receipt import receipt_scenario as receipt_scenario
from tests.test_review_thread_validation import _closure_client


@pytest.fixture
def review_specifications(tmp_path, monkeypatch):
    return ReviewSpecifications(monkeypatch, tmp_path)


@pytest.fixture
def codex_review_specification(review_specifications):
    review_specifications.adopt("owner/repo", 90, 99, "## Requirements\nREQ-001: Preserve the reviewed behavior.\n")


@pytest.fixture
def merge_specification(review_specifications):
    review_specifications.adopt("owner/repo", 100, 99, "## Requirements\nREQ-001: Preserve the reviewed behavior.\n")


@pytest.fixture
def claimed_thread_specification(review_specifications):
    review_specifications.adopt("owner/repo", 123, 99, "## Requirements\nREQ-001: Preserve the reviewed behavior.\n")


@pytest.fixture
def thread_closure_specification(review_specifications):
    review_specifications.adopt("owner/repo", 5746, 42, "## Requirements\nREQ-001: Reset the retry counter before each retry.\n")


def controller_github_mock() -> MagicMock:
    """Expose the legacy controller identity for production authority checks."""
    client = MagicMock()
    client.get_authenticated_user_login.return_value = "controller"
    install_mock_pr_history(client, "original1")
    return client


def controller_github_client() -> GitHubClient:
    """Keep real native readers while supplying the controlled credential identity."""
    client = GitHubClient("test-token")
    client.get_authenticated_user_login = MagicMock(return_value="controller")
    client.get_authenticated_controller_identity = lambda *_: ControllerIdentity(client.get_authenticated_user_login(), account_id=2 if client.get_authenticated_user_login() == "implementer" else 20)
    install_mock_pr_history(client, "original1")
    return client


@pytest.fixture(autouse=True)
def declared_mock_review_source(tmp_path, monkeypatch):
    """Supply source evidence only for these explicitly mocked worktree contexts.

    The lifecycle cases use synthetic GitHub SHAs and stub the reviewer itself.
    Reuse the shared empty-source model without changing their review, closure,
    publication, or merge assertions. Real worktrees retain the real admission.
    """
    from auto_coder import pr_processor

    capture = pr_processor.capture_review_workspace
    owner_thread = get_ident()
    source = tmp_path / "simulated-review-source"
    with ExitStack() as source_contexts:

        def capture_declared(cwd, expected_head):
            worktree = pr_processor.isolated_pr_head_worktree
            if get_ident() != owner_thread or not isinstance(worktree, Mock) or isinstance(cwd, (str, Path)) and (Path(cwd) / ".git").exists():
                return capture(cwd, expected_head)
            assert worktree.call_args is not None, "the declared worktree must be entered before source capture"
            assert worktree.call_args.args[2] == expected_head, "source capture must use the head requested from the declared worktree"
            source.mkdir(exist_ok=True)
            source_contexts.enter_context(_simulated_review_source(source, expected_head))
            simulated_capture = pr_processor.capture_review_workspace
            # Keep this adapter outermost for repeated contexts yielding None or mocks.
            monkeypatch.setattr(pr_processor, "capture_review_workspace", capture_declared)
            return simulated_capture(str(source), expected_head)

        monkeypatch.setattr(pr_processor, "capture_review_workspace", capture_declared)
        yield


def codex_review_summary(status: str, reviewed_sha: str = "original1") -> dict[str, object]:
    return {
        "body": ("<!-- codex-pull-request-review-summary -->\n\n" "| Review | Status | Commit | Review trigger |\n" "| --- | --- | --- | --- |\n" f"| 📝 **Code Review** | {status} | `{reviewed_sha}` | PR opened |"),
        "user": {"login": "chatgpt-codex-connector[bot]"},
    }


def test_take_pr_actions_preserves_structured_adversarial_failure() -> None:
    merge_actions = PRActionList(
        ["Adversarial review publication blocked PR #100"],
        adversarial_validation_error="Malformed validator review anchor",
    )

    with patch("auto_coder.pr_processor._handle_pr_merge", return_value=merge_actions):
        actions = _take_pr_actions(MagicMock(), "owner/repo", {"number": 100}, AutomationConfig())

    assert actions.adversarial_validation_error == "Malformed validator review anchor"
    assert actions == ["Adversarial review publication blocked PR #100"]


@pytest.mark.parametrize("scenario", ["missing-muse", "missing-muse-stale-input", "pass-stale-input", "pass-stale-revision"])
def test_managed_review_startup_diagnostic_preserves_input_fence(scenario, monkeypatch):
    from auto_coder import adversarial_validator, muse_client, pr_processor
    from auto_coder.execution_trace import Outcome
    from auto_coder.issue_context import IssueOracleResolution, VerifiedIssueOracle
    from auto_coder.llm_backend_config import LLMBackendConfiguration
    from auto_coder.managed_implementation_contract import ManagedImplementationContract, ManagedImplementationContracts
    from auto_coder.quota_selector import BackendQuotaEvaluation
    from auto_coder.specification_artifact import SpecificationArtifactReference, SpecificationArtifactSuccess, parse_specification_artifact
    from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair
    from auto_coder.specification_work_state import AdoptedRevision

    repo, planning, number, issue = "owner/repo", "owner/planning", 100, 99
    head, base, revision = "a" * 40, "b" * 40, "c" * 40
    pr = {
        "number": number,
        "state": "open",
        "title": "Preserve reviewed behavior",
        "body": "Fixes #99",
        "labels": [],
        "head": {"ref": "feature", "sha": head, "repo": {"full_name": repo}},
        "base": {"ref": "main", "sha": base},
        "user": {"login": "implementer"},
    }
    reference = SpecificationArtifactReference(repo, planning, issue, revision, "changes/99.md")
    artifact = parse_specification_artifact(reference, b"## Requirements\nREQ-001: Preserve the reviewed behavior.\n")
    assert isinstance(artifact, SpecificationArtifactSuccess)
    pair = ResolvedSpecificationPair(ResolvedRepositoryIdentity(repo, 31, "main"), ResolvedRepositoryIdentity(planning, 41, "main"), planning)
    adoption = AdoptedRevision(revision, repo, issue, pair, planning, 71, revision, revision, reference.path)
    managed = ManagedImplementationContract(adoption, artifact)
    oracle = VerifiedIssueOracle(issue, "Adopted change specification", artifact.text, retrieval_mode="adopted_specification")
    resolution = IssueOracleResolution(candidates=(issue,), issues=(oracle,), managed_contract=managed)
    for module in (adversarial_validator, pr_processor):
        monkeypatch.setattr(module, "resolve_issue_oracles", Mock(return_value=resolution))
    monkeypatch.setattr(ManagedImplementationContracts, "resolve_pr", Mock(return_value=managed))

    github = controller_github_mock()
    github.get_pull_request_metadata_strict.return_value = pr
    github.get_pull_request.return_value = pr
    github.get_pull_request_head_sha_strict.return_value = head
    github.get_pr_comments_strict.return_value = []
    github.get_pr_reviews_strict.return_value = []
    github.get_pr_review_threads_strict.return_value = []
    github.get_pr_diff.return_value = "diff --git a/a.py b/a.py\n-old\n+new\n"
    github.get_pr_changed_file_count.return_value = 1
    config = AutomationConfig()
    config.AUTO_MERGE = True
    config.ENABLE_ADVERSARIAL_VALIDATION = True
    processing = ProcessedPRResult(pr, outcome=PRProcessingOutcome.SUCCESS)

    llm_config = LLMBackendConfiguration.load_from_dict({"backend_pr_adversarial_validation": {"order": ["muse-reviewer"]}, "backends": {"muse-reviewer": {"backend_type": "muse", "model": "muse-spark-1.3"}}})
    monkeypatch.setattr("auto_coder.cli_helpers.get_llm_config", lambda: llm_config)
    monkeypatch.setattr(muse_client, "get_llm_config", lambda: llm_config)
    monkeypatch.setenv("AUTOCODER_MUSE_CLI", "muse")
    monkeypatch.setattr("auto_coder.quota_selector.evaluate_backend_quota", lambda **kwargs: BackendQuotaEvaluation(kwargs["backend_name"]))
    monkeypatch.setattr("auto_coder.quota_selector.rank_high_score_backends_by_quota", lambda names, _config: names)

    def change_inputs():
        if scenario == "pass-stale-revision":
            github.get_pull_request_metadata_strict.return_value = {**pr, "base": {**pr["base"], "sha": "d" * 40}}
        else:
            github.get_pull_request_metadata_strict.return_value = {**pr, "title": "Changed while review was in progress"}

    def missing_cli(*_args, **_kwargs):
        if scenario == "missing-muse-stale-input":
            change_inputs()
        raise FileNotFoundError("synthetic private launch details")

    def stale_pass(repository, data, automation_config, **kwargs):
        context = adversarial_validator.build_adversarial_validation_context(repository, data, automation_config, kwargs["github_client"])
        change_inputs()
        return AdversarialValidationResult(
            result="PASS",
            summary="The adopted requirement passed",
            requirement_coverage=[RequirementCoverageEntry("#99/REQ-001", "VERIFIED", "Reviewed behavior")],
            review_input_context_identity=adversarial_validator.validation_input_identity(context),
        )

    version_probe = Mock(side_effect=missing_cli)
    monkeypatch.setattr(muse_client, "subprocess", SimpleNamespace(run=version_probe, TimeoutExpired=muse_client.subprocess.TimeoutExpired))
    if scenario.startswith("pass-"):
        monkeypatch.setattr(pr_processor, "run_adversarial_validation", stale_pass)
    # The admitted review checkout is simulated by this module's source fixture.
    monkeypatch.setattr(adversarial_validator, "CommandExecutor", SimpleNamespace(run_command=lambda *_args, **_kwargs: CommandResult(success=True, stdout=head, stderr="", returncode=0)))

    verifier = Mock()
    verifier.ordinary_verdict.return_value = None
    with (
        patch("auto_coder.specification_product_verification.product_verifier", return_value=verifier),
        patch.object(pr_processor, "check_github_actions_and_exit_if_in_progress", return_value=True),
        patch.object(pr_processor, "_get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch.object(pr_processor, "_check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
        patch.object(pr_processor, "_get_claimed_review_thread_state", return_value=ClaimedReviewThreadGateState()),
        patch.object(pr_processor, "isolated_pr_head_worktree", return_value=nullcontext()),
        patch.object(pr_processor, "_publish_effective_review") as publish,
        patch.object(pr_processor, "_merge_pr") as merge,
        patch.object(pr_processor, "_dispatch_effective_correction") as repair,
        patch.object(pr_processor, "_record_pr_stage", wraps=pr_processor._record_pr_stage) as record_stage,
        patch.object(adversarial_validator, "run_llm_prompt") as run_review,
    ):
        actions = _handle_pr_merge(github, repo, pr, config, {}, processing_status=processing)

    diagnostic = "Adversarial review backend 'muse-reviewer' could not start. CLI executable not found. Check the installation and configured command or PATH."
    reasons = {
        "missing-muse": diagnostic,
        "missing-muse-stale-input": "The review does not identify the current adopted specification and product revision",
        "pass-stale-input": "The review does not identify the current adopted specification and product revision",
        "pass-stale-revision": "The adopted specification or implementation head/base changed during review",
    }
    reason = reasons[scenario]
    assert reason in actions[-1]
    assert (diagnostic in actions[-1]) is (scenario == "missing-muse")
    assert "synthetic private launch details" not in "\n".join(actions)
    assert processing.outcome is PRProcessingOutcome.DEFERRED and processing.error is None
    record_stage.assert_any_call(number, "pr.adversarial-validation", f"pr#{number} adversarial validation", Outcome.DEFERRED, {"examined_head": head, "reason": reason, "review_disposition": "RECONCILIATION_WAIT"})
    if scenario.startswith("pass-"):
        version_probe.assert_not_called()
    else:
        version_probe.assert_called_once_with(["muse", "--version"], capture_output=True, text=True, timeout=60)
    run_review.assert_not_called()
    verifier.record_pr.assert_not_called()
    publish.assert_not_called()
    merge.assert_not_called()
    repair.assert_not_called()
    github.merge_pull_request.assert_not_called()


@pytest.mark.usefixtures("thread_closure_specification")
@pytest.mark.parametrize("failure_mode", ["publication-retry", "receipt-cleanup-observability", "publication-rollback-storage-loss"])
def test_real_thread_closure_reuses_reply_after_pr_publication_failure(receipt_scenario, monkeypatch, tmp_path, failure_mode):
    """Publication retry reuses the reply; unfinished receipt cleanup stays blocked."""
    from auto_coder.adversarial_validator import ReviewThreadDisposition
    from auto_coder.execution_trace import Outcome
    from auto_coder.pr_processor import _record_pr_stage
    from auto_coder.review_thread_validation import StaleReviewThreadRegistry, StaleReviewThreadRegistryError, classify_review_threads, retry_pending_stale_review_thread_rollbacks
    from auto_coder.runtime_locks import LockAcquisitionTimeout
    from tests.test_review_thread_closure_receipt import API_ORIGIN, REVIEWER_ID

    scenario = receipt_scenario
    cleanup_failure = failure_mode == "receipt-cleanup-observability"
    rollback_storage_loss = failure_mode == "publication-rollback-storage-loss"
    scenario.transport.reject_patches = cleanup_failure
    registry_path = tmp_path / "initial-process-rollback.json"
    local_storage_failure = False

    def registry_for_current_process():
        return StaleReviewThreadRegistry(path=registry_path)

    if rollback_storage_loss:
        original_transition = StaleReviewThreadRegistry.record_rollback_transition
        original_record = StaleReviewThreadRegistry.record

        def record_transition(registry, *args, **kwargs):
            if local_storage_failure:
                raise OSError("Rollback transition storage unavailable")
            return original_transition(registry, *args, **kwargs)

        def record_pending(registry, *args, **kwargs):
            if local_storage_failure:
                raise OSError("Rollback obligation storage unavailable")
            return original_record(registry, *args, **kwargs)

        monkeypatch.setattr(StaleReviewThreadRegistry, "record_rollback_transition", record_transition)
        monkeypatch.setattr(StaleReviewThreadRegistry, "record", record_pending)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    client = scenario.client()
    install_pr_history(client, HEAD)
    issue = {"number": 42, "title": "Retry counter", "body": "## Requirements\nREQ-001: Reset the retry counter before each retry."}
    pr_data = {
        "number": PR_NUMBER,
        "state": "open",
        "user": {"login": "owner"},
        "body": "Fixes #42",
        "labels": [],
        "head": {"ref": "feature-retry", "sha": HEAD},
        "base": {"ref": "main", "sha": BASE},
    }
    validation = AdversarialValidationResult(
        result="PASS",
        summary="The retry counter correction is independently verified",
        thread_dispositions=[
            ReviewThreadDisposition(
                thread_id=THREAD_ID,
                status="ADDRESSED",
                rationale="src/retry.py now resets the counter before each retry",
                evidence="src/retry.py: retry counter reset verified by tests/test_retry.py",
            )
        ],
    )
    config = AutomationConfig()
    config.AUTO_MERGE = True

    def claimed_state(current_client, *_args, **_kwargs):
        threads = current_client.get_pr_review_threads_strict(REPOSITORY, PR_NUMBER)
        snapshot = scenario.ledger().get_snapshot(API_ORIGIN, REPOSITORY, PR_NUMBER, require_retained_state=True)
        classification = classify_review_threads(threads, {REVIEWER_ID}, snapshot=snapshot)
        if classification.claimed and not validation.thread_dispositions[0].discussion_evidence_digest:
            validation.thread_dispositions[0].discussion_evidence_digest = classification.claimed[0].discussion_evidence_digest
        return ClaimedReviewThreadGateState(
            claimed=classification.claimed,
            unresolved=tuple(thread for thread in threads if not thread.is_resolved),
            has_blocking_unresolved=bool(classification.blocking_unresolved_count),
        )

    def merge_completed(*_args, **_kwargs):
        assert publish.call_count == 2
        assert scenario.transport.resolved is True
        assert scenario.transport.effects.count("resolve") == 2
        return True

    def publish_review(*_args, **_kwargs):
        nonlocal local_storage_failure
        if not cleanup_failure and publish.call_count == 1:
            effects_before = list(scenario.transport.effects)
            recovery_errors = []

            def attempt_recovery():
                try:
                    retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry())
                except Exception as exc:
                    recovery_errors.append(exc)

            worker = Thread(target=attempt_recovery, daemon=True)
            worker.start()
            worker.join(timeout=5)
            assert not worker.is_alive(), "Recovery did not return within the bounded lock wait"
            assert len(recovery_errors) == 1
            assert isinstance(recovery_errors[0], StaleReviewThreadRegistryError)
            assert isinstance(recovery_errors[0].__cause__, LockAcquisitionTimeout)
            assert "Closure receipt recovery is deferred" in str(recovery_errors[0])
            assert scenario.transport.effects == effects_before
            assert scenario.transport.resolved is True
            if rollback_storage_loss:
                local_storage_failure = True
                scenario.transport.reject_unresolves = True
            return ReviewPublicationResult(False, "APPROVE", "transient reviewer App failure")
        return ReviewPublicationResult(True, "APPROVE", "")

    monkeypatch.setattr("auto_coder.review_thread_validation.StaleReviewThreadRegistry", registry_for_current_process)
    monkeypatch.setattr("auto_coder.pr_blocker_closure.StaleReviewThreadRegistry", registry_for_current_process)
    monkeypatch.setattr("auto_coder.pr_processor.StaleReviewThreadRegistry", registry_for_current_process)
    with (
        patch.object(GitHubClient, "get_issue", return_value=issue),
        patch.object(GitHubClient, "get_issue_strict", return_value=issue),
        patch.object(GitHubClient, "get_issue_comments_strict", return_value=[]),
        patch.object(GitHubClient, "get_pull_request", return_value=pr_data),
        patch.object(GitHubClient, "get_pull_request_metadata_strict", return_value=pr_data),
        patch.object(GitHubClient, "get_pr_comments", return_value=[]),
        patch.object(GitHubClient, "get_pr_comments_strict", return_value=[]),
        patch.object(GitHubClient, "get_pr_reviews_strict", return_value=[]),
        patch("auto_coder.pr_processor.CanonicalPRBlockerLedger", side_effect=scenario.ledger),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
        patch("auto_coder.pr_processor._get_claimed_review_thread_state", side_effect=claimed_state),
        patch("auto_coder.pr_processor._get_published_adversarial_validation_status", return_value=(None, None)),
        patch("auto_coder.pr_processor._get_published_adversarial_validation_comment", return_value=(None, None)),
        patch("auto_coder.pr_processor.run_adversarial_validation", return_value=validation) as run_validation,
        patch("auto_coder.pr_processor.publish_adversarial_review", side_effect=publish_review) as publish,
        patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
        patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as record_stage,
        patch("auto_coder.pr_processor._merge_pr", side_effect=merge_completed) as merge_pr,
    ):
        first_actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})
        if cleanup_failure:
            assert scenario.transport.resolved is True
            assert scenario.transport.effects.count("resolve") == 1
            assert scenario.transport.effects.count("unresolve") == 0
            assert len(scenario.transport.posts) == 1
            run_validation.assert_called_once()
            publish.assert_not_called()
            merge_pr.assert_not_called()
            assert any("Review-thread closure incomplete" in action for action in first_actions), first_actions
            assert any("VALIDATED — THREAD RESOLUTION PENDING" in action for action in first_actions), first_actions
            events = [event for event in record_stage.call_args_list if event.args[1] == "pr.review-thread-closure"]
            assert len(events) == 1
            assert events[0].args[:4] == (PR_NUMBER, "pr.review-thread-closure", f"pr#{PR_NUMBER} review-thread closure", Outcome.BLOCKED)
            assert events[0].args[4] == {
                "confirmed_count": 1,
                "unfinished_count": 1,
                "unfinished": [
                    {
                        "thread_id": THREAD_ID,
                        "phase": "marker-cleanup",
                        "reason": "GitHub did not confirm the exact closure receipt publication",
                        "decision": "ADDRESSED",
                        "acceptance_state": "CONFIRMED",
                        "effect_state": "CONFIRMED",
                    }
                ],
            }
            assert not any(event.args[1] == "pr.merge-completion" for event in record_stage.call_args_list)
            return
        assert any("publication blocked" in action for action in first_actions), first_actions
        merge_pr.assert_not_called()
        assert scenario.transport.effects.count("resolve") == 1
        assert len(scenario.transport.posts) == 1
        if rollback_storage_loss:
            assert scenario.transport.resolved is True
            assert scenario.transport.effects.count("unresolve") == 0
            assert scenario.transport.unresolve_attempts > 0
            assert registry_for_current_process().pending_for_pr(REPOSITORY, PR_NUMBER) == []
            assert registry_for_current_process().rollback_transitions_for_pr(REPOSITORY, PR_NUMBER) == {}
            local_storage_failure = False
            registry_path = tmp_path / "reconstructed-process-rollback.json"
            assert not registry_path.exists()
            reconstructed_client = scenario.client()
            install_pr_history(reconstructed_client, HEAD)

            blocked_actions = _handle_pr_merge(reconstructed_client, REPOSITORY, pr_data, config, {})

            assert any("could not be reverted" in action for action in blocked_actions), blocked_actions
            assert scenario.transport.resolved is True
            assert scenario.transport.effects.count("resolve") == 1
            assert scenario.transport.effects.count("unresolve") == 0
            assert len(scenario.transport.posts) == 1
            run_validation.assert_called_once()
            publish.assert_called_once()
            merge_pr.assert_not_called()
            scenario.transport.reject_unresolves = False
            second_actions = _handle_pr_merge(reconstructed_client, REPOSITORY, pr_data, config, {})
        else:
            assert any("Reopened 1 review thread" in action for action in first_actions), first_actions
            assert scenario.transport.resolved is False
            assert scenario.transport.effects.count("unresolve") == 1
            second_actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})

    assert run_validation.call_count == 2
    assert publish.call_count == 2
    assert scenario.transport.resolved is True
    assert scenario.transport.effects.count("resolve") == 2
    assert scenario.transport.effects.count("unresolve") == 1
    assert len(scenario.transport.posts) == 1
    assert scenario.transport.patches
    merge_pr.assert_called_once()
    assert any(f"Successfully merged PR #{PR_NUMBER}" in action for action in second_actions), second_actions


@pytest.mark.usefixtures("thread_closure_specification")
@pytest.mark.parametrize("response_kind", ["definitive", "uncertain"])
def test_ordinary_pr_processor_retains_only_definitive_resolve_refusal(receipt_scenario, monkeypatch, tmp_path, response_kind):
    """REQ-004: exercise refusal persistence through the ordinary PR processor."""
    from auto_coder.adversarial_validator import ReviewThreadDisposition
    from auto_coder.review_thread_validation import StaleReviewThreadRegistry
    from auto_coder.util import gh_cache
    from tests.test_review_thread_closure_receipt import REVIEWER_ID

    scenario = receipt_scenario
    registry_path = tmp_path / "ordinary-resolve-refusals.json"

    def reopened_registry():
        return StaleReviewThreadRegistry(path=registry_path)

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("auto_coder.review_thread_validation.StaleReviewThreadRegistry", reopened_registry)
    monkeypatch.setattr("auto_coder.pr_blocker_closure.StaleReviewThreadRegistry", reopened_registry)
    monkeypatch.setattr("auto_coder.pr_processor.StaleReviewThreadRegistry", reopened_registry)
    client = scenario.client()
    install_pr_history(client, HEAD)
    issue = {
        "number": 42,
        "title": "Retry counter",
        "body": "## Requirements\nREQ-001: Reset the retry counter before each retry.",
    }
    pr_data = {
        "number": PR_NUMBER,
        "state": "open",
        "user": {"login": "owner"},
        "body": "Fixes #42",
        "labels": [],
        "head": {"ref": "feature-retry", "sha": HEAD},
        "base": {"ref": "main", "sha": BASE},
    }
    validation = AdversarialValidationResult(
        result="PASS",
        summary="The retry counter correction is independently verified",
        thread_dispositions=[
            ReviewThreadDisposition(
                thread_id=THREAD_ID,
                status="ADDRESSED",
                rationale="src/retry.py now resets the counter before each retry",
                evidence="src/retry.py: retry counter reset verified by tests/test_retry.py",
            )
        ],
    )
    config = AutomationConfig()
    config.AUTO_MERGE = True

    validation.thread_dispositions[0].discussion_evidence_digest = scenario.claimed()[0].discussion_evidence_digest

    resolves = []
    merges = []
    fail_refusal_clear = {"armed": False}
    original_clear = StaleReviewThreadRegistry.clear
    base_request = scenario.transport.caching_request

    def clear(registry, repository, thread_id):
        if fail_refusal_clear["armed"]:
            fail_refusal_clear["armed"] = False
            raise OSError("controlled interruption after resolved receipt")
        return original_clear(registry, repository, thread_id)

    def request(transport, method, url, **kwargs):
        query = kwargs["json"]["query"]
        if "resolveReviewThread" in query and "unresolveReviewThread" not in query:
            resolves.append(kwargs["json"]["variables"]["threadId"])
            errors = [{"type": "FORBIDDEN", "path": ["resolveReviewThread"]}] if response_kind == "definitive" else [{"type": "FORBIDDEN", "path": ["resolveReviewThread"]}, {"type": "INTERNAL", "path": ["resolveReviewThread"]}]
            return scenario.transport._response(url, {"data": {"resolveReviewThread": None}, "errors": errors})
        return base_request(transport, method, url, **kwargs)

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    monkeypatch.setattr(StaleReviewThreadRegistry, "clear", clear)

    with (
        patch.object(GitHubClient, "get_issue", return_value=issue),
        patch.object(GitHubClient, "get_issue_strict", return_value=issue),
        patch.object(GitHubClient, "get_issue_comments_strict", return_value=[]),
        patch.object(GitHubClient, "get_pull_request", return_value=pr_data),
        patch.object(GitHubClient, "get_pull_request_metadata_strict", return_value=pr_data),
        patch.object(GitHubClient, "get_pr_comments", return_value=[]),
        patch.object(GitHubClient, "get_pr_comments_strict", return_value=[]),
        patch.object(GitHubClient, "get_pr_reviews_strict", return_value=[]),
        patch("auto_coder.pr_processor.CanonicalPRBlockerLedger", side_effect=scenario.ledger),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
        patch("auto_coder.pr_processor._resolve_eligible_review_thread_ids", return_value={REVIEWER_ID}),
        patch("auto_coder.pr_processor._get_published_adversarial_validation_status", return_value=(None, None)),
        patch("auto_coder.pr_processor._get_published_adversarial_validation_comment", return_value=(None, None)),
        patch("auto_coder.pr_processor.run_adversarial_validation", return_value=validation),
        patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "APPROVE", "")),
        patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
        patch("auto_coder.pr_processor._merge_pr", side_effect=lambda *_args, **_kwargs: merges.append(PR_NUMBER) or True),
    ):
        first_actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})
        assert resolves == [THREAD_ID]
        assert scenario.transport.resolved is False
        assert merges == []
        assert any("Review-thread closure incomplete" in action for action in first_actions)

        second_actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})
        if response_kind == "uncertain":
            assert resolves == [THREAD_ID, THREAD_ID]
            assert reopened_registry().resolution_refusals_for_pr(REPOSITORY, PR_NUMBER) == {}
            assert merges == []
            assert any("Review-thread closure incomplete" in action for action in second_actions)
            return

        assert resolves == [THREAD_ID]
        assert reopened_registry().resolution_refusals_for_pr(REPOSITORY, PR_NUMBER)[THREAD_ID].state == "resolution_authorization_refused"
        assert merges == []
        scenario.transport.resolved = True
        fail_refusal_clear["armed"] = True
        interrupted_actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})
        assert resolves == [THREAD_ID]
        assert reopened_registry().resolution_refusals_for_pr(REPOSITORY, PR_NUMBER)[THREAD_ID].state == "resolution_authorization_refused"
        assert merges == []
        assert any("controlled interruption after resolved receipt" in action for action in interrupted_actions)

        settled_actions = _handle_pr_merge(client, REPOSITORY, pr_data, config, {})
        assert resolves == [THREAD_ID]
        assert reopened_registry().resolution_refusals_for_pr(REPOSITORY, PR_NUMBER) == {}
        assert merges == [PR_NUMBER]
        assert any(f"Successfully merged PR #{PR_NUMBER}" in action for action in settled_actions)


class TestCodexReviewState:
    def test_completed_summary_is_authoritative_without_reaction(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [codex_review_summary("✅ **Completed**")]

        state = _get_codex_review_state(client, "owner/repo", 100)

        assert state.present is True
        assert state.completed is True
        assert state.lookup_error is None

    def test_summary_without_completed_status_is_still_running(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [codex_review_summary("👀 **In progress**")]

        state = _get_codex_review_state(client, "owner/repo", 100)

        assert state.present is True
        assert state.completed is False
        assert state.lookup_error is None

    def test_marker_from_non_codex_author_is_ignored(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        comment = codex_review_summary("✅ **Completed**")
        comment["user"] = {"login": "someone-else"}
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [comment]

        state = _get_codex_review_state(client, "owner/repo", 100)

        assert state.present is False
        assert state.completed is False

    @patch("auto_coder.util.gh_cache._strict_request", side_effect=RuntimeError("comment API unavailable"))
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    def test_real_client_comment_api_failure_is_not_treated_as_codex_absence(self, mock_get_api, _strict_request):
        mock_api = Mock()
        mock_api.issues.list_comments.side_effect = RuntimeError("comment API unavailable")
        mock_api.side_effect = RuntimeError("comment API unavailable")
        mock_get_api.return_value = mock_api
        client = GitHubClient("test-token")

        assert client.get_pr_comments("owner/repo", 100) == []

        state = _get_codex_review_state(client, "owner/repo", 100)

        assert state.present is False
        assert state.completed is False
        assert state.lookup_error == "comment API unavailable"


class TestAdversarialValidationEligibility:
    def test_issue_less_pr_mentioning_another_pr_is_not_eligible(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        pr_data = {"number": 100, "body": "Maintenance update; see PR #42 for background"}

        eligibility = _get_adversarial_validation_eligibility(client, "owner/repo", pr_data)

        assert eligibility.is_applicable is False
        assert eligibility.issue_numbers == ()
        assert eligibility.lookup_error is None
        client.get_issue.assert_not_called()

    @pytest.mark.parametrize(
        "candidate",
        [None, {"number": 42, "pull_request": {"url": "https://api.github.test/pulls/42"}}],
    )
    def test_nonexistent_or_pull_request_candidate_is_not_an_oracle(self, candidate):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_issue.return_value = candidate
        pr_data = {"number": 100, "body": "Fixes #42"}

        eligibility = _get_adversarial_validation_eligibility(client, "owner/repo", pr_data)

        assert eligibility.is_applicable is False
        assert eligibility.issue_numbers == ()
        assert eligibility.lookup_error is None
        client.get_issue.assert_not_called()

    def test_bound_product_pr_uses_specification_even_if_issue_reference_disagrees(self, review_specifications):
        client = controller_github_mock()
        review_specifications.adopt("owner/repo", 100, 42, "## Requirements\nREQ-001: Preserve the retry counter.\n")
        eligibility = _get_adversarial_validation_eligibility(client, "owner/repo", {"number": 100, "body": "Fixes #7"})
        assert eligibility.is_applicable and eligibility.issue_numbers == (42,)
        client.get_issue.assert_not_called()

    def test_title_cannot_grant_an_independent_pr_an_issue_contract(self):
        client = controller_github_mock()
        eligibility = _get_adversarial_validation_eligibility(client, "owner/repo", {"number": 100, "title": "Fix issue #42"})
        assert not eligibility.is_applicable and eligibility.lookup_error is None
        client.get_issue.assert_not_called()


class TestAdversarialValidationPRComment:
    def test_formats_all_structured_fields(self):
        result = AdversarialValidationResult(
            result="NEEDS_FIX",
            summary="Summary",
            findings=[
                AdversarialValidationFinding(
                    violated_requirement="Required behavior",
                    counterexample="Concrete counterexample",
                    test_gap="Missing assertion",
                    suggested_regression_scenario="Add edge-case test",
                )
            ],
            dynamic_check_requested="tests/test_edge.py",
            diagnostic_category="schema",
            diagnostic_reason="Invalid field",
        )

        comment = format_adversarial_validation_comment(result, "abc123")

        assert comment.startswith(f"<!-- auto-coder-adversarial-validation:{ADVERSARIAL_VALIDATION_CACHE_VERSION}:abc123 -->")
        assert "adversarial validation: NEEDS_FIX" in comment
        assert "Summary" in comment
        assert "Required behavior" in comment
        assert "Concrete counterexample" in comment
        assert "Missing assertion" in comment
        assert "Add edge-case test" in comment
        assert "tests/test_edge.py" in comment
        assert "schema" in comment
        assert "Invalid field" in comment

    def test_bounds_oversized_comment(self):
        result = AdversarialValidationResult(
            result="BLOCKED",
            summary="A" * (ADVERSARIAL_VALIDATION_COMMENT_LIMIT + 100),
        )

        comment = format_adversarial_validation_comment(result, "abc123")

        assert len(comment) <= ADVERSARIAL_VALIDATION_COMMENT_LIMIT
        assert "characters omitted" in comment

    def test_summarizes_large_requirement_coverage_without_evidence_noise(self):
        result = AdversarialValidationResult(
            result="NEEDS_FIX",
            summary="Concrete failure",
            requirement_coverage=[RequirementCoverageEntry(requirement_id=f"REQ-{index:03d}", status="UNVERIFIED", evidence="verbose evidence") for index in range(25)] + [RequirementCoverageEntry(requirement_id="REQ-999", status="VERIFIED", evidence="verified evidence")],
        )

        comment = format_adversarial_validation_comment(result, "abc123")

        assert "Issue requirement coverage (26 total): UNVERIFIED: 25, VERIFIED: 1." in comment
        assert "`REQ-000`" in comment
        assert "`REQ-019`" in comment
        assert "`REQ-020`" not in comment
        assert "(+5 more)" in comment
        assert "verbose evidence" not in comment
        assert "verified evidence" not in comment

    def test_omits_raw_codex_event_stream_from_comment_fields(self):
        raw_stream = "\n".join(
            [
                '{"type":"thread.started","thread_id":"thread-1"}',
                '{"type":"turn.started"}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"large payload"}}',
            ]
        )
        result = AdversarialValidationResult(
            result="BLOCKED",
            summary=f"Adversarial validation execution failed: {raw_stream}",
            diagnostic_category="validation_execution_error",
            diagnostic_reason=raw_stream,
        )

        comment = format_adversarial_validation_comment(result, "abc123")

        assert '"type":"thread.started"' not in comment
        assert '"type":"item.completed"' not in comment
        assert comment.count("Codex CLI event details omitted") == 2

    def test_finds_native_review_from_dedicated_reviewer_app_for_exact_sha(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        result = AdversarialValidationResult(result="PASS", summary="Verified")
        rendered_body = format_adversarial_validation_comment(result, "abc123")
        client.get_pr_reviews_strict.return_value = [{"id": 1, "body": rendered_body, "user": {"login": "auto-coder-reviewer[bot]"}}]

        body, error = _find_authoritative_adversarial_review(client, "owner/repo", 100, "abc123")

        assert error is None
        assert body == rendered_body

    def test_finds_native_review_from_dedicated_reviewer_app_with_slug_login(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        result = AdversarialValidationResult(result="PASS", summary="Verified")
        rendered_body = format_adversarial_validation_comment(result, "abc123")
        client.get_pr_reviews_strict.return_value = [{"id": 1, "body": rendered_body, "user": {"login": "auto-coder-reviewer"}}]

        body, error = _find_authoritative_adversarial_review(client, "owner/repo", 100, "abc123")

        assert error is None
        assert body == rendered_body

    def test_latest_native_review_for_same_sha_is_authoritative(self):
        client = controller_github_mock()
        first = format_adversarial_validation_comment(AdversarialValidationResult(result="INCONCLUSIVE"), "abc123")
        latest = format_adversarial_validation_comment(AdversarialValidationResult(result="PASS"), "abc123")
        client.get_pr_reviews_strict.return_value = [
            {"id": 1, "body": first, "user": {"login": "auto-coder-reviewer[bot]"}},
            {"id": 2, "body": latest, "user": {"login": "auto-coder-reviewer[bot]"}},
        ]

        body, error = _find_authoritative_adversarial_review(client, "owner/repo", 100, "abc123")

        assert error is None
        assert body == latest

    def test_newer_started_attempt_remains_authoritative_when_older_finishes_late(self):
        client = controller_github_mock()
        newer_result = AdversarialValidationResult(result="PASS", attempt_id="b" * 32, attempt_sequence=12)
        older_result = AdversarialValidationResult(result="ERROR", attempt_id="a" * 32, attempt_sequence=11)
        newer = format_adversarial_validation_comment(newer_result, "abc123")
        late_older = format_adversarial_validation_comment(older_result, "abc123")
        client.get_pr_reviews_strict.return_value = [
            {"id": 1, "body": newer, "user": {"login": "auto-coder-reviewer[bot]"}},
            {"id": 2, "body": late_older, "user": {"login": "auto-coder-reviewer[bot]"}},
        ]

        body, error = _find_authoritative_adversarial_review(client, "owner/repo", 100, "abc123")

        assert error is None
        assert body == newer

    def test_lookalike_review_from_another_author_is_not_authoritative(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        result = AdversarialValidationResult(result="PASS", summary="Verified")
        rendered_body = format_adversarial_validation_comment(result, "abc123")
        client.get_pr_reviews_strict.return_value = [{"id": 1, "body": rendered_body, "user": {"login": "someone-else[bot]"}}]
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"

        body, error = _find_authoritative_adversarial_review(client, "owner/repo", 100, "abc123")

        assert error is None
        assert body is None

    def test_native_review_lookup_fails_closed_on_reviews_api_error(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_reviews_strict.side_effect = RuntimeError("API unavailable")

        body, error = _find_authoritative_adversarial_review(client, "owner/repo", 100, "abc123")

        assert body is None
        assert error == "API unavailable"

    def test_native_review_lookup_fails_closed_on_identity_resolution_error(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        with patch("auto_coder.pr_processor.resolve_reviewer_app_identity", side_effect=RuntimeError("no reviewer credentials")):
            body, error = _find_authoritative_adversarial_review(client, "owner/repo", 100, "abc123")

        assert body is None
        assert error == "no reviewer credentials"
        client.get_pr_reviews_strict.assert_not_called()

    @pytest.mark.parametrize("status", ["PASS", "NEEDS_FIX", "BLOCKED", "INCONCLUSIVE", "ERROR"])
    def test_reads_published_status_for_exact_head_sha(self, status):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [
            {
                "body": format_adversarial_validation_comment(
                    AdversarialValidationResult(result=status, summary="Saved result"),
                    "abc123",
                )
            }
        ]

        saved_status, error = _get_published_adversarial_validation_status(
            client,
            "owner/repo",
            100,
            "abc123",
        )

        assert saved_status == status
        assert error is None

    def test_legacy_unversioned_result_does_not_suppress_revalidation(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [
            {
                "body": "\n".join(
                    [
                        "<!-- auto-coder-adversarial-validation:abc123 -->",
                        "## ⚠️ Auto-Coder adversarial validation: ERROR",
                        "",
                        "Invalid Codex validator event stream",
                    ]
                )
            }
        ]

        saved_status, error = _get_published_adversarial_validation_status(
            client,
            "owner/repo",
            100,
            "abc123",
        )

        assert saved_status is None
        assert error is None

    def test_prior_status_lookup_failure_is_fail_closed(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments_strict.side_effect = RuntimeError("API unavailable")

        saved_status, error = _get_published_adversarial_validation_status(
            client,
            "owner/repo",
            100,
            "abc123",
        )

        assert saved_status is None
        assert error == "API unavailable"

    def test_reads_published_status_from_native_review_over_legacy_comment(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_reviews_strict.return_value = [
            {
                "body": format_adversarial_validation_comment(AdversarialValidationResult(result="PASS", summary="Native verdict"), "abc123"),
                "user": {"login": "auto-coder-reviewer[bot]"},
            }
        ]
        # A stale/legacy comment for the same SHA must not be consulted once a native review exists.
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [{"body": format_adversarial_validation_comment(AdversarialValidationResult(result="NEEDS_FIX", summary="Stale"), "abc123")}]

        saved_status, error = _get_published_adversarial_validation_status(client, "owner/repo", 100, "abc123")

        assert saved_status == "PASS"
        assert error is None
        client.get_pr_comments.assert_not_called()
        client.get_pr_comments_strict.assert_not_called()


class TestAdversarialValidationCodexFeedback:
    @pytest.fixture(autouse=True)
    def persisted_codex_binding(self):
        """Model the provider binding created by the production dispatch path."""

        def binding(_manager, item_number):
            if item_number == 99:
                return CloudTaskBinding(provider="codex-cloud", task_id="task_e_real123")
            if item_number == 100:
                return CloudTaskBinding(provider="codex-cloud", task_id="task_e_abc123")
            return None

        with patch("auto_coder.cloud_manager.CloudManager.get_binding", binding):
            yield

    @pytest.mark.parametrize("provider", ["codex-cloud", "claude-routine", "claude-routine"])
    def test_failed_corrective_generations_are_redelivered_once_across_restarts_and_providers(self, tmp_path, provider):
        """GitHub review input traverses production routing and durable delivery."""
        finding = "### Auto-Coder material test-oracle gap\n\nThe focused production-boundary regression still fails"
        github = controller_github_mock()
        github.get_pr_comments.return_value = []
        github.get_pr_comments_strict = github.get_pr_comments
        github.get_authenticated_user_login.return_value = "controller"
        github.get_pr_review_threads_strict.return_value = [ReviewThread(id="PRRT_persisted_gap", comments=[ReviewThreadComment(database_id=1692, body=finding)])]
        backend = MagicMock()
        backend.send_followup.return_value = True

        def task_at(hour):
            return CloudTask(
                task_id="implementation-task",
                state=CloudTaskState.COMPLETED,
                updated_at=datetime(2026, 9, 4, hour, tzinfo=timezone.utc),
            )

        backend.get_task.side_effect = [task_at(1), task_at(1), task_at(1), task_at(2), task_at(2), task_at(2), task_at(2), task_at(2)]
        state_path = tmp_path / "review-repairs.json"
        pr_data = {
            "number": 100,
            "body": "Fixes #1693",
            "head": {"ref": "repair-branch", "sha": "head-a"},
            "base": {"ref": "main"},
        }
        report_a = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:1:aaaa -->"
        report_b = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:2:bbbb -->"

        with (
            patch("auto_coder.cloud_manager.CloudManager.get_binding", return_value=CloudTaskBinding(provider, "implementation-task")),
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=backend),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=state_path),
        ):
            actions_a = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head-a", report_a, github, [finding])
            duplicate_a = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head-a", report_a, github, [finding])

            # An unrelated changed head is production-reachable but is not
            # evidence that the owning implementation task attempted repair.
            pr_data["head"]["sha"] = "head-b"
            unrelated_head = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head-b", report_a, github, [finding])

            # Later provider activity cannot turn the previously published
            # validation into evidence that the correction failed.
            stale_validation = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head-b", report_a, github, [finding])

            # A later terminal activity token plus a later independently
            # published validation result establishes a failed correction.
            actions_b = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head-b", report_b, github, [finding])
            duplicate_b = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head-b", report_b, github, [finding])
            # A supported implementer-provenance correction can trigger a new
            # validation generation even if it does not change the PR head.
            provenance_report = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:3:cccc -->\n<!-- auto-coder-change-provenance-evidence:v1:0123456789abcdef0123 -->"
            actions_c = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head-b", provenance_report, github, [finding])
            duplicate_c = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head-b", provenance_report, github, [finding])

        assert backend.send_followup.call_count == (1 if provider == "codex-cloud" else 3)
        prompts = [call.args[1] for call in backend.send_followup.call_args_list]
        assert "New actionable adversarial reviewer feedback" in prompts[0]
        assert all("latest corrective attempt did not resolve" in prompt for prompt in prompts[1:])
        assert all(finding in prompt for prompt in prompts)
        assert "all actionable feedback was already delivered" in duplicate_a[0]
        assert "all actionable feedback was already delivered" in unrelated_head[0]
        assert "all actionable feedback was already delivered" in stale_validation[0]
        assert "all actionable feedback was already delivered" in duplicate_b[0]
        assert "all actionable feedback was already delivered" in duplicate_c[0]
        assert "Sent adversarial NEEDS_FIX report" in actions_a[0]
        if provider == "codex-cloud":
            assert "all actionable feedback was already delivered" in actions_b[0]
            assert "all actionable feedback was already delivered" in actions_c[0]
        else:
            assert "Sent adversarial NEEDS_FIX report" in actions_b[0]
            assert "Sent adversarial NEEDS_FIX report" in actions_c[0]
        persisted = json.loads(state_path.read_text(encoding="utf-8"))["delivered_feedback"]
        assert len(persisted) == (3 if provider == "codex-cloud" else 7)

    def test_codex_completed_turn_redelivers_failed_correction_once_after_restart(self, tmp_path):
        """Provider-shaped WHAM turns establish the durable remediation generation."""
        finding = "### Auto-Coder material test-oracle gap\n\nGap identity: `TOG-0833f8b910ca`\n\nThe production test oracle remains incomplete"
        github = controller_github_mock()
        github.get_pr_comments.return_value = []
        github.get_pr_comments_strict = github.get_pr_comments
        github.get_authenticated_user_login.return_value = "controller"
        github.get_pr_review_threads_strict.return_value = [ReviewThread(id="PRRT_kwDOPZA8nM6hW2-_", comments=[ReviewThreadComment(database_id=2031, body=finding)])]
        config = MagicMock(quota_selection_strategy="surplus")
        config.get_backend_config.return_value = None
        followup_path = tmp_path / "codex-followups.json"
        delivery_path = tmp_path / "review-repairs.json"
        task_id = "task_e_abc123"
        turn_a = WhamTurn(id=f"{task_id}~assttrn_A", role="assistant", status="completed", created_at="1", raw_data={"parent": None})
        pr_data = {"number": 100, "body": "Closes #2031", "head": {"ref": "repair", "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}, "base": {"ref": "main"}}
        report_a = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:1:aaaa -->"
        report_b = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:2:bbbb -->"
        report_c = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:3:cccc -->"
        provenance_report = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:4:dddd -->\n<!-- auto-coder-change-provenance-evidence:v1:0123456789abcdef0123 -->"

        def client_with_turns(turns):
            with patch("auto_coder.codex_cloud_client.get_llm_config", return_value=config):
                client = CodexCloudClient(repo_name="owner/repo")
            client.wham_client = CodexWhamClient()
            client.wham_client.get_task_turns = MagicMock(return_value=turns)
            client.wham_client.send_follow_up = MagicMock(return_value=FollowUpDeliveryResult(FollowUpDeliveryOutcome.DELIVERED, 200))
            return client

        first_client = client_with_turns([turn_a])
        with (
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=first_client),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
        ):
            initial = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", report_a, github, [finding])

        request, turn_b = completed_request(task_id, first_client.wham_client.send_follow_up.call_args.kwargs["prompt"])
        running_client = client_with_turns([turn_a, request, replace(turn_b, status="running")])
        with (
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=running_client),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
        ):
            no_completed_correction = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", report_b, github, [finding])

        restarted_client = client_with_turns([turn_a, request, turn_b])
        with (
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=restarted_client),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
        ):
            stale_validation = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", report_b, github, [finding])
            _observe_codex_cloud_remediation_activity("owner/repo", pr_data, github)
            failed_correction = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", report_c, github, [finding])
            duplicate = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", report_c, github, [finding])
            _observe_codex_cloud_remediation_activity("owner/repo", pr_data, github)
            provenance_only = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", provenance_report, github, [finding])

        assert "Sent adversarial NEEDS_FIX report" in initial[0]
        assert "all actionable feedback was already delivered" in no_completed_correction[0]
        assert "all actionable feedback was already delivered" in stale_validation[0]
        assert restarted_client.wham_client.send_follow_up.call_count == 1
        assert "latest corrective attempt did not resolve" in restarted_client.wham_client.send_follow_up.call_args.kwargs["prompt"]
        assert "Sent adversarial NEEDS_FIX report" in failed_correction[0]
        assert "all actionable feedback was already delivered" in duplicate[0]
        assert "all actionable feedback was already delivered" in provenance_only[0]
        records = json.loads(followup_path.read_text(encoding="utf-8"))
        assert {record["pre_send_turn_id"] for record in records.values()} == {turn_a.id, turn_b.id}
        validation_generations = json.loads(delivery_path.read_text(encoding="utf-8"))["validation_generations"]
        assert sum(bool(generation) for generation in validation_generations.values()) == 1
        assert sum(not generation for generation in validation_generations.values()) == 3

    def test_rejected_failed_correction_retains_first_observed_generation_when_later_turn_appears(self, tmp_path):
        finding = "### Auto-Coder adversarial finding\n\nThe rejected correction remains actionable"
        github = controller_github_mock()
        github.get_pr_comments.return_value = []
        github.get_pr_comments_strict = github.get_pr_comments
        github.get_authenticated_user_login.return_value = "controller"
        github.get_pr_review_threads_strict.return_value = [ReviewThread(id="PRRT_rejected", comments=[ReviewThreadComment(database_id=2032, body=finding)])]
        config = MagicMock(quota_selection_strategy="surplus")
        config.get_backend_config.return_value = None
        task_id = "task_e_abc123"
        turns = [WhamTurn(id=f"{task_id}~assttrn_A", role="assistant", status="completed", created_at="1", raw_data={"parent": None})]
        followup_path = tmp_path / "followups.json"
        delivery_path = tmp_path / "deliveries.json"
        pr_data = {"number": 100, "body": "Closes #2031", "head": {"ref": "repair", "sha": "dddddddddddddddddddddddddddddddddddddddd"}, "base": {"ref": "main"}}

        def client(result):
            with patch("auto_coder.codex_cloud_client.get_llm_config", return_value=config):
                backend = CodexCloudClient(repo_name="owner/repo")
            backend.wham_client = CodexWhamClient()
            backend.wham_client.get_task_turns = MagicMock(side_effect=lambda _task_id, **_kwargs: list(turns))
            backend.wham_client.send_follow_up = MagicMock(return_value=result)
            return backend

        delivered = FollowUpDeliveryResult(FollowUpDeliveryOutcome.DELIVERED, 200)
        rejected = FollowUpDeliveryResult(FollowUpDeliveryOutcome.NOT_DELIVERED, 400)
        report_a = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:1:aaaa -->"
        report_b = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:2:bbbb -->"
        initial_client = client(delivered)
        with (
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=initial_client),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
        ):
            _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", report_a, github, [finding])

        turns.extend(completed_request(task_id, initial_client.wham_client.send_follow_up.call_args.kwargs["prompt"]))
        rejecting_client = client(rejected)
        with (
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=rejecting_client),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
        ):
            _observe_codex_cloud_remediation_activity("owner/repo", pr_data, github)
            rejected_action = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", report_b, github, [finding])

        turns.append(WhamTurn(id=f"{task_id}~assttrn_C", role="assistant", status="completed", created_at="4", raw_data={"parent": None}))
        retry_client = client(delivered)
        with (
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=retry_client),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
        ):
            _observe_codex_cloud_remediation_activity("owner/repo", pr_data, github)
            retried = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", report_b, github, [finding])

        assert "could not receive" in rejected_action[0]
        assert "Sent adversarial NEEDS_FIX report" in retried[0]
        records = json.loads(followup_path.read_text(encoding="utf-8")).values()
        assert any(record["completed_turn_id"] == f"{task_id}~assttrn_B" for record in records)
        assert not any(record["completed_turn_id"] == f"{task_id}~assttrn_C" for record in records)

    def test_codex_batch_keeps_each_findings_own_remediation_baseline(self, tmp_path):
        finding_f = "### Auto-Coder adversarial finding\n\nFinding F remains actionable"
        finding_h = "### Auto-Coder adversarial finding\n\nFinding H is newly actionable"
        threads = [
            ReviewThread(id="PRRT_F", comments=[ReviewThreadComment(database_id=2101, body=finding_f)]),
            ReviewThread(id="PRRT_H", comments=[ReviewThreadComment(database_id=2102, body=finding_h)]),
        ]
        github = controller_github_mock()
        github.get_pr_comments.return_value = []
        github.get_pr_comments_strict = github.get_pr_comments
        github.get_authenticated_user_login.return_value = "controller"
        github.get_pr_review_threads_strict.return_value = threads
        config = MagicMock(quota_selection_strategy="surplus")
        config.get_backend_config.return_value = None
        task_id = "task_e_abc123"
        turns = [WhamTurn(id=f"{task_id}~assttrn_A", role="assistant", status="completed", created_at="1", raw_data={"parent": None})]
        with patch("auto_coder.codex_cloud_client.get_llm_config", return_value=config):
            backend = CodexCloudClient(repo_name="owner/repo")
        backend.wham_client = CodexWhamClient()
        backend.wham_client.get_task_turns = MagicMock(side_effect=lambda _task_id, **_kwargs: list(turns))
        backend.wham_client.send_follow_up = MagicMock(return_value=FollowUpDeliveryResult(FollowUpDeliveryOutcome.DELIVERED, 200))
        followup_path = tmp_path / "followups.json"
        delivery_path = tmp_path / "deliveries.json"
        pr_data = {"number": 100, "body": "Closes #2031", "head": {"ref": "repair", "sha": "dddddddddddddddddddddddddddddddddddddddd"}, "base": {"ref": "main"}}

        with (
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=backend),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
        ):
            report_f = f"{finding_f}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:1:aaaa -->"
            _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", report_f, github, [finding_f])
            turns.extend(completed_request(task_id, backend.wham_client.send_follow_up.call_args.kwargs["prompt"]))
            _observe_codex_cloud_remediation_activity("owner/repo", pr_data, github)
            report_h = f"{finding_h}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:2:bbbb -->"
            _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", report_h, github, [finding_h])
            batch_report = f"{finding_f}\n\n{finding_h}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:3:cccc -->"
            batch = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", batch_report, github, [finding_f, finding_h])

        assert "Sent adversarial NEEDS_FIX report" in batch[0]
        assert backend.wham_client.send_follow_up.call_count == 3
        batch_prompt = backend.wham_client.send_follow_up.call_args.kwargs["prompt"]
        assert finding_f in batch_prompt
        assert finding_h not in batch_prompt

    def test_claude_routine_binding_routes_through_provider_followup_without_codex_probe(self, tmp_path):
        finding = "### Auto-Coder adversarial finding\n\nConcrete Claude Routine defect"
        github = controller_github_mock()
        github.get_pr_comments.return_value = []
        github.get_pr_comments_strict = github.get_pr_comments
        github.get_authenticated_user_login.return_value = "controller"
        github.get_pr_review_threads_strict.return_value = [ReviewThread(id="PRRT_claude_routine", comments=[ReviewThreadComment(database_id=1677, body=finding)])]
        claude_routine = MagicMock()
        claude_routine.send_followup.return_value = True
        pr_data = {"number": 1676, "body": "Fixes #1677", "head": {"ref": "claude_routine-fix", "sha": "head"}, "base": {"ref": "main"}}

        with (
            patch("auto_coder.cloud_manager.CloudManager.get_binding", return_value=CloudTaskBinding("claude-routine", "11778985556824899970")),
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=claude_routine) as resolver,
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=tmp_path / "delivery.json"),
            patch("auto_coder.codex_cloud_client.CodexCloudClient") as codex,
        ):
            actions = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head", finding, github, [finding])

        resolver.assert_called_once_with("claude-routine", "owner/repo", backend_name="claude-routine")
        claude_routine.send_followup.assert_called_once()
        assert claude_routine.send_followup.call_args.args[0] == "11778985556824899970"
        codex.assert_not_called()
        assert "Sent adversarial NEEDS_FIX report to claude-routine" in actions[0]

    def test_providerless_legacy_binding_fails_closed_without_client_probe(self):
        github = controller_github_mock()
        with (
            patch("auto_coder.cloud_manager.CloudManager.get_binding", return_value=None),
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider") as resolver,
        ):
            actions = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", {"number": 1676, "body": "Fixes #1677"}, "head", "report", github)

        resolver.assert_not_called()
        assert actions == ["Adversarial feedback was not delivered for PR #1676: no provider-owned cloud task association was found"]

    def test_provider_initialization_failure_reports_non_delivery_without_fallback(self, tmp_path):
        manager = CloudManager("owner/repo", tmp_path / "cloud.csv")
        assert manager.add_session(1676, "claude_routine-session", provider="claude-routine")
        manager = CloudManager("owner/repo", tmp_path / "cloud.csv")
        resolver_error = RuntimeError("Claude Routine configuration unavailable")
        pr_data = {"number": 1676, "body": "Fixes #1677"}

        with (
            patch("auto_coder.pr_processor.CloudManager", return_value=manager),
            patch(
                "auto_coder.cloud_manager.CloudManager.get_binding",
                lambda self, number: self._read_bindings().get(str(number)),
            ),
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", side_effect=resolver_error) as resolver,
        ):
            actions = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head", "report", MagicMock())

        resolver.assert_called_once_with("claude-routine", "owner/repo", backend_name="claude-routine")
        assert actions == ["Adversarial feedback was not delivered for PR #1676: cloud provider 'claude-routine' is unavailable: Claude Routine configuration unavailable"]

    def test_conflicting_linked_issue_bindings_fail_closed_before_provider_resolution(self, tmp_path):
        manager = CloudManager("owner/repo", tmp_path / "cloud.csv")
        assert manager.add_session(1677, "claude_routine-session", provider="claude-routine")
        assert manager.add_session(1678, "codex-task", provider="codex-cloud")
        manager = CloudManager("owner/repo", tmp_path / "cloud.csv")
        pr_data = {"number": 1676, "body": "Fixes #1677\nFixes #1678"}

        with (
            patch("auto_coder.pr_processor.CloudManager", return_value=manager),
            patch(
                "auto_coder.cloud_manager.CloudManager.get_binding",
                lambda self, number: self._read_bindings().get(str(number)),
            ),
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider") as resolver,
        ):
            actions = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head", "report", MagicMock())

        resolver.assert_not_called()
        assert actions == ["Adversarial feedback was not delivered for PR #1676: no provider-owned cloud task association was found"]

    def test_receipt_is_scoped_by_provider_when_raw_task_id_is_reused(self, tmp_path):
        manager = CloudManager("owner/repo", tmp_path / "cloud.csv")
        assert manager.add_session(100, "shared-id", provider="codex-cloud")
        manager = CloudManager("owner/repo", tmp_path / "cloud.csv")
        finding = "### Auto-Coder adversarial finding\n\nShared finding"
        thread = ReviewThread(id="PRRT_shared", comments=[ReviewThreadComment(database_id=301, body=finding)])
        github = controller_github_mock()
        github.get_pr_comments.return_value = []
        github.get_pr_comments_strict = github.get_pr_comments
        github.get_authenticated_user_login.return_value = "controller"
        github.get_pr_review_threads_strict.return_value = [thread]
        codex = MagicMock()
        codex.send_followup.return_value = True
        claude_routine = MagicMock()
        claude_routine.send_followup.return_value = True
        pr_data = {
            "number": 100,
            "body": "Fixes #99",
            "head": {"ref": "provider-fix", "sha": "head123"},
            "base": {"ref": "main"},
        }

        with (
            patch("auto_coder.pr_processor.CloudManager", return_value=manager),
            patch(
                "auto_coder.cloud_manager.CloudManager.get_binding",
                lambda self, number: self._read_bindings().get(str(number)),
            ),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=tmp_path / "delivery.json"),
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", side_effect=lambda provider, _repo, **kwargs: {"codex-cloud": codex, "claude-routine": claude_routine}[provider]) as resolver,
        ):
            first_actions = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head123", finding, github, [finding])
            assert manager.add_session(100, "shared-id", provider="claude-routine")
            second_actions = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head123", finding, github, [finding])

        assert resolver.call_count == 2
        codex.send_followup.assert_called_once()
        claude_routine.send_followup.assert_called_once()
        assert "codex-cloud task 'shared-id'" in first_actions[0]
        assert "claude-routine task 'shared-id'" in second_actions[0]

    def test_invalid_metadata_falls_back_to_corroborated_pr_body_task_for_delivery(self, tmp_path, monkeypatch):
        from auto_coder.cloud_run import CloudRun
        from tests.issue_execution_support import admitted_cloud_publication

        finding = "### Auto-Coder adversarial finding\n\nConcrete counterexample"
        github_client = controller_github_mock()
        github_client.get_pr_comments.return_value = []
        github_client.get_pr_comments_strict = github_client.get_pr_comments
        github_client.get_authenticated_user_login.return_value = "controller"
        github_client.get_pr_review_threads_strict.return_value = [ReviewThread(id="PRRT_current", comments=[ReviewThreadComment(database_id=301, body=finding)])]
        cloud_client = controller_github_mock()
        cloud_client.send_followup.return_value = True
        pr_data = {
            "number": 1670,
            "body": "Fixes #99\n\nhttps://chatgpt.com/codex/tasks/task_e_real123",
            "_codex_task_id": "task_fake",
            "head": {"ref": "codex/issue-99", "sha": "a" * 40, "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main", "sha": "b" * 40, "repo": {"id": 1, "full_name": "owner/repo"}},
        }

        github_client.get_pull_request_metadata_strict.return_value = pr_data
        run = CloudRun("owner/repo", 99, 0, "codex-cloud", task_id="task_e_real123", backend_name="codex-cloud", launch_identity="initial-provider-attempt", publication_head_repository="owner/repo", publication_head_ref=pr_data["head"]["ref"])
        admitted_cloud_publication(monkeypatch, github_client, pr_data, run)

        with (
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=tmp_path / "delivery.json"),
            patch("auto_coder.codex_cloud_client.CodexCloudClient", return_value=cloud_client),
        ):
            actions = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, pr_data["head"]["sha"], finding, github_client, [finding])

        assert cloud_client.send_followup.call_args.args[0] == "task_e_real123"
        assert all("task_fake" not in action for action in actions)

    def test_successful_adversarial_delivery_deduplicates_review_thread_path(self, tmp_path):
        client = controller_github_mock()
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        cloud_client = controller_github_mock()
        cloud_client.send_followup.return_value = True
        pr_data = {
            "number": 100,
            "body": "https://chatgpt.com/codex/tasks/task_e_abc123",
            "head": {"ref": "codex/issue-99", "sha": "head123"},
            "base": {"ref": "main"},
        }
        finding = "### Auto-Coder adversarial finding\n\nConcrete counterexample"
        thread = ReviewThread(
            id="PRRT_adversarial",
            is_resolved=False,
            comments=[ReviewThreadComment(database_id=301, body=finding, author_login="auto-coder-reviewer[bot]")],
        )
        client.get_pr_review_threads_strict.return_value = [thread]
        state_path = tmp_path / "review-repairs.json"

        with (
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=state_path),
            patch("auto_coder.codex_cloud_client.CodexCloudClient", return_value=cloud_client),
        ):
            _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head123", "report", client, [finding])
            actions = _delegate_cloud_review_thread_repair("owner/repo", pr_data, client, (thread,))

        cloud_client.send_followup.assert_called_once()
        assert "already requested" in actions[0]

    def test_ambiguous_wham_delivery_is_reconciled_into_normal_pr_receipt(self, tmp_path):
        """The production adversarial path must not replay a 429-ambiguous POST."""
        finding = "### Auto-Coder adversarial finding\n\nConcrete counterexample"
        thread = ReviewThread(id="PRRT_adversarial", comments=[ReviewThreadComment(database_id=301, body=finding)])
        github = controller_github_mock()
        github.get_pr_comments.return_value = []
        github.get_pr_comments_strict = github.get_pr_comments
        github.get_authenticated_user_login.return_value = "controller"
        github.get_pr_review_threads_strict.return_value = [thread]
        pr_data = {
            "number": 100,
            "body": "https://chatgpt.com/codex/tasks/task_e_abc123",
            "head": {"ref": "codex/issue-99", "sha": "cccccccccccccccccccccccccccccccccccccccc"},
            "base": {"ref": "main"},
        }
        config = MagicMock(quota_selection_strategy="surplus")
        config.get_backend_config.return_value = None
        with patch("auto_coder.codex_cloud_client.get_llm_config", return_value=config):
            cloud_client = CodexCloudClient(repo_name="owner/repo")
        wham = MagicMock()
        wham.resolve_latest_assistant_turn.return_value = "task_e_abc123~assttrn_1"
        wham.reconcile_follow_up.return_value = True
        wham.send_follow_up.return_value = FollowUpDeliveryResult(FollowUpDeliveryOutcome.INDETERMINATE, 429)
        cloud_client.wham_client = wham
        status = MagicMock(returncode=0, stdout="COMPLETED", stderr="")

        with (
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=tmp_path / "review.json"),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=tmp_path / "followups.json"),
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=cloud_client),
            patch("auto_coder.codex_cloud_client.CommandExecutor.run_command", return_value=status),
        ):
            first = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "cccccccccccccccccccccccccccccccccccccccc", finding, github, [finding])
            second = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "cccccccccccccccccccccccccccccccccccccccc", finding, github, [finding])
            third = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "cccccccccccccccccccccccccccccccccccccccc", finding, github, [finding])

        assert "could not receive adversarial feedback" in first[0]
        assert "all actionable feedback was already delivered" in second[0]
        assert "all actionable feedback was already delivered" in third[0]
        wham.send_follow_up.assert_called_once()
        github.add_comment_to_pr.assert_called_once()
        assert "auto-coder-cloud-review-feedback:v1:" in github.add_comment_to_pr.call_args.args[2]
        state = json.loads((tmp_path / "review.json").read_text(encoding="utf-8"))
        assert len(state["delivered_feedback"]) == 3
        followups = json.loads((tmp_path / "followups.json").read_text(encoding="utf-8"))
        assert all(record["accepted_at"] > 0 for record in followups.values())

    def test_initial_provider_receipt_recovery_does_not_satisfy_later_generation(self, tmp_path):
        """A crash before routing receipts cannot consume B's delivery obligation."""
        finding = "### Auto-Coder adversarial finding\n\nThe correction remains incomplete"
        github = controller_github_mock()
        github.get_pr_comments.return_value = []
        github.get_pr_comments_strict = github.get_pr_comments
        github.get_authenticated_user_login.return_value = "controller"
        github.get_pr_review_threads_strict.return_value = [ReviewThread(id="PRRT_crash", comments=[ReviewThreadComment(database_id=2201, body=finding)])]
        config = MagicMock(quota_selection_strategy="surplus")
        config.get_backend_config.return_value = None
        task_id = "task_e_abc123"
        turns = [WhamTurn(id=f"{task_id}~assttrn_A", role="assistant", status="completed", created_at="1", raw_data={"parent": None})]
        with patch("auto_coder.codex_cloud_client.get_llm_config", return_value=config):
            backend = CodexCloudClient(repo_name="owner/repo")
        backend.wham_client = CodexWhamClient()
        backend.wham_client.get_task_turns = MagicMock(side_effect=lambda _task_id, **_kwargs: list(turns))
        backend.wham_client.send_follow_up = MagicMock(return_value=FollowUpDeliveryResult(FollowUpDeliveryOutcome.DELIVERED, 200))
        delivery_path = tmp_path / "deliveries.json"
        followup_path = tmp_path / "followups.json"
        pr_data = {"number": 100, "body": "Closes #2031", "head": {"ref": "repair", "sha": "dddddddddddddddddddddddddddddddddddddddd"}, "base": {"ref": "main"}}
        first_report = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:1:aaaa -->"
        later_report = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:2:bbbb -->"

        with (
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=backend),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
            patch("auto_coder.pr_processor._record_delivered_review_feedback", side_effect=OSError("simulated exit before routing receipt")),
        ):
            initial = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", first_report, github, [finding])

        assert "Sent adversarial NEEDS_FIX report" in initial[0]
        turns.extend(completed_request(task_id, backend.wham_client.send_follow_up.call_args.kwargs["prompt"]))
        with patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path):
            backend.observe_completed_followup_remediation_turns(task_id)
            feedback_prefix = "owner/repo#100:codex-cloud:task_e_abc123:"
            feedback_identity = _review_feedback_identity(feedback_prefix, github.get_pr_review_threads_strict.return_value[0], 0)
            assert backend.get_completed_followup_remediation_turn(task_id, feedback_identity) == turns[2].id
        with (
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=backend),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
        ):
            later = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", later_report, github, [finding])

        assert "Sent adversarial NEEDS_FIX report" in later[0]
        assert backend.wham_client.send_follow_up.call_count == 2
        state = json.loads(delivery_path.read_text(encoding="utf-8"))
        later_validation_receipts = [identity for identity in state["delivered_feedback"] if ":validation:" in identity]
        assert len(later_validation_receipts) == 1

    def test_accepted_validation_snapshot_survives_initial_thread_lookup_failure(self, tmp_path):
        finding = "### Auto-Coder adversarial finding\n\nThe accepted validation remains causally frozen"
        thread = ReviewThread(id="PRRT_lookup", comments=[ReviewThreadComment(database_id=2202, body=finding)])
        github = controller_github_mock()
        github.get_pr_comments.return_value = []
        github.get_pr_comments_strict = github.get_pr_comments
        github.get_authenticated_user_login.return_value = "controller"
        github.get_pr_review_threads_strict.return_value = [thread]
        config = MagicMock(quota_selection_strategy="surplus")
        config.get_backend_config.return_value = None
        task_id = "task_e_abc123"
        turns = [WhamTurn(id=f"{task_id}~assttrn_A", role="assistant", status="completed", created_at="1", raw_data={"parent": None})]
        with patch("auto_coder.codex_cloud_client.get_llm_config", return_value=config):
            backend = CodexCloudClient(repo_name="owner/repo")
        backend.wham_client = CodexWhamClient()
        backend.wham_client.get_task_turns = MagicMock(side_effect=lambda _task_id, **_kwargs: list(turns))
        backend.wham_client.send_follow_up = MagicMock(return_value=FollowUpDeliveryResult(FollowUpDeliveryOutcome.DELIVERED, 200))
        delivery_path = tmp_path / "deliveries.json"
        followup_path = tmp_path / "followups.json"
        pr_data = {"number": 100, "body": "Closes #2031", "head": {"ref": "repair", "sha": "dddddddddddddddddddddddddddddddddddddddd"}, "base": {"ref": "main"}}
        initial_report = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:1:aaaa -->"
        accepted_report = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:2:bbbb -->"
        later_report = f"{finding}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:3:cccc -->"

        with (
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=backend),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
        ):
            _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", initial_report, github, [finding])
            _record_review_validation_snapshot(delivery_path, accepted_report, {})
            github.get_pr_review_threads_strict.side_effect = RuntimeError("temporary review-thread failure")
            failed_lookup = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", accepted_report, github, [finding])
            github.get_pr_review_threads_strict.side_effect = None
            turns.extend(completed_request(task_id, backend.wham_client.send_follow_up.call_args.kwargs["prompt"]))
            backend.observe_completed_followup_remediation_turns(task_id)
            replay = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", accepted_report, github, [finding])
            later = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "dddddddddddddddddddddddddddddddddddddddd", later_report, github, [finding])

        assert "temporary review-thread failure" in failed_lookup[0]
        assert "all actionable feedback was already delivered" in replay[0]
        assert "Sent adversarial NEEDS_FIX report" in later[0]
        assert backend.wham_client.send_follow_up.call_count == 2

    def test_saved_report_retry_persists_discovered_feedback_across_restart(self, tmp_path):
        finding = "### Auto-Coder adversarial finding\n\nConcrete counterexample"
        thread = ReviewThread(
            id="PRRT_adversarial",
            comments=[ReviewThreadComment(database_id=301, body=finding, author_login="auto-coder-reviewer[bot]")],
        )
        client = controller_github_mock()
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_pr_review_threads_strict.return_value = [thread]
        cloud_client = controller_github_mock()
        cloud_client.send_followup.return_value = True
        pr_data = {
            "number": 100,
            "body": "https://chatgpt.com/codex/tasks/task_e_abc123",
            "head": {"ref": "codex/issue-99", "sha": "head123"},
            "base": {"ref": "main"},
            "user": {"login": "codex"},
        }
        state_path = tmp_path / "review-repairs.json"

        with (
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=state_path),
            patch("auto_coder.codex_cloud_client.CodexCloudClient", return_value=cloud_client),
        ):
            _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head123", f"saved NEEDS_FIX report\n\n{finding}", client)
            # The delegate reloads the file, modelling a later process instance.
            actions = _delegate_cloud_review_thread_repair("owner/repo", pr_data, client, (thread,))

        cloud_client.send_followup.assert_called_once()
        assert state_path.exists()
        assert "already requested" in actions[0]

    def test_saved_report_retry_excludes_resolved_historical_feedback(self, tmp_path):
        historical = "### Auto-Coder adversarial finding\n\nHistorical defect"
        current = "### Auto-Coder adversarial finding\n\nCurrent defect"
        threads = [
            ReviewThread(
                id="PRRT_historical",
                is_resolved=True,
                comments=[ReviewThreadComment(database_id=300, body=historical)],
            ),
            ReviewThread(
                id="PRRT_current",
                is_resolved=False,
                comments=[ReviewThreadComment(database_id=301, body=current)],
            ),
        ]
        client = controller_github_mock()
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_pr_review_threads_strict.return_value = threads
        cloud_client = controller_github_mock()
        cloud_client.send_followup.return_value = True
        pr_data = {
            "number": 100,
            "body": "https://chatgpt.com/codex/tasks/task_e_abc123",
            "head": {"ref": "codex/issue-99", "sha": "head123"},
            "base": {"ref": "main"},
        }
        state_path = tmp_path / "review-repairs.json"

        with (
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=state_path),
            patch("auto_coder.codex_cloud_client.CodexCloudClient", return_value=cloud_client),
        ):
            _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head123", f"saved NEEDS_FIX report\n\n{current}", client)

        prompt = cloud_client.send_followup.call_args.args[1]
        assert current in prompt
        assert historical not in prompt
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert len(state["delivered_feedback"]) == 3

    def test_sends_complete_report_as_custom_codex_cloud_followup(self):
        client = controller_github_mock()
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        cloud_client = controller_github_mock()
        cloud_client.send_followup.return_value = True
        pr_data = {
            "number": 100,
            "body": "Fixes #99\n\nhttps://chatgpt.com/codex/tasks/task_e_abc123",
            "head": {"ref": "codex/issue-99", "sha": "stale_sha"},
            "base": {"ref": "main"},
        }
        report = "## Auto-Coder adversarial validation: NEEDS_FIX\n\nConcrete counterexample"
        finding = "### Auto-Coder adversarial finding\n\nConcrete counterexample"
        client.get_pr_review_threads_strict.return_value = [ReviewThread(id="PRRT_current", comments=[ReviewThreadComment(database_id=301, body=finding)])]

        with patch("auto_coder.codex_cloud_client.CodexCloudClient", return_value=cloud_client):
            actions = _send_adversarial_validation_feedback_to_cloud_task(
                "owner/repo",
                pr_data,
                "head123",
                report,
                client,
                [finding],
            )

        cloud_client.send_followup.assert_called_once()
        task_id, prompt = cloud_client.send_followup.call_args.args[:2]
        assert task_id == "task_e_abc123"
        assert "PR #100" in prompt
        assert "head123" in prompt
        assert finding in prompt
        assert "## Auto-Coder adversarial validation: NEEDS_FIX" not in prompt
        assert "add strict regression tests" in prompt
        assert "codex/issue-99" in prompt
        assert "Do not create a new branch." in prompt
        assert "Do not create a new pull request." in prompt
        assert "Do not replace or close the existing pull request." in prompt
        assert any("Sent adversarial NEEDS_FIX report" in action for action in actions)
        delivery_comment = client.add_comment_to_pr.call_args.args[2]
        assert delivery_comment.startswith(adversarial_validation_codex_feedback_marker("head123"))

    def test_missing_branch_metadata_blocks_feedback_instead_of_weak_prompt(self):
        client = controller_github_mock()
        finding = "### Auto-Coder adversarial finding\n\nreport"
        client.get_pr_review_threads_strict.return_value = [ReviewThread(id="PRRT_current", comments=[ReviewThreadComment(database_id=301, body=finding)])]
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        pr_data = {
            "number": 100,
            "body": "Fixes #99\n\nhttps://chatgpt.com/codex/tasks/task_e_abc123",
        }

        with patch("auto_coder.codex_cloud_client.CodexCloudClient") as cloud_client_type:
            actions = _send_adversarial_validation_feedback_to_cloud_task(
                "owner/repo",
                pr_data,
                "head123",
                "report",
                client,
                [finding],
            )

        assert any("PR head/base branch metadata is unavailable" in action for action in actions)

    def test_delivery_marker_does_not_replace_actionable_feedback_identity(self):
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [{"body": adversarial_validation_codex_feedback_marker("head123") + "\nDelivered"}]
        pr_data = {
            "number": 100,
            "body": "https://chatgpt.com/codex/tasks/task_e_abc123",
        }

        with patch("auto_coder.codex_cloud_client.CodexCloudClient") as cloud_client_type:
            actions = _send_adversarial_validation_feedback_to_cloud_task(
                "owner/repo",
                pr_data,
                "head123",
                "report",
                client,
            )

        client.add_comment_to_pr.assert_not_called()
        client.get_pr_comments.assert_not_called()
        assert actions == ["Cannot identify actionable adversarial feedback for PR #100; delivery was not attempted"]

    def test_same_head_marker_does_not_suppress_new_actionable_feedback(self, tmp_path):
        first = "### Auto-Coder adversarial finding\n\nFirst defect"
        second = "### Auto-Coder adversarial finding\n\nDistinct later defect"
        first_thread = ReviewThread(
            id="PRRT_first",
            comments=[ReviewThreadComment(database_id=301, body=first)],
        )
        second_thread = ReviewThread(
            id="PRRT_second",
            comments=[ReviewThreadComment(database_id=302, body=second)],
        )
        client = controller_github_mock()
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_pr_review_threads_strict.return_value = [first_thread]
        cloud_client = controller_github_mock()
        cloud_client.send_followup.return_value = True
        pr_data = {
            "number": 100,
            "body": "https://chatgpt.com/codex/tasks/task_e_abc123",
            "head": {"ref": "codex/issue-99", "sha": "head123"},
            "base": {"ref": "main"},
        }
        state_path = tmp_path / "review-repairs.json"

        with (
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=state_path),
            patch("auto_coder.codex_cloud_client.CodexCloudClient", return_value=cloud_client),
        ):
            _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head123", first, client, [first])
            client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [{"body": adversarial_validation_codex_feedback_marker("head123") + "\nDelivered"}]
            client.get_pr_review_threads_strict.return_value = [first_thread, second_thread]
            _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head123", second, client, [second])
            actions = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head123", second, client, [second])

        assert cloud_client.send_followup.call_count == 2
        second_prompt = cloud_client.send_followup.call_args_list[1].args[1]
        assert second in second_prompt
        assert first not in second_prompt
        assert "all actionable feedback was already delivered" in actions[0]
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert len(state["delivered_feedback"]) == 6

    def test_pr_receipt_prevents_cross_path_redelivery_when_local_persistence_fails(self, tmp_path):
        finding = "### Auto-Coder adversarial finding\n\nConcrete counterexample"
        thread = ReviewThread(
            id="PRRT_adversarial",
            comments=[ReviewThreadComment(database_id=301, body=finding, author_login="auto-coder-reviewer[bot]")],
        )
        client = controller_github_mock()
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_authenticated_user_login.return_value = "auto-coder-bot"
        client.get_pr_review_threads_strict.return_value = [thread]
        cloud_client = controller_github_mock()
        cloud_client.send_followup.return_value = True
        pr_data = {
            "number": 100,
            "body": "https://chatgpt.com/codex/tasks/task_e_abc123",
            "head": {"ref": "codex/issue-99", "sha": "head123"},
            "base": {"ref": "main"},
            "user": {"login": "codex"},
        }
        state_path = tmp_path / "review-repairs.json"

        with (
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=state_path),
            patch("auto_coder.pr_processor._record_delivered_review_feedback", side_effect=OSError("disk full")),
            patch("auto_coder.codex_cloud_client.CodexCloudClient", return_value=cloud_client),
        ):
            _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, "head123", finding, client, [finding])
            durable_receipt = client.add_comment_to_pr.call_args.args[2]
            client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [{"body": durable_receipt, "user": {"login": "auto-coder-bot"}}]
            actions = _delegate_cloud_review_thread_repair("owner/repo", pr_data, client, (thread,))

        cloud_client.send_followup.assert_called_once()
        assert "auto-coder-cloud-review-feedback:v1:" in durable_receipt
        assert "already requested" in actions[0]


class TestAdversarialValidationPRFlow:
    """Test adversarial validation integration into _handle_pr_merge."""

    @pytest.fixture(autouse=True)
    def dedicated_reviewer_publication(self):
        """Keep flow tests focused while requiring successful App publication."""
        with patch(
            "auto_coder.pr_processor.publish_adversarial_review",
            return_value=ReviewPublicationResult(True, "APPROVE", ""),
        ) as publisher:
            yield publisher

    @pytest.mark.usefixtures("merge_specification")
    @pytest.mark.parametrize("strong_reason", ["strong reviewer route is UNAVAILABLE", "strong audit execution failed: reviewed base " + "b" * 40 + " fetch failed (exit=128): fatal: remote unavailable"])
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_configured_strong_tier_blocks_real_merge_boundary_after_cached_ordinary_pass(
        self,
        mock_merge_pr,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        tmp_path,
        monkeypatch,
        strong_reason,
    ):
        """A legacy/cached ordinary PASS cannot bypass the production merge closure."""
        from auto_coder.llm_backend_config import BackendConfig, LLMBackendConfiguration

        head_sha, base_sha = "a" * 40, "b" * 40
        pr_data = {
            "number": 100,
            "body": "Fixes #99",
            "labels": [],
            "head": {"ref": "feature", "sha": head_sha},
            "base": {"ref": "main", "sha": base_sha},
        }
        issue = {"number": 99, "title": "Contract", "body": "## Requirements\nREQ-001: Preserve the gate."}
        client = controller_github_mock()
        client.get_issue.return_value = issue
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [
            {
                "body": format_adversarial_validation_comment(
                    AdversarialValidationResult(result="PASS", summary="Ordinary review passed"),
                    head_sha,
                )
            }
        ]
        client.get_pull_request.return_value = pr_data
        client.get_pull_request_metadata_strict.return_value = {
            **pr_data,
            "state": "open",
            "created_at": "2026-11-01T00:00:00Z",
        }
        client.get_issue_timeline_strict.return_value = []
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        strong = BackendConfig(name="codex", model="strong-model")
        llm_config = LLMBackendConfiguration(
            backends={"codex": strong},
            backend_strong_pr_adversarial_validation=strong,
            backend_strong_pr_adversarial_validation_order=["codex"],
            backend_strong_pr_adversarial_validation_default="codex",
        )
        monkeypatch.setenv("HOME", str(tmp_path))

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        processing_status = ProcessedPRResult(pr_data=pr_data)
        from auto_coder.execution_trace import Outcome, TraceCollector, get_trace_collector

        monkeypatch.setattr(TraceCollector, "_instance", None)
        collector = get_trace_collector()
        with (
            patch("auto_coder.llm_backend_config.get_llm_config", return_value=llm_config),
            patch("auto_coder.pr_processor.get_detailed_checks_from_history") as detailed_checks,
            patch("auto_coder.pr_processor._send_codex_cloud_error_feedback") as cloud_feedback,
            patch("auto_coder.pr_processor.isolated_pr_head_worktree", return_value=nullcontext(str(tmp_path))),
            patch(
                "auto_coder.pr_processor.CommandExecutor.run_command",
                return_value=CommandResult(True, head_sha + "\n", "", 0),
            ) as checkout_or_local_repair,
            patch(
                "auto_coder.pr_processor.run_adversarial_validation",
                return_value=AdversarialValidationResult(result="PASS", summary="Forced ordinary review passed"),
            ),
            patch(
                "auto_coder.pr_processor._execute_pending_strong_audit",
                return_value=(False, strong_reason),
            ) as strong_producer,
        ):
            with collector.start_execution("owner/repo", "pr", 100, origin="worker"):
                actions = _handle_pr_merge(
                    client,
                    "owner/repo",
                    pr_data,
                    config,
                    {},
                    processing_status,
                    force_adversarial_validation=True,
                )

        mock_merge_pr.assert_not_called()
        assert processing_status.outcome is PRProcessingOutcome.DEFERRED
        assert processing_status.retry_not_before is not None
        assert time.time() < processing_status.retry_not_before <= time.time() + 61
        assert actions.quota_deferred is True
        assert actions.retry_not_before == processing_status.retry_not_before
        assert any(strong_reason in action for action in actions)
        events = [event for event in collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=100).events if event.stage_id == "pr.strong-audit"]
        assert len(events) == 1
        assert events[0].outcome == Outcome.DEFERRED.value
        assert events[0].facts["reason"] == strong_reason
        from tests.test_dashboard_observability import _mounted_detail

        with patch("auto_coder.dashboard.ui") as mock_ui:
            _mounted_detail(mock_ui, "pr", 100)
        assert any(strong_reason in str(call) for call in mock_ui.table.call_args_list)
        strong_producer.assert_called_once()
        assert strong_producer.call_args.kwargs["allow_retry_override"] is True
        assert isinstance(strong_producer.call_args.kwargs["expected_version"], int)
        assert all("GitHub Actions checks failed" not in action for action in actions)
        detailed_checks.assert_not_called()
        cloud_feedback.assert_not_called()
        checkout_or_local_repair.assert_not_called()
        with patch("auto_coder.llm_backend_config.get_llm_config", return_value=llm_config):
            inputs = _two_tier_gate_inputs(client, "owner/repo", pr_data)
        assert inputs is not None
        assert inputs.gate.state.snapshot(100).phase == "STRONG_PENDING"

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    def test_definitive_merge_rejection_remains_failed_without_ci_repair(
        self,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        """The merge boundary must preserve a cause-specified rejection."""
        from auto_coder.pr_processor import MergeRouteDisposition

        head_sha = "d" * 40
        pr_data = {"number": 100, "body": "", "labels": [], "head": {"ref": "feature", "sha": head_sha}, "base": {"ref": "main"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        processing_status = ProcessedPRResult(pr_data=pr_data)

        def reject_merge(*args, route_disposition: MergeRouteDisposition, **kwargs):
            route_disposition.outcome = PRProcessingOutcome.FAILED
            route_disposition.reason = "Definitive merge rejection"
            return False

        config = AutomationConfig(pr_adversarial_validation=False)
        with (
            patch("auto_coder.pr_processor._merge_pr", side_effect=reject_merge),
            patch("auto_coder.pr_processor.get_detailed_checks_from_history") as detailed_checks,
            patch("auto_coder.pr_processor._send_codex_cloud_error_feedback") as cloud_feedback,
            patch("auto_coder.pr_processor.CommandExecutor.run_command") as checkout_or_local_repair,
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, processing_status)

        assert processing_status.outcome is PRProcessingOutcome.FAILED
        assert processing_status.error == "Definitive merge rejection"
        assert "Definitive merge rejection" in actions
        assert all("GitHub Actions checks failed" not in action for action in actions)
        detailed_checks.assert_not_called()
        cloud_feedback.assert_not_called()
        checkout_or_local_repair.assert_not_called()

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.recover_pending_adversarial_publications", return_value=ReviewPublicationResult(True, "", ""))
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_same_sha_with_published_pass_skips_llm_and_merges(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        mock_recover_publications,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "abc123456789" + "0" * 28
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [
            {
                "body": format_adversarial_validation_comment(
                    AdversarialValidationResult(result="PASS", summary="Previously verified"),
                    head_sha,
                )
            }
        ]
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_not_called()
        mock_worktree.assert_not_called()
        mock_merge_pr.assert_called_once()
        mock_recover_publications.assert_called_once_with("owner/repo", 100)
        assert any("already validated as PASS" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.recover_pending_adversarial_publications", return_value=ReviewPublicationResult(False, "", "root evidence temporarily unavailable"))
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    @pytest.mark.parametrize("saved_pass", [False, True])
    def test_same_sha_pass_does_not_skip_incomplete_publication_recovery(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        mock_recover_publications,
        saved_pass,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "abc123456789" + "0" * 28
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [{"body": format_adversarial_validation_comment(AdversarialValidationResult(result="PASS"), head_sha)}] if saved_pass else []
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}

        status = ProcessedPRResult(pr_data=pr_data)
        with patch("auto_coder.pr_processor._record_pr_stage") as record_stage:
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, status)

        assert status.outcome is PRProcessingOutcome.FAILED
        assert status.error == "root evidence temporarily unavailable"
        assert any(call.args[4].get("phase") == "publication-recovery" for call in record_stage.call_args_list)

        mock_recover_publications.assert_called_once_with("owner/repo", 100)
        mock_run_validation.assert_not_called()
        mock_worktree.assert_not_called()
        mock_merge_pr.assert_not_called()
        assert any("publication incomplete" in action and "root evidence temporarily unavailable" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.AdversarialValidationAttemptRepository")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_forced_only_retry_runs_for_an_already_validated_head(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        attempt_repository_type,
    ):
        from auto_coder.adversarial_validation_attempts import AdversarialValidationAttempt

        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        stale_registry = MagicMock()
        mock_run_validation.return_value = AdversarialValidationResult(
            result="PASS",
            summary="Retried",
            reviewer_session_checkpoint=MagicMock(),
            reviewer_session_registry=stale_registry,
        )
        attempt_repository = attempt_repository_type.return_value
        attempt_repository.start.return_value = AdversarialValidationAttempt("attempt-v2", 2)
        attempt_repository.latest_sequence.return_value = 3
        # A newer attempt registered while this validator was running. The
        # stale result must be rejected before reviewer-state persistence or
        # any publication effect.
        head_sha = "abc123456789" + "0" * 28
        prior_body = format_adversarial_validation_comment(AdversarialValidationResult(result="PASS", summary="Historical"), head_sha)
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [{"body": prior_body}]
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": head_sha}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, force_adversarial_validation=True)

        mock_run_validation.assert_called_once()
        attempt_repository.start.assert_called_once_with(100, head_sha)
        attempt_repository.finish.assert_called_once_with("attempt-v2", "PASS")
        attempt_repository.mark_published.assert_not_called()
        assert client.get_pr_comments.return_value == [{"body": prior_body}]
        assert any("Forcing a new adversarial-validation attempt" in action for action in actions)
        mock_merge_pr.assert_not_called()
        stale_registry.save.assert_not_called()
        assert any("newer attempt is already applicable" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_fresh_exhaustion_publishes_exhausted_and_does_not_merge(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        """REQ-001, REQ-004, REQ-010: a fresh EXHAUSTED result is published and never authorizes merge."""
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "abc123456789" + "0" * 28
        retry_epoch = time.time() + 1800
        mock_run_validation.return_value = AdversarialValidationResult(
            result="EXHAUSTED",
            summary="Every otherwise-valid adversarial-validation backend is currently quota/usage exhausted",
            retry_not_before_epoch=retry_epoch,
        )
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_called_once()
        mock_merge_pr.assert_not_called()
        assert any("deferred" in action.lower() for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_exhausted_same_sha_not_due_skips_revalidation(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        """REQ-005, REQ-006: an EXHAUSTED retry must not run before it is due."""
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "abc123456789" + "0" * 28
        future_retry = time.time() + 3600
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [
            {
                "body": format_adversarial_validation_comment(
                    AdversarialValidationResult(result="EXHAUSTED", summary="Every backend is quota exhausted", retry_not_before_epoch=future_retry),
                    head_sha,
                )
            }
        ]
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_not_called()
        mock_merge_pr.assert_not_called()
        assert any("already validated as EXHAUSTED" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.AdversarialValidationAttemptRepository")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_exhausted_same_sha_due_triggers_automatic_retry_without_force(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        attempt_repository_type,
    ):
        """REQ-005, REQ-006, REQ-007, AS-004: a due EXHAUSTED retry runs automatically without --force."""
        from auto_coder.adversarial_validation_attempts import AdversarialValidationAttempt

        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "abc123456789" + "0" * 28
        past_retry = time.time() - 10
        mock_run_validation.return_value = AdversarialValidationResult(result="PASS", summary="Backend capacity recovered")
        attempt_repository = attempt_repository_type.return_value
        attempt_repository.start.return_value = AdversarialValidationAttempt("attempt-retry", 2)
        attempt_repository.latest_sequence.return_value = 2
        attempt_repository.latest_published_sequence.return_value = 2

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [
            {
                "body": format_adversarial_validation_comment(
                    AdversarialValidationResult(result="EXHAUSTED", summary="Every backend is quota exhausted", retry_not_before_epoch=past_retry),
                    head_sha,
                )
            }
        ]
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_called_once()
        # No --force was passed; the due retry ran on its own (REQ-005).
        assert any("due for automatic retry" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.AdversarialValidationAttemptRepository")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_exhausted_retry_superseded_by_newer_attempt_performs_no_publication(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        attempt_repository_type,
    ):
        """REQ-012, AS-008: a newer same-HEAD attempt supersedes a due EXHAUSTED retry."""
        from auto_coder.adversarial_validation_attempts import AdversarialValidationAttempt

        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "abc123456789" + "0" * 28
        past_retry = time.time() - 10
        mock_run_validation.return_value = AdversarialValidationResult(result="PASS", summary="Backend capacity recovered")
        attempt_repository = attempt_repository_type.return_value
        attempt_repository.start.return_value = AdversarialValidationAttempt("attempt-retry", 2)
        # A newer attempt (e.g. a concurrent force/provenance trigger) already
        # registered a higher sequence before this retry's publication check.
        attempt_repository.latest_sequence.return_value = 3

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [
            {
                "body": format_adversarial_validation_comment(
                    AdversarialValidationResult(result="EXHAUSTED", summary="Every backend is quota exhausted", retry_not_before_epoch=past_retry),
                    head_sha,
                )
            }
        ]
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_called_once()
        mock_merge_pr.assert_not_called()
        assert any("newer attempt is already applicable" in action for action in actions)

    @patch("auto_coder.pr_processor.AdversarialValidationAttemptRepository")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_deferred_recovery_rejects_manifest_change_before_registry_save(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        attempt_repository_type,
        review_specifications,
    ):
        from auto_coder.adversarial_validation_attempts import AdversarialValidationAttempt
        from auto_coder.adversarial_validator import build_adversarial_validation_context
        from auto_coder.reviewer_session_registry import RecoveredFileEvidence, ReviewerSession

        class ManifestChangingClient(MagicMock):
            requirement_text = "M2 behavior must be preserved."

            def get_pull_request_metadata_strict(self, repo_name, pr_number):
                return {
                    "number": pr_number,
                    "title": "Deferred recovery",
                    "body": "Fixes #99",
                    "state": "open",
                    "author": {"login": "developer"},
                    "labels": [],
                    "head": {"ref": "feature", "sha": "head-h2"},
                    "base": {"sha": "base-b1"},
                }

            def get_pull_request_head_sha_strict(self, repo_name, pr_number):
                return "head-h2"

            def get_pr_diff_strict(self, repo_name, pr_number):
                return "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-old\n+new\n"

            def get_pr_changed_file_count_strict(self, repo_name, pr_number):
                return 1

            def get_pr_changed_files_strict(self, repo_name, pr_number):
                return [{"filename": "src/a.py", "status": "modified", "sha": "blob-a", "additions": 1, "deletions": 1, "changes": 2, "patch": "@@ -1 +1 @@\n-old\n+new"}]

            def get_issue_strict(self, repo_name, issue_number):
                return {"number": issue_number, "title": "Requirement contract", "body": f"## Requirements\nREQ-001: {self.requirement_text}", "pull_request": None}

            def get_issue_dispatch_snapshot_strict(self, repo_name, issue_number):
                return self.get_issue_strict(repo_name, issue_number)

            def get_parent_issue_details(self, repo_name, issue_number):
                return None

        review_specifications.adopt("owner/repo", 100, 99, "## Requirements\nREQ-001: M2 behavior must be preserved.")
        client = ManifestChangingClient()
        install_pr_history(client, "head-h2")
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": "head-h2"}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        m2_context = build_adversarial_validation_context(
            "owner/repo",
            client.get_pull_request_metadata_strict("owner/repo", 100),
            config,
            client,
            bypass_cache=True,
        )
        assert m2_context.issue_requirements[0].text == "M2 behavior must be preserved."
        registry = MagicMock()
        checkpoint = ReviewerSession(
            repository="owner/repo",
            pr_number=100,
            backend_name="reviewer",
            backend_type="codex",
            model_name="strong",
            session_id="session",
            evidence_head_sha="head-h2",
            evidence_validation_snapshot=m2_context.validation_snapshot,
            recovered_file_evidence=[RecoveredFileEvidence(path="src/a.py", status="RECOVERED")],
        )
        mock_run_validation.return_value = AdversarialValidationResult(
            result="PASS",
            summary="Validated M2",
            reviewer_session_checkpoint=checkpoint,
            reviewer_session_registry=registry,
        )
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        attempt_repository = attempt_repository_type.return_value
        attempt_repository.start.return_value = AdversarialValidationAttempt("attempt-m2", 1)
        attempt_repository.latest_sequence.return_value = 1
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_pull_request.return_value = {"head": {"sha": "head-h2"}}
        review_specifications.adopt("owner/repo", 100, 99, "## Requirements\nREQ-001: M3 changed behavior must be preserved.")

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        registry.save.assert_not_called()
        mock_merge_pr.assert_not_called()
        assert any("validation snapshot changed before durable acceptance" in action for action in actions), list(actions)

    @pytest.mark.usefixtures("merge_specification")
    def test_retained_observations_cross_pr_acceptance_and_provider_restart(self, tmp_path, monkeypatch, dedicated_reviewer_publication):
        """#3039/REQ-006: only admitted scoped progress reaches the next review."""
        from dataclasses import asdict, replace

        from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
        from auto_coder.adversarial_validator import AdversarialValidationContext, IssueRequirement
        from auto_coder.adversarial_validator import run_adversarial_validation as run_real_validation
        from auto_coder.reviewer_session_registry import ReviewerSessionRegistry

        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        requirement = IssueRequirement("#3039/REQ-006", "Retain evidence and outstanding questions.")
        context = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Retain scoped progress",
            pr_diff="diff --git a/a.py b/a.py\n+changed = True",
            all_changed_files=["a.py"],
            issue_context="Issue #3039 requirements",
            issue_requirements=[requirement],
            requirement_manifest_mode="explicit",
            validation_snapshot="snapshot-a",
            requirement_manifest_identity="manifest-a",
        )
        pr_data = {"number": 100, "state": "open", "body": "Fixes #3039", "labels": [], "head": {"ref": "feature", "sha": "head-a"}, "base": {"ref": "main", "sha": "base-a"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = []
        client.get_pull_request.return_value = client.get_pull_request_metadata_strict.return_value = pr_data
        client.get_pull_request_head_sha_strict.side_effect = lambda *_: pr_data["head"]["sha"]
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        state_path = tmp_path / "reviewer-sessions.json"
        attempts = AdversarialValidationAttemptRepository("owner/repo")
        publication = {
            "requirement_id": requirement.requirement_id,
            "requirement_text": requirement.text,
            "scope": "publication recovery",
            "outcome": "ESTABLISHED",
            "evidence": "publication restart passed",
            "evidence_source": "test_publication_restart",
        }
        sibling = {
            **publication,
            "scope": "reservation recovery",
            "outcome": "PARTIAL",
            "evidence": "reservation write inspected",
            "evidence_source": "reservation trace",
            "remaining_question": "Does offer recovery preserve the reservation?",
            "limiting_condition": "offer projection unavailable",
        }

        def review(provider, observations, *, verdict="INCONCLUSIVE", superseded=False):
            # Reopen the store and use a new provider transport on every invocation.
            registry = ReviewerSessionRegistry(state_path)
            before = registry.sessions_for_pr("owner/repo", 100)
            manager = MagicMock()
            manager.get_current_backend_identity.return_value = (provider, "codex", "strong")
            manager._last_session_id = "session-" + provider
            results = []

            def invoke(*args, **kwargs):
                assert kwargs["defer_session_persistence"] is True
                result = run_real_validation(*args, **kwargs, backend_manager=manager, session_registry=registry)
                assert result.reviewer_session_checkpoint is not None
                assert ReviewerSessionRegistry(state_path).sessions_for_pr("owner/repo", 100) == before
                results.append(result)
                return result

            def deliver(*_args, **_kwargs):
                if superseded:
                    # A real later attempt fences this response before durable acceptance.
                    attempts.start(100, pr_data["head"]["sha"])
                return json.dumps(
                    {
                        "result": verdict,
                        "summary": "Scoped progress; reservation recovery remains open.",
                        "requirement_coverage": [{"requirement_id": requirement.requirement_id, "status": "VERIFIED" if verdict == "PASS" else "UNVERIFIED", "evidence": "Current production path inspected."}],
                        "requirement_observations": observations,
                        "findings": [],
                        "test_oracle_gaps": [],
                        "evidence_recovery": [],
                        "decision_critical_evidence_gaps": [{"requirement_id": requirement.requirement_id, "evidence_needed": "Offer recovery trace", "recovery_attempts": ["Trace unavailable"]}] if verdict == "INCONCLUSIVE" else [],
                        "specification_gaps": [],
                        "unexplained_changes": [],
                        "thread_dispositions": [],
                    }
                )

            manager.continue_session.side_effect = deliver

            with patch("auto_coder.pr_processor.run_adversarial_validation", side_effect=invoke), patch("auto_coder.adversarial_validator.run_llm_prompt", side_effect=deliver) as provider_call:
                actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, force_adversarial_validation=True)
            assert len(results) == 1, actions
            provider_call.assert_called_once()
            return results[0], provider_call.call_args.args[0], actions

        def projected(prompt):
            section = prompt.split("ACCEPTED OBSERVATION PROGRESS FROM EARLIER ORDINARY REVIEWS:", 1)[1].lstrip()
            return json.JSONDecoder().raw_decode(section)[0]

        with (
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False),
            patch("auto_coder.pr_processor.isolated_pr_head_worktree", return_value=nullcontext(None)),
            patch("auto_coder.adversarial_validator.build_adversarial_validation_context", side_effect=lambda *_args, **_kwargs: context),
            patch("auto_coder.pr_processor.build_adversarial_validation_context", side_effect=lambda *_args, **_kwargs: context),
            patch("auto_coder.pr_processor._merge_pr") as merge_pr,
        ):
            first, _, actions = review("first", [publication, sibling])
            assert first.result == "INCONCLUSIVE", actions
            original, unresolved, trace = first.requirement_observations
            assert (trace.requirement_id, trace.scope, trace.remaining_question, trace.outcome) == (requirement.requirement_id, "Offer recovery trace", "Offer recovery trace", "UNINSPECTED")
            assert trace.observation_id not in {original.observation_id, unresolved.observation_id}
            assert (trace.assessment_head_sha, trace.assessment_base_sha, trace.assessment_validation_snapshot) == ("head-a", "base-a", "snapshot-a")
            assert (original.requirement_id, original.requirement_text, original.scope, original.outcome, original.evidence, original.evidence_source) == (requirement.requirement_id, requirement.text, publication["scope"], "ESTABLISHED", publication["evidence"], publication["evidence_source"])
            assert (unresolved.scope, unresolved.outcome, unresolved.evidence, unresolved.remaining_question, unresolved.limiting_condition) == (sibling["scope"], "PARTIAL", sibling["evidence"], sibling["remaining_question"], sibling["limiting_condition"])
            assert original.observation_id != unresolved.observation_id
            assert original.evidence_origin_id
            assert (original.observed_head_sha, original.observed_base_sha, original.validation_snapshot, original.requirement_manifest_identity, original.provenance) == ("head-a", "base-a", "snapshot-a", "manifest-a", "first/codex/strong")
            reopened = ReviewerSessionRegistry(state_path).get("owner/repo", 100, "first", "codex", "strong")
            assert reopened is not None
            assert reopened.requirement_observations == [original, unresolved, trace]

            _, prompt, _ = review("duplicate", [publication, sibling])
            assert projected(prompt) == [asdict(original), asdict(unresolved), asdict(trace)]
            conflict = {**publication, "outcome": "VIOLATED", "evidence": "publication restart lost state", "evidence_source": "contrary publication trace"}
            contrary, prompt, _ = review("conflict", [conflict], verdict="PASS")
            assert projected(prompt) == [asdict(original), asdict(unresolved), asdict(trace)]
            assert contrary.result == "INCONCLUSIVE"
            assert contrary.requirement_coverage[0].status == "UNVERIFIED"
            opposing = contrary.requirement_observations[0]
            assert (opposing.observation_id, opposing.evidence_outcome, opposing.evidence) == (original.observation_id, "VIOLATED", conflict["evidence"])

            before = state_path.read_bytes()
            _, _, actions = review("stale", [{**sibling, "evidence": "unaccepted stale evidence"}], superseded=True)
            assert any("newer attempt is already applicable" in action for action in actions), actions
            assert state_path.read_bytes() == before

            pr_data["head"]["sha"], pr_data["base"]["sha"] = "head-b", "base-b"
            context = replace(context, validation_snapshot="snapshot-b")
            carried = {
                **publication,
                "observation_id": original.observation_id,
                "scope_anchor": original.scope_anchor,
                "reuses_prior_evidence": True,
                "evidence_origin_id": original.evidence_origin_id,
                "carry_forward_basis": "Current implementation, tests, runtime/configuration, shared state, ordering and evidence dependencies leave publication recovery unaffected.",
            }
            affected = {**sibling, "evidence": "changed reservation path inspected", "evidence_source": "reservation trace at head-b"}
            changed, prompt, _ = review("changed", [carried, affected])
            assert projected(prompt) == [asdict(original), asdict(unresolved), asdict(trace), asdict(opposing)]
            assert changed.result == "INCONCLUSIVE"
            retained, current_sibling, current_trace = changed.requirement_observations
            assert (current_trace.observation_id, current_trace.remaining_question, current_trace.outcome) == (trace.observation_id, "Offer recovery trace", "UNINSPECTED")
            assert (current_trace.assessment_head_sha, current_trace.assessment_base_sha, current_trace.assessment_validation_snapshot) == ("head-b", "base-b", "snapshot-b")
            assert (retained.evidence_origin_id, retained.observed_head_sha, retained.observed_base_sha, retained.validation_snapshot, retained.requirement_manifest_identity) == (original.evidence_origin_id, "head-a", "base-a", "snapshot-a", "manifest-a")
            assert (retained.assessment_head_sha, retained.assessment_base_sha, retained.assessment_validation_snapshot) == ("head-b", "base-b", "snapshot-b")
            assert current_sibling.outcome == "PARTIAL"
            assert current_sibling.remaining_question == sibling["remaining_question"]
            assert (current_sibling.observed_head_sha, current_sibling.observed_base_sha, current_sibling.validation_snapshot, current_sibling.requirement_manifest_identity) == ("head-b", "base-b", "snapshot-b", "manifest-a")
            assert (retained.evidence, retained.evidence_source, retained.evidence_outcome) == (publication["evidence"], publication["evidence_source"], "ESTABLISHED")
            assert current_sibling.observation_id == unresolved.observation_id
            assert current_sibling.evidence_origin_id != unresolved.evidence_origin_id

            restarted, prompt, _ = review("restarted", [])
            assert restarted.result == "INCONCLUSIVE"
            assert projected(prompt) == [asdict(original), asdict(unresolved), asdict(trace), asdict(opposing), asdict(retained), asdict(current_sibling), asdict(current_trace)]
            assert "unaccepted stale evidence" not in prompt
            merge_pr.assert_not_called()
            assert dedicated_reviewer_publication.call_count == 5

    @pytest.mark.usefixtures("merge_specification")
    def test_real_validator_cannot_eagerly_persist_superseded_gap_closure(self, tmp_path):
        """The owning attempt fence contains real parsing and reviewer storage."""
        from contextlib import nullcontext

        from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
        from auto_coder.adversarial_validator import (
            AdversarialValidationContext,
            IssueRequirement,
            _stable_test_oracle_gap_id,
        )
        from auto_coder.adversarial_validator import run_adversarial_validation as run_real_validation
        from auto_coder.reviewer_session_registry import ReviewerSession, ReviewerSessionRegistry, TestOracleGap

        head_sha = "a" * 40
        boundary = "GridMutation.apply_candidate"
        invariant = "Rejected candidates preserve stored state."
        gap_id = _stable_test_oracle_gap_id("REQ-001", boundary, invariant)
        registry = ReviewerSessionRegistry(tmp_path / "reviewer-sessions.json")
        registry.save(
            ReviewerSession(
                repository="owner/repo",
                pr_number=100,
                backend_name="reviewer",
                backend_type="codex",
                model_name="strong",
                session_id="session-1",
                last_head_sha=head_sha,
                test_oracle_gaps=[
                    TestOracleGap(
                        gap_id=gap_id,
                        requirement_id="REQ-001",
                        authoritative_boundary=boundary,
                        invariant=invariant,
                        status="OPEN",
                    )
                ],
            )
        )
        attempt_repository = AdversarialValidationAttemptRepository("owner/repo", tmp_path / "attempts.json")
        manager = MagicMock()
        manager.get_current_backend_identity.return_value = ("reviewer", "codex", "strong")
        manager._last_session_id = "session-1"

        def register_newer_attempt(*_args, **_kwargs):
            attempt_repository.start(100, head_sha)
            return json.dumps(
                {
                    "result": "PASS",
                    "summary": "The focused regression is present.",
                    "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "Current-head behavior verified."}],
                    "findings": [],
                    "test_oracle_gaps": [
                        {
                            "gap_id": gap_id,
                            "requirement_id": "REQ-001",
                            "authoritative_boundary": boundary,
                            "invariant": invariant,
                            "plausible_incorrect_implementation": "Remove the rejection guard.",
                            "why_tests_still_pass": "Other tests do not invoke this boundary.",
                            "material_consequence": "Invalid state could be persisted.",
                            "focused_regression_scenario": "Invoke the boundary and assert unchanged state.",
                            "anchor_path": "src/grid.py",
                            "discovery_phase": "REREVIEW",
                            "status": "RESOLVED",
                            "resolution_evidence": "The committed test invokes the exact boundary on this head.",
                        }
                    ],
                }
            )

        manager.continue_session.side_effect = register_newer_attempt
        validation_context = AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=100,
            pr_title="Protect grid mutation",
            pr_diff="diff --git a/tests/test_grid.py b/tests/test_grid.py\n+assert unchanged",
            all_changed_files=["tests/test_grid.py"],
            changed_tests=["tests/test_grid.py"],
            issue_context="Issue requires direct regression protection.",
            issue_requirements=[IssueRequirement("REQ-001", "Reject invalid candidates without changing stored state.")],
        )

        def invoke_real_validator(*args, **kwargs):
            return run_real_validation(*args, **kwargs, backend_manager=manager, session_registry=registry)

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": head_sha}}

        with (
            patch("auto_coder.pr_processor.AdversarialValidationAttemptRepository", return_value=attempt_repository),
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False),
            patch("auto_coder.pr_processor.run_adversarial_validation", side_effect=invoke_real_validator),
            patch("auto_coder.pr_processor.isolated_pr_head_worktree", return_value=nullcontext(None)),
            patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=validation_context),
            patch("auto_coder.pr_processor.publish_adversarial_review") as publish_review,
            patch("auto_coder.pr_processor._merge_pr") as merge_pr,
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, force_adversarial_validation=True)

        durable = ReviewerSessionRegistry(registry.path).get("owner/repo", 100, "reviewer", "codex", "strong")
        assert durable is not None
        assert durable.test_oracle_gaps[0].status == "OPEN"
        assert attempt_repository.latest_sequence(100, head_sha) == 2
        assert any("newer attempt is already applicable" in action for action in actions)
        publish_review.assert_not_called()
        merge_pr.assert_not_called()

    @pytest.mark.usefixtures("merge_specification")
    @pytest.mark.parametrize("newer_state", ["PUBLISHED", "TERMINAL", "IN_PROGRESS"])
    def test_thread_disposition_uses_latest_completed_attempt(self, dedicated_reviewer_publication, tmp_path, newer_state):
        from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
        from auto_coder.adversarial_validator import ReviewThreadDisposition
        from auto_coder.pr_processor import ClaimedReviewThreadGateState
        from auto_coder.review_thread_validation import ClaimedReviewThread

        head_sha = "abc123456789" + "0" * 28
        claimed = ClaimedReviewThread(thread_id="thread-t", is_change_provenance=False)
        older_validation = AdversarialValidationResult(
            result="PASS",
            summary="Older result",
            thread_dispositions=[ReviewThreadDisposition(thread_id="thread-t", status="ADDRESSED", rationale="Fixed", evidence="Diff")],
        )
        newer_validation = AdversarialValidationResult(
            result="INCONCLUSIVE",
            summary="Newer result keeps the thread open",
            thread_dispositions=[ReviewThreadDisposition(thread_id="thread-t", status="STILL_VALID", rationale="Still reproducible", evidence="Current head")],
        )
        client = controller_github_mock()
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_pr_review_threads_strict.return_value = []
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": head_sha}}

        attempt_repository = AdversarialValidationAttemptRepository("owner/repo", tmp_path / "attempts.json")

        def finish_newer_attempt(*_args, **_kwargs):
            newer_attempt = attempt_repository.start(100, head_sha)
            newer_validation.attempt_id = newer_attempt.attempt_id
            newer_validation.attempt_sequence = newer_attempt.sequence
            if newer_state != "IN_PROGRESS":
                attempt_repository.finish(newer_attempt.attempt_id, newer_validation.result)
            if newer_state == "PUBLISHED":
                dedicated_reviewer_publication("owner/repo", 100, head_sha, newer_validation)
                attempt_repository.mark_published(newer_attempt.attempt_id)
            return older_validation

        with (
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=ClaimedReviewThreadGateState(claimed=(claimed,))),
            patch("auto_coder.pr_processor.run_adversarial_validation", side_effect=finish_newer_attempt),
            patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
            patch("auto_coder.pr_processor.AdversarialValidationAttemptRepository", return_value=attempt_repository),
            patch("auto_coder.pr_processor.resolve_addressed_review_threads") as resolve_threads,
            patch("auto_coder.pr_processor._merge_pr") as merge_pr,
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, force_adversarial_validation=True)

        if newer_state != "IN_PROGRESS":
            resolve_threads.assert_not_called()
            if newer_state == "PUBLISHED":
                dedicated_reviewer_publication.assert_called_once_with("owner/repo", 100, head_sha, newer_validation)
            else:
                dedicated_reviewer_publication.assert_not_called()
            merge_pr.assert_not_called()
            assert attempt_repository.latest_completed_sequence(100, head_sha) == newer_validation.attempt_sequence
            assert any("Ignored late adversarial-validation attempt" in action for action in actions)
        else:
            resolve_threads.assert_not_called()
            dedicated_reviewer_publication.assert_not_called()
            merge_pr.assert_not_called()
            assert any("Ignored late adversarial-validation attempt" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.recover_pending_adversarial_publications", return_value=ReviewPublicationResult(True, "", ""))
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_same_sha_with_published_needs_fix_skips_llm_and_stays_blocked(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        mock_recover_publications,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "abc123456789" + "0" * 28
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        saved_result = AdversarialValidationResult(
            result="NEEDS_FIX",
            summary="Previously rejected",
            findings=[AdversarialValidationFinding(violated_requirement="Requirement")],
        )
        saved_result.attempt_id = "0123456789abcdef"
        saved_result.attempt_sequence = 7
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [{"body": format_adversarial_validation_comment(saved_result, head_sha)}]
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}

        with (
            patch(
                "auto_coder.pr_processor._replay_saved_nonpass_review",
                return_value=(["Sent saved report"], False),
            ) as replay_saved_review,
            patch("auto_coder.pr_processor._observe_codex_cloud_remediation_activity") as observe_activity,
            patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
            patch("auto_coder.pr_processor._corrective_completion_marker", return_value=None),
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_not_called()
        mock_worktree.assert_not_called()
        mock_merge_pr.assert_not_called()
        mock_recover_publications.assert_called_once_with("owner/repo", 100)
        replay_saved_review.assert_called_once()
        observe_activity.assert_not_called()
        assert "Previously rejected" in replay_saved_review.call_args.args[4]
        assert "<!-- auto-coder-adversarial-validation-attempt:v1:7:0123456789abcdef -->" in replay_saved_review.call_args.args[4]
        assert any("already validated as NEEDS_FIX" in action for action in actions)
        assert any("remains non-pass" in action for action in actions)
        assert "Sent saved report" in actions

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_same_sha_with_published_error_waits_without_new_failure(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "abc123456789" + "0" * 28
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [
            {
                "body": format_adversarial_validation_comment(
                    AdversarialValidationResult(
                        result="ERROR",
                        summary="Malformed validator review anchor",
                        diagnostic_category="schema_error",
                    ),
                    head_sha,
                )
            }
        ]
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}
        status = ProcessedPRResult(pr_data=pr_data)

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, status)

        mock_run_validation.assert_not_called()
        mock_worktree.assert_not_called()
        mock_merge_pr.assert_not_called()
        assert actions.adversarial_validation_error is None
        assert any("awaits a supported revalidation trigger" in action for action in actions)
        assert any("already validated as ERROR" in action for action in actions)
        assert status.error is None
        assert status.outcome is PRProcessingOutcome.DEFERRED
        assert status.retry_not_before is None

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_green_ci_with_adversarial_pass_merges(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        dedicated_reviewer_publication,
    ):
        """When CI is green and adversarial validation passes, PR should be merged."""
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_worktree.return_value.__enter__.return_value = "/tmp/worktree"
        mock_run_validation.return_value = AdversarialValidationResult(
            result="PASS",
            summary="All specifications verified",
            findings=[],
        )

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "abc123456789"}}

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pull_request.return_value = {"head": {"sha": "abc123456789"}}
        with (
            patch("auto_coder.pr_processor._observe_codex_cloud_remediation_activity", return_value={}) as observe_activity,
            patch("auto_coder.pr_processor._record_review_validation_snapshot") as record_snapshot,
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_worktree.assert_called_once_with("owner/repo", 100, "abc123456789")
        mock_run_validation.assert_called_once()
        mock_merge_pr.assert_called_once()
        dedicated_reviewer_publication.assert_called_once_with("owner/repo", 100, "abc123456789", mock_run_validation.return_value, new_effect_authorizer=ANY)
        assert callable(dedicated_reviewer_publication.call_args.kwargs["new_effect_authorizer"])
        observe_activity.assert_called_once()
        assert record_snapshot.call_args.args[2] == {}
        assert "auto-coder-adversarial-validation-attempt" in record_snapshot.call_args.args[1]
        client.add_comment_to_pr.assert_not_called()
        assert any("Adversarial validation passed" in a for a in actions)
        assert any("Published APPROVE adversarial review" in a for a in actions)
        assert any("Successfully merged PR #100" in a for a in actions)

    @pytest.mark.usefixtures("merge_specification")
    @pytest.mark.parametrize("local", [False, True])
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._checkout_pr_branch")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_green_ci_with_adversarial_needs_fix_comments_and_stops(
        self,
        mock_merge_pr,
        mock_checkout,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        dedicated_reviewer_publication,
        local,
        monkeypatch,
    ):
        """A fresh violation is published and delegated once before another pass."""
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_worktree.return_value.__enter__.return_value = "/tmp/worktree"
        result = AdversarialValidationResult(
            result="NEEDS_FIX",
            summary="Found specification violation",
            findings=[AdversarialValidationFinding(violated_requirement="Spec requires idempotency", counterexample="Repeated reachable action duplicates the effect", test_gap="Only one execution was tested", suggested_regression_scenario="Call action twice and verify state")],
        )
        mock_run_validation.return_value = result
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "abc123456789"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        dedicated_reviewer_publication.return_value = ReviewPublicationResult(True, "REQUEST_CHANGES", "")
        if local:
            from auto_coder.local_job_handoff import LocalJobStore
            from auto_coder.pr_correction_job import offer_pr_correction_job
            from auto_coder.pr_processor import resolve_reviewer_app_identity
            from auto_coder.util.gh_cache import PullRequestRoutingMetadata

            pr_data["body"] = "<!-- auto-coder:local-llm -->\nFixes #99"
            pr_data["base"] = {"ref": "main"}
            client.get_pull_request_routing_metadata_strict.return_value = PullRequestRoutingMetadata("https://api.github.com", "owner/repo", 100, "open", pr_data["body"], "owner/repo", "feature-branch", "abc123456789")
            reviewer = resolve_reviewer_app_identity("owner/repo")
            finding_body = format_adversarial_finding_comment(result.findings[0])
            root = ReviewThread(id="finding", comments=[ReviewThreadComment(database_id=1, author_login=reviewer.login, body=finding_body)])

            def publish_finding(repository, number, head, published, **kwargs):
                assert (repository, number, head, published) == ("owner/repo", 100, "abc123456789", result)
                assert published.result == "NEEDS_FIX"
                assert kwargs["new_effect_authorizer"]() == ""
                assert client.get_pr_review_threads_strict.return_value == []
                client.get_pr_review_threads_strict.return_value = [root]
                client.get_pr_reviews_strict.return_value = [{"id": 17, "commit_id": head, "state": "CHANGES_REQUESTED", "user": {"login": reviewer.login}, "body": format_adversarial_validation_comment(published, head)}]
                return ReviewPublicationResult(True, "REQUEST_CHANGES", "")

            dedicated_reviewer_publication.side_effect = publish_finding
            offer = Mock(wraps=offer_pr_correction_job)
            monkeypatch.setattr("auto_coder.pr_correction_job.offer_pr_correction_job", offer)
            monkeypatch.setattr("auto_coder.local_review_repair.select_local_review_repair_candidates", lambda *_: ["codex"])
        from auto_coder.execution_trace import TraceCollector, get_trace_collector

        monkeypatch.setattr(TraceCollector, "_instance", None)
        collector = get_trace_collector()
        with collector.start_execution("owner/repo", "pr", 100, origin="worker"):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})
        mock_worktree.assert_called_once_with("owner/repo", 100, "abc123456789")
        mock_run_validation.assert_called_once()
        mock_checkout.assert_not_called()
        mock_merge_pr.assert_not_called()
        client.add_comment_to_pr.assert_not_called()
        dedicated_reviewer_publication.assert_called_once_with("owner/repo", 100, "abc123456789", result, new_effect_authorizer=ANY)
        assert callable(dedicated_reviewer_publication.call_args.kwargs["new_effect_authorizer"])
        assert any("Adversarial validation failed for PR #100" in action for action in actions)
        if local:
            from auto_coder.durable_repair_allowance import GenerationLifecycleState, RepairAllowanceLedger
            from auto_coder.execution_trace import Outcome
            from tests.test_dashboard_observability import _mounted_detail

            assert any("durable job" in action and "was accepted" in action for action in actions), actions
            offer.assert_called_once()
            request = offer.call_args.args[0]
            (job,) = LocalJobStore().discover_unsettled()
            assert job.upstream_attempt == request.attempt_id
            assert job.provider_entered is False
            published, error = _find_authoritative_adversarial_review(client, "owner/repo", 100, request.head_sha, require_current_nonpass=True, expected_review_id=17)
            assert error is None
            assert published == format_adversarial_validation_comment(result, request.head_sha)
            allowance = RepairAllowanceLedger().get_snapshot("https://api.github.com", "owner/repo", 100)
            (generation,) = allowance.generations
            assert generation.lifecycle_state is GenerationLifecycleState.RESERVED
            assert generation.generation_id == job.owner_generation
            assert generation.covered_blocker_ids == request.feedback_identities
            assert request.feedback_identities == (_review_feedback_identity("owner/repo#100:local:", root, 0),)
            assert finding_body in request.prompt
            assert request.head_sha == "abc123456789"
            events = [event for event in collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=100).events if event.stage_id == "pr.repair-delegation"]
            assert len(events) == 1
            assert events[0].outcome == Outcome.DEFERRED.value
            assert events[0].facts["route_disposition"] == "LOCAL_EXECUTION"
            assert events[0].facts["local_phase"] == "pending"
            with patch("auto_coder.dashboard.ui") as mock_ui:
                diagram = _mounted_detail(mock_ui, "pr", 100)
            assert "repair delegation" in diagram and "deferred" in diagram
            assert any("LOCAL_EXECUTION" in str(call) for call in mock_ui.table.call_args_list)
        else:
            assert any("no local automatic adversarial fix was attempted" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    def test_handle_pr_merge_persists_nonempty_provider_snapshot_for_restart_delivery(self, tmp_path, dedicated_reviewer_publication):
        """The production validation boundary preserves B through publication and restart."""
        task_id = "task_e_real123"
        finding = AdversarialValidationFinding(
            violated_requirement="REQ-003 durable remediation generation",
            counterexample="Completed assistant turn B must remain associated with this accepted validation",
            test_gap="The production publication boundary previously had no nonempty snapshot oracle",
            suggested_regression_scenario="Restart and replay the accepted validation",
        )
        finding_body = format_adversarial_finding_comment(finding)
        review_thread = ReviewThread(
            id="PRRT_nonempty_snapshot",
            comments=[ReviewThreadComment(database_id=2301, body=finding_body)],
        )
        github = controller_github_mock()
        github.get_pr_comments.return_value = []
        github.get_pr_comments_strict = github.get_pr_comments
        github.get_authenticated_user_login.return_value = "controller"
        github.get_pr_review_threads_strict.return_value = [review_thread]
        result = AdversarialValidationResult(result="NEEDS_FIX", summary="Correction B remains incomplete", findings=[finding])
        config = MagicMock(quota_selection_strategy="surplus")
        config.get_backend_config.return_value = None
        with patch("auto_coder.codex_cloud_client.get_llm_config", return_value=config):
            backend = CodexCloudClient(repo_name="owner/repo")
        backend.wham_client = CodexWhamClient()
        backend.wham_client._get_headers = MagicMock(return_value={"authorization": "Bearer test"})
        turns = [
            {"id": f"{task_id}~assttrn_A", "role": "assistant", "turn_status": "completed", "created_at": "1", "parent": None},
        ]
        get_response = MagicMock(status_code=200)
        get_response.json.side_effect = lambda: list(turns)
        post_response = MagicMock(status_code=200)
        post_response.json.return_value = {}
        delivery_path = tmp_path / "deliveries.json"
        followup_path = tmp_path / "followups.json"
        head_sha = "abc123456789" + "0" * 28
        pr_data = {
            "number": 100,
            "body": "Closes #99",
            "labels": [],
            "head": {"ref": "repair", "sha": head_sha},
            "base": {"ref": "main"},
        }
        initial_report = f"{finding_body}\n\n<!-- auto-coder-adversarial-validation-attempt:v1:1:aaaa -->"

        with (
            patch("auto_coder.cloud_manager.CloudManager.get_binding", return_value=CloudTaskBinding("codex-cloud", task_id)),
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=backend),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
            patch("httpx.get", return_value=get_response),
            patch("httpx.post", return_value=post_response) as post,
        ):
            _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, head_sha, initial_report, github, [finding_body])
            assert post.call_count == 1
            accepted_input = post.call_args.kwargs["json"]["input_items"]
            turns[:0] = [
                {"id": f"{task_id}~assttrn_B", "role": "assistant", "turn_status": "completed", "created_at": "3", "parent": f"{task_id}~user_B"},
                {"id": f"{task_id}~user_B", "role": "user", "turn_status": "completed", "created_at": "2", "parent": f"{task_id}~assttrn_A", "input_items": accepted_input},
            ]
            with (
                patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
                patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
                patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
                patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False),
                patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=ClaimedReviewThreadGateState()),
                patch("auto_coder.pr_processor.run_adversarial_validation", return_value=result),
                patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
                patch("auto_coder.pr_processor._merge_pr"),
            ):
                automation_config = AutomationConfig()
                automation_config.AUTO_MERGE = True
                automation_config.ENABLE_ADVERSARIAL_VALIDATION = True
                actions = _handle_pr_merge(github, "owner/repo", pr_data, automation_config, {})

        assert any("Sent adversarial NEEDS_FIX report" in action for action in actions)
        accepted_report = format_adversarial_validation_comment(result, head_sha)
        persisted = json.loads(delivery_path.read_text(encoding="utf-8"))
        snapshot = persisted["validation_snapshots"][_adversarial_validation_snapshot_identity(accepted_report)]
        expected_generation = hashlib.sha256(f"{task_id}\ncompleted_assistant_turn:{task_id}~assttrn_B".encode("utf-8")).hexdigest()
        assert len(snapshot) == 1
        assert next(iter(snapshot.values())) == expected_generation
        assert expected_generation in persisted["validation_generations"].values()

        with patch("auto_coder.codex_cloud_client.get_llm_config", return_value=config):
            restarted = CodexCloudClient(repo_name="owner/repo")
        restarted.wham_client = backend.wham_client
        with (
            patch("auto_coder.cloud_manager.CloudManager.get_binding", return_value=CloudTaskBinding("codex-cloud", task_id)),
            patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=restarted),
            patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=delivery_path),
            patch("auto_coder.codex_cloud_client._codex_followup_state_path", return_value=followup_path),
            patch("httpx.get", return_value=get_response),
            patch("httpx.post") as replay_post,
        ):
            replay = _send_adversarial_validation_feedback_to_cloud_task("owner/repo", pr_data, head_sha, accepted_report, github, [finding_body])

        assert "all actionable feedback was already delivered" in replay[0]
        assert post.call_count == 2
        replay_post.assert_not_called()

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_green_ci_with_adversarial_blocked_fails_closed_without_merging(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        dedicated_reviewer_publication,
    ):
        """When validation produces a BLOCKED or INCONCLUSIVE status, merge must be blocked (fail-closed)."""
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_worktree.return_value.__enter__.return_value = "/tmp/worktree"
        mock_run_validation.return_value = AdversarialValidationResult(
            result="BLOCKED",
            summary="Oracle acquisition failed",
            findings=[],
        )

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "abc123456789"}}

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_worktree.assert_called_once_with("owner/repo", 100, "abc123456789")
        mock_run_validation.assert_called_once()
        mock_merge_pr.assert_not_called()
        client.add_comment_to_pr.assert_not_called()
        dedicated_reviewer_publication.assert_called_once_with("owner/repo", 100, "abc123456789", mock_run_validation.return_value, new_effect_authorizer=ANY)
        assert callable(dedicated_reviewer_publication.call_args.kwargs["new_effect_authorizer"])
        assert any("Adversarial validation blocked PR #100" in a for a in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_validation_execution_error_comment_excludes_exception_event_stream(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        dedicated_reviewer_publication,
    ):
        raw_stream = '{"type":"thread.started"}\n{"type":"item.completed","item":{"text":"noise"}}'
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_worktree.return_value.__enter__.side_effect = RuntimeError(raw_stream)
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "abc123456789"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        status = ProcessedPRResult(pr_data=pr_data)

        dedicated_reviewer_publication.return_value = ReviewPublicationResult(False, "COMMENT", "reviewer App unavailable")
        with patch(
            "auto_coder.pr_processor._reconcile_failed_adversarial_publication",
            return_value=(False, "diagnostic not found"),
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, status)

        mock_run_validation.assert_not_called()
        mock_merge_pr.assert_not_called()
        client.add_comment_to_pr.assert_not_called()
        published_result = dedicated_reviewer_publication.call_args.args[3]
        comment = format_adversarial_validation_comment(published_result, "abc123456789")
        assert "adversarial validation: ERROR" in comment
        assert "validation_execution_error" in comment
        assert "RuntimeError" in comment
        assert '"type":"thread.started"' not in comment
        assert actions.adversarial_validation_error == "Adversarial validation execution failed; see the structured interaction log for details"
        assert any("Adversarial review publication blocked PR #100" in action for action in actions)
        assert not any("Published COMMENT adversarial review" in action for action in actions)
        assert status.error == raw_stream
        assert status.outcome is PRProcessingOutcome.FAILED

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_disabled_adversarial_validation_merges_directly(
        self,
        mock_merge_pr,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        """When adversarial validation is disabled via config, merge proceeds without validation."""
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = False
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "abc123456789"}}

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pull_request.return_value = {"head": {"sha": "abc123456789"}}
        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_not_called()
        mock_merge_pr.assert_called_once()
        client.add_comment_to_pr.assert_not_called()
        assert any("Successfully merged PR #100" in a for a in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_inconclusive_with_findings_blocks_merge(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        """INCONCLUSIVE with findings must block merge."""
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_worktree.return_value.__enter__.return_value = "/tmp/worktree"
        mock_run_validation.return_value = AdversarialValidationResult(
            result="INCONCLUSIVE",
            summary="Uncertain about behavior",
            findings=[
                AdversarialValidationFinding(
                    violated_requirement="Suspected invariant",
                    counterexample="Given state S, might fail",
                )
            ],
        )

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "abc123456789"}}

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_worktree.assert_called_once_with("owner/repo", 100, "abc123456789")
        mock_run_validation.assert_called_once()
        mock_merge_pr.assert_not_called()
        assert any("Adversarial validation blocked PR #100" in a for a in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_remote_head_sha_change_aborts_merge(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        """When remote head SHA changes between CI/validation and merge, merge must be aborted."""
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_worktree.return_value.__enter__.return_value = "/tmp/worktree"
        mock_run_validation.return_value = AdversarialValidationResult(
            result="PASS",
            summary="All specifications verified",
            findings=[],
        )

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "abc123456789"}}

        # Remote PR now has a newer commit "def987654321" pushed
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pull_request.return_value = {"head": {"sha": "def987654321"}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_worktree.assert_called_once_with("owner/repo", 100, "abc123456789")
        mock_run_validation.assert_called_once()
        mock_merge_pr.assert_not_called()
        assert any("head SHA changed" in a for a in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_remote_head_sha_verification_failure_fails_closed(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        """When get_pull_request fails during post-validation remote head check, merge must fail closed (aborted)."""
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_worktree.return_value.__enter__.return_value = "/tmp/worktree"
        mock_run_validation.return_value = AdversarialValidationResult(
            result="PASS",
            summary="All specifications verified",
            findings=[],
        )

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "abc123456789"}}

        # Remote verification API throws an exception
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pull_request.side_effect = RuntimeError("GitHub API rate limited")

        status = ProcessedPRResult(pr_data=pr_data)
        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, status)

        mock_worktree.assert_called_once_with("owner/repo", 100, "abc123456789")
        mock_run_validation.assert_called_once()
        mock_merge_pr.assert_not_called()
        assert status.error == "GitHub API rate limited"
        assert status.outcome is PRProcessingOutcome.FAILED
        assert actions[-1] == "Failed to verify remote head SHA for PR #100: GitHub API rate limited; merge aborted."

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    def test_ci_status_retrieval_error_is_structured_failure(
        self,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        """A status API failure is internal, unlike an expected pending-check gate."""
        mock_checks.side_effect = authoritative_ci_status(error="GitHub API unavailable")
        config = AutomationConfig()
        pr_data = {"number": 77, "head": {"ref": "feature-77", "sha": "abc123"}, "labels": []}
        status = ProcessedPRResult(pr_data=pr_data)
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, status)

        assert actions == ["Could not determine CI status for PR #77: GitHub API unavailable"]
        assert status.error == "GitHub API unavailable"
        assert status.outcome is PRProcessingOutcome.FAILED

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1]))
    @patch("auto_coder.pr_processor._get_claimed_review_thread_state")
    def test_review_thread_lookup_error_is_structured_failure(
        self,
        mock_claimed_state,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        """A failed gate lookup is internal, unlike a successfully detected gate."""
        mock_claimed_state.return_value = ClaimedReviewThreadGateState(lookup_error="GraphQL Network Error")
        config = AutomationConfig()
        config.AUTO_MERGE = True
        pr_data = {"number": 78, "head": {"ref": "feature-78", "sha": "abc123"}, "labels": []}
        status = ProcessedPRResult(pr_data=pr_data)

        actions = _handle_pr_merge(controller_github_mock(), "owner/repo", pr_data, config, {}, status)

        assert actions == [
            "All GitHub Actions checks passed for PR #78",
            "Skipping merge for PR #78 because review threads could not be checked: GraphQL Network Error",
        ]
        assert status.error == "GraphQL Network Error"
        assert status.outcome is PRProcessingOutcome.FAILED

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_missing_head_sha_blocks_adversarial_validation_fail_closed(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        """When pr_data is missing head.sha, validation and merge must fail closed without running against ambient workspace."""
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        # Missing sha in head dictionary
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch"}}

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_worktree.assert_not_called()
        mock_run_validation.assert_not_called()
        mock_merge_pr.assert_not_called()
        assert any("current-head CI evidence is unavailable or incomplete" in a for a in actions)

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_handle_pr_merge_passes_expected_head_sha_to_merge_pr(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        """_handle_pr_merge must forward expected_head_sha to _merge_pr for atomic precondition enforcement."""
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_worktree.return_value.__enter__.return_value = "/tmp/worktree"
        mock_run_validation.return_value = AdversarialValidationResult(
            result="PASS",
            summary="All specifications verified",
            findings=[],
        )

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "abc123456789"}}

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pull_request.return_value = {"head": {"sha": "abc123456789"}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_merge_pr.assert_called_once_with(
            "owner/repo",
            100,
            {},
            config,
            github_client=client,
            expected_head_sha="abc123456789",
            route_disposition=ANY,
        )
        assert any("Successfully merged PR #100" in a for a in actions)

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_issue_less_pr_skips_validation_and_continues_merge(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "maintenance123"
        pr_data = {"number": 100, "body": "Periodic documentation refresh", "labels": [], "head": {"ref": "docs-refresh", "sha": head_sha}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_not_called()
        mock_worktree.assert_not_called()
        client.get_pr_comments.assert_not_called()
        client.add_comment_to_pr.assert_not_called()
        mock_merge_pr.assert_called_once()
        assert any("no linked Issue specification oracle" in action for action in actions)
        assert not any("BLOCKED" in action for action in actions)

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_independent_pr_reference_requires_no_historical_issue_lookup(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        pr_data = {"number": 100, "body": "Fixes #42", "labels": [], "head": {"ref": "feature-branch", "sha": "current-head"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_issue.return_value = None
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_not_called()
        mock_worktree.assert_not_called()
        client.get_issue.assert_not_called()
        assert not any("Could not verify adversarial-validation eligibility" in action for action in actions)
        assert any("no linked Issue specification oracle" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_in_progress_codex_review_waits_without_validation_or_merge(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "current2"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [codex_review_summary("👀 **In progress**")]
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True

        status = ProcessedPRResult(pr_data=pr_data)
        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, status)

        mock_run_validation.assert_not_called()
        mock_worktree.assert_not_called()
        mock_merge_pr.assert_not_called()
        assert any("Waiting for Codex GitHub review to complete" in action for action in actions)
        assert status.error is None
        assert status.outcome is PRProcessingOutcome.DEFERRED

    @pytest.mark.usefixtures("codex_review_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1]))
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor._get_codex_review_state", return_value=CodexReviewState(lookup_error="comments API unavailable"))
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_codex_review_state_lookup_error_is_structured_failure(
        self,
        mock_merge_pr,
        mock_run_validation,
        mock_codex_review,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        pr_data = {"number": 90, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "current2"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        status = ProcessedPRResult(pr_data=pr_data)

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, status)

        mock_run_validation.assert_not_called()
        mock_merge_pr.assert_not_called()
        assert actions[-1] == "Could not determine Codex review state for PR #90: comments API unavailable; validation not started"
        assert status.error == "comments API unavailable"
        assert status.outcome is PRProcessingOutcome.FAILED

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1]))
    @patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=ClaimedReviewThreadGateState())
    @patch(
        "auto_coder.pr_processor._get_adversarial_validation_eligibility",
        return_value=AdversarialValidationEligibility(issue_numbers=(99,)),
    )
    @patch("auto_coder.pr_processor._get_codex_review_state", return_value=CodexReviewState())
    @patch(
        "auto_coder.pr_processor._get_published_adversarial_validation_status",
        return_value=(None, "reviews API unavailable"),
    )
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_published_validation_status_lookup_error_is_structured_failure(
        self,
        mock_merge_pr,
        mock_run_validation,
        mock_published_status,
        mock_codex_review,
        mock_eligibility,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        pr_data = {"number": 91, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "current3"}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        status = ProcessedPRResult(pr_data=pr_data)

        actions = _handle_pr_merge(controller_github_mock(), "owner/repo", pr_data, config, {}, status)

        mock_run_validation.assert_not_called()
        mock_merge_pr.assert_not_called()
        assert actions[-1] == "Could not check prior adversarial validation for PR #91: reviews API unavailable; validation not started"
        assert status.error == "reviews API unavailable"
        assert status.outcome is PRProcessingOutcome.FAILED

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", side_effect=[False, True])
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_codex_completion_rechecks_threads_before_validation(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": "current2"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_issue.return_value = {"number": 99, "title": "Specification"}
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [codex_review_summary("✅ **Completed**")]
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert mock_threads.call_count == 2
        mock_run_validation.assert_not_called()
        mock_worktree.assert_not_called()
        mock_merge_pr.assert_not_called()
        assert any("Codex review completed" in action and "unresolved review threads" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_completed_codex_review_of_old_sha_validates_current_head(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_run_validation.return_value = AdversarialValidationResult(result="PASS", summary="Current head satisfies the Issue")
        current_sha = "current-head-h2"
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": current_sha}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [codex_review_summary("✅ **Completed**", reviewed_sha="old-head-h1")]
        client.get_pull_request.return_value = {"head": {"sha": current_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True

        _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_worktree.assert_called_once_with("owner/repo", 100, current_sha)
        mock_run_validation.assert_called_once_with(
            "owner/repo",
            pr_data,
            config,
            github_client=client,
            claimed_review_threads_section="(No claimed-addressed review threads for this run.)",
            claimed_review_threads=(),
            execution_cwd=mock_worktree.return_value.__enter__.return_value,
            defer_session_persistence=True,
            ci_status=ANY,
            read_initial_ci_status=ANY,
            refresh_ci_status=ANY,
            closure_input=None,
            followup=ANY,
        )
        channel = mock_run_validation.call_args.kwargs["followup"]
        registered = channel.attempts.get(channel.attempt_id)
        assert channel.attempts.repo_name == "owner/repo"
        assert (registered.pr_number, registered.head_sha) == (100, current_sha)
        mock_merge_pr.assert_called_once()

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_new_nonpassing_ci_observation_after_validation_blocks_merge(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        calls = 0

        def ci_status(*args, **kwargs):
            nonlocal calls
            calls += 1
            configured = authoritative_ci_status(success=calls == 1, ids=[10], in_progress=calls > 1)
            return configured(*args, **kwargs)

        mock_checks.side_effect = ci_status

        def validation_with_refresh(*args, **kwargs):
            accepted = kwargs["refresh_ci_status"]()
            assert accepted.success is False and accepted.in_progress is True
            return AdversarialValidationResult(result="PASS", summary="Dynamic evidence passed")

        mock_run_validation.side_effect = validation_with_refresh
        head_sha = "current-head-h2"
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [codex_review_summary("✅ **Completed**", reviewed_sha="old-head-h1")]
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert mock_checks.call_count == 3
        mock_merge_pr.assert_not_called()
        assert any("post-validation CI refresh checks are pending" in action for action in actions)

    @pytest.mark.parametrize("replacement", ["pending", "green", "invalidated"])
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation", return_value=AdversarialValidationResult(result="PASS", summary="Passed"))
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_webhook_fence_after_green_final_refresh_forces_new_ci_gate(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        replacement,
    ):
        class Actions:
            def list_workflow_runs_for_repo(self, owner, repo, **kwargs):
                return {
                    "workflow_runs": [
                        {
                            "id": 10,
                            "workflow_id": 1,
                            "run_attempt": 1,
                            "head_sha": "current-head",
                            "status": "completed",
                            "conclusion": "success",
                            "path": ".github/workflows/pr-tests.yml",
                        }
                    ]
                }

        class Checks:
            def list_for_ref(self, owner, repo, **kwargs):
                return {"check_runs": []}

        api = SimpleNamespace(actions=Actions(), checks=Checks())
        green = GitHubActionsStatusResult(success=True, ids=[10])
        pending = GitHubActionsStatusResult(success=False, ids=[10, 11], in_progress=True)
        calls = 0

        def ci_status(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return authoritative_ci_status(success=True, ids=[10])(*args, **kwargs)
            if calls == 2 or replacement != "pending":
                snapshot = observe_ci(api, "credential", "owner/repo", 100, "current-head")
                if calls == 3 and replacement == "invalidated":
                    fence_active_ci_observations("second accepted CI delivery")
                return GitHubActionsStatusResult(success=True, ids=[10], observation=snapshot)
            return pending

        mock_checks.side_effect = ci_status
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": "current-head"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [codex_review_summary("✅ **Completed**", reviewed_sha="old-head")]

        def head_read(*args, **kwargs):
            fence_active_ci_observations("accepted workflow_run in_progress delivery")
            return {"head": {"sha": "current-head"}}

        client.get_pull_request.side_effect = head_read
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert calls == 3
        if replacement == "green":
            mock_merge_pr.assert_called_once()
            assert "Successfully merged PR #100" in actions
        else:
            mock_merge_pr.assert_not_called()
            reason = "final CI authority refresh checks are pending" if replacement == "pending" else "CI authority was invalidated repeatedly"
            assert any(reason in action for action in actions)

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation", return_value=AdversarialValidationResult(result="PASS", summary="Passed"))
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_ci_delivery_cannot_be_accepted_between_authority_check_and_merge_mutation(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        class Actions:
            def list_workflow_runs_for_repo(self, owner, repo, **kwargs):
                return {
                    "workflow_runs": [
                        {
                            "id": 10,
                            "workflow_id": 1,
                            "run_attempt": 1,
                            "head_sha": "current-head",
                            "status": "completed",
                            "conclusion": "success",
                            "path": ".github/workflows/pr-tests.yml",
                        }
                    ]
                }

        class Checks:
            def list_for_ref(self, owner, repo, **kwargs):
                return {"check_runs": []}

        api = SimpleNamespace(actions=Actions(), checks=Checks())
        green = GitHubActionsStatusResult(success=True, ids=[10])
        accepted = Event()
        delivery_started = Event()
        delivery_thread = None

        def ci_status(*args, **kwargs):
            if mock_checks.call_count == 1:
                return authoritative_ci_status(success=True, ids=[10])(*args, **kwargs)
            snapshot = observe_ci(api, "credential", "owner/repo", 100, "current-head")
            return GitHubActionsStatusResult(success=True, ids=[10], observation=snapshot)

        mock_checks.side_effect = ci_status

        def merge_side_effect(*args, **kwargs):
            nonlocal delivery_thread

            def accept_delivery():
                delivery_started.set()
                accept_and_fence_ci_delivery(lambda: accepted.set() or True, "webhook:workflow_run")

            delivery_thread = Thread(target=accept_delivery)
            delivery_thread.start()
            assert delivery_started.wait(1)
            assert not accepted.wait(0.1)
            return True

        mock_merge_pr.side_effect = merge_side_effect
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": "current-head"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [codex_review_summary("✅ **Completed**", reviewed_sha="old-head")]
        client.get_pull_request.return_value = {"head": {"sha": "current-head"}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})
        assert delivery_thread is not None
        delivery_thread.join(1)

        assert accepted.is_set()
        mock_merge_pr.assert_called_once()
        assert any("Successfully merged PR #100" in action for action in actions)


class TestAtomicMergeSHAPrecondition:
    """Test atomic SHA precondition enforcement in _merge_pr."""

    # Import the adapter before patching the factory it binds at module load.
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.pr_processor._close_linked_issues")
    def test_merge_pr_supplies_sha_precondition_to_github_api(
        self,
        mock_close_issues,
        mock_get_ghapi_adapter,
        mock_get_ghapi,
        mock_threads,
        tmp_path,
    ):
        """When expected_head_sha is provided, pulls.merge must receive sha=<expected_head_sha>."""
        from auto_coder.merge_operation_state import MergeOperationStore
        from auto_coder.pr_processor import _merge_pr

        mock_api = MagicMock()
        mock_api.pulls.get.return_value = {"number": 100, "body": "<!-- auto-coder:local-llm -->", "user": {"login": "developer"}}
        mock_api.pulls.merge.return_value = {"merged": True, "sha": "mergedsha"}
        mock_get_ghapi.return_value = mock_api
        mock_get_ghapi_adapter.return_value = mock_api

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.token = "fake-token"

        config = AutomationConfig()
        config.MERGE_METHOD = "--squash"

        store = MergeOperationStore(db_path=tmp_path / "merge_ops.db")
        with patch("auto_coder.merge_operation_state.get_merge_operation_store", return_value=store):
            result = _merge_pr(
                repo_name="owner/repo",
                pr_number=100,
                analysis={},
                config=config,
                github_client=client,
                expected_head_sha="abc123456789",
            )

        assert result is True
        mock_api.pulls.merge.assert_called_once_with(
            "owner",
            "repo",
            100,
            merge_method="squash",
            sha="abc123456789",
        )
        mock_close_issues.assert_called_once_with("owner/repo", 100, client, confirmed_merge_commit_sha="mergedsha")

    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.merge_operation_adapter.get_ghapi_client")
    @patch("auto_coder.util.gh_cache.get_ghapi_client")
    @patch("auto_coder.pr_processor._get_allowed_merge_methods", return_value=["--squash", "--merge"])
    @patch("auto_coder.pr_processor._close_linked_issues")
    def test_merge_pr_fails_when_github_api_rejects_sha_precondition(
        self,
        mock_close_issues,
        mock_get_allowed,
        mock_get_ghapi,
        mock_get_ghapi_adapter,
        mock_threads,
        tmp_path,
    ):
        """When GitHub API rejects merge due to SHA mismatch (409 Conflict), merge returns False."""
        from auto_coder.merge_operation_state import MergeOperationStore
        from auto_coder.pr_processor import _merge_pr
        from auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, GitHubRequestContext, GitHubRequestError, GitHubRequestOutcome, GitHubResponseMetadata, RequestProvenance

        mock_api = MagicMock()
        mock_api.pulls.get.return_value = {"number": 100, "body": "<!-- auto-coder:local-llm -->", "user": {"login": "developer"}, "mergeable": True}
        # GitHub returns HTTP 409 Conflict when head branch was modified: a
        # synchronous merge PUT 409 means the expected head no longer
        # matches, so the operation is superseded rather than confirmed
        # rejected (REQ-006) -- either way the merge never succeeds.
        context = GitHubRequestContext(operation_id="op", attempt_id="attempt", subsystem="test", api_origin="https://api.github.com", method="PUT", kind="mutation", endpoint_template="/pulls/{n}/merge")
        outcome = GitHubRequestOutcome(
            context=context, status=409, classification=GitHubApiOutcome.REMOTE_ERROR, provenance=RequestProvenance.NETWORK, delivery=DeliveryCertainty.HTTP_RESPONSE_RECEIVED, metadata=GitHubResponseMetadata(), elapsed_ms=1.0, message="Head branch was modified. Review and try the merge again."
        )
        mock_api.pulls.merge.side_effect = GitHubRequestError(outcome)
        mock_get_ghapi.return_value = mock_api
        mock_get_ghapi_adapter.return_value = mock_api

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.token = "fake-token"

        config = AutomationConfig()
        config.MERGE_METHOD = "--squash"

        store = MergeOperationStore(db_path=tmp_path / "merge_ops.db")
        with patch("auto_coder.merge_operation_state.get_merge_operation_store", return_value=store):
            result = _merge_pr(
                repo_name="owner/repo",
                pr_number=100,
                analysis={},
                config=config,
                github_client=client,
                expected_head_sha="abc123456789",
            )

        assert result is False
        mock_api.pulls.merge.assert_called_once()
        mock_close_issues.assert_not_called()


class TestMaxAdversarialValidationsGating:
    """Tests for MAX_ADVERSARIAL_VALIDATIONS limit enforcement."""

    @pytest.fixture(autouse=True)
    def dedicated_reviewer_publication(self):
        """Keep flow tests focused while requiring successful App publication."""
        with patch(
            "auto_coder.pr_processor.publish_adversarial_review",
            return_value=ReviewPublicationResult(True, "APPROVE", ""),
        ) as publisher:
            yield publisher

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_max_adversarial_validations_zero_skips_validation_and_merges_green_pr(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "abc123456789" + "0" * 28
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        config.MAX_ADVERSARIAL_VALIDATIONS = 0

        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_not_called()
        mock_worktree.assert_not_called()
        mock_merge_pr.assert_called_once()
        assert any("reached maximum adversarial review limit (0)" in action for action in actions)
        assert any("Successfully merged PR #100" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_max_adversarial_validations_reached_with_prior_comments_skips_and_merges(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "newcommit1234"
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [
            {"body": "<!-- auto-coder-adversarial-validation:v4:oldsha1 -->\n## ❌ Auto-Coder adversarial validation: NEEDS_FIX"},
            {"body": "<!-- auto-coder-adversarial-validation:v4:oldsha2 -->\n## ❌ Auto-Coder adversarial validation: NEEDS_FIX"},
        ]
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        config.MAX_ADVERSARIAL_VALIDATIONS = 2

        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_not_called()
        mock_worktree.assert_not_called()
        mock_merge_pr.assert_called_once()
        assert any("reached maximum adversarial review limit (2)" in action for action in actions)
        assert any("Successfully merged PR #100" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    @pytest.mark.parametrize("old_verdict", ["NEEDS_FIX", "ERROR"])
    def test_max_adversarial_validations_not_reached_executes_validation(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
        old_verdict,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_worktree.return_value.__enter__.return_value = "/tmp/worktree"
        mock_run_validation.return_value = AdversarialValidationResult(
            result="PASS",
            summary="All specifications verified",
            findings=[],
        )

        head_sha = "newcommit1234"
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [
            {"body": f"<!-- auto-coder-adversarial-validation:v4:oldsha1 -->\n## ❌ Auto-Coder adversarial validation: {old_verdict}"},
        ]
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        config.MAX_ADVERSARIAL_VALIDATIONS = 2

        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_called_once()
        mock_worktree.assert_called_once()
        mock_merge_pr.assert_called_once()
        assert any("Adversarial validation passed" in action for action in actions)
        assert any("Successfully merged PR #100" in action for action in actions)

    @pytest.mark.usefixtures("merge_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False)
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr", return_value=True)
    def test_max_adversarial_validations_reached_with_needs_fix_on_current_sha_merges_green_pr(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_run_validation,
        mock_threads,
        mock_checks,
        mock_mergeable,
        mock_exit_in_progress,
    ):
        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        head_sha = "abc123456789" + "0" * 28
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pr_comments.return_value = client.get_pr_comments_strict.return_value = [
            {"body": f"<!-- auto-coder-adversarial-validation:v4:{head_sha} -->\n## ❌ Auto-Coder adversarial validation: NEEDS_FIX"},
        ]
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        config.MAX_ADVERSARIAL_VALIDATIONS = 1

        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-branch", "sha": head_sha}}

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        mock_run_validation.assert_not_called()
        mock_worktree.assert_not_called()
        mock_merge_pr.assert_called_once()
        assert any("reached maximum adversarial review limit (1)" in action for action in actions)
        assert any("Successfully merged PR #100" in action for action in actions)


class TestClaimedReviewThreadValidationFlow:
    """Production-flow coverage for independently adjudicated review threads."""

    @pytest.mark.parametrize("heading", ["### Auto-Coder adversarial finding", "### Auto-Coder material test-oracle gap"])
    @pytest.mark.parametrize(
        ("author_login", "reviewer_login"),
        [
            ("auto-coder-reviewer", "auto-coder-reviewer[bot]"),
            ("auto-coder-reviewer[bot]", "auto-coder-reviewer"),
            ("Auto-Coder-Reviewer", "auto-coder-reviewer[BOT]"),
        ],
    )
    def test_allow_older_head_adversarial_threads_matches_slug_and_bot_suffix(self, heading, author_login, reviewer_login):
        from auto_coder.pr_processor import ClaimedReviewThreadGateState, _allow_older_head_adversarial_threads

        thread = ReviewThread(
            id="thread-old-finding",
            is_resolved=False,
            comments=[
                ReviewThreadComment(
                    database_id=17,
                    body=f"{heading}\n\n`REQ-001`: validate the new head",
                    author_login=author_login,
                    author_id=322638342,
                )
            ],
        )
        initial_state = ClaimedReviewThreadGateState(
            claimed=(),
            unresolved=(thread,),
            blocking_unresolved=(thread,),
            has_blocking_unresolved=True,
        )
        new_state = _allow_older_head_adversarial_threads(initial_state, reviewer_login)

        assert new_state.has_blocking_unresolved is False
        assert len(new_state.blocking_unresolved) == 0
        assert len(new_state.claimed) == 1
        assert new_state.claimed[0].thread_id == "thread-old-finding"
        assert new_state.claimed[0].revalidation_after_head_change is True
        assert new_state.claimed[0].root_author_login == author_login
        assert new_state.claimed[0].root_comment_database_id == 17
        assert new_state.claimed[0].original_finding == thread.comments[0].body
        assert new_state.unresolved == (thread,)
        assert thread.is_resolved is False

    @pytest.mark.parametrize("forced", [False, True])
    @pytest.mark.parametrize("heading", ["### Auto-Coder adversarial finding", "### Auto-Coder material test-oracle gap"])
    def test_allow_older_head_adversarial_threads_matches_heading_after_leading_whitespace(self, heading, forced):
        """Issue #2106 REQ-003: the recognized root headings match "at the
        beginning of the root after leading whitespace", exactly like the
        sibling eligibility checks (``is_authoritative_adversarial_thread``,
        ``_filter_unresolved_review_threads_for_disabled_validator``)."""
        from auto_coder.pr_processor import ClaimedReviewThreadGateState, _allow_older_head_adversarial_threads

        reviewer_login = "auto-coder-reviewer"
        thread = ReviewThread(
            id="thread-whitespace-prefixed",
            is_resolved=False,
            comments=[
                ReviewThreadComment(
                    database_id=17,
                    body=f"  \n{heading}\n\n`REQ-001`: still broken",
                    author_login=reviewer_login,
                    author_id=1,
                )
            ],
        )
        initial_state = ClaimedReviewThreadGateState(
            unresolved=(thread,),
            blocking_unresolved=(thread,),
            has_blocking_unresolved=True,
        )

        new_state = _allow_older_head_adversarial_threads(initial_state, reviewer_login, forced=forced)

        assert new_state.has_blocking_unresolved is False
        assert len(new_state.claimed) == 1
        assert new_state.claimed[0].thread_id == "thread-whitespace-prefixed"
        assert new_state.claimed[0].revalidation_forced is forced
        assert new_state.claimed[0].revalidation_after_head_change is not forced

    @pytest.mark.parametrize(
        ("author_login", "body", "truncated", "has_root"),
        [
            ("someone-else[bot]", "### Auto-Coder adversarial finding", False, True),
            ("", "### Auto-Coder adversarial finding", False, True),
            ("auto-coder-reviewer-extra", "### Auto-Coder adversarial finding", False, True),
            ("auto-coder-reviewer", "Unrelated review feedback", False, True),
            ("auto-coder-reviewer", "### Auto-Coder adversarial finding", True, True),
            ("auto-coder-reviewer", "### Auto-Coder adversarial finding", False, False),
        ],
    )
    @pytest.mark.parametrize("after_pass", [False, True])
    def test_older_head_revalidation_preserves_ineligible_blockers(self, author_login, body, truncated, has_root, after_pass):
        from auto_coder.pr_processor import ClaimedReviewThreadGateState, _allow_older_head_adversarial_threads

        thread = ReviewThread(
            id="blocked-thread",
            is_resolved=False,
            comments=[ReviewThreadComment(database_id=17, body=body, author_login=author_login)] if has_root else [],
            comments_truncated=truncated,
        )
        state = ClaimedReviewThreadGateState(
            unresolved=(thread,),
            blocking_unresolved=(thread,),
            has_blocking_unresolved=True,
        )

        result = _allow_older_head_adversarial_threads(state, "auto-coder-reviewer[bot]", after_pass=after_pass)

        assert result is state
        assert result.claimed == ()
        assert result.blocking_unresolved == (thread,)
        assert result.has_blocking_unresolved is True
        assert thread.is_resolved is False

    @pytest.mark.parametrize("app_identity_login", ["auto-coder-reviewer", "auto-coder-reviewer[bot]"])
    @pytest.mark.parametrize("saved_pass", [False, True])
    def test_unresolved_adversarial_finding_revalidates_new_head_or_saved_pass(self, app_identity_login, saved_pass):
        """The supported GitHub thread/review inputs reach validation even
        when durable repair deduplication would otherwise leave the thread open."""
        from auto_coder.adversarial_validator import ReviewThreadDisposition, adversarial_validation_comment_marker
        from auto_coder.github_app_reviewer import ReviewerAppIdentity

        old_sha = "5920bb3ec03e9e1472895429f501089dfb82af03"
        new_sha = "bcd7af5d0cb79a8097ab15b618cefe82a30b9e70"
        reviewer_login = "auto-coder-reviewer"
        thread = ReviewThread(
            id="thread-old-finding",
            is_resolved=False,
            comments=[
                ReviewThreadComment(
                    database_id=17,
                    body="### Auto-Coder adversarial finding\n\n**Violated requirement**\n\n`REQ-001`: validate the new head",
                    author_login=reviewer_login,
                    author_id=1,
                )
            ],
        )
        client = controller_github_client()
        client.get_pr_review_threads_strict = MagicMock(return_value=[thread])
        client.get_pr_reviews_strict = MagicMock(
            return_value=[
                {
                    "body": f"{adversarial_validation_comment_marker(old_sha)}\n## ❌ Auto-Coder adversarial validation: NEEDS_FIX",
                    "user": {"login": reviewer_login},
                },
                {
                    "body": f"{adversarial_validation_comment_marker('another-old-head')}\n## ⚠️ Auto-Coder adversarial validation: INCONCLUSIVE",
                    "user": {"login": reviewer_login},
                },
            ]
        )
        if saved_pass:
            client.get_pr_reviews_strict.return_value.append({"body": f"{adversarial_validation_comment_marker(new_sha)}\n## ✅ Auto-Coder adversarial validation: PASS", "user": {"login": reviewer_login}})
        client.get_pr_comments = MagicMock(return_value=[])
        client.get_pr_comments_strict = MagicMock(return_value=[])
        client.get_pull_request = MagicMock(return_value={"head": {"sha": new_sha}})

        # Prove the supported GitHub thread boundary produces the exact
        # blocking state consumed by the merge lifecycle.  Keeping this
        # separately asserted makes the regression deterministic even when a
        # developer's repository-scoped reviewer allowlist differs.
        with patch("auto_coder.pr_processor.get_pr_review_allowlist_from_config", return_value=[]):
            github_thread_state = _get_claimed_review_thread_state(client, "owner/repo", 123)
        assert github_thread_state.has_blocking_unresolved is True
        assert github_thread_state.blocking_unresolved == (thread,)

        validation = AdversarialValidationResult(
            result="INCONCLUSIVE",
            summary="The old finding is still not addressed",
            thread_dispositions=[
                ReviewThreadDisposition(
                    thread_id="thread-old-finding",
                    status="STILL_VALID",
                    rationale="The same lifecycle gate remains",
                    evidence="The production path still returns before validation",
                )
            ],
        )
        config = AutomationConfig()
        config.AUTO_MERGE = True
        # The production transition under test requires adversarial validation
        # to be enabled; do not inherit a developer or CI environment override.
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        config.MAX_ADVERSARIAL_VALIDATIONS = 2
        pr_data = {"number": 123, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-123", "sha": new_sha}}
        client.get_pull_request_metadata_strict = MagicMock(return_value={**pr_data, "user": {"login": "developer"}, "state": "open"})

        with (
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=github_thread_state),
            patch("auto_coder.pr_processor._get_adversarial_validation_eligibility", return_value=AdversarialValidationEligibility(issue_numbers=(99,))),
            patch("auto_coder.pr_processor.resolve_reviewer_app_identity", return_value=ReviewerAppIdentity(login=app_identity_login, app_id=1)),
            patch("auto_coder.pr_processor.run_adversarial_validation", return_value=validation) as run_validation,
            patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "COMMENT", "")),
            patch("auto_coder.pr_processor.resolve_addressed_review_threads", return_value=[]) as resolve_threads,
            patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
            patch("auto_coder.pr_processor._merge_pr") as merge_pr,
            patch("auto_coder.pr_processor._delegate_cloud_review_thread_repair") as delegate,
        ):
            from auto_coder.execution_trace import Outcome, get_trace_collector

            collector = get_trace_collector()
            with collector.start_execution("owner/repo", "pr", 123, origin="worker") as execution:
                actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        run_validation.assert_called_once()
        validation_threads = run_validation.call_args.kwargs["claimed_review_threads_section"]
        if saved_pass:
            assert "### Unresolved adversarial finding after PASS requiring independent closure: thread-old-finding" in validation_threads
            assert "explicit --force" not in validation_threads
            assert "no implementation-agent reply or code change is required" in validation_threads
            assert any("beyond the review limit because the saved review requires independent closure" in action for action in actions)
            events = [event for event in collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=123).events if event.execution_id == execution.scope.execution_id and event.stage_id == "pr.review-thread-gate" and event.outcome == Outcome.DEFERRED]
            assert len(events) == 1
            assert events[0].facts["reason"] == "saved PASS requires independent thread closure"
            assert events[0].facts["examined_head"] == new_sha
            assert not any(event.stage_id == "pr.repair-delegation" for event in collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=123).events if event.execution_id == execution.scope.execution_id)
            from tests.test_dashboard_observability import _mounted_detail

            with patch("auto_coder.dashboard.ui") as mounted_ui:
                diagram = _mounted_detail(mounted_ui, "pr", 123)
            assert "review-thread gate" in diagram
            assert "deferred" in diagram
            assert "repair delegation" not in diagram
        else:
            assert any("Allowing adversarial validation of new head" in action for action in actions)
            assert any("beyond the review limit because unresolved findings" in action for action in actions)
            assert "### Older-head adversarial finding requiring revalidation: thread-old-finding" in validation_threads
            assert "no implementation-agent reply is required for this revalidation" in validation_threads
        delegate.assert_not_called()
        assert client.get_pr_review_threads_strict.call_count >= 2
        resolve_threads.assert_called_once()
        merge_pr.assert_not_called()
        assert thread.is_resolved is False

    @pytest.mark.parametrize(
        ("review_state", "repair_state", "codex_completed", "discussion_changed", "expects_validation"),
        [
            pytest.param("old-head", "acknowledged", False, False, True, id="acknowledged-mixed-findings"),
            pytest.param("old-head", "acknowledged", True, False, True, id="stable-post-codex-recheck"),
            pytest.param("old-head", "acknowledged", True, True, False, id="changed-post-codex-discussion"),
            pytest.param("old-head", "unacknowledged", False, False, False, id="delivery-without-acknowledgement"),
            pytest.param("old-head", "delivered", False, False, False, id="active-corrective-handoff"),
            pytest.param("old-head", "indeterminate", False, False, False, id="uncertain-followup-receipt"),
            pytest.param("same-head", "acknowledged", False, False, False, id="saved-current-head-needs-tests"),
            pytest.param("human-only", "acknowledged", False, False, False, id="ordinary-only-at-review-cap"),
            pytest.param("ordinary-only", "acknowledged", False, False, True, id="first-ordinary-head-review"),
            pytest.param("ordinary-only", "acknowledged", True, False, True, id="ordinary-stable-post-codex-recheck"),
            pytest.param("ordinary-only", "acknowledged", True, True, False, id="ordinary-changed-post-codex-discussion"),
            pytest.param("ordinary-only", "unacknowledged", False, False, False, id="ordinary-delivery-without-acknowledgement"),
            pytest.param("ordinary-only", "delivered", False, False, False, id="ordinary-active-corrective-handoff"),
            pytest.param("ordinary-only", "indeterminate", False, False, False, id="ordinary-uncertain-followup-receipt"),
            pytest.param("ordinary-no-commit", "acknowledged", False, False, True, id="ordinary-no-commit-first-review"),
            pytest.param("ordinary-same-head", "acknowledged", False, False, False, id="ordinary-saved-current-head-needs-tests"),
        ],
    )
    def test_acknowledged_mixed_reviews_admit_only_current_head_reassessment(self, review_state, repair_state, codex_completed, discussion_changed, expects_validation):
        """Acknowledged ordinary repairs admit a first review without authorizing human closure."""
        from auto_coder.adversarial_validator import ReviewThreadDisposition, adversarial_validation_comment_marker
        from auto_coder.execution_trace import Outcome, get_trace_collector

        head_sha = "a" * 40 if review_state == "ordinary-no-commit" else "b" * 40
        same_head_verdict = review_state in {"same-head", "ordinary-same-head"}
        ordinary_only = review_state in {"human-only", "ordinary-only", "ordinary-no-commit", "ordinary-same-head"}
        reviewed_sha = head_sha if same_head_verdict else "a" * 40
        reviewer_login = "auto-coder-reviewer[bot]"
        addressed = "Implemented and tested.\\n\\n<!-- auto-coder-review-addressed:v1 -->"
        app_thread = ReviewThread(
            id="thread-app-finding",
            is_resolved=False,
            comments=[ReviewThreadComment(database_id=17, body="### Auto-Coder material test-oracle gap\n\nAdd the missing failure regression.", author_login=reviewer_login, author_id=1)],
        )
        human_thread = ReviewThread(
            id="thread-human-finding",
            is_resolved=False,
            comments=[
                ReviewThreadComment(database_id=18, body="[P2] Verify complete native coverage output.", author_login="implementer", author_id=2),
                ReviewThreadComment(database_id=19, body=addressed, author_login="implementer", author_id=2, in_reply_to_id=18),
            ],
        )
        if review_state == "ordinary-no-commit":
            human_thread.comments[-1].body = "Verified the existing behavior; no code change was needed.\n\n<!-- auto-coder-review-addressed:v1 -->"
        threads = [human_thread] if ordinary_only else [app_thread, human_thread]
        client = controller_github_client()
        client.get_authenticated_user_login = MagicMock(return_value="implementer")
        client.get_pr_review_threads_strict = MagicMock(return_value=threads)
        client.get_pr_reviews_strict = MagicMock(
            return_value=[
                {"body": f"{adversarial_validation_comment_marker(reviewed_sha)}\n## ⚠️ Auto-Coder adversarial validation: NEEDS_TESTS", "user": {"login": reviewer_login}},
                {"body": f"{adversarial_validation_comment_marker('earlier-head')}\n## ❌ Auto-Coder adversarial validation: NEEDS_FIX", "user": {"login": reviewer_login}},
            ]
        )
        if review_state in {"ordinary-only", "ordinary-no-commit"}:
            client.get_pr_reviews_strict.return_value = []
        client.get_pr_comments = MagicMock(return_value=[])
        client.get_pr_comments_strict = MagicMock(return_value=[])
        client.get_pull_request = MagicMock(return_value={"head": {"sha": head_sha}})
        with patch("auto_coder.pr_processor.get_pr_review_allowlist_from_config", return_value=[]):
            initial_state = _get_claimed_review_thread_state(client, "owner/repo", 609)
        assert initial_state.claimed == ()
        assert initial_state.blocking_unresolved == tuple(threads)

        post_codex_state = initial_state
        if discussion_changed:
            changed_thread = ReviewThread(
                id=human_thread.id,
                is_resolved=False,
                comments=[*human_thread.comments, ReviewThreadComment(database_id=20, body="The latest regression still omits a branch.", author_login="implementer", author_id=2, in_reply_to_id=18)],
            )
            changed_threads = (changed_thread,) if ordinary_only else (app_thread, changed_thread)
            post_codex_state = ClaimedReviewThreadGateState(unresolved=changed_threads, blocking_unresolved=changed_threads, has_blocking_unresolved=True)
        final_state = ClaimedReviewThreadGateState(unresolved=(human_thread,), blocking_unresolved=(human_thread,), has_blocking_unresolved=True)
        observed_states = [initial_state, post_codex_state, final_state] if codex_completed else [initial_state, final_state]
        repair_result = CloudReviewRepairResult(
            ["Existing review feedback was already delegated"],
            delivered=repair_state == "delivered",
            deferred=repair_state != "delivered",
            wait_reason="indeterminate" if repair_state == "indeterminate" else "",
            acknowledged_no_actionable_feedback=repair_state == "acknowledged",
        )
        validation = AdversarialValidationResult(
            result="PASS",
            summary="Independent validation passes without granting closure to ordinary review roots",
            thread_dispositions=[] if ordinary_only else [ReviewThreadDisposition(thread_id=app_thread.id, status="ADDRESSED", rationale="The failure path now has independent coverage", evidence="tests/test_reject.py exercises both native exit statuses")],
        )
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        config.MAX_ADVERSARIAL_VALIDATIONS = 2
        pr_data = {"number": 609, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": head_sha}}
        client.get_pull_request_metadata_strict = MagicMock(return_value={**pr_data, "user": {"login": "implementer"}, "state": "open"})
        collector = get_trace_collector()
        with (
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch("auto_coder.pr_processor._get_claimed_review_thread_state", side_effect=observed_states),
            patch("auto_coder.pr_processor._get_codex_review_state", return_value=CodexReviewState(present=codex_completed, completed=codex_completed)),
            patch("auto_coder.pr_processor._get_adversarial_validation_eligibility", return_value=AdversarialValidationEligibility(issue_numbers=(99,))),
            patch("auto_coder.pr_processor.run_adversarial_validation", return_value=validation) as run_validation,
            patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "COMMENT", "")),
            patch("auto_coder.pr_processor.resolve_addressed_review_threads", return_value=[] if ordinary_only else [app_thread.id]) as resolve_threads,
            patch("auto_coder.pr_processor._delegate_cloud_review_thread_repair", return_value=repair_result) as repair,
            patch("auto_coder.pr_processor._replay_saved_nonpass_review", return_value=(repair_result, False)) as replay,
            patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
            patch("auto_coder.pr_processor._merge_pr") as merge_pr,
            collector.start_execution("owner/repo", "pr", 609, origin="worker") as execution,
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        if same_head_verdict:
            replay.assert_called_once()
            repair.assert_not_called()
        else:
            repair.assert_called_once()
            assert repair.call_args.kwargs["unresolved_threads"] == (human_thread,)
            replay.assert_not_called()
        events = [event for event in collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=609).events if event.execution_id == execution.scope.execution_id]
        reassessments = [event for event in events if event.stage_id == "pr.review-thread-gate" and event.facts.get("effect") == "acknowledged-review-reassessment"]
        if expects_validation:
            run_validation.assert_called_once()
            validation_threads = run_validation.call_args.kwargs["claimed_review_threads_section"]
            assert human_thread.id not in validation_threads
            assert "explicit --force" not in validation_threads
            if ordinary_only:
                assert validation_threads == "(No claimed-addressed review threads for this run.)"
                resolve_threads.assert_not_called()
            else:
                assert f"### Older-head adversarial finding requiring revalidation: {app_thread.id}" in validation_threads
                resolve_threads.assert_called_once()
                assert all(thread.thread_id != human_thread.id for thread in resolve_threads.call_args.args[4])
            assert any("unresolved review threads remain at the merge boundary" in action for action in actions)
            assert len(reassessments) == 1
            assert reassessments[0].outcome == Outcome.DEFERRED
            assert reassessments[0].facts["examined_head"] == head_sha
            assert reassessments[0].facts["blocking_thread_ids"] == [human_thread.id]
            assert reassessments[0].facts["revalidation_thread_ids"] == ([] if ordinary_only else [app_thread.id])
            if ordinary_only:
                from tests.test_dashboard_observability import _mounted_detail

                with patch("auto_coder.dashboard.ui") as mounted_ui:
                    diagram = _mounted_detail(mounted_ui, "pr", 609)
                assert "review-thread gate" in diagram
                assert "adversarial validation" in diagram
        else:
            run_validation.assert_not_called()
            resolve_threads.assert_not_called()
            if review_state == "human-only":
                assert len(reassessments) == 1
                assert reassessments[0].facts["revalidation_thread_ids"] == []
                assert any("reached maximum adversarial review limit" in action for action in actions)
                assert any(event.stage_id == "pr.adversarial-validation" and event.outcome == Outcome.SKIPPED and event.facts.get("reason") == "reached maximum adversarial review limit" for event in events)
            elif not discussion_changed:
                assert reassessments == []
        merge_pr.assert_not_called()
        assert human_thread.is_resolved is False

    @pytest.mark.parametrize("app_identity_login", ["auto-coder-reviewer", "auto-coder-reviewer[bot]"])
    @pytest.mark.parametrize("review_cap", [None, 1], ids=["unlimited", "reached-cap"])
    def test_forced_revalidation_reaches_validation_despite_same_head_error_and_unresolved_thread(self, app_identity_login, review_cap):
        """Issue #2106 AS-001: explicit --force reaches a fresh current-head
        adversarial-validation attempt even though the current head already
        published ERROR and an authentic finding thread from that head
        remains unresolved -- the reported PR #2088 production state."""
        from auto_coder.adversarial_validator import ReviewThreadDisposition, adversarial_validation_comment_marker
        from auto_coder.github_app_reviewer import ReviewerAppIdentity

        head_sha = "d4d1d8c33ac18352673d77477070b9d18628918"
        reviewer_login = "auto-coder-reviewer"
        thread = ReviewThread(
            id="thread-finding-1",
            is_resolved=False,
            comments=[
                ReviewThreadComment(
                    database_id=17,
                    body="### Auto-Coder adversarial finding\n\n**Violated requirement**\n\n`REQ-001`: fix the RuntimeError",
                    author_login=reviewer_login,
                    author_id=1,
                )
            ],
        )
        client = controller_github_client()
        client.get_pr_review_threads_strict = MagicMock(return_value=[thread])
        client.get_pr_reviews_strict = MagicMock(
            return_value=[
                {
                    "body": f"{adversarial_validation_comment_marker(head_sha)}\n## ❌ Auto-Coder adversarial validation: ERROR",
                    "user": {"login": reviewer_login},
                }
            ]
        )
        client.get_pr_comments = MagicMock(return_value=[])
        client.get_pr_comments_strict = MagicMock(return_value=[])
        client.get_pull_request = MagicMock(return_value={"head": {"sha": head_sha}})

        with patch("auto_coder.pr_processor.get_pr_review_allowlist_from_config", return_value=[]):
            initial_state = _get_claimed_review_thread_state(client, "owner/repo", 100)
        assert initial_state.has_blocking_unresolved is True

        validation = AdversarialValidationResult(
            result="PASS",
            summary="Re-verified with a real fresh attempt after force",
            thread_dispositions=[
                ReviewThreadDisposition(
                    thread_id="thread-finding-1",
                    status="ADDRESSED",
                    rationale="The RuntimeError is now covered by a regression test",
                    evidence="tests/test_x.py::test_y exercises the previously failing path",
                )
            ],
        )
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        config.MAX_ADVERSARIAL_VALIDATIONS = review_cap
        pr_data = {"number": 100, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": head_sha}}
        client.get_pull_request_metadata_strict = MagicMock(return_value={**pr_data, "user": {"login": "developer"}, "state": "open"})

        with (
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch(
                "auto_coder.pr_processor._get_claimed_review_thread_state",
                side_effect=[initial_state, ClaimedReviewThreadGateState()],
            ),
            patch("auto_coder.pr_processor._get_adversarial_validation_eligibility", return_value=AdversarialValidationEligibility(issue_numbers=(99,))),
            patch("auto_coder.pr_processor.resolve_reviewer_app_identity", return_value=ReviewerAppIdentity(login=app_identity_login, app_id=1)),
            patch("auto_coder.pr_processor.run_adversarial_validation", return_value=validation) as run_validation,
            patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "COMMENT", "")),
            patch("auto_coder.pr_processor.resolve_addressed_review_threads", return_value=["thread-finding-1"]) as resolve_threads,
            patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
            patch("auto_coder.pr_processor._merge_pr", return_value=True) as merge_pr,
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, force_adversarial_validation=True)

        assert not any("already requested" in action for action in actions)
        assert any("Forcing adversarial validation for PR #100" in action for action in actions)
        run_validation.assert_called_once()
        validation_threads = run_validation.call_args.kwargs["claimed_review_threads_section"]
        assert "### Forced adversarial-validation revalidation (explicit --force): thread-finding-1" in validation_threads
        assert "explicit forced same-head revalidation, not evidence that the head changed" in validation_threads
        assert "REQ-001`: fix the RuntimeError" in validation_threads
        resolve_threads.assert_called_once()
        merge_pr.assert_called_once()
        assert thread.is_resolved is False

    def test_forced_revalidation_promotes_authentic_root_with_leading_whitespace(self):
        """Issue #2106 REQ-003: a real GitHub root comment whose body starts
        with leading whitespace/newlines before the recognized heading must
        still be promoted for forced revalidation, not left as a generic
        merge blocker."""
        from auto_coder.adversarial_validator import ReviewThreadDisposition, adversarial_validation_comment_marker
        from auto_coder.github_app_reviewer import ReviewerAppIdentity

        head_sha = "1111222233334444555566667777888899990000"
        reviewer_login = "auto-coder-reviewer"
        thread = ReviewThread(
            id="thread-leading-whitespace",
            is_resolved=False,
            comments=[
                ReviewThreadComment(
                    database_id=17,
                    body="  \n### Auto-Coder adversarial finding\n\n**Violated requirement**\n\n`REQ-001`: still broken",
                    author_login=reviewer_login,
                    author_id=1,
                )
            ],
        )
        client = controller_github_client()
        client.get_pr_review_threads_strict = MagicMock(return_value=[thread])
        client.get_pr_reviews_strict = MagicMock(
            return_value=[
                {
                    "body": f"{adversarial_validation_comment_marker(head_sha)}\n## ❌ Auto-Coder adversarial validation: ERROR",
                    "user": {"login": reviewer_login},
                }
            ]
        )
        client.get_pr_comments = MagicMock(return_value=[])
        client.get_pr_comments_strict = MagicMock(return_value=[])
        client.get_pull_request = MagicMock(return_value={"head": {"sha": head_sha}})

        with patch("auto_coder.pr_processor.get_pr_review_allowlist_from_config", return_value=[]):
            initial_state = _get_claimed_review_thread_state(client, "owner/repo", 150)
        assert initial_state.has_blocking_unresolved is True

        validation = AdversarialValidationResult(
            result="PASS",
            summary="Re-verified after force",
            thread_dispositions=[
                ReviewThreadDisposition(
                    thread_id="thread-leading-whitespace",
                    status="ADDRESSED",
                    rationale="Fixed and covered by a new regression test",
                    evidence="tests/test_x.py::test_y",
                )
            ],
        )
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 150, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": head_sha}}
        client.get_pull_request_metadata_strict = MagicMock(return_value={**pr_data, "user": {"login": "developer"}, "state": "open"})

        with (
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch(
                "auto_coder.pr_processor._get_claimed_review_thread_state",
                side_effect=[initial_state, ClaimedReviewThreadGateState()],
            ),
            patch("auto_coder.pr_processor._get_adversarial_validation_eligibility", return_value=AdversarialValidationEligibility(issue_numbers=(99,))),
            patch("auto_coder.pr_processor.resolve_reviewer_app_identity", return_value=ReviewerAppIdentity(login=reviewer_login, app_id=1)),
            patch("auto_coder.pr_processor.run_adversarial_validation", return_value=validation) as run_validation,
            patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "COMMENT", "")),
            patch("auto_coder.pr_processor.resolve_addressed_review_threads", return_value=["thread-leading-whitespace"]) as resolve_threads,
            patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
            patch("auto_coder.pr_processor._merge_pr", return_value=True) as merge_pr,
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, force_adversarial_validation=True)

        run_validation.assert_called_once()
        validation_threads = run_validation.call_args.kwargs["claimed_review_threads_section"]
        assert "### Forced adversarial-validation revalidation (explicit --force): thread-leading-whitespace" in validation_threads
        resolve_threads.assert_called_once()
        merge_pr.assert_called_once()

    @pytest.mark.parametrize("app_identity_login", ["auto-coder-reviewer", "auto-coder-reviewer[bot]"])
    def test_forced_revalidation_with_mixed_threads_only_promotes_authentic_root(self, app_identity_login):
        """Issue #2106 AS-001/AS-002/REQ-003: a mixed unresolved set (one
        authentic Auto-Coder root plus one unrelated human thread) still
        reaches validation under --force, but only the authentic root is
        promoted; the human thread keeps blocking merge, including at the
        fresh merge-boundary recheck (REQ-006)."""
        from auto_coder.adversarial_validator import ReviewThreadDisposition, adversarial_validation_comment_marker
        from auto_coder.github_app_reviewer import ReviewerAppIdentity

        head_sha = "cafef00dcafef00dcafef00dcafef00dcafef00"
        reviewer_login = "auto-coder-reviewer"
        authentic_thread = ReviewThread(
            id="thread-authentic",
            is_resolved=False,
            comments=[
                ReviewThreadComment(
                    database_id=17,
                    body="### Auto-Coder adversarial finding\n\n**Violated requirement**\n\n`REQ-001`: still broken",
                    author_login=reviewer_login,
                    author_id=1,
                )
            ],
        )
        human_thread = ReviewThread(
            id="thread-human",
            is_resolved=False,
            comments=[
                ReviewThreadComment(
                    database_id=18,
                    body="Please rename this variable for clarity.",
                    author_login="a-human-reviewer",
                    author_id=2,
                )
            ],
        )
        client = controller_github_client()
        client.get_pr_review_threads_strict = MagicMock(return_value=[authentic_thread, human_thread])
        client.get_pr_reviews_strict = MagicMock(
            return_value=[
                {
                    "body": f"{adversarial_validation_comment_marker(head_sha)}\n## ❌ Auto-Coder adversarial validation: ERROR",
                    "user": {"login": reviewer_login},
                }
            ]
        )
        client.get_pr_comments = MagicMock(return_value=[])
        client.get_pr_comments_strict = MagicMock(return_value=[])
        client.get_pull_request = MagicMock(return_value={"head": {"sha": head_sha}})

        with patch("auto_coder.pr_processor.get_pr_review_allowlist_from_config", return_value=[]):
            initial_state = _get_claimed_review_thread_state(client, "owner/repo", 200)
        assert initial_state.has_blocking_unresolved is True
        assert sorted(t.id for t in initial_state.blocking_unresolved) == sorted([authentic_thread.id, human_thread.id])

        # Merge-boundary recheck: the human thread is still unresolved on a
        # fresh authoritative read (the authentic root was independently
        # closed; the human thread was never eligible for that path).
        final_state = ClaimedReviewThreadGateState(
            unresolved=(human_thread,),
            blocking_unresolved=(human_thread,),
            has_blocking_unresolved=True,
        )

        validation = AdversarialValidationResult(
            result="PASS",
            summary="The reported finding is fixed",
            thread_dispositions=[
                ReviewThreadDisposition(
                    thread_id="thread-authentic",
                    status="ADDRESSED",
                    rationale="Fixed and covered by a new regression test",
                    evidence="tests/test_x.py::test_y",
                )
            ],
        )
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 200, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": head_sha}}
        client.get_pull_request_metadata_strict = MagicMock(return_value={**pr_data, "user": {"login": "developer"}, "state": "open"})

        with (
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch(
                "auto_coder.pr_processor._get_claimed_review_thread_state",
                side_effect=[initial_state, final_state],
            ),
            patch("auto_coder.pr_processor._get_adversarial_validation_eligibility", return_value=AdversarialValidationEligibility(issue_numbers=(99,))),
            patch("auto_coder.pr_processor.resolve_reviewer_app_identity", return_value=ReviewerAppIdentity(login=app_identity_login, app_id=1)),
            patch("auto_coder.pr_processor.run_adversarial_validation", return_value=validation) as run_validation,
            patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "COMMENT", "")),
            patch("auto_coder.pr_processor.resolve_addressed_review_threads", return_value=["thread-authentic"]) as resolve_threads,
            patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
            patch("auto_coder.pr_processor._merge_pr", return_value=True) as merge_pr,
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, force_adversarial_validation=True)

        # Validation still ran despite the mixed unresolved set (REQ-001).
        run_validation.assert_called_once()
        validation_threads = run_validation.call_args.kwargs["claimed_review_threads_section"]
        assert "thread-authentic" in validation_threads
        assert "thread-human" not in validation_threads
        assert any("Continuing to forced adversarial validation" in action for action in actions)
        resolve_threads.assert_called_once()
        # The human thread still blocks merge, both before validation and at
        # the fresh merge-boundary recheck.
        assert any("unresolved review threads remain at the merge boundary" in action for action in actions)
        merge_pr.assert_not_called()
        assert human_thread.is_resolved is False
        assert authentic_thread.is_resolved is False

    @pytest.mark.parametrize("app_identity_login", ["auto-coder-reviewer", "auto-coder-reviewer[bot]"])
    def test_forced_revalidation_bypasses_post_codex_recheck_blocker(self, app_identity_login):
        """Issue #2106 AS-002: a blocker first becoming visible only in the
        refreshed thread read after a confirmed-completed Codex review must
        also obey --force, not just the initial gate."""
        from auto_coder.adversarial_validator import ReviewThreadDisposition
        from auto_coder.github_app_reviewer import ReviewerAppIdentity

        head_sha = "0123456789abcdef0123456789abcdef01234567"
        reviewer_login = "auto-coder-reviewer"
        thread = ReviewThread(
            id="thread-post-codex",
            is_resolved=False,
            comments=[
                ReviewThreadComment(
                    database_id=21,
                    body="### Auto-Coder adversarial finding\n\n**Violated requirement**\n\n`REQ-002`: newly observed",
                    author_login=reviewer_login,
                    author_id=1,
                )
            ],
        )
        client = controller_github_client()
        client.get_pr_review_threads_strict = MagicMock(return_value=[])
        client.get_pr_reviews_strict = MagicMock(return_value=[])
        client.get_pr_comments = MagicMock(return_value=[codex_review_summary("Completed", head_sha)])
        client.get_pr_comments_strict = MagicMock(return_value=[codex_review_summary("Completed", head_sha)])
        client.get_pull_request = MagicMock(return_value={"head": {"sha": head_sha}})

        initial_state = ClaimedReviewThreadGateState()
        post_codex_state = ClaimedReviewThreadGateState(
            unresolved=(thread,),
            blocking_unresolved=(thread,),
            has_blocking_unresolved=True,
        )
        final_state = ClaimedReviewThreadGateState()

        validation = AdversarialValidationResult(
            result="PASS",
            summary="Re-verified after force, including the post-Codex finding",
            thread_dispositions=[
                ReviewThreadDisposition(
                    thread_id="thread-post-codex",
                    status="ADDRESSED",
                    rationale="Fixed and covered by a new regression test",
                    evidence="tests/test_x.py::test_y",
                )
            ],
        )
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 300, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": head_sha}}
        client.get_pull_request_metadata_strict = MagicMock(return_value={**pr_data, "user": {"login": "developer"}, "state": "open"})

        with (
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch(
                "auto_coder.pr_processor._get_claimed_review_thread_state",
                side_effect=[initial_state, post_codex_state, final_state],
            ),
            patch("auto_coder.pr_processor._get_adversarial_validation_eligibility", return_value=AdversarialValidationEligibility(issue_numbers=(99,))),
            patch("auto_coder.pr_processor.resolve_reviewer_app_identity", return_value=ReviewerAppIdentity(login=app_identity_login, app_id=1)),
            patch("auto_coder.pr_processor.run_adversarial_validation", return_value=validation) as run_validation,
            patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "COMMENT", "")),
            patch("auto_coder.pr_processor.resolve_addressed_review_threads", return_value=["thread-post-codex"]) as resolve_threads,
            patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
            patch("auto_coder.pr_processor._merge_pr", return_value=True) as merge_pr,
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, force_adversarial_validation=True)

        assert any("observed after Codex review completion" in action for action in actions)
        run_validation.assert_called_once()
        validation_threads = run_validation.call_args.kwargs["claimed_review_threads_section"]
        assert "thread-post-codex" in validation_threads
        resolve_threads.assert_called_once()
        merge_pr.assert_called_once()

    def test_non_forced_run_with_same_head_error_and_unresolved_thread_does_not_start_validation(self):
        """Issue #2106 AS-008: the ordinary (non-forced) path is unchanged --
        a saved same-head ERROR and an unresolved authentic thread continue
        to defer to repair delegation without starting a new validation
        attempt."""
        from auto_coder.adversarial_validator import adversarial_validation_comment_marker

        head_sha = "fedcba9876543210fedcba9876543210fedcba9"
        reviewer_login = "auto-coder-reviewer"
        thread = ReviewThread(
            id="thread-finding-unforced",
            is_resolved=False,
            comments=[
                ReviewThreadComment(
                    database_id=31,
                    body="### Auto-Coder adversarial finding\n\n**Violated requirement**\n\n`REQ-001`: still broken",
                    author_login=reviewer_login,
                    author_id=1,
                )
            ],
        )
        client = controller_github_client()
        client.get_pr_review_threads_strict = MagicMock(return_value=[thread])
        client.get_pr_reviews_strict = MagicMock(
            return_value=[
                {
                    "body": f"{adversarial_validation_comment_marker(head_sha)}\n## ❌ Auto-Coder adversarial validation: ERROR",
                    "user": {"login": reviewer_login},
                }
            ]
        )
        client.get_pr_comments = MagicMock(return_value=[])
        client.get_pr_comments_strict = MagicMock(return_value=[])
        client.get_pull_request = MagicMock(return_value={"head": {"sha": head_sha}})

        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.ENABLE_ADVERSARIAL_VALIDATION = True
        pr_data = {"number": 400, "body": "Fixes #99", "labels": [], "head": {"ref": "feature", "sha": head_sha}}
        client.get_pull_request_metadata_strict = MagicMock(return_value={**pr_data, "user": {"login": "developer"}, "state": "open"})

        with (
            patch("auto_coder.pr_processor.get_pr_review_allowlist_from_config", return_value=[]),
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch("auto_coder.pr_processor._get_adversarial_validation_eligibility", return_value=AdversarialValidationEligibility(issue_numbers=(99,))),
            patch("auto_coder.pr_processor.run_adversarial_validation") as run_validation,
            patch("auto_coder.pr_processor._delegate_cloud_review_thread_repair", return_value=CloudReviewRepairResult(["Review repair was already requested"], delivered=True)) as repair,
            patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
            patch("auto_coder.pr_processor._merge_pr") as merge_pr,
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        run_validation.assert_not_called()
        repair.assert_called_once()
        merge_pr.assert_not_called()
        assert any("Skipping merge for PR #400 due to unresolved review threads" in action for action in actions)

    @pytest.mark.parametrize(
        ("rationale", "evidence"),
        [
            ("scripts/example.sh was accidental work", "The implementer confirms it has no relationship to the Issue"),
            ("The generated-file claim is contradicted", "Manual changes are present outside generator output"),
        ],
    )
    def test_unresolved_provenance_preserves_concrete_still_valid_review(self, rationale, evidence):
        from auto_coder.adversarial_validator import ReviewThreadDisposition, format_adversarial_review_summary
        from auto_coder.review_thread_validation import ClaimedReviewThread

        result = AdversarialValidationResult(
            result="PASS",
            summary="All Issue requirements remain verified.",
            thread_dispositions=[
                ReviewThreadDisposition(
                    thread_id="provenance-1",
                    status="STILL_VALID",
                    rationale=rationale,
                    evidence=evidence,
                )
            ],
        )
        claimed = [ClaimedReviewThread(thread_id="provenance-1", is_change_provenance=True)]

        unresolved = _enforce_unresolved_provenance_gate(result, claimed, [])
        published_body = format_adversarial_review_summary(result, "same-head")

        assert unresolved == {"provenance-1"}
        assert result.result == "INCONCLUSIVE"
        assert result.summary.startswith("All Issue requirements remain verified.")
        assert rationale in published_body
        assert evidence in published_body

    @pytest.mark.usefixtures("claimed_thread_specification")
    @pytest.mark.parametrize("saved_verdict", ["INCONCLUSIVE", "ERROR"])
    @pytest.mark.parametrize("review_cap", [None, 1], ids=["unlimited", "reached-cap"])
    def test_new_provenance_reply_revalidates_and_passes_same_sha(self, saved_verdict, review_cap):
        from auto_coder.adversarial_validator import ReviewThreadDisposition
        from auto_coder.pr_processor import ClaimedReviewThreadGateState
        from auto_coder.review_thread_validation import ClaimedReviewThread

        head_sha = "same-head-123"
        claimed = ClaimedReviewThread(
            thread_id="provenance-1",
            root_comment_database_id=1,
            root_author_login="auto-coder-reviewer[bot]",
            original_finding="Explain uv.lock provenance",
            discussion="agent[bot]: Generated from dependency X.\n<!-- auto-coder-review-addressed:v1 -->",
            is_change_provenance=True,
            claim_evidence="agent[bot]: Generated from dependency X.\n<!-- auto-coder-review-addressed:v1 -->",
        )
        validation = AdversarialValidationResult(
            result="PASS",
            summary="Provenance independently verified",
            thread_dispositions=[
                ReviewThreadDisposition(
                    thread_id="provenance-1",
                    status="ADDRESSED",
                    rationale="The dependency diff causally regenerates the lockfile",
                    evidence="pyproject.toml adds X and uv.lock contains the corresponding resolution only",
                )
            ],
        )
        client = controller_github_mock()
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_pr_reviews_strict.return_value = [{"body": format_adversarial_validation_comment(AdversarialValidationResult(result=saved_verdict, summary="Prior result without this reply"), head_sha), "user": {"login": "auto-coder-reviewer[bot]"}}]
        client.get_issue.return_value = {"number": 99, "title": "Contract", "body": "Required behavior"}
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        config.MAX_ADVERSARIAL_VALIDATIONS = review_cap
        pr_data = {"number": 123, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-123", "sha": head_sha}}

        with (
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=ClaimedReviewThreadGateState(claimed=(claimed,))),
            patch("auto_coder.pr_processor.run_adversarial_validation", return_value=validation) as run_validation,
            patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "APPROVE", "")) as publish,
            patch("auto_coder.pr_processor.resolve_addressed_review_threads", return_value=["provenance-1"]),
            patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
            patch("auto_coder.pr_processor._merge_pr", return_value=True),
        ):
            actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        run_validation.assert_called_once()
        published_result = publish.call_args.args[3]
        assert published_result.clarification_reply_fingerprint.startswith("<!-- auto-coder-change-provenance-evidence:v1:")
        assert published_result.publish_clarification_thread is False
        assert published_result.provenance_thread_comment_ids == {"provenance-1": 1}
        assert any("unchanged commit" in action and "new implementer provenance evidence" in action for action in actions)
        assert any("Successfully merged PR #123" in action for action in actions)

    @pytest.mark.usefixtures("claimed_thread_specification")
    def test_publication_failure_reopens_thread_and_next_cycle_passes_same_sha(self, tmp_path, monkeypatch):
        from auto_coder.adversarial_validator import ReviewThreadDisposition
        from auto_coder.pr_processor import ClaimedReviewThreadGateState
        from auto_coder.review_thread_validation import ClaimedReviewThread

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        head_sha = "same-head-publication-retry"
        claimed = ClaimedReviewThread(
            thread_id="provenance-1",
            root_comment_database_id=41,
            root_author_login="auto-coder-reviewer[bot]",
            original_finding="Explain generated.bin provenance",
            discussion="agent[bot]: Generated from the required source.\n<!-- auto-coder-review-addressed:v1 -->",
            is_change_provenance=True,
            claim_evidence="agent[bot]: Generated from the required source.\n<!-- auto-coder-review-addressed:v1 -->",
        )
        validation = AdversarialValidationResult(
            result="PASS",
            summary="Provenance independently verified",
            thread_dispositions=[
                ReviewThreadDisposition(
                    thread_id="provenance-1",
                    status="ADDRESSED",
                    rationale="The generated artifact matches its intentional source",
                    evidence="The source and generated output diffs correspond exactly",
                )
            ],
        )
        client = _closure_client([claimed])
        install_pr_history(client, head_sha)
        client.get_pull_request_head_sha_strict.return_value = head_sha
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_issue.return_value = {"number": 99, "title": "Contract", "body": "Required behavior"}
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        pr_data = {"number": 123, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-123", "sha": head_sha}}

        def confirmed_resolution(*_args, **_kwargs):
            client.resolve_review_thread(claimed.thread_id)
            return [claimed.thread_id]

        with (
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=ClaimedReviewThreadGateState(claimed=(claimed,))),
            patch("auto_coder.pr_processor._get_published_adversarial_validation_status", return_value=("INCONCLUSIVE", None)),
            patch("auto_coder.pr_processor._get_published_adversarial_validation_comment", return_value=("old INCONCLUSIVE review", None)),
            patch("auto_coder.pr_processor.run_adversarial_validation", return_value=validation) as run_validation,
            patch(
                "auto_coder.pr_processor.publish_adversarial_review",
                side_effect=[
                    ReviewPublicationResult(False, "APPROVE", "transient reviewer App failure"),
                    ReviewPublicationResult(True, "APPROVE", ""),
                ],
            ) as publish,
            patch("auto_coder.pr_processor.resolve_addressed_review_threads", side_effect=confirmed_resolution),
            patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
            patch("auto_coder.pr_processor._merge_pr", return_value=True) as merge_pr,
        ):
            first_actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})
            second_actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert any("Reopened 1 review thread" in action for action in first_actions)
        assert any("publication blocked" in action for action in first_actions)
        client.unresolve_review_thread.assert_called_once_with("provenance-1")
        assert run_validation.call_count == 2
        assert publish.call_count == 2
        merge_pr.assert_called_once()
        assert any("Successfully merged PR #123" in action for action in second_actions)

    @pytest.mark.usefixtures("claimed_thread_specification")
    def test_ambiguous_publication_pass_does_not_merge_reopened_thread_without_revalidation(self, tmp_path, monkeypatch):
        from auto_coder.adversarial_validator import ReviewThreadDisposition
        from auto_coder.pr_processor import ClaimedReviewThreadGateState
        from auto_coder.review_thread_validation import ClaimedReviewThread, change_provenance_reply_fingerprint

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        head_sha = "same-head-ambiguous-publication"
        claimed = ClaimedReviewThread(
            thread_id="provenance-1",
            root_comment_database_id=51,
            root_author_login="auto-coder-reviewer[bot]",
            original_finding="Explain generated.bin provenance",
            discussion="agent[bot]: Generated from the required source.\n<!-- auto-coder-review-addressed:v1 -->",
            is_change_provenance=True,
            claim_evidence="agent[bot]: Generated from the required source.\n<!-- auto-coder-review-addressed:v1 -->",
        )
        fingerprint = change_provenance_reply_fingerprint([claimed])
        validation = AdversarialValidationResult(
            result="PASS",
            summary="Provenance independently verified",
            thread_dispositions=[
                ReviewThreadDisposition(
                    thread_id="provenance-1",
                    status="ADDRESSED",
                    rationale="The generated artifact matches its intentional source",
                    evidence="The source and generated output diffs correspond exactly",
                )
            ],
        )
        client = _closure_client([claimed])
        install_pr_history(client, head_sha)
        client.get_pull_request_head_sha_strict.return_value = head_sha
        client.get_pr_comments.return_value = []
        client.get_pr_comments_strict = client.get_pr_comments
        client.get_authenticated_user_login.return_value = "controller"
        client.get_issue.return_value = {"number": 99, "title": "Contract", "body": "Required behavior"}
        client.get_pull_request.return_value = {"head": {"sha": head_sha}}
        config = AutomationConfig()
        config.AUTO_MERGE = True
        pr_data = {"number": 123, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-123", "sha": head_sha}}

        def confirmed_resolution(*_args, **_kwargs):
            client.resolve_review_thread(claimed.thread_id)
            return [claimed.thread_id]

        with (
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=ClaimedReviewThreadGateState(claimed=(claimed,))),
            patch(
                "auto_coder.pr_processor._get_published_adversarial_validation_status",
                side_effect=[("INCONCLUSIVE", None), ("INCONCLUSIVE", None), ("PASS", None)],
            ),
            patch(
                "auto_coder.pr_processor._get_published_adversarial_validation_comment",
                side_effect=[("old INCONCLUSIVE review", None), (f"new durable PASS\n{fingerprint}", None)],
            ),
            patch("auto_coder.pr_processor.run_adversarial_validation", return_value=validation) as run_validation,
            patch(
                "auto_coder.pr_processor.publish_adversarial_review",
                side_effect=[
                    ReviewPublicationResult(False, "APPROVE", "response timeout after POST"),
                    ReviewPublicationResult(True, "APPROVE", ""),
                ],
            ),
            patch("auto_coder.pr_processor.resolve_addressed_review_threads", side_effect=confirmed_resolution) as resolve_threads,
            patch("auto_coder.pr_processor.isolated_pr_head_worktree"),
            patch("auto_coder.pr_processor._merge_pr", return_value=True) as merge_pr,
        ):
            first_actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})
            assert merge_pr.call_count == 0
            second_actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert any("Reopened 1 review thread" in action for action in first_actions)
        assert any("saved PASS still has an unresolved provenance thread" in action for action in second_actions)
        assert run_validation.call_count == 2
        assert resolve_threads.call_count == 2
        merge_pr.assert_called_once()
        assert any("Successfully merged PR #123" in action for action in second_actions)

    @pytest.mark.usefixtures("claimed_thread_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor._get_claimed_review_thread_state")
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "APPROVE", ""))
    @patch("auto_coder.pr_processor.resolve_addressed_review_threads")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_claimed_thread_allows_validation_and_gets_resolved(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_resolve,
        mock_publish,
        mock_adv_val,
        mock_claimed_state,
        mock_checks,
        mock_mergeable,
        mock_exit_if_in_progress,
    ):
        from auto_coder.adversarial_validator import ReviewThreadDisposition
        from auto_coder.pr_processor import ClaimedReviewThreadGateState
        from auto_coder.review_thread_validation import ClaimedReviewThread

        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_worktree.return_value.__enter__.return_value = "/tmp/worktree"
        claimed = ClaimedReviewThread(thread_id="thread-1", root_comment_database_id=1, root_author_login="chatgpt-codex-connector[bot]", original_finding="finding", discussion="discussion")
        mock_claimed_state.return_value = ClaimedReviewThreadGateState(claimed=(claimed,), has_blocking_unresolved=False)
        mock_merge_pr.return_value = True
        mock_resolve.return_value = ["thread-1"]
        mock_adv_val.return_value = AdversarialValidationResult(
            result="PASS",
            summary="Pass",
            findings=[],
            thread_dispositions=[ReviewThreadDisposition(thread_id="thread-1", status="ADDRESSED", rationale="Verified fix", evidence="Reproduced original path; now passes")],
        )

        config = AutomationConfig()
        config.AUTO_MERGE = True
        pr_data = {"number": 123, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-123", "sha": "123abc456"}}

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pull_request.return_value = {"head": {"sha": "123abc456"}}
        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert any("claimed-addressed review thread" in a for a in actions)
        mock_adv_val.assert_called_once()
        _, call_kwargs = mock_adv_val.call_args
        assert "thread-1" in call_kwargs["claimed_review_threads_section"]
        mock_resolve.assert_called_once()
        resolve_args = mock_resolve.call_args[0]
        assert resolve_args[4] == (claimed,)
        assert any("Resolved 1 claimed review thread" in a for a in actions)
        assert any("Successfully merged PR #123" in a for a in actions)
        mock_merge_pr.assert_called_once()

    @pytest.mark.usefixtures("claimed_thread_specification")
    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor._get_claimed_review_thread_state")
    @patch("auto_coder.pr_processor.run_adversarial_validation")
    @patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "APPROVE", ""))
    @patch("auto_coder.pr_processor.resolve_addressed_review_threads")
    @patch("auto_coder.pr_processor.isolated_pr_head_worktree")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_stale_resolution_rollback_failure_blocks_merge(
        self,
        mock_merge_pr,
        mock_worktree,
        mock_resolve,
        mock_publish,
        mock_adv_val,
        mock_claimed_state,
        mock_checks,
        mock_mergeable,
        mock_exit_if_in_progress,
    ):
        """[P1] A stale-resolution rollback that could not be confirmed must
        block merge for this run rather than being logged and ignored."""
        from auto_coder.adversarial_validator import ReviewThreadDisposition
        from auto_coder.pr_processor import ClaimedReviewThreadGateState
        from auto_coder.review_thread_validation import ClaimedReviewThread, StaleReviewThreadResolutionError

        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_worktree.return_value.__enter__.return_value = "/tmp/worktree"
        claimed = ClaimedReviewThread(thread_id="thread-1", root_comment_database_id=1, root_author_login="chatgpt-codex-connector[bot]", original_finding="finding", discussion="discussion")
        mock_claimed_state.return_value = ClaimedReviewThreadGateState(claimed=(claimed,), has_blocking_unresolved=False)
        mock_adv_val.return_value = AdversarialValidationResult(
            result="PASS",
            summary="Pass",
            findings=[],
            thread_dispositions=[ReviewThreadDisposition(thread_id="thread-1", status="ADDRESSED", rationale="Verified fix", evidence="Reproduced original path; now passes")],
        )
        mock_resolve.side_effect = StaleReviewThreadResolutionError("thread-1", "owner/repo", 123)

        config = AutomationConfig()
        config.AUTO_MERGE = True
        pr_data = {"number": 123, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-123", "sha": "123abc456"}}

        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []
        client.get_pull_request.return_value = {"head": {"sha": "123abc456"}}
        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert any("stale head" in a and "thread-1" in a for a in actions)
        mock_merge_pr.assert_not_called()

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_persisted_stale_blocker_refuses_merge_on_a_later_run_and_clears_once_reverted(self, mock_merge_pr, mock_exit_if_in_progress, tmp_path, monkeypatch):
        """[P1] A rollback failure persisted by an earlier run must block a
        later, separate `_handle_pr_merge()` invocation immediately —
        bypassing CI/mergeability checks entirely, since GitHub's own
        unresolved-thread state can no longer be trusted for this PR — and
        must stop blocking only once a later retry is confirmed."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        from auto_coder.review_thread_validation import ClaimedReviewThread, StaleReviewThreadRegistry

        StaleReviewThreadRegistry().record("owner/repo", 123, "thread-1")

        config = AutomationConfig()
        config.AUTO_MERGE = True
        pr_data = {"number": 123, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-123", "sha": "123abc456"}}

        # Run 1: the blocker is still there and the rollback retry still fails.
        claimed = [ClaimedReviewThread(thread_id="thread-1", root_comment_database_id=1)]
        client = _closure_client(claimed)
        client.remote_threads[0].is_resolved = True
        client.unresolve_review_thread.side_effect = Exception("still failing")
        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert any("thread(s) thread-1" in a and "stale head" in a for a in actions)
        mock_merge_pr.assert_not_called()
        mock_exit_if_in_progress.assert_not_called()  # blocked before even reaching CI checks
        assert StaleReviewThreadRegistry().pending_for_pr("owner/repo", 123) == ["thread-1"]
        client.unresolve_review_thread.assert_called_once_with("thread-1", stale_rollback=True)

        # Run 2: this time the retry succeeds, clearing the blocker; normal
        # processing (CI checks, etc.) resumes.
        mock_exit_if_in_progress.return_value = True
        client2 = _closure_client(claimed)
        client2.remote_threads[0].is_resolved = True
        _handle_pr_merge(client2, "owner/repo", pr_data, config, {})

        mock_exit_if_in_progress.assert_called_once()
        assert StaleReviewThreadRegistry().pending_for_pr("owner/repo", 123) == []
        assert client2.remote_threads[0].is_resolved is False
        client2.unresolve_review_thread.assert_called_once_with("thread-1", stale_rollback=True)

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_corrupt_stale_registry_refuses_merge_rather_than_looking_empty(self, mock_merge_pr, mock_exit_if_in_progress, tmp_path, monkeypatch):
        """[P1] A registry file that exists but cannot be parsed must never be
        treated as "no blockers" — it may be hiding a real stale-resolution
        blocker — so merge must be refused before CI checks run."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        (tmp_path / ".auto-coder").mkdir(parents=True, exist_ok=True)
        (tmp_path / ".auto-coder" / "stale_review_threads.json").write_text("{not valid json", encoding="utf-8")

        config = AutomationConfig()
        config.AUTO_MERGE = True
        pr_data = {"number": 123, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-123", "sha": "123abc456"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert any("registry could not be read" in a for a in actions)
        mock_merge_pr.assert_not_called()
        mock_exit_if_in_progress.assert_not_called()

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_github_side_marker_alone_blocks_a_fresh_run_with_no_local_state(self, mock_merge_pr, mock_exit_if_in_progress, tmp_path, monkeypatch):
        """[P1] Models: resolve -> head advances -> unresolve retries exhausted
        -> registry.record() itself also fails (disk full/permissions), so no
        local state survives. A brand-new `_handle_pr_merge()` invocation with
        an empty local registry (simulating a process restart) must still
        discover the durable GitHub-side marker and refuse to merge until the
        stale thread is confirmed unresolved."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        # No local registry file at all — models the write having failed and
        # the process having restarted with zero in-memory state.

        config = AutomationConfig()
        config.AUTO_MERGE = True
        pr_data = {"number": 123, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-123", "sha": "123abc456"}}

        client = controller_github_mock()
        client.get_authenticated_user_login.return_value = "agent[bot]"
        client.get_pr_review_threads_strict.return_value = [
            ReviewThread(
                id="thread-1",
                is_resolved=True,  # GitHub still reports it resolved (the false-success state)
                comments=[
                    ReviewThreadComment(database_id=1, body="finding", author_login="chatgpt-codex-connector[bot]"),
                    ReviewThreadComment(database_id=2, body="<!-- auto-coder-stale-review-thread-blocker:v1 -->", author_login="agent[bot]"),
                ],
            )
        ]
        client.unresolve_review_thread.side_effect = Exception("still failing")

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert any("thread(s) thread-1" in a and "stale head" in a for a in actions)
        mock_merge_pr.assert_not_called()
        mock_exit_if_in_progress.assert_not_called()

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress")
    @patch("auto_coder.pr_processor._merge_pr")
    def test_github_marker_scan_failure_blocks_merge(self, mock_merge_pr, mock_exit_if_in_progress, tmp_path, monkeypatch):
        """[P1] Regression oracle: an empty local registry (nothing persisted
        for this PR) plus a GitHub-side marker scan that raises must still
        refuse to merge — the scan failure must fail closed exactly like a
        corrupt local registry, never be silently treated as "no marker-only
        blockers", since it may be the only surviving evidence of a stale
        resolution."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        # No local registry file at all — empty local state.

        config = AutomationConfig()
        config.AUTO_MERGE = True
        pr_data = {"number": 123, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-123", "sha": "123abc456"}}

        client = controller_github_mock()
        client.get_pr_review_threads_strict.side_effect = Exception("transient GitHub API error")

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert any("registry could not be read" in a or "stale-resolution markers" in a for a in actions)
        mock_merge_pr.assert_not_called()
        mock_exit_if_in_progress.assert_not_called()

    @patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
    @patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
    @patch("auto_coder.pr_processor._check_github_actions_status")
    @patch("auto_coder.pr_processor._get_claimed_review_thread_state")
    def test_blocking_unresolved_thread_still_blocks_merge(
        self,
        mock_claimed_state,
        mock_checks,
        mock_mergeable,
        mock_exit_if_in_progress,
    ):
        from auto_coder.pr_processor import ClaimedReviewThreadGateState

        mock_checks.side_effect = authoritative_ci_status(success=True, ids=[1])
        mock_claimed_state.return_value = ClaimedReviewThreadGateState(has_blocking_unresolved=True)

        config = AutomationConfig()
        config.AUTO_MERGE = True
        pr_data = {"number": 123, "body": "Fixes #99", "labels": [], "head": {"ref": "feature-123", "sha": "123abc456"}}
        client = controller_github_mock()
        client.get_pr_review_threads_strict.return_value = []

        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {})

        assert any("Skipping merge for PR #123 due to unresolved review threads" in a for a in actions)
