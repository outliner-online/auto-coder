"""Stale recovery may deliver only the ordinary producer's canonical generation."""

import json
from contextlib import contextmanager, nullcontext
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
from tests.test_gh_cache_pr_reviews import raw_review_reader  # noqa: F401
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

    before_send = None

    def send_existing_pr_followup(self, task_id, message, target, identities, *, new_effect_authorizer, final_authority_check=None):
        if not new_effect_authorizer():
            return False
        if self.before_send is not None:
            self.before_send(target)
        if final_authority_check is not None and not final_authority_check():
            return False
        return self.send_followup(task_id, message, identities)


@pytest.fixture
def canonical_repair(flow_env, refusal_recovery, raw_review_reader, monkeypatch, request):
    from auto_coder.util import gh_cache

    scenario, _mode, _pr, _stages, _next_checks, _invoke = refusal_recovery
    review_request = gh_cache._strict_request
    # Both strict readers remain on synthetic transports: reviews use the real
    # REST normalizer; rollback/metadata reads retain the receipt fixture.
    monkeypatch.setattr(gh_cache, "_strict_request", lambda method, url, **kwargs: review_request(method, url, **kwargs) if url.split("?")[0].endswith("/reviews") else scenario.transport.strict_request(method, url, **kwargs))
    monkeypatch.setattr(processor, "_reject_unsafe_codex_cloud_pr", lambda _client, _repo, pr, _config: processor.UnsafeCodexCloudPRResult(authoritative_pr_data=pr))
    flow, script, _raw = _historical_root_with_current_violation(flow_env, monkeypatch, "cloud", "missing")
    if hasattr(request, "param"):
        from tests.test_effective_decision_pr_flow import observation_progress_response

        owner = "test-correction" if request.param in {"wrong-owner", "scoped"} else "state-update-discard"
        outcome = "recovery B" if request.param == "boundary" else "Run the state recovery regression through CI."
        response = observation_progress_response(flow.thread_id, owner, (("B", "VIOLATED", "CI omits the recovery regression.", outcome),))
        _raw["requirement_observations"] = json.loads(response)["requirement_observations"]
        if request.param == "scoped":
            finding = _raw["findings"][0]
            _raw["requirement_observations"] = [dict(finding_ref=finding["finding_identity"], requirement_id=finding["requirement_id"], owner_concern_id=owner, outcome="VIOLATED")]
        flow.model_responses = [json.dumps(_raw)]
    scenario.transport.head = flow.head
    flow.provider = BoundedProvider()
    with patch.object(processor, "_dispatch_effective_correction", side_effect=SimulatedCrash), pytest.raises(SimulatedCrash):
        flow.run(closure=script)
    assert flow.retained().ordinary_correction is not None
    assert flow.handoffs == 0
    _reconstruct_flow_stores(flow)
    flow.model_responses = []
    review_reader, review_pages, _review_requests = raw_review_reader
    review_pages[1] = flow.router.review_records

    def invoke(*, stale=True, settled=False, native_change=None, observation_context=None):
        if settled:
            scenario.transport.resolved = False  # Fresh native owner readback, no controller unresolve.

        def entry():
            flow.client.get_pr_reviews_strict.side_effect = review_reader.get_pr_reviews_strict
            flow.client.get_pull_request_repair_metadata_strict.return_value = PullRequestRepairMetadata("feature-branch", flow.live_head or flow.head, "main")
            if native_change is not None:
                flow.client.get_pr_review_threads_strict.side_effect = lambda *_: native_change(list(flow.threads()))
            retry = lambda *_: retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER) if stale or settled else []
            with patch.object(processor, "retry_pending_stale_review_thread_rollbacks", side_effect=retry), observation_context() if observation_context is not None else nullcontext():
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


@pytest.mark.parametrize(
    "case", ["shared-prose-sibling", "ambiguous-shared-prose", "resolved-current", "unknown-current", "no-retained-authority", "missing-causal-alias", "unbound-attempt", "wrong-native-commit", "null-native-commit", "wrong-native-state", "changed-head", "no-owner", "local-route"]
)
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
    elif case == "null-native-commit":
        flow.router.review_records[-1]["commit_id"] = None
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
                elif case == "unknown-current":
                    thread = replace(thread, is_resolved=None)
                elif case == "ambiguous-shared-prose":
                    result.append(replace(thread, id="PRRT_ambiguous_sibling"))
            result.append(thread)
        return result

    invoke(native_change=change)
    assert flow.handoffs == 0
    assert flow.local_executions == []
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()


