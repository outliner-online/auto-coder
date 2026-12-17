"""Release #3159: offline controller/refill/HTTP/pending-work regressions."""

import asyncio
from dataclasses import replace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from auto_coder.automation_config import AutomationConfig, Candidate
from auto_coder.automation_engine import ISSUE_PROCESSING_STAGE, AutomationEngine, _issue_content_revision, _IssueProcessingStageHandler
from auto_coder.execution_trace import Outcome, TraceCollector, get_trace_collector
from auto_coder.github_pending_work import MAX_THROTTLED_RETRIES, PendingReason, PendingWorkPersistenceError, PendingWorkScheduler, PendingWorkStore, WorkIdentity
from auto_coder.github_request_governor import GitHubRequestGovernor
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_dispatch import DispatchOutcome, DispatchResult, IssueAttemptIdentity
from auto_coder.ordinary_issue_adapter import IssueDispatchExecution
from auto_coder.util.gh_cache import GitHubClient, OpenGitHubEntities, OpenGitHubIssue
from auto_coder.util.github_request_outcome import (
    DeliveryCertainty,
    DiagnosticTransport,
    GitHubApiOutcome,
    GitHubRequestContext,
    GitHubRequestError,
    GitHubRequestOutcome,
    GitHubResponseMetadata,
    RequestProvenance,
    configure_github_request_boundary,
)


