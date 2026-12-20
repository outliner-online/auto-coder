"""Recovery of a completed discussion review whose producing binding was lost."""

import json
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.deferred_pr_validation import DeferredPRValidationStore
from auto_coder.effective_decision_application import EffectiveDecisionStore
from auto_coder.pr_processor import _invalidate_retained_discussion_authority
from auto_coder.pr_review_effects import ReviewEffectRepository
from tests.test_accepted_finding_bridge import REPO, env  # noqa: F401
from tests.test_deferred_pr_validation import HeadEndpoint, _outage, clock  # noqa: F401
from tests.test_effective_decision_pr_flow import ClosureScript, SimulatedCrash, _reconstruct_flow_stores, flow_env, ordinary_response  # noqa: F401
from tests.test_single_review_ordinary_closure_flow import ADDRESSED, _repaired_flow


def _pending_with_successor(flow_env, monkeypatch):
    """Retain the historical interrupted effect through real production stores."""
    flow = _repaired_flow(flow_env, monkeypatch, 7480, resolve_on_approve=True)
    flow.production_thread_collection = True
    flow.auto_status = True
    flow.thread_resolved = True
    flow.model_responses = [json.dumps({**json.loads(ADDRESSED), "thread_dispositions": []})]
    first = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    accepted = flow.env.cycle.snapshot(flow.pr).accepted_closure
    assert accepted is not None and accepted.publication_status == "PENDING", first
    effects = ReviewEffectRepository(REPO)
    operations = [item for item in json.loads(effects.storage_path.read_text())["operations"].values() if item["pr_number"] == flow.pr and item["purpose"] == "finding-thread-resolution"]
    assert len(operations) == 1 and operations[0]["status"] == "UNCERTAIN", first
    assert json.loads(operations[0]["exact_payload"])["discussion_evidence"] == []
    retained_after_withholding = flow.retained()
    assert retained_after_withholding.discussion_revalidation_thread_ids == [flow.thread_id], (first, retained_after_withholding)
    # The earlier correction was invalidated at repair-head admission.
    # An omitted disposition cannot restore its discussion authority.
    assert retained_after_withholding.discussion_revalidation_preserves_authority is False

    flow.model_responses = [ordinary_response(flow.thread_id, status="ADDRESSED", evidence="tests/test_state.py independently evaluates the complete current root")]
    with patch("auto_coder.pr_processor._consume_pending_two_tier_publication", return_value=(False, "retained effect awaits reconciliation")):
        second = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    retained = flow.retained()
    assert retained is not None and retained.status == "PASS" and retained.publication == "CONFIRMED", second
    assert retained.ordinary_correction is not None
    assert len([key for key in retained.reconciliation_attempts if key.startswith("discussion-revalidation-v1:")]) == 1, second
    return flow, operations[0]


def _completed_review_without_binding(flow_env, monkeypatch):
    flow, operation = _pending_with_successor(flow_env, monkeypatch)
    # The historical transport invalidated the later successful binding while
    # trying to consume the immutable effect with its empty original digest.
    _invalidate_retained_discussion_authority(REPO, flow.pr, [flow.thread_id])
    retained = flow.retained()
    assert retained.ordinary_correction is None
    assert retained.discussion_revalidation_thread_ids == [flow.thread_id]
    _reconstruct_flow_stores(flow)
    return flow, operation


def test_completed_discussion_review_recovers_binding_and_original_effect_once(flow_env, monkeypatch):
    flow, original_effect = _completed_review_without_binding(flow_env, monkeypatch)
    calls, reviews, handoffs = flow.model_calls, len(flow.reviews), flow.handoffs
    flow.model_responses = [ordinary_response(flow.thread_id, status="ADDRESSED", evidence="tests/test_state.py independently evaluates the complete current root")]

    def assert_reserved_before_review():
        keys = [key for key in flow.retained().reconciliation_attempts if key.startswith("discussion-binding-recovery-v1:")]
        assert len(keys) == 1

    with patch("auto_coder.pr_processor._record_pr_stage") as stages:
        recovered = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True, on_review=assert_reserved_before_review)
    assert flow.model_calls == calls + 1, recovered
    recovered_publications = flow.reviews[reviews:]
    assert [review["event"] for review in recovered_publications].count("APPROVE") == 1
    assert sum("Auto-Coder adversarial validation: PASS" in review["body"] for review in recovered_publications) == 1
    admissions = [call.args for call in stages.call_args_list if call.args[4].get("effect") == "saved-discussion-binding-recovery"]
    assert len(admissions) == 1
    admission = admissions[0]
    assert admission[1] == "pr.adversarial-validation" and admission[3].value == "deferred"
    assert admission[4]["thread_ids"] == [flow.thread_id]
    assert admission[4]["examined_head"] == flow.head and admission[4]["requires_reassessment"] is True
    _reconstruct_flow_stores(flow)
    flow.model_responses = []
    with patch("auto_coder.pr_processor._record_pr_stage") as stages:
        resumed = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    assert not [call for call in stages.call_args_list if call.args[4].get("effect") == "saved-discussion-binding-recovery"]
    assert flow.model_calls == calls + 1, resumed
    assert flow.handoffs == handoffs
    assert len(flow.reviews) == reviews + 1
    assert flow.merge.call_count == 1, (recovered, resumed)
    retained = EffectiveDecisionStore(REPO).load(flow.pr)
    assert retained is not None and retained.ordinary_correction is not None
    assert retained.discussion_revalidation_thread_ids == []
    effect = ReviewEffectRepository(REPO).get(original_effect["operation_id"])
    assert effect.status == "CONFIRMED"
    assert effect.exact_payload == original_effect["exact_payload"]
    assert flow.env.cycle.snapshot(flow.pr).accepted_closure.publication_status == "ACKNOWLEDGED"


