"""Tests for the runtime reclamation scheduling layer (Issue #2148).

These tests exercise the scheduling/wiring layer that sits on top of the
already-tested retirement predicate (#2146, `test_implementation_retirement.py`)
and evidence collector (#2147, `test_implementation_retirement_observer.py`):
obligation persistence across a simulated restart, 60-second-cadence
rescheduling, coalescing duplicate wakes, capacity refill firing a real
admission after a release within the same run, startup recovery finding an
owner whose PR closed while offline and is absent from open-PR enumeration,
and that an in-flight newer incarnation's obligation survives an older
completion.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.implementation_reclamation_scheduler import (
    RECLAMATION_RECHECK_SECONDS,
    ReclamationObligationStore,
    recover_obligations_at_startup,
    run_due_reclamation_checks,
    schedule_reevaluation,
)
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository

REPO = "kitamura-tetsuo/auto-coder"
ISSUE_100 = ImplementationOwner("issue", 100)
ISSUE_200 = ImplementationOwner("issue", 200)


def _setup_slots(tmp_path: Path, limit: int = 3) -> ImplementationSlotRepository:
    return ImplementationSlotRepository(REPO, limit, tmp_path / "slots.json")


def _make_github_client(
    pr_responses: Optional[Dict[int, Any]] = None,
    connected_prs: Optional[Dict[int, List[int]]] = None,
    open_prs: Optional[List[Dict[str, Any]]] = None,
) -> MagicMock:
    """Minimal github_client double, matching the shape production code expects."""
    client = MagicMock()

    def _get_pull_request_metadata_strict(repo: str, number: int) -> Dict[str, Any]:
        if pr_responses is None or number not in pr_responses:
            raise RuntimeError(f"GitHub did not return PR metadata for PR #{number}")
        return pr_responses[number]

    client.get_pull_request_metadata_strict.side_effect = _get_pull_request_metadata_strict
    client.get_pull_request.side_effect = lambda repo, number: (pr_responses or {}).get(number)

    def _get_connected_prs(repo: str, issue: int, strict: bool = False) -> List[int]:
        return (connected_prs or {}).get(issue, [])

    client.get_connected_prs.side_effect = _get_connected_prs

    def _get_open_pull_requests_strict(repo: str) -> List[Dict[str, Any]]:
        return open_prs or []

    client.get_open_pull_requests_strict.side_effect = _get_open_pull_requests_strict
    client.get_open_pull_requests.side_effect = _get_open_pull_requests_strict
    client.get_issue.side_effect = lambda repo, number: {"number": number, "state": "open"}
    return client


def _establish_owner_with_closed_pr(slots: ImplementationSlotRepository, owner: ImplementationOwner, pr_number: int, generation: str) -> str:
    """Build a real terminal-eligible reservation through production admission writers."""
    execution_id = slots.start_execution(owner, generation=generation)
    assert execution_id is not None
    assert slots.record_implementation_pr(owner, pr_number) is True
    slots.finish_execution(owner, execution_id)
    incarnation = slots.owner_incarnation(owner)
    assert incarnation is not None
    return incarnation


@contextmanager
def _hold_owner_lock(slots, another_process):
    if another_process:
        code = """
import sys
from pathlib import Path
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
slots = ImplementationSlotRepository(sys.argv[1], 3, Path(sys.argv[2]))
with slots.serialize(ImplementationOwner("issue", 100)):
    print("locked", flush=True)
    sys.stdin.readline()