@pytest.fixture(params=["protocol", "503"])
def read_flow(tmp_path, monkeypatch, request):
    TraceCollector._instance = None
    issue = {"id": 70, "number": 7, "title": "Read recovery", "body": "## Requirements\nREQ-001: Preserve behavior.", "state": "open", "updated_at": "2026-12-01T00:00:00Z", "labels": [{"name": "implementation-ready"}], "user": {"id": 1}}
    store = PendingWorkStore(tmp_path / "pending.db")
    state = {"fail": True, "recovered": dict(issue), "store": store}
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda _repository: state["store"])
    GitHubClient.reset_singleton()
    github = GitHubClient.get_instance("offline-token")

    governor = GitHubRequestGovernor(store_path=tmp_path / "governor.sqlite3", wait_budget=0)

    state["observations"] = []

    def observe(outcome):
        state["observations"].append(outcome)
        governor.observe(outcome)

    def new_engine():
        engine = AutomationEngine(github, AutomationConfig(jules_mode=False))
        engine.implementation_slots = ImplementationSlotRepository("owner/repo", 3, tmp_path / "slots.json")
        engine.implementation_slots.start_execution = MagicMock(wraps=engine.implementation_slots.start_execution)
        engine._is_issue_author_allowed = lambda _snapshot: True
        engine._defer_initial_issue_stabilization = lambda *_args: False
        engine._is_issue_specification_validation_enabled = lambda *_args: False
        engine._is_issue_decomposition_validation_enabled = lambda *_args: False
        engine.pending_work_scheduler = MagicMock()
        state["engine"] = engine
        configure_github_request_boundary(governor.admit_blocking, observe)
        return engine

    state["new_engine"] = new_engine
    engine = new_engine()
    github.get_open_entities_strict = lambda _repo: OpenGitHubEntities(issues=[OpenGitHubIssue(7), OpenGitHubIssue(8)])
    github.get_issue_details = lambda value: value
    github.get_parent_issue_number_strict = lambda *_args: None
    github.get_direct_sub_issues_strict = lambda _repo, number: state.get("children", []) if number == 7 else []
    github.add_labels = MagicMock()
    github.remove_labels = MagicMock()
    fault_type = httpx.ConnectError if getattr(request, "param", "protocol") == "connect" else httpx.RemoteProtocolError
    request_mode = request.param
    state["mode"] = request_mode
    state["delivery"] = "http_response_received" if request_mode == "503" else "indeterminate_after_possible_send"
    calls = []
    launches = []

    class InterruptedBody(httpx.SyncByteStream):
        def __iter__(self):
            yield b"{"
            raise httpx.ReadError("Interrupted after headers")

    def wire(request):
        state.setdefault("paths", []).append((request.method, request.url.path))
        assert request.method == "GET"
        parts = request.url.path.split("/")
        if len(parts) == 5:
            return httpx.Response(200, json=[], request=request)
        number = int(parts[5])
        if len(parts) > 6 and parts[6] == "parent":
            return httpx.Response(404, json={"message": "Not Found"}, request=request)
        if len(parts) > 6 and state.get("fail_relation"):
            return httpx.Response(503, json={"message": "Service Unavailable"}, request=request)
        if len(parts) > 6:
            return httpx.Response(200, json=[], request=request)
        calls.append(number)
        # Enumeration succeeds; common dispatch's initial snapshot fails.
        if number == state.get("fault_target", 7) and ((state["fail"] and calls.count(number) >= 2) or calls.count(number) == state.get("late_fail_at")):
            if request_mode == "interrupted":
                assert request.headers["authorization"] == "Bearer offline-token"
                return httpx.Response(state.get("status", 503), headers=state["headers"], stream=InterruptedBody(), request=request)
            if request_mode in {"503", "403", "429"}:
                assert request.headers["authorization"] == "Bearer offline-token"
                return httpx.Response(int(request_mode), headers=state.get("headers", {}), json={"message": "Service Unavailable" if request_mode == "503" else "Forbidden"}, request=request)
            raise fault_type("Offline read interrupted", request=request)
        payload = state["recovered"] if number == 7 else {**issue, "number": 8, "id": 80}
        return httpx.Response(200, json=payload, request=request)

    if request_mode == "interrupted":
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _transport, request: wire(request))
    else:
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda **_kwargs: httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(wire), admission_hook=governor.admit_blocking, observation_hook=observe, subsystem="controller-issue-read")))
    real_process = engine._process_single_candidate

    def observed_process(*args, **kwargs):
        result = real_process(*args, **kwargs)
        state.setdefault("results", []).append(result)
        return result

    engine._process_single_candidate = observed_process

    def provider(_repo, snapshot, *_args, **_kwargs):
        number = snapshot["number"]
        assert ImplementationOwner("issue", number) in state["engine"].implementation_slots.active_owners()
        if number == 7:
            assert snapshot["title"] == state["recovered"]["title"]
        launches.append(number)
        return IssueDispatchExecution(DispatchResult(IssueAttemptIdentity("owner", "repo", number, "offline-attempt"), DispatchOutcome.LOCAL_COMPLETED), ["Offline provider completed"])

    monkeypatch.setattr("auto_coder.issue_processor._ordinary_issue_candidates", lambda *_args: [])
    monkeypatch.setattr("auto_coder.issue_processor._dispatch_issue_candidates", provider)
    yield engine, store, state, calls, launches
    configure_github_request_boundary()
    governor.close()
    GitHubClient.reset_singleton()
    TraceCollector._instance = None


