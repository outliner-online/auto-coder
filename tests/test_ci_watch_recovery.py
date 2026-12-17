"""Count governed HTTP requests separately from ordinary PR admission."""

import asyncio
import json
import sqlite3
import threading
from contextlib import contextmanager
from unittest.mock import MagicMock, Mock, patch

import httpx
import pytest

from auto_coder import pr_processor
from auto_coder.adversarial_validator import AdversarialValidationResult, format_adversarial_validation_comment
from auto_coder.automation_config import AutomationConfig, Candidate
from auto_coder.automation_engine import AutomationEngine
from auto_coder.dispatch_claim_store import DispatchClaimStore, DispatchIdentity, DispatchOutcome
from auto_coder.entity_invalidation import CIWebhookDelivery, ClaimedInvalidation, DurableInvalidationQueue, EntityIdentity
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.github_pending_work import WorkIdentity, get_pending_work_store
from auto_coder.pr_progress_policy import CIEvidenceState, ProgressRoute, PRProgressDecision
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.util.github_action import _check_github_actions_status, ci_watch_fingerprint, settled_ci_dispatch
from auto_coder.util.github_request_outcome import boundary_hooks, configure_github_request_boundary
from tests.pr_automation_fakes import install_pr_history
from tests.test_ci_commit_correlation_credentials import REPO
from tests.test_ci_commit_correlation_credentials import wire as wire

HEAD = "a" * 40
PR = {
    "number": 93,
    "user": {"login": "contributor"},
    "id": 123,
    "base": {"repo": {"full_name": REPO}, "sha": "c" * 40, "ref": "main"},
    "draft": False,
    "merged": False,
    "title": "PR",
    "body": "Fixes #99\n<!-- auto-coder:local -->",
    "labels": [],
    "head": {"ref": "feature-test", "sha": HEAD},
    "mergeable": True,
    "state": "open",
}
PATHS = [f"/repos/{REPO}/pulls/93", f"/repos/{REPO}/actions/runs", f"/repos/{REPO}/commits/{HEAD}/check-runs"]


def replies(wire, *, run=12, attempt=1, conclusion="success", sha=HEAD, count=1, path=".github/workflows/ci.yml", event="workflow_dispatch", status="completed", created_at="2026-01-01T00:00:00Z"):
    workflow = {"created_at": created_at, "path": path, "event": event, "head_sha": sha, "id": run, "workflow_id": 17, "run_attempt": attempt, "status": status, "conclusion": conclusion}
    wire.replies.extend([(200, {"total_count": count, "workflow_runs": [workflow]}, {}), (200, {"check_runs": []}, {})])


@pytest.fixture
def controller(tmp_path, monkeypatch, wire):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "queue.db"))
    hooks = boundary_hooks()
    engine = AutomationEngine(GitHubClient("test-token"), AutomationConfig())
    configure_github_request_boundary(*hooks)
    engine.invalidations.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    return engine