"""
        child = subprocess.Popen([sys.executable, "-c", code, REPO, str(slots.storage_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            assert child.stdout.readline().strip() == "locked"
            yield
        finally:
            stdout, stderr = child.communicate("release\n", timeout=5)
            assert child.returncode == 0, (stdout, stderr)
    else:
        entered = threading.Event()
        release = threading.Event()

        def hold():
            with slots.serialize(ISSUE_100):
                entered.set()
                assert release.wait(timeout=10)

        thread = threading.Thread(target=hold)
        thread.start()
        try:
            assert entered.wait(timeout=5)
            yield
        finally:
            release.set()
            thread.join(timeout=5)
            assert not thread.is_alive()


@pytest.mark.parametrize("another_process", [False, True])
def test_busy_owner_is_deferred_without_blocking_other_reclamation(tmp_path, another_process):
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    incarnation = _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")
    _establish_owner_with_closed_pr(slots, ISSUE_200, 202, "gen-200")
    for owner in (ISSUE_100, ISSUE_200):
        assert schedule_reevaluation(owner, slots, store, due_at=0)
    github = _make_github_client(pr_responses={201: {"number": 201, "state": "closed", "merged": False}, 202: {"number": 202, "state": "closed", "merged": False}}, connected_prs={100: [201], 200: [202]})
    freed = MagicMock()
    with _hold_owner_lock(slots, another_process), patch("auto_coder.implementation_slots.logger") as slot_log, patch("auto_coder.implementation_reclamation_scheduler.logger") as scheduler_log:
        started = time.monotonic()
        assert run_due_reclamation_checks(slots, store, github_client=github, on_capacity_freed=freed, now=100) == 1
        assert time.monotonic() - started < 2
        assert slots.owner_incarnation(ISSUE_100) == incarnation
        assert slots.owner_incarnation(ISSUE_200) is None
        (pending,) = store.all()
        assert pending.owner == ISSUE_100
        assert pending.incarnation == incarnation
        assert pending.last_reason == "owner-lock-busy"
        assert pending.next_due_at == 100 + RECLAMATION_RECHECK_SECONDS
        assert run_due_reclamation_checks(slots, store, github_client=github, now=101) == 0
        assert run_due_reclamation_checks(slots, store, github_client=github, now=160) == 0
        assert store.all()[0].next_due_at == 220
        slot_log.warning.assert_not_called()
        scheduler_log.warning.assert_not_called()
        scheduler_log.error.assert_not_called()
        freed.assert_called_once_with()
    assert run_due_reclamation_checks(slots, store, github_client=github, now=220) == 1
    assert store.all() == ()
    assert slots.owner_incarnation(ISSUE_100) is None


def test_scheduled_reclamation_isolates_legacy_jules_unknown_from_local_owner(tmp_path):
    """REQ-001/REQ-002/REQ-005: Jules is not needed by the production path."""
    slots = _setup_slots(tmp_path, limit=2)
    store = ReclamationObligationStore.for_slots(slots)
    legacy_incarnation = _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "legacy-jules")
    local_incarnation = _establish_owner_with_closed_pr(slots, ISSUE_200, 202, "normal-local")
    assert slots.record_provider_session(ISSUE_100, "historical-jules-session")
    assert schedule_reevaluation(ISSUE_100, slots, store, due_at=0)
    assert schedule_reevaluation(ISSUE_200, slots, store, due_at=0)
    github = _make_github_client(
        pr_responses={
            201: {"number": 201, "state": "closed", "merged": False},
            202: {"number": 202, "state": "closed", "merged": False},
        },
        connected_prs={100: [201], 200: [202]},
    )

    assert run_due_reclamation_checks(slots, store, github_client=github, now=100) == 1

    assert slots.owner_incarnation(ISSUE_100) == legacy_incarnation
    assert slots.owner_incarnation(ISSUE_200) is None
    assert slots.available_normal_slots() == 1
    assert local_incarnation in slots._read_retired()
    assert legacy_incarnation not in slots._read_retired()
    (pending,) = store.all()
    assert pending.owner == ISSUE_100
    assert "unknown" in (pending.last_reason or "").lower()
    assert "historical-jules-session" in (pending.last_reason or "")


def test_scheduled_reclamation_refuses_changed_activity_revision(tmp_path):
    """The scheduled observation must reach the transaction with its revision intact."""
    from auto_coder.implementation_retirement import retire_implementation_slot

    slots = _setup_slots(tmp_path, limit=1)
    store = ReclamationObligationStore.for_slots(slots)
    incarnation = _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")
    assert schedule_reevaluation(ISSUE_100, slots, store, due_at=0)
    github = _make_github_client(pr_responses={201: {"number": 201, "state": "closed"}}, connected_prs={100: [201]})

    def change_before_transaction(repository, observation, routing):
        assert slots.record_implementation_pr(ISSUE_100, 202)
        return retire_implementation_slot(repository, observation, routing)

    with patch("auto_coder.implementation_reclamation_scheduler.retire_implementation_slot", side_effect=change_before_transaction):
        assert run_due_reclamation_checks(slots, store, github_client=github, now=100) == 0

    assert slots.owner_incarnation(ISSUE_100) == incarnation
    assert slots.available_normal_slots() == 0
    assert incarnation not in slots._read_retired()
    (pending,) = store.all()
    assert pending.owner == ISSUE_100
    assert "STALE_OBSERVATION" in (pending.last_reason or "")


def test_try_serialize_propagates_protected_operation_failure(tmp_path):
    from auto_coder.implementation_slots import ImplementationSlotLockTimeout

    slots = _setup_slots(tmp_path)
    with pytest.raises(ImplementationSlotLockTimeout, match="protected failure"):
        with slots.try_serialize(ISSUE_100) as acquired:
            assert acquired is True
            raise ImplementationSlotLockTimeout("protected failure")
    with slots.try_serialize(ISSUE_100) as acquired:
        assert acquired is True


# ---------------------------------------------------------------------------
# Obligation scheduling and coalescing
# ---------------------------------------------------------------------------


def test_schedule_reevaluation_is_noop_for_non_issue_or_inactive_owner(tmp_path):
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    assert schedule_reevaluation(ImplementationOwner("pr", 5), slots, store) is False
    assert schedule_reevaluation(ISSUE_100, slots, store) is False  # not active
    assert store.all() == ()


def test_schedule_reevaluation_coalesces_duplicate_wakes_to_earliest_due(tmp_path):
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")

    now = 1_000_000.0
    assert schedule_reevaluation(ISSUE_100, slots, store, reason="first", due_at=now + 50) is True
    # A second wake for the SAME incarnation with a LATER due time must not
    # push the check back, and must not create a second entry.
    assert schedule_reevaluation(ISSUE_100, slots, store, reason="second", due_at=now + 100) is True
    obligations = store.all()
    assert len(obligations) == 1
    assert obligations[0].next_due_at == now + 50

    # A wake with an EARLIER due time still wins (coalesce to the earliest).
    assert schedule_reevaluation(ISSUE_100, slots, store, reason="third", due_at=now + 10) is True
    obligations = store.all()
    assert len(obligations) == 1
    assert obligations[0].next_due_at == now + 10


# ---------------------------------------------------------------------------
# Persistence across a simulated restart
# ---------------------------------------------------------------------------


def test_obligation_persists_across_simulated_restart(tmp_path):
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    incarnation = _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")
    schedule_reevaluation(ISSUE_100, slots, store, reason="pr-closed", due_at=1_000_000.0)

    # Simulate a restart: fresh repository/store instances over the same files.
    restarted_slots = ImplementationSlotRepository(REPO, slots.max_implementations, slots.storage_path)
    restarted_store = ReclamationObligationStore.for_slots(restarted_slots)
    obligations = restarted_store.all()
    assert len(obligations) == 1
    assert obligations[0].owner == ISSUE_100
    assert obligations[0].incarnation == incarnation
    assert obligations[0].next_due_at == 1_000_000.0


# ---------------------------------------------------------------------------
# Due-check consumer: release, 60s cadence reschedule, capacity-freed callback
# ---------------------------------------------------------------------------


def test_run_due_reclamation_checks_releases_and_clears_obligation_and_fires_callback(tmp_path):
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")
    schedule_reevaluation(ISSUE_100, slots, store, reason="pr-closed", due_at=0.0)

    github_client = _make_github_client(
        pr_responses={201: {"number": 201, "state": "closed", "merged": False}},
        connected_prs={100: [201]},
        open_prs=[],
    )
    freed_calls = []
    released = run_due_reclamation_checks(
        slots,
        store,
        github_client=github_client,
        on_capacity_freed=lambda: freed_calls.append(True),
        now=1.0,
    )

    assert released == 1
    assert freed_calls == [True]
    assert store.all() == ()
    assert ISSUE_100 not in slots.active_owners()


def test_run_due_reclamation_checks_reschedules_retained_owner_60s_out(tmp_path):
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    incarnation = _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")
    schedule_reevaluation(ISSUE_100, slots, store, reason="pr-closed", due_at=0.0)

    # PR is still open -> RETAINED_ACTIVE.
    github_client = _make_github_client(
        pr_responses={201: {"number": 201, "state": "open"}},
        connected_prs={100: [201]},
        open_prs=[{"number": 201, "state": "open", "head": {"ref": "issue-100-work"}, "body": ""}],
    )
    now = 1_000.0
    released = run_due_reclamation_checks(slots, store, github_client=github_client, now=now)

    assert released == 0
    obligations = store.all()
    assert len(obligations) == 1
    assert obligations[0].incarnation == incarnation
    assert obligations[0].next_due_at == now + RECLAMATION_RECHECK_SECONDS
    assert ISSUE_100 in slots.active_owners()


def test_i2332_repeated_pending_cause_recollects_without_warning_spam(tmp_path):
    """REQ-003/004: unchanged diagnostics are quiet, but checks and cadence continue."""
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-i2332")
    schedule_reevaluation(ISSUE_100, slots, store, reason="initial", due_at=0.0)
    github_client = _make_github_client(
        pr_responses={201: {"number": 201, "state": "open"}},
        connected_prs={100: [201]},
        open_prs=[{"number": 201, "state": "open", "head": {"ref": "issue-100-work"}, "body": ""}],
    )

    with patch("auto_coder.implementation_reclamation_scheduler.logger") as test_logger:
        for now in (1.0, 61.0, 121.0):
            assert run_due_reclamation_checks(slots, store, github_client=github_client, now=now) == 0

    assert github_client.get_pull_request_metadata_strict.call_count == 3
    assert test_logger.warning.call_count == 1
    assert test_logger.error.call_count == 0
    assert test_logger.debug.call_count == 2
    obligation = store.all()[0]
    assert obligation.next_due_at == 181.0
    assert obligation.last_reason is not None
    assert obligation.last_reason.startswith("RETAINED_ACTIVE|")


def test_i2332_unavailable_provider_store_does_not_establish_empty_membership(tmp_path):
    """REQ-002: failed provider-store setup remains an explicit pending cause."""
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    assert slots.reserve_new(ISSUE_100)
    schedule_reevaluation(ISSUE_100, slots, store, due_at=0.0)

    assert (
        run_due_reclamation_checks(
            slots,
            store,
            github_client=_make_github_client(),
            cloud_provider_stores_available=False,
            now=1.0,
        )
        == 0
    )

    obligation = store.all()[0]
    assert obligation.next_due_at == 1.0 + RECLAMATION_RECHECK_SECONDS
    assert "unavailable_evidence:cloud-provider-store-setup" in (obligation.last_reason or "")
    assert "Never-published" not in (obligation.last_reason or "")
    assert ISSUE_100 in slots.active_owners()


def test_i2332_repeated_strict_pr_read_failure_has_one_warning_across_loggers(tmp_path):
    """REQ-003: observer details cannot bypass scheduler diagnostic suppression."""
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-read-failure")
    schedule_reevaluation(ISSUE_100, slots, store, due_at=0.0)
    github_client = _make_github_client(connected_prs={100: [201]})

    with (
        patch("auto_coder.implementation_retirement_observer.logger") as observer_logger,
        patch("auto_coder.implementation_reclamation_scheduler.logger") as scheduler_logger,
    ):
        for now in (1.0, 61.0, 121.0):
            assert run_due_reclamation_checks(slots, store, github_client=github_client, now=now) == 0

    assert github_client.get_pull_request_metadata_strict.call_count == 3
    assert observer_logger.warning.call_count + observer_logger.error.call_count == 0
    assert scheduler_logger.warning.call_count == 1
    assert scheduler_logger.error.call_count == 0
    assert scheduler_logger.debug.call_count == 2


def test_i2332_repeated_jules_read_failure_has_one_warning_across_loggers(tmp_path):
    """REQ-003: Jules observer details cannot bypass cause suppression."""
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-jules-read-failure")
    assert slots.record_provider_session(ISSUE_100, "session-unavailable")
    schedule_reevaluation(ISSUE_100, slots, store, due_at=0.0)
    github_client = _make_github_client(
        pr_responses={201: {"number": 201, "state": "closed", "merged": False}},
        connected_prs={100: [201]},
    )
    jules_client = MagicMock()
    jules_client.get_session.side_effect = RuntimeError("Jules transport unavailable")

    with (
        patch("auto_coder.implementation_retirement_observer.logger") as observer_logger,
        patch("auto_coder.implementation_reclamation_scheduler.logger") as scheduler_logger,
    ):
        for now in (1.0, 61.0, 121.0):
            assert (
                run_due_reclamation_checks(
                    slots,
                    store,
                    github_client=github_client,
                    jules_client=jules_client,
                    now=now,
                )
                == 0
            )

    assert jules_client.get_session.call_count == 6
    assert observer_logger.warning.call_count + observer_logger.error.call_count == 0
    assert scheduler_logger.warning.call_count == 1
    assert scheduler_logger.error.call_count == 0
    assert scheduler_logger.debug.call_count == 2
    obligation = store.all()[0]
    assert obligation.next_due_at == 181.0
    assert "unavailable_evidence:jules-session:session-unavailable:jules" in (obligation.last_reason or "")


def test_run_due_reclamation_checks_skips_not_yet_due_obligations(tmp_path):
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")
    schedule_reevaluation(ISSUE_100, slots, store, reason="pr-closed", due_at=5_000.0)

    github_client = _make_github_client()
    released = run_due_reclamation_checks(slots, store, github_client=github_client, now=1_000.0)

    assert released == 0
    # The obligation is untouched (still exactly the originally scheduled due time).
    obligations = store.all()
    assert len(obligations) == 1
    assert obligations[0].next_due_at == 5_000.0
    github_client.get_pull_request_metadata_strict.assert_not_called()


# ---------------------------------------------------------------------------
# Startup recovery: PR closed while offline, absent from open-PR enumeration
# ---------------------------------------------------------------------------


def test_recover_obligations_at_startup_seeds_owner_absent_from_open_pr_enumeration(tmp_path):
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    incarnation = _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")
    # No prior obligation was ever persisted for this owner (e.g. the process
    # that closed the PR crashed before it could schedule one).
    assert store.all() == ()

    seeded = recover_obligations_at_startup(slots, store, now=42.0)
    assert seeded == 1
    obligations = store.all()
    assert len(obligations) == 1
    assert obligations[0].owner == ISSUE_100
    assert obligations[0].incarnation == incarnation
    assert obligations[0].next_due_at == 42.0

    # The open-PR enumeration omits PR #201 entirely (it closed while offline),
    # yet the due check still reaches and releases it via durable slot
    # membership + a fresh strict PR read.
    github_client = _make_github_client(
        pr_responses={201: {"number": 201, "state": "closed", "merged": False}},
        connected_prs={100: [201]},
        open_prs=[],  # absent from open-PR enumeration
    )
    released = run_due_reclamation_checks(slots, store, github_client=github_client, now=100.0)
    assert released == 1
    assert ISSUE_100 not in slots.active_owners()


def test_recover_obligations_at_startup_does_not_delay_an_earlier_pending_obligation(tmp_path):
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")
    schedule_reevaluation(ISSUE_100, slots, store, reason="pr-closed", due_at=10.0)

    seeded = recover_obligations_at_startup(slots, store, now=500.0)
    assert seeded == 1
    obligations = store.all()
    assert len(obligations) == 1
    # Startup recovery must not push an already-earlier-due obligation later.
    assert obligations[0].next_due_at == 10.0


# ---------------------------------------------------------------------------
# Newer incarnation survives an older incarnation's completion (AS-005)
# ---------------------------------------------------------------------------


def test_older_incarnation_completion_does_not_consume_newer_obligation(tmp_path):
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    old_incarnation = _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")
    schedule_reevaluation(ISSUE_100, slots, store, reason="pr-closed", due_at=0.0)

    # Simulate a race: retire the old incarnation directly (out-of-band from
    # the due-check consumer, representing a concurrent path), then start a
    # fresh reservation for the same logical owner under a NEW incarnation
    # with its own obligation.
    from auto_coder.implementation_retirement import (
        ImplementationPRObservation,
        ImplementationRetirementObservation,
        PRTerminalState,
        RetirementStatus,
        retire_implementation_slot,
    )

    old_revision = slots.owner_activity_revision(ISSUE_100)
    observation = ImplementationRetirementObservation(
        repository=REPO,
        owner=ISSUE_100,
        reservation_incarnation=old_incarnation,
        activity_revision=old_revision,
        implementation_prs=(ImplementationPRObservation(number=201, state=PRTerminalState.CLOSED, merged=False),),
    )
    result = retire_implementation_slot(slots, observation)
    assert result.status is RetirementStatus.RELEASED

    new_incarnation = _establish_owner_with_closed_pr(slots, ISSUE_100, 202, "gen-100b")
    assert new_incarnation != old_incarnation
    schedule_reevaluation(ISSUE_100, slots, store, reason="pr-closed", due_at=999_999.0)

    # The old completion's cleanup must not be able to erase the newer
    # obligation that now exists for this owner key.
    store.clear(ISSUE_100, old_incarnation)

    obligations = store.all()
    assert len(obligations) == 1
    assert obligations[0].incarnation == new_incarnation
    assert obligations[0].next_due_at == 999_999.0


def test_stale_incarnation_obligation_is_discarded_without_touching_current_owner(tmp_path):
    """A due obligation whose incarnation no longer matches the live store is
    dropped without retiring or otherwise touching the current reservation."""
    slots = _setup_slots(tmp_path)
    store = ReclamationObligationStore.for_slots(slots)
    old_incarnation = _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")
    schedule_reevaluation(ISSUE_100, slots, store, reason="pr-closed", due_at=0.0)

    # Owner incarnation changes underneath the obligation (retire + recreate)
    # without going through the obligation store at all, mimicking a
    # concurrent path that does not know about scheduling.
    from auto_coder.implementation_retirement import (
        ImplementationPRObservation,
        ImplementationRetirementObservation,
        PRTerminalState,
        RetirementStatus,
        retire_implementation_slot,
    )

    old_revision = slots.owner_activity_revision(ISSUE_100)
    observation = ImplementationRetirementObservation(
        repository=REPO,
        owner=ISSUE_100,
        reservation_incarnation=old_incarnation,
        activity_revision=old_revision,
        implementation_prs=(ImplementationPRObservation(number=201, state=PRTerminalState.CLOSED, merged=False),),
    )
    assert retire_implementation_slot(slots, observation).status is RetirementStatus.RELEASED
    new_incarnation = _establish_owner_with_closed_pr(slots, ISSUE_100, 202, "gen-100b")

    github_client = _make_github_client()
    released = run_due_reclamation_checks(slots, store, github_client=github_client, now=1.0)

    assert released == 0
    # Stale obligation gone; current (new-incarnation) owner still active and untouched.
    assert store.all() == ()
    assert slots.owner_incarnation(ISSUE_100) == new_incarnation
    github_client.get_pull_request_metadata_strict.assert_not_called()


# ---------------------------------------------------------------------------
# Capacity refill firing a real admission after a release within the same run
# ---------------------------------------------------------------------------


def test_capacity_refill_admits_new_issue_after_release_within_same_run(tmp_path):
    """Once a release commits, the same run's normal admission path (here:
    ImplementationSlotRepository.reserve_new, standing in for the daemon's
    capacity-refill admission call) can admit an independent Issue without
    waiting for a new unrelated webhook."""
    slots = _setup_slots(tmp_path, limit=1)
    store = ReclamationObligationStore.for_slots(slots)
    _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "gen-100")
    schedule_reevaluation(ISSUE_100, slots, store, reason="pr-closed", due_at=0.0)

    # Capacity is full: an independent Issue cannot be admitted yet.
    assert slots.reserve_new(ISSUE_200) is False

    github_client = _make_github_client(
        pr_responses={201: {"number": 201, "state": "closed", "merged": False}},
        connected_prs={100: [201]},
        open_prs=[],
    )
    admitted_after_release = []

    def _on_capacity_freed() -> None:
        # Exercise the real admission entry point in the same call stack as
        # the release, exactly as automation_engine.py's capacity-refill
        # wiring does via its on_capacity_freed callback.
        admitted_after_release.append(slots.reserve_new(ISSUE_200))

    released = run_due_reclamation_checks(
        slots,
        store,
        github_client=github_client,
        on_capacity_freed=_on_capacity_freed,
        now=1.0,
    )

    assert released == 1
    assert admitted_after_release == [True]
    assert ISSUE_200 in slots.active_owners()


@pytest.mark.parametrize("owner", [ISSUE_100, ImplementationOwner("pr", 201)])
def test_pending_pr_yields_idle_capacity_and_reacquires_same_owner(tmp_path, owner):
    from auto_coder.implementation_reclamation_scheduler import schedule_reevaluation_for_pr_owner

    slots = _setup_slots(tmp_path, limit=1)
    store = ReclamationObligationStore.for_slots(slots)
    number = 201
    generation = "g1" if owner.kind == "issue" else None
    execution = slots.start_execution(owner, implementation_pr=number if generation else None, generation=generation)
    incarnation = slots.owner_incarnation(owner)
    assert execution and incarnation
    pr = {"number": number, "state": "open", "labels": [{"name": "pending"}]}
    github = _make_github_client({number: pr})
    wakes = []
    assert schedule_reevaluation_for_pr_owner(pr, slots, github, store, reason="pending-label")
    now = time.time() + 1
    assert run_due_reclamation_checks(slots, store, github_client=github, now=now, on_capacity_freed=lambda: wakes.append("free")) == 0
    assert slots.available_normal_slots() == 0
    slots.finish_execution(owner, execution)
    slots = _setup_slots(tmp_path, limit=1)
    assert run_due_reclamation_checks(slots, store, github_client=github, now=now + 100, on_capacity_freed=lambda: wakes.append("free")) == 1
    assert wakes == ["free"]
    snapshot = slots.snapshot()
    assert snapshot.normal_available == 1 and snapshot.normal_usage == 0
    assert snapshot.owners[0].capacity_parked and snapshot.owners[0].incarnation == incarnation
    assert slots.retired_records() == ()
    assert not schedule_reevaluation_for_pr_owner(pr, slots, github, store, reason="pending-label")
    assert slots.reserve_new(ISSUE_200)

    pr["labels"] = []
    assert slots.start_execution(owner, generation=generation, bypass_capacity=True) is None
    slots.release(ISSUE_200)
    assert slots.start_execution(owner, generation=generation)
    assert slots.owner_incarnation(owner) == incarnation
    assert slots.implementation_generation(owner) == generation
    snapshot = slots.snapshot()
    assert snapshot.normal_usage == 1 and not snapshot.owners[0].capacity_parked


@pytest.mark.parametrize("sibling_labels", [[], None, [{}]])
def test_pending_pr_retains_capacity_for_sibling_without_confirmed_pause(tmp_path, sibling_labels):
    slots = _setup_slots(tmp_path, limit=1)
    _establish_owner_with_closed_pr(slots, ISSUE_100, 201, "g1")
    assert slots.record_implementation_pr(ISSUE_100, 202)
    github = _make_github_client({201: {"number": 201, "state": "open", "labels": ["pending"]}, 202: {"number": 202, "state": "open", "labels": sibling_labels}})
    assert schedule_reevaluation(ISSUE_100, slots, reason="pending-label", due_at=1)
    assert run_due_reclamation_checks(slots, github_client=github, now=2) == 0
    assert slots.available_normal_slots() == 0


def test_pending_emergency_owner_returns_lane_before_late_provider_receipt(tmp_path):
    slots = _setup_slots(tmp_path, limit=1)
    assert slots.reserve_new(ISSUE_200)
    execution = slots.start_execution(ISSUE_100, implementation_pr=201, allow_urgent_emergency=True)
    assert execution
    slots.finish_execution(ISSUE_100, execution)
    github = _make_github_client({201: {"number": 201, "state": "open", "labels": ["pending"]}})
    assert schedule_reevaluation(ISSUE_100, slots, reason="pending-label", due_at=0)
    assert run_due_reclamation_checks(slots, github_client=github, now=1) == 1
    assert slots.snapshot().emergency_usage == 0
    urgent = ImplementationOwner("issue", 300)
    assert slots.start_execution(urgent, allow_urgent_emergency=True)
    assert slots.record_provider_session(ISSUE_100, "already-accepted-session")
    snapshot = slots.snapshot()
    assert (snapshot.normal_usage, snapshot.normal_available, snapshot.emergency_usage) == (2, 0, 1)
    assert not next(row for row in snapshot.owners if row.owner == ISSUE_100).capacity_parked


def test_terminal_pr_observation_releases_parked_standalone_owner(tmp_path):
    from auto_coder.automation_engine import AutomationEngine

    slots = _setup_slots(tmp_path, limit=1)
    owner = ImplementationOwner("pr", 201)
    assert slots.reserve(owner)
    pr = {"number": 201, "state": "open", "labels": ["pending"]}
    github = _make_github_client({201: pr})
    assert schedule_reevaluation(owner, slots, reason="pending-label", due_at=0)
    assert run_due_reclamation_checks(slots, github_client=github, now=1) == 1
    engine = MagicMock(spec=AutomationEngine)
    engine.github = github
    engine._get_implementation_slots.return_value = slots
    pr["state"] = "closed"
    AutomationEngine._schedule_pr_owner_reclamation(engine, REPO, pr)
    assert slots.active_owners() == ()
    assert slots.retired_records() == ()


def test_standalone_pending_capacity_check_retries_unavailable_label_read(tmp_path):
    slots = _setup_slots(tmp_path, limit=1)
    owner = ImplementationOwner("pr", 201)
    assert slots.reserve(owner)
    responses = {201: {"number": 201, "state": "open"}}
    github = _make_github_client(responses)
    assert schedule_reevaluation(owner, slots, reason="pending-label", due_at=0)
    assert run_due_reclamation_checks(slots, github_client=github, now=1) == 0
    assert slots.available_normal_slots() == 0
    responses[201]["labels"] = [{"name": "pending"}]
    assert run_due_reclamation_checks(slots, github_client=github, now=1 + RECLAMATION_RECHECK_SECONDS) == 1
    assert slots.available_normal_slots() == 1