def scan(scheduler):
    async def run():
        await scheduler._dispatch_due()
        if scheduler._tasks:
            await asyncio.gather(*tuple(scheduler._tasks))

    asyncio.run(run())


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("read_flow", ["connect", "protocol", "503"], indirect=True)
@pytest.mark.parametrize("recovery", ["healthy", "closed", "not_ready", "edited", "busy", "new_child"])
def test_refill_read_failure_retains_fresh_evaluation(read_flow, recovery, restart):
    engine, store, state, calls, launches = read_flow
    assert asyncio.run(engine._refill_normal_implementation_slots("owner/repo")) is False
    assert engine.get_status()["refill_faults"] == []
    assert launches == [8], (state.get("paths"), [(r.number, r.error, r.actions) for r in state.get("results", [])])
    retained = store.all_pending()
    assert len(retained) == 1
    obligation = retained[0]
    assert obligation.identity.entity == "issue:7"
    assert obligation.identity.revision == ""
    assert obligation.reason.value == "read_unavailable"
    assert obligation.automatically_retryable
    assert ("remote_error" if state["delivery"] == "http_response_received" else "transport_failure") in obligation.last_error
    assert obligation.not_before > 0
    events = get_trace_collector().get_snapshot(item_type="issue", item_number=7).events
    refresh = [event for event in events if event.stage_id == "issue.strict-refresh"]
    assert len(refresh) == 1
    assert refresh[0].outcome == Outcome.DEFERRED.value
    assert refresh[0].facts == {"reason": "read_unavailable", "delivery": state["delivery"]}
    assert not any(event.stage_id == "issue.dispatch-route" for event in events)
    first_result = state["results"][0]
    assert first_result.initial_read_reevaluation_retained is True
    assert first_result.failure.outcome.delivery.value == state["delivery"]
    assert ImplementationOwner("issue", 7) not in engine.implementation_slots.active_owners()
    assert all(call.args[1] != 7 for call in engine.github.add_labels.call_args_list)
    assert all(call.args[1] != 7 for call in engine.github.remove_labels.call_args_list)
    before = list(calls)
    engine._process_single_candidate("owner/repo", Candidate("issue", dict(state["recovered"]), 0, issue_number=7), origin="durable-invalidation-worker")
    assert asyncio.run(engine._refill_normal_implementation_slots("owner/repo")) is True
    assert calls.count(7) == before.count(7)
    assert store.all_pending() == retained
    # Exercise both a serving controller and a restarted controller over SQLite.
    recovered_store = PendingWorkStore(store.db_path) if restart else store
    state["store"] = recovered_store
    if restart:
        engine = state["new_engine"]()
    clock = [obligation.not_before - 0.01]
    scheduler = PendingWorkScheduler(recovered_store, repository="owner/repo", clock=lambda: clock[0])
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    view = scheduler.snapshot()
    assert view[0]["reason"] == "read_unavailable"
    assert view[0]["blocked"] is None
    scan(scheduler)
    assert calls.count(7) == before.count(7)
    state["fail"] = False
    if recovery == "closed":
        state["recovered"]["state"] = "closed"
    elif recovery == "not_ready":
        state["recovered"]["labels"] = []
    elif recovery == "edited":
        state["recovered"]["title"] = "Fresh edited title"
    elif recovery == "busy":
        assert engine.implementation_slots.start_execution(ImplementationOwner("issue", 7)) is not None
    elif recovery == "new_child":
        state["children"] = [{**state["recovered"], "number": 9}]
    # Advance the controller's wall clock too, so common intake sees the due deadline.
    clock[0] = obligation.not_before + 1
    with patch("time.time", return_value=clock[0]):
        scan(scheduler)
    assert launches.count(7) == (1 if recovery in {"healthy", "edited"} else 0)
    if recovery in {"healthy", "edited", "closed", "not_ready"}:
        assert recovered_store.all_pending() == []
    assert engine.get_status()["refill_faults"] == []