@pytest.fixture
def fallback(controller, tmp_path, monkeypatch, wire, request):
    """Select the existing dispatch branch without changing the normal known-empty wait policy."""
    path = tmp_path / "dispatch.db"
    monkeypatch.setattr("auto_coder.dispatch_claim_store._default_store", DispatchClaimStore(path))
    identity = DispatchIdentity(REPO, 93, HEAD, "ci.yml")
    client = controller.github
    install_pr_history(client, HEAD)
    decisions = [
        PRProgressDecision(ProgressRoute.ADMIT_CANDIDATE, "mergeable", CIEvidenceState.MISSING),
        PRProgressDecision(ProgressRoute.DISPATCH_CI, "manual fallback", CIEvidenceState.KNOWN_EMPTY),
    ]
    receipt = getattr(request, "param", 12)
    response = (204, None, {}) if receipt is None else (200, {"workflow_run_id": receipt}, {})
    wire.replies.extend([(200, {"workflow_runs": []}, {}), (200, {"check_runs": []}, {}), response])
    with (
        patch("time.time", return_value=1001),
        patch.object(pr_processor, "select_pr_progress", side_effect=decisions),
        patch.object(pr_processor, "LabelManager"),
        patch.object(pr_processor, "_get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch.object(pr_processor, "check_github_actions_and_exit_if_in_progress"),
        patch.object(client, "get_authenticated_controller_identity", return_value=ControllerIdentity("controller", account_id=701)),
        patch.object(client, "get_pull_request_metadata_strict", return_value=PR),
        patch.object(client, "get_pr_review_threads_strict", return_value=[]),
    ):
        actions = pr_processor._handle_pr_merge(client, REPO, PR, controller.config, {})
    assert "Triggered ci.yml" in str(actions), [r.url.path for r in wire.sent]
    assert [(r.method, r.url.path) for r in wire.sent] == [("GET", PATHS[1]), ("GET", PATHS[2]), ("POST", f"/repos/{REPO}/actions/workflows/ci.yml/dispatches")]
    assert json.loads(wire.sent[-1].read()) == {"ref": PR["head"]["ref"], "return_run_details": True}
    assert len(wire.observed) == 3
    wire.sent.clear()
    wire.observed.clear()
    store = DispatchClaimStore(path)
    monkeypatch.setattr("auto_coder.dispatch_claim_store._default_store", store)
    assert store.get_outcome(identity) is DispatchOutcome.ACCEPTED
    assert store.accepted_run_id(identity) == (12 if receipt == 12 else None)
    queue = controller.invalidations
    assert queue._connection.execute("SELECT workflow_id, next_reconcile_at FROM ci_watches WHERE active = 1 ORDER BY workflow_id").fetchall() == [("", 1000), ("ci.yml", 1001)]
    return queue


@pytest.fixture(params=["generic", "paired"])
def watch_set(request, controller):
    if request.param == "paired":
        return request.getfixturevalue("fallback")
    return controller.invalidations


def establish(engine, wire, **workflow):
    replies(wire, **workflow)
    checks = _check_github_actions_status(REPO, PR, engine.config, engine.github)
    prior = ci_watch_fingerprint(REPO, PR, checks)
    assert prior, checks.error
    engine.invalidations.record_ci_wait(REPO, 93, HEAD, prior, dispatch_complete=settled_ci_dispatch(checks))
    assert [r.url.path for r in wire.sent] == PATHS[1:]
    wire.sent.clear()
    wire.observed.clear()


@contextmanager
def saved_wait(engine, wire, monkeypatch, mock_github_client, **workflow):
    client = engine.github
    engine.github = mock_github_client
    engine.config.AUTO_MERGE = True
    engine.config.ENABLE_ADVERSARIAL_VALIDATION = True
    report = format_adversarial_validation_comment(AdversarialValidationResult(result="INCONCLUSIVE", summary="No decision"), HEAD)
    mock_github_client.get_pr_reviews_strict.return_value = [{"body": report, "user": {"login": "auto-coder-reviewer[bot]"}}]
    mock_github_client.get_pr_comments.return_value = []
    mock_github_client.get_pr_review_threads_strict.return_value = []
    mock_github_client.get_pull_request_metadata_strict.return_value = PR
    mock_github_client.get_pull_request.return_value = PR
    mock_github_client.get_pull_request_head_sha_strict.return_value = HEAD
    engine._check_and_handle_closed_branch = Mock(return_value=True)
    engine._create_candidate_from_single = Mock(return_value=Candidate(type="pr", data=PR, priority=1))
    replies(wire, **workflow)
    with (
        patch("auto_coder.label_manager.LabelManager", return_value=MagicMock()),
        patch.object(pr_processor, "LabelManager", return_value=MagicMock()),
        patch.object(pr_processor, "_close_empty_pr", return_value=Mock(closed=False)),
        patch.object(pr_processor, "_link_codex_cloud_pr_to_issue"),
        patch.object(pr_processor, "retry_pending_stale_review_thread_rollbacks", return_value=[]),
        patch.object(pr_processor, "check_github_actions_and_exit_if_in_progress", return_value=True),
        patch.object(pr_processor, "_get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch.object(pr_processor, "_check_github_actions_status", side_effect=lambda repo, pr, config, *_: _check_github_actions_status(repo, pr, config, client)),
        patch.object(pr_processor, "_get_claimed_review_thread_state", return_value=pr_processor.ClaimedReviewThreadGateState()),
        patch.object(pr_processor, "_get_adversarial_validation_eligibility", return_value=pr_processor.AdversarialValidationEligibility(issue_numbers=(99,))),
        patch.object(pr_processor, "_get_codex_review_state", return_value=pr_processor.CodexReviewState()),
        patch.object(pr_processor, "_two_tier_gate_inputs", return_value=None),
        patch.object(pr_processor, "run_adversarial_validation") as provider,
        patch.object(pr_processor, "_merge_pr") as merge,
    ):
        result = engine.process_single(REPO, "pr", 93)
        assert "already validated as INCONCLUSIVE" in str(result)
        assert [r.url.path for r in wire.sent] == PATHS[1:]
        engine.github = client
        engine._create_candidate_from_single.assert_called_once()
        engine._create_candidate_from_single.reset_mock()
        issue = Mock(side_effect=AssertionError("timer read linked Issue"))
        threads = Mock(side_effect=AssertionError("timer read review threads"))
        monkeypatch.setattr(client, "get_issue", issue)
        monkeypatch.setattr(client, "get_pr_review_threads_strict", threads)

        yield
        engine._create_candidate_from_single.assert_not_called()
        threads.assert_not_called()
        issue.assert_not_called()
        provider.assert_not_called()
        merge.assert_not_called()


@pytest.mark.parametrize("paired", [False, True])
def test_saved_inconclusive_three_timers_and_restart(paired, request, controller, wire, tmp_path, monkeypatch, mock_github_client):
    if paired:
        request.getfixturevalue("fallback")
    engine = controller
    with saved_wait(engine, wire, monkeypatch, mock_github_client):

        async def run_timer():
            drained = asyncio.Event()
            enqueue = engine._enqueue_pending_invalidations

            async def drain(repository):
                await enqueue(repository)
                if not engine.queue.empty() or engine.invalidations.seconds_until_next_ci(repository) == 300:
                    drained.set()

            with patch.object(engine, "_enqueue_pending_invalidations", side_effect=drain):
                scheduler = asyncio.create_task(engine._invalidation_loop(REPO))
                try:
                    await asyncio.wait_for(drained.wait(), 5)
                finally:
                    scheduler.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await scheduler

        for cycle, moment in enumerate((1300, 1600, 1900), start=1):
            if cycle == 3:
                engine.invalidations._connection.close()
                engine.invalidations = DurableInvalidationQueue(tmp_path / "queue.db")
                engine.invalidations.recover(REPO)
            monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: moment)
            wire.replies.append((200, PR, {}))
            replies(wire)
            asyncio.run(run_timer())
            assert (engine.queue.qsize(), [r.url.path for r in wire.sent[2:]]) == (0, PATHS * cycle)
            assert engine.invalidations.seconds_until_next_ci(REPO) == 300
            assert [r.url.path for r in wire.sent[-3:]] == PATHS
            assert engine.queue.empty() and engine.invalidations.pending_count(REPO) == 0
            deadlines = engine.invalidations._connection.execute("SELECT workflow_id, next_reconcile_at FROM ci_watches WHERE active = 1 ORDER BY workflow_id").fetchall()
            assert deadlines == [(name, moment + 300) for name in (("", "ci.yml") if paired else ("",))]
        assert [r.url.path for r in wire.sent] == PATHS[1:] + PATHS * 3
        assert len(wire.observed) == 11


@pytest.mark.parametrize("change", [{"run": 13}, {"attempt": 2}, {"conclusion": "failure"}, {"conclusion": "unknown"}, {"status": "in_progress", "conclusion": None}, {"path": ".github/workflows/another.yml"}, {"sha": "b" * 40}, {"count": 2}, {"attempt": None}])
def test_changed_or_incomplete_is_admitted(watch_set, controller, wire, change):
    establish(controller, wire)
    wire.replies.append((200, PR, {}))
    replies(wire, **change)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    incomplete = "sha" in change or "count" in change or change.get("attempt", 1) is None
    assert [r.url.path for r in wire.sent] == (PATHS[:2] if incomplete else PATHS)
    assert len(wire.observed) == len(wire.sent)
    assert controller.invalidations.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)


