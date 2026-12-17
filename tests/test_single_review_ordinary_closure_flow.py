"""Production-path regressions for one combined ordinary review per repaired head (issue #2407).

Every scenario starts at ``_handle_pr_merge`` with the real strong acceptance
store, the real ``run_adversarial_validation`` prompt/parse path, the real
attempt registry, retained-evidence store, review-cycle owner and the real
``GitHubAppReviewer`` over a recording HTTP transport. Only the model, GitHub
and merge endpoints are controlled. Every scenario counts actual reviewer
invocations, not calls to any named closure helper.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.automation_config import PRProcessingOutcome
from auto_coder.canonical_pr_blocker_ledger import BlockerAdmissionPayload, BlockerAlias, BlockerDisposition, CorrectionScope, QualifiedRequirement
from auto_coder.ordinary_closure_evidence import EvidenceState, OrdinaryClosureEvidence, OrdinaryClosureEvidenceRepository
from auto_coder.pr_processor import _record_pr_stage
from auto_coder.pr_review_cycle import PrReviewCycleRepository
from auto_coder.review_feedback_marker import REVIEW_ADDRESSED_MARKER
from auto_coder.util.gh_cache import ReviewThreadComment
from tests.test_accepted_finding_bridge import REPO, Env, _commit, env  # noqa: F401  (env is a shared fixture)
from tests.test_effective_decision_pr_flow import flow_env  # noqa: F401  (shared fixture)
from tests.test_effective_decision_pr_flow import (
    ClosureScript,
    SimulatedCrash,
    _reconstruct_flow_stores,
    _repair_to,
    make_flow,
    ordinary_response,
)

ADDRESSED = ordinary_response("PRRT_accepted", status="ADDRESSED", evidence="tests/test_state.py asserts the invariant")


def test_renewed_pass_at_repair_head_closes_retained_findings_without_another_repair(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from auto_coder.github_app_reviewer import ReviewerAppConfig
    from auto_coder.pr_processor import _consume_pending_two_tier_publication
    from auto_coder.pr_review_cycle import RoundProvenance
    from tests.test_accepted_finding_bridge import CONTRACT, POLICY
    from tests.test_effective_decision_pr_flow import reviewer_for

    flow = _repaired_flow(flow_env, monkeypatch, 7352, resolve_on_approve=True)
    provenance = RoundProvenance(flow.h2, flow_env.base)
    flow_env.cycle.record_ordinary_pass(flow.pr, provenance, CONTRACT)
    claim = flow_env.cycle.claim_strong_audit(flow.pr, provenance, CONTRACT, POLICY)
    renewed = flow_env.cycle.record_strong_result(flow.pr, claim.claim_id, "PASS", "strong/model")
    reviewer = reviewer_for(flow_env.tmp, monkeypatch, flow.router)
    config = ReviewerAppConfig("4765828", "client", flow_env.tmp / "reviewer.pem")
    with patch("auto_coder.pr_processor.load_reviewer_app_config", return_value=config), patch("auto_coder.pr_processor.GitHubAppReviewer", return_value=reviewer):
        published, reason = _consume_pending_two_tier_publication(REPO, flow.pr, replace(flow.gate_inputs, head_sha=flow.h2), github_client=flow.client)
    assert published, reason
    handoffs_before = flow.handoffs
    script = ClosureScript(status="FIXED")

    actions = flow.run(closure=script)

    assert len(script.calls) == 1, actions
    assert script.calls[0].round_id == renewed.round_id
    assert flow.handoffs == handoffs_before
    assert flow_env.cycle.snapshot(flow.pr).open_findings == ()
    assert flow.merge.call_count == 1, actions


def test_base_advanced_before_review_renews_audit_without_erasing_findings(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import patch

    from auto_coder.pr_processor import _record_pr_stage

    flow = _repaired_flow(flow_env, monkeypatch, 7351)
    flow.current_base = "d" * 40
    initial_pr_data = flow.pr_data
    monkeypatch.setattr(flow, "pr_data", lambda: {**initial_pr_data(), "base": {"ref": "main", "sha": flow.current_base}})
    script = ClosureScript(status="FIXED")

    with patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as stages:
        actions = flow.run(closure=script)

    snapshot = flow_env.cycle.snapshot(flow.pr)
    assert snapshot.ordinary_pass_base_sha == flow.current_base, actions
    assert snapshot.attempt_error_reason == "strong reviewer is unavailable", actions
    assert [item.finding_id for item in snapshot.open_findings] == ["finding-a"]
    assert snapshot.accepted_closure is None
    assert script.calls == []
    assert flow.merge.call_count == 0
    assert any("Renewed stale strong audit" in action for action in actions)
    audit_events = [call.args for call in stages.call_args_list if call.args[1] == "pr.strong-audit"]
    assert len(audit_events) == 1
    assert audit_events[0][3].value == "deferred"
    assert audit_events[0][4]["head"] == flow.h2
    assert audit_events[0][4]["base"] == flow.current_base
    assert audit_events[0][4]["renewed_strong_required"] is True


def _repaired_flow(flow_env: Env, monkeypatch: pytest.MonkeyPatch, pr: int, origin: str = "cloud", **kwargs):
    """A published strong finding at H0 followed by a bounded repair H2 with no review of H2 yet."""
    flow = make_flow(flow_env, monkeypatch, pr, origin, **kwargs)
    flow.accept_finding()
    flow.model_responses = [ordinary_response(flow.thread_id)]
    flow.run()  # the upheld finding is handed to its originating route
    flow.h2 = _repair_to(flow, "repair-head")  # type: ignore[attr-defined]
    flow.saved_status = None
    flow.model_responses = [ADDRESSED]
    return flow


@pytest.mark.parametrize("next_status", ["STILL_VALID", "ADDRESSED"])
@pytest.mark.parametrize("change", ["new_reply", "edited_status", "edit_reply", "delete_reply"])
def test_production_collection_revalidates_discussion_changed_during_review(flow_env: Env, monkeypatch: pytest.MonkeyPatch, next_status: str, change: str) -> None:
    """The production origin, prompt, retained decision, ledger and effect stay joined."""
    flow = _repaired_flow(flow_env, monkeypatch, 7462, resolve_on_approve=False)
    flow.production_thread_collection = True
    flow.thread_replies.append(
        ReviewThreadComment(
            database_id=flow.root_id + 1,
            author_id=702,
            author_login="implementation-agent[bot]",
            body=f"Implemented the bounded correction.\n{REVIEW_ADDRESSED_MARKER}",
            in_reply_to_id=flow.root_id,
        )
    )
    counterexample = "The newly observed same-scope transition still loses state."
    old_comment = "The earlier counterexample needs further examination."
    if change in {"edit_reply", "delete_reply"}:
        flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 2, author_id=703, author_login="reviewer[bot]", body=old_comment, in_reply_to_id=flow.root_id))
    if change == "edited_status":
        flow.thread_replies.append(
            ReviewThreadComment(
                database_id=flow.root_id + 2,
                author_id=704,
                author_login="auto-coder-controller[bot]",
                body="<!-- auto-coder-two-tier-closure:v1:" + "a" * 64 + " -->\nIndependently validated **FIXED** against `" + "b" * 40 + "`.\n\nOriginal evidence.",
                in_reply_to_id=flow.root_id,
            )
        )

    def advance_discussion() -> None:
        if change == "edited_status":
            flow.thread_replies[-1].body += "\n" + counterexample
            return
        if change == "edit_reply":
            flow.thread_replies[-1].body = counterexample
            return
        if change == "delete_reply":
            flow.thread_replies.pop()
            return
        flow.thread_replies.append(
            ReviewThreadComment(
                database_id=flow.root_id + 2,
                author_id=703,
                author_login="reviewer[bot]",
                body=counterexample,
                in_reply_to_id=flow.root_id,
            )
        )

    first = flow.run(closure=ClosureScript(status="FIXED", on_review=advance_discussion))

    assert counterexample not in flow.validation_sections[-1]
    if change in {"edit_reply", "delete_reply"}:
        assert old_comment in flow.validation_sections[-1]
    assert any("discussion-freshness" in action for action in first), first
    cycle = flow_env.cycle.snapshot(flow.pr)
    assert cycle.accepted_closure is None
    assert [item.finding_id for item in cycle.open_findings] == ["finding-a"]
    assert not [review for review in flow.reviews if "Ordinary closure evidence" in review["body"]]
    assert flow.client.resolve_review_thread.call_count == 0
    snapshot = flow_env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr, require_retained_state=True)
    assert all(blocker.disposition is BlockerDisposition.OPEN for blocker in snapshot.blockers)

    # A subsequent admitted production lifecycle must collect the advanced
    # discussion and supply it to independent validation rather than rebinding
    # the stale disposition to a newly computed digest.
    _reconstruct_flow_stores(flow)
    calls_before = flow.model_calls
    flow.model_responses = [ordinary_response(flow.thread_id, status=next_status, evidence="tests/test_state.py asserts the invariant")]
    if next_status == "ADDRESSED":
        monkeypatch.setattr(flow, "_set_thread_resolved", lambda _thread, _value: setattr(flow, "thread_resolved", True))
    second = flow.run(closure=ClosureScript(status="STILL_VALID" if next_status == "STILL_VALID" else "FIXED"))

    assert flow.model_calls == calls_before + 1, second
    if change == "delete_reply":
        assert old_comment not in flow.validation_sections[-1]
    else:
        assert counterexample in flow.validation_sections[-1]
    snapshot = flow_env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr, require_retained_state=True)
    if next_status == "STILL_VALID":
        assert flow.client.resolve_review_thread.call_count == 0
        assert flow.merge.call_count == 0
        assert all(blocker.disposition is BlockerDisposition.OPEN for blocker in snapshot.blockers)
    else:
        assert flow.client.resolve_review_thread.call_count == 1, (list(second), snapshot)
        assert all(blocker.disposition is BlockerDisposition.VERIFIED_CORRECTION for blocker in snapshot.blockers)


@pytest.mark.parametrize("origin", ["cloud", "local"])
@pytest.mark.parametrize("pr", [5442, 31877, 4090123])  # generated identities, not a hard-coded Outliner number
def test_repaired_head_uses_exactly_one_ordinary_invocation_and_reaches_the_merge_endpoint(flow_env: Env, monkeypatch: pytest.MonkeyPatch, origin: str, pr: int) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, pr, origin, resolve_on_approve=True)
    calls_before = flow.model_calls
    script = ClosureScript(status="FIXED")

    actions = flow.run(closure=script)

    assert flow.model_calls == calls_before + 1, actions  # one ordinary invocation after repair reentry, none for closure or renewed strong
    assert len(script.calls) == 1 and script.closure_only_calls == []
    supplied = script.calls[0]
    assert supplied.head_sha == flow.h2 and supplied.attempt_sequence > 0 and supplied.repository == REPO and supplied.pr_number == pr
    assert [item.finding_id for item in supplied.findings] == ["finding-a"]  # the durable bundle, regardless of the thread view
    assert "cumulative repair" in supplied.diff_evidence

    snapshot = flow_env.cycle.snapshot(pr)
    assert snapshot.open_findings == () and snapshot.accepted_closure is not None and snapshot.accepted_closure.head_sha == flow.h2
    assert snapshot.accepted_closure.publication_status == "ACKNOWLEDGED"  # the exact closure publication was confirmed
    from auto_coder.review_thread_closure_receipt import parse_owned_receipt

    receipts = [comment for comment in flow.thread_replies if comment.body.startswith("<!-- auto-coder-review-thread-closure:v1 -->")]
    assert len(receipts) == 1
    receipt = parse_owned_receipt(flow.threads()[0], flow.client.get_authenticated_user_login())
    assert receipt is not None and receipt.phase == "RESOLVED" and receipt.validated_head_sha == flow.h2
    flow.client.resolve_review_thread.assert_any_call(flow.thread_id)
    assert flow.threads()[0].is_resolved is True  # GitHub retains the exact root after resolution.

    attempts = AdversarialValidationAttemptRepository(REPO)
    source = OrdinaryClosureEvidenceRepository(REPO).inspect(snapshot.accepted_closure.source_identity).record
    assert source is not None and source.state is EvidenceState.ACCEPTED
    assert source.attempt_sequence == attempts.latest_sequence(pr, flow.h2)  # the retained source is the one ordinary attempt

    closure_posts = [review for review in flow.reviews if "Ordinary closure evidence" in review["body"]]
    assert len(closure_posts) == 1
    assert source.attempt_id in closure_posts[0]["body"] and "without an additional model execution" in closure_posts[0]["body"]
    assert source.reviewer_provenance in closure_posts[0]["body"]
    assert any("no additional model execution" in action for action in actions)
    assert flow.merge.call_count == 1, actions  # every independent gate passed: the actual merge path is reached


def test_finding_absent_from_the_claimed_thread_view_is_still_supplied(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7301)
    flow.root_body = ""  # the accepted finding's thread is not visible to the reviewer-session view
    # No native-thread disposition is claimed when no thread was supplied.
    flow.model_responses = [json.dumps({**json.loads(ADDRESSED), "thread_dispositions": []})]
    script = ClosureScript(status="FIXED")

    flow.run(closure=script)

    assert [item.finding_id for item in script.calls[0].findings] == ["finding-a"]
    assert flow_env.cycle.snapshot(7301).accepted_closure is not None


@pytest.mark.parametrize("matching_concerns", [True, False])
def test_canonical_concern_ids_reach_ordinary_review_and_control_merge(flow_env: Env, monkeypatch: pytest.MonkeyPatch, matching_concerns: bool) -> None:
    """A saved PASS's native root must receive the scope its resolver enforces."""
    flow = make_flow(flow_env, monkeypatch, 7437, "cloud", resolve_on_approve=False)
    flow.root_body = "### Auto-Coder adversarial finding\nThe state invariant is violated."
    snapshot = flow_env.ledger.initialize_namespace("https://api.github.com", REPO, flow.pr)
    _, snapshot = flow_env.ledger.admit_blocker(
        "https://api.github.com",
        REPO,
        flow.pr,
        operation_id="accept-native-finding",
        expected_ledger_revision=snapshot.ledger_revision,
        review_observation_identity="state-invariant-finding",
        payload=BlockerAdmissionPayload(
            category="IMPLEMENTATION",
            qualified_requirements=(QualifiedRequirement(2401, "REQ-001"),),
            authoritative_boundary="src/state.py",
            incorrect_behavior_or_missing_invariant="The state invariant is violated.",
            required_correction_outcome="Preserve state across the transition.",
            evidence_needed="A regression exercises the state transition.",
            accepted_scope=CorrectionScope(description="Correct the original state transition.", concern_ids=("native-state-transition-correction",)),
            aliases=(BlockerAlias(alias_type="github_root_comment", alias_value=str(flow.root_id)),),
            reviewed_head_sha=flow.head,
            observation_identity="state-invariant-finding",
        ),
    )
    snapshot = flow_env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    owners = snapshot.get_blockers_for_alias("github_root_comment", str(flow.root_id))
    assert len(owners) == 1
    blocker = owners[0]
    concerns = blocker.concern_ids or blocker.accepted_scope.concern_ids
    assert concerns
    response = json.loads(ordinary_response(flow.thread_id, status="ADDRESSED", evidence="tests/test_state.py exercises the repaired state invariant"))
    response["thread_dispositions"][0]["concern_ids"] = list(concerns) if matching_concerns else ["invented-correction-name"]
    flow.model_responses = [json.dumps(response)]
    # Resolve only when the real closure executor requests the GitHub mutation.
    original_set_resolved = flow._set_thread_resolved
    monkeypatch.setattr(flow, "_set_thread_resolved", lambda thread, resolved: original_set_resolved(thread, True))
    calls_before = flow.model_calls

    with patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as stages:
        actions = flow.run()

    section = flow.validation_sections[-1]
    assert f"Canonical blocker identity: {blocker.blocker_id}" in section
    assert f"Owned concrete concern IDs: {', '.join(concerns)}" in section
    assert f"Accepted original correction scope: {blocker.accepted_scope.description}" in section
    assert f"Authoritative production boundary: {blocker.authoritative_boundary}" in section
    assert flow.model_calls == calls_before + 1
    if matching_concerns:
        assert flow.thread_resolved is True, actions
        assert flow.merge.call_count == 1, actions
        assert flow.status.error is None
        # Reprocessing the same head consumes completion without another model call.
        flow.auto_status = True
        flow.run()
        assert flow.model_calls == calls_before + 1
        assert flow.status.outcome is PRProcessingOutcome.SUCCESS
    else:
        flow.client.resolve_review_thread.assert_not_called()
        flow.merge.assert_not_called()
        assert flow.status.outcome is PRProcessingOutcome.FAILED, actions
        assert "Review-thread closure remains unfinished" in flow.status.error
        assert any("Partial correction:" in action for action in actions)
        assert not any("Adversarial validation passed" in action for action in actions)
        closure_stages = [call for call in stages.call_args_list if call.args[1] == "pr.review-thread-closure"]
        assert len(closure_stages) == 1
        facts = closure_stages[0].args[4]
        assert facts["confirmed_count"] == 0 and facts["unfinished_count"] == 1
        assert facts["unfinished"][0]["thread_id"] == flow.thread_id
        assert facts["unfinished"][0]["phase"] == "independent-decision"
        assert facts["unfinished"][0]["effect_state"] == "NOT_ATTEMPTED"
        assert not any(call.args[1] == "pr.merge-completion" for call in stages.call_args_list)
    assert flow.provider.followups == []