@pytest.mark.parametrize("defect", ["unconfirmed_publication", "wrong_head", "wrong_base", "wrong_epoch", "unknown_attempt", "unfinished_attempt", "newer_attempt", "unpublished_attempt"])
def test_binding_recovery_requires_current_completed_published_attempt(flow_env, monkeypatch, defect):
    flow, original_effect = _completed_review_without_binding(flow_env, monkeypatch)
    store = EffectiveDecisionStore(REPO)
    retained = store.load(flow.pr)
    attempts = AdversarialValidationAttemptRepository(REPO)
    if defect == "unconfirmed_publication":
        store.update(flow.pr, publication="PENDING")
    elif defect == "wrong_head":
        store.update(flow.pr, head_sha="different-head")
    elif defect == "wrong_base":
        store.update(flow.pr, base_sha="different-base")
    elif defect == "wrong_epoch":
        store.update(flow.pr, reopen_epoch=retained.reopen_epoch + 1)
    elif defect == "unknown_attempt":
        store.update(flow.pr, attempt_id="unknown-attempt")
    elif defect == "unfinished_attempt":
        attempts.finish(retained.attempt_id, "IN_PROGRESS")
    elif defect == "newer_attempt":
        attempts.start(flow.pr, flow.head)
    else:
        saved = json.loads(attempts.storage_path.read_text())
        next(item for item in saved["attempts"] if item["id"] == retained.attempt_id).pop("published")
        attempts.storage_path.write_text(json.dumps(saved))
    calls, reviews, handoffs = flow.model_calls, len(flow.reviews), flow.handoffs
    flow.model_responses = []
    refused = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    assert flow.model_calls == calls, refused
    assert len(flow.reviews) == reviews and flow.handoffs == handoffs
    flow.merge.assert_not_called()
    assert ReviewEffectRepository(REPO).get(original_effect["operation_id"]).status == "UNCERTAIN"


@pytest.mark.parametrize("observation", ["truncated", "missing"])
def test_binding_recovery_requires_complete_current_discussion(flow_env, monkeypatch, observation):
    flow, original_effect = _completed_review_without_binding(flow_env, monkeypatch)
    original_threads = flow.threads
    monkeypatch.setattr(flow, "threads", lambda: tuple(replace(thread, comments_truncated=True) for thread in original_threads()) if observation == "truncated" else ())
    calls, reviews, handoffs = flow.model_calls, len(flow.reviews), flow.handoffs
    flow.model_responses = []
    refused = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    assert flow.model_calls == calls, refused
    assert len(flow.reviews) == reviews and flow.handoffs == handoffs
    flow.merge.assert_not_called()
    assert ReviewEffectRepository(REPO).get(original_effect["operation_id"]).status == "UNCERTAIN"


@pytest.mark.parametrize("result", ["inconclusive", "omitted", "error", "interrupted"])
def test_unsuccessful_binding_recovery_cannot_repeat_for_unchanged_input(flow_env, monkeypatch, result):
    flow, original_effect = _completed_review_without_binding(flow_env, monkeypatch)
    calls, handoffs = flow.model_calls, flow.handoffs
    reviews_before = len(flow.reviews)
    raw = json.loads(ordinary_response(flow.thread_id, status="INCONCLUSIVE", evidence="The supplied execution does not establish the exact invariant"))
    if result == "omitted":
        raw["thread_dispositions"] = []
    elif result == "error":
        raw = {"result": "ERROR", "summary": "The independent reviewer could not complete the examination."}
    flow.model_responses = [json.dumps(raw)]
    if result == "interrupted":

        def crash():
            raise SimulatedCrash()

        with pytest.raises(SimulatedCrash):
            flow.run(closure=ClosureScript(status="FIXED"), public_origin=True, on_review=crash)
    else:
        first = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
        assert flow.model_calls == calls + 1, first
        publications = flow.reviews[reviews_before:]
        assert [review["event"] for review in publications].count("APPROVE") == 0
        assert not any("Auto-Coder adversarial validation: PASS" in review["body"] for review in publications)
    _reconstruct_flow_stores(flow)
    flow.model_responses = []
    reviews = len(flow.reviews)
    for _ in range(2):
        again = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
        assert flow.model_calls == calls + 1, again
        assert len(flow.reviews) == reviews
    assert flow.handoffs == handoffs
    flow.merge.assert_not_called()
    publications = flow.reviews[reviews_before:]
    assert [review["event"] for review in publications].count("APPROVE") == 0
    assert not any("Auto-Coder adversarial validation: PASS" in review["body"] for review in publications)
    assert ReviewEffectRepository(REPO).get(original_effect["operation_id"]).status == "UNCERTAIN"


def test_later_completed_attempt_does_not_renew_spent_binding_recovery(flow_env, monkeypatch):
    flow, original_effect = _completed_review_without_binding(flow_env, monkeypatch)
    calls = flow.model_calls
    flow.model_responses = [ordinary_response(flow.thread_id, status="INCONCLUSIVE", evidence="The exact concern could not be independently established")]
    first = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    assert flow.model_calls == calls + 1, first
    attempts = AdversarialValidationAttemptRepository(REPO)
    later = attempts.start(flow.pr, flow.head)
    attempts.finish(later.attempt_id, "PASS")
    attempts.mark_published(later.attempt_id)
    EffectiveDecisionStore(REPO).update(flow.pr, status="PASS", publication="CONFIRMED", ordinary_correction=None, next_action="NONE", attempt_id=later.attempt_id, attempt_sequence=later.sequence, discussion_revalidation_thread_ids=[flow.thread_id])
    _reconstruct_flow_stores(flow)
    flow.model_responses = []
    again = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    assert flow.model_calls == calls + 1, again
    assert len([key for key in flow.retained().reconciliation_attempts if key.startswith("discussion-binding-recovery-v1:")]) == 1
    flow.merge.assert_not_called()
    assert ReviewEffectRepository(REPO).get(original_effect["operation_id"]).status == "UNCERTAIN"


