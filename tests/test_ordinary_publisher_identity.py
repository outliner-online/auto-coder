"""Publisher continuity across ordinary review persistence and transport boundaries."""

import json
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from auto_coder import pr_processor
from auto_coder.automation_config import PRProcessingOutcome
from auto_coder.deferred_pr_validation import DeferredPRValidationStore
from auto_coder.effective_decision_application import PUBLICATION_PENDING, DecisionRetentionError, EffectiveDecisionStore, build_retained_record, derive_application, retain_ordinary_correction
from auto_coder.github_app_reviewer import ReviewerAppIdentity, ReviewPublicationResult
from tests.pr_automation_fakes import install_pr_history
from tests.test_accepted_finding_bridge import REPO, Env, env  # noqa: F401
from tests.test_effective_decision_pr_flow import SimulatedCrash, _historical_root_with_current_violation, _reconstruct_flow_stores, flow_env  # noqa: F401
from tests.test_ordinary_correction_retention import ordinary_violation


def retained_ordinary(env, *, version=1, app_id=4765828):
    raw = ordinary_violation(env, 8101)
    projection = env.bridge().project(env.target(8101))
    evidence = retain_ordinary_correction(raw, projection)
    application = derive_application(raw, projection)
    store = EffectiveDecisionStore(REPO)
    store.retain(build_retained_record(application.decision, projection, env.head, env.base, evidence))
    data = json.loads(store.storage_path.read_text())
    data["8101"]["publication_identity_version"] = version
    data["8101"]["publication_publisher_app_id"] = app_id
    store.storage_path.write_text(json.dumps(data))
    return store, raw


@pytest.mark.parametrize("version, saved_app, current_app", [(0, 0, 5792531), (1, 4765828, 5792531), (1, 4765828, 0), (True, 0, 4765828), (1, True, 4765828), (2, 0, 4765828), (1, 4765828, True)])
def test_retained_ordinary_never_sends_under_changed_or_unknown_publisher(env: Env, monkeypatch, version, saved_app, current_app):
    store, raw = retained_ordinary(env, version=version, app_id=saved_app)
    before = store.storage_path.read_bytes()
    send = MagicMock(return_value=ReviewPublicationResult(True, "REQUEST_CHANGES"))
    monkeypatch.setattr(pr_processor, "publish_adversarial_review", send)
    monkeypatch.setattr(pr_processor, "resolve_reviewer_app_identity", lambda _repo: ReviewerAppIdentity(login="reviewer[bot]" if current_app else "", app_id=current_app))
    with pytest.raises(DecisionRetentionError, match="publisher"):
        pr_processor._publish_effective_review(REPO, 8101, env.head, raw, None)
    send.assert_not_called()
    assert store.storage_path.read_bytes() == before
    assert store.load(8101).publication == PUBLICATION_PENDING


@pytest.mark.parametrize("version, saved_app", [(0, 0), (1, 5792531)])
def test_production_ordinary_resumption_holds_without_canonical_intent(flow_env: Env, monkeypatch, version, saved_app):
    flow, script, _ = _historical_root_with_current_violation(flow_env, monkeypatch, "cloud", "missing")
    with patch("auto_coder.pr_processor._publish_effective_review", side_effect=SimulatedCrash), pytest.raises(SimulatedCrash):
        flow.run(closure=script)
    store = EffectiveDecisionStore(REPO)
    data = json.loads(store.storage_path.read_text())
    data[str(flow.pr)]["publication_identity_version"] = version
    data[str(flow.pr)]["publication_publisher_app_id"] = saved_app
    store.storage_path.write_text(json.dumps(data))
    before = store.load(flow.pr)
    assert before is not None and before.publication == PUBLICATION_PENDING
    pending_store = DeferredPRValidationStore(REPO)
    original_pending = pending_store.load(flow.pr)
    assert original_pending is not None
    assert (original_pending.attempt_id, original_pending.attempt_sequence) == (before.attempt_id, before.attempt_sequence)
    assert flow_env.ledger.get_pending_publication_intents("https://api.github.com", REPO, flow.pr) == ()
    _reconstruct_flow_stores(flow)
    flow.model_responses = []
    for force in (False, True):
        actions = flow.run(closure=script, force=force)
        assert any("publisher" in action for action in actions), list(actions)
        assert all("head_observation_unavailable" not in action for action in actions)
        assert flow.reviews == [], list(actions)
        assert flow.status.outcome is (PRProcessingOutcome.FAILED if force else PRProcessingOutcome.DEFERRED)
        assert flow.handoffs == 0 and flow.merge.call_count == 0
        assert flow.model_calls == 1
        if not force:
            held = pending_store.load(flow.pr)
            assert held is not None and held.semantic_identity() == original_pending.semantic_identity()
            assert "publisher_publication_pending" in held.reason
    after = store.load(flow.pr)
    assert after.ordinary_correction == before.ordinary_correction
    assert after.publication == PUBLICATION_PENDING
    assert (after.attempt_id, after.attempt_sequence) == (before.attempt_id, before.attempt_sequence)
    assert (after.publication_identity_version, after.publication_publisher_app_id) == (version, saved_app)