@pytest.mark.parametrize("change", ["method", "kind", "repository", "item", "endpoint", "classification", "status", "delivery", "provenance", "generic", "serialized", "retry", "continuation", "advance_attempt"])
def test_unrelated_snapshot_failure_keeps_intervention(read_flow, change):
    """REQ-001: no transport-wide or implicit definitely-unsent authority."""

    engine, store, state, calls, launches = read_flow
    context = GitHubRequestContext("op", "attempt", "controller-issue-read", "https://api.github.com", "GET", "read", "/repos/owner/repo/issues/{id}", "owner/repo", "7")
    outcome = GitHubRequestOutcome(context, None, GitHubApiOutcome.TRANSPORT_FAILURE, RequestProvenance.NETWORK, DeliveryCertainty.INDETERMINATE, GitHubResponseMetadata(), 1)
    if state["delivery"] == "http_response_received":
        outcome = replace(outcome, status=503, classification=GitHubApiOutcome.REMOTE_ERROR, delivery=DeliveryCertainty.HTTP_RESPONSE_RECEIVED)
    contexts = {"method": {"method": "PATCH"}, "kind": {"kind": "mutation"}, "repository": {"repository": "other/repo"}, "item": {"item": "8"}, "endpoint": {"endpoint_template": "/repos/owner/repo/issues/{id}/comments"}}
    if change in contexts:
        outcome = replace(outcome, context=replace(context, **contexts[change]))
    elif change == "classification":
        outcome = replace(outcome, classification=GitHubApiOutcome.FORBIDDEN)
    elif change == "status":
        outcome = replace(outcome, status=502 if state["delivery"] == "http_response_received" else 503)
    elif change == "delivery":
        outcome = replace(outcome, delivery=DeliveryCertainty.INDETERMINATE if state["delivery"] == "http_response_received" else DeliveryCertainty.HTTP_RESPONSE_RECEIVED, status=503)
    elif change == "provenance":
        outcome = replace(outcome, provenance=RequestProvenance.LOCAL_CACHE)
    error = RuntimeError("Unknown request effects") if change == "generic" else GitHubRequestError(outcome)
    engine.github.get_issue_dispatch_snapshot_strict = MagicMock(side_effect=error)
    with pytest.raises(type(error)):
        try:
            engine._process_single_candidate_unified(
                "owner/repo", Candidate("issue", dict(state["recovered"]), 0, issue_number=7), engine.config, generation_serialized=change == "serialized", retry=change == "retry", continue_execution=change == "continuation", advance_issue_attempt=change == "advance_attempt"
            )
        except Exception as exc:
            engine._record_candidate_refill_exception("owner/repo", 7, exc)
            raise
    assert engine.get_status()["refill_faults"][0]["disposition"] == "intervention_required"
    assert store.all_pending() == []
    assert launches == []


def test_pending_read_failures_exhaust_existing_budget(read_flow):

    engine, store, state, calls, launches = read_flow
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    for attempt in range(1, MAX_THROTTLED_RETRIES + 1):
        retained = store.all_pending()[0]
        assert retained.throttle_attempts == attempt
        scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: retained.not_before + 1)
        scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
        with patch("time.time", return_value=retained.not_before + 1):
            scan(scheduler)
    blocked = store.all_pending()[0]
    assert blocked.reason is PendingReason.READ_RETRIES_EXHAUSTED
    assert blocked.not_before == 0
    before = list(calls)
    state["fail"] = False
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    engine._process_single_candidate("owner/repo", Candidate("issue", dict(state["recovered"]), 0, issue_number=7))
    assert calls.count(7) == before.count(7)
    assert launches == [8]
    assert store.all_pending() == [blocked]


def test_read_retention_failure_is_repository_intervention(read_flow, monkeypatch):

    engine, store, state, calls, launches = read_flow
    monkeypatch.setattr(store, "defer", MagicMock(side_effect=PendingWorkPersistenceError("Unwritable pending store")))
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    faults = engine.get_status()["refill_faults"]
    assert len(faults) == 1
    assert faults[0]["target"] is None
    assert faults[0]["disposition"] == "intervention_required"
    assert store.all_pending() == []
    assert launches == []
    store.defer.assert_called_once()
    engine.github.add_labels.assert_not_called()
    engine.github.remove_labels.assert_not_called()
    engine.implementation_slots.start_execution.assert_not_called()


def test_existing_intervention_is_not_cleared(read_flow):
    engine, store, state, calls, launches = read_flow
    engine._record_candidate_refill_exception("owner/repo", 7, RuntimeError("Previous unknown effect"))
    fault = engine.get_status()["refill_faults"]
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    assert engine.get_status()["refill_faults"] == fault
    assert calls.count(7) == 1  # Enumeration only; dispatch remains paused.
    assert store.all_pending() == []
    assert launches == [8]


