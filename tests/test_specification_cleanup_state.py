"""Recover terminal cleanup and identify the owned artifact from two real repository histories."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

import pytest

from auto_coder.specification_candidate_state import CandidateTicket
from auto_coder.specification_cleanup_publication import CleanupPublisher
from auto_coder.specification_cleanup_state import CleanupConflict, CleanupOwnership, CleanupStale, CleanupStore
from auto_coder.specification_repository import SpecificationPairStore, specification_pair_identity
from auto_coder.specification_work_state import SpecificationMergeAttempt, WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_managed_implementation_contract import Scenario
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git
from tests.test_specification_finalization import FinalizationScenario

pytestmark = pytest.mark.usefixtures("_use_real_commands")


class OwnershipScenario(Scenario):
    def __init__(self, path):
        super().__init__(path)
        self.pairs = SpecificationPairStore(path / "pairs.db")
        self.pairs.bind(17, "admission", PAIR)
        self.store = CleanupStore(self.work, self.pairs)
        self.metadata = {"id": PAIR.specification.repository_id, "full_name": SPEC}
        self.ref = lambda *_: {"ref": "refs/heads/planned", "object": {"type": "commit", "sha": git(self.s, "rev-parse", "planned")}}
        self.planning = SimpleNamespace(api_for=self.api_for)
        self.decision = self.work.cancel(PRODUCT, 17, "cancel-17", "Owner has withdrawn this feature")
        self.record = self.store.prepare(PRODUCT, 17)

    def api_for(self, repository, **kwargs):
        assert repository == SPEC and kwargs["required_permissions"] == {"contents": "read"}
        return SimpleNamespace(repos=SimpleNamespace(get=lambda *_: self.metadata), git=SimpleNamespace(get_ref=self.ref))

    def ledger_for(self, repo):
        assert repo == SPEC
        return WorkflowPrBindingRepository(SPEC, self.path / "spec-roles.json")

    def inspector(self):
        publisher = CleanupPublisher(self.planning, self.s, ledger_for=self.ledger_for)
        return CleanupOwnership(self.store, self.planning, self.s, publisher, ledger_for=self.ledger_for)

    def remove(self):
        git(self.s, "rm", self.adoption.path)
        git(self.s, "commit", "-qm", "Externally remove the adopted artifact")
        return git(self.s, "rev-parse", "HEAD")

    def restore(self):
        git(self.s, "checkout", self.adoption.commit, "--", self.adoption.path)
        git(self.s, "commit", "-qm", "Reintroduce the historical artifact")

    def binding(self):
        ledger = self.ledger_for(SPEC)
        binding = ledger.reserve(
            target_branch="planned", head_repository=SPEC, head_ref="cleanup/17", purpose=WorkflowPrPurpose.CANCELLATION_CLEANUP, members=(17,), publication_attempt=self.record.cleanup_id, implementation_repository=PRODUCT, specification_repository=SPEC, specification_branch="planned"
        ).binding
        return ledger.confirm(binding.binding_id, 19, repository=SPEC, target_branch="planned", head_repository=SPEC, head_ref=binding.head_ref).binding

    def successor(self):
        original = self.work.specification(self.adoption.adoption_id).binding
        other_pair = replace(PAIR, implementation=replace(PAIR.implementation, canonical_name="another/product", repository_id=99))
        other = replace(original, implementation_repository="another/product", publication_attempt="successor", binding_id="successor", head_ref="successor")
        self.work.register(other, other_pair, {17: 0})


def test_absence_and_restoration_preserve_terminal_history_and_resist_replay(tmp_path):
    env = OwnershipScenario(tmp_path)
    inspect = env.inspector().inspect
    assert inspect(env.record).present and env.record.terminal == env.decision
    prior_product = git(env.p, "rev-parse", "main")
    (env.s / "sibling").write_text("independent")
    git(env.s, "add", "sibling")
    git(env.s, "commit", "-qm", "Unrelated specification work")
    assert inspect(env.record).present
    deletion = env.remove()
    absent = inspect(env.record)
    assert not absent.present and absent.target_sha == deletion
    settled = env.store.already_clean(env.record, absent.target_sha)
    reopened = CleanupStore(WorkStateStore(env.work.path), env.pairs)
    assert reopened.prepare(PRODUCT, 17) == settled and settled.settled and not settled.pr_number
    assert reopened.note(env.record, "pending", "Late create observation") == settled
    assert git(env.s, "show", env.adoption.commit + ":" + env.adoption.path)
    assert git(env.p, "rev-parse", "main") == prior_product
    env.restore()
    assert inspect(settled).present
    discrepancy = reopened.discrepancy(settled, "The old terminal path reappeared")
    assert discrepancy.status == "already_clean" and discrepancy.result_sha == deletion and not discrepancy.settled
    with pytest.raises(CleanupConflict):
        reopened.authorize(discrepancy)
    env.successor()
    assert reopened.prepare(PRODUCT, 17) == discrepancy
    with pytest.raises(CleanupConflict, match="another registered work"):
        inspect(discrepancy)


@pytest.mark.parametrize("fault", ["edited", "mode", "recreated", "recreated-deleted", "directory-replaced", "successor", "pending-role", "wrong-repo", "bad-ref", "offline"])
def test_unavailable_or_conflicting_file_is_never_positive_cleanup(tmp_path, fault):
    env = OwnershipScenario(tmp_path)
    if fault == "edited":
        env.artifact("Unapproved replacement")
    elif fault == "mode":
        git(env.s, "update-index", "--chmod=+x", env.adoption.path)
        git(env.s, "commit", "-qm", "Change the file mode")
    elif fault in {"recreated", "recreated-deleted"}:
        env.remove()
        env.restore()
        if fault == "recreated-deleted":
            env.remove()
    elif fault == "directory-replaced":
        env.remove()
        (env.s / "changes").write_text("new structure")
        git(env.s, "add", "changes")
        git(env.s, "commit", "-qm", "Replace parent directory")
    elif fault == "successor":
        env.successor()
    elif fault == "pending-role":
        env.ledger_for(SPEC).reserve(target_branch="planned", head_repository=SPEC, head_ref="new-work", purpose=WorkflowPrPurpose.SPECIFICATION, members=(17,), publication_attempt="new", implementation_repository=PRODUCT, specification_repository=SPEC, specification_branch="planned")
    elif fault == "wrong-repo":
        env.metadata["id"] = 4200
    elif fault == "bad-ref":
        env.ref = lambda *_: {"object": {"sha": env.adoption.commit}}
    elif fault == "offline":
        env.ref = lambda *_: (_ for _ in ()).throw(TimeoutError())
    expected = TimeoutError if fault == "offline" else ValueError if fault == "bad-ref" else CleanupConflict
    with pytest.raises(expected):
        env.inspector().inspect(env.record)
    assert env.store.get(env.record.cleanup_id) == env.record


def test_only_positive_terminal_decisions_start_cleanup_and_qualify_no_artifact(tmp_path):
    work = WorkStateStore(tmp_path / "work.db")
    pairs = SpecificationPairStore(tmp_path / "pairs.db")
    store = CleanupStore(work, pairs)
    with pytest.raises(CleanupConflict):
        store.prepare(PRODUCT, 17)
    decision = work.cancel(PRODUCT, 17, "cancelled", "Accepted cancellation before adoption")
    with pytest.raises(ValueError, match="pair is unavailable"):
        store.prepare(PRODUCT, 17)
    pairs.bind(17, "original-admission", PAIR)
    clean = store.prepare(PRODUCT, 17)
    assert clean.settled and clean.status == "no_artifact" and clean.terminal == decision and not clean.parent_sha
    assert work.terminal_work(PRODUCT)[0].terminal == decision and not work.terminal_work(SPEC)
    assert store.by_work(PRODUCT, 17) == clean

    second = tmp_path / "verified"
    second.mkdir()
    env = FinalizationScenario(second)
    service = env.reopen()
    env.proof("no_change", key="verified-no-change")
    reserved = service.reserve("ordinary-delivery", "verified-no-change")
    delivered = service.reconcile(reserved.request_id, reserved.token)
    record = CleanupStore(service.work, pairs).prepare(PRODUCT, 17)
    assert record.terminal == delivered and record.status == "pending" and record.adoption == env.revisions[17]


def test_qualified_binding_head_fencing_and_cas_native_result_survive_restart(tmp_path):
    env = OwnershipScenario(tmp_path)
    store = env.store
    pinned = store.pin_parent(env.record, env.adoption.commit)
    bound = store.bind(pinned, env.binding())
    reviewed = store.review_head(bound, "b" * 40)
    possible = SpecificationMergeAttempt(SPEC, 19, reviewed.reviewed_head, 1, "actual-attempt")
    stale = replace(possible, attempt_id="interrupted")
    assert store.fence_unclaimed(reviewed, stale)
    with pytest.raises(CleanupConflict):
        store.claim(reviewed, stale)
    with pytest.raises(CleanupStale):
        store.claim(bound, possible)
    claimed = store.claim(reviewed, possible)
    assert not store.fence_unclaimed(reviewed, possible)
    assert store.note(reviewed, "rejected", "Late observation") == claimed
    with pytest.raises(CleanupConflict):
        store.already_clean(claimed, "4" * 40, publication_reconciled=True)
    with pytest.raises(CleanupConflict):
        store.release_attempt(claimed, replace(possible, attempt_id="foreign"), "Different send")
    reopened = CleanupStore(WorkStateStore(env.work.path), env.pairs)
    confirmed = reopened.confirm(claimed, possible, "d" * 40)
    assert confirmed.settled and confirmed.status == "merged" and confirmed.attempt == possible
    assert reopened.confirm(claimed, possible, confirmed.result_sha) == confirmed
    assert reopened.note(claimed, "unknown", "Replay") == confirmed
    assert confirmed.terminal == env.decision and confirmed.adoption == env.adoption


def test_concurrent_external_absence_and_managed_send_choose_one_outcome(tmp_path):
    env = OwnershipScenario(tmp_path)
    store = env.store
    ready = store.review_head(store.bind(store.pin_parent(env.record, env.adoption.commit), env.binding()), "a" * 40)
    attempt = SpecificationMergeAttempt(SPEC, 19, ready.reviewed_head, 1, "test")
    barrier = Barrier(2)

    def run(operation):
        barrier.wait()
        try:
            return operation()
        except CleanupStale:
            return None

    with ThreadPoolExecutor(2) as executor:
        outcomes = list(executor.map(run, [lambda: store.claim(ready, attempt), lambda: store.already_clean(ready, "c" * 40, publication_reconciled=True)]))
    assert len([outcome for outcome in outcomes if outcome is not None]) == 1
    current = store.get(ready.cleanup_id)
    assert (current.status == "already_clean") != (current.attempt == attempt)


def test_old_settled_work_yields_path_only_to_adoption_after_its_actual_deletion(tmp_path):
    env = OwnershipScenario(tmp_path)
    old_binding = env.binding()
    bound = env.store.bind(env.store.pin_parent(env.record, env.adoption.commit), old_binding)
    old = env.store.already_clean(bound, env.remove(), publication_reconciled=True)
    env.restore()
    current_sha = git(env.s, "rev-parse", "HEAD")
    env.successor()
    old_operation = env.work.specification(env.adoption.adoption_id)
    new_operation = env.work.specification("successor")
    pair = new_operation.pair
    identity = replace(old_operation.ticket.identity, binding_id="successor", pair_identity=specification_pair_identity(pair), head_sha=current_sha)
    ticket = CandidateTicket(identity, 1)
    env.work.authorize("successor", ticket, old_operation.member_digests)
    env.work.adopt("successor", ticket, current_sha)
    env.work.cancel(pair.implementation.canonical_name, 17, "cancel-successor", "Explicit cancellation of the successor")
    with pytest.raises(CleanupConflict, match="another registered work"):
        env.inspector().inspect(old)
    env.store.discrepancy(old, "Successor now owns this path")
    successor = env.store.prepare(pair.implementation.canonical_name, 17)
    assert env.store.preceding_results(successor) == (old.result_sha,)
    with pytest.raises(CleanupConflict, match="different cleanup"):
        env.inspector().inspect(successor)
    env.ledger_for(SPEC).retire(old_binding.binding_id)
    assert env.inspector().inspect(successor).present


def test_cancellation_without_adoption_does_not_claim_a_different_works_path(tmp_path):
    env = OwnershipScenario(tmp_path)
    other_pair = replace(PAIR, implementation=replace(PAIR.implementation, canonical_name="other/product", repository_id=77))
    other_pairs = SpecificationPairStore(tmp_path / "admitted-elsewhere.db")
    other_pairs.bind(17, "previously-admitted", other_pair)
    env.work.cancel("other/product", 17, "other-cancelled", "Cancellation before adoption")
    cancelled = CleanupStore(env.work, other_pairs).prepare("other/product", 17)
    assert cancelled.status == "no_artifact" and cancelled.settled and not cancelled.adoption
    assert env.inspector().inspect(env.record).present