@pytest.mark.parametrize("app_id", [4765828, 5792531])
@pytest.mark.parametrize("already_bound", [False, True])
@pytest.mark.parametrize("with_authority", [False, True])
def test_fresh_or_same_publisher_is_persisted_before_send(env: Env, monkeypatch, app_id, already_bound, with_authority):
    store, raw = retained_ordinary(env, app_id=app_id if already_bound else 0)
    identity = ReviewerAppIdentity(login="reviewer[bot]", app_id=app_id)
    authority = MagicMock() if with_authority else None
    github = MagicMock()
    install_pr_history(github, env.head)
    monkeypatch.setattr(pr_processor, "resolve_reviewer_app_identity", lambda _repo: identity)

    def send(*args, **kwargs):
        current = store.load(8101)
        assert current.publication_publisher_app_id == identity.app_id
        assert current.publication == PUBLICATION_PENDING
        assert kwargs["expected_publisher"] == identity
        assert kwargs["new_effect_authorizer"]() == ""
        if authority is not None:
            assert kwargs["approval_authority"] is authority
        return ReviewPublicationResult(True, "REQUEST_CHANGES")

    publish = MagicMock(side_effect=send)
    monkeypatch.setattr(pr_processor, "publish_adversarial_review", publish)
    assert pr_processor._publish_effective_review(REPO, 8101, env.head, raw, authority, github_client=github).success
    publish.assert_called_once()
    assert store.load(8101).publication == PUBLICATION_PENDING


@pytest.mark.parametrize("version,app_id", [(0, 0), (1, 4765828)])
def test_same_producer_rederivation_preserves_original_publication_identity(env: Env, version, app_id):
    store, _ = retained_ordinary(env, version=version, app_id=app_id)
    record = store.load(8101)
    fresh = replace(record, publication_identity_version=1, publication_publisher_app_id=5792531)
    kept = store.retain(fresh)
    assert (kept.publication_identity_version, kept.publication_publisher_app_id) == (version, app_id)
    assert kept.ordinary_correction == record.ordinary_correction


def test_identity_persistence_failure_suppresses_send(env: Env, monkeypatch):
    store, raw = retained_ordinary(env, app_id=0)
    before = store.storage_path.read_bytes()
    monkeypatch.setattr(pr_processor, "resolve_reviewer_app_identity", lambda _repo: ReviewerAppIdentity("reviewer[bot]", 4765828))
    monkeypatch.setattr(EffectiveDecisionStore, "_write", lambda *a: (_ for _ in ()).throw(OSError("synthetic storage failure")))
    send = MagicMock()
    monkeypatch.setattr(pr_processor, "publish_adversarial_review", send)
    with pytest.raises(DecisionRetentionError, match="publisher"):
        pr_processor._publish_effective_review(REPO, 8101, env.head, raw, None)
    send.assert_not_called()
    assert store.storage_path.read_bytes() == before


def test_publisher_binding_refuses_a_replaced_producer(env: Env):
    store, _ = retained_ordinary(env, app_id=0)
    expected = store.load(8101)
    store.save(replace(expected, attempt_sequence=expected.attempt_sequence + 1))
    before = store.storage_path.read_bytes()
    with pytest.raises(DecisionRetentionError, match="publisher target changed"):
        store.pin_publication_publisher(expected, 4765828)
    assert store.storage_path.read_bytes() == before


