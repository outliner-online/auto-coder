"""Exact publisher receipts bind mixed ordinary reviews without rendering again."""

import json
from dataclasses import replace
from unittest.mock import patch

import pytest

from auto_coder import pr_processor
from auto_coder.canonical_pr_blocker_ledger import CanonicalPRBlockerLedger
from auto_coder.effective_decision_application import HANDOFF_DISPATCHED
from auto_coder.execution_trace import get_trace_collector
from auto_coder.util.gh_cache import ReviewThread, ReviewThreadComment
from tests.test_accepted_finding_bridge import REPO, env  # noqa: F401
from tests.test_effective_decision_pr_flow import flow_env  # noqa: F401
from tests.test_resolved_ordinary_repair_delivery import prepare_completed_generation


def mixed_publication(flow_env, monkeypatch):
    flow, _fid, _old_generation, new_generation = prepare_completed_generation(flow_env, monkeypatch)
    raw = json.loads(flow.model_responses[0])
    new_finding = dict(raw["findings"][0])
    new_finding.update(
        finding_identity="independent-cancellation-loss",
        correction_identity="preserve-cancellation-metadata",
        reachability="src/state.py:cancel independently drops cancellation metadata",
        required_behavior="Preserve cancellation metadata across cancellation",
        actual_behavior="Cancellation metadata is discarded",
        counterexample="Cancel a saved job and observe its cancellation metadata disappear",
    )
    raw["findings"].append(new_finding)
    flow.model_responses = [json.dumps(raw)]
    flow.quota_hold = True
    actions = flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 1 and len(flow.reviews) == 2, list(actions)
    assert len(flow.reviews[-1].get("comments", [])) == 1
    assert "Effective decision NEEDS_FIX: Ordinary validation produced independently demonstrated implementation findings" in flow.reviews[-1]["body"]
    assert flow.retained().publication == "CONFIRMED" and flow.retained().handoff != HANDOFF_DISPATCHED
    ledger = flow.env.ledger
    ids = ledger.get_publication_intent_ids_for_attempt("https://api.github.com", REPO, flow.pr, flow.retained().attempt_id)
    assert len(ids) == 1
    receipt = ledger.get_publication_intent("https://api.github.com", REPO, flow.pr, ids[0])
    assert receipt is not None and receipt.status == "CONFIRMED" and len(receipt.confirmed_roots) == 1
    payload = ledger.get_publication_recovery_payload("https://api.github.com", REPO, flow.pr, ids[0])
    assert payload[0] == "REQUEST_CHANGES" and payload[1] == flow.reviews[-1]["body"]
    assert payload[3] == flow.router.review_records[-1]["id"]
    raw_result = flow.retained().ordinary_correction.restore()
    assert payload[1] != pr_processor.format_adversarial_review_summary(raw_result, flow.head, attached_finding_count=0, attached_test_oracle_gap_count=0)
    assert payload[1] != pr_processor.format_adversarial_review_summary(raw_result, flow.head, attached_finding_count=1, attached_test_oracle_gap_count=0)
    flow.quota_hold = False
    flow.model_responses = []
    return flow, new_generation, receipt, payload


@pytest.mark.parametrize("restart", [False, True])
def test_mixed_decorated_publication_uses_completed_exact_receipt_once(flow_env, monkeypatch, restart):
    flow, new_generation, receipt, payload = mixed_publication(flow_env, monkeypatch)
    flow.extra_threads = (ReviewThread(id="unrelated-new-root", comments=[ReviewThreadComment(database_id=19000, author_login="auto-coder-reviewer[bot]", body="### Auto-Coder adversarial finding\nUNRELATED new root outside this ordinary attempt")]),)
    if restart:
        flow.env = flow.env.reconstructed()
    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", flow.pr, origin="worker") as execution:
        actions = flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 2 and len(flow.reviews) == 2, list(actions)
    assert new_generation in flow.provider.requests[-1] and len(flow.provider.requests[-1]) == 2
    assert "UNRELATED" not in flow.handoff_text() and "19000" not in flow.handoff_text()
    assert flow.retained().handoff == HANDOFF_DISPATCHED
    trace = collector.get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr)
    assert any(event.execution_id == execution.scope.execution_id and event.stage_id == "pr.repair-delegation" and (event.facts or {}).get("handoff") == HANDOFF_DISPATCHED and (event.facts or {}).get("resolved_ordinary_root_count") == "1" for event in trace.events)
    assert flow.env.ledger.get_publication_recovery_payload("https://api.github.com", REPO, flow.pr, receipt.intent_id) == payload
    assert flow.router.review_records[-1]["body"] == payload[1]
    flow.env = flow.env.reconstructed()
    flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 2 and len(flow.reviews) == 2
    assert flow.thread_resolved
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


@pytest.mark.parametrize("changed", ["edited", "id", "commit", "author", "dismissed", "approved", "missing", "duplicate", "superseded", "final-edit"])
def test_mixed_receipt_never_substitutes_for_current_exact_native_review(flow_env, monkeypatch, changed):
    flow, _generation, _receipt, _payload = mixed_publication(flow_env, monkeypatch)
    records = flow.router.review_records
    current = records[-1]
    if changed == "edited":
        current["body"] += "\nEdited after publication"
    elif changed == "id":
        current["id"] += 100
    elif changed == "commit":
        current["commit_id"] = "e" * 40
    elif changed == "author":
        current["user"] = {"login": "another[bot]"}
    elif changed == "dismissed":
        current["state"] = "DISMISSED"
    elif changed == "approved":
        current["state"] = "APPROVED"
    elif changed == "missing":
        records.pop()
    elif changed == "duplicate":
        records.append({**current, "id": current["id"] + 100})
    elif changed == "superseded":
        marker = f"<!-- auto-coder-adversarial-validation-attempt:v1:{flow.retained().attempt_sequence}:{flow.retained().attempt_id} -->"
        records.append({**current, "id": current["id"] + 100, "body": current["body"].replace(marker, f"<!-- auto-coder-adversarial-validation-attempt:v1:{flow.retained().attempt_sequence + 1}:abcdef -->")})
    else:
        flow.provider.before_final_check = lambda: current.update(body=current["body"] + "\nEdited at final callback")
    before = len(flow.reviews)
    actions = flow.run(public_origin=True)
    assert flow.handoffs == 1 and flow.model_calls == 2 and len(flow.reviews) == before, list(actions)
    assert flow.retained().handoff != HANDOFF_DISPATCHED
    flow.merge.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


