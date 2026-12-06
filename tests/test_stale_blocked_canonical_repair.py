"""Stale recovery may deliver only the ordinary producer's canonical generation."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from auto_coder import pr_processor as processor
from auto_coder.automation_config import AutomationConfig, PRProcessingOutcome
from auto_coder.review_thread_validation import retry_pending_stale_review_thread_rollbacks
from auto_coder.util.gh_cache import PullRequestRepairMetadata
from tests.test_effective_decision_pr_flow import env  # noqa: F401
from tests.test_effective_decision_pr_flow import flow_env  # noqa: F401
from tests.test_effective_decision_pr_flow import (
    REPO,
    FakeProvider,
    SimulatedCrash,
    _historical_root_with_current_violation,
    _reconstruct_flow_stores,
)
from tests.test_review_thread_closure_receipt import receipt_scenario  # noqa: F401
from tests.test_review_thread_closure_receipt import refusal_recovery  # noqa: F401
from tests.test_review_thread_closure_receipt import (
    PR_NUMBER,
    REPOSITORY,
    THREAD_ID,
    _reopened_refusals,
)


class BoundedProvider(FakeProvider):
    """Synthetic native sender honors the normal last-mile authority callbacks."""

    def send_existing_pr_followup(self, task_id, message, target, identities, *, new_effect_authorizer, final_authority_check=None):
        if not new_effect_authorizer() or (final_authority_check is not None and not final_authority_check()):
            return False
        return self.send_followup(task_id, message, identities)


@pytest.fixture
def canonical_repair(flow_env, refusal_recovery, monkeypatch):
    scenario, _mode, _pr, _stages, _next_checks, _invoke = refusal_recovery
    monkeypatch.setattr(processor, "_reject_unsafe_codex_cloud_pr", lambda _client, _repo, pr, _config: processor.UnsafeCodexCloudPRResult(authoritative_pr_data=pr))
    flow, script, _raw = _historical_root_with_current_violation(flow_env, monkeypatch, "cloud", "missing")
    scenario.transport.head = flow.head
    flow.provider = BoundedProvider()
    with patch.object(processor, "_dispatch_effective_correction", side_effect=SimulatedCrash), pytest.raises(SimulatedCrash):
        flow.run(closure=script)
    assert flow.retained().ordinary_correction is not None
    assert flow.handoffs == 0
    _reconstruct_flow_stores(flow)
    flow.model_responses = []

    def invoke(*, stale=True, settled=False, native_change=None):
        if settled:
            scenario.transport.resolved = False  # Fresh native owner readback, no controller unresolve.

        def entry():
            flow.client.get_pr_reviews_strict.side_effect = lambda *_: flow.router.review_records
            flow.client.get_pull_request_repair_metadata_strict.return_value = PullRequestRepairMetadata("feature-branch", flow.live_head or flow.head, "main")
            if native_change is not None:
                flow.client.get_pr_review_threads_strict.side_effect = lambda *_: native_change(list(flow.threads()))
            retry = lambda *_: retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER) if stale or settled else []
            with patch.object(processor, "retry_pending_stale_review_thread_rollbacks", side_effect=retry):
                actions = processor._handle_pr_merge(flow.client, REPO, flow.pr_data(), AutomationConfig(), {}, flow.status)
            if stale:
                assert flow.status.outcome is PRProcessingOutcome.BLOCKED
                assert scenario.transport.unresolve_attempts == 1
                assert _reopened_refusals(scenario)[THREAD_ID].state == "authorization_refused"
            return actions

        return flow.run(entry=entry, closure=script)

    return flow, scenario, _stages, invoke


def test_current_canonical_handoff_is_shared_with_normal_path(canonical_repair):
    flow, _scenario, stages, invoke = canonical_repair
    with (
        patch.object(processor, "_checkpoint_cloud_review_repair", side_effect=AssertionError("No checkpoint while stale-blocked")),
        patch.object(processor, "_coordinate_pr_review", side_effect=AssertionError("No general review effects")),
        patch.object(processor, "_apply_review_adjudication_effects", side_effect=AssertionError("No adjudication while stale-blocked")),
        patch.object(processor, "_adversarial_feedback_belongs_to_report", side_effect=AssertionError("No paragraph-based selection")),
    ):
        first = invoke()
        _reconstruct_flow_stores(flow)
        invoke()
    assert flow.handoffs == 1, first
    events = [stage for stage in stages if stage[1] == "pr.repair-delegation" and stage[-1].get("phase") == "stale-blocked-review-intake"]
    assert [stage[3].value for stage in events] == ["accepted_handoff", "deferred"]
    assert all(stage[-1]["effect"] == "adversarial-feedback-replay" and stage[-1]["head_sha"] == flow.head for stage in events)
    blocked = [stage for stage in stages if stage[1] == "pr.review-thread-gate" and stage[-1].get("phase") == "stale-rollback-pending"]
    assert len(blocked) == 2 and all(stage[3].value == "blocked" for stage in blocked)
    assert len(flow.reviews) == 1 and flow.model_calls == 1
    assert "Counterexample for finding-a" not in flow.handoff_text()
    invoke(stale=False, settled=True)
    assert flow.handoffs == 1
    assert _reopened_refusals(_scenario) == {}
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()


@pytest.mark.parametrize("outcome", ["accepted", "uncertain"])
def test_normal_generation_cannot_be_redelivered_under_stale_gate(canonical_repair, outcome):
    flow, _scenario, _stages, invoke = canonical_repair
    if outcome == "uncertain":
        flow.provider.lose_next_response = True
        flow.provider.accept = False  # No provider readback can confirm the lost response.
    invoke(stale=False)
    assert flow.handoffs == 1
    _reconstruct_flow_stores(flow)
    before = flow.handoffs
    invoke()
    invoke()
    assert flow.handoffs == before


@pytest.mark.parametrize("case", ["shared-prose-sibling", "ambiguous-shared-prose", "resolved-current", "no-retained-authority", "missing-causal-alias", "unbound-attempt", "wrong-native-commit", "wrong-native-state", "changed-head", "no-owner", "local-route"])
def test_stale_handoff_requires_exact_current_native_root_and_authority(canonical_repair, case):
    flow, _scenario, _stages, invoke = canonical_repair
    if case == "no-retained-authority":
        processor.EffectiveDecisionStore(REPO).update(flow.pr, ordinary_correction=None)
    elif case == "missing-causal-alias":
        from auto_coder.ordinary_correction_references import ORDINARY_OBSERVATION_ALIAS

        with flow.env.ledger._connect() as connection:
            removed = connection.execute("DELETE FROM blocker_aliases WHERE alias_type = ?", (ORDINARY_OBSERVATION_ALIAS,)).rowcount
        assert removed == 1
    elif case == "unbound-attempt":
        flow.router.review_records[-1]["body"] = flow.router.review_records[-1]["body"].replace("auto-coder-adversarial-validation-attempt:v1:", "unbound-attempt:")
    elif case == "wrong-native-commit":
        flow.router.review_records[-1]["commit_id"] = "old-head"
    elif case == "wrong-native-state":
        flow.router.review_records[-1]["state"] = "DISMISSED"
    elif case == "changed-head":
        flow.live_head = "new-head"
    elif case == "no-owner":
        flow.origin_available = False
    elif case == "local-route":
        flow.origin = "local"

    def change(threads):
        result = []
        for thread in threads:
            if thread.id.startswith("PRRT_new_"):
                if case == "shared-prose-sibling":
                    # Same prose, different native identity; no canonical alias binds it.
                    thread = replace(thread, id="PRRT_sibling", comments=[replace(thread.comments[0], database_id=9000001)])
                elif case == "resolved-current":
                    thread = replace(thread, is_resolved=True)
                elif case == "ambiguous-shared-prose":
                    result.append(replace(thread, id="PRRT_ambiguous_sibling"))
            result.append(thread)
        return result

    invoke(native_change=change)
    assert flow.handoffs == 0
    assert flow.local_executions == []
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