def test_selected_transport_must_match_the_pinned_publisher(env: Env, monkeypatch):
    from auto_coder import github_app_reviewer

    store, raw = retained_ordinary(env)
    reviewer = MagicMock()
    reviewer.get_identity.return_value = ReviewerAppIdentity("new-reviewer[bot]", 5792531)
    monkeypatch.setattr(github_app_reviewer, "load_reviewer_app_config", lambda **kwargs: object())
    monkeypatch.setattr(github_app_reviewer, "GitHubAppReviewer", lambda *a, **k: reviewer)
    result = github_app_reviewer.publish_adversarial_review(REPO, 8101, env.head, raw, ledger=env.ledger, expected_publisher=ReviewerAppIdentity("reviewer[bot]", 4765828))
    assert not result.success and result.policy_refusal
    reviewer.publish.assert_not_called()
    assert store.load(8101).publication == PUBLICATION_PENDING


def test_stale_writer_cannot_erase_a_publisher_binding(env: Env, monkeypatch):
    store, _ = retained_ordinary(env, app_id=0)
    stale = store.load(8101)
    EffectiveDecisionStore(REPO).pin_publication_publisher(stale, 4765828)
    monkeypatch.setattr(store, "load", lambda _pr: stale)
    store.retain(replace(stale, wait_reason="later bookkeeping"))
    kept = EffectiveDecisionStore(REPO).load(8101)
    assert kept.publication_publisher_app_id == 4765828
    assert kept.ordinary_correction == stale.ordinary_correction


def test_concurrent_initial_bindings_choose_only_one_publisher(env: Env):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    store, _ = retained_ordinary(env, app_id=0)
    record = store.load(8101)
    barrier = Barrier(2)

    def bind(app_id):
        barrier.wait(timeout=5)
        try:
            return EffectiveDecisionStore(REPO).pin_publication_publisher(record, app_id).publication_publisher_app_id
        except DecisionRetentionError:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(bind, [4765828, 5792531]))
    winners = [x for x in results if x is not None]
    assert len(winners) == 1
    assert store.load(8101).publication_publisher_app_id == winners[0]


def test_different_attempt_cannot_use_retained_publisher_authority(env: Env, monkeypatch):
    store, raw = retained_ordinary(env)
    before = store.storage_path.read_bytes()
    send = MagicMock()
    monkeypatch.setattr(pr_processor, "publish_adversarial_review", send)
    with pytest.raises(DecisionRetentionError, match="publisher target changed"):
        pr_processor._publish_effective_review(REPO, 8101, env.head, replace(raw, attempt_sequence=raw.attempt_sequence + 1), None)
    send.assert_not_called()
    assert store.storage_path.read_bytes() == before


@pytest.mark.parametrize("version,app_id", [(0, 0), (1, 4765828)])
def test_changed_head_does_not_erase_unknown_or_attempted_publication(env: Env, monkeypatch, version, app_id):
    store, raw = retained_ordinary(env, version=version, app_id=app_id)
    before = store.storage_path.read_bytes()
    send = MagicMock()
    monkeypatch.setattr(pr_processor, "publish_adversarial_review", send)
    with pytest.raises(DecisionRetentionError, match="publisher.*another target"):
        pr_processor._publish_effective_review(REPO, 8101, "changed-head", raw, None)
    send.assert_not_called()
    assert store.storage_path.read_bytes() == before


@pytest.mark.parametrize("version,app_id", [(0, 0), (1, 4765828)])
def test_discussion_invalidation_preserves_uncertain_publication(env: Env, monkeypatch, version, app_id):
    env.ledger.initialize_namespace("https://api.github.com", REPO, 8101)
    monkeypatch.setattr(pr_processor, "CanonicalPRBlockerLedger", lambda: env.ledger)
    store, _ = retained_ordinary(env, version=version, app_id=app_id)
    before = store.storage_path.read_bytes()
    with pytest.raises(DecisionRetentionError, match="publisher.*pending"):
        pr_processor._invalidate_retained_discussion_authority(REPO, 8101, ("discussion",))
    assert store.storage_path.read_bytes() == before


