"""Exercise the native last-mile callback and external delivery against real P/S Git histories."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts
from auto_coder.merge_operation_adapter import AdapterOutcomeKind, attempt_merge
from auto_coder.merge_operation_state import EffectName, MergeOperationIdentity, MergeOperationStore
from auto_coder.specification_product_merge import ProductMergePolicy
from auto_coder.specification_work_state import WorkConflict, WorkStateStore
from auto_coder.util.gh_cache import PullRequestMergeRoutes
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_specification_candidate_publication import PRODUCT, SPEC, git
from tests.test_specification_product_verification import ProductScenario

pytestmark = pytest.mark.usefixtures("_use_real_commands")
OP = MergeOperationIdentity("https://api.github.com", PRODUCT, 31)


class Scenario(ProductScenario):
    def __init__(self, path, monkeypatch):
        super().__init__(path)
        self.contract = self.published({"README.md": "Implementation notes.\n"})
        self.head = self.github.pr["head"]["sha"]
        self.base = self.github.pr["base"]["sha"]
        ctx, result = self.reviewed(self.contract)
        assert self.verifier().record_pr(self.contract, 31, ctx, result).status == "pass"
        monkeypatch.setattr("auto_coder.pr_processor._two_tier_gate_inputs", lambda *_: None)
        self.routes = PullRequestMergeRoutes(PRODUCT, 31, self.head, ((PRODUCT, 17),), False, False)
        self.github.get_pr_merge_routes_strict = lambda *_: self.routes
        messages = git(self.p, "log", "--format=%B%x00", self.base + ".." + self.head).rstrip("\n").split("\0")
        self.messages = tuple(message for message in messages if message.strip())
        self.github.pr.update(title="Deliver product work", commits=len(self.messages))
        self.github.get_pr_commit_messages_strict = lambda repo, pr, head, count: self.messages
        native = self.github.api_for

        def api(repo, **kwargs):
            response = native(repo, **kwargs)
            if repo == PRODUCT:
                response.git.get_commit = lambda owner, name, sha: {"sha": sha, "tree": {"sha": git(self.p, "rev-parse", sha + "^{tree}")}, "parents": [{"sha": p} for p in git(self.p, "show", "-s", "--format=%P", sha).split()]}
                response.repos.compare_commits = self.compare
            return response

        self.github.api_for = api
        self.sends = []
        monkeypatch.setattr("auto_coder.merge_operation_adapter.get_ghapi_client", lambda _: SimpleNamespace(pulls=SimpleNamespace(merge=self.lost_reply)))

    def compare(self, owner, name, pair):
        earlier, later = pair.split("...")
        assert f"{owner}/{name}" == PRODUCT
        base = git(self.p, "merge-base", earlier, later)
        return {"status": "ahead" if base == earlier else "diverged", "merge_base_commit": {"sha": base}}

    @property
    def operations(self):
        return MergeOperationStore(self.path / "operations.db")

    def policy(self):
        return ProductMergePolicy(self.verifier(), self.operations)

    def send(self):
        self.operations.get_or_create(OP, expected_head_sha=self.head, merge_method="squash", approval_credential_role="reviewer", reviewer_identity="reviewer[bot]", needs_approval=False)
        return attempt_merge(self.operations, "controller", OP, attempt_scope=f"implementation:{self.contract.binding.binding_id}", attempt_authorizer=lambda op, generation, attempt: self.policy().authorize(op, generation, attempt, self.head))

    def integrate(self, base=None, tree_from=None):
        parent = base or self.base
        result = git(self.p, "commit-tree", git(self.p, "rev-parse", (tree_from or self.head) + "^{tree}"), "-p", parent, data="Native product integration")
        git(self.p, "update-ref", "refs/heads/main", result)
        self.github.pr.update(state="closed", merged=True, merge_commit_sha=result, merged_at="2026-01-15T08:00:00Z", updated_at="2026-01-15T08:00:00Z")
        self.github.pr["base"]["sha"] = result
        return result

    def lost_reply(self, owner, name, number, *, sha, merge_method):
        self.sends.append((f"{owner}/{name}", number, sha, merge_method))
        with pytest.raises(WorkConflict):
            self.work.cancel(PRODUCT, 17, "racing-cancel", "Cancellation during native send")
        self.integrate()
        raise TimeoutError("Successful response was lost")


def test_immediate_native_send_reconciles_its_ordered_delivery_after_lost_response(tmp_path, monkeypatch):
    env = Scenario(tmp_path, monkeypatch)
    env.policy().capture_approval(PRODUCT, 31, env.head)
    assert env.send().kind is AdapterOutcomeKind.INDETERMINATE
    assert env.sends == [(PRODUCT, 31, env.head, "squash")]
    assert env.work.work(PRODUCT, 17).reservation
    decision = env.policy().reconcile(PRODUCT, 31)
    assert decision.permitted_to_finalize and decision.status == "delivered"
    assert decision.decision.result_sha == env.github.pr["merge_commit_sha"]
    assert env.policy().reconcile(PRODUCT, 31) == decision
    assert len(env.sends) == 1


@pytest.mark.parametrize("fault", ["queued", "auto_merge", "foreign-closer", "foreign-title", "foreign-commit", "stale-routes", "missing-ci", "unavailable", "moved-head", "cancelled", "amended"])
def test_native_adapter_refuses_before_wire_for_ineligible_work(tmp_path, monkeypatch, fault):
    env = Scenario(tmp_path, monkeypatch)
    env.policy().capture_approval(PRODUCT, 31, env.head)
    if fault in {"queued", "auto_merge"}:
        env.routes = replace(env.routes, **{fault: True})
    elif fault == "foreign-closer":
        env.routes = replace(env.routes, closing_issues=(("another/product", 17),))
    elif fault == "foreign-title":
        env.github.pr["title"] = "A fix that also resolves other/product#17"
    elif fault == "foreign-commit":
        env.messages = ("Closes #17, and [#17](https://github.com/another/repo/issues/19)",)
    elif fault == "stale-routes":
        env.routes = replace(env.routes, head_sha=env.base)
    elif fault == "missing-ci":
        env.github.empty = True
    elif fault == "unavailable":
        env.github.get_pr_merge_routes_strict = lambda *_: (_ for _ in ()).throw(TimeoutError("Native routes are unavailable"))
    elif fault == "moved-head":
        env.github.pr["head"]["sha"] = env.base
    elif fault == "cancelled":
        env.work.cancel(PRODUCT, 17, "cancel", "Owner withdrew this work")
    else:
        env.adopt("amended", 72)
    with pytest.raises((ValueError, TimeoutError)):
        env.send()
    assert env.sends == [] and env.work.work(PRODUCT, 17).reservation is None
    assert env.operations.get(OP).effect(EffectName.MERGE).state.value == "confirmed_unsent"


def test_external_native_result_uses_retained_matching_approval_without_controller_attempt(tmp_path, monkeypatch):
    env = Scenario(tmp_path, monkeypatch)
    env.policy().capture_approval(PRODUCT, 31, env.head)
    result = env.integrate()
    later = git(env.p, "commit-tree", git(env.p, "rev-parse", result + "^{tree}"), "-p", result, data="Unrelated product work")
    git(env.p, "update-ref", "refs/heads/main", later)
    env.github.pr["base"]["sha"] = later
    decision = env.policy().reconcile(PRODUCT, 31)
    assert decision.status == "delivered", decision.reason
    assert decision.decision.request_id.startswith("external-merge:") and decision.decision.result_sha == result
    assert env.policy().reconcile(PRODUCT, 31) == decision
    assert not env.operations.get(OP) and not env.sends


@pytest.mark.parametrize("fault", ["no-prior-approval", "different-head", "changed-review", "later-activity", "changed-generation", "cancelled", "different-base", "different-tree", "unmerged", "unavailable"])
def test_unverified_external_outcome_never_releases_delivery(tmp_path, monkeypatch, fault):
    env = Scenario(tmp_path, monkeypatch)
    if fault != "no-prior-approval":
        env.policy().capture_approval(PRODUCT, 31, env.head)
    if fault == "changed-generation":
        env.adopt("amended", 72)
    elif fault == "cancelled":
        env.work.cancel(PRODUCT, 17, "cancel", "An accepted prior cancellation")
    env.integrate(base=env.head if fault == "different-base" else None, tree_from=env.base if fault == "different-tree" else None)
    if fault == "different-head":
        env.github.pr["head"]["sha"] = env.base
    elif fault == "changed-review":
        env.github.request_changes = True
    elif fault == "later-activity":
        env.github.pr["updated_at"] = "2026-01-16T08:00:00Z"
    elif fault == "unmerged":
        env.github.pr["merged"] = False
    elif fault == "unavailable":
        monkeypatch.setattr(env.github, "get_pull_request_metadata_strict", lambda *_: (_ for _ in ()).throw(TimeoutError("Offline")))
    outcome = env.policy().reconcile(PRODUCT, 31)
    assert not outcome.permitted_to_finalize and outcome.status in {"pending", "conflict"}
    decision = env.work.work(PRODUCT, 17).terminal
    assert decision is None or decision.kind == "cancelled"
    assert not env.operations.get(OP) and not env.sends


@pytest.mark.parametrize("has_reservation", [False, True])
def test_recovered_interruption_before_work_claim_is_fenced_and_retryable(tmp_path, monkeypatch, has_reservation):
    env = Scenario(tmp_path, monkeypatch)
    policy = env.policy()
    scope = policy.capture_approval(PRODUCT, 31, env.head)
    store = env.operations
    store.get_or_create(OP, expected_head_sha=env.head, merge_method="squash", approval_credential_role="reviewer", reviewer_identity="reviewer[bot]", needs_approval=False)
    attempt = store.reserve_attempt(OP, EffectName.MERGE, attempt_scope=scope)
    request = policy._request(OP, attempt.generation, attempt.attempt_id)
    approval = env.work.merge_approval(PRODUCT, 31)
    if has_reservation:
        final = policy._finalizer().reserve(request, approval.target.verification_id)
    # A live sender could still deliver and must not be retired on observation alone.
    policy.reconcile(PRODUCT, 31)
    assert store.get(OP).effect(EffectName.MERGE).state.value == "running"
    store.recover_after_restart()
    old = store.get_attempt(OP, EffectName.MERGE, attempt.generation, attempt.attempt_id)
    assert old.outcome in {"reserved", "reopen_delivery_unknown"} and old.attempt_scope == scope
    assert env.policy().reconcile(PRODUCT, 31).open_for_attempt
    assert store.get(OP).effect(EffectName.MERGE).state.value == "confirmed_unsent"
    assert env.work.work(PRODUCT, 17).reservation is None
    if has_reservation:
        with pytest.raises(WorkConflict):
            policy._finalizer().claim_merge(request, final.token, OP, attempt.generation, attempt.attempt_id)
    else:
        with pytest.raises(WorkConflict):
            policy._finalizer().reserve(request, approval.target.verification_id)
    assert not env.sends
    assert env.send().kind is AdapterOutcomeKind.INDETERMINATE
    assert env.policy().reconcile(PRODUCT, 31).status == "delivered"


def test_unscoped_or_already_claimed_interrupted_attempt_remains_ambiguous(tmp_path, monkeypatch):
    env = Scenario(tmp_path, monkeypatch)
    policy = env.policy()
    policy.capture_approval(PRODUCT, 31, env.head)
    store = env.operations
    store.get_or_create(OP, expected_head_sha=env.head, merge_method="squash", approval_credential_role="reviewer", reviewer_identity="reviewer[bot]", needs_approval=False)
    attempt = store.reserve_attempt(OP, EffectName.MERGE)
    with pytest.raises(WorkConflict):
        policy.authorize(OP, attempt.generation, attempt.attempt_id, env.head)
    store.recover_after_restart()
    assert not env.policy().reconcile(PRODUCT, 31).open_for_attempt
    assert store.get(OP).effect(EffectName.MERGE).state.value == "delivery_unknown"
    assert env.work.work(PRODUCT, 17).terminal is None and not env.sends


def test_restart_racing_an_old_sender_cannot_revoke_a_possible_send_as_unsent(tmp_path, monkeypatch):
    env = Scenario(tmp_path, monkeypatch)
    entered, resume = Event(), Event()
    method = WorkStateStore.mark_possible

    def pause_before_claim(self, *args, **kwargs):
        entered.set()
        assert resume.wait(15)
        return method(self, *args, **kwargs)

    monkeypatch.setattr(WorkStateStore, "mark_possible", pause_before_claim)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(env.send)
        try:
            assert entered.wait(15)
            env.operations.recover_after_restart()
            assert env.policy().reconcile(PRODUCT, 31).open_for_attempt
            assert env.work.work(PRODUCT, 17).reservation is None
        finally:
            resume.set()
        with pytest.raises(WorkConflict):
            future.result(timeout=15)
    assert not env.sends and env.work.work(PRODUCT, 17).terminal is None


@pytest.mark.parametrize("purpose", [WorkflowPrPurpose.IMPLEMENTATION, WorkflowPrPurpose.SPECIFICATION, WorkflowPrPurpose.CANCELLATION_CLEANUP])
def test_pending_roles_cannot_fall_back_on_missing_or_case_variant_native_coordinates(tmp_path, purpose):
    repo = PRODUCT if purpose == WorkflowPrPurpose.IMPLEMENTATION else SPEC
    branch = "Main" if purpose == WorkflowPrPurpose.IMPLEMENTATION else "Planned"
    ledger = WorkflowPrBindingRepository(repo, tmp_path / "roles.json", tmp_path / "claims.json")
    ledger.reserve(target_branch=branch, head_repository=repo, head_ref="Candidate", purpose=purpose, members=(17,), publication_attempt="creating", implementation_repository=PRODUCT, specification_repository=SPEC, specification_branch="Planned")
    pr = {"number": 11, "base": {"repo": {"full_name": repo.upper()}, "ref": branch}, "head": {"repo": {"full_name": repo.upper()}, "ref": "Candidate"}}
    contracts = ManagedImplementationContracts(SimpleNamespace(get_pull_request_metadata_strict=lambda *_: pr), work=WorkStateStore(tmp_path / "work.db"), ledger_for=lambda _: ledger)
    with pytest.raises(ManagedContractUnavailable, match="pending publication role"):
        contracts.product_role(repo, 11)
    for obj, key in [(pr["base"], "ref"), (pr["head"], "ref"), (pr["head"]["repo"], "full_name")]:
        saved = obj[key]
        obj[key] = ""
        with pytest.raises(ManagedContractUnavailable, match="missing or ambiguous"):
            contracts.product_role(repo, 11)
        obj[key] = saved
    pr["head"]["ref"] = "candidate"
    assert contracts.product_role(repo, 11) is None
