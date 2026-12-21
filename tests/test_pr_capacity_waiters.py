"""Durable capacity scheduling; capacity never supplies processing authority."""

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auto_coder.adversarial_validator import AdversarialValidationResult, adversarial_validation_comment_marker
from auto_coder.automation_config import AutomationConfig, CandidateProcessingResult, PRProcessingOutcome
from auto_coder.automation_engine import AutomationEngine
from auto_coder.dashboard_detail import evidence_rows
from auto_coder.entity_invalidation import DurableInvalidationQueue, EntityIdentity
from auto_coder.execution_trace import TraceCollector, get_trace_collector
from auto_coder.github_app_reviewer import ReviewerAppIdentity
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.util.gh_cache import GitHubClient
from tests.pr_automation_fakes import install_pr_history
from tests.test_pr_lifecycle_contract import _simulated_pr_review_worktree

REPO = "owner/repo"
PR = EntityIdentity(REPO, "pr", 100)


def active(queue):
    queue.invalidate(PR)
    claim = queue.claim(REPO)
    assert claim is not None and queue.begin_processing(claim)
    return claim


def test_retention_survives_restart_and_only_capacity_wakes_it(tmp_path):
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    claim = active(queue)
    assert queue.retain_pr_capacity_wait(claim) == 1
    queue.invalidate(PR, delivery_id="changed-head")
    assert queue.invalidate(PR, delivery_id="changed-head") is False
    assert queue.claim(REPO) is None
    assert queue.seconds_until_next_ready(REPO) is None
    reopened = DurableInvalidationQueue(path)
    reopened.recover(REPO)
    assert reopened.claim(REPO) is None
    assert reopened.wake_pr_capacity_waiters(REPO) == (PR,)
    assert reopened.wake_pr_capacity_waiters(REPO) == ()
    next_claim = reopened.claim(REPO)
    assert next_claim is not None and reopened.claim(REPO) is None


def test_inflight_head_and_independent_bounds_survive_retention(tmp_path, monkeypatch):
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 100.0)
    queue = DurableInvalidationQueue(tmp_path / "queue.db")
    claim = active(queue)
    queue.invalidate(PR, not_before=400)
    queue.defer(claim, "governor", 500, now=100)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 600.0)
    claim = queue.claim(REPO)
    assert claim is not None and queue.begin_processing(claim)
    queue.invalidate(PR, delivery_id="inflight-head")
    assert queue.retain_pr_capacity_wait(claim) == claim.generation + 1
    before = queue.get_deferred(PR)
    queue.wake_pr_capacity_waiters(REPO)
    assert queue.get_deferred(PR) == before
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 450.0)
    assert queue.claim(REPO) is None


def test_failed_transaction_keeps_processing_claim(tmp_path):
    queue = DurableInvalidationQueue(tmp_path / "queue.db")
    claim = active(queue)
    queue._connection.execute("CREATE TRIGGER reject_capacity BEFORE UPDATE OF capacity_waiting ON entity_invalidations BEGIN SELECT RAISE(ABORT, 'disk unavailable'); END")
    with pytest.raises(sqlite3.DatabaseError):
        queue.retain_pr_capacity_wait(claim)
    assert queue.claim(REPO) is None
    row = queue._connection.execute("SELECT state, claimed_generation FROM entity_invalidations").fetchone()
    assert row == ("processing", claim.generation)


def test_wake_never_shortens_a_result_retry_bound(tmp_path, monkeypatch):
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: 100.0)
    queue = DurableInvalidationQueue(tmp_path / "queue.db")
    assert queue.ensure_ci_watch(REPO, PR.number, "head", now=100)
    queue.retain_pr_capacity_wait(active(queue), retry_not_before=600)
    assert queue.promote_due_ci_watches(REPO) == 1
    assert queue.claim(REPO) is None
    queue.wake_pr_capacity_waiters(REPO)
    assert queue.claim(REPO) is None
    assert queue.seconds_until_next_ready(REPO) == 500


def test_non_pr_and_stale_claims_cannot_be_retained(tmp_path):
    queue = DurableInvalidationQueue(tmp_path / "queue.db")
    claim = active(queue)
    queue.complete(claim)
    with pytest.raises(RuntimeError):
        queue.retain_pr_capacity_wait(claim)
    queue.invalidate(EntityIdentity(REPO, "issue", 200))
    issue = queue.claim(REPO)
    assert issue is not None and queue.begin_processing(issue)
    with pytest.raises(ValueError):
        queue.retain_pr_capacity_wait(issue)