def test_stale_discussion_clear_cannot_erase_new_publisher_binding(env: Env):
    store, _ = retained_ordinary(env, app_id=0)
    stale_clear = replace(store.load(8101), ordinary_correction=None)
    EffectiveDecisionStore(REPO).pin_publication_publisher(store.load(8101), 4765828)
    before = store.storage_path.read_bytes()
    with pytest.raises(DecisionRetentionError, match="publisher.*pending"):
        store.save(stale_clear)
    assert store.storage_path.read_bytes() == before


@pytest.mark.parametrize("confirmed", [False, True])
def test_discussion_invalidation_allows_confirmed_or_provably_unsent(env: Env, monkeypatch, confirmed):
    env.ledger.initialize_namespace("https://api.github.com", REPO, 8101)
    monkeypatch.setattr(pr_processor, "CanonicalPRBlockerLedger", lambda: env.ledger)
    from auto_coder.effective_decision_application import PUBLICATION_CONFIRMED

    store, _ = retained_ordinary(env, app_id=4765828 if confirmed else 0)
    if confirmed:
        store.update(8101, publication=PUBLICATION_CONFIRMED)
    pr_processor._invalidate_retained_discussion_authority(REPO, 8101, ("discussion",))
    retained = store.load(8101)
    assert retained.ordinary_correction is None
    assert retained.discussion_revalidation_thread_ids == ["discussion"]
    assert retained.publication == (PUBLICATION_CONFIRMED if confirmed else PUBLICATION_PENDING)


@pytest.mark.parametrize("version,saved_app", [(0, 0), (1, 4765828)])
def test_production_discussion_change_keeps_uncertain_publisher_hold(flow_env: Env, monkeypatch, version, saved_app):
    from auto_coder.adversarial_validator import ReviewThreadDisposition
    from auto_coder.ordinary_closure_evidence import serialize_ordinary_result

    flow, script, _ = _historical_root_with_current_violation(flow_env, monkeypatch, "cloud", "missing")
    with patch("auto_coder.pr_processor._publish_effective_review", side_effect=SimulatedCrash), pytest.raises(SimulatedCrash):
        flow.run(closure=script)
    store = EffectiveDecisionStore(REPO)
    data = json.loads(store.storage_path.read_text())
    record = data[str(flow.pr)]
    ordinary = store.load(flow.pr).ordinary_correction
    raw = ordinary.restore()
    raw.thread_dispositions = [ReviewThreadDisposition(thread_id=flow.thread_id, status="ADDRESSED", discussion_evidence_digest="original-discussion")]
    record["ordinary_correction"]["payload"] = serialize_ordinary_result(raw)
    record["ordinary_correction"]["requires_strong_policy"] = False
    record["publication_identity_version"] = version
    record["publication_publisher_app_id"] = saved_app
    store.storage_path.write_text(json.dumps(data))
    before = store.load(flow.pr)
    pending_store = DeferredPRValidationStore(REPO)
    original_pending = pending_store.load(flow.pr)
    assert original_pending is not None
    assert (original_pending.attempt_id, original_pending.attempt_sequence) == (before.attempt_id, before.attempt_sequence)
    assert flow_env.ledger.get_pending_publication_intents("https://api.github.com", REPO, flow.pr) == ()
    monkeypatch.setattr(pr_processor, "substantive_discussion_digest", lambda *_args: "changed-discussion")
    _reconstruct_flow_stores(flow)
    flow.model_responses = []
    for force in (False, True):
        actions = flow.run(closure=script, force=force)
        assert any("publisher" in action and "pending" in action for action in actions), list(actions)
        assert all("head_observation_unavailable" not in action for action in actions)
        assert flow.reviews == []
        assert flow.handoffs == 0 and flow.merge.call_count == 0
        assert flow.model_calls == 1
        if not force:
            held = pending_store.load(flow.pr)
            assert held is not None and held.semantic_identity() == original_pending.semantic_identity()
            if version == 0:
                assert flow.status.outcome is PRProcessingOutcome.DEFERRED
                assert "publisher_publication_pending" in held.reason
        after = store.load(flow.pr)
        assert after.ordinary_correction == before.ordinary_correction
        assert after.publication == PUBLICATION_PENDING
        assert (after.publication_identity_version, after.publication_publisher_app_id) == (version, saved_app)


