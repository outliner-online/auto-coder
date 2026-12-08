"""Ordinary-only assessment reuse across mocked native settlement cycles."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.automation_config import AutomationConfig, PRProcessingOutcome
from auto_coder.effective_decision_application import EffectiveDecisionStore
from auto_coder.pr_processor import _record_pr_stage, _resume_closure_before_admission
from auto_coder.util.gh_cache import ReviewThreadComment
from tests.test_accepted_finding_bridge import REPO, Env, env  # noqa: F401
from tests.test_effective_decision_pr_flow import Flow, flow_env, make_flow, ordinary_response  # noqa: F401


def _ordinary_flow(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> Flow:
    flow = make_flow(flow_env, monkeypatch, 3087, "cloud", saved_status=None, auto_status=True)
    flow.root_body = "### Auto-Coder adversarial finding\n\n**Violated requirement**\n\n`#2401/REQ-001`: preserve state"
    flow.production_thread_collection = True
    flow.model_responses = [ordinary_response(flow.thread_id, status="ADDRESSED", evidence="tests/test_state.py asserts the invariant")]
    monkeypatch.setattr("auto_coder.pr_processor._two_tier_gate_inputs", lambda *_a, **_k: None)
    return flow


@pytest.mark.parametrize("settlement", ["unconfirmed", "failed"])
def test_ordinary_only_pass_publishes_original_attempt_once_after_resolution(flow_env: Env, monkeypatch: pytest.MonkeyPatch, settlement: str) -> None:
    flow = _ordinary_flow(flow_env, monkeypatch)
    if settlement == "failed":

        def fail_resolution(*_args: object) -> None:
            raise ConnectionError("mock native settlement failed")

        monkeypatch.setattr(flow, "_set_thread_resolved", fail_resolution)

    with patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as pending_stages:
        first = flow.run()
    retained = flow.retained()
    assert retained is not None and retained.ordinary_correction is not None, first
    source = retained.ordinary_correction
    assert not source.requires_strong_policy
    assert retained.status == "PASS" and retained.publication == "PENDING"
    assert flow.model_calls == 1 and flow.reviews == [] and flow.merge.call_count == 0
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED
    assert any("VALIDATED — THREAD RESOLUTION PENDING" in action for action in first)
    pending_events = [call.args for call in pending_stages.call_args_list if call.args[4].get("phase") == "thread-settlement"]
    assert len(pending_events) == 1
    assert pending_events[0][3].value == "deferred"
    assert pending_events[0][4]["attempt_id"] == source.attempt_id

    flow.env = flow.env.reconstructed()
    pending = flow.run()
    assert flow.model_calls == 1 and flow.reviews == [] and flow.merge.call_count == 0, pending
    assert flow.retained().ordinary_correction == source

    # Even resolved state cannot authorize publication from incomplete readback.
    flow.thread_resolved = True
    original_threads = flow.threads
    with monkeypatch.context() as observation:
        observation.setattr(flow, "threads", lambda: tuple(replace(thread, comments_truncated=True) for thread in original_threads()))
        unknown = flow.run(public_origin=True)
    assert flow.model_calls == 1 and flow.reviews == [] and flow.merge.call_count == 0, unknown
    assert flow.retained().publication == "PENDING"

    flow.thread_resolved = True  # Authoritative mock readback, without another assessment.
    flow.env = flow.env.reconstructed()
    with patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as stages:
        confirmed = flow.run()
    assert flow.model_calls == 1, confirmed
    assert flow.retained().ordinary_correction == source
    assert flow.retained().publication == "CONFIRMED"
    assert [review["event"] for review in flow.reviews] == ["APPROVE"]
    assert flow.merge.call_count == 1
    attempts = AdversarialValidationAttemptRepository(REPO)
    assert attempts.latest_sequence(flow.pr, flow.head) == source.attempt_sequence == 1
    assert attempts.get(source.attempt_id).status == "PASS"
    assert attempts.latest_published_sequence(flow.pr, flow.head) == source.attempt_sequence
    assert not any(call.args[4].get("phase") == "thread-settlement" for call in stages.call_args_list)
    completed = [call.args for call in stages.call_args_list if call.args[1] == "pr.adversarial-validation" and call.args[3].value == "completed"]
    assert len(completed) == 1 and completed[0][4]["result"] == "PASS"

    flow.env = flow.env.reconstructed()
    with patch("auto_coder.pr_processor.run_adversarial_validation", side_effect=AssertionError("no further reviewer admission")):
        repeated = flow.run()
    assert flow.model_calls == 1 and len(flow.reviews) == 1, repeated
    assert flow.retained().ordinary_correction == source


@pytest.mark.parametrize("change", ["head", "base", "contract", "discussion", "newer-attempt", "missing-attempt"])
def test_resolved_ordinary_pass_keeps_authority_guards(flow_env: Env, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    flow = _ordinary_flow(flow_env, monkeypatch)
    flow.run()
    retained = flow.retained()
    source = retained.ordinary_correction
    flow.thread_resolved = True
    if change == "head":
        flow.live_head = "d" * 40
    elif change == "base":
        flow.current_base = "e" * 40
    elif change == "contract":
        flow.change_requirement("Preserve both values after every transition.")
    elif change == "discussion":
        flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 100, author_login="reviewer[bot]", body="The same transition still loses the second value.", in_reply_to_id=flow.root_id))
    elif change == "newer-attempt":
        AdversarialValidationAttemptRepository(REPO).start(flow.pr, flow.head)
    else:
        EffectiveDecisionStore(REPO).update(flow.pr, ordinary_correction=replace(source, attempt_id="missing-attempt"))
    flow.env = flow.env.reconstructed()

    def resume():
        return _resume_closure_before_admission(flow.client, REPO, flow.pr_data(), flow.head, False, [], flow.status, AutomationConfig())

    resumption, stop = flow.run(entry=resume)
    assert resumption is not None and not resumption.ordinary_pass_retained
    if change == "missing-attempt":
        assert stop and resumption.unavailable
    else:
        assert not stop and resumption.revalidate
    assert flow.model_calls == 1 and flow.reviews == [] and flow.merge.call_count == 0