@pytest.mark.parametrize("unavailable", [False, True])
def test_resumed_closure_consumes_first_published_binding(flow_env, monkeypatch, unavailable):
    from auto_coder.pr_processor import _GitHubClosureThreadTransport
    from auto_coder.util.gh_cache import ReviewThreadComment

    flow = _repaired_flow(flow_env, monkeypatch, 7489, resolve_on_approve=True)
    flow.production_thread_collection = True
    flow.auto_status = True
    flow.thread_resolved = True
    flow.model_responses = [json.dumps({**json.loads(ADDRESSED), "thread_dispositions": []})]
    first = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    effects = ReviewEffectRepository(REPO)
    (original,) = [item for item in json.loads(effects.storage_path.read_text())["operations"].values() if item["purpose"] == "finding-thread-resolution"]
    assert original["status"] == "UNCERTAIN", first
    calls = flow.model_calls
    flow.model_responses = [ADDRESSED]
    assert json.loads(original["exact_payload"])["discussion_evidence"] == []
    flow.merge.assert_not_called()
    with monkeypatch.context() as outage:
        if unavailable:
            check = _GitHubClosureThreadTransport._discussion_is_current

            def incomplete_read(transport):
                with patch.object(flow, "threads", return_value=tuple(replace(thread, comments_truncated=True) for thread in flow.threads())):
                    return check(transport)

            outage.setattr(_GitHubClosureThreadTransport, "_discussion_is_current", incomplete_read)
        second = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    if unavailable:
        assert effects.get(original["operation_id"]).status == "UNCERTAIN"
        flow.merge.assert_not_called()
    assert flow.model_calls == calls + 1, second
    assert flow.retained().ordinary_correction is not None, second
    _reconstruct_flow_stores(flow)
    resumed = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    assert flow.model_calls == calls + 1, resumed
    assert flow.merge.call_count == 1, (first, second, resumed, flow.retained())
    confirmed = effects.get(original["operation_id"])
    assert confirmed.status == "CONFIRMED"
    assert confirmed.exact_payload == original["exact_payload"]
    assert len([item for item in json.loads(effects.storage_path.read_text())["operations"].values() if item["purpose"] == "finding-thread-resolution"]) == 1

    # A replacement remains a live dependency even when the immutable
    # producing closure lists no discussions at all.
    flow.merge.reset_mock()
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 300, author_login="human", body="Revisit the race", in_reply_to_id=flow.root_id))
    flow.model_responses = [ordinary_response(flow.thread_id, status="STILL_VALID")]
    _reconstruct_flow_stores(flow)
    changed = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    assert flow.model_calls == calls + 2, changed
    assert "Revisit the race" in flow.validation_sections[-1]
    flow.merge.assert_not_called()


@pytest.mark.parametrize("change", ["unchanged", "edit", "reply", "head", "base", "contract", "policy", "incomplete", "reopened"])
def test_first_closure_binds_resolved_strong_discussion(flow_env, monkeypatch, change):
    from auto_coder.pr_processor import _record_pr_stage
    from auto_coder.review_thread_closure_receipt import ClosureReceipt, format_receipt
    from auto_coder.util.gh_cache import ReviewThreadComment
    from auto_coder.util.github_action import GitHubActionsStatusResult
    from tests.test_effective_decision_pr_flow import CONTROLLER_LOGIN, _repair_to, make_flow

    flow = make_flow(flow_env, monkeypatch, 7490, "cloud", saved_status=None, resolve_on_approve=True)

    additional = ("finding-b", "finding-c")
    flow.accept_finding(additional_resolved=additional)
    _repair_to(flow, "repair-head")
    flow.production_thread_collection = True
    flow.auto_status = True
    flow.thread_resolved = True
    for thread in flow.threads():
        root = thread.comments[0].database_id
        receipt = ClosureReceipt(repository=REPO, pr_number=flow.pr, thread_id=thread.id, root_comment_database_id=root, operation_key=f"{root:064x}", validated_head_sha=flow.head, phase="RESOLVED", rationale="Earlier settlement", evidence="Verified the correction")
        replies = flow.thread_replies if thread.id == flow.thread_id else thread.comments
        replies.append(ReviewThreadComment(database_id=root + 100, author_login=CONTROLLER_LOGIN, body=format_receipt(receipt), in_reply_to_id=root))
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 200, author_login="human", body="Original evidence", in_reply_to_id=flow.root_id))
    ids = {thread.id for thread in flow.threads()}
    assert len(ids) == 3
    response = json.loads(ADDRESSED)
    response["thread_dispositions"] = [dict(response["thread_dispositions"][0], thread_id=name) for name in sorted(ids)]
    flow.model_responses = [json.dumps(response)]
    flow.post_ci = GitHubActionsStatusResult(success=False, in_progress=True, ids=[2])
    script = ClosureScript(additional_finding_ids=additional)

    with patch("auto_coder.pr_processor._record_pr_stage", wraps=_record_pr_stage) as stages:
        first = flow.run(closure=script, public_origin=True)
    events = [call.args for call in stages.call_args_list if call.args[1] == "pr.review-thread-closure" and call.args[4].get("effect") == "accepted-ordinary-closure"]
    assert len(events) == 1, first
    assert events[0][3].value == "completed"
    assert events[0][4] == {"confirmed_count": 3, "unfinished_count": 0, "unfinished": [], "examined_head": flow.head, "effect": "accepted-ordinary-closure"}
    assert all(name in flow.validation_sections[-1] for name in ids), first
    assert flow.model_calls == 1
    flow.merge.assert_not_called()
    effects = ReviewEffectRepository(REPO)

    def resolutions():
        return {item["operation_id"]: item["exact_payload"] for item in json.loads(effects.storage_path.read_text())["operations"].values() if item["purpose"] == "finding-thread-resolution"}

    original = resolutions()
    assert len(original) == 3, first
    for payload in original.values():
        assert {name for name, digest in json.loads(payload)["discussion_evidence"] if digest} == ids
    reviews = len(flow.reviews)
    _reconstruct_flow_stores(flow)
    flow.post_ci = None
    flow.model_responses = [ordinary_response(flow.thread_id, status="STILL_VALID")]
    if change == "edit":
        flow.thread_replies[-1].body = "New counterexample"
    elif change == "reply":
        flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 201, author_login="human", body="New counterexample", in_reply_to_id=flow.root_id))
    elif change == "reopened":
        flow.thread_resolved = False
        flow.resolve_on_approve = False
    elif change == "head":
        _repair_to(flow, "next-head")
    elif change == "base":
        flow.current_base = "e" * 40
        original_data = flow.pr_data
        monkeypatch.setattr(flow, "pr_data", lambda: {**original_data(), "base": {"ref": "main", "sha": flow.current_base}})
    elif change in {"contract", "policy"}:
        from tests import test_effective_decision_pr_flow as boundary

        if change == "contract":
            monkeypatch.setattr(boundary, "CONTRACT", replace(boundary.CONTRACT, requirements_text="A new requirement"))
        else:
            monkeypatch.setattr(boundary, "POLICY", replace(boundary.POLICY, protocol_version="changed"))
    elif change == "incomplete":
        flow.extra_threads = tuple(replace(thread, comments_truncated=True) for thread in flow.extra_threads)
    resumed = flow.run(closure=script, public_origin=True)
    if change != "unchanged":
        flow.merge.assert_not_called()
        if change in {"edit", "reply"}:
            assert flow.model_calls == 2, resumed
            assert "New counterexample" in flow.validation_sections[-1]
        if change == "incomplete":
            assert flow.model_calls == 1
        return
    assert flow.model_calls == 1, resumed
    assert flow.merge.call_count == 1, resumed
    assert len(flow.reviews) == reviews
    assert resolutions() == original
    assert all(effects.get(operation_id).status == "CONFIRMED" for operation_id in original)
    flow.client.reply_to_review_thread.assert_not_called()
    flow.client.update_review_thread_comment.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()


