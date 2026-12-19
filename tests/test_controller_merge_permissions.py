"""Issue #3078: local issuer and HTTP fixtures through the production merge entry."""

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest

from auto_coder import pr_processor
from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine, _MergeOperationResumeHandler
from auto_coder.execution_trace import Outcome, TraceCollector
from auto_coder.github_app_reviewer import GitHubAppReviewer, ReviewerAppConfig
from auto_coder.github_controller_auth import ControllerAppConfig, GitHubAppControllerAuth
from auto_coder.linked_issue_closure import CloseState, LinkedIssueClosureStore, NotificationState
from auto_coder.merge_operation_scheduler import RESUME_RETRY_INTERVAL_SECONDS, MergeOperationScheduler
from auto_coder.merge_operation_state import ConfirmationSource, EffectName, EffectSenderBinding, EffectState, MergeOperationIdentity, MergeOperationStore, OperationStatus
from auto_coder.pr_processor import _close_linked_issues
from auto_coder.specification_product_merge import ProductMergeOutcome
from auto_coder.util.gh_cache import GitHubClient
from tests.pr_automation_fakes import install_pr_history
from tests.test_dashboard_observability import _mounted_detail

REPOSITORY = "owner/repo"
HEAD = "a" * 40
IDENTITY = MergeOperationIdentity("https://api.github.com", REPOSITORY, 7)


