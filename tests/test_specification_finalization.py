"""Product delivery fences a real role/merge ledger and a live product Git target across restarts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

import pytest

from auto_coder.merge_operation_state import BlockReason, ConfirmationSource, EffectName, EffectReceipt, EffectSenderBinding, MergeOperationIdentity, MergeOperationStore
from auto_coder.specification_artifact import SpecificationArtifactReference
from auto_coder.specification_candidate_state import CandidateIdentity, CandidateTicket
from auto_coder.specification_finalization import ProductFinalizationService, ProductVerification
from auto_coder.specification_repository import specification_pair_identity
from auto_coder.specification_work_state import FinalTarget, WorkConflict, WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git, make_repo

pytestmark = pytest.mark.usefixtures("_use_real_commands")
ORIGIN = "https://api.github.com"
OP = MergeOperationIdentity(ORIGIN, PRODUCT, 61)


class ProductGitHub:
    def __init__(self, path):
        self.path = path
        self.base = make_repo(path, PRODUCT, "main")
        self.repository = {"full_name": PRODUCT, "id": PAIR.implementation.repository_id}
        self.head = self.commit("Implement feature", self.base)
        self.pr = {"number": OP.pr_number, "state": "open", "merged": False, "base": {"ref": "main", "repo": self.repository.copy()}, "head": {"ref": "impl-17", "repo": self.repository.copy(), "sha": self.head}}
        self.offline = False

    def commit(self, subject, parent):
        return git(self.path, "commit-tree", git(self.path, "rev-parse", parent + "^{tree}"), "-p", parent, data=subject)

    def advance(self, subject):
        prior = git(self.path, "rev-parse", "main")
        result = self.commit(subject, prior)
        git(self.path, "update-ref", "refs/heads/main", result, prior)
        return result

    def get_ref(self, owner, name, ref):
        assert f"{owner}/{name}" == PRODUCT and ref == "heads/main"
        if self.offline:
            raise TimeoutError("Product target unavailable")
        return {"ref": "refs/" + ref, "object": {"type": "commit", "sha": git(self.path, "rev-parse", "--verify", "refs/" + ref)}}

    def api_for(self, repo, *, required_permissions, extra_headers):
        assert repo == PRODUCT and required_permissions == {"contents": "read"} and extra_headers == {"Cache-Control": "no-cache"}
        return SimpleNamespace(git=self, repos=SimpleNamespace(get=lambda owner, name: self.repository))

    def get_pull_request_metadata_strict(self, repo, number):
        assert (repo, number) == (PRODUCT, 61)
        if self.offline:
            raise TimeoutError("Product PR unavailable")
        return self.pr


class FinalizationScenario:
    def __init__(self, path):
        self.path = path
        self.github = ProductGitHub(path / "product")
        specification_commit = make_repo(path / "planning", SPEC, "planned")
        self.proofs = {}
        self.verifier = SimpleNamespace(current_pass=self.proofs.get)
        self.roles = {}
        self.revisions = {}
        for issue in (17, 19):
            planning = self.role(SPEC, issue, 61 if issue == 17 else 63)
            self.roles[issue] = self.role(PRODUCT, issue, 61 if issue == 17 else 63)
            store = self.reopen().work
            store.register(planning, PAIR, {issue: 0})
            inputs = CandidateIdentity(planning.binding_id, specification_pair_identity(PAIR), SPEC, planning.pr_number, specification_commit, self.github.base, "review-revision", "review-delivery", ((issue, "Objective", "Issue body"),), "input-digest")
            ticket = CandidateTicket(inputs, 1)
            store.authorize(planning.binding_id, ticket, {issue: "a" * 64})
            (self.revisions[issue],) = store.adopt(planning.binding_id, ticket, specification_commit)

    def ledger(self, repo):
        return WorkflowPrBindingRepository(repo, self.path / (repo.split("/")[1] + ".json"), self.path / "claims.json")

    def role(self, repo, issue, number):
        planning = repo == SPEC
        branch = "planned" if planning else "main"
        head = ("spec-" if planning else "impl-") + str(issue)
        ledger = self.ledger(repo)
        result = ledger.reserve(
            target_branch=branch,
            head_repository=repo,
            head_ref=head,
            purpose=WorkflowPrPurpose.SPECIFICATION if planning else WorkflowPrPurpose.IMPLEMENTATION,
            members=(issue,),
            publication_attempt=head,
            implementation_repository=PRODUCT,
            specification_repository=SPEC,
            specification_branch="planned",
        )
        assert result.binding is not None
        confirmed = ledger.confirm(result.binding.binding_id, number, repository=repo, target_branch=branch, head_repository=repo, head_ref=head)
        assert confirmed.binding is not None
        return confirmed.binding

    def reopen(self):
        return ProductFinalizationService(WorkStateStore(self.path / "work.db"), self.github, self.verifier, MergeOperationStore(self.path / "native.db"), ledger_for=self.ledger)

    def proof(self, kind="pr", *, issue=17, sha=None, key="verified"):
        adopted = self.revisions[issue]
        ref = SpecificationArtifactReference(PRODUCT, SPEC, issue, adopted.commit, adopted.path)
        role = self.roles[issue]
        target = FinalTarget(kind, PRODUCT, "main", sha or (self.github.head if kind == "pr" else self.github.base), role.pr_number if kind == "pr" else None, role.binding_id if kind == "pr" else "", key)
        result = ProductVerification(issue, adopted.adoption_id, ref, target)
        self.proofs[key] = result
        return result

    def pending_claim(self):
        self.proof()
        service = self.reopen()
        reservation = service.reserve("delivery", "verified")
        native = service.operations
        native.get_or_create(OP, expected_head_sha=self.github.head, merge_method="squash", approval_credential_role="reviewer", reviewer_identity="reviewer[bot]", needs_approval=False)
        sender = EffectSenderBinding("controller", ORIGIN, PRODUCT, 20, 21, "automation[bot]")
        attempt = native.reserve_attempt(OP, EffectName.MERGE, expected_head_sha=self.github.head, sender_binding=sender, require_sender_binding=True)
        assert attempt.granted
        with pytest.raises(WorkConflict):
            service.claim_merge("delivery", reservation.token, OP, attempt.generation + 1, attempt.attempt_id)
        return reservation, attempt

    def claimed(self):
        reservation, attempt = self.pending_claim()
        service = self.reopen()
        claimed = service.claim_merge("delivery", reservation.token, OP, attempt.generation, attempt.attempt_id)
        assert claimed.state == "possible"
        return claimed, attempt


def test_unknown_product_merge_blocks_only_its_work_and_exact_native_result_settles_once(tmp_path):
    env = FinalizationScenario(tmp_path)
    reserved, attempt = env.claimed()
    reopened = env.reopen()
    assert reopened.operations.record_delivery_unknown(OP, EffectName.MERGE, attempt.attempt_id, attempt.generation)
    with pytest.raises(WorkConflict):
        reopened.release_unsent("delivery", reserved.token, "Timeout")
    with pytest.raises(WorkConflict):
        reopened.work.cancel(PRODUCT, 17, "cancel", "Caller requested cancellation")
    assert reopened.work.cancel(PRODUCT, 19, "sibling", "Independent request").kind == "cancelled"
    with pytest.raises(WorkConflict):
        reopened.claim_merge("delivery", reserved.token, OP, attempt.generation, attempt.attempt_id)
    env.github.offline = True
    assert env.reopen().reconcile("delivery", reserved.token).state == "possible"
    env.github.offline = False
    env.github.pr.update(state="closed", merged=False)
    assert env.reopen().reconcile("delivery", reserved.token).state == "possible"
    merged_sha = env.github.advance("Squash product delivery")
    env.github.pr.update(merged=True, merge_commit_sha=merged_sha)
    env.github.pr["head"]["sha"] = env.github.base
    assert env.reopen().reconcile("delivery", reserved.token).state == "possible"
    assert env.reopen().work.work(PRODUCT, 17).reservation == "delivery"
    env.github.pr["head"]["sha"] = env.github.head
    result = env.reopen().reconcile("delivery", reserved.token)
    assert (result.kind, result.adoption_id, result.target.sha, result.result_sha) == ("delivered", env.revisions[17].adoption_id, env.github.head, merged_sha)
    native = env.reopen().operations.get_attempt(OP, EffectName.MERGE, attempt.generation, attempt.attempt_id)
    assert native.receipt == EffectReceipt(ConfirmationSource.STATE_OBSERVATION, target_head_sha=env.github.head, merge_commit_sha=merged_sha)
    assert env.reopen().reconcile("delivery", reserved.token) == result
    with pytest.raises(WorkConflict):
        env.reopen().work.cancel(PRODUCT, 17, "late", "Late cancellation")
    assert env.reopen().work.work(PRODUCT, 19).terminal.kind == "cancelled"


@pytest.mark.parametrize("outcome", ["unsent", "rejected", "admission", "throttled", "forbidden", "ambiguous"])
def test_history_distinguishes_proven_non_delivery_from_ambiguous_deferral(tmp_path, outcome):
    env = FinalizationScenario(tmp_path)
    reserved, attempt = env.claimed()
    ops = env.reopen().operations
    args = (OP, EffectName.MERGE, attempt.attempt_id, attempt.generation)
    if outcome == "unsent":
        ops.record_confirmed_unsent(*args)
    elif outcome == "rejected":
        ops.record_confirmed_rejected(*args)
    elif outcome == "forbidden":
        ops.operationally_block(*args, BlockReason.FORBIDDEN)
    else:
        ops.defer_local(*args, is_real_throttle=outcome == "throttled", definitely_not_sent=outcome == "admission")
    result = env.reopen().reconcile("delivery", reserved.token)
    if outcome == "ambiguous":
        assert result.state == "possible" and env.reopen().work.work(PRODUCT, 17).reservation == "delivery"
    else:
        assert result.state == "released" and env.reopen().work.work(PRODUCT, 17).reservation is None
        assert env.reopen().work.cancel(PRODUCT, 17, "cancel", "Merge was conclusively rejected").kind == "cancelled"


@pytest.mark.parametrize("fault", ["missing-verification", "wrong-adoption", "spec-path", "spec-repository", "wrong-role", "wrong-base", "replaced-repository", "replaced-head-repository", "wrong-head"])
def test_clean_observations_cannot_substitute_for_qualified_product_verification(tmp_path, fault):
    env = FinalizationScenario(tmp_path)
    proof = env.proof()
    if fault == "missing-verification":
        env.proofs.clear()
    elif fault == "wrong-adoption":
        env.proofs["verified"] = replace(proof, adoption_id=env.revisions[19].adoption_id)
    elif fault in {"spec-path", "spec-repository"}:
        ref = replace(proof.specification, path="changes/19.md") if fault == "spec-path" else replace(proof.specification, specification_repository=PRODUCT)
        env.proofs["verified"] = replace(proof, specification=ref)
    elif fault == "wrong-role":
        binding = env.ledger(SPEC).get_by_pr(61).binding
        env.proofs["verified"] = replace(proof, target=replace(proof.target, binding_id=binding.binding_id))
    elif fault == "wrong-base":
        env.github.pr["base"]["ref"] = "planned"
    elif fault == "replaced-repository":
        env.github.pr["base"]["repo"]["id"] = 555
    elif fault == "replaced-head-repository":
        env.github.pr["head"]["repo"]["id"] = 555
    else:
        env.github.pr["head"]["sha"] = env.github.base
    with pytest.raises(WorkConflict):
        env.reopen().reserve("delivery", "verified")
    assert env.reopen().work.work(PRODUCT, 17).reservation is None


def test_verified_no_change_rereads_product_target_under_reservation_and_survives_restart(tmp_path):
    env = FinalizationScenario(tmp_path)
    env.proof("no_change")
    reserved = env.reopen().reserve("delivery", "verified")
    with pytest.raises(WorkConflict):
        env.reopen().work.cancel(PRODUCT, 17, "cancel", "Concurrent cancellation")
    advanced = env.github.advance("Product changed after verification")
    stale = env.reopen().reconcile("delivery", reserved.token)
    assert stale.state == "released" and env.reopen().work.work(PRODUCT, 17).terminal is None
    with pytest.raises(WorkConflict):
        env.reopen().reserve("new-with-old-pass", "verified")
    env.proof("no_change", sha=advanced, key="reverified")
    current = env.reopen().reserve("new-target", "reverified")
    assert current.token != reserved.token
    decision = env.reopen().reconcile("new-target", current.token)
    assert (decision.kind, decision.target.kind, decision.result_sha) == ("delivered", "no_change", advanced)
    assert env.reopen().reconcile("new-target", current.token) == decision
    assert env.reopen().reconcile("delivery", reserved.token) == stale
    with pytest.raises(WorkConflict):
        env.reopen().work.cancel(PRODUCT, 17, "cancel", "Late cancellation")


def test_cancellation_wins_before_verified_no_change_and_another_issue_can_deliver(tmp_path):
    env = FinalizationScenario(tmp_path)
    env.proof("no_change")
    decision = env.reopen().work.cancel(PRODUCT, 17, "cancel", "User cancellation")
    with pytest.raises(WorkConflict):
        env.reopen().reserve("delivery", "verified")
    assert env.reopen().work.work(PRODUCT, 17).terminal == decision
    env.proof("no_change", issue=19, key="verified-sibling")
    sibling = env.reopen().reserve("sibling", "verified-sibling")
    assert env.reopen().reconcile("sibling", sibling.token).issue_number == 19


@pytest.mark.parametrize("fault", ["target-unavailable", "replacement-repository", "revoked-verification"])
def test_failed_no_change_check_consumes_verification_even_after_target_becomes_available(tmp_path, fault):
    env = FinalizationScenario(tmp_path)
    proof = env.proof("no_change")
    reserved = env.reopen().reserve("delivery", "verified")
    if fault == "target-unavailable":
        env.github.offline = True
    elif fault == "replacement-repository":
        env.github.repository["id"] = 90
    else:
        env.proofs.clear()
    rejected = env.reopen().reconcile("delivery", reserved.token)
    assert rejected.state == "released" and rejected.reason
    env.github.offline = False
    env.github.repository["id"] = PAIR.implementation.repository_id
    env.proofs["verified"] = proof
    assert env.reopen().reconcile("delivery", reserved.token) == rejected
    with pytest.raises(WorkConflict):
        env.reopen().reserve("attempt-with-replayed-pass", "verified")
    env.proof("no_change", key="new-verification")
    fresh = env.reopen().reserve("new-delivery", "new-verification")
    assert env.reopen().reconcile("new-delivery", fresh.token).result_sha == env.github.base


def test_concurrent_pre_send_claims_grant_exactly_one_wire_authorization(tmp_path, monkeypatch):
    env = FinalizationScenario(tmp_path)
    reserved, native = env.pending_claim()
    barrier = Barrier(2)
    read = env.github.get_pull_request_metadata_strict

    def simultaneous_read(repo, number):
        result = read(repo, number)
        barrier.wait(timeout=5)
        return result

    monkeypatch.setattr(env.github, "get_pull_request_metadata_strict", simultaneous_read)

    def claim():
        try:
            return env.reopen().claim_merge("delivery", reserved.token, OP, native.generation, native.attempt_id).state
        except WorkConflict:
            return "fenced"

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(claim) for _ in range(2)]
        assert sorted(attempt.result() for attempt in attempts) == ["fenced", "possible"]