def test_preflight_failure_releases_only_the_new_binding(env: Env, monkeypatch):
    store, raw = retained_ordinary(env, app_id=0)
    original = store.load(8101)
    identity = ReviewerAppIdentity("reviewer[bot]", 4765828)
    monkeypatch.setattr(pr_processor, "resolve_reviewer_app_identity", lambda _repo: identity)

    def fail_before_transmission(*_args, **_kwargs):
        assert store.load(8101).publication_publisher_app_id == identity.app_id
        return ReviewPublicationResult(False, "REQUEST_CHANGES", "Payload rejected before transmission", definitely_not_sent=True)

    send = MagicMock(side_effect=fail_before_transmission)
    monkeypatch.setattr(pr_processor, "publish_adversarial_review", send)
    result = pr_processor._publish_effective_review(REPO, 8101, env.head, raw, None, github_client=MagicMock())
    retained = store.load(8101)

    assert result.success is False and result.definitely_not_sent is True
    send.assert_called_once()
    assert retained.publication == PUBLICATION_PENDING
    assert retained.publication_publisher_app_id == 0
    assert retained.ordinary_correction == original.ordinary_correction
    assert retained.publication_producer == original.publication_producer


def test_preflight_failure_never_releases_an_earlier_binding(env: Env, monkeypatch):
    store, raw = retained_ordinary(env, app_id=4765828)
    original = store.storage_path.read_bytes()
    identity = ReviewerAppIdentity("reviewer[bot]", 4765828)
    monkeypatch.setattr(pr_processor, "resolve_reviewer_app_identity", lambda _repo: identity)
    send = MagicMock(return_value=ReviewPublicationResult(False, "REQUEST_CHANGES", "Current call never transmitted", definitely_not_sent=True))
    monkeypatch.setattr(pr_processor, "publish_adversarial_review", send)

    result = pr_processor._publish_effective_review(REPO, 8101, env.head, raw, None, github_client=MagicMock())

    assert result.definitely_not_sent is True
    send.assert_called_once()
    assert store.storage_path.read_bytes() == original
    assert store.load(8101).publication_publisher_app_id == identity.app_id


@pytest.mark.parametrize("certainty", [False, 1, "true"])
def test_unproven_publication_keeps_the_new_binding(env: Env, monkeypatch, certainty):
    store, raw = retained_ordinary(env, app_id=0)
    identity = ReviewerAppIdentity("reviewer[bot]", 4765828)
    monkeypatch.setattr(pr_processor, "resolve_reviewer_app_identity", lambda _repo: identity)
    monkeypatch.setattr(pr_processor, "publish_adversarial_review", lambda *_args, **_kwargs: ReviewPublicationResult(False, "REQUEST_CHANGES", "Uncertain publication", definitely_not_sent=certainty))

    pr_processor._publish_effective_review(REPO, 8101, env.head, raw, None, github_client=MagicMock())

    assert store.load(8101).publication_publisher_app_id == identity.app_id
    assert store.load(8101).publication == PUBLICATION_PENDING


def test_releasing_untransmitted_binding_preserves_the_complete_review(env: Env):
    store, _ = retained_ordinary(env)
    before = store.load(8101)

    store.release_untransmitted_publisher(before)

    after = store.load(8101)
    assert after.publication_publisher_app_id == 0
    assert replace(after, publication_publisher_app_id=before.publication_publisher_app_id, updated_at=before.updated_at) == before


@pytest.mark.parametrize("race", ["producer", "bookkeeping"])
def test_untransmitted_release_refuses_a_changed_snapshot(env: Env, race):
    store, _ = retained_ordinary(env)
    original = store.load(8101)
    if race == "producer":
        store.save(replace(original, attempt_sequence=original.attempt_sequence + 1))
    else:
        store.update(8101, wait_reason="Peer bookkeeping already advanced")
    before = store.storage_path.read_bytes()

    with pytest.raises(DecisionRetentionError):
        store.release_untransmitted_publisher(original)

    assert store.storage_path.read_bytes() == before


@pytest.mark.parametrize("version,app_id", [(0, 4765828), (True, 4765828), (1, 0), (1, True)])
def test_untransmitted_release_refuses_unproven_original_binding(env: Env, version, app_id):
    store, _ = retained_ordinary(env, version=version, app_id=app_id)
    before = store.storage_path.read_bytes()

    with pytest.raises(DecisionRetentionError):
        store.release_untransmitted_publisher(store.load(8101))

    assert store.storage_path.read_bytes() == before


