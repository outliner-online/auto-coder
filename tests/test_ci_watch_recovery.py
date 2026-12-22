"""Count governed HTTP requests separately from ordinary PR admission."""

import asyncio
import json
import multiprocessing
import os
import sqlite3
import threading
import time
from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, Mock, patch

import httpx
import pytest

from auto_coder import pr_processor
from auto_coder.adversarial_validator import AdversarialValidationResult, format_adversarial_validation_comment
from auto_coder.automation_config import AutomationConfig, Candidate
from auto_coder.automation_engine import AutomationEngine
from auto_coder.dispatch_claim_store import DispatchClaimStore, DispatchIdentity, DispatchOutcome
from auto_coder.entity_invalidation import EXTERNAL_MERGE_APPROVAL_WAIT, CIWebhookDelivery, ClaimedInvalidation, DurableInvalidationQueue, EntityIdentity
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


def _attempt_dispatch(controller, path, monkeypatch, wire, receipt):
    """Select the existing dispatch branch without changing the normal known-empty wait policy."""
    monkeypatch.setattr("auto_coder.dispatch_claim_store._default_store", DispatchClaimStore(path))
    client = controller.github
    install_pr_history(client, HEAD)
    decisions = [
        PRProgressDecision(ProgressRoute.ADMIT_CANDIDATE, "mergeable", CIEvidenceState.MISSING),
        PRProgressDecision(ProgressRoute.DISPATCH_CI, "manual fallback", CIEvidenceState.KNOWN_EMPTY),
    ]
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
        return pr_processor._handle_pr_merge(client, REPO, PR, controller.config, {})


@pytest.fixture
def fallback(controller, tmp_path, monkeypatch, wire, request):
    path = tmp_path / "dispatch.db"
    identity = DispatchIdentity(REPO, 93, HEAD, "ci.yml")
    receipt = getattr(request, "param", 12)
    actions = _attempt_dispatch(controller, path, monkeypatch, wire, receipt)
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
    assert fallback._connection.execute("SELECT next_reconcile_at, observation_availability FROM ci_watches WHERE workflow_id = 'ci.yml'").fetchone() == (1001, "unavailable")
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


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.real_specification_repository_admission
def test_deployed_writer_advances_watch_during_probe(tmp_path, monkeypatch):
    from tests.test_issue_dispatch_shared_version_store import load_deployed

    path = tmp_path / "queue.db"
    old = load_deployed(monkeypatch, "entity_invalidation").DurableInvalidationQueue(path)
    assert old.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    schema = old._connection.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
    queue = DurableInvalidationQueue(path)
    queue.record_ci_wait(REPO, 93, HEAD, "stable")
    probe = Mock(return_value="stable")
    assert queue.promote_due_ci_watches(REPO, now=1000, observe=probe) == 0
    probe.assert_called_once_with(93, HEAD, False)
    queue._connection.close()
    queue = DurableInvalidationQueue(path)

    def race(number, head, paired):
        assert (number, head, paired) == (93, HEAD, False)
        assert old._connection.execute("SELECT last_attempt_at, next_reconcile_at FROM ci_watches").fetchall() == [(1000, 1300)]
        assert old.promote_due_ci_watches(REPO, now=1301) == 1
        return "stable"

    assert queue.promote_due_ci_watches(REPO, now=1300, observe=race) == 0
    claim = old.claim(REPO)
    assert claim.identity.number == 93 and old.begin_processing(claim)
    assert not old.complete(claim)
    assert old._connection.execute("SELECT last_attempt_at, next_reconcile_at FROM ci_watches").fetchall() == [(1301, 1601)]
    queue._connection.close()
    queue = DurableInvalidationQueue(path)
    assert queue.promote_due_ci_watches(REPO, now=1601, observe=probe) == 1
    assert probe.call_count == 1
    assert queue.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert old._connection.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall() == schema


