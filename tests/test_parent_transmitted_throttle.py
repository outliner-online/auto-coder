"""Transmitted parent throttles must resume through ordinary Issue admission."""

import asyncio
import time
from dataclasses import replace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from auto_coder.automation_config import Candidate, ExplicitTargetOutcome
from auto_coder.automation_engine import ISSUE_PROCESSING_STAGE, _issue_content_revision, _IssueProcessingStageHandler, _reconciliation_request_error
from auto_coder.github_pending_work import PendingReason, PendingWorkScheduler, WorkIdentity
from auto_coder.github_request_governor import GitHubRequestGovernor
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.parent_issue_reconciliation import ParentOperationalError
from auto_coder.util.gh_cache import OpenGitHubEntities, OpenGitHubIssue
from auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, GitHubRequestError, RequestProvenance, configure_github_request_boundary
from tests.test_pending_work_resumption import _admitted_issue_engine, _github_error


@pytest.mark.parametrize(
    "classification,method,delivery,provenance,eligible",
    [
        (GitHubApiOutcome.PRIMARY_THROTTLED, "GET", DeliveryCertainty.HTTP_RESPONSE_RECEIVED, RequestProvenance.NETWORK, True),
        (GitHubApiOutcome.SECONDARY_THROTTLED, "GET", DeliveryCertainty.HTTP_RESPONSE_RECEIVED, RequestProvenance.NETWORK, True),
        (GitHubApiOutcome.THROTTLED, "GET", DeliveryCertainty.HTTP_RESPONSE_RECEIVED, RequestProvenance.NETWORK, True),
        (GitHubApiOutcome.PRIMARY_THROTTLED, "POST", DeliveryCertainty.HTTP_RESPONSE_RECEIVED, RequestProvenance.NETWORK, False),
        (GitHubApiOutcome.PRIMARY_THROTTLED, "GET", DeliveryCertainty.INDETERMINATE, RequestProvenance.NETWORK, False),
        (GitHubApiOutcome.PRIMARY_THROTTLED, "GET", DeliveryCertainty.DEFINITELY_NOT_SENT, RequestProvenance.NETWORK, False),
        (GitHubApiOutcome.PRIMARY_THROTTLED, "GET", DeliveryCertainty.HTTP_RESPONSE_RECEIVED, RequestProvenance.LOCAL_CACHE, False),
        (GitHubApiOutcome.FORBIDDEN, "GET", DeliveryCertainty.HTTP_RESPONSE_RECEIVED, RequestProvenance.NETWORK, False),
        (GitHubApiOutcome.AUTHENTICATION_FAILURE, "GET", DeliveryCertainty.HTTP_RESPONSE_RECEIVED, RequestProvenance.NETWORK, False),
        (GitHubApiOutcome.REMOTE_ERROR, "GET", DeliveryCertainty.HTTP_RESPONSE_RECEIVED, RequestProvenance.NETWORK, False),
    ],
)
def test_reconciliation_throttle_retry_requires_received_network_read(classification, method, delivery, provenance, eligible):
    base = _github_error(classification, delivery=delivery).outcome
    error = GitHubRequestError(replace(base, context=replace(base.context, method=method, kind="read" if method == "GET" else "mutation"), provenance=provenance))
    wrapped = ParentOperationalError("Parent read failed")
    wrapped.__cause__ = error
    assert _reconciliation_request_error(error) is (error if eligible else None)
    assert _reconciliation_request_error(wrapped) is (error if eligible else None)