@pytest.mark.parametrize("change", ["same", "reply", "missing", "outage", "provenance", "base", "policy", "contract", "head"])
def test_verified_root_settlement(flow_env, monkeypatch, change):
    from auto_coder.pr_processor import _GitHubClosureThreadTransport
    from auto_coder.util.gh_cache import ReviewThreadComment
    from tests.test_effective_decision_pr_flow import BlockerDisposition, _repair_to, make_flow

    flow = make_flow(flow_env, monkeypatch, 7491, "local", saved_status=None, resolve_on_approve=True)
    flow.accept_finding()
    _repair_to(flow, "repair-head")
    snapshot = flow_env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    flow_env.ledger.record_transition("https://api.github.com", REPO, flow.pr, "local-verification", snapshot.ledger_revision, snapshot.blockers[0].blocker_id, BlockerDisposition.VERIFIED_CORRECTION, "Independent local verifier accepted this exact correction", reviewed_head_sha=flow.head)
    flow.production_thread_collection = flow.auto_status = True
    flow.thread_resolved = True
    flow.model_responses = [ADDRESSED if change != "missing" else json.dumps({**json.loads(ADDRESSED), "thread_dispositions": []})]
    with monkeypatch.context() as outage:
        if change != "missing":
            outage.setattr(_GitHubClosureThreadTransport, "_discussion_is_current", Mock(side_effect=ValueError("readback unavailable")))
        first = flow.run(closure=ClosureScript(), public_origin=True)
    assert flow.thread_id in flow.validation_sections[-1], first
    assert flow.model_calls == 1
    assert [v["event"] for v in flow.reviews] == ["COMMENT"], first
    flow.merge.assert_not_called()
    assert flow_env.cycle.snapshot(flow.pr).accepted_closure.publication_status == "PENDING"
    retained = flow.retained()
    attempt = retained.ordinary_correction.attempt_id
    if change == "missing":
        assert retained.discussion_revalidation_thread_ids == [flow.thread_id]
        return
    assert EffectiveDecisionStore(REPO).add_pending_discussion_markers(flow.retained(), [flow.thread_id])
    _reconstruct_flow_stores(flow)
    if change == "reply":
        flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 201, author_login="human", body="New counterexample", in_reply_to_id=flow.root_id))
        flow.model_responses = [ordinary_response(flow.thread_id, status="STILL_VALID")]
    if change in {"base", "policy", "contract", "head", "provenance"}:
        from tests import test_effective_decision_pr_flow as boundary

        if change == "provenance":
            monkeypatch.setattr(AdversarialValidationAttemptRepository, "get", lambda self, attempt_id: None)
        elif change == "base":
            flow.current_base = "f" * 40
            original = flow.pr_data
            monkeypatch.setattr(flow, "pr_data", lambda: {**original(), "base": {"ref": "main", "sha": flow.current_base}})
        elif change == "contract":
            monkeypatch.setattr(boundary, "CONTRACT", replace(boundary.CONTRACT, requirements_text="Changed acceptance condition"))
        elif change == "policy":
            monkeypatch.setattr(boundary, "POLICY", replace(boundary.POLICY, protocol_version="changed"))
        else:
            _repair_to(flow, "new-repair")
        flow.model_responses = [ordinary_response(flow.thread_id, status="STILL_VALID")]
        flow.run(closure=ClosureScript(), public_origin=True)
        flow.merge.assert_not_called()
        assert "APPROVE" not in [v["event"] for v in flow.reviews]
        flow.client.resolve_review_thread.assert_not_called()
        if change == "provenance":
            assert flow.model_calls == 1
        return
    if change == "outage":
        with patch.object(flow, "threads", return_value=tuple(replace(thread, comments_truncated=True) for thread in flow.threads())):
            flow.run(closure=ClosureScript(), public_origin=True)
        assert flow.model_calls == 1
        assert [v["event"] for v in flow.reviews] == ["COMMENT"]
        flow.merge.assert_not_called()
        _reconstruct_flow_stores(flow)
    resumed = flow.run(closure=ClosureScript(), public_origin=True)
    if change == "reply":
        assert flow.model_calls == 2, resumed
        assert "New counterexample" in flow.validation_sections[-1]
        flow.merge.assert_not_called()
        assert "APPROVE" not in [v["event"] for v in flow.reviews]
        return
    assert flow.model_calls == 1, resumed
    assert flow.merge.call_count == 1, resumed
    assert flow.retained().discussion_revalidation_thread_ids == []
    assert flow.retained().status == AdversarialValidationAttemptRepository(REPO).get(attempt).status == "PASS"
    assert [v["event"] for v in flow.reviews] == ["COMMENT", "APPROVE"]
    flow.client.resolve_review_thread.assert_not_called()
    flow.client.reply_to_review_thread.assert_not_called()
    flow.client.update_review_thread_comment.assert_not_called()


