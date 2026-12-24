"""Completed ordinary reviews survive unavailable acceptance observations.

The production processor, validator parser, attempt/session stores, publication
adapter, and dashboard projection run unchanged. Only the model and external
GitHub/provider boundaries are controlled by the shared joined-flow fixture.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Callable
from unittest.mock import patch

import pytest

from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.automation_config import PRProcessingOutcome
from auto_coder.execution_trace import Outcome, TraceCollector, get_trace_collector
from auto_coder.github_request_governor import GitHubRequestDeferred
from auto_coder.util.github_request_outcome import GitHubRequestContext
from tests.test_accepted_finding_bridge import REPO, Env, env, save_empty_session  # noqa: F401
from tests.test_dashboard_observability import _mounted_detail
from tests.test_effective_decision_pr_flow import Flow, flow_env, make_flow, ordinary_response  # noqa: F401


@dataclass
class HeadEndpoint:
    """A GitHub endpoint that can become unavailable while the model runs."""

    error: Exception | None = None
    side_effect: Callable[..., str] = lambda *_args, **_kwargs: ""

    def __call__(self, *args: object, **kwargs: object) -> str:
        if self.error is not None:
            raise self.error
        return self.side_effect(*args, **kwargs)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(TraceCollector, "_instance", None)
    return now


def _flow(flow_env: Env, monkeypatch: pytest.MonkeyPatch, pr: int, verdict: str = "PASS") -> tuple[Flow, HeadEndpoint]:
    flow = make_flow(flow_env, monkeypatch, pr, "cloud", saved_status=None)
    save_empty_session(flow_env, pr, flow.head)
    payload = json.loads(ordinary_response("none", status="ADDRESSED", result=verdict))
    payload["thread_dispositions"] = []
    if verdict == "NEEDS_FIX":
        payload["requirement_coverage"][0]["status"] = "VIOLATED"
        payload["findings"] = [
            {
                "requirement_id": "#2401/REQ-001",
                "finding_identity": "lost-production-state",
                "correction_identity": "preserve-both-state-values",
                "evidence_classification": "DEMONSTRATED",
                "violated_requirement": "Preserve state",
                "reachability": "src/state.py:delete_two",
                "required_behavior": "Preserve both values",
                "actual_behavior": "The second value is lost",
                "evidence": "The production entry point drops the second value",
                "counterexample": "Delete loses the second value while tests pass",
                "anchor_path": "src/state.py",
            }
        ]
    flow.model_responses = [json.dumps(payload)]
    endpoint = HeadEndpoint()
    flow.client.get_pull_request_head_sha_strict = endpoint
    return flow, endpoint


def _outage(flow: Flow, retry_at: float) -> GitHubRequestDeferred:
    context = GitHubRequestContext("head-check", "request-1", "pr-validation", "https://api.github.com", "GET", "read", "/repos/{owner}/{repo}/pulls/{number}", repository=REPO, item=str(flow.pr), strict_read=True)
    return GitHubRequestDeferred(context, "rate_limit_cooldown", retry_at)


def _attempts(flow: Flow) -> list[dict[str, object]]:
    return AdversarialValidationAttemptRepository(REPO)._read()["attempts"]


def _assert_no_effects(flow: Flow) -> None:
    assert flow.reviews == []
    assert flow.handoffs == 0
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()


def _first_deferred(flow: Flow, endpoint: HeadEndpoint, retry_at: float, *, force: bool = False) -> tuple[str, int]:
    error = _outage(flow, retry_at)
    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", flow.pr, "deferred-validation-regression"):
        actions = flow.run(force=force, on_review=lambda: setattr(endpoint, "error", error))
    assert flow.model_calls == 1, actions
    _assert_no_effects(flow)
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED, actions
    assert actions.retry_not_before == retry_at
    attempts = _attempts(flow)
    assert len(attempts) == 1
    return str(attempts[0]["id"]), int(attempts[0]["sequence"])


@pytest.mark.parametrize("verdict", ["PASS", "NEEDS_FIX"])
def test_rate_limited_head_check_resumes_after_restart_without_another_model(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float], verdict: str) -> None:
    flow, endpoint = _flow(flow_env, monkeypatch, 9401, verdict)
    deadline = clock[0] + 120
    attempt_id, sequence = _first_deferred(flow, endpoint, deadline)

    # A controller restart reconstructs all owners from their retained files.
    flow.env = flow.env.reconstructed()
    flow.model_responses = []  # Any accidental second model call fails immediately.
    endpoint.error = None
    waiting = flow.run()
    assert flow.model_calls == 1, waiting
    assert waiting.retry_not_before == deadline
    _assert_no_effects(flow)

    clock[0] = deadline + 1
    with get_trace_collector().start_execution(REPO, "pr", flow.pr, "restarted-validation-regression"):
        resumed = flow.run()

    assert flow.model_calls == 1, resumed
    assert [(attempt["id"], attempt["sequence"]) for attempt in _attempts(flow)] == [(attempt_id, sequence)]
    assert [review["event"] for review in flow.reviews] == ["APPROVE" if verdict == "PASS" else "REQUEST_CHANGES"], resumed
    assert flow.handoffs == (0 if verdict == "PASS" else 1), resumed
    assert flow.merge.call_count == (1 if verdict == "PASS" else 0), resumed
    events = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr).events
    restored = [event for event in events if (event.facts or {}).get("effect") == "validation-result-resumed"]
    assert len(restored) == 1
    assert restored[0].facts["attempt_id"] == attempt_id
    assert restored[0].facts["attempt_sequence"] == sequence


def test_deferred_ordinary_result_cannot_capture_later_remediation_as_prevalidation(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> None:
    from auto_coder import pr_processor

    flow, endpoint = _flow(flow_env, monkeypatch, 9420, "NEEDS_FIX")
    flow.provider_name = "codex-cloud"
    deadline = clock[0] + 120
    attempt_id, sequence = _first_deferred(flow, endpoint, deadline)
    path = pr_processor._cloud_review_repair_state_path(REPO)
    snapshots = pr_processor._load_review_validation_snapshots(path)
    assert len(snapshots) == 1 and list(snapshots.values()) == [{}]
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    flow.activity = {"synthetic-existing-finding": "repair-completed-after-producing-review"}
    endpoint.error = None
    clock[0] = deadline + 1
    actions = flow.run()
    assert flow.model_calls == 1 and flow.handoffs == 1, list(actions)
    assert [(attempt["id"], attempt["sequence"]) for attempt in _attempts(flow)] == [(attempt_id, sequence)]
    # A first unresolved-root delivery remains authorized, but the resumed
    # result must not manufacture a historical capture for later renewal.
    assert pr_processor._load_review_validation_snapshots(path) == snapshots
    assert len(flow.reviews) == 1 and flow.reviews[0]["event"] == "REQUEST_CHANGES"
    flow.merge.assert_not_called()


def test_prevalidation_completed_repair_survives_deferred_resolved_correction(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> None:
    from auto_coder import pr_processor
    from auto_coder.deferred_pr_validation import DeferredPRValidationStore
    from tests.test_resolved_ordinary_repair_delivery import prepare_completed_generation

    flow, fid, old_generation, new_generation = prepare_completed_generation(flow_env, monkeypatch)
    original_token = flow.activity[fid]
    endpoint = HeadEndpoint()
    flow.client.get_pull_request_head_sha_strict = endpoint
    deadline = clock[0] + 120
    path = pr_processor._cloud_review_repair_state_path(REPO)

    def defer_after_capture():
        # This callback runs inside the real ordinary backend invocation, before
        # the authoritative acceptance head check can defer its returned result.
        snapshots = pr_processor._load_review_validation_snapshots(path)
        assert sum(snapshot.get(fid) == original_token for snapshot in snapshots.values()) == 1
        # C is an unrelated current observation, not completion of the original
        # request. Keep the provider's accepted-request proof for B available.
        late_token = hashlib.sha256(f"{flow.task_id}\ncompleted_assistant_turn:synthetic-later-completed-turn".encode()).hexdigest()
        flow.activity = {fid: late_token}
        assert flow.activity[fid] != original_token
        assert flow.provider.has_followup_remediation_generation(flow.task_id, fid, original_token)
        assert not flow.provider.has_followup_remediation_generation(flow.task_id, fid, late_token)
        endpoint.error = _outage(flow, deadline)

    actions = flow.run(public_origin=True, on_review=defer_after_capture)
    assert flow.model_calls == 2 and flow.provider.requests == [(old_generation,)], list(actions)
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED, list(actions)
    deferred = DeferredPRValidationStore(REPO).load(flow.pr)
    assert deferred is not None and deferred.head_sha == flow.head
    assert deferred.retry_not_before == deadline
    report = pr_processor.format_adversarial_validation_comment(deferred.restore_result(), flow.head)
    snapshots = pr_processor._load_review_validation_snapshots(path)
    snapshot_id = pr_processor._adversarial_validation_snapshot_identity(report)
    assert snapshots[snapshot_id] == {fid: original_token}
    late_generation = pr_processor._adversarial_feedback_generation_identity(fid, flow.activity[fid], "")
    assert late_generation != new_generation

    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    endpoint.error = None
    clock[0] = deadline + 1
    with get_trace_collector().start_execution(REPO, "pr", flow.pr, "deferred-resolved-correction"):
        assert flow.provider.has_followup_remediation_generation(flow.task_id, fid, original_token)
        assert not flow.provider.has_followup_remediation_generation(flow.task_id, fid, flow.activity[fid])
        resumed = flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.provider.requests == [(old_generation,), (new_generation,)], list(resumed)
    assert flow.retained().handoff == pr_processor.HANDOFF_DISPATCHED
    assert (flow.retained().attempt_id, flow.retained().attempt_sequence) == (deferred.attempt_id, deferred.attempt_sequence)
    assert pr_processor._load_review_validation_snapshots(path) == snapshots
    receipts = pr_processor._load_delivered_review_feedback(path)
    assert new_generation in receipts and late_generation not in receipts
    assert DeferredPRValidationStore(REPO).load(flow.pr) is None
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr)
    assert any(event.stage_id == "pr.repair-delegation" and (event.facts or {}).get("handoff") == pr_processor.HANDOFF_DISPATCHED for event in trace.events)
    flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.provider.requests == [(old_generation,), (new_generation,)]
    assert flow.thread_resolved
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


def test_snapshot_persistence_failure_stops_fresh_review_before_backend(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from auto_coder import pr_processor

    flow, _endpoint = _flow(flow_env, monkeypatch, 9421, "NEEDS_FIX")
    flow.provider_name = "codex-cloud"
    with patch.object(pr_processor, "_record_review_validation_snapshot", side_effect=OSError("Synthetic snapshot storage unavailable")):
        with get_trace_collector().start_execution(REPO, "pr", flow.pr, "snapshot-storage-refusal"):
            actions = flow.run()
    assert flow.model_calls == 0, list(actions)
    _assert_no_effects(flow)
    assert flow.status.outcome is PRProcessingOutcome.FAILED
    assert "pre-validation remediation snapshot could not be persisted" in flow.status.error
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr)
    assert any(event.stage_id == "pr.adversarial-validation" and event.outcome == Outcome.FAILED.value and (event.facts or {}).get("phase") == "remediation-snapshot" for event in trace.events)
    assert len(_attempts(flow)) == 1 and _attempts(flow)[0]["status"] == "ERROR"
    recovered = flow.run()
    assert flow.model_calls == 1 and len(flow.reviews) == 1 and flow.handoffs == 1, list(recovered)


@pytest.mark.parametrize("change", ["head", "newer_attempt"])
def test_deferred_remediation_snapshot_cannot_leak_to_replacement_attempt(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float], change: str) -> None:
    from auto_coder import pr_processor
    from auto_coder.deferred_pr_validation import DeferredPRValidationStore
    from tests.test_resolved_ordinary_repair_delivery import prepare_completed_generation

    flow, fid, old_generation, new_generation = prepare_completed_generation(flow_env, monkeypatch)
    endpoint = HeadEndpoint()
    flow.client.get_pull_request_head_sha_strict = endpoint
    deadline = clock[0] + 120
    flow.run(public_origin=True, on_review=lambda: setattr(endpoint, "error", _outage(flow, deadline)))
    deferred = DeferredPRValidationStore(REPO).load(flow.pr)
    assert deferred is not None and flow.model_calls == 2
    path = pr_processor._cloud_review_repair_state_path(REPO)
    original_report = pr_processor.format_adversarial_validation_comment(deferred.restore_result(), deferred.head_sha)
    original_id = pr_processor._adversarial_validation_snapshot_identity(original_report)
    original_snapshot = pr_processor._load_review_validation_snapshots(path)[original_id]
    assert original_snapshot == {fid: flow.activity[fid]}

    endpoint.error = None
    clock[0] = deadline + 1
    flow.env = flow.env.reconstructed()
    if change == "head":
        flow.head = flow.router.head_sha = "b" * 40
    else:
        newer = AdversarialValidationAttemptRepository(REPO).start(flow.pr, flow.head)
    flow.activity = {}  # The replacement invocation observes no completed repair.
    actions = flow.run(public_origin=True)
    if change == "newer_attempt":
        # The existing discussion-admission gate waits for the newer owner;
        # it must neither reuse the superseded result nor copy its capture.
        assert flow.model_calls == 2 and flow.provider.requests == [(old_generation,)], list(actions)
        assert flow.status.outcome is PRProcessingOutcome.DEFERRED
        newer_marker = f"<!-- auto-coder-adversarial-validation-attempt:v1:{newer.sequence}:{newer.attempt_id} -->"
        snapshots = pr_processor._load_review_validation_snapshots(path)
        assert pr_processor._adversarial_validation_snapshot_identity(newer_marker) not in snapshots
        assert snapshots[original_id] == original_snapshot
        assert new_generation not in pr_processor._load_delivered_review_feedback(path)
        flow.merge.assert_not_called()
        return
    assert flow.model_calls == 3 and flow.provider.requests == [(old_generation,)], list(actions)
    assert flow.retained().attempt_id != deferred.attempt_id and flow.retained().head_sha == flow.head
    replacement_report = pr_processor.format_adversarial_validation_comment(flow.retained().ordinary_correction.restore(), flow.head)
    replacement_id = pr_processor._adversarial_validation_snapshot_identity(replacement_report)
    snapshots = pr_processor._load_review_validation_snapshots(path)
    assert replacement_id != original_id
    assert snapshots[original_id] == original_snapshot and snapshots[replacement_id] == {}
    assert new_generation not in pr_processor._load_delivered_review_feedback(path)
    assert flow.retained().handoff != pr_processor.HANDOFF_DISPATCHED
    flow.merge.assert_not_called()


def test_deferred_result_reason_and_deadline_reach_the_mounted_decision_log(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> None:
    flow, endpoint = _flow(flow_env, monkeypatch, 9402)
    deadline = clock[0] + 120
    attempt_id, sequence = _first_deferred(flow, endpoint, deadline)
    events = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr).events
    deferred = [event for event in events if (event.facts or {}).get("effect") == "validation-result-retained"]
    assert len(deferred) == 1
    event = deferred[0]
    assert event.stage_id == "pr.adversarial-validation"
    assert event.outcome == Outcome.DEFERRED.value
    assert event.facts["phase"] == "gap-state-acceptance"
    assert event.facts["reason"] == "rate_limit_cooldown"
    assert event.facts["retry_not_before"] == deadline
    assert event.facts["attempt_id"] == attempt_id
    assert event.facts["attempt_sequence"] == sequence
    with patch("auto_coder.dashboard.ui") as ui:
        _mounted_detail(ui, "pr", flow.pr)
    rows = [row for call in ui.table.call_args_list for row in call.kwargs.get("rows", []) if "facts" in row]
    rendered = [row for row in rows if "validation-result-retained" in row["facts"]]
    assert rendered
    for row in rendered:
        assert row["outcome"] == "deferred"
        assert "rate_limit_cooldown" in row["facts"]
        assert "retry_not_before" in row["facts"]
        assert attempt_id in row["facts"]


@pytest.mark.parametrize("change", ["head", "base", "requirements", "policy", "newer_attempt"])
def test_changed_review_inputs_never_reuse_a_retained_result(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float], change: str) -> None:
    from auto_coder.llm_backend_config import BackendConfig, LLMBackendConfiguration

    policy = LLMBackendConfiguration(backends={"reviewer": BackendConfig(name="reviewer", backend_type="codex", model="review-v1")}, backend_pr_adversarial_validation_order=["reviewer"])
    if change == "policy":
        monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_kwargs: policy)
    flow, endpoint = _flow(flow_env, monkeypatch, 9403)
    deadline = clock[0] + 120
    first_id, _ = _first_deferred(flow, endpoint, deadline)
    flow.env = flow.env.reconstructed()
    endpoint.error = None
    clock[0] = deadline + 1
    if change == "head":
        flow.head = "b" * 40
        flow.router.head_sha = flow.head
    elif change == "base":
        flow.env.base = flow.current_base = "c" * 40
    elif change == "requirements":
        flow.specifications.adopt(REPO, flow.pr, 2401, "## Requirements\nREQ-001: Preserve state and reject a missing key.\n")
    elif change == "policy":
        policy.backends["reviewer"].model = "review-v2"
    else:
        AdversarialValidationAttemptRepository(REPO).start(flow.pr, flow.head)

    observed_at_model: list[bool] = []
    actions = flow.run(on_review=lambda: observed_at_model.append(not flow.reviews and flow.handoffs == 0 and flow.merge.call_count == 0))

    assert flow.model_calls == 2, actions
    assert observed_at_model == [True], "A stale result emitted an effect before replacement validation."
    assert _attempts(flow)[-1]["id"] != first_id
    assert len(flow.reviews) == 1, actions


def test_unavailable_head_during_resume_preserves_result_until_a_fresh_confirmation(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> None:
    flow, endpoint = _flow(flow_env, monkeypatch, 9404)
    deadline = clock[0] + 120
    attempt_id, sequence = _first_deferred(flow, endpoint, deadline)
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    clock[0] = deadline + 1
    endpoint.error = _outage(flow, clock[0] + 90)
    still_waiting = flow.run()
    assert flow.model_calls == 1, still_waiting
    _assert_no_effects(flow)
    assert still_waiting.retry_not_before == endpoint.error.retry_at
    assert [(attempt["id"], attempt["sequence"]) for attempt in _attempts(flow)] == [(attempt_id, sequence)]

    clock[0] = endpoint.error.retry_at + 1
    endpoint.error = None
    resumed = flow.run()
    assert flow.model_calls == 1, resumed
    assert [review["event"] for review in flow.reviews] == ["APPROVE"]
    flow.merge.assert_called_once()


def test_changed_substantive_discussion_is_supplied_to_a_new_review(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> None:
    from auto_coder.review_feedback_marker import REVIEW_ADDRESSED_MARKER
    from auto_coder.util.gh_cache import ReviewThreadComment

    flow, endpoint = _flow(flow_env, monkeypatch, 9405)
    flow.production_thread_collection = True
    flow.root_body = "The production deletion path loses a value."
    flow.thread_replies = [ReviewThreadComment(database_id=flow.root_id + 1, author_id=702, author_login="implementation-agent[bot]", body=f"The correction preserves both values.\n{REVIEW_ADDRESSED_MARKER}", in_reply_to_id=flow.root_id)]
    flow.model_responses = [ordinary_response(flow.thread_id, status="ADDRESSED", evidence="tests/test_state.py covers both values")]
    deadline = clock[0] + 120
    first_id, _ = _first_deferred(flow, endpoint, deadline)
    flow.env = flow.env.reconstructed()
    clock[0] = deadline + 1
    endpoint.error = None
    new_reply = "The same production operation still drops state when both keys are absent."
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 2, author_id=703, author_login="reviewer[bot]", body=new_reply, in_reply_to_id=flow.root_id))

    actions = flow.run(on_review=lambda: _assert_no_effects(flow))

    assert flow.model_calls == 2, actions
    assert new_reply in flow.validation_sections[-1]
    assert _attempts(flow)[-1]["id"] != first_id


def test_transient_head_failure_retains_result_without_reclassifying_model_verdict(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> None:
    flow, endpoint = _flow(flow_env, monkeypatch, 9406)
    with get_trace_collector().start_execution(REPO, "pr", flow.pr, "transient-head-outage"):
        deferred = flow.run(on_review=lambda: setattr(endpoint, "error", ConnectionError("GitHub connection interrupted")))
    assert flow.model_calls == 1
    _assert_no_effects(flow)
    assert deferred.retry_not_before > clock[0]
    attempt = _attempts(flow)[0]
    events = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr).events
    event = next(event for event in events if (event.facts or {}).get("effect") == "validation-result-retained")
    assert event.outcome == Outcome.DEFERRED.value
    assert event.facts["reason"] == "head_observation_unavailable"

    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    clock[0] = deferred.retry_not_before + 1
    endpoint.error = None
    resumed = flow.run()
    assert flow.model_calls == 1, resumed
    assert len(_attempts(flow)) == 1 and _attempts(flow)[0]["id"] == attempt["id"]
    assert [review["event"] for review in flow.reviews] == ["APPROVE"]


def test_corrupt_retained_store_blocks_new_review_and_effects_until_repaired(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> None:
    from auto_coder.deferred_pr_validation import DeferredPRValidationStore

    flow, endpoint = _flow(flow_env, monkeypatch, 9407)
    deadline = clock[0] + 120
    attempt_id, sequence = _first_deferred(flow, endpoint, deadline)
    store_path = DeferredPRValidationStore(REPO).storage_path
    retained_bytes = store_path.read_bytes()
    store_path.write_bytes(b"{")
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    endpoint.error = None
    clock[0] = deadline + 1

    unavailable = flow.run()

    assert flow.model_calls == 1, unavailable
    _assert_no_effects(flow)
    assert [(attempt["id"], attempt["sequence"]) for attempt in _attempts(flow)] == [(attempt_id, sequence)]
    assert store_path.read_bytes() == b"{", "Unreadable retained evidence must not be overwritten as absent."
    store_path.write_bytes(retained_bytes)
    clock[0] = max(clock[0], unavailable.retry_not_before or clock[0]) + 1
    resumed = flow.run()
    assert flow.model_calls == 1, resumed
    assert [review["event"] for review in flow.reviews] == ["APPROVE"]


def test_unavailable_current_review_context_cannot_replace_retained_evidence(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> None:
    from auto_coder.issue_context import IssueOracleResolution

    flow, endpoint = _flow(flow_env, monkeypatch, 9408)
    deadline = clock[0] + 120
    attempt_id, sequence = _first_deferred(flow, endpoint, deadline)
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    endpoint.error = None
    clock[0] = deadline + 1
    unavailable_contract = IssueOracleResolution(error="Current adopted specification evidence unavailable", managed_unavailable=True)
    with patch.dict(flow.specifications.revisions, {(REPO, flow.pr): unavailable_contract}):
        unavailable = flow.run()
    assert flow.model_calls == 1, unavailable
    _assert_no_effects(flow)
    assert [(attempt["id"], attempt["sequence"]) for attempt in _attempts(flow)] == [(attempt_id, sequence)]
    assert unavailable.retry_not_before > clock[0]

    clock[0] = unavailable.retry_not_before + 1
    resumed = flow.run()
    assert flow.model_calls == 1, resumed
    assert [review["event"] for review in flow.reviews] == ["APPROVE"]


@pytest.mark.parametrize("read_failure", ["exception", "incomplete"])
def test_unavailable_accepted_finding_projection_cannot_replace_retained_verdict(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float], read_failure: str) -> None:
    from auto_coder.accepted_finding_bridge import AcceptedFindingProjection, BridgeDiagnostic
    from auto_coder.deferred_pr_validation import DeferredPRValidationStore

    flow, endpoint = _flow(flow_env, monkeypatch, 9409, "NEEDS_FIX")
    deadline = clock[0] + 120
    attempt_id, sequence = _first_deferred(flow, endpoint, deadline)
    retained = DeferredPRValidationStore(REPO).load(flow.pr)
    assert retained is not None
    assert json.loads(retained.result_payload)["result"] == "NEEDS_FIX"
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    endpoint.error = None
    clock[0] = deadline + 1

    # Input identity already matches; only rebuilding current authority fails.
    unreadable = AcceptedFindingProjection(diagnostics=(BridgeDiagnostic("source_unavailable", "", "accepted finding projection unavailable"),))
    error = ConnectionError("accepted finding projection unavailable") if read_failure == "exception" else None
    with patch("auto_coder.pr_processor.project_accepted_findings", side_effect=error, return_value=unreadable) as projection:
        unavailable = flow.run()
        projection.assert_called_once()
    assert flow.model_calls == 1, unavailable
    _assert_no_effects(flow)
    assert [(attempt["id"], attempt["sequence"]) for attempt in _attempts(flow)] == [(attempt_id, sequence)]
    after_failure = DeferredPRValidationStore(REPO).load(flow.pr)
    assert after_failure is not None
    assert after_failure.result_payload == retained.result_payload
    assert unavailable.retry_not_before > clock[0]

    clock[0] = unavailable.retry_not_before + 1
    resumed = flow.run()
    assert flow.model_calls == 1, resumed
    assert [review["event"] for review in flow.reviews] == ["REQUEST_CHANGES"]
    assert flow.handoffs == 1
    flow.merge.assert_not_called()


def test_replay_of_retained_needs_fix_bypasses_the_new_review_cap(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> None:
    monkeypatch.setenv("AUTO_CODER_MAX_ADVERSARIAL_VALIDATIONS", "0")
    flow, endpoint = _flow(flow_env, monkeypatch, 9410, "NEEDS_FIX")
    deadline = clock[0] + 120
    attempt_id, sequence = _first_deferred(flow, endpoint, deadline, force=True)
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    endpoint.error = None

    waiting = flow.run()
    assert waiting.retry_not_before == deadline
    assert flow.model_calls == 1
    _assert_no_effects(flow)

    clock[0] = deadline + 1
    resumed = flow.run()
    assert flow.model_calls == 1, resumed
    assert [(attempt["id"], attempt["sequence"]) for attempt in _attempts(flow)] == [(attempt_id, sequence)]
    assert [review["event"] for review in flow.reviews] == ["REQUEST_CHANGES"], resumed
    assert flow.handoffs == 1
    flow.merge.assert_not_called()


def test_still_valid_evidence_written_by_the_review_does_not_invalidate_its_retained_result(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> None:
    flow = make_flow(flow_env, monkeypatch, 9411, "cloud")
    flow.accept_finding(gap=False)
    flow.model_responses = [ordinary_response(flow.thread_id, status="STILL_VALID")]
    endpoint = HeadEndpoint()
    flow.client.get_pull_request_head_sha_strict = endpoint
    before = flow.env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    deadline = clock[0] + 120
    attempt_id, sequence = _first_deferred(flow, endpoint, deadline)
    after = flow.env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    assert after.ledger_revision > before.ledger_revision

    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    endpoint.error = None
    clock[0] = deadline + 1
    resumed = flow.run()

    assert flow.model_calls == 1, resumed
    assert [(attempt["id"], attempt["sequence"]) for attempt in _attempts(flow)] == [(attempt_id, sequence)]
    assert [review["event"] for review in flow.reviews] == ["REQUEST_CHANGES"], resumed
    assert flow.handoffs == 1
    flow.merge.assert_not_called()
    retained = flow.retained()
    assert retained is not None and retained.status == "NEEDS_FIX"


@pytest.mark.parametrize("verdict", ["PASS", "NEEDS_FIX"])
def test_native_publication_before_process_crash_is_not_posted_again(flow_env: Env, monkeypatch: pytest.MonkeyPatch, clock: list[float], verdict: str) -> None:
    from auto_coder.deferred_pr_validation import DeferredPRValidationStore
    from tests.test_effective_decision_pr_flow import SimulatedCrash

    flow, endpoint = _flow(flow_env, monkeypatch, 9412, verdict)
    flow.auto_status = True
    assert flow.router is not None
    # The read boundary exposes the review actually accepted by the transport.
    flow.client.get_pr_reviews_strict.side_effect = lambda *_args, **_kwargs: list(flow.router.review_records)
    deadline = clock[0] + 120
    attempt_id, sequence = _first_deferred(flow, endpoint, deadline)
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    endpoint.error = None
    clock[0] = deadline + 1

    with patch.object(AdversarialValidationAttemptRepository, "mark_published", side_effect=SimulatedCrash) as mark:
        with pytest.raises(SimulatedCrash):
            flow.run()
        mark.assert_called_once_with(attempt_id)
    expected_event = "APPROVE" if verdict == "PASS" else "REQUEST_CHANGES"
    assert [review["event"] for review in flow.reviews] == [expected_event]
    assert flow.handoffs == 0
    flow.merge.assert_not_called()
    original = _attempts(flow)[0]
    assert original["id"] == attempt_id and not original.get("published")
    assert DeferredPRValidationStore(REPO).load(flow.pr) is not None

    flow.env = flow.env.reconstructed()
    native_outage = _outage(flow, clock[0] + 90)
    flow.client.get_pr_reviews_strict.side_effect = native_outage
    unavailable = flow.run()
    assert unavailable.retry_not_before == native_outage.retry_at
    assert flow.model_calls == 1
    assert [review["event"] for review in flow.reviews] == [expected_event]
    assert flow.handoffs == 0
    flow.merge.assert_not_called()
    assert not _attempts(flow)[0].get("published")
    assert DeferredPRValidationStore(REPO).load(flow.pr) is not None

    flow.env = flow.env.reconstructed()
    flow.client.get_pr_reviews_strict.side_effect = lambda *_args, **_kwargs: list(flow.router.review_records)
    clock[0] = native_outage.retry_at + 1
    resumed = flow.run()

    assert flow.model_calls == 1, resumed
    assert [review["event"] for review in flow.reviews] == [expected_event], resumed
    assert [(attempt["id"], attempt["sequence"]) for attempt in _attempts(flow)] == [(attempt_id, sequence)]
    assert _attempts(flow)[0]["published"] is True
    assert DeferredPRValidationStore(REPO).load(flow.pr) is None
    if verdict == "NEEDS_FIX":
        flow.merge.assert_not_called()


def test_resume_named_hosted(flow_env, monkeypatch, tmp_path):
    """Drive the public PR path with an adopted local publication and read-only native API."""
    from unittest.mock import Mock

    from auto_coder.deferred_pr_validation import DeferredPRValidationStore
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
    from auto_coder.issue_dispatch import IssueAttemptIdentity, IssueDispatchGuard
    from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobStore
    from auto_coder.specification_repository import specification_pair_identity
    from auto_coder.specification_work_state import WorkStateStore
    from auto_coder.util.github_action import _check_github_actions_status
    from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
    from tests.issue_execution_support import adopt_issue
    from tests.test_ci_review_evidence import NativeCI

    class CountingCI(NativeCI):
        def __call__(self, path, **kwargs):
            requests.append(path)
            return super().__call__(path, **kwargs)

    requests = []
    api = CountingCI()
    api.actions.list_workflow_runs_for_repo = Mock(wraps=api.list_workflow_runs_for_repo)
    api.checks.list_for_ref = Mock(wraps=api.checks.list_for_ref)
    name = api.jobs[0]["name"]
    flow = make_flow(flow_env, monkeypatch, 9444, "local", saved_status=None)
    initial = flow.specifications.resolve(flow.client, REPO, flow.pr_data()).managed_contract
    admitted = adopt_issue(REPO, 2401, pair=initial.adoption.pair, document=initial.artifact.text)
    offer = LocalJobOffer(
        LocalJobKind.ISSUE_IMPLEMENTATION,
        REPO,
        2401,
        "retry",
        "hosted",
        "implement",
        specification_repository=admitted.pair.specification.canonical_name,
        specification_branch=admitted.pair.specification.target_branch,
        specification_pair_identity=specification_pair_identity(admitted.pair),
        adopted_specification_id=admitted.adoption.adoption_id,
        cloud_predecessor="f" * 64,
        cloud_hosted_check=api.run["path"] + "::" + name,
    )
    # A hosted retry binds dispatch to the upstream attempt and publication to
    # the resulting job. Both must survive reconstruction of the review flow.
    admitted.provider(offer.upstream_attempt, offer.backend_name, "codex-exec-cloud")
    store = LocalJobStore()
    identity = IssueAttemptIdentity(*REPO.split("/"), 2401, offer.upstream_attempt)
    assert store.offer_issue(offer, identity, IssueDispatchGuard())
    claim = store.claim(offer.job_id)
    assert claim and claim.acquired
    slots = ImplementationSlotRepository(REPO, 1)
    owner = ImplementationOwner("issue", 2401)
    assert slots.reserve(owner, implementation_pr=flow.pr)
    assert store.bind_workspace(claim, workspace_path=tmp_path, source_commit=flow.env.base, source_ref="main", work_branch="feature-branch", publication_remote="origin", owner_incarnation=slots.owner_incarnation(owner), owner_generation=slots.implementation_generation(owner))
    assert store.mark_provider_entered(claim)
    output = json.dumps(dict(source_commit=flow.env.base, work_branch="feature-branch", workspace=str(tmp_path), workspace_files={}, changed_files={}))
    artifact = store.persist_result_artifact(claim, InvocationOutcome.COMPLETED, output)
    assert artifact and store.record_result(claim, InvocationOutcome.COMPLETED, artifact.artifact_id)
    assert store.mark_downstream_pending(claim)
    for method in ("api_for", "get_parent_issue_details_strict", "get_direct_sub_issues_strict", "get_blocked_by_strict", "get_issue_dispatch_snapshot_strict"):
        getattr(flow.client, method).side_effect = getattr(admitted.github, method)
    ledger = WorkflowPrBindingRepository(REPO)
    reserved = ledger.reserve(
        target_branch="main", head_repository=REPO, head_ref="feature-branch", purpose=WorkflowPrPurpose.IMPLEMENTATION, members=(2401,), publication_attempt=offer.job_id, implementation_repository=REPO, specification_repository=admitted.pair.specification.canonical_name, specification_branch="main"
    )
    binding = ledger.confirm(reserved.binding.binding_id, flow.pr, repository=REPO, target_branch="main", head_repository=REPO, head_ref="feature-branch").binding
    WorkStateStore().retain_implementation_binding(binding)
    resolution = flow.specifications.previous(flow.client, REPO, flow.pr_data())
    assert resolution.managed_contract, resolution.error
    flow.specifications.revisions[REPO, flow.pr] = resolution
    flow._publish_spec_navigation(resolution.managed_contract)
    save_empty_session(flow_env, flow.pr, flow.head)
    payload = json.loads(ordinary_response("none", status="ADDRESSED", result="PASS"))
    payload["thread_dispositions"] = []
    flow.model_responses = [json.dumps(payload)]
    contract = flow.specifications.resolve(flow.client, REPO, flow.pr_data()).managed_contract
    assert contract.binding.publication_attempt == offer.job_id
    for key, value in (("commit", flow.head), ("push", flow.head), ("pr_dispatch", f"accepted:{flow.pr}"), ("pr", str(flow.pr)), ("association", str(flow.pr))):
        assert store.record_effect(claim, key, "completed", value)
    assert store.settle(claim, f"pr:{flow.pr}")
    original_pr = flow.pr_data
    monkeypatch.setattr(flow, "pr_data", lambda: dict(original_pr(), state="open"))
    flow.client.get_issue_publication_pr_strict.side_effect = lambda *_: flow.pr_data()
    flow.client.get_pull_request_head_sha_strict = HeadEndpoint()
    api.run.update(head_sha=flow.head, head_repository={"full_name": REPO}, pull_requests=[{"number": flow.pr, "head": {"sha": flow.head}}])
    stamp = "2026-12-11T02:33:14Z"
    api.jobs[0].update(head_sha=flow.head, check_run_url=f"https://api.github.com/repos/{REPO}/check-runs/22", steps=[{"name": "Set up job"}, dict(name="Checkout code", number=2, status="completed", conclusion="success", started_at=stamp, completed_at=stamp)])
    api.log = "".join(f"{stamp} {line}\n" for line in ["##[group]Run actions/checkout@v7", f"Syncing repository: {REPO}", "[command]/usr/bin/git log -1 --format=%H", flow.head])
    previous = flow.client.api_for.side_effect
    flow.client.api_for.side_effect = lambda repo, **kw: api if kw.get("subsystem") in {"github-ci-observer", "adversarial-ci-evidence"} else previous(repo, **kw)
    adapter = flow.client.api_for
    monkeypatch.setattr(type(flow.client), "api_for", lambda self, *args, **kw: adapter(*args, **kw), raising=False)
    flow.client.get_check_runs_for_ref_strict.return_value = [dict(id=22, name=name, status="completed", conclusion="success", app={"id": 15368}, head_sha=flow.head, details_url=f"https://github.com/{REPO}/actions/runs/10/job/100")]
    native_job = api.jobs[0]
    named_run = dict(api.run)
    api.run.update(id=11, workflow_id=3, path=".github/workflows/format.yml")
    api.jobs = [dict(native_job, run_id=11, id=101, name="format", check_run_url=f"https://api.github.com/repos/{REPO}/check-runs/23")]
    with patch.object(Flow, "_ci_results", return_value=_check_github_actions_status):
        actions = flow.run(public_origin=True)
    assert flow.model_calls == 1, actions
    _assert_no_effects(flow)
    saved = DeferredPRValidationStore(REPO).load(flow.pr)
    assert saved and saved.restore_result().result == "PASS", actions
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    assert [j.name for j in saved.restore_result().hosted_jobs] == ["format"]
    format_run = api.run
    api.run = named_run
    api.actions.list_workflow_runs_for_repo.return_value = {"workflow_runs": [format_run, named_run]}
    strict_check = flow.client.get_check_runs_for_ref_strict.return_value[0]
    read_pr = flow.client.get_pull_request_metadata_strict.side_effect
    merge_sha = "c" * 40
    flow.client.get_pull_request_metadata_strict.side_effect = lambda *a, **kw: dict(read_pr(*a, **kw), merge_commit_sha=merge_sha)
    good_log = api.log.replace("[command]/usr/bin/git", r'[command]"C:\Program Files\Git\bin\git.exe"')
    good_log += "Runner diagnostics\r\n" * ((2_288_958 - len(good_log)) // 20)
    good_log = good_log.ljust(2_288_958)
    assert len(good_log.encode()) == 2_288_958
    downloads = {}
    for case in ("unavailable", "checkout", "oversized", "attempt", "duplicate", "wrong-check", "success"):
        flow.client.get_check_runs_for_ref_strict.return_value = [dict(strict_check, id=77)] if case == "wrong-check" else [strict_check]
        api.jobs = [native_job]
        api.log_error = case == "unavailable"
        api.log = good_log.replace(flow.head, merge_sha) if case == "checkout" else good_log
        if case == "oversized":
            from auto_coder.ci_review_evidence import CIReviewEvidenceLimits

            api.log = good_log.ljust(CIReviewEvidenceLimits().max_log_bytes + 1, "x")
        api.run_override.clear()
        api.on_download = (lambda: api.run_override.update(run_attempt=2)) if case == "attempt" else (lambda: None)
        if case == "duplicate":
            api.jobs.append(dict(native_job, id=102))
        requests.clear()
        api.actions.list_workflow_runs_for_repo.reset_mock()
        api.checks.list_for_ref.reset_mock()
        flow.client.get_check_runs_for_ref_strict.reset_mock()
        api.run_reads = 0
        api.downloads.clear()
        actions = flow.run(public_origin=True)
        assert flow.model_calls == 1, actions
        if case != "success":
            _assert_no_effects(flow)
            assert DeferredPRValidationStore(REPO).load(flow.pr) == saved
            assert ("exceeds resource limit" in str(actions)) == (case == "oversized"), actions
            downloads[case] = list(api.downloads)
    assert [r["event"] for r in flow.reviews] == ["APPROVE"], (actions, requests)
    assert downloads == {"unavailable": [(10, 1)], "checkout": [(10, 1)], "oversized": [(10, 1)], "attempt": [(10, 1)], "duplicate": [], "wrong-check": [(10, 1)]}
    assert (api.run_reads, api.downloads) == (2, [(10, 1)])
    run = f"/repos/{REPO}/actions/runs/10"
    assert requests == [run, run + "/attempts/1/jobs", run + "/attempts/1/logs", run]
    assert api.actions.list_workflow_runs_for_repo.call_count == api.checks.list_for_ref.call_count == 1
    flow.client.get_check_runs_for_ref_strict.assert_called_once_with(REPO, flow.head)
    assert flow.handoffs == 0 and flow.merge.call_count == 0
    assert [a["id"] for a in _attempts(flow)] == [saved.attempt_id]
    assert DeferredPRValidationStore(REPO).load(flow.pr) is None
