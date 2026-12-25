"""Offline integration coverage for ordinary PR discovery after missed deliveries."""

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest

from auto_coder.automation_config import AutomationConfig, CandidateProcessingResult
from auto_coder.automation_engine import AutomationEngine
from auto_coder.entity_invalidation import EntityIdentity
from auto_coder.specification_product_merge import ProductMergeOutcome
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.util.github_action import _check_github_actions_status
from auto_coder.webhook_server import process_github_payload

REPO = "outliner-online/outliner"
NUMBER = 6289
HEAD = "8cd157a931065c1a841bf326e64ea0f2363718b4"
BASE = "abf2c68001a02b58f05e0c95ec60a47b6fb5055b"
BRANCH = "issue-6287-attempt-0"
RUN = 51786474967
PULLS = f"/repos/{REPO}/pulls"
RUNS = f"/repos/{REPO}/actions/runs"
CHECKS = f"/repos/{REPO}/commits/{HEAD}/check-runs"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["missed", "webhook-first", "periodic-first", "closed", "absent"])
async def test_hourly_pr_discovery_and_lifecycle(tmp_path, monkeypatch, scenario):
    # Captured PR and workflow coordinates from the operator's #6289 readback.
    # The remaining API fields are deterministic fixture values.
    pr = {
        "number": NUMBER,
        "state": "open",
        "title": "Periodic discovery fixture",
        "user": {"login": "fixture-author", "id": 42},
        "head": {"sha": HEAD, "ref": BRANCH, "repo": {"full_name": REPO}},
        "base": {"sha": BASE, "ref": "main", "repo": {"full_name": REPO}},
        "draft": False,
        "merged": False,
        "mergeable": True,
    }
    run = {
        "id": RUN,
        "head_sha": HEAD,
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "workflow_id": 17,
        "path": ".github/workflows/ci.yml",
        "event": "pull_request",
        "created_at": "2026-12-25T00:00:00Z",
    }
    requests = []
    ticks = 0
    elapsed = 0
    remote_state = "open"
    wall_time = time.time()

    def send(_transport, request):
        path = request.url.path
        requests.append((request.method, path))
        assert request.method == "GET"
        if path == PULLS:
            assert request.url.params["state"] == "open"
            payload = [{"number": 6288}, {"number": NUMBER}]
            if ticks == 4:
                payload.extend([{"number": 6287}, {"number": False}])
        elif path == f"{PULLS}/{NUMBER}":
            if remote_state == "absent":
                return httpx.Response(404, json={"message": "Not Found"}, request=request)
            payload = {**pr, "state": remote_state}
        elif path == RUNS:
            assert request.url.params["head_sha"] == HEAD
            payload = {"total_count": 1, "workflow_runs": [run]}
        elif path == CHECKS:
            payload = {"total_count": 0, "check_runs": []}
        else:
            pytest.fail(f"Unexpected offline GitHub request: {request.method} {request.url}")
        return httpx.Response(200, json=payload, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    engine = AutomationEngine(GitHubClient("fixture-token"), AutomationConfig(cloud_mode=False))
    engine.startup_reconciled = True
    known = EntityIdentity(REPO, "pr", 6288)
    assert engine.invalidations.invalidate(known)
    claim = engine.invalidations.claim(REPO)
    assert claim is not None and claim.identity == known
    assert engine.invalidations.begin_processing(claim)
    engine.invalidations.observe_pr_registration(REPO, known.number, "open")
    assert engine.invalidations.complete(claim) is False

    monkeypatch.setattr(engine, "_check_and_handle_closed_branch", lambda _: True)
    monkeypatch.setattr(engine, "_claim_local_job_workspace_reclamation", lambda: False)

    async def no_managed_work(_repo):
        return set()

    monkeypatch.setattr(engine, "_reconcile_terminal_specification_cleanup", no_managed_work)
    monkeypatch.setattr(engine, "_reconcile_managed_families", no_managed_work)
    monkeypatch.setattr("auto_coder.automation_engine.check_for_updates_and_restart", lambda: None)
    monkeypatch.setattr("auto_coder.automation_engine.time", SimpleNamespace(monotonic=lambda: elapsed, time=lambda: wall_time))
    monkeypatch.setattr(engine, "_schedule_pr_owner_reclamation", lambda *_: None)
    monkeypatch.setattr(engine, "_reconcile_closed_product_merge_outcome", lambda *_: ProductMergeOutcome("unmanaged", "offline fixture"))

    dispatches = []

    def evaluate(repo, candidate, config, *, cloud_mode, origin, automatic_pr):
        assert (cloud_mode, origin, automatic_pr) == (False, "durable-invalidation-worker", True)
        assert (candidate.data["head"]["ref"], candidate.data["base"]["sha"], candidate.invalidation_generation) == (BRANCH, BASE, 1)
        checks = _check_github_actions_status(repo, candidate.data, config, engine.github)
        assert checks.success and not checks.in_progress and checks.error is None
        dispatches.append((repo, candidate.data["number"], candidate.data["head"]["sha"], checks.ids))
        return CandidateProcessingResult(type="pr", number=NUMBER, success=True)

    monkeypatch.setattr(engine, "_process_single_candidate_unified", evaluate)

    delivery_id = "overlapping-synchronize"

    async def deliver_webhook():
        await process_github_payload("pull_request", {"action": "synchronize", "pull_request": pr}, engine, REPO, delivery_id)

    if scenario == "webhook-first":
        invalidate = engine.invalidate_entity

        async def overlap(repo, kind, number, *args, **kwargs):
            if kwargs.get("undiscovered_pr_only"):
                # The listing filter ran before the webhook registration.
                await deliver_webhook()
            return await invalidate(repo, kind, number, *args, **kwargs)

        monkeypatch.setattr(engine, "invalidate_entity", overlap)

    if scenario == "periodic-first":
        enqueue = engine._enqueue_pending_invalidations
        sent = False

        async def overlap_before_claim(repo):
            nonlocal sent
            if not sent:
                sent = True
                assert engine.invalidations.pending_count(REPO) == 1
                assert engine.queue.qsize() == 0
                await deliver_webhook()
            await enqueue(repo)

        monkeypatch.setattr(engine, "_enqueue_pending_invalidations", overlap_before_claim)

    async def drain_one():
        assert engine.queue.qsize() == 1
        worker = asyncio.create_task(engine._worker_loop(REPO, 1, "pr"))
        try:
            await asyncio.wait_for(engine.queue.join(), timeout=5)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        assert engine.invalidations.pending_count(REPO) == 0

    async def finish_tick(delay):
        nonlocal ticks, elapsed, wall_time, remote_state
        ticks += 1
        assert delay == 60
        if ticks == 1:
            assert requests == []
            elapsed = 3599
            wall_time += 86_400
            return True
        if ticks == 2:
            assert requests == []
            elapsed = 3600
            return True
        if ticks == 3:
            assert requests == [("GET", PULLS)]
            assert engine.queue.qsize() == 1
            return True
        if ticks == 4:
            assert requests == [("GET", PULLS)]
        elif ticks == 5:
            assert engine.queue.qsize() == 1  # The malformed listing queued no partial work.
        elif ticks == 6:
            await drain_one()
            assert len(dispatches) == 1
            if scenario in {"closed", "absent"}:
                remote_state = scenario
                await engine.invalidate_entity(REPO, "pr", NUMBER)
                await drain_one()
                targets, _ = engine.open_target_observations.snapshot()
                assert targets == []
                remote_state = "open"
        elif ticks == 7:
            if scenario in {"closed", "absent"}:
                await drain_one()
            else:
                assert engine.queue.qsize() == 0
            engine.request_graceful_shutdown("offline discovery regression complete")
        elapsed += 3600
        return False

    monkeypatch.setattr(engine, "_sleep_or_wake", finish_tick)
    await asyncio.wait_for(engine._producer_loop(REPO), timeout=15)
    reopened = scenario in {"closed", "absent"}
    assert dispatches == [(REPO, NUMBER, HEAD, [RUN])] * (2 if reopened else 1)
    detail = [("GET", f"{PULLS}/{NUMBER}")]
    ci = [("GET", RUNS), ("GET", CHECKS)]
    expected_requests = [("GET", PULLS)] * 3 + detail + ci
    if reopened:
        expected_requests += detail + [("GET", PULLS)] + detail + ci
    else:
        expected_requests += [("GET", PULLS)]
    assert requests == expected_requests
    deliveries = engine.invalidations.get_delivery_metadata(REPO, delivery_id)
    assert [delivery.action for delivery in deliveries] == (["synchronize"] if scenario.endswith("-first") else [])
    targets, _ = engine.open_target_observations.snapshot()
    assert [(target.kind, target.number, target.title) for target in targets] == [("pr", NUMBER, pr["title"])]