@pytest.mark.parametrize("published,interleave", [(False, None), (True, None), (False, "marker"), (False, "publisher"), (False, "decision")])
def test_confirmed_resolve_with_retained_marker(flow_env, monkeypatch, published, interleave):
    from auto_coder import pr_processor
    from auto_coder.pr_processor import _GitHubClosureThreadTransport
    from auto_coder.util.github_action import GitHubActionsStatusResult

    flow = _repaired_flow(flow_env, monkeypatch, 7492, resolve_on_approve=True)
    flow.production_thread_collection = flow.auto_status = True
    flow.post_ci = GitHubActionsStatusResult(success=False, in_progress=True, ids=[2])
    before = len(flow.reviews)
    calls = flow.model_calls
    current = _GitHubClosureThreadTransport._discussion_is_current

    def readback(transport):
        if flow.thread_resolved and not published:
            raise ValueError("Temporary loss of discussion readback after resolve")
        return current(transport)

    with patch.object(_GitHubClosureThreadTransport, "_discussion_is_current", readback):
        first = flow.run(closure=ClosureScript(), public_origin=True)
    assert flow.model_calls == calls + 1, first
    assert [review["event"] for review in flow.reviews[before:]] == (["COMMENT", "APPROVE"] if published else ["COMMENT"]), first
    flow.client.resolve_review_thread.assert_called_once_with(flow.thread_id)
    flow.merge.assert_not_called()
    attempt = flow.retained().ordinary_correction.attempt_id
    if published:
        assert AdversarialValidationAttemptRepository(REPO).get(attempt).status == "PASS"
    assert EffectiveDecisionStore(REPO).add_pending_discussion_markers(flow.retained(), [flow.thread_id])
    _reconstruct_flow_stores(flow)
    flow.post_ci = None
    competing = []
    if interleave:
        verify = pr_processor._confirmed_marker_binding

        def write_after_verification(client, retained, **kwargs):
            confirmed = verify(client, retained, **kwargs)
            if confirmed[0] and not competing:
                writer = EffectiveDecisionStore(REPO)
                if interleave == "publisher":
                    writer.pin_publication_publisher(retained, 4765828)
                elif interleave == "marker":
                    writer.add_pending_discussion_markers(retained, ["PRRT_other"])
                else:
                    writer.update(flow.pr, status="BLOCKED", next_action="RECONCILIATION")
                competing.append(writer.load(flow.pr))
            return confirmed

        monkeypatch.setattr(pr_processor, "_confirmed_marker_binding", write_after_verification)
    resumed = flow.run(closure=ClosureScript(), public_origin=True)
    assert flow.model_calls == calls + 1, resumed
    if interleave:
        (written,) = competing
        assert flow.retained() == written, resumed
        if interleave == "publisher":
            assert written.has_uncertain_ordinary_publication
            assert written.publication_publisher_app_id == 4765828
        elif interleave == "marker":
            assert written.discussion_revalidation_thread_ids == [flow.thread_id, "PRRT_other"]
        else:
            assert written.status == "BLOCKED"
        assert any("Retained decision changed during discussion verification" in action for action in resumed)
        flow.merge.assert_not_called()
        assert [review["event"] for review in flow.reviews[before:]] == ["COMMENT"]
        flow.client.resolve_review_thread.assert_called_once_with(flow.thread_id)
        flow.client.unresolve_review_thread.assert_not_called()
        return
    assert flow.merge.call_count == 1, resumed
    assert [review["event"] for review in flow.reviews[before:]] == ["COMMENT", "APPROVE"]
    assert AdversarialValidationAttemptRepository(REPO).get(attempt).status == "PASS"
    assert flow.retained().discussion_revalidation_thread_ids == []
    flow.client.resolve_review_thread.assert_called_once_with(flow.thread_id)
    assert flow.client.reply_to_review_thread.call_count == flow.client.update_review_thread_comment.call_count == 1
    flow.client.unresolve_review_thread.assert_not_called()


@pytest.mark.parametrize("interleave", ["sibling", "producer", "invalidated"])
def test_omitted_root_callbacks_merge_only_for_the_same_producer(tmp_path, monkeypatch, interleave):
    from auto_coder.effective_decision_application import RetainedDecision
    from auto_coder.pr_processor import _GitHubClosureThreadTransport
    from auto_coder.pr_review_effects import UNCERTAIN
    from auto_coder.util.gh_cache import ReviewThread
    from tests.test_pr_review_effects import _payload

    monkeypatch.setenv("HOME", str(tmp_path))
    payload = replace(_payload(), mode="ORDINARY_CLOSURE", ordinary_attempt_id="a", ordinary_attempt_sequence=1)
    store = EffectiveDecisionStore(payload.repository)
    original = store.save(RetainedDecision(repository=payload.repository, pr_number=payload.pr_number, head_sha=payload.target_head, base_sha=payload.base_sha, attempt_id="a", attempt_sequence=1, discussion_revalidation_thread_ids=["X"], discussion_revalidation_preserves_authority=True))

    def omitted(root):
        transport = _GitHubClosureThreadTransport(None, payload, ReviewThread(id=root, is_resolved=True), payload.findings[0], "", lambda: True)
        monkeypatch.setattr(transport, "_discussion_is_current", lambda: False)
        return transport._discussion_refusal()

    # Suspend Z after the initial producer read, outside the store lock.
    load = EffectiveDecisionStore.load
    competing = []

    def interleaved_load(reader, number):
        snapshot = load(reader, number)
        monkeypatch.setattr(EffectiveDecisionStore, "load", load)
        if interleave == "producer":
            store.save(replace(original, attempt_id="b", attempt_sequence=2, discussion_revalidation_thread_ids=["Y"]))
        else:
            if interleave == "invalidated":
                store.update(number, discussion_revalidation_preserves_authority=False)
            assert omitted("Y").status == UNCERTAIN
        competing.append(store.load(number))
        return snapshot

    monkeypatch.setattr(EffectiveDecisionStore, "load", interleaved_load)
    assert omitted("Z").status == UNCERTAIN
    (other,) = competing
    retained = store.load(payload.pr_number)
    if interleave == "producer":
        assert retained == other
        # A late callback must not adopt the newer producer as its own.
        assert omitted("Z").status == UNCERTAIN
        assert store.load(payload.pr_number) == other
        return
    assert other.discussion_revalidation_thread_ids == ["X", "Y"]
    assert other.discussion_revalidation_preserves_authority is (interleave != "invalidated")
    assert retained.discussion_revalidation_thread_ids == ["X", "Y", "Z"]
    assert retained.discussion_revalidation_preserves_authority is (interleave != "invalidated")
    assert omitted("Z").status == UNCERTAIN
    assert store.load(payload.pr_number) == retained


def _restore_plain_pass(flow):
    from auto_coder.ordinary_closure_evidence import serialize_ordinary_result

    retained = flow.retained()
    assert retained.attempt_sequence == 406
    ordinary = retained.ordinary_correction
    # Historical 406 was a plain approval, without any discussion admission.
    bare = replace(ordinary, payload=serialize_ordinary_result(replace(ordinary.restore(), thread_dispositions=[])))
    EffectiveDecisionStore(REPO).update(flow.pr, ordinary_correction=bare, reconciliation_attempts=[])
    assert flow.retained().discussion_revalidation_thread_ids == []
    _reconstruct_flow_stores(flow)


