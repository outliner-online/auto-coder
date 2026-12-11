"""Cross-route Codex delivery through retained review ownership and WHAM receipts."""

import hashlib
import json
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from auto_coder import pr_processor as processor
from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.adversarial_validator import format_adversarial_finding_comment, format_adversarial_validation_comment, format_test_oracle_gap_comment, parse_adversarial_validation_response
from auto_coder.automation_config import AutomationConfig
from auto_coder.canonical_pr_blocker_ledger import AssociationAmbiguityError, BlockerDisposition, CanonicalPRBlockerLedger
from auto_coder.cloud_manager import CloudTaskBinding
from auto_coder.codex_cloud_client import CodexCloudClient
from auto_coder.codex_wham_client import CodexWhamClient, FollowUpDeliveryOutcome, FollowUpDeliveryResult, WhamTurn
from auto_coder.ordinary_closure_evidence import deserialize_ordinary_result, serialize_ordinary_result
from auto_coder.ordinary_correction_references import build_correction_reference_context
from auto_coder.util.gh_cache import ReviewThread, ReviewThreadComment
from tests.codex_review_fakes import completed_request
from tests.test_adversarial_validator import _demonstrated_finding_with_anchor
from tests.test_codex_cloud_pr_review_flow import _github_client, _pr_data
from tests.test_effective_decision_application import RouterClient, reviewer_for

REPO = "owner/repo"
PR = 5262
API = "https://api.github.com"
TASK = "task_e_review5262"
HEAD = "a" * 40