def test_scheduler_keeps_webhook_deadline_during_watch_read(controller, wire, monkeypatch):
    establish(controller, wire)
    wire.replies.append((200, PR, {}))
    replies(wire)
    entered, release = threading.Event(), threading.Event()
    send = httpx.HTTPTransport.handle_request

    def block(transport, request):
        if request.url.path == PATHS[-1]:
            entered.set()
            assert release.wait(5)
        return send(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", block)

    async def run():
        queue = controller.invalidations
        scheduler = asyncio.create_task(controller._invalidation_loop(REPO))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            assert queue.seconds_until_next_ci(REPO) == 0
            assert queue.seconds_until_next_ci_webhook(REPO) is None
            assert queue.accept_ci_delivery(CIWebhookDelivery(REPO, "other", "workflow_run", "completed", (94,), "b" * 40), now=time.time() - 1)
            assert 0 < queue.seconds_until_next_ci_webhook(REPO) <= 1
            controller._invalidation_wake_event.set()
            candidate = await asyncio.wait_for(controller.queue.get(), 3)
            assert (candidate.type, candidate.data, candidate.invalidation_generation) == ("pr", {"number": 94}, 1)
            assert controller.queue.empty()
        finally:
            release.set()
            scheduler.cancel()
            await asyncio.gather(scheduler, return_exceptions=True)

    asyncio.run(run())
    assert [r.url.path for r in wire.sent] == PATHS


def test_unreadable_comparison_file_keeps_native_recovery(tmp_path):
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    assert queue.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    queue.record_ci_wait(REPO, 93, HEAD, "stable")
    queue._connection.close()
    (tmp_path / "queue.db.ci-waits").write_bytes(b"unreadable comparison evidence")
    queue = DurableInvalidationQueue(path)
    queue.record_ci_wait(REPO, 93, HEAD, "stable")
    probe = Mock(return_value="stable")
    assert queue.promote_due_ci_watches(REPO, now=1000, observe=probe) == 1
    probe.assert_not_called()
    assert queue.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)


@pytest.mark.parametrize("case", ["readonly-empty", "readonly-compatible", "journal-directory", "missing-columns", "unknown", "deny-create", "deny-delete"])
def test_optional_wait_setup_failure_keeps_native_events_and_timers(tmp_path, monkeypatch, case, request):
    path = tmp_path / "queue.db"
    side = tmp_path / "queue.db.ci-waits"
    if case in ("readonly-compatible", "journal-directory"):
        queue = DurableInvalidationQueue(path)
        assert queue.ensure_ci_watch(REPO, 93, HEAD, now=1000)
        queue.record_ci_wait(REPO, 93, HEAD, "stable")
        queue._connection.close()
    elif case.startswith("deny-"):
        # Fail independent setup both during and after table creation.
        denied = sqlite3.SQLITE_CREATE_TABLE if case == "deny-create" else sqlite3.SQLITE_DELETE
        connect = sqlite3.connect

        def restricted(*args, **kwargs):
            db = connect(*args, **kwargs)
            if kwargs.get("uri"):
                db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == denied else sqlite3.SQLITE_OK)
            return db

        monkeypatch.setattr(sqlite3, "connect", restricted)
    else:
        db = sqlite3.connect(side)
        with db:
            if case == "readonly-empty":
                db.execute("VACUUM")
            else:
                table = "ci_waits" if case == "missing-columns" else "other"
                db.execute(f"CREATE TABLE {table}(fingerprint TEXT)")
                db.execute(f"INSERT INTO {table} VALUES ('stable')")
        db.close()
    if case == "journal-directory":
        directory = tmp_path / "evidence"
        directory.mkdir()
        target = directory / side.name
        side.rename(target)
        side.symlink_to(target)
        directory.chmod(0o555)
        request.addfinalizer(lambda: directory.chmod(0o755))
    if case.startswith("readonly-"):
        side.chmod(0o444)
    original = side.read_bytes() if side.exists() else b""
    for moment in (1000, 1300):
        queue = DurableInvalidationQueue(path)
        assert not queue._ci_waits_available
        assert "waits" not in {row[1] for row in queue._connection.execute("PRAGMA database_list")}
        assert queue._connection.execute("SELECT name FROM sqlite_temp_master WHERE name IN ('watched_ci', 'clear_ci_wait')").fetchall() == []
        if case not in ("readonly-compatible", "journal-directory"):
            assert queue.ensure_ci_watch(REPO, 93, HEAD, now=moment)
        queue.record_ci_wait(REPO, 93, HEAD, "stable")
        probe = Mock(return_value="stable")
        assert queue.promote_due_ci_watches(REPO, now=moment, observe=probe) == 1
        probe.assert_not_called()
        claim = queue.claim(REPO)
        assert claim.identity == EntityIdentity(REPO, "pr", 93)
        assert queue.begin_processing(claim)
        assert not queue.complete(claim)
        assert queue.accept_ci_delivery(CIWebhookDelivery(REPO, str(moment), "workflow_run", "completed", (93,), HEAD), now=moment)
        monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda moment=moment: moment + 2)
        assert queue.promote_due_ci(REPO) == 1
        claim = queue.claim(REPO)
        assert claim.identity == EntityIdentity(REPO, "pr", 93)
        assert queue.begin_processing(claim)
        assert not queue.complete(claim)
        queue._connection.close()
        assert side.read_bytes() == original
        if case.startswith("readonly-"):
            assert side.stat().st_mode & 0o777 == 0o444


