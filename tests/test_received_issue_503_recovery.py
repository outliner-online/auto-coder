"""Independent received-503 witness using production refill, wire and durable dispatch."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import httpx
import pytest

from auto_coder.automation_config import Candidate
from auto_coder.automation_engine import ISSUE_PROCESSING_STAGE, DependencySatisfaction, _IssueProcessingStageHandler
from auto_coder.github_pending_work import PendingReason, PendingWorkScheduler, PendingWorkStore
from auto_coder.github_request_governor import GitHubRequestDeferred
from auto_coder.implementation_slots import ImplementationOwner
from auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, RequestProvenance
from tests.test_initial_issue_read_recovery import read_flow, scan


def assert_no_target_effects(engine, launches):
    assert 7 not in launches
    assert not any(c.args[1] == 7 for c in engine.github.add_labels.call_args_list)
    assert not any(c.args[1] == 7 for c in engine.github.remove_labels.call_args_list)
    assert all(c.args[0].number != 7 for c in engine.implementation_slots.start_execution.call_args_list)


@pytest.mark.parametrize("read_flow", ["503", "interrupted"], indirect=True)
def test_received_503_recovers_through_reopened_store(read_flow):
    engine, store, state, calls, launches = read_flow
    state["headers"] = {"Retry-After": "37"}
    with patch("time.time", return_value=1000):
        completed = asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    assert completed is False, engine.get_status()["refill_faults"]
    assert launches == [8]
    assert engine.get_status()["refill_faults"] == []
    [pending] = store.all_pending()
    assert pending.reason is PendingReason.READ_UNAVAILABLE
    failure = state["results"][0].failure.outcome
    [observed] = [o for o in state["observations"] if o.status == 503]
    assert failure == observed
    assert (observed.context.method, observed.context.repository, observed.context.item) == ("GET", "owner/repo", "7")
    assert observed.context.endpoint_template == "/repos/owner/repo/issues/{id}"
    assert observed.provenance is RequestProvenance.NETWORK
    assert observed.metadata.retry_after_seconds == 37
    assert pending.not_before == 1037
    assert failure.status == 503
    assert failure.classification is GitHubApiOutcome.REMOTE_ERROR
    assert failure.delivery is DeliveryCertainty.HTTP_RESPONSE_RECEIVED
    assert calls.count(7) == 2
    assert_no_target_effects(engine, launches)
    assert ImplementationOwner("issue", 7) not in engine.implementation_slots.active_owners()
    reopened = PendingWorkStore(store.db_path)
    state["store"] = reopened
    clock = [pending.not_before - 0.01]
    scheduler = PendingWorkScheduler(reopened, repository="owner/repo", clock=lambda: clock[0])
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    state["fail"] = False
    scan(scheduler)
    assert calls.count(7) == 2
    engine._process_single_candidate("owner/repo", Candidate("issue", dict(state["recovered"]), 0, issue_number=7))
    assert calls.count(7) == 2
    assert reopened.all_pending() == [pending]
    clock[0] = pending.not_before + 1
    with patch("time.time", return_value=clock[0]):
        scan(scheduler)
    assert launches == [8, 7]
    assert reopened.all_pending() == []
    scan(scheduler)
    assert launches == [8, 7]


@pytest.mark.parametrize("read_flow", ["403"], indirect=True)
def test_received_forbidden_keeps_intervention(read_flow):
    engine, store, state, calls, launches = read_flow
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    assert launches == [8]
    assert store.all_pending() == []
    [denied] = [o for o in state["observations"] if o.status == 403]
    assert denied.context.method == "GET" and denied.context.endpoint_template == "/repos/owner/repo/issues/{id}"
    assert denied.context.repository == "owner/repo" and denied.context.item == "7"
    assert denied.classification is GitHubApiOutcome.FORBIDDEN
    assert denied.delivery is DeliveryCertainty.HTTP_RESPONSE_RECEIVED
    assert denied.provenance is RequestProvenance.NETWORK
    assert_no_target_effects(engine, launches)
    [fault] = engine.get_status()["refill_faults"]
    assert fault["target"] == 7
    assert fault["exception_class"] == "HTTPStatusError"
    assert fault["disposition"] == "intervention_required"


@pytest.mark.parametrize("read_flow", ["429"], indirect=True)
def test_received_throttle_keeps_governor_policy(read_flow):
    engine, store, state, calls, launches = read_flow
    assert engine.github.get_issue_dispatch_snapshot_strict("owner/repo", 7)["id"] == 70
    with pytest.raises(httpx.HTTPStatusError) as raised:
        engine.github.get_issue_dispatch_snapshot_strict("owner/repo", 7)
    response = raised.value.response
    evidence = response.extensions["auto_coder_request_outcome"]
    assert evidence in state["observations"]
    assert evidence.status == 429
    assert evidence.classification is GitHubApiOutcome.THROTTLED
    assert evidence.delivery is DeliveryCertainty.HTTP_RESPONSE_RECEIVED
    with pytest.raises(GitHubRequestDeferred):
        engine.github.get_issue_dispatch_snapshot_strict("owner/repo", 7)
    assert calls == [7, 7]
    assert store.all_pending() == []
    assert launches == []


@pytest.mark.parametrize("read_flow", ["503"], indirect=True)
@pytest.mark.parametrize("guidance,delay", [("37", 37), (None, 1), ("invalid", 1)])
def test_received_503_retry_guidance_and_retained_deadline(read_flow, guidance, delay):
    engine, store, state, calls, launches = read_flow
    state["headers"] = {"Retry-After": guidance} if guidance else {}
    with patch("time.time", return_value=1000):
        asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    [pending] = store.all_pending()
    assert pending.not_before == 1000 + delay
    failure = state["results"][0].failure
    assert failure.outcome.metadata.retry_after_seconds == (37 if guidance == "37" else None)
    assert failure.outcome.classification is GitHubApiOutcome.REMOTE_ERROR
    assert failure.outcome.delivery is DeliveryCertainty.HTTP_RESPONSE_RECEIVED
    assert failure.outcome.status == 503
    clock = [pending.not_before - 0.01]
    scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: clock[0])
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    scan(scheduler)
    assert calls.count(7) == 2
    retained = store.defer(pending.identity, failure, (), read_reevaluation=True, now=1001, governor_deadline=1100)
    assert retained.not_before == 1100
    retained = store.defer(pending.identity, failure, (), read_reevaluation=True, now=1002)
    assert retained.not_before == 1100
    clock[0] = 1099.99
    scan(scheduler)
    assert calls.count(7) == 2
    assert retained.throttle_attempts == 3
    assert "status=503; delivery=http_response_received" in retained.last_error
    assert launches == [8]


@pytest.mark.parametrize("read_flow", ["503", "interrupted"], indirect=True)
@pytest.mark.parametrize("failed_read", [1, 2])
def test_received_503_later_pending_reads_share_configured_bound(read_flow, monkeypatch, failed_read):
    engine, store, state, calls, launches = read_flow
    state["headers"] = {"Retry-After": "3"}
    monkeypatch.setattr("auto_coder.github_pending_work.MAX_THROTTLED_RETRIES", 1)
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    [pending] = store.all_pending()
    assert pending.throttle_attempts == 1
    state["fail"] = False
    state["late_fail_at"] = calls.count(7) + failed_read
    scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: pending.not_before + 1)
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    with patch("time.time", return_value=pending.not_before + 1):
        scan(scheduler)
    [blocked] = store.all_pending()
    assert blocked.identity == pending.identity
    assert blocked.throttle_attempts == 2
    assert blocked.reason is PendingReason.READ_RETRIES_EXHAUSTED
    assert blocked.not_before == 0
    assert "status=503; delivery=http_response_received" in blocked.last_error
    assert store.due(float("inf")) == []
    state["late_fail_at"] = None
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    assert store.all_pending() == [blocked]
    assert launches == [8]


@pytest.mark.parametrize("read_flow", ["503"], indirect=True)
def test_received_503_relationship_read_keeps_original_error(read_flow):
    engine, store, state, calls, launches = read_flow
    state["fail_relation"] = True
    with pytest.raises(httpx.HTTPStatusError) as raised:
        engine.github._read_issue_resource("owner/repo", 7, "comments")
    evidence = raised.value.response.extensions["auto_coder_request_outcome"]
    assert evidence.status == 503
    assert evidence.classification is GitHubApiOutcome.REMOTE_ERROR
    assert evidence.delivery is DeliveryCertainty.HTTP_RESPONSE_RECEIVED
    assert evidence.context.endpoint_template.endswith("/comments")
    assert store.all_pending() == []
    assert launches == []


@pytest.mark.parametrize("read_flow", ["interrupted"], indirect=True)
@pytest.mark.parametrize("status", [200, 403, 502])
def test_other_interrupted_responses_keep_read_error(read_flow, status):
    engine, store, state, calls, launches = read_flow
    state.update(headers={}, status=status)
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    [fault] = engine.get_status()["refill_faults"]
    assert (fault["target"], fault["exception_class"], fault["disposition"]) == (7, "ReadError", "intervention_required")
    assert calls.count(7) == 2
    assert store.all_pending() == []
    assert launches == [8]
    assert_no_target_effects(engine, launches)


@pytest.mark.parametrize("read_flow", ["503"], indirect=True)
@pytest.mark.parametrize("refusal", ["dependency", "owner"])
def test_due_fresh_refusal_prevents_effects(read_flow, refusal):
    engine, store, state, calls, launches = read_flow
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    [pending] = store.all_pending()
    state["fail"] = False
    scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: pending.not_before + 1)
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    if refusal == "owner":
        assert engine.implementation_slots.start_execution(ImplementationOwner("issue", 7))
        engine.implementation_slots.start_execution.reset_mock()
    with patch.object(engine, "_reconcile_sibling_dependencies", return_value=DependencySatisfaction.WAITING if refusal == "dependency" else DependencySatisfaction.SATISFIED) as gate:
        with patch("time.time", return_value=pending.not_before + 1):
            scan(scheduler)
        if refusal == "dependency":
            assert gate.call_args.args[:2] == ("owner/repo", 7)
        else:
            assert ImplementationOwner("issue", 7) in engine.implementation_slots.active_owners()
    assert calls.count(7) >= 4
    assert_no_target_effects(engine, launches)


@pytest.mark.parametrize("read_flow", ["503"], indirect=True)
def test_due_read_serializes_overlapping_broadcast(read_flow, monkeypatch):
    engine, store, state, calls, launches = read_flow
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    [pending] = store.all_pending()
    state["fail"] = False
    scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: pending.not_before + 1)
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    entered, release = Event(), Event()
    strict = engine.github.get_issue_dispatch_snapshot_strict

    def pause_common_read(repo, number):
        if number == 7 and calls.count(7) == 3:
            entered.set()
            assert release.wait(10)
        return strict(repo, number)

    monkeypatch.setattr(engine.github, "get_issue_dispatch_snapshot_strict", pause_common_read)
    with patch("time.time", return_value=pending.not_before + 1), ThreadPoolExecutor(max_workers=1) as pool:
        due = pool.submit(scan, scheduler)
        try:
            assert entered.wait(10)
            broadcast = engine._process_single_candidate("owner/repo", Candidate("issue", dict(state["recovered"]), 0, issue_number=7), origin="durable-invalidation-worker")
            assert "read_unavailable" in broadcast.error
            assert calls.count(7) == 3
            [running] = store.all_pending()
            assert running.identity == pending.identity and running.throttle_attempts == 1
            assert_no_target_effects(engine, launches)
        finally:
            release.set()
        due.result(timeout=10)
    assert launches == [8, 7]
    assert store.all_pending() == []