def _advanced_slot(flow_env, monkeypatch):
    from auto_coder.review_thread_closure_receipt import parse_owned_receipt

    attempts = AdversarialValidationAttemptRepository(REPO)
    attempts.storage_path.parent.mkdir(parents=True, exist_ok=True)
    attempts.storage_path.write_text(json.dumps({"next_sequence": 404, "attempts": []}))
    flow, operation = _pending_with_successor(flow_env, monkeypatch)
    assert json.loads(operation["exact_payload"])["ordinary_attempt_sequence"] == 405
    _restore_plain_pass(flow)
    receipt = parse_owned_receipt(flow.threads()[0], flow.client.get_authenticated_user_login())
    assert receipt and receipt.phase == "RESOLVED" and receipt.validated_head_sha == flow.head
    return flow, operation


def test_advanced_slot_requests_independent_discussion(flow_env, monkeypatch):
    flow, operation = _advanced_slot(flow_env, monkeypatch)
    before = flow.retained()
    calls, handoffs = flow.model_calls, flow.handoffs
    strong = flow.env.cycle.snapshot(flow.pr).strong_rounds
    approvals = len(flow.reviews)
    with patch("auto_coder.pr_processor._record_pr_stage") as stages:
        wake = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    facts = [call.args[4] for call in stages.call_args_list if call.args[1] == "pr.review-thread-closure" and call.args[4].get("effect") == "accepted-ordinary-closure"]
    assert facts[-1]["unfinished"] == [{"thread_id": flow.thread_id, "phase": "effect-confirmation", "reason": "Validated review-thread discussion is missing or changed"}]
    assert len(flow.reviews) == approvals
    assert flow.model_calls == calls, wake
    assert flow.retained().discussion_revalidation_thread_ids == [flow.thread_id], wake
    marked = flow.retained()
    assert list(marked.closure_discussion_scopes) == [flow.thread_id]
    assert marked == replace(before, discussion_revalidation_thread_ids=[flow.thread_id], discussion_revalidation_preserves_authority=True, closure_discussion_scopes=marked.closure_discussion_scopes, updated_at=marked.updated_at)
    assert ReviewEffectRepository(REPO).get(operation["operation_id"]).status == "UNCERTAIN"
    flow.merge.assert_not_called()
    _reconstruct_flow_stores(flow)
    flow.model_responses = [ordinary_response(flow.thread_id, status="ADDRESSED", evidence="tests/test_state.py independently evaluates the complete current root")]
    with patch("auto_coder.pr_processor._record_pr_stage") as stages:
        recovered = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    (admission,) = [call.args[4] for call in stages.call_args_list if call.args[1] == "pr.adversarial-validation" and call.args[4].get("effect") == "saved-discussion-reassessment"]
    assert admission["thread_ids"] == [flow.thread_id] and admission["requires_reassessment"] is True and admission["examined_head"] == flow.head
    assert flow.model_calls == calls + 1, recovered
    _reconstruct_flow_stores(flow)
    again = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    assert flow.model_calls == calls + 1, again
    assert flow.handoffs == handoffs
    assert flow.thread_id in flow.review_prompts[-1]
    assert flow.env.cycle.snapshot(flow.pr).strong_rounds == strong
    assert [review["event"] for review in flow.reviews[approvals:]] == ["APPROVE"]
    retained = flow.retained()
    assert retained.attempt_sequence == 407 and retained.publication == "CONFIRMED"
    assert retained.discussion_revalidation_thread_ids == [] and retained.closure_discussion_scopes == {}
    assert len(retained.reconciliation_attempts) == 1 and retained.reconciliation_attempts[0].startswith("discussion-revalidation-v1:")
    (proof,) = retained.ordinary_correction.restore().thread_dispositions
    assert (proof.thread_id, proof.status) == (flow.thread_id, "ADDRESSED") and proof.evidence and proof.discussion_evidence_digest
    operations = json.loads(ReviewEffectRepository(REPO).storage_path.read_text())["operations"].values()
    assert [op["operation_id"] for op in operations if op["purpose"] == "finding-thread-resolution"] == [operation["operation_id"]]
    assert flow.merge.call_count == 1, (recovered, again)
    effect = ReviewEffectRepository(REPO).get(operation["operation_id"])
    assert effect.exact_payload == operation["exact_payload"]
    assert effect.status == "CONFIRMED"


@pytest.mark.parametrize("change", ["bare", "truncated", "root", "ambiguous", "policy_drift", "base", "strong_round_id", "contract_identity", "policy_identity", "open_epoch", "finding_set_revision", "competing", "invalidated"])
def test_advanced_slot_does_not_bypass_discussion_gates(flow_env, monkeypatch, change):
    flow, operation = _advanced_slot(flow_env, monkeypatch)
    store = EffectiveDecisionStore(REPO)
    calls = flow.model_calls
    before = flow.retained()
    competitors = []
    if change in {"competing", "invalidated"}:
        add = EffectiveDecisionStore.add_pending_discussion_markers

        def compete(self, expected, ids, **kwargs):
            if kwargs.get("closure_scope") and not competitors:
                if change == "invalidated":
                    store.update(flow.pr, ordinary_correction=None, discussion_revalidation_thread_ids=["other"], discussion_revalidation_preserves_authority=False)
                else:
                    store.update(flow.pr, attempt_id="another", attempt_sequence=407)
                competitors.append(flow.retained())
            return add(self, expected, ids, **kwargs)

        monkeypatch.setattr(EffectiveDecisionStore, "add_pending_discussion_markers", compete)
    elif change == "base":
        store.update(flow.pr, base_sha="different")
    elif change not in {"bare", "truncated", "root", "ambiguous", "policy_drift"}:
        value = getattr(before.ordinary_correction, change)
        store.update(flow.pr, ordinary_correction=replace(before.ordinary_correction, **{change: value + 1 if isinstance(value, int) else "different"}))
    wake = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
    assert flow.model_calls == calls, wake
    if change in {"competing", "invalidated"}:
        assert competitors == [flow.retained()]
    elif change not in {"bare", "truncated", "root", "ambiguous", "policy_drift"}:
        assert flow.retained().discussion_revalidation_thread_ids == []
    else:
        assert flow.retained().discussion_revalidation_thread_ids == [flow.thread_id]
        assert flow.retained().attempt_id == before.attempt_id
        if change == "truncated":
            threads = flow.threads
            monkeypatch.setattr(flow, "threads", lambda: tuple(replace(thread, comments_truncated=True) for thread in threads()))
        elif change == "ambiguous":
            threads = flow.threads
            monkeypatch.setattr(flow, "threads", lambda: threads() * 2)
        elif change == "policy_drift":
            from tests import test_effective_decision_pr_flow as boundary

            monkeypatch.setattr(boundary, "POLICY", replace(boundary.POLICY, protocol_version="changed"))
        elif change == "root":
            flow.root_body += "changed"
        flow.model_responses = [json.dumps({**json.loads(ADDRESSED), "thread_dispositions": []})]
        reviews = len(flow.reviews)
        for _ in range(2):
            _reconstruct_flow_stores(flow)
            again = flow.run(closure=ClosureScript(status="FIXED"), public_origin=True)
            assert flow.model_calls == calls + int(change == "bare"), again
            assert len(flow.reviews) == reviews
    flow.merge.assert_not_called()
    effect = ReviewEffectRepository(REPO).get(operation["operation_id"])
    assert effect.status == "UNCERTAIN" and effect.exact_payload == operation["exact_payload"]