@contextmanager
def unavailable_waits(path, fault):
    side = path.with_name(path.name + ".ci-waits")
    peer = sqlite3.connect(side, timeout=0)
    try:
        if fault == "drop":
            peer.execute("DROP TABLE ci_waits")
        elif fault == "busy":
            peer.execute("BEGIN IMMEDIATE")
        elif fault == "readonly":
            side.chmod(0o444)
        elif fault == "missing":
            side.rename(path.with_suffix(".offline"))
        else:
            raise AssertionError(fault)
        yield
    finally:
        peer.close()


@pytest.mark.parametrize("fault", ["drop", "busy", "readonly", "missing"])
def test_runtime_wait_failure_preserves_timer_webhook_and_approval(tmp_path, monkeypatch, fault):
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    assert queue._ci_waits_available
    assert [row[1] for row in queue._connection.execute("PRAGMA database_list")] == ["main"]
    clock = [1000]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    other_head = "b" * 40
    for number, head in ((93, HEAD), (94, other_head)):
        assert queue.ensure_ci_watch(REPO, number, head)
        queue.record_ci_wait(REPO, number, head, "stable")
    identity = EntityIdentity(REPO, "pr", 94)
    assert queue.invalidate(identity)
    claim = queue.claim(REPO)
    with unavailable_waits(path, fault):
        assert queue.begin_processing(claim)
        queue.defer(claim, EXTERNAL_MERGE_APPROVAL_WAIT, 1400)
        assert queue.ensure_ci_watch(REPO, 94, other_head)
        queue.record_ci_wait(REPO, 94, other_head, "stable")
        assert queue.schedule_ci_watch_recheck(REPO, 94, other_head)
        queue.retire_ci_watches(REPO, 94)
        assert queue.restore_ci_watches_for_open_lifecycle(REPO, 94, other_head)
        assert queue.accept_ci_delivery(CIWebhookDelivery(REPO, "ci-94", "workflow_run", "completed", (94,), other_head))
        clock[0] = 1002
        assert queue.promote_due_ci(REPO) == 1
        assert queue.get_deferred(identity) is None
        claim = queue.claim(REPO)
        assert claim.identity == identity and queue.begin_processing(claim)
        assert not queue.complete(claim)
        probe = Mock(return_value="stable")
        assert queue.promote_due_ci_watches(REPO, observe=probe) == 1
        probe.assert_not_called()
        claim = queue.claim(REPO)
        assert claim.identity == EntityIdentity(REPO, "pr", 93) and queue.begin_processing(claim)
        assert not queue.complete(claim)
        assert queue.seconds_until_next_ci(REPO) == 300
        assert queue.pending_count(REPO) == 0