@pytest.mark.parametrize(
    "case",
    [
        "same",
        "absent",
        "unverified",
        "other_task",
        "later",
        "matched_later",
        "unrelated_graph",
        "ambiguous",
        "unavailable_history",
        "edited_wording",
        "tampered_binding",
        "running",
        "distinct",
        "gap",
        "forged_root",
        "unknown",
        "unknown_later",
        "unknown_native_lost",
        "settled_sibling",
        "settled_sibling_overlap",
        "settled_gap",
        "settled_gap_overlap",
    ],
)
def test_confirmed_cross_route_review_repair_after_reconstruction(tmp_path, monkeypatch, case):
    pr = _pr_data(HEAD)
    github = _github_client(HEAD)
    github.get_pull_request_metadata_strict.return_value = {**pr, "state": "open"}
    github.add_comment_to_pr.side_effect = RuntimeError("403: optional notice refused")
    unknown = case.startswith("unknown")
    outcome = FollowUpDeliveryOutcome.INDETERMINATE if unknown else FollowUpDeliveryOutcome.DELIVERED
    transport = MagicMock(return_value=FollowUpDeliveryResult(outcome, 503 if unknown else 200))
    native_path = tmp_path / "native.json"
    delivery_path = tmp_path / "delivery.json"
    task = TASK
    turns = [WhamTurn(id=f"{task}~assttrn_A", role="assistant", status="completed", created_at="1", raw_data={"parent": None})]
    config = MagicMock(quota_selection_strategy="surplus")
    config.get_backend_config.return_value = None
    monkeypatch.setattr("auto_coder.codex_cloud_client.get_llm_config", lambda **_kwargs: config)
    monkeypatch.setattr("auto_coder.codex_cloud_client._codex_followup_state_path", lambda _repo: native_path)
    monkeypatch.setattr(processor, "_cloud_review_repair_state_path", lambda _repo: delivery_path)

    def reconstruct():
        codex = CodexCloudClient(repo_name=REPO)
        codex.wham_client = CodexWhamClient()
        codex.wham_client.get_task_turns = MagicMock(return_value=turns)
        codex.wham_client.reconcile_follow_up = MagicMock(return_value=False)
        codex.wham_client.send_follow_up = transport
        return codex

    client = reconstruct()
    monkeypatch.setattr("auto_coder.cloud_manager.CloudManager.get_binding", lambda *_args: CloudTaskBinding("codex-cloud", task))
    monkeypatch.setattr("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", lambda *_args, **_kwargs: client)
    router = RouterClient(HEAD)
    reviewer = reviewer_for(tmp_path, monkeypatch, router)
    reviewer._api_url = API
    monkeypatch.setattr(processor, "resolve_reviewer_app_identity", lambda _repo: reviewer.get_identity())

    descriptions = (
        "The update path drops a confirmed value.",
        "The read path ignores the stored value.",
    )
    sources = [ReviewThread(id=f"ordinary-{i}", comments=[ReviewThreadComment(database_id=100 + i, body=body, author_login="external-reviewer")]) for i, body in enumerate(descriptions)]
    github.get_pr_review_threads_strict.return_value = sources
    first = processor._delegate_cloud_review_thread_repair(REPO, pr, github, tuple(sources))
    assert first.delivered is not unknown, list(first)
    assert github.add_comment_to_pr.call_count == (0 if unknown else 1)
    assert transport.call_count == 1
    prefix = f"{REPO}#{PR}:codex-cloud:{TASK}:"
    source_ids = {processor._review_feedback_identity(prefix, thread, 0) for thread in sources}
    assert processor._load_delivered_review_feedback(delivery_path) == (set() if unknown else source_ids)
    native_first = json.loads(native_path.read_text())
    assert {row["logical_identity"] for row in native_first.values()} == source_ids
    assert {row["status"] for row in native_first.values()} == {outcome.value}
    if case == "unknown_native_lost":
        native_path.unlink()

    client = reconstruct()
    if case == "other_task":
        task = "task_e_other5262"
        pr["body"] = f"Fixes #42\n\nhttps://chatgpt.com/codex/tasks/{task}"
        turns[:] = [WhamTurn(id=f"{task}~assttrn_A", role="assistant", status="completed", created_at="1")]
    if case in {"later", "running", "unknown_later"}:
        turns.append(WhamTurn(id=f"{task}~assttrn_B", role="assistant", status="running" if case == "running" else "completed", created_at="2"))
    if case in {"matched_later", "unrelated_graph", "ambiguous"}:
        prompt = transport.call_args.kwargs["prompt"] if case != "unrelated_graph" else "Inspect an unrelated task concern"
        turns.extend(completed_request(task, prompt))
        if case == "ambiguous":
            turns.append(WhamTurn(id=f"{task}~other_user", role="user", status="completed", raw_data={"parent": turns[0].id, "input_items": [{"type": "message", "role": "user", "content": [{"content_type": "text", "text": "Unrelated sibling request"}]}]}))
    if case == "unavailable_history":
        client.wham_client.get_task_turns.side_effect = RuntimeError("Synthetic history outage")

    ledger = CanonicalPRBlockerLedger()
    context = build_correction_reference_context(ledger.get_snapshot(API, REPO, PR), HEAD, "base-1")
    assert {entry.original_native_finding_id for entry in context.external_review_context} == {100, 101}
    attempts = AdversarialValidationAttemptRepository(REPO)
    attempt = attempts.start(PR, HEAD)
    snapshot = processor._observe_codex_cloud_remediation_activity(REPO, pr, github, include_review_source_baseline=True)
    assert snapshot is not None

    findings = []
    for i, behavior in enumerate(descriptions):
        finding = _demonstrated_finding_with_anchor(40)
        finding.update(finding_identity=f"finding-{i}", correction_identity=f"correction-{i}", actual_behavior=behavior, required_behavior=f"Restore invariant {i} on its independent path")
        if case != "absent":
            finding["original_native_finding_id"] = 900 if case == "unverified" and i == 0 else 100 + i
        findings.append(finding)
    if case == "settled_sibling_overlap":
        findings[1]["original_native_finding_id"] = 100
    if case == "distinct":
        finding = _demonstrated_finding_with_anchor(40)
        finding.update(finding_identity="pagination", correction_identity="read-next-page", actual_behavior="Pagination ignores the second page", required_behavior="Return all pages")
        findings.append(finding)
    gaps = []
    if case in {"gap", "settled_gap", "settled_gap_overlap"}:
        findings.pop()
        gaps.append(
            {
                "original_native_finding_id": 100 if case == "settled_gap_overlap" else 101,
                "requirement_id": "REQ-001",
                "requirement_text": "Preserve saved state",
                "authoritative_boundary": "Read path",
                "invariant": "Read path returns the stored value",
                "plausible_incorrect_implementation": "Return an empty value",
                "why_tests_still_pass": "Read tests start with empty state",
                "material_consequence": "Clients lose access to previously saved values",
                "focused_regression_scenario": "Save a value, then check the public read response",
                "anchor_path": "src/state.py",
                "anchor_line": 40,
            }
        )
    result = parse_adversarial_validation_response(json.dumps({"result": "NEEDS_FIX", "summary": "Current independent evidence", "findings": findings, "test_oracle_gaps": gaps}))
    assert result.needs_fix, result.summary
    result.attempt_id = attempt.attempt_id
    result.attempt_sequence = attempt.sequence
    result.correction_reference_context = context
    report = format_adversarial_validation_comment(result, HEAD)
    processor._record_review_validation_snapshot(delivery_path, report, snapshot)
    publication = reviewer.publish(REPO, PR, HEAD, result, ledger=ledger)
    assert publication.success, publication.reason
    attempts.mark_published(attempt.attempt_id)
    assert len(router.posted_reviews) == 1
    assert len(router.review_roots[4242]) == len(findings) + len(gaps)

    app_threads = [ReviewThread(id=f"app-{row['id']}", comments=[ReviewThreadComment(database_id=row["id"], body=row["body"], author_login="lookalike" if case == "forged_root" else row["user"]["login"])]) for row in router.review_roots[4242]]
    github.get_pr_review_threads_strict.return_value = sources + app_threads
    github.get_pr_reviews_strict.return_value = router.review_records
    client = reconstruct()
    result = deserialize_ordinary_result(serialize_ordinary_result(result))
    assert [finding.original_native_finding_id for finding in result.findings] == [item.get("original_native_finding_id") for item in findings]

    assert [gap.original_native_finding_id for gap in result.open_test_oracle_gaps] == [item.get("original_native_finding_id") for item in gaps]
    if case.startswith("settled_"):
        from auto_coder.pr_finding_reconciliation import ordinary_observation_owners

        state = ledger.get_snapshot(API, REPO, PR)
        first_owner, second_owner = ordinary_observation_owners(state, REPO, PR, HEAD, "base-1", result)
        state = ledger.record_transition(
            API,
            REPO,
            PR,
            "verified-sibling",
            state.ledger_revision,
            second_owner,
            BlockerDisposition.VERIFIED_CORRECTION,
            "Independent current correction verified.",
            reviewed_head_sha=HEAD,
            reviewed_base_sha="base-1",
            review_attempt_id=attempt.attempt_id,
        )
        original = state.get_blocker(second_owner)
        selected = [thread for thread in app_threads if thread.comments[0].database_id in state.get_blocker(first_owner).get_root_comment_ids()]
        origin = processor.CloudTaskOrigin("codex-cloud", task, client)
        original_result = serialize_ordinary_result(result)
        original_receipts = json.loads(native_path.read_text())
        original_publication = router.posted_reviews.copy()
        with pytest.raises(AssociationAmbiguityError, match="owner is no longer open"):
            processor._cross_route_source_receipts(REPO, pr, HEAD, github, origin, result, sources + app_threads, selected, snapshot, set())
        confirmed, unresolved = processor._cross_route_source_receipts(
            REPO,
            pr,
            HEAD,
            github,
            origin,
            result,
            sources + app_threads,
            selected,
            snapshot,
            set(),
            projected_settlement=True,
        )
        expected_confirmed = set() if case.endswith("_overlap") else {selected[0].comments[0].database_id}
        assert confirmed == expected_confirmed and unresolved == set()
        assert transport.call_count == 1
        assert ledger.get_snapshot(API, REPO, PR).get_blocker(second_owner) == original
        assert serialize_ordinary_result(result) == original_result
        assert json.loads(native_path.read_text()) == original_receipts
        assert router.posted_reviews == original_publication
        return

    if case == "edited_wording":
        sources[0].comments[0].body = "Preserve the confirmed value on the update path"
    if case == "tampered_binding":
        result.findings[1].original_native_finding_id = 100

    def dispatch():
        return processor._dispatch_effective_correction(
            github,
            REPO,
            pr,
            HEAD,
            report,
            result,
            None,
            AutomationConfig(),
            [format_adversarial_finding_comment(finding) for finding in result.findings] + [format_test_oracle_gap_comment(gap) for gap in result.open_test_oracle_gaps],
        )

    actions, facts = dispatch()
    if unknown:
        assert actions.deferred and not actions.delivered
        assert actions.wait_reason == processor.WAIT_INDETERMINATE
        assert transport.call_count == 1
        assert processor._load_pending_review_feedback(delivery_path) == source_ids
        if case == "unknown_native_lost":
            assert not native_path.exists()
        else:
            assert json.loads(native_path.read_text()) == native_first
        return
    assert actions.delivered, list(actions)
    expected_count = 1 if case in {"same", "later", "running", "gap", "unrelated_graph", "ambiguous", "unavailable_history", "edited_wording"} else 2
    assert transport.call_count == expected_count
    expected_reused = 2 if expected_count == 1 or case == "distinct" else (1 if case == "unverified" else 0)
    assert int(facts.get("cross_route_confirmed", 0)) == expected_reused
    assert transport.call_args.kwargs["task_id"] == task
    assert transport.call_args.kwargs["turn_id"] == turns[0 if expected_count == 1 else -1].id
    if case == "distinct":
        assert "Pagination ignores the second page" in transport.call_args.kwargs["prompt"]
        assert all(behavior not in transport.call_args.kwargs["prompt"] for behavior in descriptions)
    assert processor._load_pending_review_feedback(delivery_path) == set()
    native_after = json.loads(native_path.read_text())
    assert native_first.items() <= native_after.items()
    assert len(native_after) == 2 + len(findings) + len(gaps) - expected_reused
    assert {row["status"] for row in native_after.values()} == {FollowUpDeliveryOutcome.DELIVERED.value}
    assert source_ids <= processor._load_delivered_review_feedback(delivery_path)

    client = reconstruct()
    dispatch()
    assert transport.call_count == expected_count
    assert len(router.posted_reviews) == 1
    if case == "same":
        turns.append(WhamTurn(id=f"{task}~assttrn_B", role="assistant", status="completed", created_at="2"))
        actions, facts = dispatch()
        assert facts["cross_route_confirmed"] == "2" and actions.delivered
        assert transport.call_count == 1

        # A fresh independent rejection still preserves the receipt when the
        # later turn supplies no causal link to the accepted request.
        later = attempts.start(PR, HEAD)
        snapshot = processor._observe_codex_cloud_remediation_activity(REPO, pr, github, include_review_source_baseline=True)
        assert snapshot is not None
        result = replace(result, attempt_id=later.attempt_id, attempt_sequence=later.sequence)
        report = format_adversarial_validation_comment(result, HEAD)
        processor._record_review_validation_snapshot(delivery_path, report, snapshot)
        publication = reviewer.publish(REPO, PR, HEAD, result, ledger=CanonicalPRBlockerLedger())
        assert publication.success, publication.reason
        attempts.mark_published(later.attempt_id)
        assert len(router.posted_reviews) == 2 and router.review_roots[4243] == []
        client = reconstruct()
        actions, facts = dispatch()
        assert actions.delivered and facts["cross_route_confirmed"] == "2"
        assert transport.call_count == 1

        # Exact native input fingerprint and parent edges prove completion of
        # the original repair before a new independently accepted rejection.
        turns[1:] = completed_request(task, transport.call_args.kwargs["prompt"])
        later = attempts.start(PR, HEAD)
        snapshot = processor._observe_codex_cloud_remediation_activity(REPO, pr, github, include_review_source_baseline=True)
        assert snapshot is not None
        result = replace(result, attempt_id=later.attempt_id, attempt_sequence=later.sequence)
        report = format_adversarial_validation_comment(result, HEAD)
        processor._record_review_validation_snapshot(delivery_path, report, snapshot)
        publication = reviewer.publish(REPO, PR, HEAD, result, ledger=CanonicalPRBlockerLedger())
        assert publication.success, publication.reason
        attempts.mark_published(later.attempt_id)
        assert len(router.posted_reviews) == 3 and router.review_roots[4244] == []
        client = reconstruct()
        actions, facts = dispatch()
        assert actions.delivered and "cross_route_confirmed" not in facts
        assert transport.call_count == 2 and transport.call_args.kwargs["turn_id"] == turns[-1].id
        assert {row["pre_send_turn_id"] for row in json.loads(native_path.read_text()).values()} == {turns[0].id, turns[-1].id}
        client = reconstruct()
        assert dispatch()[0].delivered
        assert transport.call_count == 2

        app_prompt = transport.call_args.kwargs["prompt"]
        app_baseline = turns[-1].id
        turns.extend(completed_request(task, "Explain an unrelated documentation topic", baseline=app_baseline, suffix="C", created_at=4))
        prior_receipts = json.loads(native_path.read_text())
        prior_delivered = processor._load_delivered_review_feedback(delivery_path)
        assert len(prior_receipts) == 4

        def fresh_rejection(snapshot_override=None):
            nonlocal result, report
            latest_attempt = attempts.start(PR, HEAD)
            observed = processor._observe_codex_cloud_remediation_activity(REPO, pr, github, include_review_source_baseline=True)
            assert observed is not None
            result = replace(result, attempt_id=latest_attempt.attempt_id, attempt_sequence=latest_attempt.sequence)
            report = format_adversarial_validation_comment(result, HEAD)
            processor._record_review_validation_snapshot(delivery_path, report, observed if snapshot_override is None else snapshot_override)
            published = reviewer.publish(REPO, PR, HEAD, result, ledger=CanonicalPRBlockerLedger())
            assert published.success, published.reason
            attempts.mark_published(latest_attempt.attempt_id)
            return observed

        client = reconstruct()
        observed = fresh_rejection()
        assert not any(observed.values())
        client = reconstruct()
        assert dispatch()[0].delivered
        assert transport.call_count == 2
        assert json.loads(native_path.read_text()) == prior_receipts
        assert processor._load_delivered_review_feedback(delivery_path) == prior_delivered
        assert len(router.posted_reviews) == 4

        # Reconstructed legacy state may retain a chronology-only completion
        # and validation token. Both must remain non-authorizing until proved.
        stale_turn = turns[-1].id
        legacy_receipts = json.loads(native_path.read_text())
        app_ids = set()
        for row in legacy_receipts.values():
            if ":remediation:" in row["logical_identity"]:
                row["completed_turn_id"] = stale_turn
                app_ids.add(row["logical_identity"].partition(":remediation:")[0])
        native_path.write_text(json.dumps(legacy_receipts))
        client = reconstruct()
        assert all(processor._cloud_task_remediation_token(client, task, identity) == "" for identity in app_ids)
        stale_token = hashlib.sha256(f"{task}\ncompleted_assistant_turn:{stale_turn}".encode()).hexdigest()
        observed = fresh_rejection({identity: stale_token for identity in app_ids})
        assert not any(observed.values())
        client = reconstruct()
        assert dispatch()[0].delivered
        assert transport.call_count == 2
        assert json.loads(native_path.read_text()) == legacy_receipts
        assert processor._load_delivered_review_feedback(delivery_path) == prior_delivered
        legacy_snapshot_id = processor._adversarial_validation_snapshot_identity(report)
        assert processor._load_review_validation_snapshots(delivery_path)[legacy_snapshot_id] == {identity: stale_token for identity in app_ids}
        assert all(processor._load_review_validation_generations(delivery_path)[processor._adversarial_validation_delivery_identity(identity, report)] == stale_token for identity in app_ids)
        client = reconstruct()
        assert dispatch()[0].delivered and transport.call_count == 2

        # An alternate complete graph positively exposes the accepted App
        # request's own fingerprint and response. Replay cannot borrow it.
        turns[-2:] = completed_request(task, app_prompt, baseline=app_baseline, suffix="D", created_at=6)
        client = reconstruct()
        assert dispatch()[0].delivered and transport.call_count == 2
        observed = fresh_rejection()
        assert all(observed[identity] for identity in app_ids)
        client = reconstruct()
        assert dispatch()[0].delivered and transport.call_count == 3
        assert transport.call_args.kwargs["turn_id"] == turns[-1].id
        current_receipts = json.loads(native_path.read_text())
        assert set(legacy_receipts) < set(current_receipts) and len(current_receipts) == 6
        for key, previous in legacy_receipts.items():
            assert {field: value for field, value in current_receipts[key].items() if field != "completed_turn_id"} == {field: value for field, value in previous.items() if field != "completed_turn_id"}
        assert {row["status"] for row in current_receipts.values()} == {"delivered"}
        assert processor._load_delivered_review_feedback(delivery_path) >= prior_delivered
        client = reconstruct()
        assert dispatch()[0].delivered and transport.call_count == 3
        assert len(router.posted_reviews) == 6