@pytest.mark.parametrize("when", ["intake", "sender-callback"])
def test_truncated_raw_review_listing_cannot_admit_repair(canonical_repair, raw_review_reader, monkeypatch, when):
    from auto_coder.util import gh_cache

    flow, _scenario, stages, invoke = canonical_repair
    _reader, pages, _requests = raw_review_reader
    monkeypatch.setattr(gh_cache, "COMMENTS_MAX_PAGES", 1)

    def truncate(_target=None):
        pages[1] = [flow.router.review_records[-1]] + [{"id": 90000 + index, "state": "COMMENTED", "body": "Historical discussion", "commit_id": flow.head, "user": {"login": "reviewer"}} for index in range(99)]

    if when == "intake":
        truncate()
    else:
        flow.provider.before_send = truncate
    invoke()
    assert flow.handoffs == 0 and flow.provider.delivered_identities == set()
    assert processor._load_delivered_review_feedback(processor._cloud_review_repair_state_path(REPO)) == set()
    flow.client.add_comment_to_pr.assert_not_called()
    assert all(stage[3].value != "accepted_handoff" for stage in stages if stage[-1].get("phase") == "stale-blocked-review-intake")
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()


@pytest.mark.parametrize("when", ["admission", "sender-callback"])
@pytest.mark.parametrize("change", ["unchanged", "base-ref", "head-ref", "head-sha", "base-sha", "head-repository", "base-repository", "closed", "unreadable-metadata"])
def test_repair_only_target_is_fenced_through_actual_sender(canonical_repair, when, change):
    flow, _scenario, stages, invoke = canonical_repair
    observed_targets = []

    def mutate_target(target=None):
        if target is not None:
            observed_targets.append((target.head_branch, target.base_branch, target.head_sha))
        reduced = flow.client.get_pull_request_repair_metadata_strict.return_value
        metadata = flow.client.get_pull_request_metadata_strict(REPO, flow.pr)
        if change == "base-ref":
            reduced = replace(reduced, base_ref="release")
            metadata["base"]["ref"] = "release"
        elif change == "head-ref":
            reduced = replace(reduced, head_ref="renamed-branch")
            metadata["head"]["ref"] = "renamed-branch"
        elif change == "head-sha":
            reduced = replace(reduced, head_sha="different-head")
            metadata["head"]["sha"] = "different-head"
        elif change == "base-sha":
            metadata["base"]["sha"] = "different-base"
        elif change == "head-repository":
            metadata["head"]["repo"]["full_name"] = "another/repo"
        elif change == "base-repository":
            metadata["base"]["repo"]["full_name"] = "another/repo"
        elif change == "closed":
            metadata["state"] = "closed"
        flow.client.get_pull_request_repair_metadata_strict.return_value = reduced
        flow.client.get_pull_request_metadata_strict.side_effect = RuntimeError("Synthetic unreadable strict metadata") if change == "unreadable-metadata" else lambda *_args, **_kwargs: metadata

    deliver = processor._deliver_adversarial_cloud_feedback

    def retarget_before_admission(*args, **kwargs):
        mutate_target()
        return deliver(*args, **kwargs)

    if when == "sender-callback":
        flow.provider.before_send = mutate_target
        invoke()
        assert observed_targets == [("feature-branch", "main", flow.head)]
    else:
        with patch.object(processor, "_deliver_adversarial_cloud_feedback", side_effect=retarget_before_admission):
            invoke()
    assert flow.handoffs == (1 if change == "unchanged" else 0)
    delivered = processor._load_delivered_review_feedback(processor._cloud_review_repair_state_path(REPO))
    if change == "unchanged":
        assert flow.provider.delivered_identities and delivered
    else:
        assert flow.provider.delivered_identities == set() and delivered == set()
        flow.client.add_comment_to_pr.assert_not_called()
        assert all(stage[3].value != "accepted_handoff" for stage in stages if stage[-1].get("phase") == "stale-blocked-review-intake")
        if when == "sender-callback":
            assert processor._load_pending_review_feedback(processor._cloud_review_repair_state_path(REPO))
    flow.merge.assert_not_called()