@pytest.mark.parametrize("fault", ["drop", "busy", "readonly", "missing"])
def test_loss_during_matching_probe_requires_ordinary_work(tmp_path, fault):
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    assert queue.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    queue.record_ci_wait(REPO, 93, HEAD, "stable")
    with ExitStack() as stack:
        probe = Mock(side_effect=lambda *_: stack.enter_context(unavailable_waits(path, fault)) or "stable")
        assert queue.promote_due_ci_watches(REPO, now=1000, observe=probe) == 1
        probe.assert_called_once_with(93, HEAD, False)
    assert queue.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)


@pytest.mark.parametrize("change", ["reopen", "recheck", "processing", "record"])
def test_old_side_copy_cannot_rebind_after_same_clock_change(tmp_path, change):
    path = tmp_path / "queue.db"
    first = DurableInvalidationQueue(path)
    assert first.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    first.record_ci_wait(REPO, 93, HEAD, "stable")
    writer = DurableInvalidationQueue(path)
    with unavailable_waits(path, "busy"):
        if change == "reopen":
            writer.retire_ci_watches(REPO, 93)
            assert writer.restore_ci_watches_for_open_lifecycle(REPO, 93, HEAD)
        elif change == "recheck":
            assert writer.schedule_ci_watch_recheck(REPO, 93, HEAD)
        elif change == "processing":
            assert writer.invalidate(EntityIdentity(REPO, "pr", 93))
            claim = writer.claim(REPO)
            assert writer.begin_processing(claim)
            assert not writer.complete(claim)
        else:
            writer.record_ci_wait(REPO, 93, HEAD, "replacement")
    writer._connection.close()
    first._connection.close()
    queue = DurableInvalidationQueue(path)
    assert queue._connection.execute("SELECT observation_epoch, last_attempt_at, next_reconcile_at FROM ci_watches").fetchall() == [(0, None, 1000)]
    probe = Mock(return_value="stable")
    assert queue.promote_due_ci_watches(REPO, now=1000, observe=probe) == 1
    probe.assert_not_called()
    assert queue.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.real_specification_repository_admission
def test_deployed_reopen_cannot_alias_same_watch_epoch(tmp_path, monkeypatch):
    from tests.test_issue_dispatch_shared_version_store import load_deployed

    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    assert queue.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    queue.record_ci_wait(REPO, 93, HEAD, "stable")
    old = load_deployed(monkeypatch, "entity_invalidation").DurableInvalidationQueue(path)
    old.retire_ci_watches(REPO, 93)
    assert old.restore_ci_watches_for_open_lifecycle(REPO, 93, HEAD)
    assert old._connection.execute("SELECT active, observation_epoch, last_attempt_at, next_reconcile_at FROM ci_watches").fetchall() == [(1, 0, None, 1000)]
    probe = Mock(return_value="stable")
    assert DurableInvalidationQueue(path).promote_due_ci_watches(REPO, now=1000, observe=probe) == 1
    probe.assert_not_called()