@dataclass
class MergeFixture:
    store: MergeOperationStore
    client: GitHubClient
    close_issues: Mock
    contents_available: bool = True
    merge_response: dict = field(default_factory=lambda: {"merged": True, "sha": "merge-commit"})
    merge_status: int = 200
    pr: dict = field(default_factory=lambda: {"number": 7, "user": {"login": "controller[bot]", "id": 12}, "body": "<!-- auto-coder -->", "head": {"sha": HEAD, "ref": "issue-7"}, "merged": False})
    mint_requests: list[tuple[str, dict]] = field(default_factory=list)
    reads: list[httpx.Request] = field(default_factory=list)
    writes: list[httpx.Request] = field(default_factory=list)

    def run(self) -> bool:
        return pr_processor._merge_pr(REPOSITORY, 7, {}, AutomationConfig(), github_client=self.client, expected_head_sha=HEAD)

    def operation(self):
        return self.store.get(IDENTITY)

    def auth(self, request: httpx.Request) -> httpx.Response:
        """Fake issuer; production providers still validate identities and grants."""
        role = "reviewer" if request.headers["Authorization"] == "Bearer fixture-reviewer-jwt" else "controller"
        app_id, installation_id = (20, 21) if role == "reviewer" else (10, 11)
        path = request.url.path
        if path == "/app":
            body = {"id": app_id, "slug": role}
        elif path == f"/repos/{REPOSITORY}/installation":
            body = {"id": installation_id}
        elif path == "/users/controller[bot]":
            body = {"login": "controller[bot]", "id": 12}
        elif path == f"/app/installations/{installation_id}/access_tokens":
            payload = json.loads(request.content)
            self.mint_requests.append((role, payload))
            permissions = payload["permissions"]
            if role == "controller" and "contents" in permissions and not self.contents_available:
                permissions = {"contents": "read"}
            scope = "merge" if "contents" in payload["permissions"] else "read"
            body = {
                "token": f"fixture-{role}-{scope}",
                "expires_at": "2100-01-01T00:00:00Z",
                "permissions": permissions,
                "repository_selection": "selected",
                "repositories": [{"full_name": REPOSITORY}],
            }
        else:
            raise AssertionError(f"Unexpected issuer request: {request.method} {path}")
        return httpx.Response(200, json=body, request=request)

    def github(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.github.com"
        if request.method == "GET":
            self.reads.append(request)
            assert request.headers["Authorization"] == "Bearer fixture-controller-read"
            if request.url.path == f"/repos/{REPOSITORY}/pulls/7":
                body = self.pr
            else:
                assert request.url.path == f"/repos/{REPOSITORY}/pulls/7/reviews"
                body = []
            return httpx.Response(200, json=body, request=request)
        self.writes.append(request)
        if request.url.path.endswith("/merge"):
            assert request.method == "PUT"
            assert request.headers["Authorization"] == "token fixture-controller-merge"
            return httpx.Response(self.merge_status, json=self.merge_response, request=request)
        assert request.method == "POST"
        assert request.url.path == f"/repos/{REPOSITORY}/pulls/7/reviews"
        assert request.headers["Authorization"] == "token fixture-reviewer-read"
        return httpx.Response(200, json={"id": 25, "user": {"login": "reviewer[bot]"}, "state": "APPROVED", "commit_id": HEAD}, request=request)


@pytest.fixture
def merge_fixture(tmp_path, monkeypatch):
    # No keys/configuration are read; both JWTs and every HTTP response are synthetic.
    provider = GitHubAppControllerAuth(REPOSITORY, ControllerAppConfig(10, Path("/unused-controller-key")), httpx.Client(), "https://api.github.com", lambda: 1_800_000_000.0)
    monkeypatch.setattr(provider, "_jwt", lambda: "fixture-controller-jwt")
    client = GitHubClient(auth_provider=provider, repository=REPOSITORY)
    install_pr_history(client, HEAD)
    fixture = MergeFixture(MergeOperationStore(db_path=tmp_path / "merge.db"), client, Mock())
    provider._client.close()
    provider._client = httpx.Client(transport=httpx.MockTransport(fixture.auth))
    reviewer = GitHubAppReviewer(ReviewerAppConfig(app_id="20", private_key_path=Path("/unused-reviewer-key")), client=httpx.Client(transport=httpx.MockTransport(fixture.auth)), clock=lambda: 1_800_000_000.0)
    monkeypatch.setattr(reviewer, "_jwt", lambda: "fixture-reviewer-jwt")
    monkeypatch.setattr(pr_processor, "resolve_reviewer_app_identity", lambda repository: reviewer.get_identity())
    monkeypatch.setattr(pr_processor, "resolve_reviewer_mutation_credential", reviewer.terminal_mutation_credential)
    wire = httpx.Client(transport=httpx.MockTransport(fixture.github))
    monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: wire)
    monkeypatch.setattr("auto_coder.merge_operation_state.get_merge_operation_store", lambda: fixture.store)
    monkeypatch.setattr(pr_processor, "_is_pr_review_thread_gate_enabled", lambda *args: False)
    monkeypatch.setattr(pr_processor, "get_speculative_jules_lifecycle", lambda *args, **kwargs: None)
    monkeypatch.setattr(pr_processor, "_close_linked_issues", fixture.close_issues)
    yield fixture
    wire.close()
    provider._client.close()
    reviewer._client.close()


@pytest.mark.parametrize("dependency", [False, True])
def test_exact_repository_contents_grant_reaches_real_merge_and_receipt(merge_fixture, dependency):
    fixture = merge_fixture
    if dependency:
        fixture.pr["user"] = {"login": "dependabot[bot]"}
        fixture.pr["body"] = ""
    assert fixture.run() is True
    assert fixture.mint_requests == [
        ("controller", {"repositories": ["repo"], "permissions": {"pull_requests": "read"}}),
        *([("reviewer", {"permissions": {"pull_requests": "write"}})] if dependency else []),
        ("controller", {"repositories": ["repo"], "permissions": {"contents": "write"}}),
    ]
    assert [request.method for request in fixture.writes] == (["POST", "PUT"] if dependency else ["PUT"])
    merge = fixture.writes[-1]
    assert merge.url.path == f"/repos/{REPOSITORY}/pulls/7/merge"
    assert json.loads(merge.content) == {"merge_method": "squash", "sha": HEAD}
    operation = fixture.operation()
    assert operation.status is OperationStatus.MERGE_CONFIRMED
    effect = operation.effect(EffectName.MERGE)
    assert effect.state is EffectState.CONFIRMED_COMPLETE
    assert effect.sender_binding == EffectSenderBinding("controller", IDENTITY.api_origin, REPOSITORY, 10, 11, "controller[bot]")
    assert effect.receipt.confirmation_source is ConfirmationSource.OWN_RESPONSE
    assert effect.receipt.target_head_sha == HEAD
    assert effect.receipt.merge_commit_sha == "merge-commit"
    if dependency:
        approval = operation.effect(EffectName.APPROVAL)
        assert approval.sender_binding == EffectSenderBinding("reviewer", IDENTITY.api_origin, REPOSITORY, 20, 21, "reviewer[bot]")
        assert approval.receipt.reviewer_identity == "reviewer[bot]"
        assert approval.receipt.target_head_sha == HEAD
    fixture.close_issues.assert_called_once_with(REPOSITORY, 7, fixture.client, confirmed_merge_commit_sha="merge-commit")
    assert fixture.reads