@pytest.mark.parametrize("throttled,repeat,secondary", [(True, False, False), (True, True, False), (True, False, True), (False, False, False)], ids=["primary-throttled-403", "repeated-wire-throttle", "secondary-throttled-403", "ordinary-forbidden-403"])
def test_transmitted_parent_403_at_capacity_dispatch(tmp_path, monkeypatch, throttled, repeat, secondary):
    issue = {"id": 60910, "number": 6091, "title": "Current issue", "body": "## Requirements\nREQ-001: Preserve behavior.", "labels": [{"name": "implementation-ready"}], "state": "open", "user": {"id": 1}}
    from datetime import datetime, timezone

    from auto_coder.managed_issue_intake import ManagedIssueIntake

    native = "https://api.github.com/repos/owner/repo"
    issue.update(url=f"{native}/issues/6091", repository_url=native, created_at="2025-01-02T00:00:00Z", updated_at="2025-01-02T00:00:00Z", user={"id": 1, "login": "owner", "type": "User"})
    ManagedIssueIntake().activate("owner/repo", since=datetime(2025, 1, 1, tzinfo=timezone.utc))
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    engine.github.get_blocked_by_strict = MagicMock(return_value=[])
    engine.github.get_issue_details = MagicMock(side_effect=lambda raw: dict(raw))
    engine._reconcile_validation_snapshot.side_effect = lambda _repo, _number, snapshot: dict(snapshot)
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    governor = GitHubRequestGovernor(store_path=tmp_path / "governor.db", wall_time=lambda: clock[0], monotonic=lambda: clock[0], wait_budget=0)
    sends = []
    responses = [
        (404, {"X-RateLimit-Remaining": "1"}, {"message": "Not Found"}),
        (403, {"X-RateLimit-Remaining": "0" if throttled else "4951", "X-RateLimit-Reset": str(int(clock[0]) + 120)}, {"message": "API rate limit exceeded" if throttled else "Resource not accessible by integration"}),
        (404, {"X-RateLimit-Remaining": "4951"}, {"message": "Not Found"}),
    ]
    if secondary:
        responses[1] = (403, {"Retry-After": "20", "X-RateLimit-Remaining": "4951", "X-RateLimit-Reset": str(int(clock[0]) + 3600)}, {"message": "secondary rate limit"})

    def respond(_transport, request):
        sends.append((request.method, request.url.path))
        status, headers, body = responses.pop(0) if responses else (404, {"X-RateLimit-Remaining": "4951"}, {"message": "Not Found"})
        return httpx.Response(status, headers={**headers, "Cache-Control": "no-store"}, json=body, request=request)

    monkeypatch.chdir(tmp_path)
    configure_github_request_boundary(governor.admit_blocking, governor.observe)
    identity = WorkIdentity("owner/repo", "issue:6091", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    candidate = Candidate("issue", dict(issue), 0)
    try:
        with patch.object(httpx.HTTPTransport, "handle_request", respond), patch.object(engine, "_process_single_candidate_reserved") as implementation:
            # The last successful relationship evidence says no parent; a
            # subsequent transmitted 403 cannot inherit that absence.
            assert engine.github.get_parent_issue_details_strict("owner/repo", 6091) is None
            if not throttled:
                denied = engine._process_single_candidate_unified("owner/repo", candidate, engine.config, origin="capacity-refill-intake")
                assert denied.target_outcome is ExplicitTargetOutcome.DEFERRED
                assert "403" in denied.error
                assert store.get(identity) is None
                implementation.assert_not_called()
                return

            engine.implementation_slots = ImplementationSlotRepository("owner/repo", 1, tmp_path / "slots.json")
            engine.github.get_open_entities_strict = MagicMock(return_value=OpenGitHubEntities(issues=[OpenGitHubIssue(6091)]))
            # Enumeration's number-only metadata is already known. Keep the
            # later strict parent reader and complete refill dispatch real.
            engine.github.get_parent_issue_number_strict = MagicMock(return_value=None)
            dispatched = []
            process = engine._process_single_candidate

            def capture(*args, **kwargs):
                result = process(*args, **kwargs)
                dispatched.append(result)
                return result

            monkeypatch.setattr(engine, "_process_single_candidate", capture)
            assert asyncio.run(engine._refill_normal_implementation_slots("owner/repo")) is False
            assert len(dispatched) == 1
            result = dispatched[0]
            assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
            assert result.refill_retry_required is True
            obligation = store.get(identity)
            assert obligation is not None
            assert obligation.reason is PendingReason.THROTTLED
            assert obligation.throttle_attempts == 1
            assert obligation.not_before == (clock[0] + 60 if secondary else int(clock[0]) + 120)
            assert "http_response_received" in result.target_reason
            assert ("secondary_throttled" if secondary else "primary_throttled") in result.error
            assert engine._refill_admission_paused("owner/repo", 6091, "issue") is False

            # Healthy quota elsewhere and duplicate refill wakes cannot shorten
            # this target's retained deadline or authorize implementation.
            again = engine._process_single_candidate_unified("owner/repo", candidate, engine.config, origin="capacity-refill-intake")
            assert again.target_outcome is ExplicitTargetOutcome.DEFERRED
            assert len(sends) == 2
            assert store.get(identity) == obligation
            assert asyncio.run(engine._refill_normal_implementation_slots("owner/repo")) is True
            assert len(dispatched) == 1
            assert len(sends) == 2

            clock[0] = obligation.not_before + 1
            engine.github.get_issue_dispatch_snapshot_strict.return_value = {**issue, "labels": [{"name": "review-ready"}]}
            scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: clock[0])
            engine.pending_work_scheduler = scheduler
            due = store.due(clock[0])
            assert due == [obligation]
            if repeat:
                responses.insert(0, (403, {"X-RateLimit-Remaining": "0"}, {"message": "API rate limit exceeded"}))
                outcome = _IssueProcessingStageHandler(engine, "owner/repo").dispatch(due[0])
                scheduler._apply_outcome(identity, outcome)
                retained = store.get(identity)
                assert retained is not None
                assert retained.reason is PendingReason.THROTTLED
                assert retained.throttle_attempts == 2
                assert retained.not_before == clock[0] + 60
                assert retained.unfinished_effects == obligation.unfinished_effects
                clock[0] = retained.not_before + 1
                due = store.due(clock[0])
                assert due == [retained]
                # The shared governor's second-throttle backoff is longer
                # than the pending floor. Its unsent refusal must retain the
                # remaining deadline without spending a third wire attempt.
                outcome = _IssueProcessingStageHandler(engine, "owner/repo").dispatch(due[0])
                scheduler._apply_outcome(identity, outcome)
                retained = store.get(identity)
                assert retained.reason is PendingReason.ADMISSION_DEFERRED
                assert retained.throttle_attempts == 2
                assert len(sends) == 3
                assert retained.not_before > clock[0]
                clock[0] = retained.not_before + 1
                due = store.due(clock[0])
                assert due == [retained]
            outcome = _IssueProcessingStageHandler(engine, "owner/repo").dispatch(due[0])
            assert outcome.completed_effects == obligation.unfinished_effects
            scheduler._apply_outcome(identity, outcome)
            assert len(sends) == 4 + int(repeat)
            assert store.get(identity) is None
            assert all(method == "GET" for method, _path in sends)
            assert sends == [("GET", "/repos/owner/repo/issues/6091/parent")] * (4 + int(repeat))
            implementation.assert_not_called()
    finally:
        configure_github_request_boundary()
        governor.close()
