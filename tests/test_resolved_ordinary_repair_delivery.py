"""Repair-only delivery from exact current ordinary evidence over persisted stores."""

import hashlib
import json
import socket
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from auto_coder import pr_processor
from auto_coder.canonical_pr_blocker_ledger import BlockerAdmissionPayload, BlockerAlias, BlockerDisposition, QualifiedRequirement, default_canonical_pr_blocker_db_path
from auto_coder.dashboard_detail import evidence_rows
from auto_coder.effective_decision_application import HANDOFF_DISPATCHED
from auto_coder.exceptions import CloudSubmissionNotStartedError
from auto_coder.execution_trace import get_trace_collector
from auto_coder.ordinary_correction_references import ORDINARY_OBSERVATION_ALIAS
from auto_coder.util import gh_cache
from auto_coder.util.gh_cache import GitHubClient, ReviewThread, ReviewThreadComment
from tests.test_accepted_finding_bridge import REPO, env  # noqa: F401
from tests.test_adversarial_validator import _demonstrated_finding_with_anchor
from tests.test_effective_decision_pr_flow import FakeProvider, flow_env, make_flow, ordinary_response  # noqa: F401


class BoundedProvider(FakeProvider):
    def send_existing_pr_followup(self, task_id, message, target, identities=(), *, new_effect_authorizer=None, final_authority_check=None):
        if new_effect_authorizer is not None and not new_effect_authorizer():
            return False
        if final_authority_check is not None and not final_authority_check():
            raise CloudSubmissionNotStartedError("Synthetic native authority refused before transport")
        return self.send_followup(task_id, message, identities)


class CompletedRepairProvider(BoundedProvider):
    """Synthetic owner with exact accepted-request/completed-turn correlation."""

    def __init__(self):
        super().__init__()
        self.requests = []
        self.completed_repairs = {}
        self.before_final_check = None

    def send_followup(self, task_id, message, identities=()):
        self.requests.append(tuple(identities))
        return super().send_followup(task_id, message, identities)

    def get_completed_followup_remediation_turn(self, task_id, feedback_identity):
        return self.completed_repairs.get((task_id, feedback_identity), "")

    def has_followup_remediation_generation(self, task_id, feedback_identity, token):
        return bool(self.completed_repairs.get((task_id, feedback_identity))) and any(identity.startswith(feedback_identity + ":remediation:") for request in self.requests for identity in request) and pr_processor._cloud_task_remediation_token(self, task_id, feedback_identity) == token

    def send_existing_pr_followup(self, *args, **kwargs):
        if self.before_final_check is not None:
            self.before_final_check()
        return super().send_existing_pr_followup(*args, **kwargs)


def rest_response(payload):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)


def prepare(flow_env, monkeypatch, *, origin="cloud", resolved=True, initial_delivery="quota", provider_name="claude-routine", provider=None, gap=None):
    monkeypatch.setattr(pr_processor, "_two_tier_gate_inputs", lambda *_a, **_k: None)
    flow = make_flow(flow_env, monkeypatch, 7485, origin, saved_status=None, auto_status=True, provider_name=provider_name)
    flow.provider = provider or BoundedProvider()
    flow.production_thread_collection = True
    # Keep the real REST normalization in the production path: native commit
    # identity must survive it before repair admission can authenticate it.
    reader = object.__new__(GitHubClient)
    reader.token = ""
    api = SimpleNamespace(pulls=SimpleNamespace(list_reviews=lambda *_a, **_k: list(flow.router.review_records)))
    monkeypatch.setattr(gh_cache, "get_ghapi_client", lambda *_a, **_k: api)

    def native_reviews(method, url, **kwargs):
        assert method == "GET" and url.startswith(f"https://api.github.com/repos/{REPO}/pulls/{flow.pr}/reviews?")
        assert kwargs["follow_redirects"] is False
        return rest_response(list(flow.router.review_records))

    monkeypatch.setattr(gh_cache, "_strict_request", native_reviews)
    flow.client.get_pr_reviews_strict.side_effect = reader.get_pr_reviews_strict
    raw = json.loads(ordinary_response("unused", result="NEEDS_FIX"))
    raw["thread_dispositions"] = []
    raw["requirement_coverage"][0]["status"] = "VIOLATED"
    raw["findings"] = [{**_demonstrated_finding_with_anchor(40), "requirement_id": "#2401/REQ-001"}]
    if gap is not None:
        raw["test_oracle_gaps"] = [gap]
    flow.model_responses = [json.dumps(raw)]
    flow.quota_hold = initial_delivery == "quota"
    flow.provider.lose_next_response = initial_delivery == "uncertain"
    actions = flow.run(public_origin=True)
    assert flow.model_calls == 1 and flow.handoffs == int(origin == "local" or initial_delivery != "quota") and len(flow.reviews) == 1, actions
    root = next(root for roots in flow.router.review_roots.values() for root in roots)
    flow.root_id, flow.root_body = root["id"], root["body"]
    flow.thread_id = f"PRRT_new_{flow.root_id}"
    flow.thread_resolved = resolved
    # A material discussion observation admits one independent ordinary attempt.
    flow.thread_replies.append(ReviewThreadComment(database_id=flow.root_id + 100, author_login="reviewer[bot]", body="The exact current implementation still loses the sibling state.", in_reply_to_id=flow.root_id))
    raw["thread_dispositions"] = [{"thread_id": flow.thread_id, "status": "STILL_VALID", "rationale": "Independently rechecked the original sibling boundary.", "evidence": "The current production state transition still discards the sibling state."}]
    flow.model_responses = [json.dumps(raw)]
    flow.quota_hold = False
    flow.client.resolve_review_thread.reset_mock()
    flow.client.unresolve_review_thread.reset_mock()
    return flow, raw


def prepare_completed_generation(flow_env, monkeypatch, *, prior="accepted"):
    provider = CompletedRepairProvider()
    flow, _ = prepare(flow_env, monkeypatch, initial_delivery=prior, provider_name="codex-cloud", provider=provider)
    assert len(provider.requests) == 1 and len(provider.requests[0]) == 1
    old_generation = provider.requests[0][0]
    finding_identity = old_generation.partition(":remediation:")[0]
    provider.completed_repairs[(flow.task_id, finding_identity)] = "synthetic-completed-repair-turn-2"
    token = pr_processor._cloud_task_remediation_token(provider, flow.task_id, finding_identity)
    assert token == hashlib.sha256(f"{flow.task_id}\ncompleted_assistant_turn:synthetic-completed-repair-turn-2".encode()).hexdigest()
    flow.activity = {finding_identity: token}
    new_generation = pr_processor._adversarial_feedback_generation_identity(finding_identity, token, "")
    assert new_generation != old_generation
    return flow, finding_identity, old_generation, new_generation


@pytest.mark.parametrize("retained_association", [False, True])
def test_missing_prevalidation_snapshot_cannot_use_completion_observed_on_replay(flow_env, monkeypatch, retained_association):
    flow, fid, _old_generation, new_generation = prepare_completed_generation(flow_env, monkeypatch)
    path = pr_processor._cloud_review_repair_state_path(REPO)
    flow.quota_hold = True
    flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 1
    report = pr_processor.format_adversarial_validation_comment(flow.retained().ordinary_correction.restore(), flow.head)
    snapshot_id = pr_processor._adversarial_validation_snapshot_identity(report)
    validation_id = pr_processor._adversarial_validation_delivery_identity(fid, report)
    state = json.loads(path.read_text())
    assert state["validation_snapshots"][snapshot_id][fid] == flow.activity[fid]
    # A legacy copy lacks the historical capture; even a delivery-era hash is
    # insufficient. Do not manufacture a replacement snapshot during replay.
    snapshots = pr_processor._load_review_validation_snapshots(path)
    del snapshots[snapshot_id]
    associations = pr_processor._load_review_validation_generations(path)
    if not retained_association:
        del associations[validation_id]
    pr_processor._record_review_feedback_state(path, set(), set(), associations, snapshots)
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    flow.quota_hold = False
    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", flow.pr, origin="worker") as execution:
        actions = flow.run(public_origin=True)
    assert flow.handoffs == 1 and flow.model_calls == 2, list(actions)
    assert flow.retained().handoff != HANDOFF_DISPATCHED
    state = json.loads(path.read_text())
    assert snapshot_id not in state["validation_snapshots"]
    assert (validation_id in state["validation_generations"]) is retained_association
    assert new_generation not in state["delivered_feedback"] + state["pending_feedback"]
    assert any("ineligible=1" in action for action in actions)
    trace = collector.get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr)
    rows = evidence_rows([event for event in trace.events if event.execution_id == execution.scope.execution_id and event.stage_id == "pr.repair-delegation"])
    assert any(f"wait_reason: {pr_processor.WAIT_ASSOCIATION_EVIDENCE}" in row["facts"] and "handoff: WAITING" in row["facts"] for row in rows)
    flow.merge.assert_not_called()


