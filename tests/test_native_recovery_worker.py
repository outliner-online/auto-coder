"""Durable worker scheduling joined to real native preparation and review."""

from __future__ import annotations

import asyncio
import time

import pytest

from auto_coder.automation_engine import AutomationEngine
from auto_coder.entity_invalidation import DurableInvalidationQueue, EntityIdentity
from tests.test_native_recovery_pr_flow import PR_NUMBER, REPO_NAME, audit_store, recovery_flow  # noqa: F401


@pytest.fixture(autouse=True)
def _real_commands(_use_real_commands):
    """The worker invokes the committed fixture's actual native commands."""


def configure_worker(flow, monkeypatch):
    database = flow.root / "native-recovery-invalidations.sqlite3"
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(database))
    flow.scenario.config.PR_ALLOWLIST = [701]
    flow.scenario.config.jules_mode = False
    flow.scenario.pr_data["user"]["id"] = 701
    flow.scenario.pr_data["body"] += "\n<!-- auto-coder:local -->"
    flow.scenario.client.get_pull_request_metadata_strict.return_value = flow.scenario.pr_data
    flow.scenario.client.get_pull_request.return_value = flow.scenario.pr_data
    flow.scenario.client.get_pr_details.side_effect = lambda pr: pr
    flow.scenario.client.get_issue_timeline_strict.return_value = []
    flow.scenario.client.get_parent_issue_details.return_value = None
    flow.scenario.client.get_pr_linked_issues.return_value = []
    flow.merge.return_value = False
    return database


async def run_until(engine, flow, predicate, *, invalidate=False):
    consumer = asyncio.create_task(engine._invalidation_loop(REPO_NAME))
    worker = asyncio.create_task(engine._worker_loop(REPO_NAME, 0))
    try:
        if invalidate:
            await engine.invalidate_entity(REPO_NAME, "pr", PR_NUMBER)
        deadline = time.monotonic() + 20
        while not predicate() and not worker.done() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        if worker.done():
            await worker
        assert predicate(), (flow.stages(), engine.invalidations.get_deferred(EntityIdentity(REPO_NAME, "pr", PR_NUMBER)))
    finally:
        consumer.cancel()
        worker.cancel()
        await asyncio.gather(consumer, worker, return_exceptions=True)


def test_environment_recovery_worker_resumes_at_original_deadline_without_event(recovery_flow, monkeypatch):
    flow = recovery_flow
    database = configure_worker(flow, monkeypatch)
    identity = EntityIdentity(REPO_NAME, "pr", PR_NUMBER)
    engine = AutomationEngine(flow.scenario.client, flow.scenario.config)

    asyncio.run(run_until(engine, flow, lambda: flow.record is not None and flow.record.phase == "pending" and engine.invalidations.get_deferred(identity) is not None, invalidate=True))
    original = flow.record
    retained = engine.invalidations.get_deferred(identity)
    assert retained.retry_not_before == original.retry_not_before
    assert flow.stages() == ["model", "prepare"]

    # Restart both durable owners, without injecting a webhook or an invalidation.
    flow.restart()
    flow.ready()
    restarted = AutomationEngine(flow.scenario.client, flow.scenario.config)
    restarted.invalidations.recover(REPO_NAME)
    assert restarted.invalidations.pending_count(REPO_NAME) == 1
    assert restarted.invalidations.claim(REPO_NAME) is None
    assert DurableInvalidationQueue(database).get_deferred(identity).retry_not_before == original.retry_not_before
    flow.clock[0] = original.retry_not_before + 1

    asyncio.run(run_until(restarted, flow, lambda: flow.record.phase == "consumed" and flow.stages().count("model") == 2 and restarted.invalidations.pending_count(REPO_NAME) == 0))
    assert flow.stages() == ["model", "prepare", "prepare", "readiness", "test", "model"]
    assert len(flow.history()) == 2 and len(flow.native_reviews) == 2
    assert "recovered-native-result-3149" in flow.scenario.reviewer.prompts[0]
    assert flow.record.retry_not_before == original.retry_not_before
    assert restarted.invalidations.get_deferred(identity) is None


@pytest.mark.parametrize("overlapping_invalidation", [False, True])
def test_environment_recovery_worker_retains_claim_when_deadline_write_fails(recovery_flow, monkeypatch, overlapping_invalidation):
    flow = recovery_flow
    database = configure_worker(flow, monkeypatch)
    identity = EntityIdentity(REPO_NAME, "pr", PR_NUMBER)
    engine = AutomationEngine(flow.scenario.client, flow.scenario.config)
    engine.invalidations._connection.execute("CREATE TRIGGER reject_native_retry BEFORE UPDATE OF retry_not_before ON entity_invalidations WHEN NEW.retry_not_before IS NOT NULL BEGIN SELECT RAISE(ABORT, 'disk unavailable'); END")
    if overlapping_invalidation:

        def another_event(_review):
            engine.invalidations.invalidate(identity, delivery_id="overlapping-publication-notification")

        flow.publication_transform = another_event

    async def first_worker():
        worker = asyncio.create_task(engine._worker_loop(REPO_NAME, 0))
        try:
            await engine.invalidate_entity(REPO_NAME, "pr", PR_NUMBER)
            deadline = time.monotonic() + 20
            while not worker.done() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert worker.done(), (flow.stages(), flow.record)
            await worker
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(first_worker())
    original = flow.record
    assert original is not None and original.phase == "pending"
    assert flow.stages() == ["model", "prepare"]
    assert len(flow.native_reviews) == 1
    state = engine.invalidations._connection.execute("SELECT state, generation, claimed_generation FROM entity_invalidations WHERE repository=? AND entity_type='pr' AND entity_number=?", (REPO_NAME, PR_NUMBER)).fetchone()
    assert tuple(state) == ("processing", 2 if overlapping_invalidation else 1, 1)
    assert engine.invalidations.pending_count(REPO_NAME) == 1
    flow.merge.assert_not_called()

    engine.invalidations._connection.execute("DROP TRIGGER reject_native_retry")
    flow.publication_transform = None
    flow.restart()
    recovered = DurableInvalidationQueue(database)
    recovered.recover(REPO_NAME)
    restarted = AutomationEngine(flow.scenario.client, flow.scenario.config)
    asyncio.run(run_until(restarted, flow, lambda: restarted.invalidations.get_deferred(identity) is not None))
    assert flow.record == original
    assert restarted.invalidations.get_deferred(identity).retry_not_before == original.retry_not_before
    assert len(flow.native_reviews) == 1
    assert flow.stages() == ["model", "prepare"]
