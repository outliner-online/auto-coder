"""Cross-route Codex delivery through retained review ownership and WHAM receipts."""

import json
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from auto_coder import pr_processor as processor
from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.adversarial_validator import format_adversarial_finding_comment, format_adversarial_validation_comment, format_test_oracle_gap_comment, parse_adversarial_validation_response
from auto_coder.automation_config import AutomationConfig
from auto_coder.canonical_pr_blocker_ledger import CanonicalPRBlockerLedger
from auto_coder.cloud_manager import CloudTaskBinding
from auto_coder.codex_cloud_client import CodexCloudClient
from auto_coder.codex_wham_client import CodexWhamClient, FollowUpDeliveryOutcome, FollowUpDeliveryResult, WhamTurn
from auto_coder.ordinary_closure_evidence import deserialize_ordinary_result, serialize_ordinary_result
from auto_coder.ordinary_correction_references import build_correction_reference_context
from auto_coder.util.gh_cache import ReviewThread, ReviewThreadComment
from tests.test_adversarial_validator import _demonstrated_finding_with_anchor
from tests.test_codex_cloud_pr_review_flow import _github_client, _pr_data
from tests.test_effective_decision_application import RouterClient, reviewer_for

REPO = "owner/repo"
PR = 5262
API = "https://api.github.com"
TASK = "task_e_review5262"
HEAD = "a" * 40


def completed_request(task, prompt):
    """Expose the native user input and its unique assistant response."""
    request_id = f"{task}~user_B"
    return [
        WhamTurn(id=request_id, role="user", status="completed", created_at="2", raw_data={"parent": f"{task}~assttrn_A", "input_items": [{"type": "message", "role": "user", "content": [{"content_type": "text", "text": prompt}]}]}),
        WhamTurn(id=f"{task}~assttrn_B", role="assistant", status="completed", created_at="3", raw_data={"parent": request_id}),
    ]


@pytest.mark.parametrize("case", ["same", "absent", "unverified", "other_task", "later", "matched_later", "unrelated_graph", "ambiguous", "unavailable_history", "edited_wording", "tampered_binding", "running", "distinct", "gap", "forged_root", "unknown", "unknown_later", "unknown_native_lost"])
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
    if case == "distinct":
        finding = _demonstrated_finding_with_anchor(40)
        finding.update(finding_identity="pagination", correction_identity="read-next-page", actual_behavior="Pagination ignores the second page", required_behavior="Return all pages")
        findings.append(finding)
    gaps = []
    if case == "gap":
        findings.pop()
        gaps.append(
            {
                "original_native_finding_id": 101,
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