def test_unknown_post_effect_fault_remains_paused(read_flow, monkeypatch):
    engine, store, state, calls, launches = read_flow
    state["fail"] = False
    effects = []
    real_reserved = engine._process_single_candidate_reserved

    def post_effect(repo, candidate, *args, **kwargs):
        if candidate.issue_number == 7:
            effects.append(7)
            raise RuntimeError("Effect ran; receipt unavailable")
        return real_reserved(repo, candidate, *args, **kwargs)

    monkeypatch.setattr(engine, "_process_single_candidate_reserved", post_effect)
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    assert effects == [7]
    assert launches == [8]
    assert store.all_pending() == []
    fault = engine.get_status()["refill_faults"]
    assert len(fault) == 1 and fault[0]["target"] == 7
    assert fault[0]["disposition"] == "intervention_required"
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    assert effects == [7]


def test_scoped_read_store_preserves_delivery_and_existing_blocks(tmp_path):

    store = PendingWorkStore(tmp_path / "pending.db")
    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE)
    context = GitHubRequestContext("op", "attempt", "controller-issue-read", "https://api.github.com", "GET", "read", "/repos/owner/repo/issues/{id}", "owner/repo", "7")
    outcome = GitHubRequestOutcome(context, None, GitHubApiOutcome.TRANSPORT_FAILURE, RequestProvenance.NETWORK, DeliveryCertainty.INDETERMINATE, GitHubResponseMetadata(), 1)
    error = GitHubRequestError(outcome)
    # Without caller-local pre-effect evidence, an identical GET remains blocked.
    original = store.defer(identity, error, ("evaluate",), now=100)
    assert original.reason is PendingReason.INDETERMINATE
    assert original.not_before == 0
    assert store.defer(identity, error, ("evaluate",), read_reevaluation=True, now=200) == original
    assert error.outcome is outcome
    other = WorkIdentity("owner/repo", "issue:8", ISSUE_PROCESSING_STAGE)
    with pytest.raises(ValueError, match="exact pre-effect Issue GET evidence"):
        store.defer(other, error, ("evaluate",), read_reevaluation=True)
    assert store.all_pending() == [original]


@pytest.mark.parametrize("offset,expected_reason,attempts", [(2, PendingReason.READ_UNAVAILABLE, 2), (3, PendingReason.INDETERMINATE, 1)])
def test_resumed_snapshot_keeps_call_site_disposition(read_flow, offset, expected_reason, attempts):
    """The same GET at a later call site cannot inherit initial-read retry authority."""
    engine, store, state, calls, launches = read_flow
    asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    retained = store.all_pending()[0]
    state["fail"] = False
    # Handler refresh, common initial snapshot, then later validation snapshot.
    state["late_fail_at"] = calls.count(7) + offset
    scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: retained.not_before + 1)
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    with patch("time.time", return_value=retained.not_before + 1):
        scan(scheduler)
    blocked = store.all_pending()[0]
    if offset == 3 and state["delivery"] == "http_response_received":
        expected_reason = PendingReason.EVALUATION_FAILED
    assert blocked.reason is expected_reason
    assert blocked.throttle_attempts == attempts
    assert (blocked.not_before == 0) == (expected_reason in {PendingReason.INDETERMINATE, PendingReason.EVALUATION_FAILED})
    assert launches == [8]
    before = list(calls)
    if expected_reason is PendingReason.READ_UNAVAILABLE:
        asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
    else:
        # A later read retains the scheduler's prior indeterminate disposition;
        # it does not acquire a new blanket automatic-intake barrier.
        assert engine._future_issue_admission_deferral("owner/repo", 7) is None
        scan(scheduler)
    assert calls.count(7) == before.count(7)
    assert store.all_pending() == [blocked]