def test_webhook_during_read_retains_batch(watch_set, controller, wire, monkeypatch):
    establish(controller, wire)
    queue = controller.invalidations
    wire.replies.append((200, PR, {}))
    replies(wire)
    send = httpx.HTTPTransport.handle_request

    def deliver(transport, request):
        if request.url.path == PATHS[-1]:
            assert queue.accept_ci_delivery(CIWebhookDelivery(REPO, "event", "workflow_run", "completed", (93,), HEAD), now=1000)
        return send(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deliver)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 1000)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 0
    assert [r.url.path for r in wire.sent] == PATHS
    assert queue.claim(REPO) is None
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 1002)
    assert queue.promote_due_ci(REPO) == 1
    assert queue.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)


def test_no_baseline_cannot_skip_admission(controller, wire):
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert controller.invalidations.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert not wire.sent


@pytest.mark.parametrize("pr", [dict(PR, state="closed"), dict(PR, number=94), dict(PR, head={"sha": "b" * 40})])
def test_lifecycle_and_identity_require_ordinary_refresh(controller, wire, pr):
    establish(controller, wire)
    wire.replies.append((200, pr, {}))
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert controller.invalidations.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert [r.url.path for r in wire.sent] == PATHS[:1]


def test_pending_publication_is_not_idle(controller, wire):
    establish(controller, wire)
    queue = controller.invalidations
    with queue._connection:
        queue._connection.execute("UPDATE ci_watches SET publication_state = 'pending'")
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert queue.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert not wire.sent


