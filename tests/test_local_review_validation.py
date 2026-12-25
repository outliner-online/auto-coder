"""Scoped local correction verification, replay, and GitHub diagnostics."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.adversarial_validator import format_adversarial_review_summary
from auto_coder.automation_config import AutomationConfig
from auto_coder.durable_repair_allowance import GenerationLifecycleState, RepairAllowanceLedger
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.local_review_repair import LocalReviewRepairStore, admit_local_repair_allowance
from auto_coder.local_review_validation import LocalRepairVerificationStore, run_pending_local_repair_verification
from auto_coder.pr_processor import _review_feedback_identity
from auto_coder.review_thread_validation import ClaimedReviewThread
from auto_coder.util.gh_cache import ReviewThread, ReviewThreadComment
from tests.ci_observation_fakes import authoritative_ci_status
from tests.fixtures.review_specification import ReviewSpecifications
from tests.pr_automation_fakes import install_pr_history
from tests.test_local_review_repair import _git, _repository, _request


@pytest.fixture
def verification_case(tmp_path, monkeypatch, _use_custom_subprocess_mock):
    repository, baseline = _repository(tmp_path)
    (repository / "tracked.txt").write_text("corrective change\n")
    _git(repository, "add", "tracked.txt")
    _git(repository, "commit", "-m", "correct original findings")
    head = _git(repository, "rev-parse", "HEAD")
    monkeypatch.chdir(repository)
    threads = tuple(ClaimedReviewThread(thread_id=f"target-{index}", root_comment_database_id=index, root_author_login="auto-coder-reviewer[bot]", original_finding=f"### Auto-Coder adversarial finding\nOriginal counterexample {index}") for index in (1, 2))
    identities = tuple(_review_feedback_identity("owner/repo#42:local:", ReviewThread(id=thread.thread_id, comments=[ReviewThreadComment(database_id=thread.root_comment_database_id)]), 0) for thread in threads)
    request = replace(_request(feedback=identities), head_sha=baseline)
    ledger = RepairAllowanceLedger(tmp_path / "allowance.sqlite3")
    authority, _ = admit_local_repair_allowance(request, ledger)
    store = LocalReviewRepairStore(tmp_path / "repairs.sqlite3")
    claim = store.admit(request)
    assert store.transition(request, claim, "awaiting_validation", result_sha=head)
    authority.mark_invocation()
    authority.mark_completion(code_changed=True, evidence="published corrective commit")
    return repository, head, threads, identities, request, ledger, store, authority


def _disposition(thread_id, status):
    return {"thread_id": thread_id, "status": status, "rationale": "Original boundary independently checked", "evidence": "tracked.txt:1 and focused regression results"}


def _invoke(case, path, publish, targets=None, head_is_current=None, retry_failed=False, base_sha=""):
    repository, head, threads, _identities, _request_value, ledger, store, _authority = case
    return run_pending_local_repair_verification(
        "owner/repo",
        42,
        head,
        base_sha=base_sha,
        select_threads=lambda: threads if targets is None else targets,
        linked_issue_contract=lambda: "REQ-001: preserve the original invariant",
        worktree=lambda: nullcontext(repository),
        publish=publish,
        head_is_current=head_is_current,
        ledger=ledger,
        repair_store=store,
        verification_store=LocalRepairVerificationStore(path),
        backend_manager=MagicMock(),
        retry_failed=retry_failed,
    )


def test_explicit_failed_verification_retry_retains_report_and_publishes_new_result(verification_case, tmp_path):
    case = verification_case
    path = tmp_path / "verification.sqlite3"
    publish = MagicMock(return_value=True)
    with patch("auto_coder.local_review_validation.run_llm_prompt", side_effect=RuntimeError("unattended approval request")) as invoke:
        failed = _invoke(case, path, publish)
        replay = _invoke(case, path, publish)
    invoke.assert_called_once()
    assert replay.unverified_local_repairs == failed.unverified_local_repairs
    store = LocalRepairVerificationStore(path)
    original = store.get(case[7].generation_id, case[1])
    response = json.dumps({"thread_dispositions": [_disposition(thread.thread_id, "ADDRESSED") for thread in case[2]]})
    with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=response) as retry:
        verified = _invoke(case, path, publish, retry_failed=True)
    retry.assert_called_once()
    assert not verified.unverified_local_repairs
    assert "Explicit verification retry: 1" in verified.summary
    assert publish.call_count == 2
    assert case[5].get_snapshot("https://api.github.com", "owner/repo", 42).get_outstanding_generation() is None
    with sqlite3.connect(path) as connection:
        archived = connection.execute("SELECT attempt, response, published, publication_started FROM verification_history").fetchall()
    assert archived == [(0, original.response, 1, 1)]
    current = store.get(case[7].generation_id, case[1])
    assert (current.attempt, current.phase, current.published) == (1, "completed", True)


def test_explicit_retry_claim_has_one_owner_and_preserves_failed_attempt(verification_case, tmp_path):
    case = verification_case
    path = tmp_path / "verification.sqlite3"
    with patch("auto_coder.local_review_validation.run_llm_prompt", side_effect=RuntimeError("verification failed")):
        _invoke(case, path, lambda *_: True)
    store = LocalRepairVerificationStore(path)
    generation, head = case[7].generation_id, case[1]
    checkpoint = store.get(generation, head)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(LocalRepairVerificationStore(path).retry_failed, generation, head, checkpoint) for _ in range(2)]
        assert sorted(future.result(timeout=5) for future in futures) == [False, True]
    assert store.retry_failed(generation, head, checkpoint) is False
    assert (store.get(generation, head).phase, store.get(generation, head).attempt) == ("executing", 1)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM verification_history").fetchone() == (1,)


def test_existing_verification_database_migrates_without_discarding_reports(tmp_path):
    path = tmp_path / "verification.sqlite3"
    payload = json.dumps({"summary": "Original failed report", "dispositions": [], "unverified": [{"reason": "host failed"}]})
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE verifications (generation_id TEXT NOT NULL, head_sha TEXT NOT NULL, phase TEXT NOT NULL, "
            "response TEXT NOT NULL DEFAULT '', published INTEGER NOT NULL DEFAULT 0, publication_started INTEGER NOT NULL DEFAULT 0, "
            "diagnostic_published INTEGER NOT NULL DEFAULT 0, diagnostic_started INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (generation_id, head_sha))"
        )
        connection.execute("INSERT INTO verifications VALUES (?, ?, 'completed', ?, 1, 1, 0, 0)", ("generation", "head", payload))
    store = LocalRepairVerificationStore(path)
    original = store.get("generation", "head")
    assert (original.attempt, original.response, original.published) == (0, payload, True)
    assert store.retry_failed("generation", "head", original)
    assert store.get("generation", "head").attempt == 1
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT response FROM verification_history").fetchall() == [(payload,)]


@pytest.mark.parametrize("state", ["executing", "unpublished", "partial"])
def test_force_never_retries_live_unconfirmed_or_partially_verified_result(verification_case, tmp_path, state):
    case = verification_case
    path = tmp_path / "verification.sqlite3"
    store = LocalRepairVerificationStore(path)
    if state == "executing":
        assert store.claim(case[7].generation_id, case[1])
    elif state == "unpublished":
        with patch("auto_coder.local_review_validation.run_llm_prompt", side_effect=RuntimeError("failed")), pytest.raises(RuntimeError, match="publication is unconfirmed"):
            _invoke(case, path, lambda *_: False)
    else:
        response = json.dumps({"thread_dispositions": [_disposition("target-1", "ADDRESSED")]})
        with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=response):
            _invoke(case, path, lambda *_: True)
    with patch("auto_coder.local_review_validation.run_llm_prompt") as invoke:
        result = _invoke(case, path, lambda *_: True, retry_failed=True)
    invoke.assert_not_called()
    assert result.unverified_local_repairs
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM verification_history").fetchone() == (0,)


def test_pending_scope_partial_result_is_visible_and_not_repeated_after_restart(verification_case, tmp_path):
    case = verification_case
    _repository_value, head, threads, identities, _request_value, ledger, _store, authority = case
    response = json.dumps({"thread_dispositions": [_disposition("target-1", "STILL_VALID")]})
    publish = MagicMock(return_value=True)
    with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=response) as invoke:
        first = _invoke(case, tmp_path / "verification.sqlite3", publish)
        second = _invoke(case, tmp_path / "verification.sqlite3", publish)
    invoke.assert_called_once()
    publish.assert_called_once()
    prompt = invoke.call_args.args[0]
    assert "never add requirements or narrow compliant choices" in prompt
    assert "Verify ONLY" in prompt
    assert "NOT a new PR-wide adversarial validation" in prompt
    assert "ADDRESSED requires a committed focused regression test" in prompt
    assert "Original counterexample 1" in prompt and "Original counterexample 2" in prompt
    assert "### Pending local correction target: target-1" in prompt
    assert "### Claimed-addressed review thread:" not in prompt
    assert "### Forced adversarial-validation revalidation" not in prompt
    assert invoke.call_args.kwargs["is_noedit"] is True
    assert [(target.blocker_id, target.thread_id) for target in first.unverified_local_repairs] == [(identities[1], "target-2")]
    assert second.unverified_local_repairs == first.unverified_local_repairs
    body = format_adversarial_review_summary(first, head)
    assert "Pending local corrections NOT verified" in body
    assert "Reviewer omitted the required disposition" in body
    assert "target-2" in body and identities[1] in body
    assert "target-1`: STILL_VALID" in body
    assert "auto-coder-adversarial-validation:" not in body
    assert "auto-coder-local-repair-validation:" in body
    snapshot = ledger.get_snapshot("https://api.github.com", "owner/repo", 42)
    assert snapshot.get_generation(authority.generation_id).lifecycle_state == GenerationLifecycleState.PENDING_REVALIDATION
    assert snapshot.get_blocker_allowance(identities[0]).failed_count == 1
    assert snapshot.get_blocker_allowance(identities[1]).failed_count == 0


def test_only_available_pending_roots_are_verified_and_missing_root_is_reported(verification_case, tmp_path):
    case = verification_case
    response = json.dumps({"thread_dispositions": [_disposition("target-2", "ADDRESSED")]})
    publish = MagicMock(return_value=True)
    with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=response) as invoke:
        result = _invoke(case, tmp_path / "verification.sqlite3", publish, targets=(case[2][1],))
    assert "Original counterexample 1" not in invoke.call_args.args[0]
    assert [(target.blocker_id, target.thread_id) for target in result.unverified_local_repairs] == [(case[3][0], "")]
    assert "missing, truncated, or unauthenticated" in result.unverified_local_repairs[0].reason
    snapshot = case[5].get_snapshot("https://api.github.com", "owner/repo", 42)
    assert tuple(item.blocker_id for item in snapshot.get_outstanding_generation().settlements) == (case[3][1],)
    publish.assert_called_once()


@pytest.mark.parametrize(
    "response",
    [
        "not JSON",
        '{"findings": []}',
        '{"thread_dispositions": []}',
        json.dumps({"thread_dispositions": [_disposition("unrelated", "STILL_VALID")]}),
        json.dumps({"thread_dispositions": [_disposition("target-1", "ADDRESSED"), _disposition("target-1", "STILL_VALID")]}),
        json.dumps({"thread_dispositions": [_disposition("target-1", "INCONCLUSIVE"), _disposition("target-2", "INCONCLUSIVE")]}),
    ],
)
def test_incomplete_verification_is_published_as_unverified_not_still_valid(verification_case, tmp_path, response):
    publish = MagicMock(return_value=True)
    with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=response):
        result = _invoke(verification_case, tmp_path / "verification.sqlite3", publish)
    assert {item.blocker_id for item in result.unverified_local_repairs} == set(verification_case[3])
    assert result.allows_auto_merge is False
    body = format_adversarial_review_summary(result, verification_case[1])
    assert "local repair verification: INCOMPLETE" in body
    assert "Pending local corrections NOT verified" in body
    publish.assert_called_once()
    generation = verification_case[5].get_snapshot("https://api.github.com", "owner/repo", 42).get_outstanding_generation()
    assert generation.settlements == ()


def test_completed_scope_settles_corrected_and_failed_roots_without_full_pr_pass(verification_case, tmp_path):
    response = json.dumps({"thread_dispositions": [_disposition("target-2", "ADDRESSED"), _disposition("target-1", "STILL_VALID")]})
    with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=response):
        result = _invoke(verification_case, tmp_path / "verification.sqlite3", MagicMock(return_value=True))
    assert result.unverified_local_repairs == []
    assert result.is_pass is False
    assert "local repair verification: COMPLETE" in format_adversarial_review_summary(result, verification_case[1])
    snapshot = verification_case[5].get_snapshot("https://api.github.com", "owner/repo", 42)
    assert snapshot.get_outstanding_generation() is None
    assert snapshot.get_blocker_allowance(verification_case[3][0]).failed_count == 1
    assert snapshot.get_blocker_allowance(verification_case[3][1]).failed_count == 0


@pytest.mark.parametrize("reason", ["Focused verification failed: test exit code 2", "pending correction roots could not be acquired"])
def test_verification_execution_failure_is_visible_for_every_pending_target(verification_case, tmp_path, reason):
    publish = MagicMock(return_value=True)
    path = tmp_path / "verification.sqlite3"
    with patch("auto_coder.local_review_validation.run_llm_prompt", side_effect=RuntimeError(reason)) as invoke:
        result = _invoke(verification_case, path, publish)
        _invoke(verification_case, path, publish)
    invoke.assert_called_once()
    publish.assert_called_once()
    assert result.thread_dispositions == []
    assert [(item.blocker_id, item.thread_id) for item in result.unverified_local_repairs] == list(zip(verification_case[3], ("target-1", "target-2")))
    body = format_adversarial_review_summary(result, verification_case[1])
    assert "local repair verification: INCOMPLETE" in body
    assert reason in body
    assert "target-1" in body and "target-2" in body
    assert "`: STILL_VALID" not in body
    snapshot = verification_case[5].get_snapshot("https://api.github.com", "owner/repo", 42)
    assert snapshot.get_generation(verification_case[7].generation_id).settlements == ()


def test_missing_roots_before_backend_entry_can_resume_at_same_head(verification_case, tmp_path):
    publish = MagicMock(return_value=True)
    path = tmp_path / "verification.sqlite3"
    response = json.dumps({"thread_dispositions": [_disposition(target.thread_id, "ADDRESSED") for target in verification_case[2]]})
    with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=response) as invoke:
        missing = _invoke(verification_case, path, publish, targets=())
        _invoke(verification_case, path, publish, targets=())
        invoke.assert_not_called()
        assert publish.call_count == 1
        recovered = _invoke(verification_case, path, publish)
    assert {item.reason for item in missing.unverified_local_repairs} == {"pending correction roots could not be acquired"}
    invoke.assert_called_once()
    assert publish.call_count == 2
    assert recovered.unverified_local_repairs == []
    assert verification_case[5].get_snapshot("https://api.github.com", "owner/repo", 42).get_outstanding_generation() is None


def test_missing_root_recovery_claim_has_only_one_owner(verification_case, tmp_path):
    path = tmp_path / "verification.sqlite3"
    _invoke(verification_case, path, MagicMock(return_value=True), targets=())
    store = LocalRepairVerificationStore(path)
    generation_id, head = verification_case[7].generation_id, verification_case[1]
    checkpoint = store.get(generation_id, head)
    assert store.reclaim_missing_roots(generation_id, head, checkpoint) is True
    assert LocalRepairVerificationStore(path).reclaim_missing_roots(generation_id, head, checkpoint) is False
    assert store.get(generation_id, head).phase == "executing"
    assert store.reserve_publication(generation_id, head, checkpoint.response) is False
    assert store.mark_published(generation_id, head, checkpoint.response) is False
    assert store.get(generation_id, head).published is False


def test_no_change_completion_never_revalidates_unchanged_commit(verification_case, tmp_path):
    case = verification_case
    _repository_value, _head, _threads, _ids, request, _ledger, store, _authority = case
    record = store.get(request)
    from auto_coder.local_review_repair import LocalReviewRepairClaim

    claim = LocalReviewRepairClaim(False, record.phase, record.attempt_id, record.incarnation)
    assert store.transition(request, claim, "completed_no_change", result_sha=request.head_sha)
    case = (case[0], request.head_sha, *case[2:])
    publish = MagicMock(return_value=True)
    with patch("auto_coder.local_review_validation.run_llm_prompt") as invoke:
        result = _invoke(case, tmp_path / "verification.sqlite3", publish)
        _invoke(case, tmp_path / "verification.sqlite3", publish)
    invoke.assert_not_called()
    publish.assert_called_once()
    assert len(result.unverified_local_repairs) == 2
    assert "produced no new commit" in result.unverified_local_repairs[0].reason


def test_no_change_completion_can_verify_a_later_new_commit(verification_case, tmp_path):
    case = verification_case
    from auto_coder.local_review_repair import LocalReviewRepairClaim

    request, store = case[4], case[6]
    record = store.get(request)
    claim = LocalReviewRepairClaim(False, record.phase, record.attempt_id, record.incarnation)
    assert store.transition(request, claim, "completed_no_change", result_sha=request.head_sha)
    response = json.dumps({"thread_dispositions": [_disposition(target.thread_id, "ADDRESSED") for target in case[2]]})
    with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=response) as invoke:
        result = _invoke(case, tmp_path / "verification.sqlite3", MagicMock(return_value=True))
    invoke.assert_called_once()
    assert not result.unverified_local_repairs
    assert case[5].get_snapshot("https://api.github.com", "owner/repo", 42).get_outstanding_generation() is None


def test_head_change_after_publication_retains_pending_settlement_without_reinvocation(verification_case, tmp_path):
    case = verification_case
    response = json.dumps({"thread_dispositions": [_disposition(target.thread_id, "ADDRESSED") for target in case[2]]})
    publish = MagicMock(return_value=True)
    path = tmp_path / "verification.sqlite3"
    with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=response) as invoke:
        with pytest.raises(RuntimeError, match="head changed before verification settlement"):
            _invoke(case, path, publish, head_is_current=lambda: False)
        snapshot = case[5].get_snapshot("https://api.github.com", "owner/repo", 42)
        assert not snapshot.get_generation(case[7].generation_id).settlements
        _invoke(case, path, publish, head_is_current=lambda: True)
    invoke.assert_called_once()
    publish.assert_called_once()
    assert case[5].get_snapshot("https://api.github.com", "owner/repo", 42).get_outstanding_generation() is None


def test_settlement_cannot_apply_a_report_to_a_different_generation(verification_case):
    from auto_coder.durable_repair_allowance import ValidationObservation
    from auto_coder.local_review_repair import settle_local_review_repair_validation

    case = verification_case
    with pytest.raises(RuntimeError, match="generation changed"):
        settle_local_review_repair_validation("owner/repo", 42, case[1], (ValidationObservation(case[3][0], True, validation_seq=1, evidence="original generation report"),), ledger=case[5], store=case[6], expected_generation_id="different-generation")
    snapshot = case[5].get_snapshot("https://api.github.com", "owner/repo", 42)
    assert snapshot.get_generation(case[7].generation_id).settlements == ()
    assert snapshot.get_blocker_allowance(case[3][0]).failed_count == 0


def test_unconfirmed_publication_reconciles_without_reinvocation_or_blind_resend(verification_case, tmp_path):
    case = verification_case
    response = json.dumps({"thread_dispositions": [_disposition(target.thread_id, "ADDRESSED") for target in case[2]]})
    publish = MagicMock(side_effect=[False, True])
    path = tmp_path / "verification.sqlite3"
    original_base, changed_base = "a" * 40, "b" * 40
    with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=response) as invoke:
        with pytest.raises(RuntimeError, match="publication is unconfirmed"):
            _invoke(case, path, publish, base_sha=original_base)
        assert case[5].get_snapshot("https://api.github.com", "owner/repo", 42).get_outstanding_generation().settlements == ()
        _invoke(case, path, publish, base_sha=changed_base)
    invoke.assert_called_once()
    assert [call.args[1] for call in publish.call_args_list] == [True, False]
    generation = case[5].get_snapshot("https://api.github.com", "owner/repo", 42).get_generation(case[7].generation_id)
    assert generation.lifecycle_state == GenerationLifecycleState.SETTLED
    assert [item.evidence.split(": ", 1)[0] for item in generation.settlements] == [f"scoped independent verification at {case[1]} against {original_base}"] * 2


def test_interrupted_invocation_reports_uncertainty_without_reinvocation(verification_case, tmp_path):
    database = tmp_path / "verification.sqlite3"
    store = LocalRepairVerificationStore(database)
    assert store.claim(verification_case[7].generation_id, verification_case[1]) is True
    publish = MagicMock(return_value=True)
    with patch("auto_coder.local_review_validation.run_llm_prompt") as invoke:
        result = _invoke(verification_case, database, publish)
        _invoke(verification_case, database, publish)
    invoke.assert_not_called()
    publish.assert_called_once()
    assert "executing or indeterminate" in result.unverified_local_repairs[0].reason
    assert verification_case[5].get_snapshot("https://api.github.com", "owner/repo", 42).get_outstanding_generation().settlements == ()


def test_pending_diagnostic_cannot_absorb_later_completed_report(verification_case, tmp_path):
    from auto_coder.adversarial_validator import AdversarialValidationResult, ReviewThreadDisposition, UnverifiedLocalRepair

    database = tmp_path / "verification.sqlite3"
    store = LocalRepairVerificationStore(database)
    generation_id = verification_case[7].generation_id
    head = verification_case[1]
    assert store.claim(generation_id, head)
    publish = MagicMock(return_value=True)
    with patch("auto_coder.local_review_validation.run_llm_prompt") as invoke:
        pending = _invoke(verification_case, database, publish)
        completed = AdversarialValidationResult(
            result="INCONCLUSIVE", local_repair_generation_id=generation_id, thread_dispositions=[ReviewThreadDisposition(**_disposition("target-1", "STILL_VALID"))], unverified_local_repairs=[UnverifiedLocalRepair(verification_case[3][1], "target-2", "missing disposition")]
        )
        store.complete(generation_id, head, completed)
        final = _invoke(verification_case, database, publish)
    invoke.assert_not_called()
    assert publish.call_count == 2
    assert [call.args[1] for call in publish.call_args_list] == [True, True]
    assert format_adversarial_review_summary(pending, head).splitlines()[0] != format_adversarial_review_summary(final, head).splitlines()[0]


@pytest.mark.parametrize("threads_resolved", [False, True])
@pytest.mark.parametrize("ordinary_roots", [False, True])
@pytest.mark.parametrize("force", [False, True])
def test_production_pending_lane_excludes_unrelated_threads_and_reports_missing_target_in_mounted_view(verification_case, monkeypatch, threads_resolved, ordinary_roots, force):
    from types import SimpleNamespace

    from auto_coder.automation_config import ProcessedPRResult
    from auto_coder.execution_trace import Outcome, TraceCollector, get_trace_collector
    from auto_coder.github_app_reviewer import ReviewPublicationResult
    from auto_coder.pr_processor import ClaimedReviewThreadGateState, _handle_pr_merge
    from auto_coder.util.github_action import GitHubActionsStatusResult
    from tests.test_dashboard_observability import _mounted_detail

    repository, head, targets, identities, _request_value, ledger, store, _authority = verification_case
    client = MagicMock()
    client.get_authenticated_controller_identity.return_value = ControllerIdentity("auto-coder-bot", account_id=20)
    client.get_pr_comments_strict.return_value = []
    roots = [
        ReviewThread(
            id=target.thread_id,
            is_resolved=threads_resolved,
            comments=[ReviewThreadComment(database_id=target.root_comment_database_id, author_login="human-reviewer" if ordinary_roots else target.root_author_login, body=target.original_finding.replace("### Auto-Coder adversarial finding\n", "") if ordinary_roots else target.original_finding)],
        )
        for target in targets
    ]
    unrelated = ReviewThread(id="unrelated", comments=[ReviewThreadComment(database_id=99, author_login="auto-coder-reviewer[bot]", body="### Auto-Coder adversarial finding\nUnrelated boundary must not enter this verification")])
    client.get_pr_review_threads_strict.return_value = roots + [unrelated]
    client.get_pull_request_head_sha_strict.return_value = head
    client.get_pr_reviews_strict.return_value = []
    pr_data = {"number": 42, "body": "<!-- auto-coder:local-llm -->\nFixes #7", "labels": [], "head": {"ref": "repair", "sha": head}, "base": {"ref": "main"}}
    config = AutomationConfig()
    config.AUTO_MERGE = True
    config.ENABLE_ADVERSARIAL_VALIDATION = True
    monkeypatch.setattr(TraceCollector, "_instance", None)
    collector = get_trace_collector()
    gate_state = ClaimedReviewThreadGateState() if threads_resolved else ClaimedReviewThreadGateState(unresolved=tuple(roots + [unrelated]), blocking_unresolved=tuple(roots + [unrelated]), has_blocking_unresolved=True)
    processing_status = ProcessedPRResult(pr_data=pr_data)
    with (
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
        patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=gate_state),
        patch("auto_coder.durable_repair_allowance.RepairAllowanceLedger", return_value=ledger),
        patch("auto_coder.local_review_validation.RepairAllowanceLedger", return_value=ledger),
        patch("auto_coder.local_review_validation.LocalReviewRepairStore", return_value=store),
        patch("auto_coder.local_review_validation.LocalRepairVerificationStore", return_value=LocalRepairVerificationStore(repository.parent / "verification.sqlite3")),
        patch("auto_coder.cli_helpers.resolve_adversarial_validation_availability", return_value=SimpleNamespace(backend_manager=MagicMock())),
        patch("auto_coder.pr_processor.get_linked_issues_context", return_value="REQ-001: original invariant"),
        patch("auto_coder.pr_processor.isolated_pr_head_worktree", side_effect=lambda *args: nullcontext(repository)),
        patch("auto_coder.local_review_validation.run_llm_prompt", return_value=json.dumps({"thread_dispositions": [_disposition("target-1", "STILL_VALID")]})) as scoped,
        patch("auto_coder.pr_processor.run_adversarial_validation") as broad,
        patch("auto_coder.pr_correction_job.offer_pr_correction_job") as repair,
        patch("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "COMMENT", "")) as publish,
        patch("auto_coder.pr_processor._merge_pr") as merge,
    ):
        if force:
            with patch("auto_coder.local_review_validation.run_llm_prompt", side_effect=RuntimeError("unattended verification failed")):
                _invoke(verification_case, repository.parent / "verification.sqlite3", lambda *_: True)
        with collector.start_execution("owner/repo", "pr", 42, origin="worker"):
            first = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, processing_status=processing_status, force_adversarial_validation=force)
        _handle_pr_merge(client, "owner/repo", pr_data, config, {}, force_adversarial_validation=True)
    assert scoped.call_count == 1, first
    broad.assert_not_called()
    repair.assert_not_called()
    merge.assert_not_called()
    publish.assert_called_once()
    assert "Unrelated boundary" not in scoped.call_args.args[0]
    assert "Original counterexample 1" in scoped.call_args.args[0]
    assert "Original counterexample 2" in scoped.call_args.args[0]
    body = format_adversarial_review_summary(publish.call_args.args[3], head)
    assert "Pending local corrections NOT verified" in body and "target-2" in body and identities[1] in body
    assert any("no full PR validation was started" in action for action in first)
    assert processing_status.target_reason == "Reviewer omitted the required disposition; this target was not verified."
    assert any(processing_status.target_reason in action for action in first)
    snapshot = collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=42)
    events = [event for event in snapshot.events if event.stage_id == "pr.repair-delegation"]
    assert events[-1].outcome == Outcome.BLOCKED.value
    assert events[-1].facts["effect"] == "local-validation-scoped"
    assert events[-1].facts["explicit_retry_requested"] is force
    if force:
        with sqlite3.connect(repository.parent / "verification.sqlite3") as connection:
            assert connection.execute("SELECT COUNT(*) FROM verification_history").fetchone() == (1,)
    assert events[-1].facts["unverified_count"] == 1
    assert events[-1].facts["unverified_targets"][0]["thread_id"] == "target-2"
    with patch("auto_coder.dashboard.ui") as ui:
        _mounted_detail(ui, "pr", 42)
    assert any("local-validation-scoped" in str(call) and "target-2" in str(call) for call in ui.table.call_args_list)


@pytest.mark.parametrize("claimed", [False, True])
def test_scoped_thread_resolution_requires_eligible_ordinary_claim(verification_case, claimed):
    from auto_coder.adversarial_validator import AdversarialValidationResult, ReviewThreadDisposition
    from auto_coder.automation_config import ProcessedPRResult
    from auto_coder.pr_processor import ClaimedReviewThreadGateState, _verify_pending_local_correction

    _repo, head, targets, _identities, _request_value, ledger, _store, authority = verification_case
    client = MagicMock()
    client.get_pull_request_head_sha_strict.return_value = head
    roots = [
        ReviewThread(
            id=target.thread_id, is_resolved=not claimed, comments=[ReviewThreadComment(database_id=target.root_comment_database_id, author_login=target.root_author_login if claimed else "human-reviewer", body=target.original_finding if claimed else "Please correct this original boundary")]
        )
        for target in targets
    ]
    client.get_pr_review_threads_strict.return_value = roots
    result = AdversarialValidationResult(result="INCONCLUSIVE", local_repair_generation_id=authority.generation_id, thread_dispositions=[ReviewThreadDisposition(**_disposition(target.thread_id, "ADDRESSED")) for target in targets])

    def verify(*args, **kwargs):
        selected = kwargs["select_threads"]()
        assert [thread.thread_id for thread in selected] == [thread.thread_id for thread in targets]
        if claimed:
            assert tuple(selected) == targets
        else:
            assert all(thread.original_finding == "Please correct this original boundary" for thread in selected)
        return result

    pr_data = {"number": 42, "head": {"sha": head}}
    status = ProcessedPRResult(pr_data=pr_data)
    actions = []
    with (
        patch("auto_coder.durable_repair_allowance.RepairAllowanceLedger", return_value=ledger),
        patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=ClaimedReviewThreadGateState(claimed=targets if claimed else ())),
        patch("auto_coder.local_review_validation.run_pending_local_repair_verification", side_effect=verify),
        patch("auto_coder.pr_processor.resolve_addressed_review_threads") as close,
    ):
        _verify_pending_local_correction(client, "owner/repo", pr_data, AutomationConfig(), actions, status)
    if claimed:
        close.assert_called_once()
        assert close.call_args.args[4] == targets
    else:
        close.assert_not_called()
    client.resolve_review_thread.assert_not_called()
    assert status.target_reason == "Scoped local correction verification completed; full PR validation is still required"


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("status", ["NEEDS_FIX", "NEEDS_TESTS"])
def test_same_commit_actionable_validation_routes_to_local_repair_even_with_force(monkeypatch, tmp_path, status, force):
    from auto_coder.adversarial_validator import AdversarialValidationFinding, AdversarialValidationResult, format_adversarial_finding_comment, format_adversarial_validation_comment
    from auto_coder.local_review_repair import LocalReviewRepairOutcome
    from auto_coder.pr_processor import ClaimedReviewThreadGateState, ReviewRepairRouteDecision, ReviewRepairRouteDisposition, _handle_pr_merge
    from auto_coder.util.gh_cache import PullRequestRoutingMetadata
    from auto_coder.util.github_action import GitHubActionsStatusResult

    ReviewSpecifications(monkeypatch, tmp_path).adopt("owner/repo", 42, 7, "## Requirements\nREQ-001: Preserve the reviewed correction.")
    head = "unchanged-commit"
    finding = AdversarialValidationFinding(violated_requirement="REQ-001", counterexample="Original demonstrated counterexample")
    saved = AdversarialValidationResult(result=status, summary="Unresolved original validation", findings=[finding])
    thread = ReviewThread(id="original", comments=[ReviewThreadComment(database_id=1, body=format_adversarial_finding_comment(finding), author_login="auto-coder-reviewer[bot]")])
    client = MagicMock()
    install_pr_history(client, head)
    client.get_authenticated_controller_identity.return_value = ControllerIdentity("auto-coder-bot", account_id=20)
    client.get_pr_comments_strict.return_value = []
    client.get_pr_review_threads_strict.return_value = [thread]
    client.get_pr_reviews_strict.return_value = [{"body": format_adversarial_validation_comment(saved, head), "user": {"login": "auto-coder-reviewer[bot]"}, "commit_id": head}]
    pr_data = {"number": 42, "body": "<!-- auto-coder:local-llm -->\nFixes #7", "labels": [], "head": {"ref": "repair", "sha": head}, "base": {"ref": "main"}}
    route = ReviewRepairRouteDecision(ReviewRepairRouteDisposition.LOCAL_REQUIRED, "local", PullRequestRoutingMetadata("https://api.github.com", "owner/repo", 42, "open", pr_data["body"], "owner/repo", "repair", head))
    config = AutomationConfig()
    config.AUTO_MERGE = True
    config.ENABLE_ADVERSARIAL_VALIDATION = True
    with (
        patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
        patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
        patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
        patch("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=ClaimedReviewThreadGateState(unresolved=(thread,), blocking_unresolved=(thread,), has_blocking_unresolved=True)),
        patch("auto_coder.pr_processor._select_review_repair_route", return_value=route),
        patch("auto_coder.pr_processor._revalidate_local_review_repair_route", return_value=route),
        patch("auto_coder.pr_processor.get_linked_issues_context", return_value="REQ-001: original invariant"),
        patch("auto_coder.local_review_repair.admit_local_repair_allowance", return_value=(object(), "")),
        patch("auto_coder.pr_correction_job.offer_pr_correction_job", return_value=MagicMock(job_id="job-42")) as repair,
        patch("auto_coder.pr_processor.run_adversarial_validation") as broad,
        patch("auto_coder.pr_processor._merge_pr") as merge,
    ):
        actions = _handle_pr_merge(client, "owner/repo", pr_data, config, {}, force_adversarial_validation=force)
    repair.assert_called_once()
    broad.assert_not_called()
    merge.assert_not_called()
    assert "Original demonstrated counterexample" in repair.call_args.args[0].prompt
    assert repair.call_args.args[0].head_sha == head
    assert any(f"Reused unresolved {status}" in action for action in actions)


@pytest.mark.parametrize(
    "scenario",
    [
        "same",
        "exact-legacy",
        "incident-oracle-unavailable",
        "incident-app-mismatch",
        "incident-app-match",
        "incident-scope-settles",
        "incident-scope-changed",
        "incident-scope-unavailable",
        "incident-human-root",
        "new-feedback",
        "still-valid",
        "new-head",
        "new-base",
        "new-contract",
        "revised-root",
        "ordinary-reconciliation",
        "ordinary-root",
        "ordinary-stale-root",
        "ordinary-no-authority",
        "root-growth",
        "stale-review-input",
        "unmanaged-contract",
        "compound",
        "uncertain",
    ],
)
def test_ordinary_repair_after_scoped_verification(tmp_path, monkeypatch, _use_custom_subprocess_mock, scenario):
    """Replay #3459 and #3471 through the ordinary entry and durable state."""
    import socket
    from types import SimpleNamespace

    from auto_coder import pr_processor as worker
    from auto_coder.adversarial_validator import AdversarialValidationResult, ReviewThreadDisposition
    from auto_coder.automation_config import ProcessedPRResult
    from auto_coder.canonical_pr_blocker_ledger import BlockerAdmissionPayload, BlockerAlias, CanonicalPRBlockerLedger
    from auto_coder.durable_repair_allowance import BlockerSettlement, DeliveryOutcome, ValidationObservation
    from auto_coder.execution_trace import TraceCollector, get_trace_collector
    from auto_coder.github_app_reviewer import ReviewerAppIdentity
    from auto_coder.local_job_handoff import LocalJobStore
    from auto_coder.local_review_repair import LocalReviewRepairRequest, local_review_repair_db_path
    from auto_coder.util.gh_cache import PullRequestRoutingMetadata

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network, provider, publication, merge or thread mutation")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    repository, baseline = _repository(tmp_path)
    (repository / "tracked.txt").write_text("corrective change\n")
    _git(repository, "commit", "-am", "correct original findings")
    incident = scenario.startswith("incident-")
    seeded = incident or scenario == "exact-legacy"
    prior_head = "cecdfea14ba23baf83bdf0e35b97c4f69e2a0300" if incident else baseline
    settles = scenario == "incident-scope-settles"
    recovery = incident and scenario not in {"incident-app-match", "incident-app-mismatch"}
    if incident and not settles:
        head = "1e82331d24c149456a0a3eb8cc9e690f72487f97"
    else:
        head = "93d944fee352d31e8195be643e544ef20d0fa571" if seeded and not settles else _git(repository, "rev-parse", "HEAD")
    monkeypatch.chdir(repository)
    repo, number = "outliner-online/outliner", 6276
    ns = ("https://api.github.com", repo, number)
    reviewer = "outliner-online-reviewer[bot]" if incident else "auto-coder-reviewer[bot]"
    body = "<!-- auto-coder:local-llm -->"
    pr_data = {"number": number, "state": "open", "body": body, "labels": [], "head": {"ref": "repair", "sha": head}, "base": {"ref": "main", "sha": "aecd26701445a3bc7d2c31a246db1b5461846cab"}}
    roots = [ReviewThread(id=f"target-{i}", is_resolved=False, comments=[ReviewThreadComment(database_id=i, author_login=reviewer, body=f"### Auto-Coder material test-oracle gap\nOriginal test-oracle gap {i}")]) for i in (1, 2, 3)]
    if scenario in {"ordinary-root", "ordinary-stale-root", "ordinary-no-authority"}:
        for root in roots:
            root.comments[0].body = f"Exercise the user-visible ordinary review boundary for {root.id}."
            root.comments[0].author_login = "human-reviewer"
            root.comments[0].author_id = 29
            if scenario == "ordinary-root":
                root.comments.append(ReviewThreadComment(database_id=100 + root.comments[0].database_id, author_login="human-reviewer", author_id=29, body="The failing path is toolbar keyboard activation."))
        monkeypatch.setattr(worker, "_resolve_eligible_review_thread_ids", lambda *_: {30} if scenario == "ordinary-no-authority" else {29})
    if incident:
        native_ids = ("PRRT_kwDOOtx83s7Imp4g", "PRRT_kwDOOtx83s7Imp4m", "PRRT_kwDOOtx83s7Imp4s")
        for root, thread_id, comment_id in zip(roots, native_ids, (5046666676, 5046666684, 5046666694), strict=True):
            root.id = thread_id
            root.comments[0].database_id = comment_id
            root.comments[0].author_id = 357604298
    ids = tuple(_review_feedback_identity(f"{repo}#{number}:local:", thread, 0) for thread in roots)
    block_ledger = CanonicalPRBlockerLedger()
    canonical = block_ledger.initialize_namespace(*ns)
    blocker_ids = ("190a45f22475", "ca79c2853d7d", "aa865178fbd4")
    for root, blocker_id in zip(roots, blocker_ids, strict=True):
        with patch("auto_coder.canonical_pr_blocker_ledger.uuid.uuid4", return_value=SimpleNamespace(hex=blocker_id)):
            actual, canonical = block_ledger.admit_blocker(
                *ns,
                root.id,
                canonical.ledger_revision,
                BlockerAdmissionPayload(category="TEST_ORACLE", authoritative_boundary="tracked.txt", aliases=(BlockerAlias("github_root_comment", str(root.comments[0].database_id)),)),
            )
        assert actual == f"blk_{blocker_id}"
    request = LocalReviewRepairRequest(repo, number, repo, "repair", prior_head, ids, "original correction")
    ledger = RepairAllowanceLedger()
    with patch("auto_coder.durable_repair_allowance.uuid.uuid4", return_value=SimpleNamespace(hex="8aa83608db3d" if incident else "e8db84e21d2d")):
        authority, reason = admit_local_repair_allowance(request, ledger)
    assert authority, reason
    repairs = LocalReviewRepairStore(local_review_repair_db_path(repo))
    claim = repairs.admit(request)
    if scenario == "uncertain":
        assert repairs.transition(request, claim, "indeterminate", reason="delivery response lost")
        ledger.record_delivery_outcome(*ns, "uncertain delivery", authority.epoch, authority.generation_id, DeliveryOutcome.INDETERMINATE, request.attempt_id)
    else:
        assert repairs.transition(request, claim, "awaiting_validation", result_sha=head)
        authority.mark_invocation()
        authority.mark_completion(code_changed=True, evidence="published corrective commit")
    dispositions = [_disposition(thread.id, "STILL_VALID" if scenario == "still-valid" and i == 2 else "ADDRESSED") for i, thread in enumerate(roots)]
    for disposition in dispositions:
        disposition["evidence"] = "tests/toolbar.spec.ts asserts the original user-visible behavior at tracked.txt:1"
    report = AdversarialValidationResult(
        result="INCONCLUSIVE",
        local_repair_generation_id=authority.generation_id,
        summary="Verification limited to 3 pending local correction target(s): 3 disposition(s) returned, 0 target(s) NOT verified. No full PR validation was performed.",
        thread_dispositions=[ReviewThreadDisposition(**item) for item in dispositions],
    )
    native_review = {"id": 6500579564 if incident else 6498473189, "state": "COMMENTED", "body": format_adversarial_review_summary(report, head), "user": {"login": reviewer}, "commit_id": head}
    if incident:
        native_review["user"] = {"login": reviewer, "id": 357604298}

    native_reviews = [native_review]

    class NativeReadback(SimpleNamespace):
        def get_pr_review_threads_strict(self, *_):
            return roots

    client = NativeReadback(
        get_authenticated_controller_identity=lambda *_: ControllerIdentity("auto-coder-bot", account_id=20),
        resolve_github_account_identity=lambda *_: ControllerIdentity("auto-coder-bot", account_id=20),
        get_pull_request_head_sha_strict=lambda *_: pr_data["head"]["sha"],
        get_pull_request_metadata_strict=lambda *_: pr_data,
        get_pull_request_routing_metadata_strict=lambda *_: PullRequestRoutingMetadata(*ns, "open", body, repo, "repair", pr_data["head"]["sha"]),
        get_pr_reviews_strict=lambda *_, **kw: native_reviews,
        get_pr_comments_strict=lambda *_: [],
        get_pr_comments=lambda *_: [],
        resolve_review_thread=forbidden,
        reply_to_review_comment=forbidden,
    )
    install_pr_history(client, lambda *_: pr_data["head"]["sha"])
    config = AutomationConfig()
    config.AUTO_MERGE = True
    config.ENABLE_ADVERSARIAL_VALIDATION = True
    monkeypatch.setattr(worker, "check_github_actions_and_exit_if_in_progress", lambda *a, **kw: True)
    monkeypatch.setattr(worker, "_get_mergeable_state", lambda *a, **kw: {"mergeable": True, "merge_state_status": "clean"})
    monkeypatch.setattr(worker, "_check_github_actions_status", authoritative_ci_status(success=True, ids=[51626005435] if incident else [1]))
    monkeypatch.setattr(worker, "resolve_reviewer_app_identity", lambda *_: ReviewerAppIdentity(reviewer, 7))
    if incident:
        from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
        from auto_coder.adversarial_validator import format_adversarial_validation_comment
        from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts

        with monkeypatch.context() as setup:
            specs = ReviewSpecifications(setup, tmp_path)
            specs.adopt(repo, number, 6222, "## Requirements\nREQ-001: Exercise the original regression boundaries.")
            contract = specs.resolve(client, repo, pr_data=pr_data).managed_contract
        assert contract is not None
        observe_admission = False
        refuse_next_contract_read = False

        def resolve_product(_self, repository, pr_number, **kwargs):
            nonlocal refuse_next_contract_read
            assert (repository, pr_number) == (repo, number)
            if refuse_next_contract_read:
                refuse_next_contract_read = False
                raise ManagedContractUnavailable("Fixture adopted role unavailable during scoped readback")
            if observe_admission and recovery and any(not root.is_resolved for root in roots):
                refuse_next_contract_read = scenario == "incident-scope-unavailable"
                raise ManagedContractUnavailable("Fixture adoption read unavailable at ordinary eligibility")
            return contract

        monkeypatch.setattr(ManagedImplementationContracts, "resolve_pr", resolve_product)
        eligibility = worker._get_adversarial_validation_eligibility
        eligibility_reads = []

        def observe_eligibility(*args):
            nonlocal observe_admission
            observe_admission = True
            try:
                observed = eligibility(*args)
                eligibility_reads.append(observed)
                return observed
            finally:
                observe_admission = False

        monkeypatch.setattr(worker, "_get_adversarial_validation_eligibility", observe_eligibility)
        configured_login = "different-reviewer[bot]" if scenario == "incident-app-mismatch" else reviewer
        monkeypatch.setattr(worker, "resolve_reviewer_app_identity", lambda *_: ReviewerAppIdentity(configured_login, 7))
        monkeypatch.setattr(worker, "_resolve_eligible_review_thread_ids", lambda *_: set())
        codex_gate = MagicMock(return_value=worker.CodexReviewState(present=not settles, completed=False))
        monkeypatch.setattr(worker, "_get_codex_review_state", codex_gate)
        attempts = AdversarialValidationAttemptRepository(repo)
        prior = attempts.start(number, prior_head)
        attempts.finish(prior.attempt_id, "NEEDS_TESTS")
        attempts.mark_published(prior.attempt_id)
        result = AdversarialValidationResult(result="NEEDS_TESTS", summary="Missing regression coverage", attempt_id=prior.attempt_id, attempt_sequence=prior.sequence)
        native_reviews.insert(0, {"id": 6496766506, "state": "CHANGES_REQUESTED", "body": format_adversarial_validation_comment(result, prior_head), "user": {"login": reviewer, "id": 357604298}, "commit_id": prior_head})
        config.MAX_ADVERSARIAL_VALIDATIONS = None
        config.MAX_ADVERSARIAL_REVIEWS = None
    if scenario == "new-contract":
        specs = ReviewSpecifications(monkeypatch, tmp_path)
        specs.adopt(repo, number, 8, "## Requirements\nREQ-001: Preserve the old boundary.")
        monkeypatch.setattr(worker, "_scoped_local_contract_identity", lambda *_: specs.resolve(client, repo, pr_data=pr_data).managed_contract.adoption.adoption_id)
        monkeypatch.setattr(worker, "_get_adversarial_validation_eligibility", lambda *a: worker.AdversarialValidationEligibility())
    if scenario == "unmanaged-contract":
        from auto_coder.issue_context import IssueOracleResolution, VerifiedIssueOracle

        issue = VerifiedIssueOracle(8, "Original title", "## Requirements\nREQ-001: Exercise the original user behavior.", updated_at="first")
        monkeypatch.setattr(worker, "resolve_issue_oracles", lambda *a, **kw: IssueOracleResolution((8,), (issue,)))
        monkeypatch.setattr("auto_coder.issue_context.resolve_issue_oracles", lambda *a, **kw: IssueOracleResolution((8,), (issue,)))
        monkeypatch.setattr(worker, "_get_adversarial_validation_eligibility", lambda *a: worker.AdversarialValidationEligibility())
        client.get_parent_issue_details = lambda *_: None
    else:
        monkeypatch.setattr(worker, "get_linked_issues_context", lambda *a: "")

    monkeypatch.setattr(worker, "isolated_pr_head_worktree", lambda *a: nullcontext(repository))
    monkeypatch.setattr("auto_coder.cli_helpers.resolve_adversarial_validation_availability", lambda **kw: SimpleNamespace(backend_manager=object()))
    monkeypatch.setattr("auto_coder.local_review_repair.select_local_review_repair_candidates", lambda *_: ["codex-exec-cloud"])
    monkeypatch.setattr(worker, "publish_adversarial_review", forbidden)
    monkeypatch.setattr(worker, "_merge_pr", forbidden)
    ordinary_calls = []
    publication_statuses = []

    def independent_review(*args, **kwargs):
        expected_claims = () if scenario == "ordinary-root" else tuple(thread.id for thread in roots)
        assert tuple(thread.thread_id for thread in kwargs["claimed_review_threads"]) == expected_claims
        ordinary_calls.append(kwargs["followup"].attempt_id)
        if scenario == "ordinary-reconciliation" or (scenario == "root-growth" and len(ordinary_calls) == 1):
            raise RuntimeError("Isolated independent reviewer returned no verdict")
        if scenario == "stale-review-input" and len(ordinary_calls) == 1:
            roots[0].comments[0].body += "\nNew discussion observed before handoff."
            return AdversarialValidationResult(result="NEEDS_FIX", summary="The result describes an older discussion.")
        return AdversarialValidationResult(result="INCONCLUSIVE", summary="Independent reviewer completed without authority to close a thread.")

    if scenario == "ordinary-stale-root":
        monkeypatch.setattr(worker, "_get_adversarial_validation_eligibility", lambda *a: worker.AdversarialValidationEligibility(issue_numbers=(1,)))

        def change_root_before_review(*args):
            roots[0].comments[0].body += "\nThis evidence changed just before independent review."
            return worker.CodexReviewState()

        monkeypatch.setattr(worker, "_get_codex_review_state", change_root_before_review)

    if scenario in {"ordinary-reconciliation", "ordinary-root", "ordinary-no-authority", "root-growth", "stale-review-input"}:
        monkeypatch.setattr(worker, "_get_adversarial_validation_eligibility", lambda *a: worker.AdversarialValidationEligibility(issue_numbers=(1,)))
        monkeypatch.setattr(worker, "_observe_codex_cloud_remediation_activity", lambda *a, **kw: None)
        monkeypatch.setattr(worker, "run_adversarial_validation", independent_review)

        if scenario == "ordinary-root":
            from auto_coder import adversarial_validator as validator

            manager = MagicMock()
            manager.get_current_backend_identity.return_value = ("codex", "cli", "fixture")
            monkeypatch.setattr("auto_coder.cli_helpers.resolve_adversarial_validation_availability", lambda **kw: SimpleNamespace(backend_manager=manager))
            monkeypatch.setattr(
                validator,
                "build_adversarial_validation_context",
                lambda *a, **kw: validator.AdversarialValidationContext(
                    repo_name=repo,
                    pr_number=number,
                    pr_title="Ordinary review evidence",
                    pr_diff="tracked.txt changes",
                    issue_context="Verified fixture contract",
                    issue_requirements=[validator.IssueRequirement("REQ-001", "Verify toolbar keyboard activation.")],
                ),
            )
            monkeypatch.setattr(worker, "run_adversarial_validation", validator.run_adversarial_validation)

            def observe_prompt(prompt, *, backend_manager, is_noedit):
                ordinary_calls.append(prompt)
                assert "Ordinary reconciliation evidence (context only):" in prompt
                assert is_noedit is True
                context = prompt.split("Ordinary reconciliation evidence (context only):", 1)[1]
                for root in roots:
                    assert f'"thread_id": "{root.id}"' in context
                    assert f'"root_comment_id": {root.comments[0].database_id}' in context
                    assert root.comments[0].body in context
                    assert root.comments[1].body in context
                assert "(No claimed-addressed review threads for this run.)" in prompt
                return json.dumps(
                    {
                        "result": "INCONCLUSIVE",
                        "summary": "The toolbar evidence was inspected; native closure authority remains outstanding.",
                        "requirement_coverage": [{"requirement_id": "REQ-001", "status": "UNVERIFIED", "evidence": "The existing test does not establish keyboard activation."}],
                        "decision_critical_evidence_gaps": [{"requirement_id": "REQ-001", "evidence_needed": "A test that exercises keyboard activation.", "recovery_attempts": ["Inspected the tracked source and existing toolbar spec."]}],
                        "thread_dispositions": [_disposition(root.id, "ADDRESSED") for root in roots],
                    }
                )

            monkeypatch.setattr(validator, "run_llm_prompt", observe_prompt)

        def observe_publication(_repo, _number, _head, result, **kwargs):
            from auto_coder.github_app_reviewer import ReviewPublicationResult

            expected_status = "ERROR" if scenario == "ordinary-reconciliation" or (scenario == "root-growth" and len(ordinary_calls) == 1) else "INCONCLUSIVE"
            assert result.result == expected_status, (result.summary, result.diagnostic_category, result.diagnostic_reason)
            if scenario == "ordinary-root":
                assert result.summary.startswith("The toolbar evidence was inspected; native closure authority remains outstanding.")
                assert result.thread_dispositions == []
            publication_statuses.append(result.result)
            if scenario == "ordinary-root" or (scenario == "root-growth" and result.result == "ERROR"):
                from auto_coder.adversarial_validator import format_adversarial_validation_comment

                native_reviews.append({"id": 6498473190, "state": "COMMENTED", "body": format_adversarial_validation_comment(result, head), "user": {"login": reviewer}, "commit_id": head})
                return ReviewPublicationResult(success=True, event="COMMENT")
            return ReviewPublicationResult(reason="isolated no-send observer", definitely_not_sent=True, policy_refusal=True)

        monkeypatch.setattr(worker, "publish_adversarial_review", observe_publication)
    elif settles:
        from auto_coder.adversarial_validator import AdversarialValidationContext, validation_input_identity
        from auto_coder.github_app_reviewer import ReviewPublicationResult
        from auto_coder.specification_product_verification import ProductVerificationService

        effects = []

        def reply(repository, pr_number, root_id, body):
            assert (repository, pr_number) == (repo, number)
            root = next(root for root in roots if root.comments[0].database_id == root_id)
            effects.append(("reply", root.id))
            root.comments.append(ReviewThreadComment(database_id=root_id + 1000, author_login="auto-coder-bot", author_id=20, body=body, in_reply_to_id=root_id))

        def update(repository, comment_id, body):
            assert repository == repo
            root = next(root for root in roots if root.comments[-1].database_id == comment_id)
            effects.append(("update", root.id))
            root.comments[-1].body = body

        def resolve(thread_id):
            effects.append(("resolve", thread_id))
            next(root for root in roots if root.id == thread_id).is_resolved = True

        client.reply_to_review_thread = reply
        client.update_review_thread_comment = update
        client.resolve_review_thread = resolve
        context = AdversarialValidationContext(adopted_specification_id=contract.adoption.adoption_id, product_head_sha=head, product_base_sha=pr_data["base"]["sha"])

        def review(*args, **kwargs):
            claimed = kwargs["claimed_review_threads"]
            assert [thread.thread_id for thread in claimed] == [root.id for root in roots]
            ordinary_calls.append(kwargs["followup"].attempt_id)
            return AdversarialValidationResult(
                result="INCONCLUSIVE",
                summary="Independent checks verified these roots. Full review remains inconclusive.",
                review_input_context_identity=validation_input_identity(context),
                thread_dispositions=[ReviewThreadDisposition(**(_disposition(thread.thread_id, "ADDRESSED") | {"evidence": "tests/toolbar.spec.ts exercises the original regression boundary in tracked.txt"}), discussion_evidence_digest=thread.discussion_evidence_digest) for thread in claimed],
            )

        def publish(_repo, _number, _head, result, **kwargs):
            assert result.result == "INCONCLUSIVE"
            publication_statuses.append(result.result)
            native_reviews.append({"id": 6500579565, "state": "COMMENTED", "body": format_adversarial_validation_comment(result, head), "user": {"login": reviewer}, "commit_id": head})
            return ReviewPublicationResult(success=True, event="COMMENT")

        monkeypatch.setattr(worker, "build_adversarial_validation_context", lambda *a, **kw: context)
        monkeypatch.setattr(ProductVerificationService, "record_pr", lambda *a, **kw: SimpleNamespace(status="inconclusive"))
        monkeypatch.setattr(ProductVerificationService, "ordinary_verdict", lambda *a, **kw: next(iter(publication_statuses), None))
        monkeypatch.setattr(worker, "_observe_codex_cloud_remediation_activity", lambda *a, **kw: None)
        monkeypatch.setattr(worker, "run_adversarial_validation", review)
        monkeypatch.setattr(worker, "publish_adversarial_review", publish)
    else:
        monkeypatch.setattr(worker, "run_adversarial_validation", forbidden)
    monkeypatch.setattr("auto_coder.pr_correction_job.build_captured_executor", forbidden)
    assert worker._get_published_adversarial_validation_status(client, repo, number, head) == (None, None)
    monkeypatch.setattr(TraceCollector, "_instance", None)
    collector = get_trace_collector()
    with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=json.dumps({"thread_dispositions": dispositions})) as scoped:
        verifications = LocalRepairVerificationStore(local_review_repair_db_path(repo).with_name("local_review_verifications.sqlite3"))
        if seeded:
            # Seed the published checkpoint and allowance using fixture contract
            # bytes and discussion. The worker stops before checkout and review.
            assert verifications.claim(authority.generation_id, head)
            if incident:
                from auto_coder.review_thread_validation import substantive_discussion_digest

                targets = [ClaimedReviewThread(thread_id=root.id, root_comment_database_id=root.comments[0].database_id, original_finding=root.comments[0].body, discussion_evidence_digest=substantive_discussion_digest(root, "")) for root in roots]
                bindings = worker._scoped_local_bindings(client, repo, pr_data, targets)
                assert set(bindings) == set(ids)
                for binding in bindings.values():
                    assert binding.base_sha == pr_data["base"]["sha"]
                    assert binding.adoption == contract.adoption.adoption_id
                    assert len(binding.canonical_scope) == 1
                verifications.complete(authority.generation_id, head, report, base_sha=pr_data["base"]["sha"], bindings=bindings)
            else:
                verifications.complete(authority.generation_id, head, report)
            assert verifications.mark_published(authority.generation_id, head, verifications.get(authority.generation_id, head).response)
            generation = ledger.get_snapshot(*ns).get_generation(authority.generation_id)
            assert generation and generation.completion_seq is not None
            observations = tuple(ValidationObservation(identity, False, validation_seq=generation.completion_seq + 1, evidence=f"scoped independent verification at {head}: {dispositions[i]['evidence']}") for i, identity in enumerate(ids))
            ledger.record_validation_results(*ns, "incident verification", authority.epoch, authority.generation_id, observations)
        elif scenario != "uncertain":
            with collector.start_execution(repo, "pr", number, origin="worker"):
                first = worker._handle_pr_merge(client, repo, pr_data, config, {})
            assert scoped.call_count == 1
        if not seeded and scenario not in {"uncertain", "ordinary-root", "ordinary-stale-root", "ordinary-no-authority"}:
            assert any("0 confirmed, 3 unfinished" in action for action in first), first
            events = [event for event in collector.get_snapshot(repository=repo, item_type="pr", item_number=number).events if event.stage_id == "pr.review-thread-closure"]
            assert events[-1].facts["confirmed_count"] == 0
            assert events[-1].facts["unfinished_count"] == 3
            assert {(item["phase"], item["reason"]) for item in events[-1].facts["unfinished"] if item["thread_id"] != "target-3" or scenario != "still-valid"} == {
                ("discussion-freshness", "Discussion changed since independent validation"),
            }
        if scenario != "uncertain":
            checkpoint = verifications.get(authority.generation_id, head)
            assert (checkpoint.phase, checkpoint.published) == ("completed", True)
            original = ledger.get_snapshot(*ns).get_generation(authority.generation_id)
            assert original.lifecycle_state == GenerationLifecycleState.SETTLED
            assert original.get_settlement(ids[0]).settlement == BlockerSettlement.CORRECTED
            assert original.get_settlement(ids[1]).settlement == BlockerSettlement.CORRECTED
            assert original.get_settlement(ids[2]).settlement == (BlockerSettlement.STILL_OPEN if scenario == "still-valid" else BlockerSettlement.CORRECTED)
            assert [item.charged for item in original.settlements].count(True) == (1 if scenario == "still-valid" else 0)
        assert block_ledger.get_snapshot(*ns) == canonical
        assert all(not root.is_resolved and len(root.comments) == (2 if scenario == "ordinary-root" else 1) for root in roots)
        expected = ()
        if scenario == "new-feedback":
            roots.append(ReviewThread(id="new", is_resolved=False, comments=[ReviewThreadComment(database_id=4, author_login=reviewer, body="Genuinely new actionable finding")]))
            expected = (_review_feedback_identity(f"{repo}#{number}:local:", roots[-1], 0),)
        if scenario == "still-valid":
            expected = (ids[-1],)
        if scenario == "new-head":
            _git(repository, "commit", "--allow-empty", "-m", "advance target")
            pr_data["head"]["sha"] = _git(repository, "rev-parse", "HEAD")
            expected = ids
        if scenario == "new-base":
            pr_data["base"]["sha"] = baseline
            expected = ids
        if scenario == "revised-root":
            roots[0].comments[0].body += "\nA new independently actionable counterexample"
            expected = (ids[0],)
        if scenario == "new-contract":
            specs.adopt(repo, number, 8, "## Requirements\nREQ-001: Exercise the new authority boundary.")
            expected = ids
        if scenario in {"new-base", "new-contract", "revised-root"}:
            saved = worker._send_adversarial_validation_feedback_to_cloud_task(repo, pr_data, head, "", client, [root.comments[0].body for root in roots], config)
            assert worker.classify_repair_handoff(saved) == (worker.HANDOFF_WAITING, worker.WAIT_RECONCILIATION)
            assert LocalJobStore().discover_unsettled() == ()
        if scenario == "unmanaged-contract":
            issue = replace(issue, title="Renamed metadata", updated_at="later", body=issue.body + "\n\n## Tracking\nStatus changed.")
            worker._handle_pr_merge(client, repo, pr_data, config, {})
            assert LocalJobStore().discover_unsettled() == ()
            issue = replace(issue, body=issue.body.replace("original user behavior", "new user behavior"))
            expected = ids
        if scenario == "incident-scope-changed":
            roots[0].comments[0].body += "\nNew substantive evidence."
        if scenario == "incident-human-root":
            roots.append(ReviewThread(id="unrelated-human", is_resolved=False, comments=[ReviewThreadComment(database_id=5, author_login="human", author_id=71, body="Independent human finding.")]))
        before = ledger.get_snapshot(*ns)
        if scenario == "uncertain":
            assert before.get_outstanding_generation().lifecycle_state == GenerationLifecycleState.INDETERMINATE
        assert LocalJobStore().discover_unsettled() == ()
        for index in range(3 if scenario in {"root-growth", "stale-review-input"} else 1 if scenario == "ordinary-stale-root" else 2):
            if scenario == "root-growth" and index == 1:
                roots.append(ReviewThread(id="new-authentic", is_resolved=False, comments=[ReviewThreadComment(database_id=4, author_login=reviewer, body="### Auto-Coder material test-oracle gap\nNew independent concern")]))
            status = ProcessedPRResult(pr_data=pr_data)
            with collector.start_execution(repo, "pr", number, origin="worker"):
                replay = worker._handle_pr_merge(client, repo, pr_data, config, {}, processing_status=status)
            if scenario == "ordinary-root" and index == 0:
                assert publication_statuses == ["INCONCLUSIVE"], repr(replay)
                assert any("native closure authority remains outstanding" in action for action in replay)
                assert _git(repository, "status", "--porcelain") == ""
                assert _git(repository, "rev-parse", "HEAD") == head
            fresh = RepairAllowanceLedger().get_snapshot(*ns)
            jobs = LocalJobStore().discover_unsettled()
            if expected:
                (job,) = jobs
                captured = json.loads(job.invocation_input)
                assert tuple(captured["feedback_identities"]) == expected
                for root in roots:
                    identity = _review_feedback_identity(f"{repo}#{number}:local:", root, 0)
                    assert (root.comments[0].body in captured["prompt"]) is (identity in expected)
                assert not job.provider_entered
                assert len(fresh.generations) == 2
                assert fresh.get_outstanding_generation().covered_blocker_ids == expected
            else:
                assert jobs == (), replay
                assert fresh == before
                if scenario in {"same", "exact-legacy"}:
                    assert "outstanding thread closure" in status.target_reason
                    events = [event for event in collector.get_snapshot(repository=repo, item_type="pr", item_number=number).events if event.stage_id == "pr.repair-delegation"]
                    assert events[-1].facts["local_phase"] == "verified_scope"
        if settles:
            from auto_coder.canonical_pr_blocker_ledger import BlockerDisposition
            from auto_coder.review_thread_closure_receipt import observe_closure_receipt

            assert len(ordinary_calls) == 1, replay
            assert publication_statuses == ["INCONCLUSIVE"], replay
            settled_snapshot = block_ledger.get_snapshot(*ns)
            for root, blocker_id in zip(roots, blocker_ids, strict=True):
                assert settled_snapshot.get_blocker(f"blk_{blocker_id}").disposition is BlockerDisposition.VERIFIED_CORRECTION
                assert [effect for effect, thread_id in effects if thread_id == root.id] == ["reply", "resolve", "update"], [event.facts for event in collector.get_snapshot(repository=repo, item_type="pr", item_number=number).events if event.stage_id == "pr.review-thread-closure"]
                observed = observe_closure_receipt(client, repo, number, root.id, root.comments[0].database_id)
                assert observed.thread.is_resolved and observed.receipt.phase == "RESOLVED"
                assert observed.receipt.validated_head_sha == head
        elif incident:
            assert attempts.latest_sequence(number, head) == 0
            assert all(not root.is_resolved for root in roots)
            assert block_ledger.get_snapshot(*ns) == canonical
            events = collector.get_snapshot(repository=repo, item_type="pr", item_number=number).events
            readbacks = [event for event in events if (event.facts or {}).get("effect") == "scoped-local-closure-readback"]
            expected_wait = [
                "All GitHub Actions checks passed for PR #6276",
                "Skipping merge for PR #6276 due to unresolved review threads",
                "Prior scoped correction for PR #6276 requires reconciliation at the current target. Independent review and any outstanding thread closure still apply. Canonical closure requires separate authority.",
            ]
            if scenario == "incident-oracle-unavailable":
                assert len(eligibility_reads) == 2 and all(item.lookup_error for item in eligibility_reads)
                assert list(replay) == [expected_wait[0], "PR #6276 has 3 claimed-addressed review thread(s) pending independent validation", "Waiting for Codex GitHub review to complete for PR #6276; adversarial validation not started"]
                assert codex_gate.call_count == 2
            elif recovery:
                assert len(eligibility_reads) == 2 and all(item.lookup_error for item in eligibility_reads)
                reason = "Fixture adopted role unavailable during scoped readback" if scenario == "incident-scope-unavailable" else "Ordinary eligibility could not be recovered"
                assert any(reason in action for action in replay)
                codex_gate.assert_not_called()
            elif scenario == "incident-app-mismatch":
                assert len(eligibility_reads) == 2 and all(item.issue_numbers == (6222,) for item in eligibility_reads)
                assert list(replay) == expected_wait + ["Independent ordinary-root review requires canonical scope and a configured reviewer identity for each remaining thread"]
                codex_gate.assert_not_called()
            else:
                assert len(eligibility_reads) == 4 and all(item.issue_numbers == (6222,) for item in eligibility_reads)
                assert list(replay) == [expected_wait[0], "PR #6276 has 3 claimed-addressed review thread(s) pending independent validation", "Waiting for Codex GitHub review to complete for PR #6276; adversarial validation not started"]
                assert codex_gate.call_count == 2
            expected_readbacks = [] if scenario != "incident-app-mismatch" else [[{"thread_id": root.id, "native_resolved": False, "receipt_observed": False} for root in roots]]
            assert [event.facts["observations"] for event in readbacks] == expected_readbacks
        if scenario in {"same", "exact-legacy"}:
            events = [event for event in collector.get_snapshot(repository=repo, item_type="pr", item_number=number).events if (event.facts or {}).get("effect") == "scoped-local-closure-readback"]
            assert len(events) == 1
            assert events[0].facts["observations"] == [{"thread_id": root.id, "native_resolved": False, "receipt_observed": False} for root in roots]
            feedback = worker._send_adversarial_validation_feedback_to_cloud_task(repo, pr_data, head, "", client, [root.comments[0].body for root in roots], config)
            assert worker.classify_repair_handoff(feedback) == (worker.HANDOFF_WAITING, worker.WAIT_RECONCILIATION)
            assert ledger.get_snapshot(*ns) == before
            assert LocalJobStore().discover_unsettled() == ()
        if scenario == "unmanaged-contract":
            from auto_coder.pr_correction_job import PRCorrectionJobAdapter

            adapter = PRCorrectionJobAdapter(client, forbidden, LocalJobStore())
            assert adapter._authority_is_current(job)
            issue = replace(issue, body=issue.body.replace("new user behavior", "third user behavior"))
            assert not adapter.authorize_provider_entry(job)
            assert LocalJobStore().get(job.job_id) == job
        if scenario == "compound":
            from auto_coder.adversarial_validator import RequirementObservation
            from auto_coder.canonical_pr_blocker_ledger import CorrectionScope, QualifiedRequirement

            new_blocker, _ = block_ledger.admit_blocker(
                *ns,
                "new compound concern",
                canonical.ledger_revision,
                BlockerAdmissionPayload(
                    category="TEST_ORACLE",
                    qualified_requirements=(QualifiedRequirement(issue_number=8, requirement_id="REQ-001"),),
                    authoritative_boundary="tracked.txt",
                    accepted_scope=CorrectionScope(description="New compound regression"),
                    aliases=(BlockerAlias("github_root_comment", "1"),),
                ),
            )
            blocked = worker._handle_pr_merge(client, repo, pr_data, config, {})
            assert LocalJobStore().discover_unsettled() == (), blocked
            observation = RequirementObservation(
                observation_id="new_observation",
                owner_concern_id=f"canonical:{new_blocker}",
                requirement_id="#8/REQ-001",
                scope="separate behavior",
                outcome="VIOLATED",
                expected_correction_outcome="The new compound regression demonstrates the separate behavior.",
                assessment_head_sha=head,
                evidence="The new compound regression is absent.",
            )
            handoff = worker._send_adversarial_validation_feedback_to_cloud_task(
                repo,
                pr_data,
                head,
                "",
                client,
                [roots[0].comments[0].body],
                config,
                canonical_blocker_ids=(f"blk_{blocker_ids[0]}", new_blocker),
                requirement_observations=(observation,),
            )
            (job,) = LocalJobStore().discover_unsettled()
            captured = json.loads(job.invocation_input)
            assert tuple(captured["feedback_identities"]) == ids[:1]
            assert new_blocker in captured["prompt"], handoff
            assert f"blk_{blocker_ids[0]}" not in captured["prompt"]
            assert roots[0].comments[0].body not in captured["prompt"]
            assert not job.provider_entered
            from auto_coder.pr_correction_job import PRCorrectionJobAdapter

            adapter = PRCorrectionJobAdapter(client, forbidden, LocalJobStore())
            assert adapter._authority_is_current(job)
            original_base = pr_data["base"]["sha"]
            pr_data["base"]["sha"] = baseline
            assert not adapter.authorize_provider_entry(job)
            pr_data["base"]["sha"] = original_base
            roots[0].comments[0].body += "\nFurther substantive evidence after durable admission."
            assert not adapter.authorize_provider_entry(job)
            assert LocalJobStore().get(job.job_id) == job
        if scenario == "ordinary-reconciliation":
            events = [event for event in collector.get_snapshot(repository=repo, item_type="pr", item_number=number).events if (event.facts or {}).get("effect") == "scoped-local-reconciliation"]
            assert len(ordinary_calls) == 1, replay
            assert [event.facts["attempt_id"] for event in events] == ordinary_calls
        if scenario == "ordinary-root":
            manager.continue_session.assert_not_called()
        if scenario == "ordinary-stale-root":
            assert any("Scoped reconciliation input changed before independent review" in action for action in replay)
            assert not ordinary_calls and not publication_statuses
        if scenario == "stale-review-input":
            assert publication_statuses == ["INCONCLUSIVE"], replay
            assert len(ordinary_calls) == 2, replay
            assert LocalJobStore().discover_unsettled() == ()
        if scenario in {"ordinary-root", "ordinary-no-authority", "root-growth"}:
            expected_statuses = {"ordinary-root": ["INCONCLUSIVE"], "ordinary-no-authority": [], "root-growth": ["ERROR", "INCONCLUSIVE"]}[scenario]
            assert publication_statuses == expected_statuses, replay
            assert len(ordinary_calls) == len(expected_statuses), replay
            assert all(not root.is_resolved for root in roots)
            assert block_ledger.get_snapshot(*ns) == canonical
            if scenario == "ordinary-no-authority":
                assert any("requires canonical scope and a configured reviewer identity" in action for action in replay), replay
        assert scoped.call_count == (0 if seeded or scenario == "uncertain" else 1)