def test_completion_during_validation_is_not_prevalidation_evidence(flow_env, monkeypatch):
    flow, _ = prepare(flow_env, monkeypatch, initial_delivery="accepted", provider_name="codex-cloud", provider=CompletedRepairProvider())
    fid = flow.provider.requests[0][0].partition(":remediation:")[0]

    def complete_later():
        flow.provider.completed_repairs[(flow.task_id, fid)] = "completed-after-validation-started"
        flow.activity = {fid: pr_processor._cloud_task_remediation_token(flow.provider, flow.task_id, fid)}

    actions = flow.run(public_origin=True, on_review=complete_later)
    assert flow.handoffs == 1 and flow.model_calls == 2, list(actions)
    report = pr_processor.format_adversarial_validation_comment(flow.retained().ordinary_correction.restore(), flow.head)
    path = pr_processor._cloud_review_repair_state_path(REPO)
    state = json.loads(path.read_text())
    assert state["validation_snapshots"][pr_processor._adversarial_validation_snapshot_identity(report)] == {}
    assert pr_processor._adversarial_validation_delivery_identity(fid, report) not in state["validation_generations"]
    assert flow.retained().handoff != HANDOFF_DISPATCHED
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    flow.run(public_origin=True)
    assert flow.handoffs == 1 and flow.model_calls == 2
    flow.merge.assert_not_called()


def test_exact_baseline_receipt_alone_never_authorizes_resolved_resend(flow_env, monkeypatch):
    flow, _ = prepare(flow_env, monkeypatch, provider_name="codex-cloud", provider=CompletedRepairProvider())
    root = next(thread for thread in flow.threads() if thread.id == flow.thread_id)
    fid = pr_processor._review_feedback_identity(f"{REPO}#{flow.pr}:codex-cloud:{flow.task_id}:", root, 0)
    generation = pr_processor._adversarial_feedback_generation_identity(fid, "", "")
    flow.provider.send_followup(flow.task_id, "Synthetic accepted ordinary request with partial bookkeeping", (generation,))
    path = pr_processor._cloud_review_repair_state_path(REPO)
    pr_processor._record_review_feedback_state(path, {generation}, set())
    actions = flow.run(public_origin=True)
    assert flow.provider.requests == [(generation,)] and flow.model_calls == 2, list(actions)
    assert flow.retained().handoff != HANDOFF_DISPATCHED
    assert any("ineligible=1" in action for action in actions)
    assert generation in json.loads(path.read_text())["delivered_feedback"]
    flow.merge.assert_not_called()


def test_confirmed_current_receipts_survive_missing_snapshot_without_resend(flow_env, monkeypatch):
    flow, _fid, old_generation, new_generation = prepare_completed_generation(flow_env, monkeypatch)
    flow.run(public_origin=True)
    assert flow.provider.requests == [(old_generation,), (new_generation,)]
    path = pr_processor._cloud_review_repair_state_path(REPO)
    state = json.loads(path.read_text())
    # An existing exact accepted delivery remains a fact even in a partial
    # legacy copy. Snapshot loss cannot authorize sending it again.
    pr_processor._record_review_feedback_state(path, set(), set(), validation_snapshots={})
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    actions = flow.run(public_origin=True)
    assert flow.provider.requests == [(old_generation,), (new_generation,)] and flow.model_calls == 2, list(actions)
    assert flow.retained().handoff == HANDOFF_DISPATCHED
    assert json.loads(path.read_text())["delivered_feedback"] == state["delivered_feedback"]
    flow.merge.assert_not_called()


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("new_validation", [False, True])
def test_unresolved_selected_unknown_is_checked_before_duplicate_or_partial_delivery(flow_env, monkeypatch, mixed, new_validation):
    flow, _ = prepare(flow_env, monkeypatch, initial_delivery="accepted", provider_name="codex-cloud", provider=CompletedRepairProvider())
    flow.thread_resolved = False
    old_generation = flow.provider.requests[0][0]
    fid = old_generation.partition(":remediation:")[0]
    path = pr_processor._cloud_review_repair_state_path(REPO)
    unknown = fid + ":remediation:synthetic-older-unconfirmed-request"
    pr_processor._record_review_feedback_state(path, set(), {unknown})
    extra_body = "### Auto-Coder adversarial finding\nAn independent selected ordinary correction."
    if mixed:
        flow.extra_threads = (ReviewThread(id="selected-extra", comments=[ReviewThreadComment(database_id=19000, author_login="auto-coder-reviewer[bot]", body=extra_body)]),)
    report = pr_processor.format_adversarial_validation_comment(flow.retained().ordinary_correction.restore(), flow.head)
    if new_validation:
        report = report.replace(f"<!-- auto-coder-adversarial-validation-attempt:v1:{flow.retained().attempt_sequence}:{flow.retained().attempt_id} -->", "<!-- auto-coder-adversarial-validation-attempt:v1:999:abcdef -->")

    def deliver():
        return pr_processor._send_adversarial_validation_feedback_to_cloud_task(REPO, flow.pr_data(), flow.head, report, flow.client, (flow.root_body, extra_body) if mixed else (flow.root_body,))

    result = flow.run(entry=deliver)
    assert flow.provider.requests == [(old_generation,)]
    assert not result.delivered and result.wait_reason == pr_processor.WAIT_INDETERMINATE
    assert f"selected={1 + int(mixed)}, current_receipts={int(not new_validation)}, settled_duplicates={int(new_validation)}, eligible={int(mixed)}, ineligible=0, unknown=1" in result[0]
    assert pr_processor.classify_repair_handoff(result)[0] != HANDOFF_DISPATCHED
    assert unknown in json.loads(path.read_text())["pending_feedback"]
    # The provider now supplies a real accepted receipt for that prior request.
    # Reconciliation may settle it; a known receipt is never treated as unknown.
    flow.provider.send_followup(flow.task_id, "Synthetic prior ordinary correction", (unknown,))
    before = flow.handoffs
    settled = flow.run(entry=deliver)
    assert settled.delivered and pr_processor.classify_repair_handoff(settled)[0] == HANDOFF_DISPATCHED
    assert flow.handoffs == before + int(mixed), list(settled)
    state = json.loads(path.read_text())
    assert unknown in state["delivered_feedback"] and state["pending_feedback"] == []
    flow.run(entry=deliver)
    assert flow.handoffs == before + int(mixed)
    flow.merge.assert_not_called()


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("unknown_prior", [False, True])
def test_ineligible_resolved_root_prevents_partial_success_and_transport(flow_env, monkeypatch, mixed, unknown_prior):
    flow, _ = prepare(flow_env, monkeypatch, initial_delivery="accepted", provider_name="codex-cloud", provider=CompletedRepairProvider())
    with patch.object(pr_processor, "_send_adversarial_validation_feedback_to_cloud_task", wraps=pr_processor._send_adversarial_validation_feedback_to_cloud_task) as sender:
        actions = flow.run(public_origin=True)
    authority = sender.call_args.kwargs["resolved_root_authority"]
    assert flow.handoffs == 1 and flow.model_calls == 2 and flow.retained().handoff != HANDOFF_DISPATCHED, list(actions)
    extra_body = "### Auto-Coder adversarial finding\nAn independent selected ordinary correction."
    if mixed:
        flow.extra_threads = (ReviewThread(id="selected-extra", comments=[ReviewThreadComment(database_id=19000, author_login="auto-coder-reviewer[bot]", body=extra_body)]),)
    report = pr_processor.format_adversarial_validation_comment(flow.retained().ordinary_correction.restore(), flow.head)
    if unknown_prior:
        fid = flow.provider.requests[0][0].partition(":remediation:")[0]
        pr_processor._record_review_feedback_state(pr_processor._cloud_review_repair_state_path(REPO), set(), {fid + ":remediation:synthetic-unconfirmed-request"})

    def deliver():
        return pr_processor._send_adversarial_validation_feedback_to_cloud_task(REPO, flow.pr_data(), flow.head, report, flow.client, (flow.root_body, extra_body) if mixed else (flow.root_body,), resolved_root_authority=authority)

    result = flow.run(entry=deliver)
    assert flow.handoffs == 1 and not result.delivered
    assert result.diagnostic_reason == ("unconfirmed_delivery_receipt" if unknown_prior else "incomplete_generation_coverage"), list(result)
    assert f"selected={1 + int(mixed)}, current_receipts=0, settled_duplicates=0, eligible={int(mixed)}, ineligible=1, unknown={int(unknown_prior)}" in result[0]
    handoff, reason = pr_processor.classify_repair_handoff(result)
    assert handoff != HANDOFF_DISPATCHED and reason == (pr_processor.WAIT_INDETERMINATE if unknown_prior else pr_processor.WAIT_ASSOCIATION_EVIDENCE)
    flow.merge.assert_not_called()