@pytest.mark.parametrize("threaded", [False, True])
@pytest.mark.parametrize("revision_bound", [False, True])
def test_owned_second_snapshot_retains_one_identity_and_budget(read_flow, revision_bound, threaded):
    """REQ-002: an existing handler owns the second-read retry, including its budget."""
    engine, store, state, calls, launches = read_flow
    state["fail"] = False
    original = _owned_throttle(store, state["recovered"], revision_bound, ("evaluate", "confirmed"))
    identity = original.identity
    assert store.complete_effect(identity, "confirmed")
    original = store.get(identity)
    state["late_fail_at"] = 2
    clock = [original.not_before + 2]
    scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: clock[0])
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))

    def settle():
        if threaded:
            scan(scheduler)
        elif store.due(clock[0]):
            store.mark_running(identity)
            scheduler._apply_outcome(identity, _IssueProcessingStageHandler(engine, "owner/repo").dispatch(store.get(identity)))

    with patch("time.time", return_value=clock[0]):
        settle()
    rows = store.all_pending()
    assert calls == [7, 7] and launches == []
    assert len(rows) == 1
    retained = rows[0]
    assert retained.identity == original.identity
    assert retained.throttle_attempts == original.throttle_attempts + 1
    assert retained.reason is PendingReason.READ_UNAVAILABLE
    assert retained.unfinished_effects == ("evaluate",)
    assert retained.not_before >= clock[0] + 1
    assert f"delivery={state["delivery"]}" in retained.last_error
    before = list(calls)
    settle()
    assert calls == before
    assert store.all_pending() == [retained]
    clock[0] = retained.not_before + 2
    with patch("time.time", return_value=clock[0]):
        settle()
    assert launches == [7]
    assert store.all_pending() == []
    completed_calls = list(calls)
    settle()
    assert launches == [7]
    assert calls == completed_calls


def _owned_throttle(store, issue, revision_bound=True, effects=("evaluate",)):
    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue) if revision_bound else "")
    context = GitHubRequestContext("op", "attempt", "controller-issue-read", "https://api.github.com", "GET", "read", "/repos/owner/repo/issues/{id}", "owner/repo", "7")
    error = GitHubRequestError(GitHubRequestOutcome(context, 429, GitHubApiOutcome.THROTTLED, RequestProvenance.NETWORK, DeliveryCertainty.HTTP_RESPONSE_RECEIVED, GitHubResponseMetadata(), 1))
    return store.defer(identity, error, effects)


def _settle_owned_handler(engine, store, scheduler, identity):
    """Exercise the native synchronous handler and scheduler settlement boundary."""
    store.mark_running(identity)
    outcome = _IssueProcessingStageHandler(engine, "owner/repo").dispatch(store.get(identity))
    scheduler._apply_outcome(identity, outcome)


@pytest.mark.parametrize("revision_bound", [False, True])
def test_second_read_sustained_failures_share_bound_and_preserve_block(read_flow, revision_bound):
    engine, store, state, calls, launches = read_flow
    state["fail"] = False
    original = _owned_throttle(store, state["recovered"], revision_bound)
    clock = [original.not_before + 2]
    scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: clock[0])
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    for expected_attempt in range(2, MAX_THROTTLED_RETRIES + 2):
        state["late_fail_at"] = len(calls) + 2
        with patch("time.time", return_value=clock[0]):
            _settle_owned_handler(engine, store, scheduler, original.identity)
        rows = store.all_pending()
        assert len(rows) == 1
        retained = rows[0]
        assert retained.identity == original.identity
        assert PendingWorkStore(store.db_path).get(original.identity) == retained
        assert retained.throttle_attempts == expected_attempt
        assert retained.unfinished_effects == original.unfinished_effects
        assert len(calls) == 2 * (expected_attempt - 1)
        assert launches == []
        assert f"delivery={state["delivery"]}" in retained.last_error
        clock[0] = retained.not_before + 2
    assert retained.reason is PendingReason.READ_RETRIES_EXHAUSTED
    assert retained.not_before == 0
    assert not retained.automatically_retryable
    assert store.due(float("inf")) == []
    assert engine._future_issue_admission_deferral("owner/repo", 7) == retained
    view = scheduler.snapshot()[0]
    assert view["reason"] == "read_unavailable_retries_exhausted"
    assert view["blocked"] == "operational block: read_unavailable_retries_exhausted"
    events = get_trace_collector().get_snapshot(item_type="issue", item_number=7).events
    refreshes = [event for event in events if event.stage_id == "issue.strict-refresh"]
    assert refreshes[-1].facts == {"reason": "read_unavailable_retries_exhausted", "delivery": state["delivery"]}
    # Even an explicitly invoked handler cannot erase a retained operational block.
    before = list(calls)
    state["late_fail_at"] = len(calls) + 2
    _settle_owned_handler(engine, store, scheduler, original.identity)
    assert calls == before
    assert store.all_pending() == [retained]
    assert launches == []


