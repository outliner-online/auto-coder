"""Ordinary CI repair keeps native acceptance separate from a refused notice."""

from dataclasses import dataclass, field, replace
from unittest.mock import patch

import httpx
import pytest

from auto_coder import pr_processor
from auto_coder.automation_config import AutomationConfig
from auto_coder.execution_trace import Outcome, TraceCollector, get_trace_collector
from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.github_pending_work import PendingReason, PendingWorkStore, get_pending_work_store
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.util.github_action import DetailedChecksResult, GitHubActionsStatusResult
from auto_coder.util.github_request_outcome import DeliveryCertainty, DiagnosticTransport, GitHubApiOutcome, GitHubRequestContext, GitHubRequestError, GitHubRequestOutcome, GitHubResponseMetadata, RequestProvenance
from tests.test_ci_repair_feedback import isolated_ci_feedback_runtime, native_ci_repair  # noqa: F401
from tests.test_codex_cloud_pr_ci_flow import _failed_observation
from tests.test_dashboard_observability import _mounted_detail
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_scoped_review_followup import HEAD, PR, REPO

pytestmark = pytest.mark.pr_repair_contract


@dataclass
class CommentAuthority:
    authority: str = "fixture-controller-app-installation"
    token: str = "fixture-installation-token"
    scopes: list[dict[str, str]] = field(default_factory=list)

    def credential_for(self, repository, permissions):
        assert repository == REPO
        assert permissions == {"issues": "write"}
        self.scopes.append(dict(permissions))
        return ControllerCredential(self.token, "app", repository=repository, permissions=tuple(sorted(permissions.items())), authority_key=self.authority)


@dataclass
class CommentTransport:
    status: int = 403
    remaining: int = 3008
    message: str = "Resource not accessible by integration"
    writes: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request):
        assert request.method == "POST"
        assert request.url == f"https://api.github.com/repos/{REPO}/issues/{PR}/comments"
        self.writes.append(request)
        return httpx.Response(self.status, json={"message": self.message, "id": 99}, headers={"X-RateLimit-Remaining": str(self.remaining)}, request=request)


@pytest.fixture
def notification_flow(native_ci_repair, monkeypatch):
    harness = native_ci_repair
    github = harness.github
    authority = CommentAuthority()
    transport = CommentTransport()
    client = GitHubClient(auth_provider=authority, repository=REPO)
    wire = httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(transport), None, None, "ghapi", "https://api.github.com"))
    monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: wire)
    github.authority_key_for.side_effect = client.authority_key_for
    github.add_comment_to_pr.side_effect = client.add_comment_to_pr
    github.get_pull_request_metadata_strict.return_value.update(changed_files=1, draft=False, mergeable=True)
    github.get_pr_review_threads_strict.return_value = []
    pr_processor._get_claimed_review_thread_state.return_value = pr_processor.ClaimedReviewThreadGateState()
    status = GitHubActionsStatusResult(success=False, ids=[300], in_progress=False, observation=_failed_observation(PR, HEAD))
    pr_processor._check_github_actions_status.side_effect = lambda *args, **kwargs: status
    monkeypatch.setattr(pr_processor, "get_detailed_checks_from_history", lambda *args, **kwargs: DetailedChecksResult(success=False, total_checks=1, failed_checks=[{"name": "Tests", "conclusion": "failure"}], all_checks=[{"name": "Tests", "conclusion": "failure"}], has_in_progress=False))
    config = AutomationConfig()
    config.CHECK_LABELS = False
    monkeypatch.setattr(TraceCollector, "_instance", None)

    def run():
        with get_trace_collector().start_execution(REPO, "pr", PR, origin="durable-invalidation-worker"):
            result = pr_processor.process_pull_request(github, config, REPO, dict(github.get_pull_request_metadata_strict.return_value))
        assert result.error is None, result
        assert any("Confirmed continuation delivery" in action for action in result.actions_taken), result.actions_taken
        if any("forbidden" in action or "Failed to post comment" in action for action in result.actions_taken):
            assert not any(action.startswith("Posted comment on PR #") for action in result.actions_taken), result.actions_taken
        return result

    yield harness, authority, transport, run
    wire.close()