def test_missing_contents_grant_never_sends_or_settles(merge_fixture):
    fixture = merge_fixture
    fixture.contents_available = False
    assert fixture.run() is False
    assert fixture.mint_requests[-1] == ("controller", {"repositories": ["repo"], "permissions": {"contents": "write"}})
    assert fixture.writes == []
    effect = fixture.operation().effect(EffectName.MERGE)
    assert effect.state is EffectState.NOT_ATTEMPTED
    assert effect.receipt is None
    assert fixture.operation().status is OperationStatus.WAITING
    fixture.close_issues.assert_not_called()


def test_existing_forbidden_record_is_not_reset_by_contents_grant(merge_fixture):
    fixture = merge_fixture
    fixture.merge_status = 403
    fixture.merge_response = {"message": "Resource not accessible by integration"}
    assert fixture.run() is False
    retained = fixture.operation()
    assert retained.status is OperationStatus.OPERATIONALLY_BLOCKED
    fixture.merge_status = 200
    fixture.merge_response = {"merged": True, "sha": "merge-commit"}
    assert fixture.run() is False
    assert fixture.operation() == retained
    assert len(fixture.writes) == 1
    fixture.close_issues.assert_not_called()


@pytest.mark.parametrize("matching_head", [False, True])
def test_uncertain_delivery_reconciles_read_only_and_only_for_matching_head(merge_fixture, matching_head):
    fixture = merge_fixture
    fixture.merge_response = {"merged": True}  # Missing merge SHA is not completion.
    assert fixture.run() is False
    retained = fixture.operation().effect(EffectName.MERGE)
    assert retained.state is EffectState.DELIVERY_UNKNOWN
    assert retained.receipt is None
    fixture.close_issues.assert_not_called()
    minted = list(fixture.mint_requests)
    fixture.contents_available = False
    fixture.pr.update(merged=True, merge_commit_sha="observed-merge")
    fixture.pr["head"]["sha"] = HEAD if matching_head else "b" * 40
    assert fixture.run() is matching_head
    assert fixture.mint_requests == minted
    assert len(fixture.writes) == 1
    effect = fixture.operation().effect(EffectName.MERGE)
    if matching_head:
        assert effect.state is EffectState.CONFIRMED_COMPLETE
        assert effect.receipt.confirmation_source is ConfirmationSource.STATE_OBSERVATION
        assert effect.receipt.target_head_sha == HEAD
        assert effect.receipt.merge_commit_sha == "observed-merge"
        fixture.close_issues.assert_called_once()
    else:
        assert effect == retained
        fixture.close_issues.assert_not_called()