@pytest.mark.parametrize("change", ["replacement", "invalidation", "scope"])
def test_advanced_slot_spend_fences_competing_decision(flow_env, monkeypatch, change):
    flow, operation = _advanced_slot(flow_env, monkeypatch)
    flow.run(closure=ClosureScript(), public_origin=True)
    expected = flow.retained()
    assert list(expected.closure_discussion_scopes) == [flow.thread_id]
    _reconstruct_flow_stores(flow)
    calls, reviews = flow.model_calls, len(flow.reviews)
    spend = EffectiveDecisionStore.spend_reconciliation
    competitors = []

    def interleave(self, number, key, *args, **kwargs):
        assert key.startswith("discussion-revalidation-v1:")
        store = EffectiveDecisionStore(REPO)
        assert store.load(number) == expected
        if change == "replacement":
            store.update(number, attempt_id="replacement", attempt_sequence=407)
        elif change == "invalidation":
            _invalidate_retained_discussion_authority(REPO, number, ["other"])
        else:
            store.update(number, closure_discussion_scopes={flow.thread_id: "changed"})
        competitors.append(store.load(number))
        return spend(self, number, key, *args, **kwargs)

    monkeypatch.setattr(EffectiveDecisionStore, "spend_reconciliation", interleave)
    actions = flow.run(closure=ClosureScript(), public_origin=True)
    assert flow.model_calls == calls, actions
    assert competitors == [flow.retained()]
    assert len(flow.reviews) == reviews
    assert AdversarialValidationAttemptRepository(REPO).latest_sequence(flow.pr, flow.head) == 406
    assert ReviewEffectRepository(REPO).get(operation["operation_id"]).status == "UNCERTAIN"
    flow.merge.assert_not_called()


@pytest.mark.parametrize("change", ["current", "changed_sibling", "bare", "deferred"])
def test_advanced_slot_mixed_original(flow_env, monkeypatch, clock, change):
    from auto_coder.review_thread_closure_receipt import ClosureReceipt, format_receipt
    from auto_coder.util.gh_cache import ReviewThreadComment
    from tests.test_effective_decision_pr_flow import CONTROLLER_LOGIN, _repair_to, make_flow

    attempts = AdversarialValidationAttemptRepository(REPO)
    attempts.storage_path.parent.mkdir(parents=True, exist_ok=True)
    attempts.storage_path.write_text(json.dumps({"next_sequence": 405, "attempts": []}))
    flow = make_flow(flow_env, monkeypatch, 7495, "cloud", saved_status=None, resolve_on_approve=True)
    script = ClosureScript(additional_finding_ids=("finding-b",))
    flow.accept_finding(additional_resolved=script.additional_finding_ids)
    _repair_to(flow, "repair-head")
    flow.production_thread_collection = flow.auto_status = flow.thread_resolved = True
    b = flow.extra_threads[0].id
    root = flow.extra_threads[0].comments[0].database_id
    receipt = ClosureReceipt(repository=REPO, pr_number=flow.pr, thread_id=b, root_comment_database_id=root, operation_key=f"{root:064x}", validated_head_sha=flow.head, phase="RESOLVED")
    flow.extra_threads[0].comments.append(ReviewThreadComment(database_id=root + 100, author_login=CONTROLLER_LOGIN, body=format_receipt(receipt), in_reply_to_id=root))
    flow.model_responses = [ADDRESSED]
    first = flow.run(closure=script, public_origin=True)
    effects = ReviewEffectRepository(REPO)
    ops = {item["destination"]: item for item in json.loads(effects.storage_path.read_text())["operations"].values() if item["purpose"] == "finding-thread-resolution"}
    assert len(ops) == 2, first
    a_op, b_op = (ops[f"github-thread:{tid}"] for tid in (flow.thread_id, b))
    assert a_op["status"] == "CONFIRMED" and b_op["status"] == "UNCERTAIN"
    payload = json.loads(b_op["exact_payload"])
    assert payload["ordinary_attempt_sequence"] == 405
    assert [tid for tid, digest in payload["discussion_evidence"] if digest] == [flow.thread_id]
    flow.model_responses = [ordinary_response(b, status="ADDRESSED", evidence="tests/test_state.py verifies finding B")]
    with patch("auto_coder.pr_processor._consume_pending_two_tier_publication", return_value=(False, "awaiting reconciliation")):
        second = flow.run(closure=script, public_origin=True)
    assert flow.retained().publication == "CONFIRMED", second
    _restore_plain_pass(flow)
    calls = flow.model_calls
    prior_resolutions = list(flow.client.resolve_review_thread.call_args_list)
    wake = flow.run(closure=script, public_origin=True)
    assert flow.model_calls == calls
    assert flow.retained().discussion_revalidation_thread_ids == [b], wake
    assert effects.get(a_op["operation_id"]).status == "CONFIRMED"
    assert effects.get(b_op["operation_id"]).status == "UNCERTAIN"
    flow.merge.assert_not_called()
    assert list(flow.retained().closure_discussion_scopes) == [b]
    assert flow.retained().ordinary_correction.restore().thread_dispositions == []
    _reconstruct_flow_stores(flow)
    if change == "changed_sibling":
        flow.thread_replies.append(ReviewThreadComment(database_id=root + 200, author_login="human", body="Check the later sibling example", in_reply_to_id=flow.root_id))
    response = json.loads(flow.model_responses[0])
    response["thread_dispositions"].extend(json.loads(ADDRESSED)["thread_dispositions"])
    if change == "bare":
        response["thread_dispositions"] = []
    flow.model_responses = [json.dumps(response)]
    if change == "deferred":
        saved = _defer_scoped_review(flow, clock, script)
        assert list(saved.closure_discussion_scopes) == [b]
    recovered = flow.run(closure=script, public_origin=True)
    assert flow.model_calls == calls + 1, recovered
    assert b in flow.validation_sections[-1] and flow.thread_id in flow.validation_sections[-1]
    _reconstruct_flow_stores(flow)
    resumed = flow.run(closure=script, public_origin=True)
    assert flow.model_calls == calls + 1, resumed
    if change == "changed_sibling":
        assert "Check the later sibling example" in flow.validation_sections[-1]
    assert effects.get(a_op["operation_id"]).status == "CONFIRMED"
    assert effects.get(b_op["operation_id"]).exact_payload == b_op["exact_payload"]
    assert effects.get(a_op["operation_id"]).exact_payload == a_op["exact_payload"]
    assert flow.client.resolve_review_thread.call_args_list == prior_resolutions
    if change == "bare":
        assert effects.get(b_op["operation_id"]).status == "UNCERTAIN"
        flow.merge.assert_not_called()
        return
    assert effects.get(b_op["operation_id"]).status == "CONFIRMED", (recovered, resumed)
    assert flow.merge.call_count == 1