@pytest.mark.parametrize("revision_bound", [False, True])
def test_owned_stale_revision_is_discarded_without_second_read(read_flow, revision_bound):
    engine, store, state, calls, launches = read_flow
    state["fail"] = False
    original = _owned_throttle(store, state["recovered"], revision_bound)
    state["recovered"]["title"] = "Fresh revision, not the retained revision"
    scheduler = PendingWorkScheduler(store, repository="owner/repo")
    with patch("time.time", return_value=original.not_before + 2):
        _settle_owned_handler(engine, store, scheduler, original.identity)
    assert store.all_pending() == []
    if revision_bound:
        assert calls == [7]
        assert launches == []
    else:
        assert launches == [7]
    assert engine.get_status()["refill_faults"] == []


@pytest.mark.parametrize("reason", [PendingReason.AUTHENTICATION, PendingReason.FORBIDDEN, PendingReason.INDETERMINATE, PendingReason.EVALUATION_FAILED, PendingReason.RETRIES_EXHAUSTED])
def test_other_empty_revision_blocks_keep_prior_intake_disposition(read_flow, reason):
    engine, store, state, calls, launches = read_flow
    original = _owned_throttle(store, state["recovered"], False)
    retained = store.block(original.identity, reason, "Existing unrelated operational block")
    assert engine._future_issue_admission_deferral("owner/repo", 7) is None
    assert store.all_pending() == [retained]
    assert calls == [] and launches == []


@pytest.mark.parametrize("revision_bound", [False, True])
@pytest.mark.parametrize("failure", ["same_get", "mutation", "unknown"])
def test_owned_post_effect_failure_does_not_inherit_read_retry(read_flow, monkeypatch, revision_bound, failure):
    engine, store, state, calls, launches = read_flow
    state["fail"] = False
    original = _owned_throttle(store, state["recovered"], revision_bound)
    effects = []
    failures = []

    def post_effect(*_args, **_kwargs):
        effects.append("effect occurred; outcome unavailable")
        if failure == "same_get":
            state["fail"] = True
            engine.github.get_issue_dispatch_snapshot_strict("owner/repo", 7)
        elif failure == "mutation":

            def failed_wire(request):
                assert request.method == "PATCH"
                raise httpx.RemoteProtocolError("No response after mutation", request=request)

            with httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(failed_wire))) as client:
                try:
                    client.patch("https://api.github.com/repos/owner/repo/issues/7", json={"body": "offline effect"})
                except GitHubRequestError as exc:
                    failures.append(exc.outcome)
                    raise
        else:
            raise RuntimeError("Unknown post-effect result")
        raise AssertionError("The post-effect fault did not escape")

    monkeypatch.setattr(engine, "_process_single_candidate_reserved", post_effect)
    scheduler = PendingWorkScheduler(store, repository="owner/repo")
    with patch("time.time", return_value=original.not_before + 2):
        _settle_owned_handler(engine, store, scheduler, original.identity)
    rows = store.all_pending()
    assert len(rows) == 1 and rows[0].identity == original.identity
    assert rows[0].reason is (PendingReason.EVALUATION_FAILED if failure == "unknown" or (failure == "same_get" and state["delivery"] == "http_response_received") else PendingReason.INDETERMINATE)
    assert rows[0].throttle_attempts == original.throttle_attempts
    assert rows[0].unfinished_effects == original.unfinished_effects
    assert rows[0].not_before == 0
    assert effects == ["effect occurred; outcome unavailable"]
    assert launches == []
    assert store.due(float("inf")) == []

    if failure == "mutation":
        [evidence] = failures
        assert evidence.context.method == "PATCH"
        assert evidence.context.kind == "mutation"
        assert evidence.status is None
        assert evidence.classification is GitHubApiOutcome.TRANSPORT_FAILURE
        assert evidence.delivery is DeliveryCertainty.INDETERMINATE