@pytest.mark.parametrize("root_count", [1, 300])
def test_repair_only_reviewer_requests_are_bounded_per_observation(canonical_repair, root_count):
    from auto_coder import github_app_reviewer
    from auto_coder.util.gh_cache import ReviewThread, ReviewThreadComment

    flow, _scenario, _stages, invoke = canonical_repair
    real_reviewer = github_app_reviewer.GitHubAppReviewer
    config = github_app_reviewer.ReviewerAppConfig("4765828", "client", flow.env.tmp / "reviewer.pem")

    @contextmanager
    def native_identity():
        def reviewer_factory(_config):
            return real_reviewer(_config, api_url="https://api.github.com", client=flow.router, clock=lambda: 1000.0)

        with (
            patch.object(github_app_reviewer, "load_reviewer_app_config", return_value=config),
            patch.object(github_app_reviewer, "GitHubAppReviewer", side_effect=reviewer_factory),
            patch.object(processor, "resolve_reviewer_app_identity", wraps=github_app_reviewer.resolve_reviewer_app_identity),
        ):
            yield

    extras = [ReviewThread(id=f"PRRT_extra_{index}", comments=[ReviewThreadComment(database_id=9000000 + index, author_login="auto-coder-reviewer[bot]", body="### Auto-Coder adversarial finding\n\nAn unrelated observation.")]) for index in range(root_count)]
    before = len([call for call in flow.router.calls if call[:2] == ("GET", "/app")])
    before_threads = flow.client.get_pr_review_threads_strict.call_count
    before_reviews = flow.client.get_pr_reviews_strict.call_count
    invoke(native_change=lambda threads: threads + extras, observation_context=native_identity)
    requests = [call for call in flow.router.calls if call[:2] == ("GET", "/app")]
    assert len(requests) - before == 7
    assert flow.client.get_pr_review_threads_strict.call_count - before_threads == 6
    assert flow.client.get_pr_reviews_strict.call_count - before_reviews == 4
    assert flow.handoffs == 1


@pytest.mark.parametrize("unready", ["missing-evidence", "pending-publication", "old-head"])
def test_repair_only_unready_retained_evidence_does_not_list_github(canonical_repair, unready):
    flow, _scenario, _stages, invoke = canonical_repair
    store = processor.EffectiveDecisionStore(REPO)
    if unready == "missing-evidence":
        store.update(flow.pr, ordinary_correction=None)
    elif unready == "pending-publication":
        store.update(flow.pr, publication="PENDING")
    else:
        store.update(flow.pr, ordinary_correction=replace(flow.retained().ordinary_correction, head_sha="old-head"))
    flow.client.get_pr_reviews_strict.reset_mock()
    flow.client.get_pr_review_threads_strict.reset_mock()

    @contextmanager
    def forbid_reviewer():
        with patch.object(processor, "resolve_reviewer_app_identity", side_effect=AssertionError("No reviewer requests without retained readiness")):
            yield

    invoke(observation_context=forbid_reviewer)
    assert flow.handoffs == 0
    flow.client.get_pr_reviews_strict.assert_not_called()
    flow.client.get_pr_review_threads_strict.assert_not_called()


@pytest.mark.parametrize("canonical_repair,case", [(case, case) for case in ("current", "changed", "absent", "wrong-owner", "boundary")], indirect=["canonical_repair"])
def test_managed_stale_observation(canonical_repair, case):
    flow, _, stages, invoke = canonical_repair
    resolution = flow.specifications.resolve(flow.client, REPO, flow.pr_data())
    assert resolution.managed_contract is not None
    if case == "changed":
        flow.change_requirement("Preserve a different outcome.")
    elif case == "absent":
        flow.specifications.revisions[REPO, flow.pr] = processor.IssueOracleResolution(error="Missing managed contract", managed_unavailable=True)
    first = invoke()
    _reconstruct_flow_stores(flow)
    invoke()
    assert flow.model_calls == 1 and len(flow.reviews) == 1
    assert len(flow.provider.followups) == (1 if case == "current" else 0), first
    events = [stage[3].value for stage in stages if stage[-1].get("phase") == "stale-blocked-review-intake"]
    if case == "current":
        assert events == ["accepted_handoff", "deferred"]
        assert "Run the state recovery regression through CI." in flow.handoff_text()
        assert flow.provider.delivered_identities
    else:
        assert "accepted_handoff" not in events
        assert not flow.provider.delivered_identities


@pytest.mark.parametrize("canonical_repair", ["scoped"], indirect=True)
def test_published_correction_label_is_scoped_to_ordinary_repair(canonical_repair):
    flow, _, _, invoke = canonical_repair
    evidence = flow.retained().ordinary_correction
    review = evidence.restore()
    (finding,) = review.findings
    (observation,) = review.requirement_observations
    assert finding.finding_identity == "state-update-discard"
    assert finding.correction_identity == observation.owner_concern_id == "test-correction"

    invoke()
    assert flow.provider.followups == []
    assert flow.env.ledger.get_repair_bundles_for_pr("https://api.github.com", REPO, flow.pr) == ()
    _reconstruct_flow_stores(flow)
    actions = invoke(stale=False, settled=True)
    assert flow.handoffs == 1, actions
    (bundle,) = flow.env.ledger.get_repair_bundles_for_pr("https://api.github.com", REPO, flow.pr)
    (target,) = bundle.blockers
    (concern,) = target.outstanding_concerns
    assert concern.concern_id == observation.observation_id
    assert concern.expected_outcome == observation.expected_correction_outcome
    _reconstruct_flow_stores(flow)
    invoke(stale=False)
    assert flow.handoffs == flow.model_calls == len(flow.reviews) == 1
    assert flow.retained().ordinary_correction.payload == evidence.payload