@pytest.mark.parametrize("checkpointed", [False, True])
def test_completed_exact_resolved_correction_delivers_new_request_once(flow_env, monkeypatch, checkpointed):
    flow, fid, old_generation, new_generation = prepare_completed_generation(flow_env, monkeypatch)
    original_owners = flow.retained().blocker_ids
    path = pr_processor._cloud_review_repair_state_path(REPO)
    if checkpointed:
        # Retain a real published decision and its pre-validation snapshot using
        # the supported quota wait, then synthesize the historical false state
        # through the existing persistence API. Provider capability stays intact.
        flow.quota_hold = True
        actions = flow.run(public_origin=True)
        assert flow.handoffs == 1 and flow.retained().handoff != HANDOFF_DISPATCHED, list(actions)
        flow.run(entry=lambda: pr_processor.EffectiveDecisionStore(REPO).update(flow.pr, handoff=HANDOFF_DISPATCHED, wait_reason="", handoff_generation=flow.retained().handoff_generation + 1, handoff_observation=pr_processor._provider_observation_digest(REPO, flow.pr_data(), flow.client, ())))
        assert flow.retained().handoff == HANDOFF_DISPATCHED
        state = json.loads(path.read_text())
        assert fid in state["delivered_feedback"] and old_generation in state["delivered_feedback"]
        assert new_generation not in state["delivered_feedback"] + state["pending_feedback"]
        assert len(state["validation_generations"]) == 2
        assert len(set(state["validation_generations"]) - set(state["delivered_feedback"])) == 1
        flow.env = flow.env.reconstructed()
        flow.model_responses = []
        flow.quota_hold = False

    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", flow.pr, origin="worker") as execution:
        actions = flow.run(public_origin=True)
    assert flow.handoffs == 2 and flow.model_calls == 2 and len(flow.reviews) == 2, list(actions)
    assert flow.provider.requests == [(old_generation,), (new_generation,)]
    assert flow.provider.followups[-1][0] == flow.task_id
    assert flow.retained().blocker_ids == original_owners
    assert original_owners[0] in flow.handoff_text()
    canonical = flow.env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    assert len(canonical.blockers) == 1 and canonical.blockers[0].disposition is BlockerDisposition.OPEN
    assert sum(len(roots) for roots in flow.router.review_roots.values()) == 1
    state = json.loads(path.read_text())
    assert {fid, old_generation, new_generation} <= set(state["delivered_feedback"])
    report = pr_processor.format_adversarial_validation_comment(flow.retained().ordinary_correction.restore(), flow.head)
    assert state["validation_snapshots"][pr_processor._adversarial_validation_snapshot_identity(report)][fid] == flow.activity[fid]
    validation_ids = set(state["validation_generations"])
    assert len(validation_ids) == 2 and validation_ids <= set(state["delivered_feedback"])
    assert state["pending_feedback"] == []
    assert flow.retained().handoff == HANDOFF_DISPATCHED
    snapshot = collector.get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr)
    rows = evidence_rows([event for event in snapshot.events if event.execution_id == execution.scope.execution_id and event.stage_id == "pr.repair-delegation"])
    assert any("resolved_ordinary_root_count: 1" in row["facts"] and f"handoff: {HANDOFF_DISPATCHED}" in row["facts"] for row in rows)
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    again = flow.run(public_origin=True)
    assert flow.provider.requests == [(old_generation,), (new_generation,)] and flow.model_calls == 2, list(again)
    assert json.loads(path.read_text())["delivered_feedback"] == state["delivered_feedback"]
    assert flow.thread_resolved
    flow.merge.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()


@pytest.mark.parametrize("race", [False, True])
def test_completed_generation_never_overrides_unknown_prior_transport(flow_env, monkeypatch, race):
    flow, fid, old_generation, new_generation = prepare_completed_generation(flow_env, monkeypatch, prior="accepted" if race else "uncertain")
    path = pr_processor._cloud_review_repair_state_path(REPO)
    unknown = fid + ":remediation:older-unconfirmed-request"
    if race:

        def reserve_prior():
            pr_processor._record_review_feedback_state(path, set(), {unknown})

        flow.provider.before_final_check = reserve_prior
    else:
        unknown = old_generation
        flow.provider.delivered_identities.clear()
    actions = flow.run(public_origin=True)
    assert flow.handoffs == 1 and flow.model_calls == 2, list(actions)
    state = json.loads(path.read_text())
    assert unknown in state["pending_feedback"]
    assert new_generation not in state["delivered_feedback"] + state["pending_feedback"]
    assert flow.retained().handoff != HANDOFF_DISPATCHED
    flow.provider.before_final_check = None
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    flow.run(public_origin=True)
    assert flow.handoffs == 1 and flow.model_calls == 2
    assert unknown in json.loads(path.read_text())["pending_feedback"]
    flow.merge.assert_not_called()


def test_exact_generation_receipt_at_final_callback_prevents_resend(flow_env, monkeypatch):
    flow, _fid, old_generation, new_generation = prepare_completed_generation(flow_env, monkeypatch)
    path = pr_processor._cloud_review_repair_state_path(REPO)
    flow.provider.before_final_check = lambda: pr_processor._record_review_feedback_state(path, {new_generation}, set())
    actions = flow.run(public_origin=True)
    assert flow.provider.requests == [(old_generation,)] and flow.model_calls == 2, list(actions)
    state = json.loads(path.read_text())
    assert new_generation in state["delivered_feedback"] and state["pending_feedback"] == []
    flow.provider.before_final_check = None
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    flow.run(public_origin=True)
    assert flow.provider.requests == [(old_generation,)] and flow.model_calls == 2
    assert flow.retained().handoff == HANDOFF_DISPATCHED
    assert new_generation in json.loads(path.read_text())["delivered_feedback"]
    flow.merge.assert_not_called()


