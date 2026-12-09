"""Ordinary review repair retains App authority through the native owner fence."""

from dataclasses import dataclass, replace
from unittest.mock import Mock, patch

import httpx
import pytest

from auto_coder import managed_implementation_handoff, pr_processor
from auto_coder.automation_config import AutomationConfig
from auto_coder.codex_cloud_client import _codex_followup_state_path, _load_pending_followups
from auto_coder.codex_wham_client import FollowUpDeliveryOutcome, FollowUpDeliveryResult
from auto_coder.codex_work_fence import CodexWorkFence
from auto_coder.execution_trace import Outcome
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.util.gh_cache import GitHubClient, ReviewThread
from tests.test_controller_issue_pr_auth import RenewableProvider
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_scoped_review_followup import HEAD, PR, REPO, TASK


@dataclass
class AppReviewRepair:
    github: GitHubClient
    data: dict
    old: ReviewThread
    new: ReviewThread
    wham: Mock
    checks: Mock
    guard_checks: Mock
    stages: Mock

    def submit(self, threads=None):
        selected = threads or (self.old,)
        config = AutomationConfig()
        config.AUTO_MERGE = True
        gate = pr_processor.ClaimedReviewThreadGateState(unresolved=selected, blocking_unresolved=selected, has_blocking_unresolved=True)
        outcomes = []
        delegate = pr_processor._delegate_cloud_review_thread_repair

        def deliver(*args, **kwargs):
            outcome = delegate(*args, **kwargs)
            outcomes.append(outcome)
            return outcome

        with (
            patch.object(pr_processor, "_get_claimed_review_thread_state", return_value=gate),
            patch.object(pr_processor, "_delegate_cloud_review_thread_repair", side_effect=deliver),
        ):
            result = pr_processor._handle_pr_merge(self.github, REPO, self.data, config, {})
        assert len(outcomes) == 1, result
        return outcomes[0]


