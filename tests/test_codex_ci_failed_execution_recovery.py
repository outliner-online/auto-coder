"""Failed CI request execution gets one causal recovery through the real sender."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass, replace
from unittest.mock import patch

import pytest

from auto_coder.codex_cloud_client import _load_pending_followups
from auto_coder.codex_wham_client import CodexWhamClient, FollowUpDeliveryOutcome, FollowUpDeliveryResult, WhamTask
from auto_coder.codex_work_fence import CodexWorkFence
from auto_coder.execution_trace import Outcome, TraceCollector, get_trace_collector
from tests.test_ci_repair_feedback import NativeCIRepairHarness, native_ci_repair  # noqa: F401
from tests.test_codex_settled_review_feedback import _turn
from tests.test_dashboard_observability import _mounted_detail
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_scoped_review_followup import HEAD, PR, REPO, TASK

pytestmark = pytest.mark.pr_repair_contract


@dataclass
class FailedCIRequest:
    harness: NativeCIRepairHarness
    canonical: str
    original_key: str
    original_record: dict
    failed_turn: str
    current: WhamTask
    original_prompt: str

    @property
    def recovery(self) -> str:
        return self.canonical + ":failed-execution-recovery"


@pytest.fixture
def failed_ci_request(native_ci_repair, monkeypatch):
    harness = native_ci_repair
    assert harness.submit().delivered
    records = json.loads(harness.journal.read_text())
    key, record = next(iter(records.items()))
    prompt = harness.wham.send_follow_up.call_args.kwargs["prompt"]
    baseline = record["pre_send_turn_id"]
    initial_user, current_user, failed = (TASK + suffix for suffix in ("~usertrn_initial", "~usertrn_ci", "~assttrn_failed"))
    turns = [
        _turn(initial_user, "user", None, [baseline], 10, "Initial implementation"),
        _turn(baseline, "assistant", initial_user, [current_user], 20),
        _turn(current_user, "user", baseline, [failed], 30, prompt),
        replace(_turn(failed, "assistant", current_user, [], 40), status="failed"),
    ]
    current = WhamTask(id=TASK, status="failed", latest_turn_status="failed", current_user_turn=turns[-2], current_assistant_turn=turns[-1])
    harness.wham.get_task.return_value = current
    harness.wham.get_task_turns.return_value = turns
    # Exercise the real provider adapter: failed turns are not usable transport
    # anchors. Only its external task/turn reads and transport are controlled.
    wham = CodexWhamClient()
    for name in ("get_task", "get_task_turns", "send_follow_up", "reconcile_follow_up"):
        monkeypatch.setattr(wham, name, getattr(harness.wham, name))
    monkeypatch.setattr("auto_coder.codex_cloud_client.CodexWhamClient", lambda: wham)
    harness.wham = wham
    assert wham.resolve_latest_assistant_turn(TASK) == baseline
    return FailedCIRequest(harness, record["logical_identity"], key, record, failed, current, prompt)


def test_failed_accepted_ci_request_gets_one_recovery_after_restart(failed_ci_request):
    case = failed_ci_request
    assert case.harness.submit().delivered
    assert case.harness.wham.send_follow_up.call_count == 2
    assert case.harness.wham.send_follow_up.call_args.kwargs["turn_id"] == case.original_record["pre_send_turn_id"]
    records = json.loads(case.harness.journal.read_text())
    assert len(records) == 2
    assert records[case.original_key] == case.original_record
    recovery = next(record for record in records.values() if record["logical_identity"] == case.recovery)
    assert recovery["status"] == "delivered"
    assert recovery["pre_send_turn_id"] == case.original_record["pre_send_turn_id"]
    assert "failed_ci_execution" not in case.original_record
    assert recovery["failed_ci_execution"] == {
        "source_identity": case.canonical,
        "source_baseline": case.original_record["pre_send_turn_id"],
        "source_fingerprint": case.original_record["message_fingerprint"],
        "user_turn_id": case.current.current_user_turn.id,
        "failed_turn_id": case.failed_turn,
        "failed_status": "failed",
    }
    assert recovery["repair_head_sha"] == HEAD
    assert recovery["repair_owner_incarnation"] == case.harness.incarnation
    operations = case.harness.operations()
    retained = case.harness.journal.read_bytes()

    # Each submit reconstructs a real client, as a daemon restart does. A newer
    # failed response cannot turn the one recovery into a retry chain.
    newer = replace(case.current.current_assistant_turn, id=TASK + "~assttrn_failed_again")
    case.harness.wham.get_task.return_value = replace(case.current, current_assistant_turn=newer)
    for _ in range(2):
        result = case.harness.submit()
        assert result.delivered
        assert any("automatic attempt is consumed" in action for action in result.actions)
    assert case.harness.wham.send_follow_up.call_count == 2
    assert case.harness.journal.read_bytes() == retained
    assert case.harness.operations() == operations
    assert len({id(client) for client in case.harness.clients}) == 4


@pytest.mark.parametrize("status", ["completed", "in_progress", "cancelled"])
def test_nonfailed_current_execution_never_replays_accepted_ci(failed_ci_request, status):
    case = failed_ci_request
    assistant = replace(case.current.current_assistant_turn, status=status)
    case.harness.wham.get_task.return_value = replace(case.current, status=status, latest_turn_status=status, current_assistant_turn=assistant)
    case.harness.wham.get_task_turns.return_value[-1] = assistant
    before = case.harness.journal.read_bytes()

    assert case.harness.submit().delivered

    case.harness.wham.send_follow_up.assert_called_once()
    assert case.harness.journal.read_bytes() == before


@pytest.mark.parametrize("damage", ["wrong-message", "unrelated-current", "missing-baseline", "contradictory-parent", "active-sibling"])
def test_recovery_requires_exact_delivered_request_causality(failed_ci_request, damage):
    case = failed_ci_request
    turns = deepcopy(case.harness.wham.get_task_turns.return_value)
    if damage == "wrong-message":
        turns[-2].raw_data["turn"]["input_items"][0]["content"][0]["text"] = "Different CI request"
    elif damage == "unrelated-current":
        user, assistant = TASK + "~usertrn_other", TASK + "~assttrn_other"
        turns[-1].raw_data["children"] = [user]
        turns.extend([_turn(user, "user", case.failed_turn, [assistant], 50, "Unrelated request"), replace(_turn(assistant, "assistant", user, [], 60), status="failed")])
        case.harness.wham.get_task.return_value = replace(case.current, current_user_turn=turns[-2], current_assistant_turn=turns[-1])
    elif damage == "missing-baseline":
        turns = turns[2:]
    elif damage == "contradictory-parent":
        turns[-1].raw_data["parent"] = turns[0].id
    else:
        sibling = TASK + "~assttrn_active"
        turns[-2].raw_data["children"].append(sibling)
        turns.append(replace(_turn(sibling, "assistant", turns[-2].id, [], 41), status="in_progress"))
    case.harness.wham.get_task_turns.return_value = turns
    before = case.harness.journal.read_bytes()

    assert case.harness.submit().delivered

    case.harness.wham.send_follow_up.assert_called_once()
    assert case.harness.journal.read_bytes() == before


@pytest.mark.parametrize(
    "field,value",
    [("repair_owner_incarnation", "old-owner"), ("repair_head_sha", "b" * 40), ("repair_pr_number", PR + 1), ("repair_head_branch", "other-branch"), ("repair_base_branch", "other-base"), ("repair_issue_number", 10)],
)
def test_recovery_requires_current_exact_source_binding(failed_ci_request, field, value):
    case = failed_ci_request
    records = json.loads(case.harness.journal.read_text())
    records[case.original_key][field] = value
    case.harness.journal.write_text(json.dumps(records))
    before = case.harness.journal.read_bytes()

    assert case.harness.submit().delivered

    case.harness.wham.send_follow_up.assert_called_once()
    assert case.harness.journal.read_bytes() == before


@pytest.mark.parametrize("race", ["new-current-task", "source-receipt-changed", "sender-baseline-changed"])
def test_recovery_revalidates_before_native_reservation(failed_ci_request, monkeypatch, race):
    case = failed_ci_request
    execute = CodexWorkFence.execute
    before = case.harness.journal.read_bytes()
    operations = case.harness.operations()
    if race == "sender-baseline-changed":
        original_turns = case.harness.wham.get_task_turns.return_value
        resolver_reads = 0

        def changing_turns(_task, *, require_complete=False):
            nonlocal resolver_reads
            if not require_complete:
                resolver_reads += 1
                if resolver_reads > 1:
                    return original_turns + [_turn(TASK + "~assttrn_other", "assistant", None, [], 50)]
            return original_turns

        case.harness.wham.get_task_turns.side_effect = changing_turns
    else:

        def changing_execute(fence, *args, **kwargs):
            if race == "new-current-task":
                case.harness.wham.get_task.return_value = replace(case.current, latest_turn_status="in_progress")
            else:
                records = json.loads(case.harness.journal.read_text())
                records[case.original_key]["message_fingerprint"] = "0" * 64
                case.harness.journal.write_text(json.dumps(records))
            return execute(fence, *args, **kwargs)

        monkeypatch.setattr(CodexWorkFence, "execute", changing_execute)
    result = case.harness.submit()

    assert not result.delivered and result.retryable
    case.harness.wham.send_follow_up.assert_called_once()
    assert len(_load_pending_followups(case.harness.journal)) == 1
    if race != "source-receipt-changed":
        assert case.harness.journal.read_bytes() == before
        assert case.harness.operations() == operations


def test_ambiguous_recovery_is_retained_without_replay(failed_ci_request):
    case = failed_ci_request
    case.harness.wham.send_follow_up.return_value = FollowUpDeliveryResult(FollowUpDeliveryOutcome.INDETERMINATE, 502)
    assert not case.harness.submit().delivered
    records = json.loads(case.harness.journal.read_text())
    assert len(records) == 2 and records[case.original_key] == case.original_record
    retained = case.harness.journal.read_bytes()
    result = case.harness.submit()

    assert not result.delivered and result.retryable
    assert any("delivery is uncertain" in action for action in result.actions)
    assert case.harness.wham.send_follow_up.call_count == 2
    assert case.harness.journal.read_bytes() == retained


def test_recovery_retains_stop_authorization_before_reservation(failed_ci_request, monkeypatch):
    case = failed_ci_request
    from auto_coder import pr_processor

    assess = pr_processor._pr_automation_decision
    execute = CodexWorkFence.execute
    stop = False

    def stopping_execute(fence, *args, **kwargs):
        nonlocal stop
        stop = True
        return execute(fence, *args, **kwargs)

    def decision(*args, **kwargs):
        value = assess(*args, **kwargs)
        return replace(value, disposition="stopped", reason="Controlled stop before recovery") if stop else value

    monkeypatch.setattr(CodexWorkFence, "execute", stopping_execute)
    monkeypatch.setattr(pr_processor, "_pr_automation_decision", decision)
    before = case.harness.journal.read_bytes()
    operations = case.harness.operations()
    assert not case.harness.submit().delivered
    case.harness.wham.send_follow_up.assert_called_once()
    assert case.harness.journal.read_bytes() == before
    assert case.harness.operations() == operations


def test_failed_ci_recovery_trace_distinguishes_new_send_and_replay(failed_ci_request, monkeypatch):
    case = failed_ci_request
    monkeypatch.setattr(TraceCollector, "_instance", None)
    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", PR, origin="durable-invalidation-worker"):
        assert case.harness.submit().delivered
    snapshot = collector.get_snapshot(repository=REPO, item_type="pr", item_number=PR)
    events = [event for event in snapshot.events if (event.facts or {}).get("effect") == "failed-execution-recovery"]
    assert len(events) == 1
    event = events[0]
    assert event.outcome == Outcome.ACCEPTED_HANDOFF.value
    assert event.facts["ci_request_identity"] == case.canonical
    assert event.facts["native_request_identity"] == case.recovery
    assert event.facts["recovery_of"] == case.canonical
    assert event.facts["failed_turn_id"] == case.failed_turn
    assert event.facts["new_request_sent"] is True
    assert event.facts["attempt_started"] is None
    assert event.facts["ci_success"] is False
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "pr", PR)
    assert "CI failed-execution recovery" in diagram

    with collector.start_execution(REPO, "pr", PR, origin="durable-invalidation-worker"):
        assert case.harness.submit().delivered
    snapshot = collector.get_snapshot(repository=REPO, item_type="pr", item_number=PR)
    events = [event for event in snapshot.events if (event.facts or {}).get("effect") == "failed-execution-recovery"]
    assert len(events) == 2
    assert [event.facts["new_request_sent"] for event in events] == [True, False]
    case.harness.github.merge_pull_request.assert_not_called()


@pytest.mark.parametrize("race", ["head", "base", "closed", "merged"])
def test_recovery_rechecks_exact_open_pr_at_final_effect(failed_ci_request, monkeypatch, race):
    case = failed_ci_request
    execute = CodexWorkFence.execute

    def changing_execute(fence, *args, **kwargs):
        data = case.harness.github.get_pull_request_metadata_strict.return_value
        if race == "head":
            data["head"]["sha"] = "b" * 40
        elif race == "base":
            data["base"]["ref"] = "new-base"
        elif race == "closed":
            data["state"] = "closed"
        else:
            data["merged_at"] = "2026-12-01T00:00:00Z"
        return execute(fence, *args, **kwargs)

    monkeypatch.setattr(CodexWorkFence, "execute", changing_execute)
    before = case.harness.journal.read_bytes()
    operations = case.harness.operations()
    result = case.harness.submit()
    assert not result.delivered and result.retryable
    case.harness.wham.send_follow_up.assert_called_once()
    assert case.harness.journal.read_bytes() == before
    assert case.harness.operations() == operations


def _prepare_terminal_handoff(case):
    from auto_coder.cloud_run import CloudRunRepository
    from auto_coder.codex_pr_recovery import CodexPRRecoveryStore, RecoveryOutcome
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository

    slots = ImplementationSlotRepository(REPO, 1)
    owner = ImplementationOwner("issue", 9)
    assert slots.record_provider_session(owner, TASK)
    runs = CloudRunRepository(REPO)
    run = runs.list_for_issue(owner.number)[0]
    recovery = CodexPRRecoveryStore()
    assert recovery.save_observation(run, RecoveryOutcome.PR_OBSERVED, pr_number=PR)
    assert recovery.mark_handoff(run)
    data = case.harness.github.get_pull_request_metadata_strict.return_value
    data.update(state="closed", merged=True)
    data["head"]["sha"] = "c" * 40
    case.harness.github.get_connected_prs.return_value = [PR]
    case.harness.github.get_open_pull_requests_strict.return_value = []
    return slots, owner, runs


def _prepare_completed_pruned_recovery(case):
    assert case.harness.submit().delivered
    recovery_prompt = case.harness.wham.send_follow_up.call_args.kwargs["prompt"]
    assert recovery_prompt.startswith(case.original_prompt)
    assert case.recovery in recovery_prompt and case.failed_turn in recovery_prompt
    records = json.loads(case.harness.journal.read_text())
    assert len({record["message_fingerprint"] for record in records.values()}) == 2
    # The native backend replaces the failed branch when a follow-up continues
    # the usable completed ancestor. Original failed user/assistant turns vanish.
    turns = deepcopy(case.harness.wham.get_task_turns.return_value[:2])
    user, assistant = TASK + "~usertrn_recovery", TASK + "~assttrn_recovery"
    baseline = case.original_record["pre_send_turn_id"]
    turns[-1].raw_data["children"] = [user]
    turns.extend([_turn(user, "user", baseline, [assistant], 50, recovery_prompt), _turn(assistant, "assistant", user, [], 60)])
    case.harness.wham.get_task_turns.return_value = turns
    case.harness.wham.get_task.return_value = WhamTask(id=TASK, status="completed", latest_turn_status="completed", current_user_turn=turns[-2], current_assistant_turn=turns[-1])
    slots, owner, runs = _prepare_terminal_handoff(case)
    return slots, owner, runs, user, assistant


def test_recovery_keeps_both_execution_certificates_and_releases_capacity(failed_ci_request):
    from auto_coder.implementation_reclamation_scheduler import ReclamationObligationStore, run_due_reclamation_checks, schedule_reevaluation

    case = failed_ci_request
    slots, owner, runs, user, assistant = _prepare_completed_pruned_recovery(case)
    store = ReclamationObligationStore.for_slots(slots)
    assert schedule_reevaluation(owner, slots, store, due_at=100)

    released = run_due_reclamation_checks(slots, store, github_client=case.harness.github, cloud_run_store=runs, codex_wham_client=case.harness.wham, now=100)

    assert released == 1
    assert slots.owner_incarnation(owner) is None
    retired = slots._read_retired()[case.harness.incarnation]
    operations = [operation for operation in retired["codex_work_accounting"]["operations"].values() if operation["kind"] == "follow-up"]
    assert len(operations) == 2
    assert {operation["phase"] for operation in operations} == {"settled"}
    assert {operation["settlement_evidence_id"] for operation in operations} == {
        "codex-retirement:" + case.failed_turn + "|user:" + case.current.current_user_turn.id,
        "codex-retirement:" + assistant + "|user:" + user,
    }
    assert json.loads(case.harness.journal.read_text())[case.original_key] == case.original_record
    assert case.harness.wham.send_follow_up.call_count == 2


@pytest.mark.parametrize("damage", ["missing-proof", "fingerprint", "incarnation", "retained-original", "ambiguous-recovery", "active-recovery", "incomplete-history"])
def test_retained_failure_requires_exact_proof_and_fresh_unambiguous_recovery(failed_ci_request, damage):
    from auto_coder.implementation_reclamation_scheduler import ReclamationObligationStore, run_due_reclamation_checks, schedule_reevaluation

    case = failed_ci_request
    original_turns = deepcopy(case.harness.wham.get_task_turns.return_value)
    slots, owner, runs, _user, _assistant = _prepare_completed_pruned_recovery(case)
    records = json.loads(case.harness.journal.read_text())
    recovery = next(record for record in records.values() if record["logical_identity"] == case.recovery)
    turns = case.harness.wham.get_task_turns.return_value
    if damage == "missing-proof":
        recovery.pop("failed_ci_execution")
    elif damage == "fingerprint":
        recovery["failed_ci_execution"]["source_fingerprint"] = "0" * 64
    elif damage == "incarnation":
        recovery["repair_owner_incarnation"] = "different-incarnation"
    elif damage == "retained-original":
        turns[1].raw_data["children"].append(original_turns[-2].id)
        turns.extend(original_turns[-2:])
    elif damage == "ambiguous-recovery":
        extra = TASK + "~usertrn_duplicate"
        turns[1].raw_data["children"].append(extra)
        turns.append(_turn(extra, "user", turns[1].id, [], 70, "Different unowned request"))
    elif damage == "active-recovery":
        turns[-1] = replace(turns[-1], status="in_progress")
        case.harness.wham.get_task.return_value = replace(case.harness.wham.get_task.return_value, status="in_progress", latest_turn_status="in_progress", current_assistant_turn=turns[-1])
    else:
        case.harness.wham.get_task_turns.side_effect = ValueError("Controlled incomplete native history")
    case.harness.journal.write_text(json.dumps(records))
    store = ReclamationObligationStore.for_slots(slots)
    assert schedule_reevaluation(owner, slots, store, due_at=100)

    assert run_due_reclamation_checks(slots, store, github_client=case.harness.github, cloud_run_store=runs, codex_wham_client=case.harness.wham, now=100) == 0

    assert slots.owner_incarnation(owner) == case.harness.incarnation
    assert json.loads(case.harness.journal.read_text())[case.original_key] == case.original_record
    assert case.harness.wham.send_follow_up.call_count == 2


@pytest.mark.parametrize("damage", ["publication", "tracking", "provenance"])
def test_retained_failure_cannot_complete_unverified_original_handoff(failed_ci_request, damage):
    from auto_coder.codex_retirement_observer import _settlement
    from auto_coder.codex_work_reconstruction import reconstruct_active_codex_work

    case = failed_ci_request
    slots, owner, _runs, _user, _assistant = _prepare_completed_pruned_recovery(case)
    reconstruct_active_codex_work(REPO, slots)
    operation = next(item for item in case.harness.operations() if item.source_request_id == case.canonical)
    assert operation.publication_complete and operation.tracking_complete and operation.send_provenance is not None
    if damage == "publication":
        operation = replace(operation, publication_complete=False)
    elif damage == "tracking":
        operation = replace(operation, tracking_complete=False)
    else:
        operation = replace(operation, send_provenance=replace(operation.send_provenance, head_sha="d" * 40))

    assert _settlement(operation, case.harness.wham.get_task.return_value, case.harness.wham.get_task_turns.return_value, repository=REPO, owner=owner, incarnation=case.harness.incarnation) is None


def test_rejected_recovery_retains_its_single_wire_attempt(failed_ci_request):
    case = failed_ci_request
    case.harness.wham.send_follow_up.return_value = FollowUpDeliveryResult(FollowUpDeliveryOutcome.NOT_DELIVERED, 400)
    before = case.harness.journal.read_bytes()
    first = case.harness.submit()
    assert not first.delivered and first.retryable
    assert any("delivery was not newly confirmed" in action for action in first.actions)
    assert case.harness.journal.read_bytes() == before
    second = case.harness.submit()
    assert not second.delivered and second.retryable
    assert any("duplicate/overlap guard retained the prior attempt" in action for action in second.actions)
    assert case.harness.wham.send_follow_up.call_count == 2
    assert case.harness.journal.read_bytes() == before


def test_recovery_uses_current_slot_when_launch_record_predates_pr_discovery(failed_ci_request):
    from auto_coder.cloud_run import CloudRunRepository

    case = failed_ci_request
    runs = CloudRunRepository(REPO)
    run = runs.list_for_issue(9)[0]
    runs.save(replace(run, pull_request_numbers=[]))

    result = case.harness.submit()

    assert result.delivered
    assert any("Accepted bounded CI execution-recovery request" in action for action in result.actions)
    assert case.harness.wham.send_follow_up.call_count == 2
    records = json.loads(case.harness.journal.read_text())
    assert len(records) == 2
    assert records[case.original_key] == case.original_record
    recovered = next(record for record in records.values() if record["logical_identity"] == case.recovery)
    assert recovered["repair_pr_number"] == PR
    assert recovered["repair_owner_incarnation"] == case.harness.incarnation
    assert runs.list_for_issue(9)[0].pull_request_numbers == []


def _replace_current_native_execution(case, label, status):
    turns = deepcopy(case.harness.wham.get_task_turns.return_value[:2])
    user, assistant = TASK + "~usertrn_" + label, TASK + "~assttrn_" + label
    prompt = case.harness.wham.send_follow_up.call_args.kwargs["prompt"]
    turns[1].raw_data["children"] = [user]
    turns.extend([_turn(user, "user", turns[1].id, [assistant], 50, prompt), replace(_turn(assistant, "assistant", user, [], 60), status=status)])
    case.harness.wham.get_task_turns.return_value = turns
    case.harness.wham.get_task.return_value = WhamTask(id=TASK, status=status, latest_turn_status=status, current_user_turn=turns[-2], current_assistant_turn=turns[-1])
    return user, assistant


def _new_ci_after_failed_recovery(case):
    assert case.harness.submit().delivered
    user, assistant = _replace_current_native_execution(case, "failed_recovery", "failed")
    case.harness.api.failure_attempt = 2
    return user, assistant


@pytest.mark.parametrize("predecessor", ["canonical", "recovery"])
@pytest.mark.parametrize("advanced_head", [False, True])
def test_new_ci_request_preserves_direct_failed_predecessor_after_restart(failed_ci_request, predecessor, advanced_head):
    from auto_coder.implementation_reclamation_scheduler import ReclamationObligationStore, run_due_reclamation_checks, schedule_reevaluation
    from auto_coder.util.gh_cache import PullRequestRepairMetadata

    case = failed_ci_request
    expected_certificates = {"codex-retirement:" + case.failed_turn + "|user:" + case.current.current_user_turn.id}
    source = case.canonical
    failed_user, failed_assistant = case.current.current_user_turn.id, case.failed_turn
    if predecessor == "recovery":
        failed_user, failed_assistant = _new_ci_after_failed_recovery(case)
        source = case.recovery
        expected_certificates.add("codex-retirement:" + failed_assistant + "|user:" + failed_user)
    else:
        case.harness.api.failure_attempt = 2
    if advanced_head:
        case.harness.api.head_sha = "b" * 40
        case.harness.github.get_pull_request_metadata_strict.return_value["head"]["sha"] = case.harness.api.head_sha
        case.harness.github.get_pull_request_repair_metadata_strict.return_value = PullRequestRepairMetadata("work-branch", case.harness.api.head_sha, "main")
    previous = json.loads(case.harness.journal.read_text())
    source_record = next(record for record in previous.values() if record["logical_identity"] == source)

    assert case.harness.submit().delivered

    records = json.loads(case.harness.journal.read_text())
    assert all(records[key] == value for key, value in previous.items())
    new_record = next(record for key, record in records.items() if key not in previous)
    assert new_record["logical_identity"] not in {case.canonical, case.recovery}
    assert not new_record["logical_identity"].endswith(":failed-execution-recovery")
    assert new_record["repair_head_sha"] == case.harness.api.head_sha
    assert new_record["failed_ci_execution"] == {
        "source_identity": source,
        "source_baseline": source_record["pre_send_turn_id"],
        "source_fingerprint": source_record["message_fingerprint"],
        "user_turn_id": failed_user,
        "failed_turn_id": failed_assistant,
        "failed_status": "failed",
    }
    assert case.harness.wham.send_follow_up.call_args.kwargs["turn_id"] == source_record["pre_send_turn_id"]
    latest_user, latest_assistant = _replace_current_native_execution(case, "new_ci", "completed")
    expected_certificates.add("codex-retirement:" + latest_assistant + "|user:" + latest_user)
    retained = case.harness.journal.read_bytes()
    sent_count = len(previous) + 1
    assert case.harness.submit().delivered
    assert case.harness.wham.send_follow_up.call_count == sent_count
    assert case.harness.journal.read_bytes() == retained
    assert len({id(client) for client in case.harness.clients}) == sent_count + 1
    slots, owner, runs = _prepare_terminal_handoff(case)
    store = ReclamationObligationStore.for_slots(slots)
    assert schedule_reevaluation(owner, slots, store, due_at=100)

    assert run_due_reclamation_checks(slots, store, github_client=case.harness.github, cloud_run_store=runs, codex_wham_client=case.harness.wham, now=100) == 1

    operations = [item for item in slots._read_retired()[case.harness.incarnation]["codex_work_accounting"]["operations"].values() if item["kind"] == "follow-up"]
    assert len(operations) == sent_count
    assert {item["phase"] for item in operations} == {"settled"}
    assert {item["settlement_evidence_id"] for item in operations} == expected_certificates
    assert all(json.loads(case.harness.journal.read_text())[key] == value for key, value in previous.items())


@pytest.mark.parametrize("damage", ["native-unavailable", "nonfailed-contradictory", "incomplete-history", "ambiguous-receipts", "owner", "provenance", "changed-current"])
def test_new_ci_cannot_prune_unproven_failed_predecessor(failed_ci_request, monkeypatch, damage):
    from auto_coder.codex_work_accounting import CodexWorkAccounting

    case = failed_ci_request
    _new_ci_after_failed_recovery(case)
    records = json.loads(case.harness.journal.read_text())
    source_record = next(record for record in records.values() if record["logical_identity"] == case.recovery)
    if damage == "native-unavailable":
        case.harness.wham.get_task.return_value = None
    elif damage == "nonfailed-contradictory":
        current = case.harness.wham.get_task.return_value
        case.harness.wham.get_task.return_value = replace(current, current_assistant_turn=replace(current.current_assistant_turn, status="completed"))
    elif damage == "incomplete-history":
        case.harness.wham.get_task_turns.side_effect = ValueError("Controlled incomplete native history")
    elif damage == "ambiguous-receipts":
        identity = "ci-repair:" + "e" * 64
        records[hashlib.sha256(f"{TASK}\0{identity}".encode()).hexdigest()] = {**source_record, "logical_identity": identity}
        case.harness.journal.write_text(json.dumps(records))
    elif damage == "owner":
        source_record["repair_owner_incarnation"] = "old-owner"
        case.harness.journal.write_text(json.dumps(records))
    elif damage == "provenance":
        snapshot = CodexWorkAccounting.snapshot

        def mismatched_snapshot(accounting, *args, **kwargs):
            value = snapshot(accounting, *args, **kwargs)
            return replace(value, operations=tuple(replace(operation, send_provenance=replace(operation.send_provenance, head_sha="d" * 40)) if operation.source_request_id == case.recovery else operation for operation in value.operations))

        monkeypatch.setattr(CodexWorkAccounting, "snapshot", mismatched_snapshot)
    else:
        execute = CodexWorkFence.execute

        def changing_execute(fence, *args, **kwargs):
            current = case.harness.wham.get_task.return_value
            case.harness.wham.get_task.return_value = replace(current, current_assistant_turn=replace(current.current_assistant_turn, id=TASK + "~assttrn_changed"))
            return execute(fence, *args, **kwargs)

        monkeypatch.setattr(CodexWorkFence, "execute", changing_execute)
    before = case.harness.journal.read_bytes()
    operations = case.harness.operations()

    result = case.harness.submit()

    assert not result.delivered and result.retryable
    assert case.harness.wham.send_follow_up.call_count == 2
    assert case.harness.journal.read_bytes() == before
    assert case.harness.operations() == operations


def test_new_ci_preservation_refuses_reused_historical_native_text(failed_ci_request):
    from auto_coder.codex_cloud_client import CodexCloudClient
    from auto_coder.pr_repair import ExistingPrRepairTarget

    case = failed_ci_request
    _new_ci_after_failed_recovery(case)
    client = CodexCloudClient(repo_name=REPO)
    before = case.harness.journal.read_bytes()
    operations = case.harness.operations()

    result = client.continue_ci_repair(TASK, prompt=case.original_prompt, logical_identities=("ci-repair:" + "e" * 64,), repair_target=ExistingPrRepairTarget(REPO, PR, "work-branch", "main", HEAD), new_effect_authorizer=lambda: True, recovery_effect_authorizer=lambda: True)

    assert not result.delivered
    assert case.harness.wham.send_follow_up.call_count == 2
    assert case.harness.journal.read_bytes() == before
    assert case.harness.operations() == operations


@pytest.mark.parametrize("latest", ["missing", "active", "ambiguous"])
def test_historical_witnesses_never_replace_latest_native_completion(failed_ci_request, latest):
    from auto_coder.implementation_reclamation_scheduler import ReclamationObligationStore, run_due_reclamation_checks, schedule_reevaluation

    case = failed_ci_request
    _new_ci_after_failed_recovery(case)
    assert case.harness.submit().delivered
    _replace_current_native_execution(case, "new_ci", "completed")
    turns = case.harness.wham.get_task_turns.return_value
    if latest == "missing":
        turns[-2].raw_data["children"] = []
        turns.pop()
    elif latest == "active":
        turns[-1] = replace(turns[-1], status="in_progress")
        case.harness.wham.get_task.return_value = replace(case.harness.wham.get_task.return_value, status="in_progress", latest_turn_status="in_progress", current_assistant_turn=turns[-1])
    else:
        user = TASK + "~usertrn_ambiguous"
        turns[1].raw_data["children"].append(user)
        turns.append(_turn(user, "user", turns[1].id, [], 70, "Another native request"))
    slots, owner, runs = _prepare_terminal_handoff(case)
    store = ReclamationObligationStore.for_slots(slots)
    assert schedule_reevaluation(owner, slots, store, due_at=100)

    assert run_due_reclamation_checks(slots, store, github_client=case.harness.github, cloud_run_store=runs, codex_wham_client=case.harness.wham, now=100) == 0

    assert slots.owner_incarnation(owner) == case.harness.incarnation
    assert case.harness.wham.send_follow_up.call_count == 3


def test_conflicting_direct_failure_witnesses_never_choose_first_carrier(failed_ci_request):
    from auto_coder.codex_retirement_observer import _settlement
    from auto_coder.codex_work_reconstruction import reconstruct_active_codex_work

    case = failed_ci_request
    _new_ci_after_failed_recovery(case)
    assert case.harness.submit().delivered
    _replace_current_native_execution(case, "new_ci", "completed")
    slots, owner, _runs = _prepare_terminal_handoff(case)
    records = json.loads(case.harness.journal.read_text())
    recovery = next(record for record in records.values() if record["logical_identity"] == case.recovery)
    identity = "ci-repair:" + "e" * 64
    extra = deepcopy(recovery)
    extra["logical_identity"] = identity
    extra["failed_ci_execution"]["failed_turn_id"] = TASK + "~assttrn_conflicting"
    records[hashlib.sha256(f"{TASK}\0{identity}".encode()).hexdigest()] = extra
    case.harness.journal.write_text(json.dumps(records))
    reconstruct_active_codex_work(REPO, slots)
    operation = next(item for item in case.harness.operations() if item.source_request_id == case.canonical)

    assert _settlement(operation, case.harness.wham.get_task.return_value, case.harness.wham.get_task_turns.return_value, repository=REPO, owner=owner, incarnation=case.harness.incarnation) is None


@pytest.mark.parametrize("initial_status", ["completed", "in_progress"])
def test_new_ci_rechecks_initially_nonfailed_predecessor_before_reservation(failed_ci_request, monkeypatch, initial_status):
    case = failed_ci_request
    _new_ci_after_failed_recovery(case)
    failed_current = case.harness.wham.get_task.return_value
    failed_turns = deepcopy(case.harness.wham.get_task_turns.return_value)
    turns = case.harness.wham.get_task_turns.return_value
    turns[-1] = replace(turns[-1], status=initial_status)
    case.harness.wham.get_task.return_value = replace(failed_current, status=initial_status, latest_turn_status=initial_status, current_assistant_turn=turns[-1])
    execute = CodexWorkFence.execute

    def failing_execute(fence, *args, **kwargs):
        case.harness.wham.get_task.return_value = failed_current
        case.harness.wham.get_task_turns.return_value = failed_turns
        return execute(fence, *args, **kwargs)

    monkeypatch.setattr(CodexWorkFence, "execute", failing_execute)
    before = case.harness.journal.read_bytes()
    operations = case.harness.operations()

    result = case.harness.submit()

    assert not result.delivered and result.retryable
    assert case.harness.wham.send_follow_up.call_count == 2
    assert case.harness.journal.read_bytes() == before
    assert case.harness.operations() == operations


def test_same_ci_identity_on_another_task_does_not_make_witness_ambiguous(failed_ci_request):
    from auto_coder.implementation_reclamation_scheduler import ReclamationObligationStore, run_due_reclamation_checks, schedule_reevaluation

    case = failed_ci_request
    slots, owner, runs, _user, _assistant = _prepare_completed_pruned_recovery(case)
    records = json.loads(case.harness.journal.read_text())
    foreign = deepcopy(next(record for record in records.values() if record["logical_identity"] == case.recovery))
    foreign_task = "task_e_other"
    foreign["task_id"] = foreign_task
    foreign["pre_send_turn_id"] = foreign["pre_send_turn_id"].replace(TASK, foreign_task)
    foreign["repair_owner_incarnation"] = "other-owner"
    for field in ("source_baseline", "user_turn_id", "failed_turn_id"):
        foreign["failed_ci_execution"][field] = foreign["failed_ci_execution"][field].replace(TASK, foreign_task)
    foreign_key = hashlib.sha256(f"{foreign_task}\0{case.recovery}".encode()).hexdigest()
    records[foreign_key] = foreign
    case.harness.journal.write_text(json.dumps(records))
    store = ReclamationObligationStore.for_slots(slots)
    assert schedule_reevaluation(owner, slots, store, due_at=100)

    assert run_due_reclamation_checks(slots, store, github_client=case.harness.github, cloud_run_store=runs, codex_wham_client=case.harness.wham, now=100) == 1

    assert slots.owner_incarnation(owner) is None
    after = json.loads(case.harness.journal.read_text())
    assert after[foreign_key] == foreign
    assert after[case.original_key] == case.original_record


def _accepted_failed_review_predecessor(case, identities):
    from auto_coder.codex_cloud_client import CodexCloudClient
    from auto_coder.pr_repair import ExistingPrRepairTarget, build_existing_pr_repair_prompt

    harness = case.harness
    turns = harness.wham.get_task_turns.return_value
    turns[-1] = replace(turns[-1], status="completed")
    harness.wham.get_task.return_value = replace(case.current, status="completed", latest_turn_status="completed", current_assistant_turn=turns[-1])
    baseline = turns[-1].id
    client = CodexCloudClient(repo_name=REPO)
    target = ExistingPrRepairTarget(REPO, PR, "work-branch", "main", HEAD)
    assert client.continue_if_paused(
        TASK,
        prompt=build_existing_pr_repair_prompt(target, "Controlled bundled review follow-up"),
        logical_identities=identities,
        repair_target=target,
        new_effect_authorizer=lambda: True,
    )
    prompt = harness.wham.send_follow_up.call_args.kwargs["prompt"]
    user, assistant = TASK + "~usertrn_review", TASK + "~assttrn_review"
    turns[-1].raw_data["children"] = [user]
    turns.extend([_turn(user, "user", baseline, [assistant], 50, prompt), replace(_turn(assistant, "assistant", user, [], 60), status="failed")])
    harness.wham.get_task.return_value = WhamTask(id=TASK, status="failed", latest_turn_status="failed", current_user_turn=turns[-2], current_assistant_turn=turns[-1])
    harness.api.failure_attempt = 2
    return case


@pytest.fixture
def bundled_review_predecessor(failed_ci_request):
    return _accepted_failed_review_predecessor(failed_ci_request, ("review-member-a", "review-member-b"))


@pytest.fixture
def single_review_predecessor(failed_ci_request):
    return _accepted_failed_review_predecessor(failed_ci_request, ("review-member-a",))


def test_new_ci_after_verified_bundled_review_sends_once(bundled_review_predecessor, monkeypatch):
    from auto_coder.codex_cloud_client import CodexCloudClient, CodexNonCIPredecessor
    from auto_coder.pr_repair import ExistingPrRepairTarget

    case = bundled_review_predecessor
    harness = case.harness
    before = json.loads(harness.journal.read_text())
    reviews = [record for record in before.values() if record["logical_identity"].startswith("review-member-")]
    assert len(reviews) == 2
    operation = next(item for item in harness.operations() if item.source_request_id == "review-member-a,review-member-b")
    assert operation.accepted and operation.send_provenance.outcome == "accepted"
    assert operation.send_provenance.logical_identities == ("review-member-a", "review-member-b")
    assert harness.wham.send_follow_up.call_count == 2
    assert isinstance(CodexCloudClient(repo_name=REPO)._observe_failed_ci_predecessor(TASK, ExistingPrRepairTarget(REPO, PR, "work-branch", "main", HEAD)), CodexNonCIPredecessor)

    monkeypatch.setattr(TraceCollector, "_instance", None)
    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", PR, origin="durable-invalidation-worker"):
        result = harness.submit()

    assert result.delivered
    assert harness.wham.send_follow_up.call_count == 3
    assert harness.wham.send_follow_up.call_args.kwargs["turn_id"] == reviews[0]["pre_send_turn_id"]
    records = json.loads(harness.journal.read_text())
    assert len(records) == 4
    assert all(records[key] == value for key, value in before.items())
    new_record = next(record for key, record in records.items() if key not in before)
    assert new_record["logical_identity"].startswith("ci-repair:")
    assert new_record["logical_identity"] != case.canonical
    assert "failed_ci_execution" not in new_record
    retained = harness.journal.read_bytes()
    operations = harness.operations()
    # Acceptance consumes this distinct request even while native history still
    # shows the previous failed review. No replay or automatic recovery is due.
    with collector.start_execution(REPO, "pr", PR, origin="durable-invalidation-worker"):
        assert harness.submit().delivered
    assert harness.wham.send_follow_up.call_count == 3
    assert harness.journal.read_bytes() == retained
    assert harness.operations() == operations
    snapshot = collector.get_snapshot(repository=REPO, item_type="pr", item_number=PR)
    events = [event for event in snapshot.events if event.stage_id == "pr.ci-repair-request"]
    assert len(events) == 2
    assert [event.facts["new_request_sent"] for event in events] == [True, False]
    for event in events:
        assert event.outcome == Outcome.ACCEPTED_HANDOFF.value
        assert event.facts["ci_request_identity"] == new_record["logical_identity"]
        assert event.facts["native_request_identity"] == new_record["logical_identity"]
        assert event.facts["recovery_of"] == ""
        assert event.facts["failed_turn_id"] == ""
        assert event.facts["delivery_confirmed"] is True
        assert event.facts["attempt_started"] is None
        assert event.facts["ci_success"] is False
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "pr", PR)
    assert "CI repair delivery" in diagram
    rendered = "\n".join(str(call.kwargs.get("rows", [])) for call in ui.table.call_args_list)
    assert new_record["logical_identity"] in rendered


@pytest.mark.parametrize(
    "damage",
    [
        "missing-provenance",
        "incomplete-members",
        "extra-member",
        "conflicting-scope",
        "conflicting-baseline",
        "unknown-outcome",
        "not-delivered",
        "second-send",
        "unverified-member-send",
        "mixed-ci",
        "receipt-scope",
        "missing-receipt",
        "owner",
        "incomplete-history",
        "ambiguous-native",
        "final-current",
        "final-provenance",
        "final-head",
    ],
)
def test_bundled_review_predecessor_fails_closed(bundled_review_predecessor, monkeypatch, damage):
    from auto_coder.codex_work_accounting import CodexWorkAccounting
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository

    case = bundled_review_predecessor
    harness = case.harness
    durable_snapshot = CodexWorkAccounting.snapshot
    operations = harness.operations()
    if damage in {"mixed-ci", "receipt-scope", "missing-receipt", "owner"}:
        records = json.loads(harness.journal.read_text())
        key = next(key for key, record in records.items() if record["logical_identity"] == "review-member-b")
        if damage == "mixed-ci":
            record = records.pop(key)
            record["logical_identity"] = "ci-repair:" + "e" * 64
            records[hashlib.sha256(f'{TASK}\0{record["logical_identity"]}'.encode()).hexdigest()] = record
        elif damage == "receipt-scope":
            records[key]["repair_head_sha"] = "d" * 40
        elif damage == "missing-receipt":
            records.pop(key)
        else:
            for record in records.values():
                if record["logical_identity"].startswith("review-member-"):
                    record["repair_owner_incarnation"] = "stale-owner"
        harness.journal.write_text(json.dumps(records))
    elif damage == "incomplete-history":
        harness.wham.get_task_turns.side_effect = ValueError("Controlled incomplete history")
    elif damage == "ambiguous-native":
        turns = harness.wham.get_task_turns.return_value
        duplicate = TASK + "~usertrn_duplicate"
        turns[-3].raw_data["children"].append(duplicate)
        turns.append(_turn(duplicate, "user", turns[-3].id, [], 70, "Another request"))
    else:
        snapshot = CodexWorkAccounting.snapshot
        final = False

        def changed_snapshot(accounting, *args, **kwargs):
            value = snapshot(accounting, *args, **kwargs)
            operations = list(value.operations)
            index = next(i for i, operation in enumerate(operations) if operation.source_request_id == "review-member-a,review-member-b")
            operation = operations[index]
            provenance = operation.send_provenance
            if damage == "missing-provenance" or (damage == "final-provenance" and final):
                operation = replace(operation, send_provenance=None)
            elif damage == "incomplete-members":
                operation = replace(operation, send_provenance=replace(provenance, logical_identities=("review-member-a",)))
            elif damage == "extra-member":
                operation = replace(operation, send_provenance=replace(provenance, logical_identities=("review-member-a", "review-member-b", "review-member-c")))
            elif damage == "conflicting-scope":
                operation = replace(operation, send_provenance=replace(provenance, head_sha="d" * 40))
            elif damage == "conflicting-baseline":
                operation = replace(operation, causal_baseline=TASK + "~assttrn_other")
            elif damage == "unknown-outcome":
                operation = replace(operation, send_provenance=replace(provenance, outcome="unknown"))
            elif damage == "not-delivered":
                operation = replace(operation, definite_non_delivery=True, send_provenance=replace(provenance, outcome="not_delivered"))
            elif damage == "second-send":
                operations.append(replace(operation, logical_operation_id="another-send", source_request_id="another-request"))
            elif damage == "unverified-member-send":
                operations.append(replace(operation, logical_operation_id="unverified-send", source_request_id="review-member-a", request_fingerprint=None, send_provenance=None))
            operations[index] = operation
            return replace(value, operations=tuple(operations))

        monkeypatch.setattr(CodexWorkAccounting, "snapshot", changed_snapshot)
        if damage.startswith("final-"):
            execute = CodexWorkFence.execute

            def changing_execute(fence, *args, **kwargs):
                nonlocal final
                final = True
                if damage == "final-current":
                    current = harness.wham.get_task.return_value
                    harness.wham.get_task.return_value = replace(current, current_assistant_turn=replace(current.current_assistant_turn, id=TASK + "~assttrn_changed"))
                elif damage == "final-head":
                    harness.github.get_pull_request_metadata_strict.return_value["head"]["sha"] = "d" * 40
                return execute(fence, *args, **kwargs)

            monkeypatch.setattr(CodexWorkFence, "execute", changing_execute)
    before = harness.journal.read_bytes()
    monkeypatch.setattr(TraceCollector, "_instance", None)
    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", PR, origin="durable-invalidation-worker"):
        result = harness.submit()

    assert not result.delivered and result.retryable
    assert harness.wham.send_follow_up.call_count == 2
    assert harness.journal.read_bytes() == before
    assert durable_snapshot(CodexWorkAccounting(ImplementationSlotRepository(REPO, 1)), ImplementationOwner("issue", 9), harness.incarnation).operations == operations
    snapshot = collector.get_snapshot(repository=REPO, item_type="pr", item_number=PR)
    assert not any(event.stage_id == "pr.ci-repair-request" for event in snapshot.events)


def test_bundled_review_does_not_count_proven_nondelivery_as_another_acceptance(bundled_review_predecessor, monkeypatch):
    from auto_coder.codex_work_accounting import CodexWorkAccounting, CodexWorkPhase

    harness = bundled_review_predecessor.harness
    snapshot = CodexWorkAccounting.snapshot

    def with_rejected_operation(accounting, *args, **kwargs):
        value = snapshot(accounting, *args, **kwargs)
        operation = next(item for item in value.operations if item.source_request_id == "review-member-a,review-member-b")
        rejected = replace(
            operation,
            logical_operation_id="definitively-rejected-send",
            source_request_id="rejected-request",
            phase=CodexWorkPhase.SETTLED,
            accepted=False,
            definite_non_delivery=True,
            settlement_evidence_id="controlled-definitive-rejection",
            send_provenance=replace(operation.send_provenance, outcome="not_delivered"),
        )
        assert rejected.settled
        return replace(value, operations=(*value.operations, rejected))

    monkeypatch.setattr(CodexWorkAccounting, "snapshot", with_rejected_operation)

    assert harness.submit().delivered
    assert harness.wham.send_follow_up.call_count == 3


@pytest.mark.parametrize("historical", ["review", "ci"])
def test_bundled_review_never_authorizes_historical_payload_replay(bundled_review_predecessor, historical):
    from auto_coder.codex_cloud_client import CodexCloudClient
    from auto_coder.pr_repair import ExistingPrRepairTarget

    case = bundled_review_predecessor
    harness = case.harness
    prompt = case.original_prompt if historical == "ci" else harness.wham.send_follow_up.call_args.kwargs["prompt"]
    before = harness.journal.read_bytes()
    operations = harness.operations()
    result = CodexCloudClient(repo_name=REPO).continue_ci_repair(TASK, prompt=prompt, logical_identities=("ci-repair:" + "e" * 64,), repair_target=ExistingPrRepairTarget(REPO, PR, "work-branch", "main", HEAD), new_effect_authorizer=lambda: True, recovery_effect_authorizer=lambda: True)

    assert not result.delivered
    assert harness.wham.send_follow_up.call_count == 2
    assert harness.journal.read_bytes() == before
    assert harness.operations() == operations


@pytest.fixture(params=["single_review_predecessor", "bundled_review_predecessor"])
def advanced_head_review_predecessor(request):
    from auto_coder.util.gh_cache import PullRequestRepairMetadata

    case = request.getfixturevalue(request.param)
    harness = case.harness
    harness.api.head_sha = "b" * 40
    harness.github.get_pull_request_metadata_strict.return_value["head"]["sha"] = harness.api.head_sha
    harness.github.get_pull_request_repair_metadata_strict.return_value = PullRequestRepairMetadata("work-branch", harness.api.head_sha, "main")
    return case


def test_new_ci_after_review_head_advance_preserves_historical_scope(advanced_head_review_predecessor, monkeypatch):
    case = advanced_head_review_predecessor
    harness = case.harness
    before = json.loads(harness.journal.read_text())
    review_operation = next(operation for operation in harness.operations() if operation.source_request_id.startswith("review-member-"))
    provenance = review_operation.send_provenance
    reviews = [record for record in before.values() if record["logical_identity"].startswith("review-member-")]
    assert len(reviews) == len(provenance.logical_identities)
    assert provenance.head_sha == HEAD
    assert {record["repair_head_sha"] for record in reviews} == {HEAD}
    assert harness.wham.send_follow_up.call_count == 2
    monkeypatch.setattr(TraceCollector, "_instance", None)
    collector = get_trace_collector()

    with collector.start_execution(REPO, "pr", PR, origin="durable-invalidation-worker"):
        result = harness.submit()

    assert result.delivered
    assert harness.wham.send_follow_up.call_count == 3
    sent = harness.wham.send_follow_up.call_args.kwargs
    assert sent["turn_id"] == reviews[0]["pre_send_turn_id"]
    assert harness.api.head_sha in sent["prompt"]
    assert "workflow:90:run:300:attempt:2" in sent["prompt"]
    assert sent["prompt"] != case.original_prompt
    assert hashlib.sha256(sent["prompt"].encode()).hexdigest() != provenance.fingerprint
    after = json.loads(harness.journal.read_text())
    assert len(after) == len(before) + 1
    assert all(after[key] == value for key, value in before.items())
    record = next(value for key, value in after.items() if key not in before)
    assert record["repair_head_sha"] == harness.api.head_sha
    assert record["logical_identity"] != case.canonical
    assert "failed_ci_execution" not in record
    retained_review = next(operation for operation in harness.operations() if operation.source_request_id == review_operation.source_request_id)
    assert retained_review.send_provenance == provenance
    assert retained_review.causal_baseline == review_operation.causal_baseline
    retained = harness.journal.read_bytes()
    operations = harness.operations()
    assert harness.submit().delivered
    assert harness.wham.send_follow_up.call_count == 3
    assert harness.journal.read_bytes() == retained
    assert harness.operations() == operations
    snapshot = collector.get_snapshot(repository=REPO, item_type="pr", item_number=PR)
    events = [event for event in snapshot.events if event.stage_id == "pr.ci-repair-request"]
    assert len(events) == 1
    assert events[0].facts["head_sha"] == harness.api.head_sha
    assert events[0].facts["ci_request_identity"] == record["logical_identity"]
    assert events[0].facts["new_request_sent"] is True
    assert events[0].facts["recovery_of"] == ""


@pytest.mark.parametrize("damage", ["head-branch", "base-branch", "pr", "repository", "invalid-historical-head", "final-head"])
def test_review_head_advance_retains_scope_and_final_authority_guards(advanced_head_review_predecessor, monkeypatch, damage):
    from auto_coder.codex_work_accounting import CodexWorkAccounting
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository

    harness = advanced_head_review_predecessor.harness
    durable_snapshot = CodexWorkAccounting.snapshot
    operations = harness.operations()
    if damage == "final-head":
        execute = CodexWorkFence.execute

        def changed_head(fence, *args, **kwargs):
            harness.github.get_pull_request_metadata_strict.return_value["head"]["sha"] = "c" * 40
            return execute(fence, *args, **kwargs)

        monkeypatch.setattr(CodexWorkFence, "execute", changed_head)
    else:
        field, value, provenance_field = {
            "head-branch": ("repair_head_branch", "foreign-branch", "head_branch"),
            "base-branch": ("repair_base_branch", "foreign-base", "base_branch"),
            "pr": ("repair_pr_number", PR + 1, "pr_number"),
            "repository": ("repair_repository", "foreign/repository", None),
            "invalid-historical-head": ("repair_head_sha", "not-a-sha", None),
        }[damage]
        records = json.loads(harness.journal.read_text())
        for record in records.values():
            if record["logical_identity"].startswith("review-member-"):
                record[field] = value
        harness.journal.write_text(json.dumps(records))
        if provenance_field is not None:
            snapshot = CodexWorkAccounting.snapshot

            def consistent_historical_scope(accounting, *args, **kwargs):
                result = snapshot(accounting, *args, **kwargs)
                return replace(result, operations=tuple(replace(operation, send_provenance=replace(operation.send_provenance, **{provenance_field: value})) if operation.source_request_id.startswith("review-member-") else operation for operation in result.operations))

            monkeypatch.setattr(CodexWorkAccounting, "snapshot", consistent_historical_scope)
    before = harness.journal.read_bytes()

    result = harness.submit()

    assert not result.delivered and result.retryable
    assert harness.wham.send_follow_up.call_count == 2
    assert harness.journal.read_bytes() == before
    assert durable_snapshot(CodexWorkAccounting(ImplementationSlotRepository(REPO, 1)), ImplementationOwner("issue", 9), harness.incarnation).operations == operations