@pytest.mark.parametrize("progress", ["head-only", "unrelated-owner-turn"])
def test_branch_progress_without_correlated_repair_never_renews_delivery(flow_env, monkeypatch, progress):
    flow, _ = prepare(flow_env, monkeypatch, initial_delivery="accepted", provider_name="codex-cloud", provider=CompletedRepairProvider())
    old_generation = flow.provider.requests[0][0]
    fid = old_generation.partition(":remediation:")[0]
    flow.head = "d" * 40
    flow.router.head_sha = flow.head
    flow.provider.completed_at = datetime(2026, 12, 6, tzinfo=timezone.utc)
    if progress == "unrelated-owner-turn":
        other = fid + "-unrelated-root"
        flow.provider.completed_repairs[(flow.task_id, other)] = "unrelated-completed-turn"
        flow.activity = {other: pr_processor._cloud_task_remediation_token(flow.provider, flow.task_id, other)}
    actions = flow.run(public_origin=True)
    assert flow.handoffs == 1 and flow.model_calls == 2 and len(flow.reviews) == 2, list(actions)
    assert flow.provider.requests == [(old_generation,)]
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    flow.run(public_origin=True)
    assert flow.handoffs == 1 and flow.model_calls == 2
    flow.merge.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


@pytest.mark.parametrize("change", ["native-verdict", "owner", "head", "base", "contract", "canonical-owner"])
def test_advanced_generation_still_requires_final_current_authority(flow_env, monkeypatch, change):
    flow, _fid, _old_generation, new_generation = prepare_completed_generation(flow_env, monkeypatch)

    def mutate():
        if change == "native-verdict":
            flow.router.review_records[-1]["state"] = "DISMISSED"
        elif change == "owner":
            pr_processor._resolve_cloud_task_origin.return_value = pr_processor.CloudTaskOriginResolution(origin=pr_processor.CloudTaskOrigin("codex-cloud", "other-owner", flow.provider))
        elif change == "head":
            flow.live_head = "f" * 40
        elif change == "base":
            flow.current_base = "e" * 40
        elif change == "contract":
            flow.requirement_text = "Preserve all state even after explicit deletion."
        else:
            snapshot = flow.env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
            flow.env.ledger.record_transition("https://api.github.com", REPO, flow.pr, "independent-close", snapshot.ledger_revision, flow.retained().blocker_ids[0], BlockerDisposition.VERIFIED_CORRECTION, "Independent canonical correction.")

    flow.provider.before_final_check = mutate
    actions = flow.run(public_origin=True)
    assert flow.handoffs == 1 and flow.model_calls == 2, list(actions)
    state = json.loads(pr_processor._cloud_review_repair_state_path(REPO).read_text())
    assert new_generation not in state["delivered_feedback"] + state["pending_feedback"]
    assert flow.retained().handoff != HANDOFF_DISPATCHED
    flow.merge.assert_not_called()


@pytest.mark.parametrize("provider_name", ["claude-routine", "codex-cloud"])
def test_exact_resolved_ordinary_repair_reaches_existing_owner_once(flow_env, monkeypatch, provider_name):
    flow, _ = prepare(flow_env, monkeypatch, provider_name=provider_name)
    original = flow.retained()
    before = flow.env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    sibling_id, _ = flow.env.ledger.admit_blocker(
        "https://api.github.com",
        REPO,
        flow.pr,
        "independent-sibling",
        before.ledger_revision,
        BlockerAdmissionPayload(
            category="IMPLEMENTATION",
            qualified_requirements=(QualifiedRequirement(2401, "REQ-001"),),
            authoritative_boundary="src/state.py",
            incorrect_behavior_or_missing_invariant="Cancellation loses independent metadata.",
            required_correction_outcome="Preserve cancellation metadata.",
            aliases=(BlockerAlias("github_root_comment", "19000"),),
        ),
    )
    flow.extra_threads = (ReviewThread(id="unrelated-sibling", comments=[ReviewThreadComment(database_id=19000, author_login="auto-coder-reviewer[bot]", body="### Auto-Coder adversarial finding\nUnrelated sibling correction")]),)
    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", flow.pr, origin="worker") as execution, patch.object(pr_processor, "_record_pr_stage", wraps=pr_processor._record_pr_stage) as stages:
        actions = flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 1, list(actions)
    assert flow.provider.followups[0][0] == flow.task_id
    assert len(flow.reviews) == 2 and flow.reviews[-1]["event"] == "REQUEST_CHANGES"
    assert flow.reviews[-1].get("comments", []) == []
    assert sum(len(roots) for roots in flow.router.review_roots.values()) == 1
    assert "Unrelated sibling correction" not in flow.handoff_text()
    assert sibling_id not in flow.handoff_text()
    assert flow.retained().blocker_ids == original.blocker_ids
    assert flow.retained().handoff == HANDOFF_DISPATCHED
    assert flow.retained().attempt_sequence > original.attempt_sequence
    snapshot = flow.env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    assert len(snapshot.blockers) == 2 and all(blocker.disposition is BlockerDisposition.OPEN for blocker in snapshot.blockers)
    bundles = flow.env.ledger.get_repair_bundles_for_pr("https://api.github.com", REPO, flow.pr)
    assert len(bundles) == 1 and [item.blocker_id for item in bundles[0].blockers] == original.blocker_ids
    events = [call.args[4] for call in stages.call_args_list if call.args[1] == "pr.repair-delegation"]
    assert any(event.get("handoff") == HANDOFF_DISPATCHED and event.get("blocker_ids") == original.blocker_ids[0] and event.get("resolved_ordinary_root_count") == "1" for event in events)
    observed = collector.get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr)
    rows = evidence_rows([event for event in observed.events if event.execution_id == execution.scope.execution_id and event.stage_id == "pr.repair-delegation"])
    assert any("resolved_ordinary_root_count: 1" in row["facts"] and f"handoff: {HANDOFF_DISPATCHED}" in row["facts"] and original.blocker_ids[0] in row["facts"] for row in rows)
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    again = flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 1 and len(flow.reviews) == 2, list(again)
    assert flow.thread_resolved
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()
    flow.client.reply_to_review_thread.assert_not_called()
    flow.client.update_review_thread_comment.assert_not_called()


@pytest.mark.parametrize("invalid", ["missing", "head", "forged", "dismissed", "approved", "identity", "body", "duplicate", "unreadable"])
def test_resolved_repair_requires_exact_live_native_verdict(flow_env, monkeypatch, invalid):
    flow, _ = prepare(flow_env, monkeypatch)

    def reviews(*_a, **_k):
        records = [dict(item) for item in flow.router.review_records]
        if len(records) < 2:
            return records
        if invalid == "missing":
            return records[:-1]
        if invalid == "unreadable":
            raise RuntimeError("native state unavailable")
        if invalid == "head":
            records[-1]["commit_id"] = "another-head"
        if invalid == "forged":
            records[-1]["user"] = {"login": "lookalike[bot]"}
        if invalid == "dismissed":
            records[-1]["state"] = "DISMISSED"
        if invalid == "approved":
            records[-1]["state"] = "APPROVED"
        if invalid == "identity":
            records[-1]["id"] = None
        if invalid == "body":
            records[-1]["body"] += "\nChanged publication"
        if invalid == "duplicate":
            records.append(dict(records[-1]))
        return records

    flow.client.get_pr_reviews_strict.side_effect = reviews
    actions = flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 0, list(actions)
    flow.env = flow.env.reconstructed()
    flow.run(public_origin=True)
    assert flow.handoffs == 0
    flow.merge.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


@pytest.mark.parametrize("disposition", ["INCONCLUSIVE", "OMITTED"])
def test_resolved_root_state_or_model_label_does_not_authorize_repair(flow_env, monkeypatch, disposition):
    flow, raw = prepare(flow_env, monkeypatch)
    flow.resolve_on_approve = True
    raw["thread_dispositions"] = [] if disposition == "OMITTED" else [{**raw["thread_dispositions"][0], "status": disposition}]
    flow.model_responses = [json.dumps(raw)]
    actions = flow.run(public_origin=True)
    assert flow.handoffs == 0, list(actions)
    flow.merge.assert_not_called()


def test_resolved_root_local_route_remains_unsupported(flow_env, monkeypatch):
    flow, _ = prepare(flow_env, monkeypatch, origin="local")
    before = list(flow.local_executions)
    actions = flow.run(public_origin=True)
    assert flow.local_executions == before, list(actions)
    flow.merge.assert_not_called()