def test_forbidden_notice_survives_ordinary_reconciliation_and_reconstruction(notification_flow, monkeypatch):
    harness, authority, transport, run = notification_flow
    first = run()
    assert len(transport.writes) == 1
    harness.wham.send_follow_up.assert_called_once()
    native = harness.journal.read_bytes()
    operations = harness.operations()
    authority.token = "renewed-fixture-installation-token"
    replay = run()
    assert len(transport.writes) == 1
    assert any("refused by GitHub (forbidden)" in action for action in first.actions_taken)
    store = get_pending_work_store(REPO)
    rows = [row for row in store.all_pending() if row.identity.stage == "codex-ci-status-notification"]
    assert len(rows) == 1
    refusal = rows[0]
    assert refusal.reason is PendingReason.FORBIDDEN
    assert refusal.not_before == 0 and refusal.throttle_attempts == 0
    assert refusal.unfinished_effects == ("publish-status-comment",)
    assert not refusal.automatically_retryable
    assert any("remains forbidden" in action and "no comment attempted" in action for action in replay.actions_taken)
    reopened = PendingWorkStore(store.db_path, repository=REPO)
    monkeypatch.setattr(pr_processor, "get_pending_work_store", lambda repo: reopened)
    restored = run()
    assert any("remains forbidden" in action for action in restored.actions_taken)
    assert reopened.get(refusal.identity) == refusal
    assert len(transport.writes) == 1
    harness.wham.send_follow_up.assert_called_once()
    assert harness.journal.read_bytes() == native
    assert harness.operations() == operations
    harness.github.get_pr_comments.assert_called_once_with(REPO, PR)
    assert len(harness.clients) == 6 and len({id(client) for client in harness.clients}) == 6
    assert all(scope == {"issues": "write"} for scope in authority.scopes)
    harness.github.merge_pull_request.assert_not_called()

    snapshot = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=PR)
    refused = [event for event in snapshot.events if event.stage_id == "pr.ci-repair-notification"]
    assert len(refused) == 3
    assert [event.facts["retained"] for event in refused] == [False, True, True]
    assert refused[0].outcome == Outcome.BLOCKED.value
    assert refused[0].facts["notification_outcome"] == "forbidden"
    assert refused[0].facts["delivery_confirmed"] is True
    assert refused[-1].facts["retained"] is True
    accepted = [event for event in snapshot.events if event.stage_id == "pr.ci-repair-request"]
    assert len(accepted) == 3 and all(event.outcome == Outcome.ACCEPTED_HANDOFF.value for event in accepted)
    assert refused[0].facts["native_request_identity"] == accepted[0].facts["native_request_identity"]
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "pr", PR)
    assert "CI repair notice refused" in diagram
    rendered = "\n".join(str(call.kwargs.get("rows", [])) for call in ui.table.call_args_list)
    assert "forbidden" in rendered and "notification_outcome" in rendered

    # Same text and head, different accepted native CI delivery: still eligible.
    harness.api.failure_attempt = 2
    transport.status = 201
    new = run()
    assert any("Posted comment" in action for action in new.actions_taken)
    assert len(transport.writes) == 2
    assert harness.wham.send_follow_up.call_count == 2
    assert reopened.get(refusal.identity) == refusal


@pytest.mark.parametrize("change", ["reporting-authority", "stale-request"])
def test_retained_refusal_does_not_describe_a_different_current_notice(notification_flow, monkeypatch, change):
    harness, authority, transport, run = notification_flow
    first = run()
    assert any("refused by GitHub (forbidden)" in action for action in first.actions_taken)
    assert len(transport.writes) == 1
    harness.wham.send_follow_up.assert_called_once()
    native = harness.journal.read_bytes()
    operations = harness.operations()
    store = get_pending_work_store(REPO)
    refusals = [row for row in store.all_pending() if row.identity.stage == "codex-ci-status-notification"]
    assert len(refusals) == 1
    refusal = refusals[0]
    assert refusal.reason is PendingReason.FORBIDDEN
    reopened = PendingWorkStore(store.db_path, repository=REPO)
    monkeypatch.setattr(pr_processor, "get_pending_work_store", lambda repo: reopened)

    if change == "reporting-authority":
        # Change the provider-issued actor namespace, not just its renewable token.
        authority.authority = "fixture-other-controller-app-installation"
        authority.token = "fixture-other-installation-token"
    else:
        # The old, genuinely refused request remains persisted while a distinct
        # eligible native CI attempt obtains its own acceptance through the sender.
        harness.api.failure_attempt = 2
    transport.status = 201
    current = run()
    posted = f"Posted comment on PR #{PR} stating that a fix has been requested from Codex Cloud"
    assert current.actions_taken.count(posted) == 1
    assert not any("forbidden" in action or "Failed to post comment" in action for action in current.actions_taken)
    assert len(transport.writes) == 2
    assert transport.writes[-1].headers["Authorization"] == f"Bearer {authority.token}"
    assert all(scope == {"issues": "write"} for scope in authority.scopes)
    assert reopened.get(refusal.identity) == refusal
    assert [row for row in reopened.all_pending() if row.identity.stage == "codex-ci-status-notification"] == [refusal]

    snapshot = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=PR)
    accepted = [event for event in snapshot.events if event.stage_id == "pr.ci-repair-request"]
    assert len(accepted) == 2 and all(event.outcome == Outcome.ACCEPTED_HANDOFF.value for event in accepted)
    notices = [event for event in snapshot.events if event.stage_id == "pr.ci-repair-notification"]
    assert len(notices) == 1
    assert notices[0].outcome == Outcome.BLOCKED.value
    assert notices[0].facts["native_request_identity"] == accepted[0].facts["native_request_identity"]
    assert notices[0].facts["retained"] is False
    if change == "reporting-authority":
        assert accepted[1].facts["native_request_identity"] == accepted[0].facts["native_request_identity"]
        harness.wham.send_follow_up.assert_called_once()
        assert harness.journal.read_bytes() == native
        assert harness.operations() == operations
    else:
        assert accepted[1].facts["native_request_identity"] != accepted[0].facts["native_request_identity"]
        assert harness.wham.send_follow_up.call_count == 2
    harness.github.merge_pull_request.assert_not_called()