def test_multiple_connections_coalesce_and_claim_only_once(tmp_path):
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    claim = active(queue)
    others = [DurableInvalidationQueue(path) for _ in range(4)]
    with ThreadPoolExecutor() as pool:
        list(pool.map(lambda q: q.invalidate(PR, delivery_id="same-event"), others))
    assert queue.retain_pr_capacity_wait(claim) == 2
    with ThreadPoolExecutor() as pool:
        wakes = list(pool.map(lambda q: q.wake_pr_capacity_waiters(REPO), others))
    assert sum(map(len, wakes)) == 1
    with ThreadPoolExecutor() as pool:
        claims = list(pool.map(lambda q: q.claim(REPO), others))
    assert sum(c is not None for c in claims) == 1


@pytest.mark.parametrize("free_before_retention", [False, True])
def test_real_capacity_observer_wakes_retained_sqlite_work(tmp_path, monkeypatch, free_before_retention):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "queue.db"))
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setattr("auto_coder.automation_engine.CAPACITY_STATE_CHECK_INTERVAL_SECONDS", 0.01)
    engine = AutomationEngine(GitHubClient("test-token"), AutomationConfig())
    slots = ImplementationSlotRepository(REPO, 1, tmp_path / "slots.json")
    occupying = ImplementationOwner("issue", 7)
    slots.reserve_new(occupying)
    monkeypatch.setattr(engine, "_get_implementation_slots", lambda *_: slots)
    monkeypatch.setattr(engine, "_run_due_reclamation_checks", AsyncMock(return_value=0))
    monkeypatch.setattr(engine, "_refill_normal_implementation_slots", AsyncMock(return_value=True))
    claim = active(engine.invalidations)

    async def scenario():
        observer = asyncio.create_task(engine._capacity_refill_loop(REPO))
        try:
            if free_before_retention:
                slots.release(occupying)
                await asyncio.sleep(0.05)
            engine.invalidations.retain_pr_capacity_wait(claim)
            if not free_before_retention:
                await asyncio.sleep(0.05)
                assert engine.invalidations.claim(REPO) is None
                slots.release(occupying)
            for _ in range(200):
                if engine.invalidations._connection.execute("SELECT capacity_waiting FROM entity_invalidations").fetchone() == (0,):
                    break
                await asyncio.sleep(0.005)
            assert engine.invalidations.claim(REPO) is not None
        finally:
            observer.cancel()
            await asyncio.gather(observer, return_exceptions=True)

    asyncio.run(scenario())