def test_open_root_keeps_existing_delivery_without_resolved_authority(flow_env, monkeypatch):
    flow, _ = prepare(flow_env, monkeypatch, resolved=False)
    # The pending first ordinary result remains sufficient for an open root.
    flow.client.get_pr_reviews_strict.side_effect = lambda *_a, **_k: []
    actions = flow.run(public_origin=True)
    assert flow.model_calls == 1 and flow.handoffs == 1 and len(flow.reviews) == 1, list(actions)
    assert flow.retained().handoff == HANDOFF_DISPATCHED
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


@pytest.mark.parametrize("provider_name", ["claude-routine", "codex-cloud"])
def test_published_resolved_repair_resumes_first_handoff_after_restart(flow_env, monkeypatch, provider_name):
    flow, _ = prepare(flow_env, monkeypatch, provider_name=provider_name)
    flow.quota_hold = True
    actions = flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 0 and len(flow.reviews) == 2, list(actions)
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    flow.quota_hold = False
    with patch.object(pr_processor, "_record_pr_stage", wraps=pr_processor._record_pr_stage) as stages:
        resumed = flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 1 and len(flow.reviews) == 2, list(resumed)
    events = [call.args[4] for call in stages.call_args_list if call.args[1] == "pr.repair-delegation"]
    assert any(event.get("effect") == "adversarial-feedback-replay" and event.get("additional_model_execution") is False and event.get("resolved_ordinary_root_count") == "1" for event in events)
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


@pytest.mark.parametrize("prior", ["accepted", "uncertain"])
@pytest.mark.parametrize("provider_name", ["claude-routine", "codex-cloud"])
def test_new_current_verdict_never_renews_resolved_root_delivery(flow_env, monkeypatch, prior, provider_name):
    flow, _ = prepare(flow_env, monkeypatch, initial_delivery=prior, provider_name=provider_name)
    before_bundles = flow.env.ledger.get_repair_bundles_for_pr("https://api.github.com", REPO, flow.pr)
    flow.provider.completed_at = datetime(2026, 12, 6, tzinfo=timezone.utc)
    if prior == "uncertain":
        flow.provider.delivered_identities.clear()  # provider cannot confirm the first receipt
    actions = flow.run(public_origin=True)
    assert flow.model_calls == 2 and len(flow.reviews) == 2 and flow.handoffs == 1, list(actions)
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 1
    assert flow.env.ledger.get_repair_bundles_for_pr("https://api.github.com", REPO, flow.pr) == before_bundles
    flow.merge.assert_not_called()


@pytest.mark.parametrize("changed", ["head", "base", "contract", "owner", "unsupported-provider", "closed", "invalidated", "canonical-owner", "publisher", "root-author", "truncated", "root-missing", "unknown-state"])
def test_resolved_repair_rechecks_authority_at_delivery(flow_env, monkeypatch, changed):
    flow, _ = prepare(flow_env, monkeypatch)
    send = pr_processor._send_adversarial_validation_feedback_to_cloud_task

    def change_before_delivery(*args, **kwargs):
        if changed == "head":
            flow.live_head = "f" * 40
        elif changed == "base":
            flow.current_base = "e" * 40
        elif changed == "contract":
            flow.requirement_text = "Preserve all state even after explicit deletion."
        elif changed == "owner":
            # Existing origin revalidation refuses an owner changed at transport.
            with patch.object(pr_processor, "_revalidate_cloud_origin", return_value="owning task changed"):
                return send(*args, **kwargs)
        elif changed == "unsupported-provider":
            with patch.object(pr_processor, "_resolve_cloud_task_origin", return_value=pr_processor.CloudTaskOriginResolution(origin=pr_processor.CloudTaskOrigin("unsupported", flow.task_id, flow.provider))):
                return send(*args, **kwargs)
        elif changed in {"closed", "invalidated"}:
            snapshot = flow.env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
            disposition = BlockerDisposition.VERIFIED_CORRECTION if changed == "closed" else BlockerDisposition.AUTHORIZED_INVALIDATION
            flow.env.ledger.record_transition("https://api.github.com", REPO, flow.pr, "independent-close", snapshot.ledger_revision, flow.retained().blocker_ids[0], disposition, "Independent canonical disposition was accepted.")
        elif changed == "canonical-owner":
            snapshot = flow.env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
            flow.env.ledger.admit_blocker(
                "https://api.github.com",
                REPO,
                flow.pr,
                "compound-root-owner",
                snapshot.ledger_revision,
                BlockerAdmissionPayload(
                    category="TEST_ORACLE",
                    qualified_requirements=(QualifiedRequirement(2401, "REQ-001"),),
                    authoritative_boundary="tests/other.py",
                    incorrect_behavior_or_missing_invariant="A distinct regression lacks coverage.",
                    required_correction_outcome="Cover the distinct regression.",
                    aliases=(BlockerAlias("github_root_comment", str(flow.root_id)),),
                ),
            )
        elif changed == "publisher":
            with patch.object(pr_processor, "resolve_reviewer_app_identity", return_value=pr_processor.ReviewerAppIdentity(login="auto-coder-reviewer[bot]", app_id=999999)):
                return send(*args, **kwargs)
        else:
            observe = flow.threads

            def threads():
                current = observe()
                if changed == "root-missing":
                    return ()
                return tuple(replace(thread, comments=[replace(thread.comments[0], author_login="forged[bot]")]) if changed == "root-author" else replace(thread, comments_truncated=True) if changed == "truncated" else replace(thread, is_resolved=None) for thread in current)

            monkeypatch.setattr(flow, "threads", threads)
        return send(*args, **kwargs)

    monkeypatch.setattr(pr_processor, "_send_adversarial_validation_feedback_to_cloud_task", change_before_delivery)
    actions = flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 0, list(actions)
    flow.merge.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


def test_superseded_resolved_repair_cannot_replay(flow_env, monkeypatch):
    flow, _ = prepare(flow_env, monkeypatch)
    flow.quota_hold = True
    flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 0
    pr_processor.AdversarialValidationAttemptRepository(REPO).start(flow.pr, flow.head)
    flow.quota_hold = False
    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    actions = flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 0, list(actions)
    flow.merge.assert_not_called()


def test_native_verdict_is_reread_immediately_before_transport(flow_env, monkeypatch):
    flow, _ = prepare(flow_env, monkeypatch)
    reads = []

    def reviews(*_a, **_k):
        records = [dict(item) for item in flow.router.review_records]
        if len(records) == 2:
            reads.append(records[-1]["id"])
            if len(reads) >= 3:
                records[-1]["state"] = "DISMISSED"
        return records

    flow.client.get_pr_reviews_strict.side_effect = reviews
    actions = flow.run(public_origin=True)
    assert len(reads) == 3 and flow.handoffs == 0, list(actions)
    assert flow.model_calls == 2 and len(flow.reviews) == 2
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


def test_incomplete_native_review_listing_cannot_authorize_delivery(flow_env, monkeypatch):
    flow, _ = prepare(flow_env, monkeypatch)
    reader = object.__new__(GitHubClient)
    reader.token = ""
    monkeypatch.setattr(gh_cache, "COMMENTS_MAX_PAGES", 1)

    def page(*_a, **_k):
        # The exact current verdict is present, but omitted later pages could
        # contain contradictory publication state. Presence is insufficient.
        return [*flow.router.review_records, *({"id": 10000 + index} for index in range(100 - len(flow.router.review_records)))]

    monkeypatch.setattr(gh_cache, "get_ghapi_client", lambda *_a, **_k: SimpleNamespace(pulls=SimpleNamespace(list_reviews=page)))
    monkeypatch.setattr(gh_cache, "_strict_request", lambda *_a, **_k: rest_response(page()))
    flow.client.get_pr_reviews_strict.side_effect = reader.get_pr_reviews_strict
    actions = flow.run(public_origin=True)
    assert flow.model_calls == 2 and flow.handoffs == 0, list(actions)
    flow.merge.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