@pytest.mark.parametrize("invalid", ["absent", "ambiguous", "pending", "wrong-head", "wrong-base", "wrong-destination", "wrong-attempt", "no-roots", "unrelated-owner", "empty-body", "no-comments", "invalid-comments", "no-review-id", "wrong-review-id"])
def test_mixed_review_requires_usable_unambiguous_completed_receipt(flow_env, monkeypatch, invalid):
    flow, _generation, receipt, payload = mixed_publication(flow_env, monkeypatch)
    lookup = CanonicalPRBlockerLedger.get_publication_intent
    read_payload = CanonicalPRBlockerLedger.get_publication_recovery_payload

    def observe_receipt(self, *args, **kwargs):
        observed = lookup(self, *args, **kwargs)
        if observed is None or observed.intent_id != receipt.intent_id:
            return observed
        changes = {
            "pending": {"status": "PENDING"},
            "wrong-head": {"reviewed_head_sha": "e" * 40},
            "wrong-base": {"reviewed_base_sha": "e" * 40},
            "wrong-destination": {"destination_pr": flow.pr + 1},
            "wrong-attempt": {"review_attempt_id": "another-attempt"},
            "no-roots": {"confirmed_roots": ()},
            "unrelated-owner": {"blocker_ids": ("unrelated-new-owner",), "confirmed_roots": (("unrelated-new-owner", 19000),)},
        }
        return replace(observed, **changes.get(invalid, {}))

    def observe_payload(self, *args, **kwargs):
        observed = read_payload(self, *args, **kwargs)
        if args[-1] != receipt.intent_id:
            return observed
        event, body, comments, review_id = observed
        return event, "" if invalid == "empty-body" else body, "{" if invalid == "invalid-comments" else "[]" if invalid == "no-comments" else comments, None if invalid == "no-review-id" else review_id + 100 if invalid == "wrong-review-id" else review_id

    # Only readback boundaries are varied. Every positive receipt and native
    # publication above came from the real publisher; no accepted proof is forged.
    with patch.object(CanonicalPRBlockerLedger, "get_publication_intent", observe_receipt), patch.object(CanonicalPRBlockerLedger, "get_publication_recovery_payload", observe_payload):
        if invalid in {"absent", "ambiguous"}:
            with patch.object(CanonicalPRBlockerLedger, "get_publication_intent_ids_for_attempt", return_value=() if invalid == "absent" else (receipt.intent_id, "second-candidate")):
                actions = flow.run(public_origin=True)
        else:
            actions = flow.run(public_origin=True)
    assert flow.handoffs == 1 and flow.model_calls == 2 and len(flow.reviews) == 2, list(actions)
    assert flow.retained().handoff != HANDOFF_DISPATCHED
    assert flow.env.ledger.get_publication_recovery_payload("https://api.github.com", REPO, flow.pr, receipt.intent_id) == payload
    flow.merge.assert_not_called()


def test_completed_receipt_is_rechecked_at_final_transport_callback(flow_env, monkeypatch):
    flow, _generation, receipt, _payload = mixed_publication(flow_env, monkeypatch)
    lookup = CanonicalPRBlockerLedger.get_publication_intent
    revoked = []

    def observe(self, *args, **kwargs):
        observed = lookup(self, *args, **kwargs)
        return replace(observed, status="REJECTED") if revoked and observed is not None and observed.intent_id == receipt.intent_id else observed

    flow.provider.before_final_check = lambda: revoked.append(True)
    with patch.object(CanonicalPRBlockerLedger, "get_publication_intent", observe):
        actions = flow.run(public_origin=True)
    assert revoked == [True] and flow.handoffs == 1 and flow.model_calls == 2 and len(flow.reviews) == 2, list(actions)
    assert any("definitely not sent" in action for action in actions)
    assert flow.retained().handoff != HANDOFF_DISPATCHED
    flow.merge.assert_not_called()


def test_established_zero_inline_exact_proof_does_not_require_inline_receipt(flow_env, monkeypatch):
    flow, _fid, _old_generation, new_generation = prepare_completed_generation(flow_env, monkeypatch)
    flow.quota_hold = True
    flow.run(public_origin=True)
    assert flow.handoffs == 1 and len(flow.reviews) == 2 and flow.reviews[-1].get("comments", []) == []
    flow.quota_hold = False
    flow.model_responses = []
    flow.env = flow.env.reconstructed()
    with patch.object(CanonicalPRBlockerLedger, "get_publication_intent_ids_for_attempt", side_effect=AssertionError("Zero-inline exact proof must retain its existing path")):
        actions = flow.run(public_origin=True)
    assert flow.handoffs == 2 and flow.model_calls == 2 and new_generation in flow.provider.requests[-1], list(actions)
    assert flow.retained().handoff == HANDOFF_DISPATCHED
    flow.merge.assert_not_called()