def test_governor_throttle_retains_ordinary_recovery(watch_set, controller, wire):
    establish(controller, wire)
    wire.replies.extend([(200, PR, {}), (429, {"message": "retry later"}, {"Retry-After": "60"})])
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert controller.invalidations.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert [r.url.path for r in wire.sent] == PATHS[:2]
    assert len(wire.observed) == 2


def test_scheduler_routes_missed_rerun_to_candidate_queue(watch_set, controller, wire):
    establish(controller, wire)
    wire.replies.append((200, PR, {}))
    replies(wire, attempt=2)

    async def run():
        scheduler = asyncio.create_task(controller._invalidation_loop(REPO))
        try:
            candidate = await asyncio.wait_for(controller.queue.get(), 5)
            assert (candidate.type, candidate.data, candidate.invalidation_generation) == ("pr", {"number": 93}, 1)
            assert controller.queue.empty()
        finally:
            scheduler.cancel()
            await asyncio.gather(scheduler, return_exceptions=True)

    asyncio.run(run())
    assert [r.url.path for r in wire.sent] == PATHS
    assert len(wire.observed) == 3
    assert all(r.headers["Cache-Control"] == "no-cache" for r in wire.sent[1:])


def test_authority_change_cannot_match(watch_set, controller, wire):
    establish(controller, wire)
    controller.github = GitHubClient("different-test-token")
    wire.replies.append((200, PR, {}))
    replies(wire)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert controller.invalidations.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert [r.url.path for r in wire.sent] == PATHS


def test_unfinished_effect_remains_owned(watch_set, controller, wire):
    establish(controller, wire)
    store = get_pending_work_store(REPO)
    identity = WorkIdentity(REPO, "pr:93", "pr-processing", HEAD)
    pending = store.schedule_reevaluation(identity, ("publication",))
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert controller.invalidations.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert store.get(identity) == pending
    assert not wire.sent


@pytest.mark.parametrize("checks", [[], [{"id": 35, "app": {"id": 5}, "head_sha": HEAD, "status": "completed", "conclusion": "success"}]])
def test_empty_or_check_only_success_cannot_establish_run_identity(controller, wire, checks):
    wire.replies.extend([(200, {"workflow_runs": []}, {}), (200, {"check_runs": checks}, {})])
    status = _check_github_actions_status(REPO, PR, controller.config, controller.github)
    assert ci_watch_fingerprint(REPO, PR, status) is None
    assert [r.url.path for r in wire.sent] == PATHS[1:]