def test_repeated_payload_failure_does_not_strand_a_new_head(flow_env: Env, monkeypatch):
    import httpx

    from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
    from auto_coder.execution_trace import get_trace_collector
    from tests.test_dashboard_observability import _mounted_detail
    from tests.test_deferred_pr_validation import _flow
    from tests.test_effective_decision_application import RouterClient

    flow, _ = _flow(flow_env, monkeypatch, 9421, "NEEDS_FIX")
    flow.auto_status = True
    valid_response = flow.model_responses[0]

    class MissingDiffRouter(RouterClient):
        diff_available = False

        def request(self, method, url, **kwargs):
            if method == "GET" and url.split("?", 1)[0].endswith("/files") and not self.diff_available:
                self.calls.append((method, url, kwargs.get("json")))
                return httpx.Response(200, json=[{"filename": "src/state.py", "patch": None}], request=httpx.Request(method, url))
            return super().request(method, url, **kwargs)

    flow.router = MissingDiffRouter(flow.head)

    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", flow.pr, "untransmitted-publication-regression"):
        first = flow.run()
    original = flow.retained()
    assert original is not None and original.ordinary_correction is not None, first
    assert original.publication == PUBLICATION_PENDING
    assert original.publication_publisher_app_id == 0
    assert flow.model_calls == 1 and flow.reviews == [] and flow.handoffs == 0
    assert flow.env.ledger.get_pending_publication_intents("https://api.github.com", REPO, flow.pr) == ()
    flow.merge.assert_not_called()
    events = collector.get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr).events
    failures = [event for event in events if event.stage_id == "pr.adversarial-validation" and (event.facts or {}).get("phase") == "publication"]
    assert len(failures) == 1
    assert failures[0].outcome == "failed"
    assert failures[0].facts["definitely_not_sent"] is True
    assert failures[0].facts["attempt_id"] == original.attempt_id
    with patch("auto_coder.dashboard.ui") as ui:
        _mounted_detail(ui, "pr", flow.pr)
    rows = [row for call in ui.table.call_args_list for row in call.kwargs.get("rows", []) if "facts" in row]
    rendered = [row for row in rows if "definitely_not_sent" in row["facts"]]
    assert rendered
    assert any(row["outcome"] == "failed" and original.attempt_id in row["facts"] for row in rendered)

    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    second = flow.run()
    retried = flow.retained()
    assert retried.publication_publisher_app_id == 0, second
    assert retried.ordinary_correction == original.ordinary_correction
    assert flow.model_calls == 1 and flow.reviews == [] and flow.handoffs == 0, second
    flow.merge.assert_not_called()

    flow.env = flow.env.reconstructed()
    flow.head = "b" * 40
    flow.router.head_sha = flow.head
    flow.router.diff_available = True
    flow.model_responses = [valid_response]
    third = flow.run()

    assert flow.model_calls == 2, third
    assert len(flow.reviews) == 1, third
    assert flow.reviews[0]["commit_id"] == flow.head
    assert flow.reviews[0]["event"] == "REQUEST_CHANGES"
    assert flow.handoffs == 1, third
    assert flow.retained().head_sha == flow.head
    assert flow.retained().publication == "CONFIRMED"
    assert AdversarialValidationAttemptRepository(REPO).latest_published_sequence(flow.pr, original.head_sha) == 0
    flow.merge.assert_not_called()


def test_ambiguous_review_transport_keeps_old_head_publication_held(flow_env: Env, monkeypatch):
    from tests.test_deferred_pr_validation import _flow

    flow, _ = _flow(flow_env, monkeypatch, 9422, "NEEDS_FIX")
    flow.auto_status = True
    assert flow.router is not None
    flow.router.review_failure = ConnectionError("The review response is unavailable")

    first = flow.run()
    original = flow.retained()
    assert original is not None and original.ordinary_correction is not None, first
    assert original.publication == PUBLICATION_PENDING
    assert original.publication_publisher_app_id == 4765828
    assert len(flow.reviews) == 1 and flow.router.review_records == []
    assert flow.model_calls == 1 and flow.handoffs == 0
    assert len(flow.env.ledger.get_pending_publication_intents("https://api.github.com", REPO, flow.pr)) == 1
    flow.merge.assert_not_called()

    flow.env = flow.env.reconstructed()
    flow.head = "b" * 40
    flow.router.head_sha = flow.head
    flow.router.review_failure = None
    flow.model_responses = []
    second = flow.run()

    assert flow.status.outcome in {PRProcessingOutcome.DEFERRED, PRProcessingOutcome.FAILED}, second
    assert any("publication" in action.lower() for action in second), second
    assert flow.retained() == original
    assert len(flow.reviews) == 1 and flow.router.review_records == []
    assert flow.model_calls == 1 and flow.handoffs == 0
    flow.merge.assert_not_called()


