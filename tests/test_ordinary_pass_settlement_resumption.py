"""Ordinary assessment reuse across mocked native settlement cycles."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.automation_config import AutomationConfig, PRProcessingOutcome
from auto_coder.cli_helpers import AdversarialValidationAvailability
from auto_coder.effective_decision_application import EffectiveDecisionStore
from auto_coder.llm_backend_config import LLMBackendConfiguration
from auto_coder.pr_processor import TwoTierGateInputs, _record_pr_stage, _resume_closure_before_admission
from auto_coder.two_tier_pr_gate import TwoTierPrGate
from auto_coder.util.gh_cache import ReviewThread, ReviewThreadComment
from tests.test_accepted_finding_bridge import CONTRACT, POLICY, REPO, Env, accept_strong, env, finding_json, published_roots  # noqa: F401
from tests.test_effective_decision_pr_flow import Flow, flow_env, make_flow, ordinary_response  # noqa: F401


def _ordinary_flow(flow_env: Env, monkeypatch: pytest.MonkeyPatch, *, strong_policy: bool = False) -> Flow:
    flow = make_flow(flow_env, monkeypatch, 3087, "cloud", saved_status=None, auto_status=True)
    flow.root_body = "### Auto-Coder adversarial finding\n\n**Violated requirement**\n\n`#2401/REQ-001`: preserve state"
    flow.production_thread_collection = True
    flow.model_responses = [ordinary_response(flow.thread_id, status="ADDRESSED", evidence="tests/test_state.py asserts the invariant")]
    config = LLMBackendConfiguration(backend_strong_pr_adversarial_validation_order=["fixture-strong"] if strong_policy else [])
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda *_a, **_k: config)
    flow.client.get_issue.side_effect = lambda *_a: {
        "number": 2401,
        "title": "Preserve state",
        "body": f"## Requirements\nREQ-001: {flow.requirement_text or 'Preserve accepted findings.'}",
    }
    if strong_policy:
        monkeypatch.setattr("auto_coder.cli_helpers.resolve_adversarial_validation_availability", lambda *_a, **_k: AdversarialValidationAvailability())
    return flow


@pytest.mark.parametrize("settlement", ["unconfirmed", "failed"])
@pytest.mark.parametrize("strong_policy", [False, True], ids=["ordinary-only", "strong-configured"])
def test_pass_publishes_original_attempt_once_after_resolution(flow_env: Env, monkeypatch: pytest.MonkeyPatch, settlement: str, strong_policy: bool) -> None:
    flow = _ordinary_flow(flow_env, monkeypatch, strong_policy=strong_policy)
    if settlement == "failed":

        def fail_resolution(*_args: object) -> None:
            raise ConnectionError("mock native settlement failed")

        monkeypatch.setattr(flow, "_set_thread_resolved", fail_resolution)

    with patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as pending_stages:
        first = flow.run()
    retained = flow.retained()
    assert retained is not None and retained.ordinary_correction is not None, first
    source = retained.ordinary_correction
    assert source.requires_strong_policy is strong_policy
    assert bool(source.contract_identity) is strong_policy
    assert bool(source.policy_identity) is strong_policy
    assert (source.strong_round_id, source.accepted_sources) == ("", ())
    assert source.restore().thread_dispositions[0].discussion_evidence_digest
    assert retained.status == "PASS" and retained.publication == "PENDING"
    assert flow.model_calls == 1 and flow.reviews == [] and flow.merge.call_count == 0
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED
    assert any("VALIDATED — THREAD RESOLUTION PENDING" in action for action in first)
    pending_events = [call.args for call in pending_stages.call_args_list if call.args[4].get("phase") == "thread-settlement"]
    assert len(pending_events) == 1
    assert pending_events[0][3].value == "deferred"
    assert pending_events[0][4]["attempt_id"] == source.attempt_id

    attempts = AdversarialValidationAttemptRepository(REPO)
    for _ in range(2):
        flow.env = flow.env.reconstructed()
        with patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as replay_stages:
            pending = flow.run()
        assert flow.model_calls == 1 and flow.reviews == [] and flow.merge.call_count == 0, pending
        assert flow.status.outcome is PRProcessingOutcome.DEFERRED
        assert any("VALIDATED — THREAD RESOLUTION PENDING" in action for action in pending)
        assert flow.retained().publication == "PENDING"
        assert flow.retained().ordinary_correction == source
        assert attempts.latest_sequence(flow.pr, flow.head) == source.attempt_sequence
        assert attempts.latest_published_sequence(flow.pr, flow.head) == 0
        assert not any(call.args[1] == "pr.adversarial-validation" and call.args[3].value == "completed" for call in replay_stages.call_args_list)

    # Even resolved state cannot authorize publication from incomplete readback.
    flow.thread_resolved = True
    original_threads = flow.threads
    with monkeypatch.context() as observation:
        observation.setattr(flow, "threads", lambda: tuple(replace(thread, comments_truncated=True) for thread in original_threads()))
        unknown = flow.run(public_origin=True)
    assert flow.model_calls == 1 and flow.reviews == [] and flow.merge.call_count == 0, unknown
    assert flow.retained().publication == "PENDING"
    assert flow.retained().ordinary_correction == source
    assert attempts.latest_published_sequence(flow.pr, flow.head) == 0

    flow.thread_resolved = True  # Authoritative mock readback, without another assessment.
    flow.env = flow.env.reconstructed()
    with patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as stages:
        confirmed = flow.run()
    assert flow.model_calls == 1, confirmed
    assert flow.retained().ordinary_correction == source
    assert flow.retained().publication == "CONFIRMED"
    assert [review["event"] for review in flow.reviews] == ["APPROVE"]
    assert flow.merge.call_count == (0 if strong_policy else 1)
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
        flow.requirement_text = "Preserve both values after every transition."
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


@pytest.mark.parametrize("change", ["contract", "newer-attempt"])
def test_pending_strong_policy_assessment_requires_fresh_review_on_change(flow_env: Env, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    flow = _ordinary_flow(flow_env, monkeypatch, strong_policy=True)
    flow.run()
    source = flow.retained().ordinary_correction
    assert source is not None and flow.model_calls == 1

    attempts = AdversarialValidationAttemptRepository(REPO)
    if change == "contract":
        flow.requirement_text = "Preserve both values after every transition."
    else:
        attempts.start(flow.pr, flow.head)
    previous_sequence = attempts.latest_sequence(flow.pr, flow.head)

    flow.env = flow.env.reconstructed()
    actions = flow.run()
    assert flow.model_calls == 2, actions
    retained = flow.retained()
    assert retained is not None and retained.ordinary_correction is not None
    replacement = retained.ordinary_correction
    assert replacement.attempt_id != source.attempt_id
    assert replacement.attempt_sequence == previous_sequence + 1
    if change == "contract":
        assert replacement.contract_identity != source.contract_identity
    assert retained.publication == "PENDING" and attempts.latest_published_sequence(flow.pr, flow.head) == 0
    assert flow.reviews == [] and flow.merge.call_count == 0


@pytest.mark.parametrize("accepted", ["findings", "empty-round", "missing-root", "mismatched-round"])
def test_pending_pass_rechecks_newly_accepted_strong_authority(flow_env: Env, monkeypatch: pytest.MonkeyPatch, accepted: str) -> None:
    flow = _ordinary_flow(flow_env, monkeypatch, strong_policy=True)

    policy = replace(POLICY, strong_route="other-policy") if accepted == "mismatched-round" else POLICY

    def current_inputs(_client, repository, pr_data):
        return TwoTierGateInputs(TwoTierPrGate(repository, flow.env.cycle), CONTRACT, policy, pr_data["head"]["sha"], pr_data["base"]["sha"])

    monkeypatch.setattr("auto_coder.pr_processor._two_tier_gate_inputs", current_inputs)
    flow.run()
    source = flow.retained().ordinary_correction
    assert source is not None and flow.retained().publication == "PENDING"
    assert (source.strong_round_id, source.accepted_sources) == ("", ())
    assert flow.model_calls == 1 and flow.reviews == [] and flow.merge.call_count == 0

    findings = [finding_json("finding-race")] if accepted in {"findings", "missing-root"} else []
    accept_strong(flow.env, flow.pr, findings)
    snapshot = flow.env.cycle.snapshot(flow.pr)
    strong = snapshot.accepted_strong_round
    assert strong is not None
    assert (strong.head_sha, strong.base_sha, strong.contract_identity) == (source.head_sha, source.base_sha, source.contract_identity)
    assert (strong.policy_identity == source.policy_identity) is (accepted != "mismatched-round")
    assert bool(strong.finding_ids) == bool(findings)
    if accepted == "empty-round":
        assert snapshot.finding_set_revision == source.finding_set_revision
    flow.env.cycle.acknowledge_publication(flow.pr, strong.round_id)
    attempts = AdversarialValidationAttemptRepository(REPO)
    assert attempts.latest_sequence(flow.pr, flow.head) == source.attempt_sequence

    if accepted == "findings":
        observation = published_roots(flow.env, flow.pr, monkeypatch)
        (root,) = observation.roots
        flow.extra_threads = (ReviewThread(id="PRRT_strong", is_resolved=False, comments=[ReviewThreadComment(database_id=root.comment_id, body=root.body, author_login="auto-coder-reviewer[bot]", author_id=4765828)]),)

    flow.env = flow.env.reconstructed()
    with patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as stages:
        actions = flow.run()
    if accepted in {"missing-root", "mismatched-round"}:
        assert flow.status.outcome is PRProcessingOutcome.DEFERRED, actions
        assert any("waiting for reconciliation evidence" in action for action in actions)
        assert flow.model_calls == 1 and flow.reviews == []
        assert flow.retained().publication == "PENDING"
        assert flow.retained().ordinary_correction == source
        assert attempts.latest_sequence(flow.pr, flow.head) == source.attempt_sequence
    else:
        assert flow.model_calls == 2, actions
        replacement = flow.retained().ordinary_correction
        assert replacement is not None
        assert replacement.attempt_sequence == source.attempt_sequence + 1
        assert replacement.attempt_id != source.attempt_id
        assert (replacement.strong_round_id, replacement.finding_set_revision) == (strong.round_id, snapshot.finding_set_revision)
        assert replacement.accepted_sources == tuple(f"{strong.round_id}:{finding_id}" for finding_id in strong.finding_ids)
        assert any(call.args[4].get("effect") == "saved-discussion-reassessment" and call.args[4]["requires_reassessment"] is True for call in stages.call_args_list)
    assert not any(call.args[1] == "pr.adversarial-validation" and call.args[3].value == "completed" and call.args[4].get("result") == "PASS" for call in stages.call_args_list)
    assert all(review["event"] != "APPROVE" for review in flow.reviews)
    assert attempts.latest_published_sequence(flow.pr, flow.head) != source.attempt_sequence
    assert flow.merge.call_count == 0


@pytest.mark.parametrize("boundary", ["first-check", "rederivation", "second-check", "unavailable"])
def test_late_strong_authority_withholds_settlement_publication(flow_env: Env, monkeypatch: pytest.MonkeyPatch, boundary: str) -> None:
    from contextlib import contextmanager

    from auto_coder import pr_processor
    from auto_coder.effective_decision_application import ApprovalAuthority

    flow = _ordinary_flow(flow_env, monkeypatch, strong_policy=True)
    inputs = TwoTierGateInputs(TwoTierPrGate(REPO, flow.env.cycle), CONTRACT, POLICY, flow.head, flow.env.base)
    monkeypatch.setattr(pr_processor, "_two_tier_gate_inputs", lambda *_a, **_k: inputs)
    inputs.gate.ordinary_pass(flow.pr, flow.head, flow.env.base, CONTRACT)
    flow.run()
    source = flow.retained().ordinary_correction
    assert source is not None and flow.retained().publication == "PENDING"
    assert (source.strong_round_id, source.accepted_sources) == ("", ())
    assert flow.model_calls == 1 and flow.reviews == []

    fence = ApprovalAuthority.transition_fence
    checks = 0
    accepted_round_id = ""
    cycle_path = flow.env.cycle.storage_path
    original_cycle = cycle_path.read_bytes()

    def accept_empty_round():
        nonlocal accepted_round_id
        accept_strong(flow.env, flow.pr, [])
        snapshot = flow.env.cycle.snapshot(flow.pr)
        strong = snapshot.accepted_strong_round
        assert strong is not None and not strong.finding_ids
        assert (strong.head_sha, strong.base_sha, strong.contract_identity, strong.policy_identity) == (source.head_sha, source.base_sha, source.contract_identity, source.policy_identity)
        assert (snapshot.open_epoch, snapshot.finding_set_revision) == (source.open_epoch, source.finding_set_revision)
        flow.env.cycle.acknowledge_publication(flow.pr, strong.round_id)
        accepted_round_id = strong.round_id

    @contextmanager
    def interleave(authority):
        nonlocal checks
        checks += 1
        if (checks, boundary) in {(1, "first-check"), (2, "second-check")}:
            accept_empty_round()
        elif boundary == "unavailable" and checks == 1:
            cycle_path.write_text("{ unreadable", encoding="utf-8")
        with fence(authority):
            yield

    flow.thread_resolved = True
    flow.env = flow.env.reconstructed()
    attempts = AdversarialValidationAttemptRepository(REPO)
    with monkeypatch.context() as race:
        race.setattr(ApprovalAuthority, "transition_fence", interleave)
        if boundary in {"rederivation", "second-check"}:
            authorizer = pr_processor._pr_automation_new_effect_refusal
            race.setattr(pr_processor, "_pr_automation_new_effect_refusal", lambda *args: "synthetic pre-send refusal" if checks == 1 else authorizer(*args))
        if boundary == "rederivation":
            rederive = pr_processor._rederive_after_refusal

            def interleave_rederivation(*args, **kwargs):
                accept_empty_round()
                return rederive(*args, **kwargs)

            race.setattr(pr_processor, "_rederive_after_refusal", interleave_rederivation)
        actions = flow.run()
    assert flow.model_calls == 1 and flow.reviews == [] and flow.merge.call_count == 0, actions
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED
    assert attempts.latest_sequence(flow.pr, flow.head) == source.attempt_sequence
    assert attempts.latest_published_sequence(flow.pr, flow.head) == 0
    assert checks == (2 if boundary == "second-check" else 1), actions
    pending = flow.retained()
    assert pending.publication == "PENDING"

    if boundary == "unavailable":
        assert pending.ordinary_correction == source
        assert pending.discussion_revalidation_thread_ids == []
        cycle_path.write_bytes(original_cycle)
        flow.env = flow.env.reconstructed()
        recovered = flow.run()
        assert flow.model_calls == 1 and flow.retained().ordinary_correction == source, recovered
        assert [review["event"] for review in flow.reviews] == ["APPROVE"]
        return

    assert accepted_round_id
    assert pending.ordinary_correction is None
    assert pending.discussion_revalidation_thread_ids == [flow.thread_id]
    flow.env = flow.env.reconstructed()
    recovered = flow.run()
    assert flow.model_calls == 2, recovered
    replacement = flow.retained().ordinary_correction
    assert replacement is not None and replacement.attempt_sequence == source.attempt_sequence + 1
    assert replacement.strong_round_id == accepted_round_id
    assert all(source.attempt_id not in review["body"] for review in flow.reviews)