def test_new_generic_generation_during_probe_is_preserved(controller, wire, monkeypatch):
    establish(controller, wire)
    queue = controller.invalidations
    identity = EntityIdentity(REPO, "pr", 93)
    wire.replies.append((200, PR, {}))
    replies(wire)
    send = httpx.HTTPTransport.handle_request

    def invalidate(transport, request):
        if request.url.path == PATHS[-1]:
            queue.invalidate(identity, delivery_id="review-change")
        return send(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", invalidate)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 0
    claim = queue.claim(REPO)
    assert claim.identity == identity
    assert queue.begin_processing(claim)
    assert not queue.complete(claim)
    assert [r.url.path for r in wire.sent] == PATHS


def test_failed_settlement_keeps_timer_due(controller, wire):
    establish(controller, wire)
    queue = controller.invalidations
    wire.replies.append((200, PR, {}))
    replies(wire, attempt=2)
    queue._connection.execute("CREATE TRIGGER interrupted BEFORE INSERT ON entity_invalidations BEGIN SELECT RAISE(ABORT, 'interrupted'); END")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        controller._promote_ci_watches(REPO, threading.Event())
    assert queue.ci_watch_due(REPO)
    assert queue.claim(REPO) is None
    assert [r.url.path for r in wire.sent] == PATHS


@pytest.mark.parametrize("change", [{"base": {}}, {"base": dict(PR["base"], sha="d" * 40)}, {"draft": True}, {"labels": [{"name": "pause"}]}, {"merged": None}])
def test_changed_or_missing_pr_authority(controller, wire, change):
    establish(controller, wire)
    wire.replies.append((200, dict(PR, **change), {}))
    incomplete = change in ({"base": {}}, {"merged": None})
    if not incomplete:
        replies(wire)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert controller.invalidations.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert [r.url.path for r in wire.sent] == (PATHS[:1] if incomplete else PATHS)


@pytest.mark.parametrize("during", [False, True])
def test_open_review_effect_requires_recovery(watch_set, controller, wire, monkeypatch, during):
    from dataclasses import replace

    from auto_coder.pr_review_effects import RESERVED, ReviewEffectRepository
    from tests.test_pr_review_effects import _payload

    establish(controller, wire)
    journal = ReviewEffectRepository(REPO)
    payload = replace(_payload(), repository=REPO, pr_number=93, target_head=HEAD)
    operations = []

    def reserve():
        operations.append(journal.reserve(payload, "review-publication", "github", "owner"))

    if during:
        wire.replies.append((200, PR, {}))
        replies(wire)
        send = httpx.HTTPTransport.handle_request

        def deliver(transport, request):
            if request.url.path == PATHS[-1]:
                reserve()
            return send(transport, request)

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deliver)
    else:
        reserve()
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert controller.invalidations.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert [r.url.path for r in wire.sent] == (PATHS if during else [])
    assert journal.get(operations[0].operation_id).status == RESERVED


def test_shutdown_leaves_due_watch_for_restart(controller, wire):
    establish(controller, wire)
    stop = threading.Event()
    stop.set()
    assert controller._promote_ci_watches(REPO, stop) == 0
    assert controller.invalidations.ci_watch_due(REPO)
    assert controller.invalidations.claim(REPO) is None
    assert not wire.sent


@pytest.mark.parametrize("workflow", [{"event": "push"}, {"path": ""}, {"path": ".github/workflows/unrelated.yml"}, {"conclusion": "skipped"}, {"status": ""}])
def test_unassociated_green_does_not_cover_fallback(controller, fallback, wire, workflow, monkeypatch):
    establish(controller, wire, **workflow)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 1000)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert fallback.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert fallback._connection.execute("SELECT next_reconcile_at, wait_fingerprint FROM ci_watches WHERE workflow_id = 'ci.yml'").fetchone() == (1001, None)
    assert not wire.sent


@pytest.mark.parametrize("state", ["pending", "unknown"])
def test_fallback_publication_cannot_be_coalesced(controller, fallback, wire, monkeypatch, state):
    establish(controller, wire)
    with fallback._connection:
        fallback._connection.execute("UPDATE ci_watches SET publication_state = ? WHERE workflow_id = 'ci.yml'", (state,))
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 1000)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert fallback.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert fallback._connection.execute("SELECT next_reconcile_at, publication_state FROM ci_watches WHERE workflow_id = 'ci.yml'").fetchone() == (1001, state)
    assert not wire.sent


@pytest.mark.parametrize("head, workflow", [(HEAD, "other.yml"), ("b" * 40, "ci.yml")])
def test_unrelated_watch_preserves_independent_deadline(controller, fallback, wire, monkeypatch, head, workflow):
    establish(controller, wire)
    assert fallback.ensure_ci_watch(REPO, 93, head, workflow, now=2000)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 1000)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert fallback.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert fallback._connection.execute("SELECT next_reconcile_at FROM ci_watches WHERE workflow_id = ? AND head_sha = ?", (workflow, head)).fetchone() == (2000,)
    assert not wire.sent


def test_reopened_pair_requires_new_ordinary_evaluation(controller, fallback, wire, monkeypatch):
    establish(controller, wire)
    fallback.retire_ci_watches(REPO, 93)
    assert fallback.restore_ci_watches_for_open_lifecycle(REPO, 93, HEAD)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 1000)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert fallback.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert not wire.sent