@pytest.mark.parametrize("lose_response", [False, True])
def test_unchanged_file_finding_publishes_all_roots_and_resumes_without_duplicates(flow_env: Env, monkeypatch, lose_response):
    import httpx

    from tests.test_deferred_pr_validation import _flow
    from tests.test_effective_decision_application import RouterClient

    class ReviewResponseRouter(RouterClient):
        lose_next_response = False

        def request(self, method, url, **kwargs):
            response = super().request(method, url, **kwargs)
            if method == "POST" and url.endswith("/reviews") and self.lose_next_response:
                self.lose_next_response = False
                raise httpx.ReadTimeout("The accepted review response was lost", request=response.request)
            return response

    flow, _ = _flow(flow_env, monkeypatch, 9423, "NEEDS_FIX")
    flow.auto_status = True
    payload = json.loads(flow.model_responses[0])
    outside = dict(payload["findings"][0])
    outside.update(
        finding_identity="unchanged-runtime-dispatch",
        correction_identity="repair-runtime-dispatch",
        violated_requirement="Preserve state through the existing dispatcher",
        reachability="src/auto_coder/jules_engine.py:156",
        required_behavior="The existing dispatcher must preserve the current state",
        actual_behavior="The unchanged dispatcher discards the selected state",
        evidence="src/state.py calls the existing dispatcher and loses the second value",
        counterexample="Calling the unchanged dispatcher loses the selected value",
        anchor_path="src/auto_coder/jules_engine.py",
        anchor_line=156,
        anchor_side="RIGHT",
    )
    payload["findings"].append(outside)
    flow.model_responses = [json.dumps(payload)]
    flow.router = ReviewResponseRouter(flow.head)
    flow.router.lose_next_response = lose_response
    flow.client.get_pr_reviews_strict.side_effect = lambda *_args, **_kwargs: list(flow.router.review_records)

    first = flow.run()

    assert flow.model_calls == 1 and len(flow.reviews) == 1 and flow.handoffs == 1, first
    assert len(flow.router.review_records) == 1
    assert flow.reviews[0]["event"] == "REQUEST_CHANGES"
    assert flow.reviews[0]["commit_id"] == flow.head
    assert len(flow.reviews[0]["comments"]) == 2
    roots = next(iter(flow.router.review_roots.values()))
    assert len(roots) == 2 and all(root["path"] == "src/state.py" for root in roots)
    outside_root = next(root for root in roots if "unchanged dispatcher discards" in root["body"])
    assert "src/auto_coder/jules_engine.py:156" in outside_root["body"]
    assert "attachment" in outside_root["body"].lower()
    snapshot = flow.env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    outside_blocker = next(blocker for blocker in snapshot.get_open_blockers() if "jules_engine.py" in blocker.authoritative_boundary)
    assert outside_blocker.authoritative_boundary == outside["anchor_path"]
    assert outside_root["id"] in outside_blocker.get_root_comment_ids()
    assert f"Blocker identity: `{outside_blocker.blocker_id}`" in outside_root["body"]
    assert flow.retained().publication == "CONFIRMED"
    original_ids = sorted(root["id"] for root in roots)
    flow.merge.assert_not_called()

    flow.env = flow.env.reconstructed()
    flow.model_responses = []
    second = flow.run()

    assert flow.model_calls == 1 and len(flow.reviews) == 1 and flow.handoffs == 1, second
    assert len(flow.router.review_records) == 1
    assert sorted(root["id"] for entries in flow.router.review_roots.values() for root in entries) == original_ids
    assert flow.env.ledger.get_pending_publication_intents("https://api.github.com", REPO, flow.pr) == ()
    flow.merge.assert_not_called()
