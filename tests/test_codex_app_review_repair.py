"""Ordinary review repair retains App authority through the native owner fence."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import get_ident
from unittest.mock import Mock, patch

import httpx
import pytest

from auto_coder import managed_implementation_handoff, pr_processor
from auto_coder.automation_config import AutomationConfig
from auto_coder.cloud_run import CloudRunRepository
from auto_coder.codex_cloud_client import CodexCloudClient, PendingCodexFollowUp, _codex_followup_state_path, _load_pending_followups, _save_pending_followups
from auto_coder.codex_wham_client import FollowUpDeliveryOutcome, FollowUpDeliveryResult
from auto_coder.codex_work_fence import CodexWorkFence, production_codex_fence
from auto_coder.controller_identity_history import ControllerIdentityHistoryError, controller_author_set_for_client
from auto_coder.execution_trace import Outcome
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.pr_no_commit_recovery import review_repair_state_lock
from auto_coder.util.gh_cache import GitHubClient, ReviewThread
from tests.test_controller_issue_pr_auth import RenewableProvider
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_scoped_review_followup import HEAD, PR, REPO, TASK


@dataclass
class AppReviewRepair:
    github: GitHubClient
    data: dict
    old: ReviewThread
    new: ReviewThread
    wham: Mock
    checks: Mock
    guard_checks: Mock
    stages: Mock

    def submit(self, threads=None):
        selected = threads or (self.old,)
        config = AutomationConfig()
        config.AUTO_MERGE = True
        gate = pr_processor.ClaimedReviewThreadGateState(unresolved=selected, blocking_unresolved=selected, has_blocking_unresolved=True)
        outcomes = []
        delegate = pr_processor._delegate_cloud_review_thread_repair

        def deliver(*args, **kwargs):
            outcome = delegate(*args, **kwargs)
            outcomes.append(outcome)
            return outcome

        with (
            patch.object(pr_processor, "_get_claimed_review_thread_state", return_value=gate),
            patch.object(pr_processor, "_delegate_cloud_review_thread_repair", side_effect=deliver),
        ):
            result = pr_processor._handle_pr_merge(self.github, REPO, self.data, config, {})
        assert len(outcomes) == 1, result
        return outcomes[0]


@pytest.fixture
def app_review(ordinary, monkeypatch):
    _run, old, new, wham, native, _incarnation = ordinary
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(GitHubClient, "_instance", None)

    def no_network(*args, **kwargs):
        pytest.fail("Unexpected network request")

    def no_legacy():
        pytest.fail("Ordinary review repair must retain its repository-scoped App client")

    monkeypatch.setattr("socket.socket.connect", no_network)
    monkeypatch.setattr(GitHubClient, "get_instance", staticmethod(no_legacy))
    client = GitHubClient(auth_provider=RenewableProvider(), repository=REPO)
    admitted = native.api_for.side_effect.__self__

    def specification_client(repository, **kwargs):
        assert repository == admitted.pair.specification.canonical_name
        return admitted

    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", specification_client)
    # Use the existing adopted Issue/native review fixtures at the read boundary.
    # Receipt resolution, publication attribution, journal and owner fence stay real.
    for method in (
        "api_for",
        "invalidate_issue_reads_for_adjudication",
        "get_issue_dispatch_snapshot_strict",
        "get_parent_issue_details_strict",
        "get_direct_sub_issues_strict",
        "get_blocked_by_strict",
        "get_authenticated_controller_identity",
        "get_authenticated_user_login",
        "get_pr_comments",
        "get_pr_comments_strict",
        "get_pr_review_threads_strict",
        "get_pr_reviews_strict",
        "get_pr_automation_history_strict",
    ):
        monkeypatch.setattr(client, method, getattr(native, method))
    data = native.get_pull_request_metadata_strict.return_value

    def request(method, url, **kwargs):
        assert method == "GET"
        assert httpx.URL(url).path == f"/repos/{REPO}/pulls/{PR}"
        assert kwargs["headers"]["Authorization"].startswith("Bearer installation-")
        return httpx.Response(200, json=data, request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", request)
    monkeypatch.setattr(client, "add_comment_to_pr", native.add_comment_to_pr)
    wham.send_follow_up.return_value = FollowUpDeliveryResult(FollowUpDeliveryOutcome.DELIVERED, 200)
    with (
        patch.object(managed_implementation_handoff, "require_cloud_issue_receipt", wraps=managed_implementation_handoff.require_cloud_issue_receipt) as checks,
        patch.object(pr_processor, "_pr_automation_decision", wraps=pr_processor._pr_automation_decision) as guard_checks,
        patch.object(pr_processor, "_record_pr_stage", wraps=pr_processor._record_pr_stage) as stages,
    ):
        yield AppReviewRepair(client, data, old, new, wham, checks, guard_checks, stages)


def test_app_review_repair_checks_same_authority_and_delivers_once(app_review, monkeypatch):
    case = app_review
    execute = CodexWorkFence.execute
    receipt_counts = []

    def observed_execute(fence, *args, **kwargs):
        before = case.checks.call_count
        result = execute(fence, *args, **kwargs)
        receipt_counts.append((before, case.checks.call_count))
        return result

    monkeypatch.setattr(CodexWorkFence, "execute", observed_execute)
    result = case.submit()
    assert result.delivered, result
    assert len(receipt_counts) == 1
    before, after = receipt_counts[0]
    assert after == before + 1
    # The last two checks are fence construction and the check under its lock.
    assert case.checks.call_count >= 2
    first, immediate = case.checks.call_args_list[-2:]
    assert first.args == immediate.args
    assert all(call.args[1] is case.github for call in case.checks.call_args_list)
    run, authority = first.args
    assert authority is case.github
    assert (run.repo_name, run.issue_number, run.task_id) == (REPO, 9, TASK)
    assert case.guard_checks.call_count >= 2
    assert all(call.args[0] is case.github for call in case.guard_checks.call_args_list)
    case.wham.send_follow_up.assert_called_once()
    assert case.wham.send_follow_up.call_args.kwargs["task_id"] == TASK
    journal = _codex_followup_state_path(REPO)
    records = _load_pending_followups(journal)
    assert len(records) == 1
    receipt = next(iter(records.values()))
    assert (receipt.status, receipt.repair_repository, receipt.repair_pr_number, receipt.repair_head_sha) == ("delivered", REPO, PR, HEAD)
    before = journal.read_bytes()
    repeated = case.submit()
    assert not repeated.delivered and repeated.deferred, repeated
    case.wham.send_follow_up.assert_called_once()
    assert journal.read_bytes() == before
    delegations = [call.args for call in case.stages.call_args_list if call.args[1] == "pr.repair-delegation"]
    assert [call[3] for call in delegations] == [Outcome.ACCEPTED_HANDOFF, Outcome.DEFERRED]
    assert all(call[4]["effect"] == "review-thread-repair" for call in delegations)


@pytest.mark.parametrize("change", ["head-ref", "repository", "adoption", "missing-admission", "owner", "refused"])
def test_app_review_repair_final_changes_never_post(app_review, monkeypatch, change):
    case = app_review
    with patch("auto_coder.codex_work_fence.production_codex_fence", side_effect=ValueError("Controlled construction refusal")):
        refused = case.submit()
    assert not refused.delivered, refused
    assert not pr_processor._load_pending_review_feedback(pr_processor._cloud_review_repair_state_path(REPO))
    execute = CodexWorkFence.execute
    entered = []

    def changed_execute(fence, *args, **kwargs):
        entered.append(True)
        if change == "head-ref":
            case.data["head"]["ref"] = "different-branch"
        elif change == "repository":
            case.data["head"]["repo"]["full_name"] = "other/repo"
        elif change in {"adoption", "missing-admission"}:
            # Change the admitted run captured by the real fence lookup.
            run = case.checks.call_args.args[0]
            run.adoption_id = "wrong-adoption" if change == "adoption" else ""
        elif change == "owner":
            slots = ImplementationSlotRepository(REPO, 1)
            slots.release(ImplementationOwner("issue", 9))
            assert slots.reserve(ImplementationOwner("issue", 9))
            slots.establish_incarnation(ImplementationOwner("issue", 9))
        else:
            assess = pr_processor._pr_automation_decision
            monkeypatch.setattr(pr_processor, "_pr_automation_decision", lambda *a, **k: replace(assess(*a, **k), disposition="stopped", reason="Controlled final refusal"))
        return execute(fence, *args, **kwargs)

    monkeypatch.setattr(CodexWorkFence, "execute", changed_execute)
    result = case.submit()
    assert entered == [True], result
    assert not result.delivered, result
    case.wham.send_follow_up.assert_not_called()
    assert not _load_pending_followups(_codex_followup_state_path(REPO))


def test_app_review_repair_unknown_history_never_replays_or_sends_new_work(app_review):
    case = app_review
    case.wham.send_follow_up.return_value = FollowUpDeliveryResult(FollowUpDeliveryOutcome.INDETERMINATE, 502)
    first = case.submit()
    assert not first.delivered, first
    case.wham.send_follow_up.assert_called_once()
    journal = _codex_followup_state_path(REPO)
    records = _load_pending_followups(journal)
    assert len(records) == 1
    assert next(iter(records.values())).status == "indeterminate"
    before = journal.read_bytes()
    outer = pr_processor._cloud_review_repair_state_path(REPO)
    outer_before = outer.read_bytes()
    case.wham.reconcile_follow_up.return_value = None
    for threads in ((case.old,), (case.old, case.new), (case.new,)):
        result = case.submit(threads)
        assert not result.delivered, result
        case.wham.send_follow_up.assert_called_once()
        assert journal.read_bytes() == before
        assert outer.read_bytes() == outer_before


def test_app_review_fence_refusal_retries_same_owner_and_preserves_peer(app_review, monkeypatch):
    case = app_review
    outer = pr_processor._cloud_review_repair_state_path(REPO)
    peer = "owner/repo#999:codex-cloud:other-task:concurrent"

    def refuse(*args, **kwargs):
        # A distinct writer reserves while this invocation is in the sender.
        pr_processor._record_review_feedback_state(outer, set(), {peer})
        raise ValueError("Controlled fence construction refusal")

    with monkeypatch.context() as refusal:
        refusal.setattr("auto_coder.codex_work_fence.production_codex_fence", refuse)
        result = case.submit()
    assert not result.delivered, result
    assert "stopped before transport" in " ".join(result)
    case.wham.send_follow_up.assert_not_called()
    assert not _load_pending_followups(_codex_followup_state_path(REPO))
    assert json.loads(outer.read_text())["pending_feedback"] == [peer]

    before = case.checks.call_count
    recovered = case.submit()
    assert recovered.delivered, recovered
    assert case.checks.call_count >= before + 2
    assert all(call.args[1] is case.github for call in case.checks.call_args_list)
    run = case.checks.call_args.args[0]
    assert (run.repo_name, run.issue_number, run.task_id) == (REPO, 9, TASK)
    case.wham.send_follow_up.assert_called_once()
    assert case.wham.send_follow_up.call_args.kwargs["task_id"] == TASK
    assert json.loads(outer.read_text())["pending_feedback"] == [peer]
    receipt = next(iter(_load_pending_followups(_codex_followup_state_path(REPO)).values()))
    assert (receipt.status, receipt.repair_pr_number, receipt.repair_head_sha) == ("delivered", PR, HEAD)
    assert not case.submit().delivered
    case.wham.send_follow_up.assert_called_once()
    delegations = [call.args for call in case.stages.call_args_list if call.args[1] == "pr.repair-delegation"]
    assert [call[3] for call in delegations] == [Outcome.FAILED, Outcome.ACCEPTED_HANDOFF, Outcome.DEFERRED]
    assert all(call[4]["effect"] == "review-thread-repair" for call in delegations)


def test_app_review_fence_refusal_without_authority_retains_claim(app_review, monkeypatch):
    case = app_review
    outer = pr_processor._cloud_review_repair_state_path(REPO)
    retained = []

    def unavailable():
        raise ControllerIdentityHistoryError("Controlled unavailable authority")

    def refuse(*args, **kwargs):
        retained.append(outer.read_bytes())
        monkeypatch.setattr(pr_processor, "assert_active_controller_authority", unavailable)
        raise ValueError("Controlled fence construction refusal")

    monkeypatch.setattr("auto_coder.codex_work_fence.production_codex_fence", refuse)
    result = case.submit()
    assert not result.delivered, result
    assert result.diagnostic_reason == "controller_authority_unavailable"
    assert len(retained) == 1
    assert outer.read_bytes() == retained[0]
    assert len(json.loads(outer.read_text())["pending_feedback"]) == 1
    case.wham.send_follow_up.assert_not_called()


@pytest.mark.parametrize("change_at", ["lock-acquisition", "temp-write"])
def test_app_review_fence_refusal_rechecks_authority_inside_state_lock(app_review, monkeypatch, change_at):
    case = app_review
    outer = pr_processor._cloud_review_repair_state_path(REPO)
    temporary = outer.with_suffix(f"{outer.suffix}.{os.getpid()}.tmp")
    own = pr_processor._review_feedback_identity(f"{REPO}#{PR}:codex-cloud:{TASK}:", case.old, 0)
    peer = f"{REPO}#999:codex-cloud:other-task:pending"
    confirmed = f"{REPO}#998:codex-cloud:other-task:confirmed"
    retained = []
    changed_fingerprints = []
    inside_state_lock = False
    write_text = Path.write_text

    def rotate_controller():
        before = controller_author_set_for_client(case.github, REPO).fingerprint
        identity = case.github.get_authenticated_controller_identity.return_value
        case.github.get_authenticated_controller_identity.return_value = replace(identity, account_id=202)
        after = controller_author_set_for_client(case.github, REPO).fingerprint
        assert before != after
        changed_fingerprints.append((before, after))

    @contextmanager
    def acquisition_boundary(path):
        nonlocal inside_state_lock
        assert path == outer
        # Deterministically change authority after the release precheck, before
        # the awaited cross-process lock can admit the recorder.
        if change_at == "lock-acquisition":
            rotate_controller()
        with review_repair_state_lock(path):
            inside_state_lock = True
            try:
                yield
            finally:
                inside_state_lock = False

    def temp_write_boundary(path, *args, **kwargs):
        result = write_text(path, *args, **kwargs)
        if path == temporary:
            assert inside_state_lock
            assert outer.read_bytes() == retained[0]
            rotate_controller()
        return result

    def refuse(*args, **kwargs):
        # Keep both this invocation's fresh claim and unrelated original evidence.
        pr_processor._record_review_feedback_state(outer, {confirmed}, {peer})
        retained.append(outer.read_bytes())
        monkeypatch.setattr("auto_coder.pr_no_commit_recovery.review_repair_state_lock", acquisition_boundary)
        if change_at == "temp-write":
            monkeypatch.setattr(Path, "write_text", temp_write_boundary)
        raise ValueError("Controlled fence construction refusal")

    monkeypatch.setattr("auto_coder.codex_work_fence.production_codex_fence", refuse)
    result = case.submit()
    assert not result.delivered and result.deferred, result
    assert result.diagnostic_reason == "controller_authority_unavailable"
    assert len(retained) == len(changed_fingerprints) == 1
    assert outer.read_bytes() == retained[0]
    document = json.loads(outer.read_text())
    assert set(document["pending_feedback"]) == {own, peer}
    assert document["delivered_feedback"] == [confirmed]
    assert not _load_pending_followups(_codex_followup_state_path(REPO))
    case.wham.send_follow_up.assert_not_called()


def test_app_review_concurrent_same_finding_claim_is_not_owned(app_review, monkeypatch):
    outer = pr_processor._cloud_review_repair_state_path(REPO)
    original = pr_processor.get_claude_followup_wait_store
    retained = []

    def reserve_concurrently():
        identity = pr_processor._review_feedback_identity(f"{REPO}#{PR}:codex-cloud:{TASK}:", app_review.old, 0)
        pr_processor._record_review_feedback_state(outer, set(), {identity})
        retained.append(outer.read_bytes())
        return original()

    monkeypatch.setattr(pr_processor, "get_claude_followup_wait_store", reserve_concurrently)
    result = app_review.submit()
    assert not result.delivered, result
    assert result.diagnostic_reason == "unconfirmed_delivery_receipt"
    assert retained
    assert outer.read_bytes() == retained[-1]
    app_review.wham.send_follow_up.assert_not_called()


def test_app_review_historical_claim_without_native_entry_stays_unknown(app_review):
    outer = pr_processor._cloud_review_repair_state_path(REPO)
    own = pr_processor._review_feedback_identity(f"{REPO}#{PR}:codex-cloud:{TASK}:", app_review.old, 0)
    unrelated = f"{REPO}#{PR}:codex-cloud:{TASK}:unrelated"
    pr_processor._record_review_feedback_state(outer, {unrelated}, {own})
    journal = _codex_followup_state_path(REPO)
    _save_pending_followups(journal, {"unrelated": PendingCodexFollowUp(task_id=TASK, logical_identity=unrelated, status="delivered")})
    before = (outer.read_bytes(), journal.read_bytes())
    result = app_review.submit()
    assert not result.delivered, result
    assert result.diagnostic_reason == "unconfirmed_delivery_receipt"
    assert (outer.read_bytes(), journal.read_bytes()) == before
    app_review.wham.send_follow_up.assert_not_called()


def test_app_review_generic_false_does_not_release_claim(app_review, monkeypatch):
    monkeypatch.setattr(CodexCloudClient, "send_existing_pr_followup", lambda *args, **kwargs: False)
    result = app_review.submit()
    assert not result.delivered, result
    outer = pr_processor._cloud_review_repair_state_path(REPO)
    before = outer.read_bytes()
    assert len(pr_processor._load_pending_review_feedback(outer)) == 1
    repeated = app_review.submit()
    assert not repeated.delivered, repeated
    assert repeated.diagnostic_reason == "unconfirmed_delivery_receipt"
    assert outer.read_bytes() == before
    app_review.wham.send_follow_up.assert_not_called()


@pytest.mark.parametrize("other_path", ["ci", "ci-force", "conflict", "strong"])
def test_app_review_missing_identity_proof_does_not_escape_to_concurrent_paths(app_review, monkeypatch, other_path):
    case = app_review
    bounded_sender = CodexCloudClient.send_existing_pr_followup
    ordinary_thread = get_ident()
    observed = []

    def interleaved_sender(client, task_id, message, target, identities=(), **kwargs):
        assert kwargs["ordinary_review_no_send_proof"] is True

        def unrelated():
            # The parallel route must have its own App scope, not inherit the
            # ordinary review call context or its optional no-send proof.
            with pr_processor._pr_automation_client_scope(case.github):
                if other_path in {"ci", "ci-force"}:
                    return client.continue_if_paused(task_id, prompt=message, repair_target=target, logical_identities=("ci-repair:" + "a" * 64,), force=other_path == "ci-force", github=case.github)
                if other_path == "strong":
                    return bounded_sender(client, task_id, message, target, ("strong:peer",), final_authority_check=lambda: True, strong_source="peer", strong_revision="revision", github=case.github)
                return bounded_sender(client, task_id, message, target, ("conflict:peer",), github=case.github)

        def missing_identity(*args, **fence_kwargs):
            if get_ident() == ordinary_thread:
                path = CloudRunRepository(REPO).storage_path
                document = json.loads(path.read_text())
                document["9:1"]["publication_head_repository"] = ""
                path.write_text(json.dumps(document))
                # The ordinary call is already inside its native sender with
                # proof enabled. The same client's other thread must not inherit it.
                with ThreadPoolExecutor(max_workers=1) as executor:
                    observed.append(executor.submit(unrelated).result(timeout=20))
            return production_codex_fence(*args, **fence_kwargs)

        with monkeypatch.context() as boundary:
            boundary.setattr("auto_coder.codex_work_fence.production_codex_fence", missing_identity)
            return bounded_sender(client, task_id, message, target, identities, **kwargs)

    monkeypatch.setattr(CodexCloudClient, "send_existing_pr_followup", interleaved_sender)
    result = case.submit()
    assert not result.delivered, result
    assert observed == [False]
    assert "no matching retained product publication role" in " ".join(result)
    assert "stopped before transport" in " ".join(result)
    assert not pr_processor._load_pending_review_feedback(pr_processor._cloud_review_repair_state_path(REPO))
    assert not _load_pending_followups(_codex_followup_state_path(REPO))
    case.wham.send_follow_up.assert_not_called()