def test_capacity_deferral_is_not_worker_completion(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(TraceCollector, "_instance", None)
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "queue.db"))
    github = GitHubClient("test-token")
    engine = AutomationEngine(github, AutomationConfig())
    heads = []
    head = ["old"]
    install_pr_history(github, lambda _repo, _number: head[0])
    monkeypatch.setattr(github, "get_pull_request_metadata_strict", lambda *_: {"number": 100, "state": "open", "head": {"sha": head[0]}, "user": {"login": "dependabot[bot]"}})

    def process(_repo, candidate, **_kwargs):
        heads.append(candidate.data["head"]["sha"])
        return CandidateProcessingResult(type="pr", number=100, success=False, outcome=PRProcessingOutcome.DEFERRED, capacity_deferred=True)

    monkeypatch.setattr(engine, "_process_single_candidate", process)

    async def scenario():
        def capacity_events():
            return [event for event in get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=100).events if event.stage_id == "pr.capacity-wait" and event.kind == "stage-result"]

        await engine.invalidate_entity(REPO, "pr", 100)
        worker = asyncio.create_task(engine._worker_loop(REPO, 0))
        try:
            for _ in range(200):
                if engine.invalidations.pending_count(REPO) and engine.invalidations._connection.execute("SELECT capacity_waiting FROM entity_invalidations").fetchone() == (1,) and [event.outcome for event in capacity_events()] == ["deferred"]:
                    break
                await asyncio.sleep(0.005)
            assert heads == ["old"]
            assert engine.invalidations.pending_count(REPO) == 1
            assert engine.invalidations.claim(REPO) is None
            head[0] = "new"
            await engine.invalidate_entity(REPO, "pr", 100)
            assert engine.invalidations.claim(REPO) is None
            assert await engine._wake_pr_capacity_waiters(REPO) == 1
            await engine._enqueue_pending_invalidations(REPO)
            for _ in range(200):
                if heads == ["old", "new"]:
                    break
                await asyncio.sleep(0.005)
            assert heads == ["old", "new"]
            for _ in range(200):
                if engine.invalidations._connection.execute("SELECT capacity_waiting FROM entity_invalidations").fetchone() == (1,) and [event.outcome for event in capacity_events()] == ["deferred", "completed", "deferred"]:
                    break
                await asyncio.sleep(0.005)
            assert engine.invalidations.claim(REPO) is None
            events = capacity_events()
            assert [e.outcome for e in events] == ["deferred", "completed", "deferred"]
            assert all(e.facts["effect"] == "scheduling-only" for e in events)
            assert [row["outcome"] for row in evidence_rows(events)] == ["deferred", "completed", "deferred"]
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("diagnostic_fails", [False, True])
def test_worker_persistence_failure_keeps_claim_and_reports_no_success(tmp_path, monkeypatch, diagnostic_fails):
    monkeypatch.setattr(TraceCollector, "_instance", None)
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "queue.db"))
    github = GitHubClient("test-token")
    engine = AutomationEngine(github, AutomationConfig())
    monkeypatch.setattr(github, "get_pull_request_metadata_strict", lambda *_: {"number": 100, "state": "open", "head": {"sha": "head"}, "user": {"login": "dependabot[bot]"}})
    monkeypatch.setattr(engine, "_process_single_candidate", lambda *_a, **_k: CandidateProcessingResult(type="pr", number=100, success=False, outcome=PRProcessingOutcome.DEFERRED, capacity_deferred=True))
    engine.invalidations._connection.execute("CREATE TRIGGER reject_capacity BEFORE UPDATE OF capacity_waiting ON entity_invalidations WHEN NEW.capacity_waiting = 1 BEGIN SELECT RAISE(ABORT, 'disk unavailable'); END")
    if diagnostic_fails:

        def fail(*_a, **_k):
            raise OSError("diagnostic failure")

        monkeypatch.setattr(get_trace_collector(), "record_event", fail)

    async def scenario():
        await engine.invalidate_entity(REPO, "pr", 100)
        engine._invalidation_wake_event = asyncio.Event()
        await asyncio.wait_for(engine._worker_loop(REPO, 0), timeout=2)
        assert not engine._invalidation_wake_event.is_set()

    asyncio.run(scenario())
    assert engine.invalidations.pending_count(REPO) == 1
    assert engine.invalidations.claim(REPO) is None
    assert engine.invalidations._connection.execute("SELECT state FROM entity_invalidations").fetchone() == ("processing",)
    if not diagnostic_fails:
        events = [e for e in get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=100).events if e.stage_id == "pr.capacity-wait" and e.kind == "stage-result"]
        assert [e.outcome for e in events] == ["failed"]
        assert evidence_rows(events)[0]["outcome"] == "failed"