@pytest.fixture
def app_review(ordinary, monkeypatch):
    _run, old, new, wham, native, _incarnation = ordinary
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(GitHubClient, "_instance", None)

    def no_network(*args, **kwargs):
        pytest.fail("Unexpected network request")

    def no_legacy():
        pytest.fail("Ordinary review repair must retain its repository-scoped App client")

    monkeypatch.setattr("socket.socket.connect", no_network)
    monkeypatch.setattr(GitHubClient, "get_instance", staticmethod(no_legacy))
    client = GitHubClient(auth_provider=RenewableProvider(), repository=REPO)
    admitted = native.api_for.side_effect.__self__

    def specification_client(repository, **kwargs):
        assert repository == admitted.pair.specification.canonical_name
        return admitted

    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", specification_client)
    # Use the existing adopted Issue/native review fixtures at the read boundary.
    # Receipt resolution, publication attribution, journal and owner fence stay real.
    for method in (
        "api_for",
        "invalidate_issue_reads_for_adjudication",
        "get_issue_dispatch_snapshot_strict",
        "get_parent_issue_details_strict",
        "get_direct_sub_issues_strict",
        "get_blocked_by_strict",
        "get_authenticated_controller_identity",
        "get_authenticated_user_login",
        "get_pr_comments",
        "get_pr_comments_strict",
        "get_pr_review_threads_strict",
        "get_pr_reviews_strict",
        "get_pr_automation_history_strict",
    ):
        monkeypatch.setattr(client, method, getattr(native, method))
    data = native.get_pull_request_metadata_strict.return_value

    def request(method, url, **kwargs):
        assert method == "GET"
        assert httpx.URL(url).path == f"/repos/{REPO}/pulls/{PR}"
        assert kwargs["headers"]["Authorization"].startswith("Bearer installation-")
        return httpx.Response(200, json=data, request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", request)
    monkeypatch.setattr(client, "add_comment_to_pr", native.add_comment_to_pr)
    wham.send_follow_up.return_value = FollowUpDeliveryResult(FollowUpDeliveryOutcome.DELIVERED, 200)
    with (
        patch.object(managed_implementation_handoff, "require_cloud_issue_receipt", wraps=managed_implementation_handoff.require_cloud_issue_receipt) as checks,
        patch.object(pr_processor, "_pr_automation_decision", wraps=pr_processor._pr_automation_decision) as guard_checks,
        patch.object(pr_processor, "_record_pr_stage", wraps=pr_processor._record_pr_stage) as stages,
    ):
        yield AppReviewRepair(client, data, old, new, wham, checks, guard_checks, stages)


def test_app_review_repair_checks_same_authority_and_delivers_once(app_review, monkeypatch):
    case = app_review
    execute = CodexWorkFence.execute
    receipt_counts = []

    def observed_execute(fence, *args, **kwargs):
        before = case.checks.call_count
        result = execute(fence, *args, **kwargs)
        receipt_counts.append((before, case.checks.call_count))
        return result

    monkeypatch.setattr(CodexWorkFence, "execute", observed_execute)
    result = case.submit()
    assert result.delivered, result
    assert len(receipt_counts) == 1
    before, after = receipt_counts[0]
    assert after == before + 1
    # The last two checks are fence construction and the check under its lock.
    assert case.checks.call_count >= 2
    first, immediate = case.checks.call_args_list[-2:]
    assert first.args == immediate.args
    assert all(call.args[1] is case.github for call in case.checks.call_args_list)
    run, authority = first.args
    assert authority is case.github
    assert (run.repo_name, run.issue_number, run.task_id) == (REPO, 9, TASK)
    assert case.guard_checks.call_count >= 2
    assert all(call.args[0] is case.github for call in case.guard_checks.call_args_list)
    case.wham.send_follow_up.assert_called_once()
    assert case.wham.send_follow_up.call_args.kwargs["task_id"] == TASK
    journal = _codex_followup_state_path(REPO)
    records = _load_pending_followups(journal)
    assert len(records) == 1
    receipt = next(iter(records.values()))
    assert (receipt.status, receipt.repair_repository, receipt.repair_pr_number, receipt.repair_head_sha) == ("delivered", REPO, PR, HEAD)
    before = journal.read_bytes()
    repeated = case.submit()
    assert not repeated.delivered and repeated.deferred, repeated
    case.wham.send_follow_up.assert_called_once()
    assert journal.read_bytes() == before
    delegations = [call.args for call in case.stages.call_args_list if call.args[1] == "pr.repair-delegation"]
    assert [call[3] for call in delegations] == [Outcome.ACCEPTED_HANDOFF, Outcome.DEFERRED]
    assert all(call[4]["effect"] == "review-thread-repair" for call in delegations)


@pytest.mark.parametrize("change", ["head-ref", "repository", "adoption", "missing-admission", "owner", "refused"])
def test_app_review_repair_final_changes_never_post(app_review, monkeypatch, change):
    case = app_review
    execute = CodexWorkFence.execute
    entered = []

    def changed_execute(fence, *args, **kwargs):
        entered.append(True)
        if change == "head-ref":
            case.data["head"]["ref"] = "different-branch"
        elif change == "repository":
            case.data["head"]["repo"]["full_name"] = "other/repo"
        elif change in {"adoption", "missing-admission"}:
            # Change the admitted run captured by the real fence lookup.
            run = case.checks.call_args.args[0]
            run.adoption_id = "wrong-adoption" if change == "adoption" else ""
        elif change == "owner":
            slots = ImplementationSlotRepository(REPO, 1)
            slots.release(ImplementationOwner("issue", 9))
            assert slots.reserve(ImplementationOwner("issue", 9))
            slots.establish_incarnation(ImplementationOwner("issue", 9))
        else:
            assess = pr_processor._pr_automation_decision
            monkeypatch.setattr(pr_processor, "_pr_automation_decision", lambda *a, **k: replace(assess(*a, **k), disposition="stopped", reason="Controlled final refusal"))
        return execute(fence, *args, **kwargs)

    monkeypatch.setattr(CodexWorkFence, "execute", changed_execute)
    result = case.submit()
    assert entered == [True], result
    assert not result.delivered, result
    case.wham.send_follow_up.assert_not_called()
    assert not _load_pending_followups(_codex_followup_state_path(REPO))


def test_app_review_repair_unknown_history_never_replays_or_sends_new_work(app_review):
    case = app_review
    case.wham.send_follow_up.return_value = FollowUpDeliveryResult(FollowUpDeliveryOutcome.INDETERMINATE, 502)
    first = case.submit()
    assert not first.delivered, first
    case.wham.send_follow_up.assert_called_once()
    journal = _codex_followup_state_path(REPO)
    records = _load_pending_followups(journal)
    assert len(records) == 1
    assert next(iter(records.values())).status == "indeterminate"
    before = journal.read_bytes()
    case.wham.reconcile_follow_up.return_value = None
    for threads in ((case.old,), (case.old, case.new), (case.new,)):
        result = case.submit(threads)
        assert not result.delivered, result
        case.wham.send_follow_up.assert_called_once()
        assert journal.read_bytes() == before