def test_unavailable_canonical_closure_scope_does_not_start_a_reviewer(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = make_flow(flow_env, monkeypatch, 7438, "cloud")
    flow.root_body = "### Auto-Coder adversarial finding\nThe state transition loses data."

    def unavailable(*_args: object) -> None:
        raise OSError("ledger unavailable")

    monkeypatch.setattr("auto_coder.pr_processor.CanonicalPRBlockerLedger.initialize_namespace", unavailable)

    actions = flow.run()

    assert flow.model_calls == 0
    assert flow.merge.call_count == 0
    assert flow.provider.followups == []
    assert any("canonical thread-closure scope is unavailable: ledger unavailable" in action for action in actions)


def test_legacy_ordinary_pass_without_assessment_triggers_one_combined_review(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7302)
    flow.saved_status = "PASS"  # a genuine old ordinary PASS at H2 with no retained assessment
    calls_before = flow.model_calls
    script = ClosureScript(status="FIXED")

    actions = flow.run(closure=script)

    assert flow.model_calls == calls_before + 1, actions  # one combined review: not two, and not zero followed by fabricated closure
    assert len(script.calls) == 1 and script.closure_only_calls == []
    assert flow_env.cycle.snapshot(7302).accepted_closure is not None


def test_missing_assessment_never_manufactures_a_closure_only_call(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7303)
    calls_before = flow.model_calls
    script = ClosureScript(omit_assessment=True)

    actions = flow.run(closure=script)

    assert flow.model_calls == calls_before + 1 and script.closure_only_calls == []
    snapshot = flow_env.cycle.snapshot(7303)
    assert snapshot.accepted_closure is None and [item.finding_id for item in snapshot.open_findings] == ["finding-a"]
    assert any("closure evidence" in action.lower() and "unavailable" in action.lower() for action in actions)  # reported, not hidden as success
    assert flow.merge.call_count == 0


@pytest.mark.parametrize("scope", ["EXPANDED", "UNKNOWN"])
@pytest.mark.parametrize("verdict", ["PASS", "INCONCLUSIVE"])
def test_unbounded_scope_requires_a_renewed_strong_audit_and_never_authorizes_merge(flow_env: Env, monkeypatch: pytest.MonkeyPatch, scope: str, verdict: str) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7304 if scope == "EXPANDED" else 7305, resolve_on_approve=True)
    script = ClosureScript(status="FIXED", scope=scope, verdict=verdict)

    with patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as stages:
        flow.run(closure=script)

    assert "cumulative repair" in script.calls[0].diff_evidence  # full cumulative H0-to-H2 context was supplied
    snapshot = flow_env.cycle.snapshot(flow.pr)
    assert snapshot.requires_new_strong_round is True and snapshot.completion is None
    assert snapshot.open_findings == () and len(snapshot.closures) == 1
    record = OrdinaryClosureEvidenceRepository(REPO).inspect(snapshot.closures[0].source_identity).record
    assert record is not None and record.state is EvidenceState.ACCEPTED and record.verdict == verdict
    events = [call.args for call in stages.call_args_list if call.args[1] == "pr.ordinary-closure" and call.args[4].get("effect") == "effective-decision-closure"]
    assert len(events) == 1
    assert events[0][4]["evidence_status"] == "ACCEPTED"
    assert events[0][4]["renewed_strong_required"] is True
    assert events[0][4]["additional_model_execution"] is False
    assert flow.merge.call_count == 0


@pytest.mark.parametrize("disposition", ["omitted", "rejected"])
def test_omitted_or_open_disposition_never_authorizes_closure(flow_env: Env, monkeypatch: pytest.MonkeyPatch, disposition: str) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7306)
    calls_before = flow.model_calls
    reviews_before = len(flow.reviews)
    response = json.loads(ordinary_response(flow.thread_id, status="INCONCLUSIVE"))
    if disposition == "omitted":
        response["thread_dispositions"] = []
    flow.model_responses = [json.dumps(response)]
    script = ClosureScript(status="FIXED")

    flow.run(closure=script)

    assert flow.model_calls == calls_before + 1 and script.closure_only_calls == []
    snapshot = flow_env.cycle.snapshot(7306)
    assert snapshot.completion is None
    publications = flow.reviews[reviews_before:]
    assert [review["event"] for review in publications].count("APPROVE") == 0
    assert not any("## Auto-Coder adversarial validation: PASS" in review["body"] for review in publications)
    assert flow.merge.call_count == 0


def test_interruption_between_retention_and_application_resumes_without_a_model_call(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7307, resolve_on_approve=True)
    real_apply = OrdinaryClosureEvidence.apply

    def crash(self, *_args, **_kwargs):
        raise SimulatedCrash()

    monkeypatch.setattr(OrdinaryClosureEvidence, "apply", crash)
    with pytest.raises(SimulatedCrash):
        flow.run(closure=ClosureScript(status="FIXED"))
    monkeypatch.setattr(OrdinaryClosureEvidence, "apply", real_apply)
    calls_after_crash = flow.model_calls
    assert flow_env.cycle.snapshot(7307).accepted_closure is None  # retained, not yet applied

    restarted = ClosureScript(status="FIXED")
    actions = flow.run(closure=restarted)  # a reconstructed controller, same head, no commit, no store reset

    assert flow.model_calls == calls_after_crash and restarted.calls == [], actions
    assert flow_env.cycle.snapshot(7307).accepted_closure is not None and flow_env.cycle.snapshot(7307).open_findings == ()
    assert flow.merge.call_count == 1, actions  # the retained result's ordinary publication and thread effects completed