def test_read_binding_never_adopts_another_target(read_flow, monkeypatch):
    engine, store, state, calls, launches = read_flow
    state.update(fail=False, fault_target=8, late_fail_at=1)
    original = _owned_throttle(store, state["recovered"])
    sibling = {**state["recovered"], "number": 8}
    # A nested evaluation is real common dispatch, not a preselected result.
    monkeypatch.setattr(engine, "_process_single_candidate", lambda *_args, **_kwargs: engine._process_single_candidate_unified("owner/repo", Candidate("issue", sibling, 0, issue_number=8), engine.config))
    scheduler = PendingWorkScheduler(store, repository="owner/repo")
    with patch("time.time", return_value=original.not_before + 2):
        _settle_owned_handler(engine, store, scheduler, original.identity)
    rows = store.all_pending()
    assert len(rows) == 2
    assert store.get(original.identity) == original
    sibling_rows = [row for row in rows if row.identity.entity == "issue:8"]
    assert len(sibling_rows) == 1 and sibling_rows[0].identity.revision == ""
    assert sibling_rows[0].throttle_attempts == 1
    assert calls == [7, 8] and launches == []


@pytest.mark.parametrize("revision_bound", [False, True])
@pytest.mark.parametrize("reason", [PendingReason.FORBIDDEN, PendingReason.INDETERMINATE, PendingReason.EVALUATION_FAILED, PendingReason.RETRIES_EXHAUSTED])
def test_owned_second_read_cannot_rearm_prior_operational_block(read_flow, revision_bound, reason):
    engine, store, state, calls, launches = read_flow
    state.update(fail=False, late_fail_at=2)
    original = _owned_throttle(store, state["recovered"], revision_bound)
    blocked = store.block(original.identity, reason, "Previously retained block")
    scheduler = PendingWorkScheduler(store, repository="owner/repo")
    _settle_owned_handler(engine, store, scheduler, original.identity)
    assert calls == [7, 7] and launches == []
    assert store.all_pending() == [blocked]
    assert store.due(float("inf")) == []


@pytest.mark.parametrize("revision_bound", [False, True])
def test_selected_read_budget_retry_uses_existing_pending_policy(read_flow, revision_bound):
    engine, store, state, calls, launches = read_flow
    state.update(fail=False, late_fail_at=2)
    original = _owned_throttle(store, state["recovered"], revision_bound)
    store.block(original.identity, PendingReason.READ_RETRIES_EXHAUSTED, "Read budget exhausted")
    granted = store.manual_retry(original.identity)
    assert granted.throttle_attempts == 0
    scheduler = PendingWorkScheduler(store, repository="owner/repo")
    with patch("time.time", return_value=granted.not_before + 2):
        _settle_owned_handler(engine, store, scheduler, original.identity)
    retained = store.all_pending()
    assert len(retained) == 1 and retained[0].identity == original.identity
    assert calls == [7, 7] and launches == []
    assert retained[0].reason is PendingReason.READ_UNAVAILABLE
    assert retained[0].throttle_attempts == 1
    assert retained[0].unfinished_effects == original.unfinished_effects
    with patch("time.time", return_value=retained[0].not_before + 2):
        _settle_owned_handler(engine, store, scheduler, original.identity)
    assert launches == [7]
    assert store.all_pending() == []
