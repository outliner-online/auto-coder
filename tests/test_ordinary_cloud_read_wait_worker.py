"""Native invalidation custody for the exact unsent ordinary Cloud dispatch wait."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from auto_coder import automation_engine, entity_invalidation
from auto_coder.automation_config import Candidate, ExplicitTargetOutcome
from auto_coder.automation_engine import ISSUE_PROCESSING_STAGE, AutomationEngine, _IssueProcessingStageHandler
from auto_coder.cloud_run import CloudRunRepository
from auto_coder.dashboard_detail import evidence_rows
from auto_coder.entity_invalidation import PROCESSING_FAILURE_BACKOFF_SECONDS, CompletionOutcome, DurableInvalidationQueue, EntityIdentity
from auto_coder.execution_trace import get_trace_collector
from auto_coder.github_pending_work import PendingWorkScheduler, WorkIdentity, get_pending_work_store
from auto_coder.issue_dispatch import DispatchOutcome
from auto_coder.util.gh_cache import OpenGitHubEntities, OpenGitHubIssue
from tests.test_ordinary_cloud_read_deferral import PRODUCT, DispatchScenario, pytestmark


def worker_scenario(tmp_path, monkeypatch):
    monkeypatch.setattr("auto_coder.execution_trace.TraceCollector._instance", None)
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    s = DispatchScenario(tmp_path, monkeypatch)
    s.deadline = s.clock + 490
    monkeypatch.setattr(entity_invalidation, "time", SimpleNamespace(time=lambda: s.clock))
    monkeypatch.setattr(automation_engine, "time", SimpleNamespace(time=lambda: s.clock, monotonic=time.monotonic, sleep=time.sleep, strftime=time.strftime))
    s.env.github.get_open_entities_strict = lambda *_: OpenGitHubEntities(issues=[OpenGitHubIssue(17)])
    return s


def reopen_engine(s):
    s.checks = 0
    s.phase = "ordinary-admission"
    engine = AutomationEngine(s.env.github, s.config)
    engine.implementation_slots = s.slots
    engine.invalidations.recover(PRODUCT)
    return engine


async def run_queued_turn(engine):
    assert engine.queue.qsize() == 1
    worker = asyncio.create_task(engine._worker_loop(PRODUCT, 0, "issue"))
    try:
        await asyncio.wait_for(engine.queue.join(), 12)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize("site", ["provider-entry", "fenced-revalidation"])
@pytest.mark.parametrize("later_bound", [False, True])
def test_native_worker_retains_exact_read_wait_then_resumes_once(tmp_path, monkeypatch, site, later_bound):
    s = worker_scenario(tmp_path, monkeypatch)
    s.site = site
    identity = EntityIdentity(PRODUCT, "issue", 17)
    engine = reopen_engine(s)
    deadline = s.deadline + (80 if later_bound else 0)
    if later_bound:
        s.before_refusal = lambda: engine.invalidations.invalidate(identity, delivery_id="during-read", not_before=deadline)

    async def first_turn():
        await engine.invalidate_entity(PRODUCT, "issue", 17)
        await run_queued_turn(engine)

    asyncio.run(first_turn())
    retained = DurableInvalidationQueue(tmp_path / "invalidations.sqlite3").get_deferred(identity)
    assert (retained.reason, retained.retry_not_before) == ("issue_provider_read_deferred", deadline)
    assert retained.api_origin is None
    assert s.retained().read_deferral.retry_at == s.deadline
    assert s.provider.calls == s.comments == []
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == []
    events = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17).events
    waits = [event for event in events if event.stage_id == "issue.dispatch.read-wait" and event.kind == "stage-result"]
    assert waits[-1].facts["retry_at"] == deadline
    assert waits[-1].facts["phase"] == site
    assert waits[-1].facts["effect"] == "scheduling-only"
    (row,) = evidence_rows([waits[-1]])
    assert row["outcome"] == "deferred"
    assert "issue_provider_read_deferred" in row["facts"]
    assert str(deadline) in row["facts"]
    assert not any(event.stage_id == "worker.failure-backoff" for event in events)
    reads = len(s.env.github.family.reads)
    s.site, s.clock = "", deadline - 0.01
    restarted = reopen_engine(s)

    async def early_turn():
        await restarted.invalidate_entity(PRODUCT, "issue", 17, delivery_id="generic-wake")
        await restarted._enqueue_pending_invalidations(PRODUCT)
        assert restarted.queue.qsize() == 0
        assert restarted.invalidations.claim(PRODUCT) is None

    asyncio.run(early_turn())
    direct = restarted._process_single_candidate_unified(PRODUCT, Candidate("issue", dict(s.env.github.family.issues[17]), 0), s.config, origin="worker")
    assert direct.target_outcome is ExplicitTargetOutcome.DEFERRED
    assert direct.retry_not_before == deadline
    assert restarted.pump_issue_implementation_lane(PRODUCT) == []
    assert len(s.env.github.family.reads) == reads
    assert s.provider.calls == []
    assert restarted.invalidations.get_deferred(identity).retry_not_before == deadline
    s.clock = deadline

    async def due_turn():
        scheduler = asyncio.create_task(restarted._invalidation_loop(PRODUCT))
        try:
            for _ in range(200):
                if restarted.queue.qsize() == 1:
                    break
                await asyncio.sleep(0.01)
            await run_queued_turn(restarted)
        finally:
            scheduler.cancel()
            await asyncio.gather(scheduler, return_exceptions=True)

    asyncio.run(due_turn())
    assert s.provider.calls == [(PRODUCT, "main")]
    assert s.retained().outcome is DispatchOutcome.REMOTE_ACCEPTED
    assert CloudRunRepository(PRODUCT).get(17, 0).implementation_attempt == "0"
    assert restarted.invalidations.pending_count(PRODUCT) == 0


@pytest.mark.parametrize("failure", ["provider-entry", "fenced-revalidation", "lost-response"])
def test_native_worker_unknown_keeps_generic_failure_policy_and_suppression(tmp_path, monkeypatch, failure):
    s = worker_scenario(tmp_path, monkeypatch)
    if failure == "lost-response":
        s.provider.lost = True
    else:
        s.site, s.failure = failure, "string"
    engine = reopen_engine(s)
    identity = EntityIdentity(PRODUCT, "issue", 17)

    async def first_turn():
        await engine.invalidate_entity(PRODUCT, "issue", 17)
        await run_queued_turn(engine)

    asyncio.run(first_turn())
    retained = engine.invalidations.get_deferred(identity)
    assert (retained.reason, retained.retry_not_before) == ("operational_processing_failure", s.clock + PROCESSING_FAILURE_BACKOFF_SECONDS)
    assert s.retained().outcome is DispatchOutcome.INDETERMINATE
    assert s.retained().read_deferral is None
    expected = [(PRODUCT, "main")] if failure == "lost-response" else []
    assert s.provider.calls == expected
    s.site, s.clock = "", retained.retry_not_before
    restarted = reopen_engine(s)

    async def resume():
        await restarted._enqueue_pending_invalidations(PRODUCT)
        await run_queued_turn(restarted)

    asyncio.run(resume())
    assert s.provider.calls == expected
    assert s.retained().outcome is DispatchOutcome.INDETERMINATE


@pytest.mark.parametrize("site", ["provider-entry", "fenced-revalidation"])
def test_native_worker_failed_wait_write_stops_without_ack_or_shorter_retry(tmp_path, monkeypatch, site):
    s = worker_scenario(tmp_path, monkeypatch)
    s.site = site
    engine = reopen_engine(s)
    engine.invalidations._connection.execute("CREATE TRIGGER refuse_read_wait BEFORE UPDATE OF deferral_reason ON entity_invalidations WHEN NEW.deferral_reason = 'issue_provider_read_deferred' BEGIN SELECT RAISE(ABORT, 'isolated failed wait write'); END")

    async def failed_turn():
        await engine.invalidate_entity(PRODUCT, "issue", 17)
        worker = asyncio.create_task(engine._worker_loop(PRODUCT, 0, "issue"))
        await asyncio.wait_for(worker, 12)
        assert engine.queue.qsize() == 0

    asyncio.run(failed_turn())
    identity = EntityIdentity(PRODUCT, "issue", 17)
    assert engine.invalidations.pending_count(PRODUCT) == 1
    assert engine.invalidations.claim(PRODUCT) is None
    assert engine.invalidations.get_deferred(identity) is None
    assert s.retained().read_deferral.retry_at == s.deadline
    assert s.provider.calls == []
    events = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17).events
    failures = [event for event in events if event.stage_id == "worker.failure-backoff" and event.kind == "stage-result"]
    assert failures[-1].outcome == "failed"
    assert failures[-1].facts["retry_at"] is None
    assert not any(event.stage_id == "issue.dispatch.read-wait" for event in events)


@pytest.mark.parametrize("origin", ["capacity-refill", "pending-work"])
@pytest.mark.parametrize("site", ["provider-entry", "fenced-revalidation"])
def test_nonworker_origin_transfers_exact_wait_to_native_worker(tmp_path, monkeypatch, origin, site):
    s = worker_scenario(tmp_path, monkeypatch)
    s.site = site
    engine = reopen_engine(s)
    identity = EntityIdentity(PRODUCT, "issue", 17)
    if origin == "capacity-refill":
        assert asyncio.run(engine._refill_normal_implementation_slots(PRODUCT)) is True
    else:
        store = get_pending_work_store(PRODUCT)
        obligation = store.schedule_reevaluation(WorkIdentity(PRODUCT, "issue:17", ISSUE_PROCESSING_STAGE, ""), ("authoritative-refresh", ISSUE_PROCESSING_STAGE), now=s.clock)
        scheduler = PendingWorkScheduler(store, repository=PRODUCT)
        handler = _IssueProcessingStageHandler(engine, PRODUCT)
        scheduler.register_handler(ISSUE_PROCESSING_STAGE, handler)
        asyncio.run(scheduler._claim_and_run(obligation, handler.dispatch))
        assert store.get(obligation.identity) is None
    assert s.provider.calls == []
    retained = engine.invalidations.get_deferred(identity)
    assert (retained.reason, retained.retry_not_before) == ("issue_provider_read_deferred", s.deadline)
    assert s.retained().read_deferral.phase == site
    reads = len(s.env.github.family.reads)
    s.site, s.clock = "", s.deadline - 1
    assert asyncio.run(engine._refill_normal_implementation_slots(PRODUCT)) is True
    assert len(s.env.github.family.reads) == reads
    assert engine.invalidations.claim(PRODUCT) is None
    s.clock = s.deadline
    restarted = reopen_engine(s)

    async def resume():
        await restarted._enqueue_pending_invalidations(PRODUCT)
        await run_queued_turn(restarted)

    asyncio.run(resume())
    assert s.provider.calls == [(PRODUCT, "main")]
    assert s.retained().outcome is DispatchOutcome.REMOTE_ACCEPTED


def test_refill_wait_custody_failure_preserves_error_and_repository_barrier(tmp_path, monkeypatch):
    s = worker_scenario(tmp_path, monkeypatch)
    s.site = "fenced-revalidation"
    engine = reopen_engine(s)
    engine.invalidations._connection.execute("CREATE TRIGGER refuse_wait_insert BEFORE INSERT ON entity_invalidations WHEN NEW.deferral_reason = 'issue_provider_read_deferred' BEGIN SELECT RAISE(ABORT, 'isolated failed wake write'); END")
    assert asyncio.run(engine._refill_normal_implementation_slots(PRODUCT)) is True
    assert engine._refill_admission_paused(PRODUCT, 17)
    assert engine._refill_admission_paused(PRODUCT, 19)
    assert s.retained().read_deferral.retry_at == s.deadline
    assert s.provider.calls == []
    (fault,) = engine._refill_fault_snapshot()
    assert (fault.target, fault.exception_class, fault.disposition) == (None, "PendingWorkPersistenceError", "intervention_required")
    assert asyncio.run(engine._refill_normal_implementation_slots(PRODUCT)) is True
    assert s.provider.calls == []


def test_inflight_older_completion_cannot_clear_transferred_wait(tmp_path, monkeypatch):
    s = worker_scenario(tmp_path, monkeypatch)
    s.site = "provider-entry"
    result = s.engine_dispatch()
    engine = reopen_engine(s)
    identity = EntityIdentity(PRODUCT, "issue", 17)
    engine.invalidations.invalidate(identity)
    older = engine.invalidations.claim(PRODUCT)
    assert engine.invalidations.begin_processing(older)
    engine._retain_issue_provider_read_wait(result, s.deadline + 100)
    assert engine.invalidations.complete_with_outcome(older).outcome is CompletionOutcome.FOLLOWUP_PENDING
    reopened = DurableInvalidationQueue(tmp_path / "invalidations.sqlite3")
    assert reopened.get_deferred(identity).retry_not_before == s.deadline + 100
    assert reopened.claim(PRODUCT) is None


def test_already_queued_wake_reparks_before_any_authority_read(tmp_path, monkeypatch):
    s = worker_scenario(tmp_path, monkeypatch)
    s.site = "provider-entry"
    result = s.engine_dispatch()
    engine = reopen_engine(s)
    reads = len(s.env.github.family.reads)

    async def queued_race():
        await engine.invalidate_entity(PRODUCT, "issue", 17)
        engine._retain_issue_provider_read_wait(result)
        await run_queued_turn(engine)

    asyncio.run(queued_race())
    assert len(s.env.github.family.reads) == reads
    assert s.checks == 0
    assert s.provider.calls == []
    assert engine.invalidations.get_deferred(EntityIdentity(PRODUCT, "issue", 17)).retry_not_before == s.deadline


def test_failed_pending_handoff_preserves_its_unfinished_effects(tmp_path, monkeypatch):
    s = worker_scenario(tmp_path, monkeypatch)
    s.site = "fenced-revalidation"
    engine = reopen_engine(s)
    engine.invalidations._connection.execute("CREATE TRIGGER refuse_pending_wake BEFORE INSERT ON entity_invalidations WHEN NEW.deferral_reason = 'issue_provider_read_deferred' BEGIN SELECT RAISE(ABORT, 'isolated failed pending handoff'); END")
    store = get_pending_work_store(PRODUCT)
    obligation = store.schedule_reevaluation(WorkIdentity(PRODUCT, "issue:17", ISSUE_PROCESSING_STAGE, ""), ("authoritative-refresh", ISSUE_PROCESSING_STAGE), now=s.clock)
    scheduler = PendingWorkScheduler(store, repository=PRODUCT)
    handler = _IssueProcessingStageHandler(engine, PRODUCT)
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, handler)
    asyncio.run(scheduler._claim_and_run(obligation, handler.dispatch))
    assert store.get(obligation.identity).unfinished_effects == obligation.unfinished_effects
    assert engine._refill_admission_paused(PRODUCT, 17)
    assert s.retained().read_deferral.retry_at == s.deadline
    assert s.provider.calls == []