def test_a_newer_ordinary_attempt_prevents_the_older_result_from_closing_findings(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7308)
    script = ClosureScript(status="FIXED")
    script.on_review = lambda: AdversarialValidationAttemptRepository(REPO).start(7308, flow.h2)  # another participant registers a newer attempt first

    flow.run(closure=script)

    snapshot = flow_env.cycle.snapshot(7308)
    assert snapshot.accepted_closure is None and [item.finding_id for item in snapshot.open_findings] == ["finding-a"]
    assert flow.merge.call_count == 0


def test_retained_nonbounded_convergence_recovers_a_closed_ledger_and_open_cycle_without_another_review(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7318)
    real_apply = OrdinaryClosureEvidence.apply

    def crash(self, *_args, **_kwargs):
        raise SimulatedCrash()

    monkeypatch.setattr(OrdinaryClosureEvidence, "apply", crash)
    with pytest.raises(SimulatedCrash):
        flow.run(closure=ClosureScript(status="FIXED", scope="EXPANDED", verdict="INCONCLUSIVE"))
    monkeypatch.setattr(OrdinaryClosureEvidence, "apply", real_apply)
    snapshot = flow_env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    assert len(snapshot.blockers) == 1
    blocker = snapshot.blockers[0]
    flow_env.ledger.record_transition(
        "https://api.github.com",
        REPO,
        flow.pr,
        operation_id="historical-ledger-only-closure",
        expected_ledger_revision=snapshot.ledger_revision,
        blocker_id=blocker.blocker_id,
        target_disposition=BlockerDisposition.VERIFIED_CORRECTION,
        evidence="independent current-head correction proof",
        transition_reason="historical ledger-only closure",
        reviewed_head_sha=flow.h2,
    )
    target = flow_env.target(flow.pr, head=flow.h2)
    before = flow_env.bridge().project(target)
    assert [diagnostic.code for diagnostic in before.diagnostics] == ["cross_store_disagreement"]
    calls = flow.model_calls

    restarted = ClosureScript(status="FIXED", scope="EXPANDED", verdict="INCONCLUSIVE")
    flow.run(closure=restarted)

    after = flow_env.reconstructed().bridge().project(target)
    assert after.complete and after.diagnostics == ()
    assert [record.accepted_state for record in after.records] == ["FIXED"]
    cycle = flow_env.cycle.snapshot(flow.pr)
    assert cycle.open_findings == () and cycle.requires_new_strong_round
    assert len(cycle.closures) == 1 and cycle.completion is None
    assert flow.model_calls == calls and flow.merge.call_count == 0
    assert restarted.calls == []


def test_nonpassing_independent_gate_blocks_merge_after_valid_bounded_closure(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from auto_coder.util.github_action import GitHubActionsStatusResult

    flow = _repaired_flow(flow_env, monkeypatch, 7309, resolve_on_approve=True)
    flow.post_ci = GitHubActionsStatusResult(success=False, in_progress=True, ids=[2])

    actions = flow.run(closure=ClosureScript(status="FIXED"))

    assert flow_env.cycle.snapshot(7309).accepted_closure is not None
    assert flow.merge.call_count == 0 and any("post-validation CI" in action for action in actions)  # the remaining gate is named, not hidden


def test_unresolved_thread_reuses_semantic_pass_until_authoritative_resolution(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7310, resolve_on_approve=False)  # the accepted thread is never confirmed resolved
    reviews_before = len(flow.reviews)
    calls_before = flow.model_calls

    with patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as stages:
        first_actions = flow.run(closure=ClosureScript(status="FIXED"))
        second_actions = flow.run(closure=ClosureScript(status="FIXED"))

        # Reopen every durable owner before the third pending entry.  Reusing the
        # in-memory Flow alone would not prove that the retained semantic result
        # survives a worker restart.
        _reconstruct_flow_stores(flow)
        restarted_actions = flow.run(closure=ClosureScript(status="FIXED"))

    snapshot = flow_env.cycle.snapshot(7310)
    assert snapshot.accepted_closure is not None and snapshot.accepted_closure.publication_status == "PENDING"
    assert snapshot.completion is None
    assert flow.merge.call_count == 0
    assert flow.model_calls == calls_before + 1, restarted_actions
    assert any("VALIDATED — THREAD RESOLUTION PENDING" in action for action in first_actions), first_actions
    assert any("VALIDATED — THREAD RESOLUTION PENDING" in action for action in second_actions), second_actions
    assert any("VALIDATED — THREAD RESOLUTION PENDING" in action for action in restarted_actions), restarted_actions
    pending_publications = flow.reviews[reviews_before:]
    assert [review["event"] for review in pending_publications].count("APPROVE") == 0
    assert sum(f"auto-coder-adversarial-validation:v11:{flow.head}" in review["body"] for review in pending_publications) == 0
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED
    closure_events = [event for event in stages.call_args_list if event.args[1] == "pr.review-thread-closure"]
    assert len(closure_events) == 4
    assert all(event.args[3].value == "blocked" for event in closure_events)
    ordinary_facts, receipt_facts, repeated_receipt_facts, restarted_receipt_facts = [event.args[4] for event in closure_events]
    assert ordinary_facts["effect"] == "accepted-ordinary-closure"
    assert ordinary_facts["unfinished"][0]["thread_id"] == flow.thread_id
    assert ordinary_facts["unfinished"][0]["phase"] == "effect-confirmation"
    unfinished = receipt_facts["unfinished"]
    assert len(unfinished) == 1
    assert unfinished[0]["thread_id"] == flow.thread_id
    assert unfinished[0]["phase"] == "marker-cleanup"
    assert unfinished[0]["reason"] == "GitHub has not confirmed the receipt's resolved outcome"
    assert repeated_receipt_facts == receipt_facts
    assert restarted_receipt_facts == receipt_facts
    assert flow.threads()[0].is_resolved is False

    flow._set_thread_resolved(flow.thread_id, True)
    final_actions = flow.run(closure=ClosureScript(status="FIXED"))

    assert flow.model_calls == calls_before + 1, final_actions
    final_publications = flow.reviews[reviews_before:]
    assert [review["event"] for review in final_publications].count("APPROVE") == 1
    assert sum(f"auto-coder-adversarial-validation:v11:{flow.head}" in review["body"] for review in final_publications) == 1
    assert flow.merge.call_count == 1
    assert flow.retained().publication == "CONFIRMED", flow.retained()

    flow.auto_status = True
    _reconstruct_flow_stores(flow)
    repeated_final = flow.run(closure=ClosureScript(status="FIXED"))
    assert flow.model_calls == calls_before + 1, repeated_final
    repeated_publications = flow.reviews[reviews_before:]
    assert [review["event"] for review in repeated_publications].count("APPROVE") == 1, repeated_final
    assert sum(f"auto-coder-adversarial-validation:v11:{flow.head}" in review["body"] for review in repeated_publications) == 1


def test_pending_semantic_pass_reassesses_changed_discussion_after_restart(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7312, resolve_on_approve=False)
    flow.production_thread_collection = True
    reviews_before = len(flow.reviews)
    flow.run(closure=ClosureScript(status="FIXED"))
    pending_calls = flow.model_calls
    _reconstruct_flow_stores(flow)

    counterexample = "A new same-scope counterexample changes the pending settlement input."
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 100, author_id=703, author_login="reviewer[bot]", body=counterexample, in_reply_to_id=flow.root_id))
    flow.model_responses = [ordinary_response(flow.thread_id, status="STILL_VALID", evidence="The current discussion still demonstrates the original invariant violation")]

    actions = flow.run(closure=ClosureScript(status="STILL_VALID"))

    assert flow.model_calls == pending_calls + 1, actions
    assert flow.merge.call_count == 0
    publications = flow.reviews[reviews_before:]
    assert [review["event"] for review in publications].count("APPROVE") == 0


def test_pending_semantic_pass_does_not_settle_from_ambiguous_thread_readback(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    flow = _repaired_flow(flow_env, monkeypatch, 7313, resolve_on_approve=False)
    reviews_before = len(flow.reviews)
    flow.run(closure=ClosureScript(status="FIXED"))
    pending_calls = flow.model_calls
    _reconstruct_flow_stores(flow)
    observed = tuple(replace(thread, comments_truncated=True) for thread in flow.threads())
    monkeypatch.setattr(flow, "threads", lambda: observed)

    actions = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)

    snapshot = flow_env.cycle.snapshot(flow.pr)
    assert snapshot.accepted_closure is not None and snapshot.accepted_closure.publication_status == "PENDING"
    assert snapshot.completion is None
    assert flow.model_calls == pending_calls, actions
    assert flow.merge.call_count == 0
    publications = flow.reviews[reviews_before:]
    assert [review["event"] for review in publications].count("APPROVE") == 0
    assert sum(f"auto-coder-adversarial-validation:v11:{flow.head}" in review["body"] for review in publications) == 0
    assert not any("Adversarial validation passed" in action for action in actions)