@pytest.mark.parametrize("outcome", [DispatchOutcome.PENDING, DispatchOutcome.INDETERMINATE, DispatchOutcome.REJECTED])
def test_unsettled_dispatch_cannot_skip_ordinary_processing(controller, fallback, wire, outcome):
    establish(controller, wire)
    identity = DispatchIdentity(REPO, 93, HEAD, "ci.yml")
    store = pr_processor.get_dispatch_claim_store()
    assert store.record_outcome(identity, outcome)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert fallback.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert store.get_outcome(identity) == outcome
    assert not wire.sent


def test_pinned_workflow_is_not_an_unbound_fallback(controller, fallback, wire, monkeypatch):
    establish(controller, wire)
    with fallback._connection:
        fallback._connection.execute("UPDATE ci_watches SET run_id = '888', run_attempt = 3 WHERE workflow_id = 'ci.yml'")
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 1000)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert fallback.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert fallback._connection.execute("SELECT next_reconcile_at, run_id, run_attempt FROM ci_watches WHERE workflow_id = 'ci.yml'").fetchone() == (1001, "888", 3)
    assert not wire.sent


def test_fallback_alone_changes_during_probe(controller, fallback, wire, monkeypatch):
    establish(controller, wire)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 1000)
    wire.replies.append((200, PR, {}))
    replies(wire)
    send = httpx.HTTPTransport.handle_request

    def change(transport, request):
        if request.url.path == PATHS[-1]:
            with fallback._connection:
                fallback._connection.execute("UPDATE ci_watches SET publication_state = 'pending' WHERE workflow_id = 'ci.yml'")
        return send(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", change)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 0
    assert fallback.ci_watch_due(REPO)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert fallback.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert [r.url.path for r in wire.sent] == PATHS


@pytest.mark.parametrize("created_at", ["1970-01-01T00:16:30Z", "1970-01-01T00:16:42Z"], ids=["pre-claim", "external-after-claim"])
def test_unrelated_manual_run_cannot_settle_accepted_dispatch(controller, fallback, wire, monkeypatch, mock_github_client, created_at):
    # The dispatch POST acknowledged run 12. Only run 11 is visible after an empty listing.
    with saved_wait(controller, wire, monkeypatch, mock_github_client, run=11, created_at=created_at):
        monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 1002)
        wire.replies.append((200, PR, {}))
        replies(wire, run=11, created_at=created_at)
        controller._promote_ci_watches(REPO, threading.Event())
        asyncio.run(controller._enqueue_pending_invalidations(REPO))
        assert controller.queue.qsize() == 1, [r.url.path for r in wire.sent]
        candidate = controller.queue.get_nowait()
        assert (candidate.data, candidate.invalidation_generation) == ({"number": 93}, 1)
        assert [r.url.path for r in wire.sent] == PATHS[1:]
        assert len(wire.observed) == 2
    claim = ClaimedInvalidation(EntityIdentity(REPO, "pr", 93), 1)
    assert fallback.begin_processing(claim)
    assert not fallback.complete(claim)
    assert fallback.accept_ci_delivery(CIWebhookDelivery(REPO, "actual", "workflow_run", "completed", (93,), HEAD, run_id="12", run_attempt=1), now=1010)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 1012)
    assert fallback.promote_due_ci(REPO) == 1
    assert fallback.claim(REPO).identity == claim.identity


@pytest.mark.parametrize("fallback", [None, True, 0, -1, "12", 2**63], indirect=True)
def test_missing_or_malformed_receipt_keeps_ordinary_recovery(controller, fallback, wire, monkeypatch):
    establish(controller, wire)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 1002)
    controller._promote_ci_watches(REPO, threading.Event())
    assert fallback.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert not wire.sent and not wire.observed
    assert not pr_processor.get_dispatch_claim_store().try_acquire_claim(DispatchIdentity(REPO, 93, HEAD, "ci.yml")).acquired


def test_legacy_paired_digest_cannot_replace_missing_receipt(controller, fallback, wire):
    establish(controller, wire)
    identity = DispatchIdentity(REPO, 93, HEAD, "ci.yml")
    assert pr_processor.get_dispatch_claim_store().record_outcome(identity, DispatchOutcome.ACCEPTED)
    assert controller._promote_ci_watches(REPO, threading.Event()) == 1
    assert fallback.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert not wire.sent and not wire.observed