def _defer_scoped_review(flow, clock, script):
    endpoint = HeadEndpoint()
    flow.client.get_pull_request_head_sha_strict = endpoint
    deadline = clock[0] + 120
    first = flow.run(closure=script, public_origin=True, on_review=lambda: setattr(endpoint, "error", _outage(flow, deadline)))
    proposal = DeferredPRValidationStore(REPO).load(flow.pr)
    assert proposal and proposal.attempt_sequence == 407 and proposal.retry_not_before == deadline, first
    saved = flow.retained()
    assert saved.attempt_sequence == 406 and len(saved.reconciliation_attempts) == 1
    _reconstruct_flow_stores(flow)
    endpoint.error = None
    flow.model_responses = []
    flow.run(closure=script, public_origin=True)
    assert flow.retained() == saved and DeferredPRValidationStore(REPO).load(flow.pr) == proposal
    flow.merge.assert_not_called()
    clock[0] = deadline + 1
    _reconstruct_flow_stores(flow)
    return saved


@pytest.mark.parametrize("change", ["current", "wrong_proposal", "wrong_marker", "new_attempt", "head", "concurrent", "changed_discussion"])
def test_advanced_slot_deferred(flow_env, monkeypatch, clock, change):
    flow, operation = _advanced_slot(flow_env, monkeypatch)
    flow.run(closure=ClosureScript(), public_origin=True)
    assert list(flow.retained().closure_discussion_scopes) == [flow.thread_id]
    calls, reviews = flow.model_calls, len(flow.reviews)
    flow.model_responses = [ADDRESSED]
    saved = _defer_scoped_review(flow, clock, ClosureScript())
    store = DeferredPRValidationStore(REPO)
    proposal = store.load(flow.pr)
    (proof,) = proposal.restore_result().thread_dispositions
    assert proof.status == "ADDRESSED" and proof.thread_id == flow.thread_id and proof.discussion_evidence_digest
    assert flow.model_calls == calls + 1 and len(flow.reviews) == reviews
    assert ReviewEffectRepository(REPO).get(operation["operation_id"]).status == "UNCERTAIN"
    competitors = []
    if change == "wrong_proposal":
        assert store.remove(proposal.attempt_id)
        store.retain(replace(proposal, review_id="foreign-review"))
    elif change == "wrong_marker":
        saved = EffectiveDecisionStore(REPO).update(flow.pr, closure_discussion_scopes={flow.thread_id: "different"})
    elif change == "new_attempt":
        AdversarialValidationAttemptRepository(REPO).start(flow.pr, flow.head)
    elif change == "head":
        flow.live_head = "a" * 40
    elif change == "changed_discussion":
        from auto_coder.util.gh_cache import ReviewThreadComment

        flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 300, author_login="human", body="New counterexample", in_reply_to_id=flow.root_id))
    elif change == "concurrent":
        save = EffectiveDecisionStore.save

        def invalidate(self, record, **kwargs):
            if record.attempt_id == proposal.attempt_id and not competitors:
                _invalidate_retained_discussion_authority(REPO, flow.pr, ["other"])
                competitors.append(flow.retained())
            return save(self, record, **kwargs)

        monkeypatch.setattr(EffectiveDecisionStore, "save", invalidate)
    resumed = flow.run(closure=ClosureScript(), public_origin=True)
    if change != "current":
        if change == "concurrent":
            (saved,) = competitors
        assert flow.retained() == saved, resumed
        assert flow.model_calls == calls + 1 and len(flow.reviews) == reviews
        assert ReviewEffectRepository(REPO).get(operation["operation_id"]).status == "UNCERTAIN"
        flow.merge.assert_not_called()
        return
    assert flow.retained().attempt_id == proposal.attempt_id, resumed
    assert flow.retained().reconciliation_attempts == saved.reconciliation_attempts
    assert flow.retained().publication == "CONFIRMED"
    assert DeferredPRValidationStore(REPO).load(flow.pr) is None
    _reconstruct_flow_stores(flow)
    flow.run(closure=ClosureScript(), public_origin=True)
    assert flow.model_calls == calls + 1
    assert [r["event"] for r in flow.reviews[reviews:]] == ["APPROVE"]
    assert flow.merge.call_count == 1
    effect = ReviewEffectRepository(REPO).get(operation["operation_id"])
    assert effect.status == "CONFIRMED" and effect.exact_payload == operation["exact_payload"]