@pytest.mark.parametrize("sibling", [False, True])
def test_ordinary_resolved_authority_does_not_admit_stale_gate_repair(flow_env, monkeypatch, sibling):
    flow, _ = prepare(flow_env, monkeypatch)
    flow.quota_hold = True
    flow.run(public_origin=True)
    assert flow.model_calls == 2 and len(flow.reviews) == 2 and flow.handoffs == 0
    flow.quota_hold = False
    flow.model_responses = []
    original = flow.retained()
    if sibling:
        flow.extra_threads = (ReviewThread(id="unrelated-unresolved-root", comments=[ReviewThreadComment(database_id=19000, author_login="auto-coder-reviewer[bot]", body="### Auto-Coder adversarial finding\nAn independent sibling correction")]),)
    with patch.object(pr_processor, "retry_pending_stale_review_thread_rollbacks", return_value=["pending-stale-root"]):
        actions = flow.run(entry=lambda: pr_processor._handle_pr_merge(flow.client, REPO, flow.pr_data(), pr_processor.AutomationConfig(), {}, flow.status))
    assert flow.handoffs == 0 and flow.model_calls == 2 and len(flow.reviews) == 2, list(actions)
    assert flow.status.outcome is pr_processor.PRProcessingOutcome.BLOCKED
    assert flow.retained().blocker_ids == original.blocker_ids
    flow.env = flow.env.reconstructed()
    resumed = flow.run()
    # The same exact evidence still admits the approved ordinary route once
    # the independent stale gate no longer blocks processing.
    assert flow.handoffs == 1 and flow.model_calls == 2 and len(flow.reviews) == 2, list(resumed)
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


def test_combined_stale_and_resolved_sender_inputs_fail_before_observation(monkeypatch):
    github = MagicMock()
    authority = MagicMock(return_value=(41,))
    with patch.object(pr_processor, "check_pr_repair_exhaustion", side_effect=AssertionError("No effect admission for mixed modes")):
        result = pr_processor._send_adversarial_validation_feedback_to_cloud_task(REPO, {"number": 7485}, "a" * 40, "report", github, repair_only_thread_ids=("unresolved-root",), resolved_root_authority=authority)
    authority.assert_not_called()
    assert github.mock_calls == []
    assert result.delivered is False and result.wait_reason == pr_processor.WAIT_ASSOCIATION_EVIDENCE


@pytest.mark.parametrize("provider_name", ["codex-cloud", "claude-routine"])
@pytest.mark.parametrize("change", ["unchanged", "head-sha", "base-sha", "head-ref", "base-ref", "head-repo", "base-repo", "closed", "native-supersession", "owner", "root-set", "uncertain", "accepted-bookkeeping"])
def test_resolved_repair_checks_actual_native_sender_callback(flow_env, monkeypatch, provider_name, change):
    from auto_coder.claude_routine_client import ClaudeRoutineClient
    from auto_coder.claude_usage_checker import ClaudeStrictUsageObservation
    from auto_coder.codex_cloud_client import CodexCloudClient
    from auto_coder.codex_wham_client import FollowUpDeliveryOutcome, FollowUpDeliveryResult
    from auto_coder.codex_work_accounting import CodexWorkAccounting, ReconstructionReceipt
    from auto_coder.codex_work_fence import CodexWorkFence
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
    from auto_coder.utils import CommandExecutor
    from tests.test_claude_followup_admission import make_client

    flow, _ = prepare(flow_env, monkeypatch, provider_name=provider_name)
    path = pr_processor._cloud_review_repair_state_path(REPO)
    peer = f"{REPO}#999:{provider_name}:unrelated:peer"
    pr_processor._record_review_feedback_state(path, set(), {peer})
    wire = MagicMock()
    callbacks = []
    quota_observed = []

    def mutate():
        callbacks.append(change)
        assert json.loads(path.read_text())["pending_feedback"] != [peer]
        if provider_name == "claude-routine":
            assert quota_observed
        if change in {"head-sha", "base-sha", "head-ref", "base-ref", "head-repo", "base-repo", "closed"}:
            read = flow.client.get_pull_request_metadata_strict.side_effect

            def metadata(*args, **kwargs):
                live = read(*args, **kwargs)
                if change == "closed":
                    return {**live, "state": "closed"}
                side, field = change.split("-")
                replacement = {"full_name": "another/repository"} if field == "repo" else "d" * 40 if field == "sha" else "retargeted-branch"
                return {**live, side: {**live[side], field: replacement}}

            flow.client.get_pull_request_metadata_strict.side_effect = metadata
        elif change == "native-supersession":
            stale = [dict(review) for review in flow.router.review_records]
            monkeypatch.setattr(gh_cache, "get_ghapi_client", lambda *_a, **_k: SimpleNamespace(pulls=SimpleNamespace(list_reviews=lambda *_a, **_k: stale)))
            original = flow.router.review_records[-1]
            flow.router.review_records.append({**original, "id": original["id"] + 100, "body": original["body"] + "\nSuperseding native verdict"})
        elif change == "owner":
            # Flow.run owns this patch's lifetime. Replacing it with the outer
            # monkeypatch would restore its temporary mock after Flow exits.
            resolver = pr_processor._resolve_cloud_task_origin
            assert isinstance(resolver, MagicMock)
            resolver.return_value = pr_processor.CloudTaskOriginResolution(origin=pr_processor.CloudTaskOrigin(provider_name, "other-existing-owner", flow.provider))
        elif change == "root-set":
            flow.thread_resolved = False

    if provider_name == "codex-cloud":
        slots = ImplementationSlotRepository(REPO, 1)
        owner = ImplementationOwner("issue", 2401)
        assert slots.reserve(owner)
        incarnation = slots.establish_incarnation(owner)
        assert slots.record_implementation_pr(owner, flow.pr)
        consistency = lambda sources: {source: "fixture-v1" for source in sources}
        receipt = ReconstructionReceipt("synthetic-inventory", ("fixture",), ("fixture",), (("fixture", ()),), source_consistency_ids=(("fixture", "fixture-v1"),))
        accounting = CodexWorkAccounting(slots, consistency)
        accounting.initialize_from_receipt(owner, incarnation, receipt)
        monkeypatch.setattr("auto_coder.codex_work_reconstruction.production_codex_reconstructor", lambda *_a: SimpleNamespace(consistency_ids=consistency, reconstruct=lambda: receipt))
        wham = MagicMock()
        wham.resolve_latest_assistant_turn.return_value = flow.task_id + "~assttrn_1"
        wham.reconcile_follow_up.return_value = False
        wire.return_value = FollowUpDeliveryResult(FollowUpDeliveryOutcome.INDETERMINATE if change == "uncertain" else FollowUpDeliveryOutcome.DELIVERED, 502 if change == "uncertain" else 200)
        wham.send_follow_up = wire
        flow.provider = CodexCloudClient(repo_name=REPO)
        flow.provider.wham_client = wham
        monkeypatch.setattr(CodexCloudClient, "get_task", lambda *_a: None)

        execute = CodexWorkFence.execute

        def at_fence(self, identity, send, *args, **kwargs):
            check = kwargs["final_authority_check"]

            def final():
                mutate()
                return check()

            return execute(self, identity, send, *args, **{**kwargs, "final_authority_check": final})

        monkeypatch.setattr(CodexWorkFence, "execute", at_fence)
        if change == "accepted-bookkeeping":
            monkeypatch.setattr(CodexWorkFence, "record_delivery", MagicMock(side_effect=RuntimeError("Bookkeeping failed after accepted wire")))
    else:
        flow.provider = make_client()
        flow.provider.repo_name = REPO
        monkeypatch.setattr(ClaudeRoutineClient, "get_task", lambda *_a: None)

        def usage(*_a, **_k):
            quota_observed.append(True)
            return ClaudeStrictUsageObservation(available=True, detail="eligible")

        monkeypatch.setattr("auto_coder.claude_routine_client.observe_claude_usage_strict", usage)
        wire.return_value = SimpleNamespace(returncode=1 if change == "uncertain" else 0, stdout="", stderr="response unavailable" if change == "uncertain" else "")
        command = CommandExecutor.run_command
        monkeypatch.setattr(CommandExecutor, "run_command", lambda cmd, *a, **k: wire(cmd, *a, **k) if cmd[0] == "claude" else command(cmd, *a, **k))
        send = ClaudeRoutineClient.send_followup

        def at_assignment(self, task_id, message, *, final_authority_check=None):
            assert final_authority_check is not None

            def final():
                mutate()
                return final_authority_check()

            return send(self, task_id, message, final_authority_check=final)

        monkeypatch.setattr(ClaudeRoutineClient, "send_followup", at_assignment)
        if change == "accepted-bookkeeping":

            class FailingBookkeeping(dict):
                def __setitem__(self, key, value):
                    raise RuntimeError("Bookkeeping failed after accepted wire")

            flow.provider.active_sessions = FailingBookkeeping()

    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", flow.pr, origin="worker") as execution:
        actions = flow.run(public_origin=True)
    assert flow.model_calls == 2 and callbacks == [change], list(actions)
    snapshot = collector.get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr)
    rows = evidence_rows([event for event in snapshot.events if event.execution_id == execution.scope.execution_id and event.stage_id == "pr.repair-delegation"])
    assert any(f"handoff: {flow.retained().handoff}" in row["facts"] and "resolved_ordinary_root_count: 1" in row["facts"] for row in rows)
    state = json.loads(path.read_text())
    if change in {"unchanged", "uncertain", "accepted-bookkeeping"}:
        wire.assert_called_once()
        assert (flow.retained().handoff == HANDOFF_DISPATCHED) is (change == "unchanged")
        assert bool(set(state["pending_feedback"]) - {peer}) is (change != "unchanged")
        flow.env = flow.env.reconstructed()
        flow.model_responses = []
        flow.run(public_origin=True)
        wire.assert_called_once()
        assert callbacks == [change]
    else:
        wire.assert_not_called()
        assert state["pending_feedback"] == [peer]
        assert state["delivered_feedback"] == []
        assert flow.retained().handoff != HANDOFF_DISPATCHED
        assert any("definitely not sent" in action for action in actions), list(actions)
        assert any(f"wait_reason: {pr_processor.WAIT_ASSOCIATION_EVIDENCE}" in row["facts"] for row in rows)
        if provider_name == "codex-cloud":
            assert accounting.snapshot(owner, incarnation).operations == ()
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()
    flow.client.reply_to_review_thread.assert_not_called()


