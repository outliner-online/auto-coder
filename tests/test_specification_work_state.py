"""Ordering oracles using independent database handles and correlated, competing work."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event

import pytest

from auto_coder.specification_candidate_state import CandidateIdentity, CandidateTicket
from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair, specification_pair_identity
from auto_coder.specification_work_state import FinalTarget, WorkConflict, WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBinding

PRODUCT = "org/app"
SPEC = "org/changes"
PAIR = ResolvedSpecificationPair(ResolvedRepositoryIdentity(PRODUCT, 1, "main"), ResolvedRepositoryIdentity(SPEC, 2, "plans"), SPEC)
HEAD = "a" * 40
RESULT = "b" * 40
NEW = "c" * 40
IMPLEMENTATION = FinalTarget("pr", PRODUCT, "main", HEAD, 17, "product-binding", "checked-pr-17")
NO_CHANGE = FinalTarget("no_change", PRODUCT, "main", HEAD, verification_id="checked-target")


def binding(op, members, *, reserved=False):
    family = 20 if len(members) > 1 else None
    return WorkflowPrBinding(op, SPEC, "plans", SPEC, "spec/" + op, "specification", members, op + "-publication", "reserved" if reserved else "confirmed", None if reserved else 31, None, 1 if reserved else 2, PRODUCT, SPEC, "plans", family, tuple((m, family) for m in members) if family else ())


def authorize(store, b, generation=1, head=HEAD):
    who = CandidateIdentity(b.binding_id, specification_pair_identity(PAIR), SPEC, b.pr_number, head, "1" * 40, f"rev-{generation}", f"delivery-{generation}", tuple((n, f"Work #{n}", f"confirmed:{n}") for n in b.members), "verified-review-data")
    ticket = CandidateTicket(who, generation)
    op = store.authorize(b.binding_id, ticket, {n: "1" * 64 for n in b.members})
    assert op.ticket == ticket
    return ticket


def register(store, b):
    return store.register(b, PAIR, {n: store.work(PRODUCT, n).generation for n in b.members})


def seed(store, *members, op="initial"):
    b = binding(op, members)
    register(store, b)
    ticket = authorize(store, b)
    return b, ticket, store.adopt(op, ticket, RESULT)


def test_group_holds_and_freezes_withdraw_and_replacement_fence_old_heads(tmp_path):
    first = WorkStateStore(tmp_path / "state")
    second = WorkStateStore(first.path)
    initial = binding("initial", (10, 11), reserved=True)
    register(first, initial)
    assert first.work(PRODUCT, 10).adopted is None
    assert second.work(PRODUCT, 11).hold == "initial"
    with pytest.raises(WorkConflict):
        second.cancel(PRODUCT, 11, "cancel", "waiting for publication")
    confirmed = binding("initial", (10, 11))
    second.register(confirmed, PAIR, {10: 0, 11: 0})
    assert first.specification("initial").binding == confirmed
    with pytest.raises(WorkConflict):
        first.register(replace(confirmed, pr_number=14), PAIR, {10: 1, 11: 1})
    old = authorize(first, confirmed)
    current = authorize(second, confirmed, 2, NEW)
    with pytest.raises(WorkConflict):
        authorize(first, confirmed)
    with pytest.raises(WorkConflict):
        first.adopt("initial", old, RESULT)
    first.defer_spec("initial", "Waiting for second blob", ticket=current)
    assert second.specification("initial").reason == "Waiting for second blob"
    assert all(not second.history(PRODUCT, n) for n in (10, 11))
    revisions = second.adopt("initial", current, RESULT)
    assert [(r.issue_number, r.commit, r.head_sha, r.path) for r in revisions] == [(10, RESULT, NEW, "changes/10.md"), (11, RESULT, NEW, "changes/11.md")]
    amend = binding("amend", (10, 11))
    register(first, amend)
    t = authorize(first, amend, head="d" * 40)
    with pytest.raises(WorkConflict):
        second.reserve_final(PRODUCT, 10, "initial", IMPLEMENTATION, "unadmitted")
    assert second.work(PRODUCT, 10).adopted == revisions[0]
    assert second.withdraw("amend", "owner explicitly withdrew")
    assert second.withdraw("amend", "owner explicitly withdrew")
    with pytest.raises(WorkConflict):
        first.adopt("amend", t, NEW)
    restored = first.reserve_final(PRODUCT, 10, "initial", IMPLEMENTATION, "restored")
    second.release_final("restored", restored.token, "No native send occurred")
    replacement = binding("replacement", (10, 11))
    register(second, replacement)
    newer = authorize(second, replacement, head="e" * 40)
    second.adopt("replacement", newer, NEW)
    assert first.adopt("initial", current, RESULT) == revisions
    with pytest.raises(WorkConflict):
        first.reserve_final(PRODUCT, 10, "initial", IMPLEMENTATION, "stale")
    assert [entry.adoption_id for entry in first.history(PRODUCT, 10)] == ["initial", "replacement"]


def test_ambiguous_native_effect_is_per_issue_and_commits_one_terminal_winner(tmp_path):
    one = WorkStateStore(tmp_path / "authority")
    seed(one, 7, 8, 9)
    two = WorkStateStore(one.path)
    waiting = Event()
    proceed = Event()

    def sender():
        request = one.reserve_final(PRODUCT, 7, "initial", IMPLEMENTATION, "issue-seven")
        one.mark_possible(request.request_id, request.token, effect_identity="api/product/17/gen-2/attempt-3")
        waiting.set()
        assert proceed.wait(timeout=10)
        return request

    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(sender)
        try:
            assert waiting.wait(timeout=10)
            partial = binding("spanning", (7, 8))
            with pytest.raises(WorkConflict):
                register(two, partial)
            assert two.work(PRODUCT, 8).hold is None and two.specification("spanning") is None
            with pytest.raises(WorkConflict):
                two.cancel(PRODUCT, 7, "cancel", "requested")
            register(two, binding("independent", (8,)))
        finally:
            proceed.set()
        sent = active.result(timeout=10)
    after_restart = WorkStateStore(one.path)
    assert after_restart.final(sent.request_id).effect_identity == "api/product/17/gen-2/attempt-3"
    with pytest.raises(WorkConflict):
        after_restart.mark_possible(sent.request_id, sent.token, effect_identity="api/product/17/gen-2/attempt-3")
    with pytest.raises(WorkConflict):
        after_restart.release_final(sent.request_id, sent.token, "PR still open")
    with pytest.raises(WorkConflict):
        after_restart.mark_possible(sent.request_id, sent.token, effect_identity="api/product/17/gen-3/attempt-4")
    with pytest.raises(WorkConflict):
        after_restart.complete_final(sent.request_id, "stale-token", RESULT)
    other = after_restart.reserve_final(PRODUCT, 9, "initial", replace(IMPLEMENTATION, pr_number=999), "issue-nine")
    with pytest.raises(WorkConflict):
        after_restart.mark_possible(other.request_id, other.token, effect_identity="api/product/17/gen-2/attempt-3")
    winner = after_restart.complete_final(sent.request_id, sent.token, RESULT)
    assert winner.kind == "delivered" and winner.result_sha == RESULT and winner.target == IMPLEMENTATION
    assert two.complete_final(sent.request_id, sent.token, RESULT) == winner
    with pytest.raises(WorkConflict):
        register(two, binding("revive", (7, 9)))
    assert two.work(PRODUCT, 7).terminal == winner and two.work(PRODUCT, 9).reservation == other.request_id


def test_rejected_attempt_releases_work_without_authorizing_late_success(tmp_path):
    store = WorkStateStore(tmp_path / "authority")
    seed(store, 7)
    old = store.reserve_final(PRODUCT, 7, "initial", IMPLEMENTATION, "first")
    store.mark_possible("first", old.token, effect_identity="native-attempt-1")
    store.release_final("first", old.token, "Native rejection of that attempt", definitive=True)
    new = store.reserve_final(PRODUCT, 7, "initial", IMPLEMENTATION, "second")
    store.mark_possible("second", new.token, effect_identity="native-attempt-2")
    with pytest.raises(WorkConflict):
        store.complete_final("first", old.token, RESULT)
    assert store.work(PRODUCT, 7).reservation == "second"
    assert store.reserve_final(PRODUCT, 7, "initial", IMPLEMENTATION, "first").state == "released"
    assert store.complete_final("second", new.token, RESULT).kind == "delivered"


def test_competing_no_change_and_cancellation_finish_one_way_only(tmp_path):
    path = tmp_path / "authority"
    store = WorkStateStore(path)
    seed(store, 7)
    start = Barrier(2)

    def compete(operation):
        competitor = WorkStateStore(path)
        start.wait(timeout=10)
        try:
            if operation == "final":
                return competitor.reserve_final(PRODUCT, 7, "initial", NO_CHANGE, "verify")
            return competitor.cancel(PRODUCT, 7, "cancel", "owner chose cancellation")
        except WorkConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        reservation, cancellation = list(pool.map(compete, ("final", "cancel")))
    assert (reservation is None) != (cancellation is None)
    if reservation is not None:
        with pytest.raises(WorkConflict):
            store.complete_final("verify", reservation.token, NEW)
        terminal = store.complete_final("verify", reservation.token, HEAD)
        assert terminal.target.pr_number is None and terminal.result_sha == HEAD
    else:
        assert cancellation.kind == "cancelled"
    assert WorkStateStore(path).work(PRODUCT, 7).terminal is not None


def test_group_with_late_terminal_member_leaves_first_entirely_unregistered(tmp_path):
    first = WorkStateStore(tmp_path / "authority")
    cancel = first.cancel(PRODUCT, 12, "cancel-before-adoption", "withdrawn by owner")
    assert cancel.adoption_id is None and cancel.target is None
    group = binding("new-group", (10, 12))
    with pytest.raises(WorkConflict):
        register(first, group)
    reopened = WorkStateStore(first.path)
    assert reopened.work(PRODUCT, 10).generation == 0
    assert reopened.specification("new-group") is None
    assert reopened.work(PRODUCT, 12).terminal == cancel


def test_order_local_role_reservation_with_work_eligibility_and_recover_original_intent(tmp_path):
    from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose

    store = WorkStateStore(tmp_path / "work")
    ledger = WorkflowPrBindingRepository(SPEC, tmp_path / "role.json")
    calls = []

    def reserve(binding_id=None, *, preview=False):
        result = ledger.reserve(
            target_branch="plans", head_repository=SPEC, head_ref="spec-branch", purpose=WorkflowPrPurpose.SPECIFICATION, members=(7,), publication_attempt="role", implementation_repository=PRODUCT, specification_repository=SPEC, specification_branch="plans", binding_id=binding_id, preview=preview
        )
        if not preview:
            calls.append(result.binding.binding_id)
        return result.binding

    def interrupted(binding_id):
        reserve(binding_id)
        raise OSError("process interrupted before role attachment")

    def prepare():
        return reserve(preview=True)

    def unexpected(*_args):
        pytest.fail("must not create another role or plan")

    with pytest.raises(OSError, match="before role attachment"):
        store.register_intent(PAIR, (7,), "role", {7: 0}, prepare, interrupted)
    assert store.work(PRODUCT, 7).hold == calls[0]
    recovered = WorkStateStore(store.path)
    assert recovered.specification(calls[0]).state == "preparing"
    op = recovered.register_intent(PAIR, (7,), "role", {7: 0}, unexpected, reserve)
    assert calls == [op.binding.binding_id] * 2 and recovered.work(PRODUCT, 7).hold == op.binding.binding_id
    assert recovered.register_intent(PAIR, (7,), "role", {7: 0}, unexpected, unexpected) == op
    with pytest.raises(WorkConflict):
        recovered.register_intent(PAIR, (8,), "role", {8: 0}, unexpected, unexpected)

    recovered.cancel(PRODUCT, 8, "cancel", "owner submitted")
    with pytest.raises(WorkConflict):
        recovered.register_intent(PAIR, (8,), "another-attempt", {8: 1}, unexpected, unexpected)


def test_inserted_local_role_and_accepted_finalization_cannot_both_win(tmp_path):
    path = tmp_path / "authority"
    store = WorkStateStore(path)
    seed(store, 7)
    rival = WorkStateStore(path)
    role_started, final_started = Event(), Event()
    b = binding("amend", (7,), reserved=True)
    expected = {7: store.work(PRODUCT, 7).generation}

    def reserve_role(binding_id):
        assert binding_id == b.binding_id
        role_started.set()
        assert final_started.wait(timeout=10)
        return b

    def finalize():
        assert role_started.wait(timeout=10)
        final_started.set()
        with pytest.raises(WorkConflict):
            rival.reserve_final(PRODUCT, 7, "initial", IMPLEMENTATION, "racing-send")

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(finalize)
        store.register_intent(PAIR, (7,), b.publication_attempt, expected, lambda: b, reserve_role)
        future.result(timeout=10)
    assert rival.final("racing-send") is None and store.work(PRODUCT, 7).hold == b.binding_id


def test_only_invalidated_no_change_verification_is_retired_across_requests(tmp_path):
    store = WorkStateStore(tmp_path / "authority")
    seed(store, 7)
    early = store.reserve_final(PRODUCT, 7, "initial", NO_CHANGE, "operator-pause")
    store.release_final(early.request_id, early.token, "Definitely unsent")
    target = store.reserve_final(PRODUCT, 7, "initial", NO_CHANGE, "missing-ref")
    store.release_final(target.request_id, target.token, "Target ref unavailable", invalidate_verification=True)
    reopened = WorkStateStore(store.path)
    assert reopened.reserve_final(PRODUCT, 7, "initial", NO_CHANGE, target.request_id).state == "released"
    with pytest.raises(WorkConflict, match="fresh verification"):
        reopened.reserve_final(PRODUCT, 7, "initial", NO_CHANGE, "retry-obsolete-proof")
    fresh = reopened.reserve_final(PRODUCT, 7, "initial", replace(NO_CHANGE, verification_id="reverified-at-X"), "retry")
    assert reopened.complete_final(fresh.request_id, fresh.token, HEAD).target.verification_id == "reverified-at-X"