def test_authority_state_is_the_owning_cycle_not_a_helper_flag(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """The positive scenario above is observed through a freshly reconstructed owning store."""
    flow = _repaired_flow(flow_env, monkeypatch, 7311, resolve_on_approve=True)
    flow.run(closure=ClosureScript(status="FIXED"))

    reconstructed = PrReviewCycleRepository(REPO).snapshot(7311)
    assert reconstructed.completion is not None and reconstructed.completion.basis == "ORDINARY_CLOSURE"
    assert reconstructed.accepted_closure is not None and reconstructed.accepted_closure.source_identity


def test_base_advanced_during_the_review_refuses_the_stale_assessment(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7312)
    script = ClosureScript(status="FIXED")
    script.on_review = lambda: setattr(flow, "current_base", "d" * 40)  # the PR is retargeted while the reviewer runs; H2 is unchanged

    flow.run(closure=script)

    snapshot = flow_env.cycle.snapshot(7312)
    assert snapshot.accepted_closure is None and [item.finding_id for item in snapshot.open_findings] == ["finding-a"]
    assert not any("Ordinary closure evidence" in review["body"] for review in flow.reviews)  # no dependent publication
    assert flow.merge.call_count == 0
    sources = OrdinaryClosureEvidenceRepository(REPO).pending_for_pr(7312)
    assert sources == ()  # the stale source was rejected, not left resumable


def test_retained_unapplied_source_is_refused_when_the_base_changed_before_restart(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7313)
    outage = ClosureScript(status="FIXED")
    outage.on_review = lambda: setattr(outage, "observable", False)  # the observation fails when the evidence is applied: retained, unapplied
    flow.run(closure=outage)
    assert len(OrdinaryClosureEvidenceRepository(REPO).pending_for_pr(7313)) == 1

    flow.current_base = "e" * 40  # the base advances before the restart; the head is identical
    restarted = ClosureScript(status="FIXED")
    flow.run(closure=restarted)

    assert OrdinaryClosureEvidenceRepository(REPO).pending_for_pr(7313) == ()
    snapshot = flow_env.cycle.snapshot(7313)
    assert snapshot.accepted_closure is None and [item.finding_id for item in snapshot.open_findings] == ["finding-a"]
    assert flow.merge.call_count == 0


def test_newer_unresolved_attempt_after_certification_defers_publication_and_merge_until_authority_is_current(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    import auto_coder.pr_processor as pr_processor

    flow = _repaired_flow(flow_env, monkeypatch, 7314, resolve_on_approve=True)
    real_consume = pr_processor._consume_pending_two_tier_publication
    monkeypatch.setattr(pr_processor, "_consume_pending_two_tier_publication", lambda *_a, **_k: (False, "publication uncertain: lookup unavailable"))
    flow.run(closure=ClosureScript(status="FIXED"))
    pending = flow_env.cycle.snapshot(7314)
    assert pending.accepted_closure is not None and pending.accepted_closure.publication_status == "PENDING"  # certified; publication unconfirmed
    monkeypatch.setattr(pr_processor, "_consume_pending_two_tier_publication", real_consume)

    newer = AdversarialValidationAttemptRepository(REPO).start(7314, flow.h2)  # another participant registers attempt A+1 at the identical head
    flow.saved_status = "PASS"
    calls_before = flow.model_calls
    actions = flow.run(closure=ClosureScript(status="FIXED"))  # reconstructed processing with a saved PASS

    after = flow_env.cycle.snapshot(7314)
    assert after.accepted_closure is not None and after.accepted_closure.publication_status == "PENDING"  # retained, not acknowledged under A's authority
    assert not any("Ordinary closure evidence" in review["body"] for review in flow.reviews)
    assert flow.merge.call_count == 0 and flow.model_calls == calls_before
    assert any("ordinary-attempt authority" in action for action in actions)

    AdversarialValidationAttemptRepository(REPO).finish(newer.attempt_id, "PASS")  # the newer attempt ends clean
    actions = flow.run(closure=ClosureScript(status="FIXED"))

    assert flow_env.cycle.snapshot(7314).accepted_closure.publication_status == "ACKNOWLEDGED"
    assert len([review for review in flow.reviews if "Ordinary closure evidence" in review["body"]]) == 1
    assert flow.merge.call_count == 1, actions


@pytest.mark.parametrize("origin", ["cloud", "local"])
def test_retained_result_after_a_target_outage_completes_publication_and_threads_without_a_reviewer_or_repair(flow_env: Env, monkeypatch: pytest.MonkeyPatch, origin: str) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7315 if origin == "cloud" else 7316, origin, resolve_on_approve=True)
    handoffs_before = flow.handoffs
    outage = ClosureScript(status="FIXED")
    outage.on_review = lambda: setattr(outage, "observable", False)  # the target becomes unreadable after the combined review returns
    flow.auto_status = True  # GitHub holds whatever review this run publishes
    flow.run(closure=outage)
    pending = flow_env.cycle.snapshot(flow.pr)
    assert pending.accepted_closure is None and [item.finding_id for item in pending.open_findings] == ["finding-a"]  # retained, unapplied
    assert [review["event"] for review in flow.reviews][-1] != "APPROVE"  # the effective BLOCKED/CLOSURE_ACCEPTANCE result was published
    calls_before = flow.model_calls
    reviews_before = len(flow.reviews)

    restored = ClosureScript(status="FIXED")
    actions = flow.run(closure=restored)  # normal same-head processing; the target is observable again and the thread is still unresolved

    assert flow.model_calls == calls_before and restored.calls == [] and restored.closure_only_calls == [], actions  # no reviewer
    assert flow.handoffs == handoffs_before, actions  # no further repair request for the now-closed finding
    snapshot = flow_env.cycle.snapshot(flow.pr)
    assert snapshot.open_findings == () and snapshot.accepted_closure is not None and snapshot.accepted_closure.publication_status == "ACKNOWLEDGED"
    new_reviews = flow.reviews[reviews_before:]
    assert [review["event"] for review in new_reviews if "Ordinary closure evidence" not in review["body"]] == ["APPROVE"]  # the ordinary publication completes
    assert len([review for review in flow.reviews if "Ordinary closure evidence" in review["body"]]) == 1  # exactly one closure publication
    assert flow.merge.call_count == 1, actions  # retained thread/publication effects done: the remaining gates pass


def test_two_tier_pending_receipt_with_new_head_reenters_ordinary_closure(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7464, resolve_on_approve=False)
    original_reply = flow._reply_to_thread

    def advance_head(repository, pr_number, root_id, body):
        original_reply(repository, pr_number, root_id, body)
        flow.live_head = "d" * 40

    monkeypatch.setattr(flow, "_reply_to_thread", advance_head)
    first = flow.run(closure=ClosureScript(status="FIXED"))
    assert flow.client.resolve_review_thread.call_count == 0, first
    from auto_coder.review_thread_closure_receipt import parse_owned_receipt

    assert len(flow.thread_replies) == 1
    pending = parse_owned_receipt(flow.threads()[0], "auto-coder-controller[bot]")
    assert pending is not None and pending.phase == "PENDING" and pending.validated_head_sha == flow.h2
    monkeypatch.setattr(flow, "_reply_to_thread", original_reply)
    flow.h2 = _repair_to(flow, "newer-head")
    flow.live_head = ""
    flow.production_thread_collection = True
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 2, author_id=702, author_login="implementation-agent[bot]", body=f"Correction verified.\n{REVIEW_ADDRESSED_MARKER}", in_reply_to_id=flow.root_id))
    flow.model_responses = [ADDRESSED]
    monkeypatch.setattr(flow, "_set_thread_resolved", lambda _thread, _value: setattr(flow, "thread_resolved", True))
    calls = flow.model_calls
    second = flow.run(closure=ClosureScript(status="FIXED"))
    assert flow.model_calls == calls + 1, second
    assert flow.client.resolve_review_thread.call_count == 1, second
    assert flow.thread_resolved
    assert len([comment for comment in flow.thread_replies if "auto-coder-review-thread-closure:v1" in comment.body]) == 1
    final = parse_owned_receipt(flow.threads()[0], "auto-coder-controller[bot]")
    assert final is not None and final.phase == "RESOLVED" and final.validated_head_sha == flow.h2
    assert final.operation_key != pending.operation_key


@pytest.mark.parametrize("resolved", [False, True])
def test_changed_discussion_after_retention_never_certifies_during_recovery(flow_env: Env, monkeypatch: pytest.MonkeyPatch, resolved: bool) -> None:
    """A real retained source must pass discussion freshness before cycle acceptance."""
    flow = _repaired_flow(flow_env, monkeypatch, 7463, resolve_on_approve=False)
    flow.production_thread_collection = True
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 1, author_id=702, author_login="implementation-agent[bot]", body=f"Bounded correction.\n{REVIEW_ADDRESSED_MARKER}", in_reply_to_id=flow.root_id))
    real_apply = OrdinaryClosureEvidence.apply

    def crash(self, *_args, **_kwargs):
        raise SimulatedCrash()

    monkeypatch.setattr(OrdinaryClosureEvidence, "apply", crash)
    with pytest.raises(SimulatedCrash):
        flow.run(closure=ClosureScript(status="FIXED"))
    monkeypatch.setattr(OrdinaryClosureEvidence, "apply", real_apply)
    before = flow_env.cycle.snapshot(flow.pr)
    assert before.accepted_closure is None
    counterexample = "Retained-source recovery must observe this new same-scope counterexample."
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 2, author_id=703, author_login="reviewer[bot]", body=counterexample, in_reply_to_id=flow.root_id))
    flow.thread_resolved = resolved
    _reconstruct_flow_stores(flow)
    calls_before = flow.model_calls
    flow.model_responses = [ordinary_response(flow.thread_id, status="STILL_VALID", evidence="Current discussion still demonstrates the original invariant violation")]
    actions = flow.run(closure=ClosureScript(status="STILL_VALID"))
    after = flow_env.cycle.snapshot(flow.pr)
    assert after.accepted_closure is None, actions
    assert [item.finding_id for item in after.open_findings] == ["finding-a"]
    assert not [review for review in flow.reviews if "Ordinary closure evidence" in review["body"]]
    assert flow.client.resolve_review_thread.call_count == 0
    assert flow.merge.call_count == 0
    assert flow.model_calls == calls_before + 1, actions
    assert counterexample in flow.validation_sections[-1]


@pytest.mark.parametrize("change", ["substantive", "receipt_only"])
def test_resolved_accepted_source_rechecks_discussion_before_reuse(flow_env: Env, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    flow = _repaired_flow(flow_env, monkeypatch, 7465, resolve_on_approve=True)
    flow.production_thread_collection = True
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 1, author_id=702, author_login="implementation-agent[bot]", body=f"Bounded correction.\n{REVIEW_ADDRESSED_MARKER}", in_reply_to_id=flow.root_id))
    flow.run(closure=ClosureScript(status="FIXED"))
    assert flow.threads()[0].is_resolved
    assert flow_env.cycle.snapshot(flow.pr).accepted_closure is not None
    calls_before, resolves_before = flow.model_calls, flow.client.resolve_review_thread.call_count
    flow.merge.reset_mock()
    counterexample = "A substantive counterexample added after native resolution."
    if change == "substantive":
        flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 100, author_id=703, author_login="reviewer[bot]", body=counterexample, in_reply_to_id=flow.root_id))
    else:
        receipt = next(comment for comment in flow.thread_replies if comment.body.startswith("<!-- auto-coder-review-thread-closure:v1 -->"))
        from dataclasses import replace

        from auto_coder.review_thread_closure_receipt import format_receipt, parse_owned_receipt

        owned = parse_owned_receipt(flow.threads()[0], flow.client.get_authenticated_user_login())
        assert owned is not None
        receipt.body = format_receipt(replace(owned, rationale="Owned receipt bookkeeping only."))
    _reconstruct_flow_stores(flow)
    flow.model_responses = [ordinary_response(flow.thread_id, status="STILL_VALID", evidence="The current discussion still demonstrates the original invariant violation")]
    actions = flow.run(closure=ClosureScript(status="STILL_VALID"))
    assert flow.client.resolve_review_thread.call_count == resolves_before
    if change == "substantive":
        assert flow.model_calls == calls_before + 1, actions
        assert counterexample in flow.validation_sections[-1]
        assert flow.merge.call_count == 0
    else:
        assert flow.model_calls == calls_before, actions
        assert flow.merge.call_count == 1


def test_incomplete_discussion_cannot_certify_the_producing_ordinary_result(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    flow = _repaired_flow(flow_env, monkeypatch, 7466, resolve_on_approve=False)
    flow.production_thread_collection = True
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 1, author_id=702, author_login="implementation-agent[bot]", body=f"Bounded correction.\n{REVIEW_ADDRESSED_MARKER}", in_reply_to_id=flow.root_id))

    def truncate_after_input():
        observed = tuple(replace(thread, comments_truncated=True) for thread in flow.threads())
        monkeypatch.setattr(flow, "threads", lambda: observed)

    actions = flow.run(closure=ClosureScript(status="FIXED", on_review=truncate_after_input))
    snapshot = flow_env.cycle.snapshot(flow.pr)
    assert snapshot.accepted_closure is None, actions
    assert [finding.finding_id for finding in snapshot.open_findings] == ["finding-a"]
    assert not [review for review in flow.reviews if "Ordinary closure evidence" in review["body"]]
    assert flow.client.resolve_review_thread.call_count == 0
    assert flow.merge.call_count == 0