def prepare_retained_settlement(flow_env, monkeypatch, *, provider_name="codex-cloud", settlement="verified"):
    def deny_network(*_args, **_kwargs):
        pytest.fail("The retained settlement fixture must use synthetic transports")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(socket, "getaddrinfo", deny_network)
    gap = {
        "requirement_id": "#2401/REQ-001",
        "anchor_path": "src/state.py",
        "anchor_line": 41,
        "status": "OPEN",
        "authoritative_boundary": "src/state.py:reject_invalid_state",
        "invariant": "Invalid stored state must be rejected.",
        "plausible_incorrect_implementation": "Accept invalid stored state silently.",
        "why_tests_still_pass": "The production loader tests exercise valid input only.",
        "material_consequence": "Invalid stored state can enter the application.",
        "focused_regression_scenario": "Load an invalid stored state through the production loader and assert rejection.",
    }
    flow, _ = prepare(flow_env, monkeypatch, resolved=False, gap=gap, provider_name=provider_name, provider=CompletedRepairProvider())
    flow.thread_replies.clear()
    flow.model_responses = []
    retained = flow.retained()
    ordinary = retained.ordinary_correction
    assert ordinary is not None
    assert len(ordinary.restore().open_test_oracle_gaps) == 1
    ledger = flow.env.ledger
    namespace = ("https://api.github.com", REPO, flow.pr)
    snapshot = ledger.get_snapshot(*namespace)
    (settled,) = [blocker for blocker in snapshot.blockers if blocker.category == "TEST_ORACLE"]
    (opened,) = [blocker for blocker in snapshot.blockers if blocker.category == "IMPLEMENTATION"]
    snapshot = ledger.record_transition(
        *namespace,
        "verified-test-oracle",
        snapshot.ledger_revision,
        settled.blocker_id,
        BlockerDisposition.AUTHORIZED_INVALIDATION if settlement == "invalidated" else BlockerDisposition.VERIFIED_CORRECTION,
        "The production loader regression independently passed." if settlement != "missing-evidence" else "",
        reviewed_head_sha=ordinary.head_sha,
        reviewed_base_sha=ordinary.base_sha if settlement != "wrong-base" else "e" * 40,
        review_attempt_id=ordinary.attempt_id,
    )
    settled = snapshot.get_blocker(settled.blocker_id)
    assert settled is not None
    return flow, ordinary, settled, opened


def trace_retained_settlement(flow, *, admission_wait=False):
    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", flow.pr, origin="worker") as execution:
        actions = flow.run(public_origin=True)
    trace = collector.get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr)
    events = [event for event in trace.events if event.execution_id == execution.scope.execution_id]
    if admission_wait:
        (wait,) = [event for event in events if event.stage_id == "pr.adversarial-validation" and event.facts.get("review_disposition") == "RECONCILIATION_WAIT"]
        return actions, wait.facts, evidence_rows([wait])
    events = [event for event in events if event.stage_id == "pr.repair-delegation"]
    (replay,) = [event for event in events if event.facts.get("effect") == "adversarial-feedback-replay"]
    assert replay.facts["additional_model_execution"] is False
    return actions, replay.facts, evidence_rows(events)


@pytest.mark.parametrize(("provider_name", "compound"), [("codex-cloud", False), ("claude-routine", False), ("codex-cloud", True)])
def test_retained_settled_observation_leaves_open_correction_eligible(flow_env, monkeypatch, provider_name, compound):
    flow, ordinary, settled, opened = prepare_retained_settlement(flow_env, monkeypatch, provider_name=provider_name)
    namespace = ("https://api.github.com", REPO, flow.pr)
    if compound:
        ledger = flow.env.ledger
        (root_id,) = settled.get_root_comment_ids()
        (thread,) = [item for item in flow.threads() if item.comments[0].database_id == root_id]
        assert thread.is_resolved is False
        companion_id, _ = ledger.admit_blocker(
            *namespace,
            "compound-settled-root",
            ledger.get_snapshot(*namespace).ledger_revision,
            BlockerAdmissionPayload(
                category="TEST_ORACLE",
                qualified_requirements=(QualifiedRequirement(2401, "REQ-001"),),
                authoritative_boundary="src/state.py:load_fallback",
                incorrect_behavior_or_missing_invariant="Fallback loading has no negative control.",
                required_correction_outcome="Protect the fallback loader with a negative control.",
                aliases=(BlockerAlias("github_root_comment", str(root_id)),),
            ),
        )
    (intent_id,) = flow.env.ledger.get_publication_intent_ids_for_attempt(*namespace, ordinary.attempt_id)
    original_publication = flow.env.ledger.get_publication_recovery_payload(*namespace, intent_id)
    flow.env = flow.env.reconstructed()
    actions, facts, rows = trace_retained_settlement(flow)
    assert flow.handoffs == 1, list(actions)
    assert flow.provider.followups[0][0] == flow.task_id
    assert flow.retained().blocker_ids == [opened.blocker_id]
    assert opened.blocker_id in flow.handoff_text()
    assert settled.blocker_id not in flow.handoff_text()
    if compound:
        assert companion_id not in flow.handoff_text()
        assert companion_id in {item.blocker_id for item in flow.env.ledger.get_snapshot(*namespace).get_open_blockers()}
    assert "Invalid stored state must be rejected" not in flow.handoff_text()
    assert flow.retained().handoff == HANDOFF_DISPATCHED
    assert facts["review_disposition"] == "CORRECTIVE_HANDOFF"
    assert facts["blocker_ids"] == opened.blocker_id
    assert any("handoff: DISPATCHED" in row["facts"] for row in rows)
    flow.run(public_origin=True)
    flow.env = flow.env.reconstructed()
    flow.run(public_origin=True)
    assert (flow.handoffs, flow.model_calls, len(flow.reviews)) == (1, 1, 1)
    assert flow.retained().ordinary_correction == ordinary
    assert flow.router.review_records[-1]["state"] == "CHANGES_REQUESTED"
    assert flow.env.ledger.get_publication_recovery_payload(*namespace, intent_id) == original_publication
    assert flow.env.ledger.get_snapshot(*namespace).get_blocker(settled.blocker_id) == settled
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    flow.client.unresolve_review_thread.assert_not_called()