@pytest.mark.parametrize("status,remaining,message", [(403, 0, "API rate limit exceeded"), (403, 100, "secondary rate limit"), (500, 100, "Server error")])
def test_non_forbidden_notice_keeps_existing_publication_retry(notification_flow, status, remaining, message):
    harness, _authority, transport, run = notification_flow
    transport.status, transport.remaining, transport.message = status, remaining, message
    assert any("Failed to post comment" in action for action in run().actions_taken)
    assert any("Failed to post comment" in action for action in run().actions_taken)
    assert len(transport.writes) == 2
    harness.wham.send_follow_up.assert_called_once()
    assert not [row for row in get_pending_work_store(REPO).all_pending() if row.identity.stage == "codex-ci-status-notification"]


@pytest.mark.parametrize("mismatch", ["read", "other_pr", "other_repository", "indeterminate", "cache"])
def test_uncorrelated_forbidden_never_becomes_this_notice_refusal(notification_flow, mismatch):
    harness, _authority, transport, run = notification_flow
    context = GitHubRequestContext("fixture-operation", "fixture-attempt", "ghapi", "https://api.github.com", "POST", "mutation", f"/repos/{REPO}/issues/{{id}}/comments", REPO, str(PR))
    outcome = GitHubRequestOutcome(context, 403, GitHubApiOutcome.FORBIDDEN, RequestProvenance.NETWORK, DeliveryCertainty.HTTP_RESPONSE_RECEIVED, GitHubResponseMetadata(rate_limit_remaining=3008), 1.0)
    if mismatch == "read":
        outcome = replace(outcome, context=replace(context, method="GET", kind="read"))
    elif mismatch == "other_pr":
        outcome = replace(outcome, context=replace(context, item=str(PR + 1)))
    elif mismatch == "other_repository":
        outcome = replace(outcome, context=replace(context, repository="other/repo"))
    elif mismatch == "indeterminate":
        outcome = replace(outcome, delivery=DeliveryCertainty.INDETERMINATE)
    else:
        outcome = replace(outcome, provenance=RequestProvenance.LOCAL_CACHE)
    harness.github.get_pr_comments.side_effect = GitHubRequestError(outcome)
    for _ in range(2):
        assert any("Failed to post comment" in action for action in run().actions_taken)
    assert harness.github.get_pr_comments.call_count == 2
    assert transport.writes == []
    harness.wham.send_follow_up.assert_called_once()
    assert not [row for row in get_pending_work_store(REPO).all_pending() if row.identity.stage == "codex-ci-status-notification"]


def test_indeterminate_comment_reconciles_visible_readback_without_provider_resend(notification_flow):
    harness, _authority, transport, run = notification_flow

    def uncertain_comment(repository, number, body):
        assert (repository, number) == (REPO, PR)
        # A lost response is not evidence that the optional write did not land.
        harness.github.get_pr_comments.return_value = [{"id": 99, "body": body}]
        raise httpx.ReadTimeout("fixed local lost comment response")

    harness.github.add_comment_to_pr.side_effect = uncertain_comment
    assert any("Failed to post comment" in action for action in run().actions_taken)
    assert any("Skipped duplicate" in action for action in run().actions_taken)
    harness.github.add_comment_to_pr.assert_called_once()
    harness.wham.send_follow_up.assert_called_once()
    assert transport.writes == []
    assert not [row for row in get_pending_work_store(REPO).all_pending() if row.identity.stage == "codex-ci-status-notification"]