def test_native_rollback_after_side_commit_never_publishes_new_comparison(tmp_path):
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    assert queue.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    queue.record_ci_wait(REPO, 93, HEAD, "stable")
    queue._connection.execute("""CREATE TEMP TRIGGER interrupt BEFORE UPDATE OF observation_availability ON ci_watches
        WHEN NEW.observation_availability LIKE 'ci-wait-v1:%' BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        queue.record_ci_wait(REPO, 93, HEAD, "replacement")
    queue._connection.close()
    with sqlite3.connect(tmp_path / "queue.db.ci-waits") as db:
        assert db.execute("SELECT fingerprint FROM ci_waits").fetchone()[0].endswith(":replacement")
    queue = DurableInvalidationQueue(path)
    probe = Mock(return_value="replacement")
    assert queue.promote_due_ci_watches(REPO, now=1000, observe=probe) == 1
    probe.assert_not_called()
    assert queue.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)


def _exit_before_timer_commit(path):
    queue = DurableInvalidationQueue(path)
    queue._connection.create_function("stop_here", 0, lambda: os._exit(73))
    queue._connection.execute("""CREATE TEMP TRIGGER interrupt BEFORE UPDATE OF last_attempt_at ON ci_watches
        BEGIN SELECT stop_here(); END""")
    queue.promote_due_ci_watches(REPO, now=1000, observe=lambda *_: "stable")


def test_process_exit_between_timer_commits_keeps_original_obligation(tmp_path):
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    assert queue.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    queue.record_ci_wait(REPO, 93, HEAD, "stable")
    queue._connection.close()
    child = multiprocessing.get_context("spawn").Process(target=_exit_before_timer_commit, args=(path,))
    child.start()
    child.join(15)
    if child.is_alive():
        child.terminate()
        child.join()
    assert child.exitcode == 73
    with sqlite3.connect(tmp_path / "queue.db.ci-waits") as db:
        assert db.execute("SELECT last_attempt_at, next_reconcile_at FROM ci_waits").fetchall() == [(1000, 1300)]
    queue = DurableInvalidationQueue(path)
    assert queue._connection.execute("SELECT last_attempt_at, next_reconcile_at FROM ci_watches").fetchall() == [(None, 1000)]
    probe = Mock(return_value="stable")
    assert queue.promote_due_ci_watches(REPO, now=1000, observe=probe) == 1
    probe.assert_not_called()
    assert queue.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)


def test_side_commit_blocked_by_reader_falls_back_without_replaying_probe(tmp_path):
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    assert queue.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    queue.record_ci_wait(REPO, 93, HEAD, "stable")
    reader = sqlite3.connect(tmp_path / "queue.db.ci-waits", timeout=0)

    def hold_read_lock(*_):
        reader.execute("BEGIN")
        assert reader.execute("SELECT next_reconcile_at FROM ci_waits").fetchone() == (1000,)
        return "stable"

    try:
        probe = Mock(side_effect=hold_read_lock)
        assert queue.promote_due_ci_watches(REPO, now=1000, observe=probe) == 1
        probe.assert_called_once_with(93, HEAD, False)
        assert reader.execute("SELECT next_reconcile_at FROM ci_waits").fetchone() == (1000,)
    finally:
        reader.close()
    reopened = DurableInvalidationQueue(path)
    assert reopened.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
    assert reopened._connection.execute("SELECT observation_availability, next_reconcile_at FROM ci_watches").fetchall() == [("unavailable", 1300)]


def test_replacement_at_identical_clocks_during_probe_owns_new_version(tmp_path):
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    assert queue.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    queue.record_ci_wait(REPO, 93, HEAD, "stable")
    peer = DurableInvalidationQueue(path)

    def replace(*_):
        peer.retire_ci_watches(REPO, 93)
        assert peer.restore_ci_watches_for_open_lifecycle(REPO, 93, HEAD)
        peer.record_ci_wait(REPO, 93, HEAD, "replacement")
        return "stable"

    assert queue.promote_due_ci_watches(REPO, now=1000, observe=replace) == 0
    assert queue.claim(REPO) is None
    queue._connection.close()
    reopened = DurableInvalidationQueue(path)
    assert reopened._connection.execute("SELECT observation_epoch, last_attempt_at, next_reconcile_at FROM ci_watches").fetchall() == [(0, None, 1000)]
    probe = Mock(return_value="replacement")
    assert reopened.promote_due_ci_watches(REPO, now=1000, observe=probe) == 0
    probe.assert_called_once_with(93, HEAD, False)
    assert reopened.claim(REPO) is None


@pytest.mark.parametrize("during", [False, True])
def test_paired_runtime_loss_preserves_receipt_and_wire_budget(controller, fallback, wire, monkeypatch, tmp_path, during):
    establish(controller, wire)
    monkeypatch.setattr(time, "time", lambda: 1000)
    identity = DispatchIdentity(REPO, 93, HEAD, "ci.yml")
    store = pr_processor.get_dispatch_claim_store()
    assert store.accepted_run_id(identity) == 12
    with ExitStack() as stack:
        loss = unavailable_waits(tmp_path / "queue.db", "busy")
        if during:
            wire.replies.append((200, PR, {}))
            replies(wire)
            send = httpx.HTTPTransport.handle_request

            def lock_on_final_read(transport, request):
                if request.url.path == PATHS[-1]:
                    stack.enter_context(loss)
                return send(transport, request)

            monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lock_on_final_read)
        else:
            stack.enter_context(loss)
        assert controller._promote_ci_watches(REPO, threading.Event()) == 1
        assert fallback.claim(REPO).identity == EntityIdentity(REPO, "pr", 93)
        assert fallback._connection.execute("SELECT workflow_id, next_reconcile_at FROM ci_watches ORDER BY workflow_id").fetchall() == [("", 1300), ("ci.yml", 1001)]
    assert [r.url.path for r in wire.sent] == (PATHS if during else [])
    assert len(wire.observed) == (3 if during else 0)
    assert store.accepted_run_id(identity) == 12
    assert not store.try_acquire_claim(identity).acquired


@pytest.mark.parametrize("change", ["same", "rerun", "unavailable"])
def test_processing_watch_resume(controller, wire, tmp_path, monkeypatch, change):
    queue = controller.invalidations
    identity = EntityIdentity(REPO, "pr", 93)
    assert queue.invalidate(identity)
    claim = queue.claim(REPO)
    assert claim and queue.begin_processing(claim)
    establish(controller, wire)
    monkeypatch.setattr(time, "time", lambda: 1001)
    assert not queue.ci_watch_due(REPO)
    assert queue.seconds_until_next_ci(REPO) is None
    assert controller._promote_ci_watches(REPO, threading.Event()) == 0
    assert not wire.sent and queue.claim(REPO) is None
    assert not queue.complete(claim)
    queue._connection.close()
    queue = controller.invalidations = DurableInvalidationQueue(tmp_path / "queue.db")
    assert queue.ci_watch_due(REPO) and queue.seconds_until_next_ci(REPO) == 0
    wire.replies.append((200, PR, {}))
    replies(wire, attempt={"same": 1, "rerun": 2, "unavailable": None}[change])
    assert controller._promote_ci_watches(REPO, threading.Event()) == int(change != "same")
    assert [r.url.path for r in wire.sent] == (PATHS[:2] if change == "unavailable" else PATHS)
    assert all(r.method == "GET" for r in wire.sent)
    assert queue.seconds_until_next_ci(REPO) == 300
    assert controller._promote_ci_watches(REPO, threading.Event()) == 0
    followup = queue.claim(REPO)
    assert (followup.identity if followup else None) == (None if change == "same" else identity)


@pytest.mark.parametrize("exit_kind", ["release", "crash", "defer"])
def test_processing_watch_retry(tmp_path, monkeypatch, exit_kind):
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    identity = EntityIdentity(REPO, "pr", 93)
    assert queue.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    assert queue.invalidate(identity)
    claim = queue.claim(REPO)
    assert claim and queue.begin_processing(claim)
    monkeypatch.setattr(time, "time", lambda: 1000)
    assert queue.promote_due_ci_watches(REPO) == 0
    if exit_kind == "release":
        queue.release(claim)
    elif exit_kind == "defer":
        queue.defer(claim, "governor", 1140)
    queue._connection.close()
    queue = DurableInvalidationQueue(path)
    assert queue.recover(REPO) == ([identity] if exit_kind == "crash" else [])
    assert queue.promote_due_ci_watches(REPO) == 1
    assert queue.seconds_until_next_ci(REPO) == 300
    if exit_kind == "defer":
        assert queue.claim(REPO) is None and queue.seconds_until_next_ready(REPO) == 140
        monkeypatch.setattr(time, "time", lambda: 1140)
    assert queue.claim(REPO) == claim


def test_watch_selection_races_processing(tmp_path, monkeypatch):
    path = tmp_path / "queue.db"
    timer = DurableInvalidationQueue(path)
    worker = DurableInvalidationQueue(path)
    assert timer.ensure_ci_watch(REPO, 93, HEAD, now=1000)
    assert worker.invalidate(EntityIdentity(REPO, "pr", 93))
    claim = worker.claim(REPO)
    assert claim

    # Start after the timer selected the row but before its write transaction.
    started = False

    def start():
        nonlocal started
        if not started:
            assert worker.begin_processing(claim)
            started = True
        return False

    assert timer.promote_due_ci_watches(REPO, now=1000, stopping=start) == 0
    with worker.latest_processing_claim(claim) as current:
        assert current
    assert timer.ensure_ci_watch(REPO, 94, HEAD, now=1010)
    monkeypatch.setattr(time, "time", lambda: 1000)
    assert timer.seconds_until_next_ci(REPO) == 10
    assert timer.promote_due_ci_watches(REPO, now=1010) == 1
    assert timer.claim(REPO).identity.number == 94
    assert not worker.complete(claim)
    assert timer.promote_due_ci_watches(REPO, now=1010) == 1


def test_ordinary_registration_under_writer_reservation(controller, monkeypatch, tmp_path):
    db = controller.invalidations._connection
    assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    old = "b" * 40
    with db:
        db.execute("UPDATE ci_watches SET head_sha = ?", (old,))
    statements = []
    connect = sqlite3.connect

    def traced(path, *args, **kwargs):
        connection = connect(path, *args, **kwargs)
        if path == tmp_path / "queue.db":
            connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced)
    monkeypatch.delenv("AUTO_CODER_CI_READY_ENABLED", raising=False)
    monkeypatch.setattr(pr_processor, "_reject_unsafe_codex_cloud_pr", Mock(return_value=pr_processor.UnsafeCodexCloudPRResult(authoritative_pr_data=PR)))
    gate = Mock(return_value=True)
    monkeypatch.setattr(pr_processor, "_continue_requested_ci_evidence_before_terminal_routes", gate)
    status = pr_processor.ProcessedPRResult(pr_data=PR, outcome=pr_processor.PRProcessingOutcome.SUCCESS)

    def register():
        return pr_processor._handle_pr_merge(controller.github, REPO, {**PR, "head": {"sha": old}}, controller.config, {}, status)

    watches = "SELECT head_sha, active FROM ci_watches ORDER BY head_sha"
    with db:
        db.execute("BEGIN IMMEDIATE")
        assert register() == ["Skipping merge for PR #93: durable CI watch unavailable"]
        assert status.outcome is pr_processor.PRProcessingOutcome.DEFERRED
        gate.assert_not_called()
        assert db.execute(watches).fetchall() == [(old, 1)]
        assert statements[-2].startswith("UPDATE ci_watches SET active = 0")
        assert statements[-1] == "ROLLBACK"
    assert register() == []
    gate.assert_called_once_with(controller.github, REPO, PR, controller.config, [], status)
    assert db.execute(watches).fetchall() == [(HEAD, 1), (old, 0)]
    assert "BEGIN IMMEDIATE" not in statements


def test_watch_and_dispatch_leave_legacy_work_for_startup(controller, request, tmp_path):
    db = controller.invalidations._connection
    with db:
        db.execute("INSERT INTO ci_correlations VALUES (?, ?, 1, 1, 1, 3, 'pending')", (REPO, HEAD))
        db.execute("INSERT INTO ci_webhook_deliveries(repository, delivery_id, event_type, head_sha, received_at) VALUES (?, 'legacy', 'check_run', ?, 1)", (REPO, HEAD))
    request.getfixturevalue("fallback")
    pending = "SELECT correlation_pending FROM ci_webhook_deliveries WHERE delivery_id = 'legacy'"
    assert db.execute(pending).fetchone() == (0,)
    restarted = DurableInvalidationQueue(tmp_path / "queue.db")
    assert db.execute(pending).fetchone() == (1,)
    with db:
        db.execute("UPDATE ci_webhook_deliveries SET correlation_pending = 0")
    restarted.recover(REPO)
    assert db.execute(pending).fetchone() == (1,)
    with db:
        db.execute("DROP TABLE ci_correlation_schedule")
    migrated = DurableInvalidationQueue(tmp_path / "queue.db", for_ci_watch=True)
    assert migrated._connection.execute("SELECT repository, head_sha, not_before FROM ci_correlation_schedule").fetchall() == [(REPO, HEAD, 3)]


def test_failed_current_watch_insert_blocks_progress(controller):
    db = controller.invalidations._connection
    with db:
        db.execute("DELETE FROM ci_watches")
        db.execute("CREATE TRIGGER reject_watch BEFORE INSERT ON ci_watches BEGIN SELECT RAISE(ABORT, 'watch unavailable'); END")
    with (
        patch.object(pr_processor, "_reject_unsafe_codex_cloud_pr", return_value=pr_processor.UnsafeCodexCloudPRResult()),
        patch.object(pr_processor, "_continue_requested_ci_evidence_before_terminal_routes") as gate,
    ):
        status = pr_processor.ProcessedPRResult(pr_data=PR, outcome=pr_processor.PRProcessingOutcome.SUCCESS)
        assert pr_processor._handle_pr_merge(controller.github, REPO, PR, controller.config, {}, status) == ["Skipping merge for PR #93: durable CI watch unavailable"]
        assert status.outcome is pr_processor.PRProcessingOutcome.DEFERRED
        gate.assert_not_called()
    assert db.execute("SELECT COUNT(*) FROM ci_watches").fetchone() == (0,)


def test_non_watch_openers_still_fail_closed_on_reconciliation_error(controller):
    from auto_coder.recovered_family_validation import recovered_publication_family_phase

    db = controller.invalidations._connection
    with db:
        db.execute("INSERT INTO ci_correlations VALUES (?, ?, 1, 1, 1, 3, 'pending')", (REPO, HEAD))
        db.execute("CREATE TRIGGER reject_replay BEFORE INSERT ON ci_correlation_schedule BEGIN SELECT RAISE(ABORT, 'startup failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="startup failed"):
        AutomationEngine(controller.github, controller.config)
    with pytest.raises(sqlite3.IntegrityError, match="startup failed"):
        with recovered_publication_family_phase(controller.github, REPO, 99):
            pytest.fail("Recovery proceeded without a usable journal")


def test_failed_workflow_watch_blocks_dispatch(controller, tmp_path, monkeypatch, wire):
    db = controller.invalidations._connection
    with db:
        db.execute("CREATE TRIGGER reject_dispatch BEFORE INSERT ON ci_watches WHEN NEW.workflow_id = 'ci.yml' BEGIN SELECT RAISE(ABORT, 'workflow unavailable'); END")
    actions = _attempt_dispatch(controller, tmp_path / "dispatch.db", monkeypatch, wire, 12)
    assert actions == ["Blocked triggering ci.yml for PR #93: durable CI watch unavailable"]
    assert [(r.method, r.url.path) for r in wire.sent] == [("GET", PATHS[1]), ("GET", PATHS[2])]
    assert db.execute("SELECT head_sha, workflow_id FROM ci_watches WHERE active = 1").fetchall() == [(HEAD, "")]