@pytest.mark.parametrize("lost", [False, True])
def test_worker_recovers_only_journaled_closure_after_restart(merge_fixture, tmp_path, monkeypatch, lost):
    fixture = merge_fixture
    fixture.pr.update(body="Closes #42", state="open")
    monkeypatch.setattr(pr_processor, "_close_linked_issues", _close_linked_issues)
    monkeypatch.setattr("auto_coder.linked_issue_closure.default_linked_issue_closure_path", lambda: tmp_path / "closure.db")
    monkeypatch.setattr(TraceCollector, "_instance", None)
    collector = TraceCollector()
    trace = []
    comments = []
    pages = []
    fail_second_page = False
    issue_path = "/repos/owner/repo/issues/42"
    comment_path = issue_path + "/comments"
    native = {
        "id": 321,
        "body": "Closed by PR #7",
        "user": {"login": "controller[bot]", "id": 12},
        "html_url": "https://github.com/owner/repo/issues/42#issuecomment-321",
        "issue_url": "https://api.github.com/repos/owner/repo/issues/42",
        "url": "https://api.github.com/repos/owner/repo/issues/comments/321",
    }

    def transport(request):
        path = request.url.path
        if request.method != "GET":
            trace.append((request.method, path, json.loads(request.content)))
        if path == comment_path:
            if request.method == "GET":
                page = int(request.url.params.get("page", "1"))
                pages.append((page, request.url.params.get("per_page"), request.headers.get("Cache-Control")))
                if fail_second_page and page == 2:
                    return httpx.Response(503, json={"message": "second page unavailable"})
                return httpx.Response(200, json=comments[(page - 1) * 100 : page * 100])
            if lost:
                raise httpx.ReadTimeout("accepted before disconnect", request=request)
            return httpx.Response(201, json=native)
        if path == issue_path:
            return httpx.Response(200, json={"state": "closed"})
        if path.endswith("/merge"):
            fixture.pr.update(state="closed", merged=True, merge_commit_sha="merge-commit")
        return fixture.github(request)

    def record():
        return LinkedIssueClosureStore().get(REPOSITORY, 7, "merge-commit", 42)

    async def restart(repository=REPOSITORY, *, check_pacing=False):
        fixture.store = MergeOperationStore(tmp_path / "merge.db")
        engine = AutomationEngine(fixture.client, AutomationConfig())
        now = 100.0
        scheduler = MergeOperationScheduler(fixture.store, clock=lambda: now)
        scheduler.register_resume_handler(_MergeOperationResumeHandler(engine, repository), repository=repository)
        await scheduler._recover_interrupted()
        await scheduler._dispatch_due()
        await asyncio.gather(*list(scheduler._tasks))
        if check_pacing:
            now += RESUME_RETRY_INTERVAL_SECONDS - 1
            await scheduler._dispatch_due()
            assert not scheduler._tasks
            now += 1
            await scheduler._dispatch_due()
            await asyncio.gather(*list(scheduler._tasks))

    with httpx.Client(transport=httpx.MockTransport(transport)) as wire:
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: wire)
        monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", wire.request)
        with monkeypatch.context() as interruption:
            interruption.setattr(LinkedIssueClosureStore, "reserve_close", Mock(side_effect=RuntimeError("worker stopped before close")))
            assert fixture.run() is True
        expected = [("PUT", "/repos/owner/repo/pulls/7/merge", {"sha": HEAD, "merge_method": "squash"}), ("POST", comment_path, {"body": "Closed by PR #7"})]
        assert trace == expected
        confirmed = fixture.operation()
        assert confirmed.status is OperationStatus.MERGE_CONFIRMED
        assert record().close_state is CloseState.OUTSTANDING
        assert record().state is (NotificationState.DELIVERY_UNKNOWN if lost else NotificationState.DELIVERED)
        fixture.pr.update(body="Closes #42 and fixes #43", merge_commit_sha="unrelated")
        reads = len(fixture.reads)
        asyncio.run(restart("owner/foreign"))
        assert len(fixture.reads) == reads
        assert not collector.get_snapshot(repository="owner/foreign").events
        asyncio.run(restart())
        assert trace == expected
        assert record().close_state is CloseState.OUTSTANDING
        fixture.pr.update(merge_commit_sha="merge-commit")
        with patch("auto_coder.specification_product_merge.product_merge_policy") as policy:
            policy.return_value.reconcile.return_value = ProductMergeOutcome("delivered", "Managed product")
            asyncio.run(restart())
            policy.return_value.reconcile.assert_called_once_with(REPOSITORY, 7)
        assert trace == expected
        assert record().close_state is CloseState.OUTSTANDING
        asyncio.run(restart())
        expected.append(("PATCH", issue_path, {"state": "closed"}))
        assert trace == expected
        assert record().close_state is CloseState.CLOSED
        if lost:
            assert record().state is NotificationState.DELIVERY_UNKNOWN
            comments.append({**native, "user": {"login": "other", "id": 12}})
            asyncio.run(restart())
            assert record().state is NotificationState.DELIVERY_UNKNOWN
            comments[:] = [{**native, "body": "Closed by PR #8"}]
            asyncio.run(restart())
            assert record().state is NotificationState.DELIVERY_UNKNOWN
            comments[:] = [{**native, "html_url": native["html_url"].replace("/42#", "/43#")}]
            asyncio.run(restart())
            assert record().state is NotificationState.DELIVERY_UNKNOWN
            comments[:] = [{**native, "user": {"login": "controller[bot]", "id": 999}}]
            asyncio.run(restart())
            assert record().state is NotificationState.DELIVERY_UNKNOWN

            # A candidate on page one is insufficient if the rest cannot be read,
            # or if a distinct second native comment also matches the attempt.
            unrelated = [{"id": i, "body": "Other discussion"} for i in range(1, 101)]
            comments[:] = [native, *unrelated[1:], {**native, "id": 322, "url": native["url"].replace("/321", "/322"), "html_url": native["html_url"].replace("-321", "-322")}]
            fail_second_page = True
            pages.clear()
            asyncio.run(restart(check_pacing=True))
            two_pages = [(1, "100", "no-cache"), (2, "100", "no-cache")]
            assert pages == two_pages * 2
            assert record().state is NotificationState.DELIVERY_UNKNOWN
            assert record().comment_id == ""
            assert trace == expected
            fail_second_page = False
            pages.clear()
            asyncio.run(restart())
            assert pages == two_pages
            assert record().state is NotificationState.DELIVERY_UNKNOWN
            assert trace == expected

            # The same native ID can appear on overlapping pages while its
            # evidence changes. Both observations must support the receipt.
            conflicts = [
                {"body": "Edited after page one"},
                {"user": {"login": "other", "id": 12}},
                {"user": {"login": "controller[bot]", "id": 999}},
                {"html_url": native["html_url"].replace("/42#", "/43#")},
                {"issue_url": "https://api.github.com/repos/owner/other/issues/42"},
                {"url": "https://api.github.com/repos/owner/repo/issues/comments/322"},
            ]
            for change in conflicts:
                comments[:] = [native, *unrelated[1:], {**native, **change}]
                pages.clear()
                asyncio.run(restart())
                assert pages == two_pages
                assert trace == expected
                assert fixture.operation() == confirmed
                observed = record()
                assert observed.state is NotificationState.DELIVERY_UNKNOWN, change
                assert observed.comment_id == ""
                assert observed.close_state is CloseState.CLOSED

            # The accepted notification is comment 101, beyond the cached first page.
            comments[:] = [*unrelated, native]
            pages.clear()
            asyncio.run(restart())
            assert pages == two_pages
            assert ("controller", {"repositories": ["repo"], "permissions": {"issues": "read"}}) in fixture.mint_requests
        else:
            assert pages == []
        assert record().state is NotificationState.DELIVERED
        assert record().comment_id == "321"
        assert fixture.store.pending_linked_closures(REPOSITORY) == []
        reads = len(fixture.reads)
        pages.clear()
        asyncio.run(restart())
        assert pages == []
        assert len(fixture.reads) == reads
        assert trace == expected
        assert fixture.operation() == confirmed
        events = collector.get_snapshot(repository=REPOSITORY).events
        assert [event.outcome for event in events if event.stage_id == "pr.merge-operation-resume-refresh"] == [Outcome.DEFERRED.value] * (10 + len(conflicts) if lost else 2) + [Outcome.COMPLETED.value]
        with patch("auto_coder.dashboard.ui") as ui:
            diagram = _mounted_detail(ui, "pr", 7)
        assert "resume refresh" in diagram
        assert "outcome: completed" in diagram