@pytest.mark.parametrize("pending_publication", [False, True])
@pytest.mark.parametrize("next_status", ["STILL_VALID", "ADDRESSED"])
@pytest.mark.parametrize("change", ["add", "edit", "delete", "unchanged", "receipt_only"])
def test_newer_plain_pass_does_not_replace_accepted_discussion_binding(flow_env: Env, monkeypatch: pytest.MonkeyPatch, pending_publication: bool, next_status: str, change: str) -> None:
    import auto_coder.pr_processor as processor
    from auto_coder.util.github_action import GitHubActionsStatusResult

    flow = _repaired_flow(flow_env, monkeypatch, 7467, resolve_on_approve=True)
    flow.production_thread_collection = True
    flow.auto_status = True
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 1, author_id=702, author_login="implementation-agent[bot]", body=f"Bounded correction.\n{REVIEW_ADDRESSED_MARKER}", in_reply_to_id=flow.root_id))
    previous = "The producing input contained this earlier discussion."
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 2, author_id=703, author_login="reviewer[bot]", body=previous, in_reply_to_id=flow.root_id))
    flow.post_ci = GitHubActionsStatusResult(success=False, in_progress=True, ids=[2])
    consume = processor._consume_pending_two_tier_publication
    if pending_publication:
        monkeypatch.setattr(processor, "_consume_pending_two_tier_publication", lambda *_a, **_k: (False, "publication lookup unavailable"))
    flow.run(closure=ClosureScript(status="FIXED"))
    accepted = flow_env.cycle.snapshot(flow.pr).accepted_closure
    assert accepted is not None
    assert flow.threads()[0].is_resolved
    # A real supported forced ordinary invocation B returns a clean PASS, but
    # no thread was supplied and B has no producing discussion binding.
    before_b = flow.model_calls
    flow.model_responses = [json.dumps({**json.loads(ADDRESSED), "thread_dispositions": []})]
    flow.run(force=True)
    assert flow.model_calls == before_b + 1
    assert flow_env.cycle.snapshot(flow.pr).accepted_closure.source_identity == accepted.source_identity
    latest = AdversarialValidationAttemptRepository(REPO).latest_sequence(flow.pr, flow.h2)
    source = OrdinaryClosureEvidenceRepository(REPO).inspect(accepted.source_identity).record
    assert source is not None and latest > source.attempt_sequence
    if change in {"unchanged", "receipt_only"}:
        if change == "receipt_only":
            from dataclasses import replace

            from auto_coder.review_thread_closure_receipt import format_receipt, parse_owned_receipt

            owned = parse_owned_receipt(flow.threads()[0], flow.client.get_authenticated_user_login())
            assert owned is not None
            next(comment for comment in flow.thread_replies if comment.database_id == owned.comment_id).body = format_receipt(replace(owned, rationale="Authenticated receipt-only maintenance"))
        if pending_publication:
            monkeypatch.setattr(processor, "_consume_pending_two_tier_publication", consume)
        _reconstruct_flow_stores(flow)
        flow.post_ci = GitHubActionsStatusResult(success=True, in_progress=False, ids=[2])
        flow.merge.reset_mock()
        calls_before = flow.model_calls
        resumed = flow.run(closure=ClosureScript(status="FIXED"))
        assert flow.model_calls == calls_before, resumed
        assert flow.merge.call_count == 1, resumed
        return
    counterexample = "A changed same-scope counterexample after the newer plain PASS."
    if change == "add":
        flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 100, author_id=704, author_login="reviewer[bot]", body=counterexample, in_reply_to_id=flow.root_id))
    elif change == "edit":
        next(comment for comment in flow.thread_replies if comment.body == previous).body = counterexample
    else:
        flow.thread_replies[:] = [comment for comment in flow.thread_replies if comment.body != previous]
    if pending_publication:
        monkeypatch.setattr(processor, "_consume_pending_two_tier_publication", consume)
        assert not [review for review in flow.reviews if "Ordinary closure evidence" in review["body"]]
    _reconstruct_flow_stores(flow)
    flow.post_ci = GitHubActionsStatusResult(success=True, in_progress=False, ids=[2])
    flow.merge.reset_mock()
    before_c = flow.model_calls
    flow.model_responses = [ordinary_response(flow.thread_id, status=next_status, evidence="tests/test_state.py demonstrates the independently evaluated exact concern")]

    def before_current_review():
        if pending_publication:
            assert not [review for review in flow.reviews if "Ordinary closure evidence" in review["body"]]

    actions = flow.run(closure=ClosureScript(status="STILL_VALID" if next_status == "STILL_VALID" else "FIXED", on_review=before_current_review))
    assert flow.model_calls == before_c + 1, actions
    if change == "delete":
        assert previous not in flow.validation_sections[-1]
    else:
        assert counterexample in flow.validation_sections[-1]
    if next_status == "STILL_VALID":
        assert flow.merge.call_count == 0
        if pending_publication:
            assert not [review for review in flow.reviews if "Ordinary closure evidence" in review["body"]]
    else:
        # The complete actual C binding, not B's bare PASS, must be retained
        # before A's dependent completion/publication can resume.
        current = flow.retained()
        assert current is not None and current.ordinary_correction is not None
        assert current.ordinary_correction.attempt_sequence > latest
        assert current.ordinary_correction.restore().thread_dispositions[0].discussion_evidence_digest
        if change == "add" and not pending_publication:
            from dataclasses import replace

            from auto_coder.effective_decision_application import EffectiveDecisionStore
            from auto_coder.ordinary_closure_evidence import serialize_ordinary_result

            inputs = replace(flow.gate_inputs, head_sha=flow.h2)
            original = current.ordinary_correction
            assert processor._closure_discussion_binding(REPO, flow.pr, inputs, source).attempt_id == original.attempt_id
            restored = original.restore()
            missing_binding = replace(restored, thread_dispositions=[])
            wrong_thread_scope = replace(restored, thread_dispositions=[replace(restored.thread_dispositions[0], concern_ids=("unrelated-concern",))])
            invalid = [
                replace(original, base_sha="different-base"),
                replace(original, policy_identity="different-policy"),
                replace(original, finding_set_revision=original.finding_set_revision + 1),
                replace(original, accepted_sources=()),
                replace(original, payload=serialize_ordinary_result(missing_binding)),
                replace(original, payload=serialize_ordinary_result(wrong_thread_scope)),
            ]
            store = EffectiveDecisionStore(REPO)
            try:
                for damaged in invalid:
                    store.update(flow.pr, ordinary_correction=damaged)
                    assert processor._closure_discussion_binding(REPO, flow.pr, inputs, source).attempt_sequence == source.attempt_sequence
            finally:
                store.update(flow.pr, ordinary_correction=original)
        _reconstruct_flow_stores(flow)
        calls_after_c = flow.model_calls
        resumed = flow.run(closure=ClosureScript(status="FIXED"))
        assert flow.model_calls == calls_after_c, resumed
        assert flow.merge.call_count == 1, (actions, resumed)


@pytest.mark.parametrize("replacement", ["current", "plain", "changed_discussion", "inconclusive"])
def test_missing_original_discussion_binding_recovers_only_from_independent_current_evidence(flow_env: Env, monkeypatch: pytest.MonkeyPatch, replacement: str) -> None:
    from dataclasses import replace

    from auto_coder.effective_decision_application import EffectiveDecisionStore
    from auto_coder.ordinary_closure_evidence import serialize_ordinary_result
    from auto_coder.pr_review_effects import ReviewEffectRepository

    flow = _repaired_flow(flow_env, monkeypatch, 7471, resolve_on_approve=True)
    flow.production_thread_collection = True
    flow.auto_status = True
    # Another actor has resolved this exact root before the first ordinary
    # review. Native resolution is not independently bound discussion evidence.
    flow.thread_resolved = True
    flow.model_responses = [json.dumps({**json.loads(ADDRESSED), "thread_dispositions": []})]
    first = flow.run(closure=ClosureScript(status="FIXED"))
    accepted = flow_env.cycle.snapshot(flow.pr).accepted_closure
    assert accepted is not None, first
    assert flow.merge.call_count == 0, first
    source = OrdinaryClosureEvidenceRepository(REPO).inspect(accepted.source_identity).record
    assert source is not None
    effects = ReviewEffectRepository(REPO)
    original = [item for item in json.loads(effects.storage_path.read_text())["operations"].values() if item["pr_number"] == flow.pr and item["purpose"] == "finding-thread-resolution"]
    assert len(original) == 1, first
    assert json.loads(original[0]["exact_payload"])["discussion_evidence"] == []
    assert original[0]["status"] == "UNCERTAIN"
    resolve_calls = flow.client.resolve_review_thread.call_count
    before = flow.model_calls
    disposition = "INCONCLUSIVE" if replacement == "inconclusive" else "ADDRESSED"
    flow.model_responses = [ordinary_response(flow.thread_id, status=disposition, evidence="tests/test_state.py independently evaluates the complete current root")]
    refreshed = flow.run(closure=ClosureScript(status="FIXED"))
    assert flow.model_calls == before + 1, refreshed
    retained = EffectiveDecisionStore(REPO).load(flow.pr)
    assert retained is not None and retained.ordinary_correction is not None
    assert retained.ordinary_correction.attempt_sequence > source.attempt_sequence
    assert retained.ordinary_correction.restore().thread_dispositions[0].discussion_evidence_digest
    status_before_reconciliation = effects.get(original[0]["operation_id"]).status
    store = EffectiveDecisionStore(REPO)
    if replacement == "plain":
        ordinary = retained.ordinary_correction
        store.update(flow.pr, ordinary_correction=replace(ordinary, payload=serialize_ordinary_result(replace(ordinary.restore(), thread_dispositions=[]))))
    elif replacement == "changed_discussion":
        flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 100, author_id=704, author_login="reviewer[bot]", body="A later concrete counterexample remains unreviewed", in_reply_to_id=flow.root_id))
    _reconstruct_flow_stores(flow)
    calls = flow.model_calls
    # Resume the actual immutable effect directly: no extra review or payload
    # rewrite can turn missing or changed replacement evidence into authority.
    from auto_coder.github_app_reviewer import ReviewerAppConfig
    from auto_coder.pr_processor import _consume_pending_two_tier_publication
    from tests.test_effective_decision_pr_flow import reviewer_for

    inputs = replace(flow.gate_inputs, head_sha=flow.h2)
    reviewer = reviewer_for(flow.env.tmp, monkeypatch, flow.router)
    config = ReviewerAppConfig("4765828", "client", flow.env.tmp / "reviewer.pem")
    with patch("auto_coder.pr_processor.load_reviewer_app_config", return_value=config), patch("auto_coder.pr_processor.GitHubAppReviewer", return_value=reviewer), patch("auto_coder.pr_processor._two_tier_gate_inputs", return_value=inputs):
        published, reason = _consume_pending_two_tier_publication(REPO, flow.pr, inputs, github_client=flow.client)
    assert published is (replacement == "current"), (first, refreshed, reason)
    assert flow.model_calls == calls
    after = [item for item in json.loads(ReviewEffectRepository(REPO).storage_path.read_text())["operations"].values() if item["pr_number"] == flow.pr and item["purpose"] == "finding-thread-resolution"]
    assert len(after) == 1
    assert (after[0]["operation_id"], after[0]["exact_payload"]) == (original[0]["operation_id"], original[0]["exact_payload"])
    assert after[0]["status"] == ("CONFIRMED" if replacement == "current" else status_before_reconciliation)
    if replacement == "inconclusive":
        assert flow.client.resolve_review_thread.call_count == resolve_calls
        assert status_before_reconciliation == after[0]["status"] == "UNCERTAIN"
        flow.merge.assert_not_called()