def test_woken_worker_rechecks_closed_pr_instead_of_processing_old_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "queue.db"))
    github = GitHubClient("test-token")
    engine = AutomationEngine(github, AutomationConfig())
    calls = []
    metadata = {"number": 100, "state": "open", "head": {"sha": "old"}, "user": {"login": "dependabot[bot]"}}
    monkeypatch.setattr(github, "get_pull_request_metadata_strict", lambda *_: dict(metadata))

    def process(*_a, **_k):
        calls.append("capacity-deferred")
        return CandidateProcessingResult(type="pr", number=100, success=False, outcome=PRProcessingOutcome.DEFERRED, capacity_deferred=True)

    monkeypatch.setattr(engine, "_process_single_candidate", process)

    async def scenario():
        await engine.invalidate_entity(REPO, "pr", 100)
        worker = asyncio.create_task(engine._worker_loop(REPO, 0))
        try:
            for _ in range(200):
                if engine.invalidations._connection.execute("SELECT capacity_waiting FROM entity_invalidations").fetchone() == (1,):
                    break
                await asyncio.sleep(0.005)
            assert calls == ["capacity-deferred"]
            metadata.update(state="closed", head={"sha": "new"})
            await engine._wake_pr_capacity_waiters(REPO)
            await engine._enqueue_pending_invalidations(REPO)
            for _ in range(200):
                if engine.invalidations.pending_count(REPO) == 0:
                    break
                await asyncio.sleep(0.005)
            assert engine.invalidations.pending_count(REPO) == 0
            assert calls == ["capacity-deferred"]
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("current_ci_passes", "current_review_passes", "missed_rerun"),
    [(True, True, False), (False, True, False), (True, False, False), (False, True, True)],
    ids=["both-current-head-gates-pass", "current-head-ci-blocks", "current-head-review-blocks", "missed-same-head-failure"],
)
def test_normal_capacity_release_rechecks_current_head_before_merge_handoff(tmp_path, monkeypatch, current_ci_passes, current_review_passes, missed_rerun):
    """The ordinary merge handoff must use both gates from the head woken from SQLite."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "queue.db"))
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setattr("auto_coder.automation_engine.CAPACITY_STATE_CHECK_INTERVAL_SECONDS", 0.01)
    config = AutomationConfig()
    config.AUTO_MERGE = True
    github = MagicMock(spec=GitHubClient, token="test-token")
    engine = AutomationEngine(github, config)
    slots = ImplementationSlotRepository(REPO, 1, tmp_path / "slots.json")
    occupying = ImplementationOwner("issue", 7)
    assert slots.reserve_new(occupying)
    monkeypatch.setattr(engine, "_get_implementation_slots", lambda *_: slots)
    monkeypatch.setattr(engine, "_run_due_reclamation_checks", AsyncMock(return_value=0))
    monkeypatch.setattr(engine, "_refill_normal_implementation_slots", AsyncMock(return_value=True))

    old_head, new_head = "a" * 40, "b" * 40
    if missed_rerun:
        new_head = old_head
    current_head = [old_head]
    rerun_failed = False

    def metadata(*_args, **_kwargs):
        return {
            "number": PR.number,
            "state": "open",
            "title": "ordinary capacity waiter",
            "body": "",
            "labels": [],
            "mergeable": True,
            "user": {"login": "ordinary-contributor", "id": 42},
            "head": {"ref": "feature/capacity-waiter", "sha": current_head[0]},
            "base": {"ref": "main", "sha": "c" * 40},
        }

    github.get_pull_request_metadata_strict.side_effect = metadata
    github.get_pull_request_routing_metadata_strict.side_effect = metadata
    github.get_pull_request_repair_metadata_strict.side_effect = metadata
    github.get_pr_details.side_effect = metadata
    github.get_pull_request.side_effect = metadata
    github.get_authenticated_controller_identity.return_value = ControllerIdentity("auto-coder", account_id=1)
    github.get_pr_comments_strict.return_value = []
    github.get_pr_review_threads_strict.return_value = []
    github.get_pr_reviews_strict.return_value = [
        {
            "id": 1,
            "state": "APPROVED",
            "body": f"{adversarial_validation_comment_marker(old_head)}\n## PR adversarial validation: PASS\nFormer-head passing review.",
            "user": {"login": "auto-coder-reviewer[bot]"},
        }
    ]
    install_pr_history(github, lambda *_: current_head[0])

    merge_handoffs = []
    ci_heads = []
    review_publications = []
    reviewer_identity = ReviewerAppIdentity("auto-coder-reviewer[bot]", 1)

    def list_checks(_owner, _repo, *, ref, **_kwargs):
        ci_heads.append(ref)
        passes = (ref == old_head or current_ci_passes) and not rerun_failed
        return {"check_runs": [{"id": 1 if passes else 2, "name": "PR Tests", "status": "completed", "conclusion": "success" if passes else "failure", "head_sha": ref, "app": {"id": 1}}]}

    ci_api = SimpleNamespace(
        checks=SimpleNamespace(list_for_ref=list_checks),
        actions=SimpleNamespace(list_workflow_runs_for_repo=lambda *_args, **_kwargs: {"workflow_runs": []}),
    )

    def merge_stage(_repo, number, _analysis, *_args, **kwargs):
        merge_handoffs.append((number, kwargs["expected_head_sha"]))
        return True

    review_result = AdversarialValidationResult(
        result="PASS" if current_review_passes else "NEEDS_FIX",
        summary="controlled current-head review",
        findings=[],
    )

    def reviewer_request(_reviewer, method, path, _token, json=None):
        if method == "GET" and path == f"/repos/{REPO}/pulls/{PR.number}":
            return SimpleNamespace(json=lambda: metadata())
        if method == "GET" and path.startswith(f"/repos/{REPO}/pulls/{PR.number}/comments?"):
            return SimpleNamespace(json=lambda: [])
        if method == "POST" and path == f"/repos/{REPO}/pulls/{PR.number}/reviews":
            review_publications.append((json["commit_id"], json["event"]))
            return SimpleNamespace(json=lambda: {"id": len(review_publications)})
        raise AssertionError(f"unexpected reviewer request: {method} {path}")

    async def scenario():
        nonlocal rerun_failed
        queue = engine.invalidations
        retaining = threading.Event()
        parked = threading.Event()
        if missed_rerun:
            # Let the real scheduler compute its indefinite wait while processing
            # still hides the sole watch. No webhook or capacity change wakes it.
            retain = queue.retain_pr_capacity_wait
            deadline = queue.seconds_until_next_ci

            def hold(claim, retry):
                assert queue.ensure_ci_watch(REPO, PR.number, old_head, now=0)
                retaining.set()
                assert parked.wait(5)
                return retain(claim, retry)

            def observe_deadline(*args, **kwargs):
                delay = deadline(*args, **kwargs)
                if delay is None and queue.seconds_until_next_ready(REPO) is None:
                    parked.set()
                return delay

            monkeypatch.setattr(queue, "retain_pr_capacity_wait", hold)
            monkeypatch.setattr(queue, "seconds_until_next_ci", observe_deadline)

        await engine.invalidate_entity(REPO, "pr", PR.number)
        worker = asyncio.create_task(engine._worker_loop(REPO, 0))
        if missed_rerun:
            assert await asyncio.to_thread(retaining.wait, 5)
        scheduler = asyncio.create_task(engine._invalidation_loop(REPO))
        observer = asyncio.create_task(engine._capacity_refill_loop(REPO))
        try:
            for _ in range(400):
                row = engine.invalidations._connection.execute("SELECT capacity_waiting FROM entity_invalidations").fetchone()
                if row == (1,):
                    break
                await asyncio.sleep(0.005)
            assert row == (1,)
            assert engine.invalidations.claim(REPO) is None

            if missed_rerun:
                assert parked.is_set()
                rerun_failed = True
                for _ in range(400):
                    watch = queue._connection.execute("SELECT last_attempt_at, next_reconcile_at FROM ci_watches WHERE repository=? AND pr_number=? AND head_sha=?", (REPO, PR.number, old_head)).fetchone()
                    if watch[0] is not None:
                        break
                    await asyncio.sleep(0.005)
                assert watch[0] is not None and watch[1] == watch[0] + 300
                assert slots.available_normal_slots() == 0
                assert queue.claim(REPO) is None and engine.queue.empty()
                assert queue._connection.execute("SELECT state, capacity_waiting, generation FROM entity_invalidations").fetchall() == [("dirty", 1, 1)]
                assert not ci_heads and not review_publications and not merge_handoffs

            current_head[0] = new_head
            slots.release(occupying)
            for _ in range(400):
                review_blocked = not current_review_passes and bool(review_publications)
                if new_head in ci_heads and (merge_handoffs or review_blocked or engine.invalidations.pending_count(REPO) == 0):
                    break
                await asyncio.sleep(0.005)
        finally:
            observer.cancel()
            scheduler.cancel()
            worker.cancel()
            await asyncio.gather(observer, scheduler, worker, return_exceptions=True)

    with (
        patch("auto_coder.pr_processor._close_empty_pr", return_value=SimpleNamespace(closed=False)),
        patch("auto_coder.pr_processor.evaluate_retired_jules_ingress", return_value=SimpleNamespace(allow_ordinary_processing=True)),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.util.github_action._ci_api_for", return_value=ci_api),
        patch("auto_coder.util.github_action._ci_authority_key", return_value="controlled-token"),
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor.has_unresolved_review_threads", return_value=False),
        patch(
            "auto_coder.pr_processor._get_adversarial_validation_eligibility",
            return_value=SimpleNamespace(is_applicable=True, lookup_error="", issue_numbers=(99,)),
        ),
        patch(
            "auto_coder.pr_processor.resolve_reviewer_app_identity",
            return_value=reviewer_identity,
        ),
        patch("auto_coder.github_app_reviewer.load_reviewer_app_config", return_value=SimpleNamespace(app_id="2")),
        patch("auto_coder.github_app_reviewer.GitHubAppReviewer.get_identity", return_value=reviewer_identity),
        patch("auto_coder.github_app_reviewer.GitHubAppReviewer._installation_token", return_value="reviewer-token"),
        patch("auto_coder.github_app_reviewer.GitHubAppReviewer._request", side_effect=reviewer_request, autospec=True),
        patch("auto_coder.pr_processor.isolated_pr_head_worktree", return_value=_simulated_pr_review_worktree(tmp_path / "review", new_head)),
        patch("auto_coder.pr_processor.run_adversarial_validation", return_value=review_result) as run_review,
        patch("auto_coder.pr_processor._merge_pr", side_effect=merge_stage),
    ):
        asyncio.run(scenario())

    assert new_head in ci_heads
    if not missed_rerun:
        assert old_head not in ci_heads
    if current_ci_passes:
        run_review.assert_called_once()
        assert review_publications == [(new_head, "APPROVE" if current_review_passes else "COMMENT")]
    else:
        run_review.assert_not_called()
        assert review_publications == []
    if current_ci_passes and current_review_passes:
        assert merge_handoffs == [(PR.number, new_head)], "ordinary downstream merge stage receives the new SHA exactly once"
    else:
        assert merge_handoffs == []
        assert not any(event == "APPROVE" for _head, event in review_publications)