@pytest.mark.parametrize("case", ["all-settled", "missing-owner", "ambiguous-owner", "invalidated", "missing-evidence", "wrong-base", "unknown-delivery"])
def test_retained_settlement_waits_when_scope_or_delivery_is_unverified(flow_env, monkeypatch, case):
    flow, ordinary, settled, opened = prepare_retained_settlement(flow_env, monkeypatch, settlement=case)
    ledger = flow.env.ledger
    namespace = ("https://api.github.com", REPO, flow.pr)
    snapshot = ledger.get_snapshot(*namespace)
    (alias,) = [alias for alias in opened.aliases if alias.alias_type == ORDINARY_OBSERVATION_ALIAS]
    unknown = ""
    if case == "all-settled":
        ledger.record_transition(
            *namespace,
            "verified-implementation",
            snapshot.ledger_revision,
            opened.blocker_id,
            BlockerDisposition.VERIFIED_CORRECTION,
            "The implementation correction independently passed.",
            reviewed_head_sha=ordinary.head_sha,
            reviewed_base_sha=ordinary.base_sha,
            review_attempt_id=ordinary.attempt_id,
        )
    elif case == "ambiguous-owner":
        ledger.add_alias(*namespace, "ambiguity", snapshot.ledger_revision, settled.blocker_id, alias.alias_type, alias.alias_value)
    elif case == "missing-owner":
        with sqlite3.connect(default_canonical_pr_blocker_db_path()) as connection:
            cursor = connection.execute("DELETE FROM blocker_aliases WHERE blocker_id = ? AND alias_type = ?", (opened.blocker_id, alias.alias_type))
            assert cursor.rowcount == 1
    elif case == "unknown-delivery":
        (thread,) = [thread for thread in flow.threads() if thread.comments[0].database_id in opened.get_root_comment_ids()]
        prefix = f"{REPO}#{flow.pr}:codex-cloud:{flow.task_id}:"
        unknown = pr_processor._review_feedback_identity(prefix, thread, 0) + ":remediation:unconfirmed-older-request"
        pr_processor._record_review_feedback_state(pr_processor._cloud_review_repair_state_path(REPO), set(), {unknown})

    flow.env = flow.env.reconstructed()
    actions, facts, rows = trace_retained_settlement(flow, admission_wait=case == "ambiguous-owner")
    assert (flow.handoffs, flow.model_calls, len(flow.reviews)) == (0, 1, 1), list(actions)
    if case == "ambiguous-owner":
        assert "ambiguous retained ownership" in facts["reason"]
        flow.merge.assert_not_called()
        return
    expected_wait = pr_processor.WAIT_INDETERMINATE if unknown else pr_processor.WAIT_ASSOCIATION_EVIDENCE
    assert facts["review_disposition"] == ("CORRECTION_WAITING" if unknown else "RECONCILIATION_WAIT")
    assert facts["wait_reason"] == expected_wait
    assert any("handoff: WAITING" in row["facts"] and f"wait_reason: {expected_wait}" in row["facts"] for row in rows)
    assert flow.retained().handoff != HANDOFF_DISPATCHED
    if unknown:
        assert pr_processor._load_pending_review_feedback(pr_processor._cloud_review_repair_state_path(REPO)) == {unknown}
    flow.merge.assert_not_called()


@pytest.mark.parametrize("changed", ["reopened", "head", "base", "review", "root", "task", "older-reservation", "settled-native-reopened", "settled-native-missing", "settled-native-ambiguous"])
def test_retained_settlement_rechecks_authority_at_provider_fence(flow_env, monkeypatch, changed):
    flow, _ordinary, settled, opened = prepare_retained_settlement(flow_env, monkeypatch)
    namespace = ("https://api.github.com", REPO, flow.pr)
    path = pr_processor._cloud_review_repair_state_path(REPO)
    callbacks = []
    unknown = set()

    observed_states = []
    if changed.startswith("settled-native-"):
        original_threads = flow.threads
        (settled_root,) = settled.get_root_comment_ids()

        def observe_threads():
            threads = original_threads()
            (thread,) = [item for item in threads if item.comments[0].database_id == settled_root]
            remaining = tuple(item for item in threads if item is not thread)
            if callbacks and changed == "settled-native-missing":
                observed_states.append("missing")
                return remaining
            if callbacks and changed == "settled-native-ambiguous":
                observed_states.append("ambiguous")
                return (*remaining, thread, replace(thread, id="duplicate-settled-root"))
            resolved = not callbacks
            observed_states.append(resolved)
            return (*remaining, replace(thread, is_resolved=resolved))

        monkeypatch.setattr(flow, "threads", observe_threads)

    def mutate():
        callbacks.append(changed)
        (new_reservation,) = pr_processor._load_pending_review_feedback(path)
        if changed == "reopened":
            ledger = flow.env.ledger
            snapshot = ledger.get_snapshot(*namespace)
            ledger.record_transition(*namespace, "reopen-settled", snapshot.ledger_revision, settled.blocker_id, BlockerDisposition.OPEN, "The previous proof was revoked.")
        elif changed == "head":
            flow.live_head = "e" * 40
        elif changed == "base":
            flow.current_base = "e" * 40
        elif changed == "review":
            flow.router.review_records[-1]["state"] = "DISMISSED"
        elif changed == "root":
            (thread,) = [thread for thread in flow.threads() if thread.comments[0].database_id in opened.get_root_comment_ids()]
            flow.extra_threads += (replace(thread, id="ambiguous-native-root"),)
        elif changed == "task":
            pr_processor._resolve_cloud_task_origin.return_value = pr_processor.CloudTaskOriginResolution(origin=pr_processor.CloudTaskOrigin("codex-cloud", "another-task", flow.provider))
        elif changed == "older-reservation":
            unknown.add(new_reservation.partition(":remediation:")[0] + ":remediation:unconfirmed-older-request")
            pr_processor._record_review_feedback_state(path, set(), unknown)

    flow.provider.before_final_check = mutate
    flow.env = flow.env.reconstructed()
    actions, facts, rows = trace_retained_settlement(flow)
    assert callbacks == [changed]
    if changed.startswith("settled-native-"):
        expected = {"settled-native-reopened": False, "settled-native-missing": "missing", "settled-native-ambiguous": "ambiguous"}
        assert observed_states[0] is True and expected[changed] in observed_states
        assert flow.env.ledger.get_snapshot(*namespace).get_blocker(settled.blocker_id) == settled
    assert (flow.handoffs, flow.model_calls, len(flow.reviews)) == (0, 1, 1), list(actions)
    expected_wait = pr_processor.WAIT_INDETERMINATE if unknown else pr_processor.WAIT_ASSOCIATION_EVIDENCE
    assert facts["review_disposition"] == "CORRECTION_WAITING"
    assert facts["wait_reason"] == expected_wait
    assert any("handoff: WAITING" in row["facts"] and f"wait_reason: {expected_wait}" in row["facts"] for row in rows)
    assert any("definitely not sent" in action for action in actions), list(actions)
    if changed == "settled-native-reopened":
        assert any("retained settlement native root evidence changed" in action for action in actions)
    elif changed in {"settled-native-missing", "settled-native-ambiguous"}:
        assert any("retained settlement native root provenance is incomplete or ambiguous" in action for action in actions)
    assert flow.retained().handoff != HANDOFF_DISPATCHED
    assert pr_processor._load_pending_review_feedback(path) == unknown
    assert pr_processor._load_delivered_review_feedback(path) == set()
    flow.merge.assert_not_called()