def _local_correction_before_invalid(flow_env: Env, monkeypatch: pytest.MonkeyPatch, authority: str):
    flow = _repaired_flow(flow_env, monkeypatch, 7341, resolve_on_approve=True)
    flow.auto_status = True  # GitHub returns the published review on restart.
    script = ClosureScript(status="INVALID")
    with patch.object(OrdinaryClosureEvidence, "apply", side_effect=SimulatedCrash), pytest.raises(SimulatedCrash):
        flow.run(closure=script)
    calls = flow.model_calls
    target = flow_env.target(flow.pr, head=flow.h2)
    snapshot = flow_env.ledger.get_snapshot(target.api_origin, REPO, flow.pr)
    (blocker,) = snapshot.blockers
    assert blocker.get_root_comment_ids()
    head = flow_env.head if authority == "wrong_head" else flow.h2
    attempt = "earlier-local-review"
    local = flow_env.ledger.record_transition(
        target.api_origin,
        REPO,
        flow.pr,
        operation_id="other" if authority == "unrelated" else f"closure_{blocker.blocker_id}_{head[:8]}_{attempt}",
        expected_ledger_revision=snapshot.ledger_revision,
        blocker_id=blocker.blocker_id,
        target_disposition=BlockerDisposition.VERIFIED_CORRECTION,
        evidence="Independent local correction proof",
        reviewed_head_sha=head,
        reviewed_base_sha="" if authority == "missing_base" else target.base_sha,
        review_attempt_id=attempt,
        review_observation_identity=f"closure_{blocker.blocker_id}",
    ).blockers[0]
    assert flow_env.cycle.snapshot(flow.pr).accepted_closure is None
    assert [d.code for d in flow_env.bridge().project(target).diagnostics] == ["cross_store_disagreement"]
    assert local.disposition is BlockerDisposition.VERIFIED_CORRECTION
    assert local.transitions[-1].evidence == "Independent local correction proof"
    return flow, calls, target, local


@pytest.mark.parametrize("authority", ["current", "wrong_head", "unrelated", "missing_base"])
def test_local_correction_before_invalid(flow_env: Env, monkeypatch: pytest.MonkeyPatch, authority: str) -> None:
    from auto_coder.util.github_action import GitHubActionsStatusResult

    flow, calls, target, local = _local_correction_before_invalid(flow_env, monkeypatch, authority)
    flow.post_ci = GitHubActionsStatusResult(success=False, in_progress=True, ids=[2])
    _reconstruct_flow_stores(flow)
    real_apply = OrdinaryClosureEvidence.apply
    stale_checks = []

    def check_stale_target(self, *args, **kwargs):
        outcome = real_apply(self, *args, **kwargs)
        if not stale_checks and flow.env.cycle.snapshot(flow.pr).accepted_closure:
            stale = flow.env.reconstructed().bridge().project(flow.env.target(flow.pr, head=flow.h2, policy_identity="foreign"))
            stale_checks.append([d.code for d in stale.diagnostics])
        return outcome

    with patch.object(OrdinaryClosureEvidence, "apply", check_stale_target):
        actions = flow.run(closure=ClosureScript(status="INVALID"))
    assert stale_checks == [["cross_store_disagreement", "contract_or_policy_reconciliation_required"]]
    cycle = flow.env.cycle.snapshot(flow.pr)
    assert cycle.accepted_closure and cycle.findings[0].status == "INVALID", actions
    assert flow.merge.call_count == 0
    after = flow.env.bridge().project(target)
    result = flow.env.ledger.get_snapshot(target.api_origin, REPO, flow.pr).blockers[0]
    if authority != "current":
        assert [d.code for d in after.diagnostics] == ["cross_store_disagreement"]
        assert result.transitions[: len(local.transitions)] == local.transitions
        assert result.disposition is BlockerDisposition.VERIFIED_CORRECTION
        assert all(t.to_disposition is not BlockerDisposition.AUTHORIZED_INVALIDATION for t in result.transitions)
        return
    assert after.complete, after.diagnostics
    assert cycle.accepted_closure.publication_status == "ACKNOWLEDGED"
    assert flow.threads()[0].is_resolved
    assert result.blocker_id == local.blocker_id and result.aliases == local.aliases
    assert result.transitions[:-1] == local.transitions
    assert result.transitions[-1].to_disposition is BlockerDisposition.AUTHORIZED_INVALIDATION
    assert result.transitions[-1].evidence == cycle.findings[0].disposition_evidence
    assert any("post-validation CI" in action for action in actions), actions
    reviews = list(flow.reviews)
    assert len([r for r in reviews if "Ordinary closure evidence" in r["body"]]) == 1
    _reconstruct_flow_stores(flow)
    flow.run(closure=ClosureScript(status="INVALID"))
    assert flow.env.bridge().project(target).complete
    assert flow.env.ledger.get_snapshot(target.api_origin, REPO, flow.pr).blockers[0].transitions == result.transitions
    assert flow.reviews == reviews and flow.model_calls == calls and flow.merge.call_count == 0


@pytest.mark.parametrize("held", ["publication", "thread", "ci", "admission", "none"])
def test_reconciled_invalid_merge_gates(flow_env: Env, monkeypatch: pytest.MonkeyPatch, held: str) -> None:
    import httpx

    from auto_coder.util.github_action import GitHubActionsStatusResult

    flow, calls, target, local = _local_correction_before_invalid(flow_env, monkeypatch, "current")
    real_apply = OrdinaryClosureEvidence.apply

    def stop_after_certification(self, *args, **kwargs):
        real_apply(self, *args, **kwargs)
        raise SimulatedCrash()

    _reconstruct_flow_stores(flow)
    with patch.object(OrdinaryClosureEvidence, "apply", stop_after_certification), pytest.raises(SimulatedCrash):
        flow.run(closure=ClosureScript(status="INVALID"))
    _reconstruct_flow_stores(flow)
    cycle = flow.env.cycle.snapshot(flow.pr)
    assert cycle.accepted_closure and cycle.accepted_closure.head_sha == flow.h2
    assert [(f.finding_id, f.status) for f in cycle.findings] == [("finding-a", "INVALID")]
    assert flow.env.ledger.get_snapshot(target.api_origin, REPO, flow.pr).blockers == (local,)
    assert flow.merge.call_count == 0

    assert flow.router is not None
    request = flow.router.request
    failed_posts = []

    def unavailable(method, url, **kwargs):
        payload = kwargs.get("json") or {}
        if method == "POST" and "Ordinary closure evidence" in payload.get("body", ""):
            failed_posts.append(payload["commit_id"])
            raise httpx.ConnectError("closure publication unavailable")
        return request(method, url, **kwargs)

    checks = []
    ci = flow._ci_results()

    def observe(*args, **kwargs):
        result = ci(*args, **kwargs)
        checks.append(result.success)
        # Change only the final readback, after semantic completion and publication.
        if len(checks) == 2:
            if held == "thread":
                flow.resolve_on_approve = False
                flow.thread_resolved = False
            if held == "admission":
                flow.current_base = "a" * 40
        return result

    with monkeypatch.context() as boundary:
        if held == "publication":
            boundary.setattr(flow.router, "request", unavailable)
        if held == "ci":
            boundary.setattr(flow, "post_ci", GitHubActionsStatusResult(success=False, in_progress=True, ids=[2]))
        boundary.setattr(flow, "_ci_results", lambda: observe)
        actions = flow.run(closure=ClosureScript(status="INVALID"), thread_gate_enabled=True, public_origin=True)
    after = flow.env.cycle.snapshot(flow.pr)
    blocker = flow.env.ledger.get_snapshot(target.api_origin, REPO, flow.pr).blockers[0]
    assert blocker.disposition is BlockerDisposition.AUTHORIZED_INVALIDATION, (cycle.accepted_closure, blocker.transitions[-1], actions)
    if held == "publication":
        assert all(review["event"] != "APPROVE" for review in flow.reviews)
        assert any("waiting for reconciliation evidence" in action and "publication uncertain" in action for action in actions), actions
    assert failed_posts == ([flow.h2] if held == "publication" else [])
    assert checks == ([True] if held == "publication" else [True, held != "ci"]), checks
    assert after.accepted_closure and after.accepted_closure.closure_id == cycle.accepted_closure.closure_id
    assert (after.completion is None) == (held == "publication")
    assert after.accepted_closure.publication_status == ("PENDING" if held == "publication" else "ACKNOWLEDGED"), actions
    assert flow.threads()[0].is_resolved == (held != "thread"), actions
    assert flow.merge.call_count == int(held == "none"), actions
    assert flow.model_calls == calls
    assert blocker.blocker_id == local.blocker_id and blocker.aliases == local.aliases
    assert blocker.transitions[:-1] == local.transitions
    assert blocker.transitions[-1].from_disposition is BlockerDisposition.VERIFIED_CORRECTION
    assert blocker.transitions[-1].evidence == cycle.findings[0].disposition_evidence
    reasons = {
        "publication": "publication uncertain",
        "thread": "unresolved review threads remain at the merge boundary",
        "ci": "post-validation CI refresh checks are pending",
        "admission": "required strong-audit phase COMPLETE is not complete",
        "none": "Successfully merged",
    }
    assert any(reasons[held] in action for action in actions), actions
    assert len([r for r in flow.reviews if "Ordinary closure evidence" in r["body"]]) == int(held != "publication")
    if held != "none":
        # Release just the failed external condition and resume the same closure.
        if held == "admission":
            flow.current_base = target.base_sha
        if held == "thread":
            flow.thread_resolved = True
            flow.resolve_on_approve = True
        _reconstruct_flow_stores(flow)
        resumed = flow.run(closure=ClosureScript(status="INVALID"), thread_gate_enabled=True, public_origin=True)
        assert flow.merge.call_count == 1, resumed
    assert flow.merge.call_args.kwargs["expected_head_sha"] == flow.h2
    assert flow.model_calls == calls
    assert flow.env.ledger.get_snapshot(target.api_origin, REPO, flow.pr).blockers == (blocker,)
    assert len([r for r in flow.reviews if "Ordinary closure evidence" in r["body"]]) == 1
    assert [r["event"] for r in flow.reviews].count("APPROVE") == 1


def test_newer_ordinary_pass_supersedes_invalidation_before_ledger_commit(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Overlap retained recovery with a forced changed-target renewal in another controller."""
    import multiprocessing

    from auto_coder.pr_processor import _ClosureTargetObserver

    flow, calls, target, local = _local_correction_before_invalid(flow_env, monkeypatch, "current")
    successor = _commit(flow.env.worktree, "successor")
    new_base = "d" * 40
    ctx = multiprocessing.get_context("fork")
    observed, ready, release, committed = [ctx.Event() for _ in range(4)]

    def forced_renewal():
        # Separate process so the two controller fixtures share only durable stores.
        assert observed.wait(30)
        _reconstruct_flow_stores(flow)
        _repair_to(flow, "successor")
        flow.current_base = new_base
        initial = flow.pr_data
        flow.pr_data = lambda: {**initial(), "base": {"ref": "main", "sha": new_base}}
        gate = flow.gate_inputs.gate
        original = gate.ordinary_pass

        def pause_at_pass(*args, **kwargs):
            ready.set()
            assert release.wait(30)
            original(*args, **kwargs)
            committed.set()
            raise SimulatedCrash()

        gate.ordinary_pass = pause_at_pass
        flow.model_responses = [ADDRESSED]
        with pytest.raises(SimulatedCrash):
            flow.run(closure=ClosureScript(), force=True, public_origin=True)

    observe_target = _ClosureTargetObserver.__call__

    def advance_after_observation(self):
        result = observe_target(self)
        if self._source and not observed.is_set():
            flow.live_head = flow.router.head_sha = successor
            flow.current_base = new_base
            observed.set()
            assert ready.wait(30)
        return result

    superseded = []

    def checkpoint(point):
        if point != "before_association_commit" or release.is_set():
            return
        closure = flow.env.cycle.snapshot(flow.pr).accepted_closure
        if closure:
            superseded.append(closure.closure_id)
            release.set()
            assert committed.wait(30)
            assert flow.env.cycle.snapshot(flow.pr).accepted_closure is None

    worker = ctx.Process(target=forced_renewal)
    worker.start()
    try:
        monkeypatch.setattr(_ClosureTargetObserver, "__call__", advance_after_observation)
        monkeypatch.setattr(flow.env, "bridge", lambda: Env.bridge(flow.env, checkpoint))
        flow.run(closure=ClosureScript(status="INVALID"), public_origin=True)
    finally:
        release.set()
        worker.join(35)
        if worker.is_alive():
            worker.terminate()
            worker.join()
    assert worker.exitcode == 0 and committed.is_set()
    restored = flow.env.reconstructed()
    state = restored.cycle.snapshot(flow.pr)
    assert state.accepted_closure is None and (state.ordinary_pass_head_sha, state.ordinary_pass_base_sha) == (successor, new_base)
    assert [c.head_sha for c in state.closures] == [flow.h2]
    assert superseded == [state.closures[0].closure_id]
    assert [f.status for f in state.findings] == ["INVALID"]
    assert flow.merge.call_count == 0 and flow.model_calls == calls
    blocker = restored.ledger.get_snapshot(target.api_origin, REPO, flow.pr).blockers[0]
    assert blocker.disposition is BlockerDisposition.VERIFIED_CORRECTION
    assert blocker.transitions == local.transitions


def test_pending_closure_lookup_failure_holds_approval_and_resumes(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    import auto_coder.pr_processor as processor

    flow = _repaired_flow(flow_env, monkeypatch, 7469, resolve_on_approve=True)
    flow.production_thread_collection = True
    flow.auto_status = True
    calls = flow.model_calls
    script = ClosureScript(status="FIXED")
    with patch.object(processor, "_consume_pending_two_tier_publication", side_effect=[ConnectionError("publication lookup unavailable"), (False, "still unavailable")]):
        held = flow.run(closure=script)
    accepted = flow_env.cycle.snapshot(flow.pr).accepted_closure
    assert accepted is not None and accepted.publication_status == "PENDING", held
    assert not any(review["event"] == "APPROVE" for review in flow.reviews), held
    assert any("waiting for reconciliation evidence" in action and "publication lookup unavailable" in action for action in held), held
    assert flow.model_calls == calls + 1 and flow.merge.call_count == 0
    _reconstruct_flow_stores(flow)
    resumed = flow.run(closure=script)
    current = flow.env.cycle.snapshot(flow.pr).accepted_closure
    assert current is not None and current.source_identity == accepted.source_identity and current.publication_status == "ACKNOWLEDGED", resumed
    assert flow.model_calls == calls + 1 and flow.merge.call_count == 1, resumed
    assert len([r for r in flow.reviews if "Ordinary closure evidence" in r["body"]]) == 1


def _accepted_error_pass_flow(flow_env: Env, monkeypatch: pytest.MonkeyPatch, barrier: str):
    from dataclasses import replace

    import auto_coder.pr_processor as processor
    from auto_coder.util.github_action import GitHubActionsStatusResult
    from tests.test_adversarial_validator import _demonstrated_finding_with_anchor

    flow = _repaired_flow(flow_env, monkeypatch, 7468, resolve_on_approve=True)
    flow.production_thread_collection = True
    flow.auto_status = True
    flow.post_ci = GitHubActionsStatusResult(success=False, in_progress=True, ids=[2])
    script = ClosureScript(status="FIXED")
    calls = flow.model_calls
    # Reproduce the historical producer only. Before #3255 the ordinary
    # publisher did not wait on a separate pending closure effect. Keep the
    # durable cycle and both publishers real, with no closure receipt.
    snapshot = flow_env.cycle.snapshot

    def historical_snapshot(pr_number):
        current = snapshot(pr_number)
        return replace(current, pending_effect="") if current.pending_effect == "CLOSURE_PUBLICATION" else current

    with patch.object(processor, "_consume_pending_two_tier_publication", return_value=(False, "publication lookup unavailable")), patch.object(flow_env.cycle, "snapshot", side_effect=historical_snapshot):
        flow.run(closure=script)
    assert flow.reviews[-1]["event"] == "APPROVE"
    assert flow.merge.call_count == 0
    accepted = flow_env.cycle.snapshot(flow.pr).accepted_closure
    assert accepted is not None and accepted.publication_status == "PENDING"
    source = OrdinaryClosureEvidenceRepository(REPO).inspect(accepted.source_identity).record
    assert source is not None and source.state is EvidenceState.ACCEPTED
    assert flow.model_calls == calls + 1
    clean = {**json.loads(ADDRESSED), "thread_dispositions": []}
    observation = {"requirement_id": "#2401/REQ-001", "observation_id": "obs_00000000000000000000", "scope": "restart", "outcome": "ESTABLISHED", "evidence": "Restart preserved state.", "evidence_source": "production test"}
    error = {**clean, "requirement_observations": [observation]}
    if barrier == "finding":
        finding = {**_demonstrated_finding_with_anchor(40), "requirement_id": "#2401/REQ-001"}
        error.update(result="NEEDS_FIX", findings=[finding], requirement_coverage=[{"requirement_id": "#2401/REQ-001", "status": "VIOLATED", "evidence": finding["counterexample"]}])
    flow.model_responses = [json.dumps(error)]

    def execution_error():
        raise ConnectionError("review transport unavailable")

    failed = flow.run(force=True, closure=script, on_review=execution_error if barrier == "execution" else None)
    assert flow.model_calls == calls + 2, failed
    category = "validation_execution_error" if barrier == "execution" else "requirement_observation_admission_failed"
    assert category in flow.reviews[-1]["body"], failed
    flow.model_responses = [json.dumps(clean)]
    passed = flow.run(force=True, closure=script)
    assert flow.model_calls == calls + 3, passed
    assert flow.reviews[-1]["event"] == ("COMMENT" if barrier == "finding" else "APPROVE"), passed
    assert flow.merge.call_count == 0
    assert not [r for r in flow.reviews if "Ordinary closure evidence" in r["body"]]
    _reconstruct_flow_stores(flow)
    attempts = AdversarialValidationAttemptRepository(REPO)
    state = json.loads(attempts.storage_path.read_text())
    history = [item for item in state["attempts"] if item["pr_number"] == flow.pr and item["head_sha"] == flow.h2]
    assert [item["status"] for item in history] == ["PASS", "ERROR", "PASS"]
    assert history[0]["id"] == source.attempt_id and len({item["id"] for item in history}) == 3
    return flow, script, calls, source, attempts, state, history


@pytest.mark.parametrize("barrier", ["none", "execution", "running", "later_error", "finding", "base", "strong", "unconfirmed", "status_only", "missing_error_proof", "revision", "overlap"])
def test_terminal_error_then_verified_pass_resumes_accepted_publication(flow_env: Env, monkeypatch: pytest.MonkeyPatch, barrier: str) -> None:
    import auto_coder.pr_processor as processor
    from auto_coder.pr_review_cycle import RoundProvenance
    from auto_coder.util.github_action import GitHubActionsStatusResult
    from tests.test_accepted_finding_bridge import CONTRACT, POLICY

    flow, script, calls, source, attempts, state, history = _accepted_error_pass_flow(flow_env, monkeypatch, barrier)
    if barrier == "finding":
        assert "closure_review" not in history[1]
        assert flow.env.cycle.snapshot(flow.pr).accepted_closure.publication_status == "PENDING"
        return
    if barrier in {"running", "later_error"}:
        later = attempts.start(flow.pr, flow.h2)
        if barrier == "later_error":
            attempts.finish(later.attempt_id, "ERROR")
    elif barrier == "base":
        flow.current_base = "d" * 40
    elif barrier == "strong":
        flow.env.cycle.claim_strong_audit(flow.pr, RoundProvenance(flow.h2, flow.env.base), CONTRACT, POLICY)
    elif barrier == "unconfirmed":
        flow.router.review_failure = ConnectionError("publication response lost")
    elif barrier in {"status_only", "missing_error_proof", "revision", "overlap"}:
        if barrier == "revision":
            history[2]["closure_review"]["target"]["finding_set_revision"] += 1
        elif barrier == "overlap":
            history[1]["next_sequence_at_finish"] = history[2]["sequence"] + 1
        else:
            del history[2 if barrier == "status_only" else 1]["closure_review"]
        attempts.storage_path.write_text(json.dumps(state))

    flow.post_ci = GitHubActionsStatusResult(success=True, in_progress=False, ids=[2])
    with patch.object(processor, "_record_pr_stage", wraps=_record_pr_stage) as stages:
        resumed = flow.run(closure=script)
    assert flow.model_calls == calls + 3 and script.closure_only_calls == [], resumed
    posts = [r for r in flow.reviews if "Ordinary closure evidence" in r["body"]]
    current = flow.env.cycle.snapshot(flow.pr).accepted_closure
    assert current is not None and current.source_identity == source.source_id
    if barrier not in {"none", "execution"}:
        assert flow.merge.call_count == 0 and current.publication_status == "PENDING", resumed
        assert len(posts) == int(barrier == "unconfirmed"), resumed
        return
    assert current.publication_status == "ACKNOWLEDGED", resumed
    assert len(posts) == 1 and source.attempt_id in posts[0]["body"]
    assert any(call.args[1] == "pr.two-tier-review-effect" and "confirmed authenticated ORDINARY_CLOSURE" in call.args[4]["reason"] for call in stages.call_args_list)
    assert flow.merge.call_count == 1, resumed


@pytest.mark.parametrize("change", ["intact", "missing", "duplicate", "finding", "wrong_app", "dismissed", "refused", "overlap", "unconfirmed", "policy", "wrong_category", "wrong_head", "changed_pass", "truncated", "unavailable"])
def test_historical_error_pass_requires_original_native_evidence(flow_env: Env, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    from dataclasses import replace

    from auto_coder.effective_decision_application import PUBLICATION_PENDING, EffectiveDecisionStore
    from auto_coder.util.github_action import GitHubActionsStatusResult

    flow, script, calls, source, attempts, state, history = _accepted_error_pass_flow(flow_env, monkeypatch, "none")
    for entry in history:
        entry.pop("closure_review", None)
        entry.pop("next_sequence_at_finish", None)
    reviews = flow.router.review_records
    error, approval = reviews[-2:]
    if change == "missing":
        reviews.remove(error)
    elif change == "duplicate":
        reviews.append(dict(error))
    elif change == "finding":
        error["body"] += "\n\n1 actionable finding(s) remain represented by existing review threads."
    elif change == "wrong_category":
        error["body"] = error["body"].replace("requirement_observation_admission_failed", "effective_decision_failure")
    elif change == "wrong_head":
        approval["commit_id"] = "a" * 40
    elif change == "changed_pass":
        approval["body"] = approval["body"].replace("VERIFIED: 1", "UNVERIFIED: 1")
    elif change == "truncated":
        error["body"] += "\n\n_Comment truncated by Auto-Coder; the complete response remains in the structured LLM interaction log._"
    elif change == "wrong_app":
        error["user"] = {"login": "unrelated[bot]"}
    elif change == "dismissed":
        approval["state"] = "DISMISSED"
    elif change == "refused":
        history[1]["status"] = "NEEDS_FIX"
    elif change == "overlap":
        history[1]["finished_at"] = history[2]["started_at"] + 1
    elif change in {"policy", "unconfirmed"}:
        store = EffectiveDecisionStore(REPO)
        ordinary = store.load(flow.pr).ordinary_correction
        if change == "policy":
            store.update(flow.pr, ordinary_correction=replace(ordinary, policy_identity="other-policy"))
        else:
            store.update(flow.pr, publication=PUBLICATION_PENDING)
    attempts.storage_path.write_text(json.dumps(state))
    before = attempts.storage_path.read_bytes()

    def read_native_reviews(repository, pr_number, *, require_complete=False):
        assert (repository, pr_number, require_complete) == (REPO, flow.pr, True)
        if change == "unavailable":
            raise ConnectionError("incomplete native review listing")
        return list(reviews)

    flow.client.get_pr_reviews_strict.side_effect = read_native_reviews
    _reconstruct_flow_stores(flow)
    flow.post_ci = GitHubActionsStatusResult(success=True, in_progress=False, ids=[2])
    resumed = flow.run(closure=script)
    current = flow.env.cycle.snapshot(flow.pr).accepted_closure
    assert current.source_identity == source.source_id
    assert attempts.storage_path.read_bytes() == before
    assert flow.model_calls == calls + 3 and not script.closure_only_calls, resumed
    posts = [r for r in flow.reviews if "Ordinary closure evidence" in r["body"]]
    if change == "intact":
        assert current.publication_status == "ACKNOWLEDGED", resumed
        assert len(posts) == 1 and source.attempt_id in posts[0]["body"]
        assert flow.merge.call_count == 1, resumed
    else:
        assert current.publication_status == "PENDING" and posts == [], resumed
        assert flow.merge.call_count == 0


@pytest.mark.parametrize("change", ["intact", "two_passes", "missing_row", "missing_old", "missing_new", "finding", "coverage", "target", "missing_binding", "overlap", "unfinished", "later_error", "refusal", "race", "stale_head", "lost_ack"])
def test_mixed_legacy_pair_followed_by_current_approval(flow_env: Env, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    from auto_coder.util.github_action import GitHubActionsStatusResult

    flow, script, calls, source, attempts, state, history = _accepted_error_pass_flow(flow_env, monkeypatch, "none")
    for row in history:
        row.pop("closure_review", None)
        row.pop("next_sequence_at_finish", None)
    attempts.storage_path.write_text(json.dumps(state))
    reviews = flow.router.review_records
    old = reviews[-1]
    count = 2 if change == "two_passes" else 1
    for _ in range(count):
        flow.model_responses = [json.dumps({**json.loads(ADDRESSED), "summary": "Independent successor approval.", "thread_dispositions": []})]
        flow.run(force=True, closure=script)
        assert reviews[-1]["state"] == "APPROVED"
    assert flow.model_calls == calls + 3 + count
    state = json.loads(attempts.storage_path.read_text())
    later = [row for row in state["attempts"] if row["sequence"] > source.attempt_sequence]
    assert [row["status"] for row in later] == ["ERROR", "PASS"] + ["PASS"] * count
    modern = later[2]
    assert modern["closure_review"]["id"] == modern["id"]
    assert modern["next_sequence_at_finish"] == modern["sequence"] + 1
    if change == "missing_row":
        state["attempts"].remove(later[0])
    elif change == "missing_old":
        reviews.remove(old)
    elif change == "missing_new":
        reviews.pop()
    elif change == "finding":
        old["body"] += "\n\n1 actionable finding(s) remain represented by existing review threads."
    elif change == "coverage":
        old["body"] = old["body"].replace("VERIFIED: 1", "UNVERIFIED: 1")
    elif change == "target":
        modern["closure_review"]["target"]["base_sha"] = "d" * 40
    elif change == "missing_binding":
        del modern["closure_review"]
    elif change == "overlap":
        modern["started_at"] = later[1]["finished_at"] - 1
    elif change == "unfinished":
        del modern["next_sequence_at_finish"]
    elif change == "refusal":
        later[1]["status"] = "NEEDS_FIX"
    elif change == "stale_head":
        flow.live_head = "e" * 40
    elif change == "lost_ack":
        flow.router.review_failure = ConnectionError("publication response lost")
    attempts.storage_path.write_text(json.dumps(state))
    if change == "later_error":
        attempts.finish(attempts.start(flow.pr, flow.h2).attempt_id, "ERROR")
    raced = False

    def observe(repository, pr_number, *, require_complete=False):
        nonlocal raced
        assert (repository, pr_number, require_complete) == (REPO, flow.pr, True)
        if change == "race" and not raced:
            raced = True
            attempts.start(flow.pr, flow.h2)
        return list(reviews)

    flow.client.get_pr_reviews_strict.side_effect = observe
    _reconstruct_flow_stores(flow)
    flow.post_ci = GitHubActionsStatusResult(success=True, in_progress=False, ids=[2])
    resumed = flow.run(closure=script)
    current = flow.env.cycle.snapshot(flow.pr).accepted_closure
    assert current.source_identity == source.source_id
    assert flow.model_calls == calls + 3 + count and not script.closure_only_calls, resumed
    assert raced == (change == "race")
    posts = [r for r in flow.reviews if "Ordinary closure evidence" in r["body"]]
    if change in {"intact", "two_passes"}:
        assert current.publication_status == "ACKNOWLEDGED", resumed
        assert len(posts) == 1 and source.attempt_id in posts[0]["body"]
        assert flow.merge.call_count == 1, resumed
        assert json.loads(attempts.storage_path.read_text()) == state
    else:
        assert current.publication_status == "PENDING" and len(posts) == int(change == "lost_ack"), resumed
        assert flow.merge.call_count == 0


def test_recovered_closure_reconciles_lost_response_once_across_restart(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from auto_coder.pr_review_effects import ReviewEffectRepository
    from auto_coder.util.github_action import GitHubActionsStatusResult

    flow, script, calls, source, *_ = _accepted_error_pass_flow(flow_env, monkeypatch, "none")
    request = flow.router.request

    def lose_response(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if method == "POST" and "Ordinary closure evidence" in kwargs.get("json", {}).get("body", ""):
            raise ConnectionError("lost response after native acceptance")
        return response

    flow.post_ci = GitHubActionsStatusResult(success=True, in_progress=False, ids=[2])
    with patch.object(flow.router, "request", side_effect=lose_response):
        pending = flow.run(closure=script)
    assert flow.merge.call_count == 0, pending
    assert flow.env.cycle.snapshot(flow.pr).accepted_closure.publication_status == "PENDING"
    effects = json.loads(ReviewEffectRepository(REPO).storage_path.read_text())["operations"]
    (operation,) = [op for op in effects.values() if op["mode"] == "ORDINARY_CLOSURE" and op["purpose"] == "review-publication"]
    assert operation["status"] == "UNCERTAIN" and not operation["receipt"]
    (native,) = [r for r in flow.router.review_records if "Ordinary closure evidence" in r["body"]]
    assert source.attempt_id in native["body"]

    _reconstruct_flow_stores(flow)
    # A confirmed publication alone cannot bypass the post-validation CI gate.
    flow.post_ci = GitHubActionsStatusResult(success=False, in_progress=True, ids=[2])
    reconciled = flow.run(closure=script)
    settled = ReviewEffectRepository(REPO).get(operation["operation_id"])
    assert settled.status == "CONFIRMED" and settled.receipt == str(native["id"]), reconciled
    assert flow.env.cycle.snapshot(flow.pr).accepted_closure.publication_status == "ACKNOWLEDGED"
    assert flow.merge.call_count == 0 and any("post-validation CI" in action for action in reconciled)

    _reconstruct_flow_stores(flow)
    flow.post_ci = GitHubActionsStatusResult(success=True, in_progress=False, ids=[2])
    resumed = flow.run(closure=script)
    assert flow.merge.call_count == 1, resumed
    assert flow.model_calls == calls + 3 and not script.closure_only_calls
    assert [r["body"] for r in flow.reviews if "Ordinary closure evidence" in r["body"]] == [native["body"]]
    assert ReviewEffectRepository(REPO).get(operation["operation_id"]) == settled


def test_recovered_closure_rechecks_attempt_after_post_validation_ci(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow, script, calls, source, attempts, *_ = _accepted_error_pass_flow(flow_env, monkeypatch, "none")
    flow.post_ci = None
    read_ci = flow._ci_results()

    def start_during_ci(*args, **kwargs):
        result = read_ci(*args, **kwargs)
        if flow.env.cycle.snapshot(flow.pr).accepted_closure.publication_status == "ACKNOWLEDGED":
            attempts.start(flow.pr, flow.h2)
        return result

    monkeypatch.setattr(flow, "_ci_results", lambda: start_during_ci)
    resumed = flow.run(closure=script)
    assert attempts.latest_sequence(flow.pr, flow.h2) == source.attempt_sequence + 3
    assert flow.merge.call_count == 0, resumed
    assert flow.model_calls == calls + 3 and not script.closure_only_calls


def test_recovered_closure_rechecks_attempt_before_send(flow_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    flow, script, calls, source, attempts, *_ = _accepted_error_pass_flow(flow_env, monkeypatch, "none")
    request = flow.router.request

    def start_during_head_read(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if method == "GET" and url.endswith(f"/pulls/{flow.pr}"):
            attempts.start(flow.pr, flow.h2)
        return response

    with patch.object(flow.router, "request", side_effect=start_during_head_read):
        resumed = flow.run(closure=script)
    assert attempts.latest_sequence(flow.pr, flow.h2) == source.attempt_sequence + 3
    assert not [r for r in flow.reviews if "Ordinary closure evidence" in r["body"]], resumed
    assert flow.env.cycle.snapshot(flow.pr).accepted_closure.publication_status == "PENDING"
    assert flow.merge.call_count == 0 and flow.model_calls == calls + 3
