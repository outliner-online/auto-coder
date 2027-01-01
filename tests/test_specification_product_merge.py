"""Exercise the native last-mile callback and external delivery against real P/S Git histories."""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.entity_invalidation import EXTERNAL_MERGE_APPROVAL_WAIT, EntityIdentity
from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts
from auto_coder.merge_operation_adapter import AdapterOutcomeKind, attempt_merge
from auto_coder.merge_operation_state import EffectName, MergeOperationIdentity, MergeOperationStore
from auto_coder.specification_product_merge import ProductMergePolicy
from auto_coder.specification_work_state import WorkConflict, WorkStateStore
from auto_coder.util.gh_cache import GitHubClient, PullRequestMergeRoutes
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_closed_product_invalidation import consume_invalidations, forbidden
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


def test_retained_delivery_requires_exact_current_native_merge_after_restart(tmp_path, monkeypatch):
    env = Scenario(tmp_path, monkeypatch)
    attempt = env.contract.binding.publication_attempt
    env.policy().capture_approval(PRODUCT, 31, env.head)
    assert env.send().kind is AdapterOutcomeKind.INDETERMINATE
    assert env.policy().verified_retained_delivery(PRODUCT, 31, expected_head=env.head, publication_attempt=attempt) is None
    outcome = env.policy().reconcile(PRODUCT, 31)
    assert outcome.status == "delivered"
    reopened = env.policy()

    from auto_coder.opensandbox_session_binding import RepairPublication

    repair = RepairPublication(PRODUCT, 31, "issue-17-attempt-1", "a" * 64, "11111111-1111-4111-8111-111111111111", env.base, env.head)

    def verified(head=repair.resulting_head, publication=attempt):
        return reopened.verified_retained_delivery(PRODUCT, 31, expected_head=head, publication_attempt=publication)

    assert verified() == outcome.decision
    from auto_coder.local_job_handoff import LocalJobKind
    from auto_coder.managed_work_settlement import ManagedWorkSettlementService
    from auto_coder.opensandbox_issue import OPENSANDBOX_PROVIDER, _Broker

    controls = []
    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SESSION_PR", f"{PRODUCT}#31")
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_ISSUE", f"{PRODUCT}#17")
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SESSION_ISSUE", f"{PRODUCT}#17")
    monkeypatch.setattr("auto_coder.specification_product_merge.product_merge_policy", lambda _: reopened)
    job = SimpleNamespace(job_id=attempt, execution_incarnation="execution", kind=LocalJobKind.ISSUE_IMPLEMENTATION, backend_name=OPENSANDBOX_PROVIDER, repository=PRODUCT, target_number=17, opensandbox_route="")
    monkeypatch.setattr("auto_coder.local_job_handoff.default_local_job_db_path", lambda: Path(__file__))
    monkeypatch.setattr("auto_coder.opensandbox_issue.opensandbox_issue_owner", lambda record: record == job)
    monkeypatch.setattr("auto_coder.local_job_handoff.LocalJobStore", lambda: SimpleNamespace(get=lambda _: job, issue_publications=lambda *_: (job,), get_effect_strict=lambda *_: SimpleNamespace(state="completed")))
    rejected = True

    def authorize(proof):
        if rejected:
            raise RuntimeError("Broker unavailable before durable acceptance")
        controls.append(proof)

    monkeypatch.setattr(_Broker, "configured", classmethod(lambda _: SimpleNamespace(authorize_merge_cleanup=authorize)))
    store = SimpleNamespace(work=env.work, by_work=lambda *_: None)
    cleanup = SimpleNamespace(store=store, advance=lambda *_: (_ for _ in ()).throw(RuntimeError("fixture cleanup disabled")))
    monkeypatch.setattr(ManagedWorkSettlementService, "_projector", lambda *_: (_ for _ in ()).throw(RuntimeError("fixture projection disabled")))
    ManagedWorkSettlementService(env.github, cleanup=cleanup).advance(PRODUCT, 17)
    assert not controls
    rejected = False
    # The startup sweep enumerates terminal work and calls advance on a fresh service.
    for item in env.work.terminal_work(PRODUCT):
        ManagedWorkSettlementService(env.github, cleanup=cleanup).advance(PRODUCT, item.issue_number)
    assert controls == [dict(repository=PRODUCT, pr=31, publication_attempt=attempt, head=env.head, merge=outcome.decision.result_sha)]
    assert verified(publication="another-job") is None
    assert verified(head=env.base) is None
    original = dict(env.github.pr)
    for drift in ({"merged": False}, {"state": "open"}, {"merge_commit_sha": env.base}, {"head": {**original["head"], "sha": env.base}}, {"number": 32}):
        env.github.pr.update({**original, **drift})
        assert verified() is None
        ManagedWorkSettlementService(env.github, cleanup=cleanup).advance(PRODUCT, 17)
        assert len(controls) == 1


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


@pytest.mark.parametrize("signal", ["local", "review", "different-head", "external"])
def test_durable_consumer_reevaluates_later_attributable_approval(tmp_path, monkeypatch, signal):
    env = Scenario(tmp_path, monkeypatch)
    # Produce real approved open-PR evidence, then model its delayed availability.
    env.policy().capture_approval(PRODUCT, 31, env.head)
    approval = env.work.merge_approval(PRODUCT, 31)
    with sqlite3.connect(env.work.path) as db:
        db.execute("DELETE FROM product_merge_approvals")
    result = env.integrate()
    if signal != "external":
        merged_at = env.github.pr.pop("merged_at")
    clock = [1800000000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "queue.db"))
    monkeypatch.setattr("auto_coder.specification_product_merge.product_merge_policy", lambda *_args, **_kwargs: env.policy())
    settlements = []
    monkeypatch.setattr("auto_coder.managed_work_settlement.reconcile_managed_delivery", lambda _github, decision: settlements.append(decision))
    reads = []
    client = GitHubClient("isolated-fixture-token")
    original = env.github.get_pull_request_metadata_strict

    def wire(_transport, request):
        assert (request.method, request.url.host, request.url.path) == ("GET", "api.github.com", f"/repos/{PRODUCT}/pulls/31")
        assert request.headers["Authorization"] == "Bearer isolated-fixture-token"
        reads.append(clock[0])
        # Change the reported head between the strict refresh and the policy read.
        # A stable final head may legitimately differ from an earlier approval.
        if signal == "different-head" and len(reads) == 3:
            env.github.pr["head"]["sha"] = env.base
        return httpx.Response(200, json=env.github.pr, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", wire)
    env.github.get_pull_request_metadata_strict = lambda repo, number: client.get_pull_request_metadata_strict(repo, number) if repo == PRODUCT else original(repo, number)
    env.github.get_pr_details = client.get_pr_details

    def engine():
        current = AutomationEngine(env.github, AutomationConfig())
        current._is_pr_author_allowed = lambda _: True
        current._process_single_candidate = forbidden
        current._schedule_pr_owner_reclamation = forbidden
        current.invalidations.recover(PRODUCT)
        return current

    current = engine()
    identity = EntityIdentity(PRODUCT, "pr", 31)
    if signal == "external":
        current._schedule_pr_owner_reclamation = lambda *_: None
    current.invalidations.invalidate(identity, "merged-31")
    consume_invalidations(current, PRODUCT)
    if signal == "external":
        decision = WorkStateStore(env.work.path).work(PRODUCT, 17).terminal
        assert decision.kind == "delivered" and decision.result_sha == result
        assert decision.request_id.startswith("external-delivery:")
        assert current.invalidations.pending_count(PRODUCT) == 0
        current = engine()
        current._schedule_pr_owner_reclamation = lambda *_: None
        current.invalidations.invalidate(identity, "duplicate-31")
        consume_invalidations(current, PRODUCT)
        assert env.work.work(PRODUCT, 17).terminal == decision
        assert env.work.merge_approval(PRODUCT, 31) is None
        assert settlements and all(item == decision for item in settlements)
        assert env.sends == [] and env.operations.get(OP) is None
        return
    env.github.pr["merged_at"] = merged_at
    assert reads == [clock[0]]
    assert current.invalidations.get_deferred(identity).reason == EXTERNAL_MERGE_APPROVAL_WAIT
    assert env.work.work(PRODUCT, 17).terminal is None
    assert settlements == [] and env.sends == []
    # Restore the actual retained producer record, never synthesize an approval.
    WorkStateStore(env.work.path).retain_merge_approval(approval)
    clock[0] += 10
    current = engine()
    current._schedule_pr_owner_reclamation = lambda *_: None
    if signal == "review":
        assert current.invalidations.invalidate(identity, "review-observed-31", "pull_request_review", "submitted")
    consume_invalidations(current, PRODUCT)
    decision = env.work.work(PRODUCT, 17).terminal
    if signal == "different-head":
        assert reads[1:] == [clock[0]] * 2
        assert decision is None and settlements == [] and env.sends == []
        assert current.invalidations.get_deferred(identity).retry_not_before == clock[0] + 60
        return
    assert decision.kind == "delivered" and decision.result_sha == result
    # Strict refresh, policy and both product identity reads. No open-PR review replay.
    assert reads[1:] == [clock[0]] * 4
    assert current.invalidations.pending_count(PRODUCT) == 0
    assert settlements and all(item == decision for item in settlements)
    assert env.sends == [] and env.operations.get(OP) is None


@pytest.mark.parametrize("fault", ["missing-association", "different-head", "changed-review", "later-activity", "changed-generation", "cancelled", "different-base", "different-tree", "unmerged", "unavailable"])
def test_unverified_external_outcome_never_releases_delivery(tmp_path, monkeypatch, fault):
    env = Scenario(tmp_path, monkeypatch)
    if fault == "missing-association":
        (env.path / "verification.db").unlink()
    else:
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


@pytest.mark.parametrize("outcome", ["rejected", "unsent", "unknown"])
def test_worker_reconciles_previous_claim_before_external_delivery(tmp_path, monkeypatch, outcome):
    env = Scenario(tmp_path, monkeypatch)
    policy = env.policy()
    scope = policy.capture_approval(PRODUCT, 31, env.head)
    store = env.operations
    store.get_or_create(OP, expected_head_sha=env.head, merge_method="squash", approval_credential_role="reviewer", reviewer_identity="reviewer[bot]", needs_approval=False)
    attempt = store.reserve_attempt(OP, EffectName.MERGE, attempt_scope=scope)
    assert attempt.granted
    policy.authorize(OP, attempt.generation, attempt.attempt_id, env.head)
    approval = env.work.merge_approval(PRODUCT, 31)
    request = policy._request(OP, attempt.generation, attempt.attempt_id)
    assert env.work.final(request).state == "possible"
    finish = {"rejected": store.record_confirmed_rejected, "unsent": store.record_confirmed_unsent, "unknown": store.record_delivery_unknown}[outcome]
    assert finish(OP, EffectName.MERGE, attempt.attempt_id, attempt.generation)
    prior = store.get_attempt(OP, EffectName.MERGE, attempt.generation, attempt.attempt_id)
    env.head = git(env.p, "commit-tree", git(env.p, "rev-parse", env.head + "^{tree}"), "-p", env.head, data="Later revision")
    env.github.pr["head"]["sha"] = env.head
    result = env.integrate()
    env.github.get_pr_details = lambda pr: pr
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "queue.db"))
    monkeypatch.setattr("auto_coder.specification_product_merge.product_merge_policy", lambda *_args, **_kwargs: env.policy())
    settlements = []
    monkeypatch.setattr("auto_coder.managed_work_settlement.reconcile_managed_delivery", lambda _, decision: settlements.append(decision))
    engine = AutomationEngine(env.github, AutomationConfig())
    engine._is_pr_author_allowed = lambda _: True
    engine._process_single_candidate = forbidden
    engine._schedule_pr_owner_reclamation = lambda *_: None
    engine.invalidations.invalidate(EntityIdentity(PRODUCT, "pr", 31), "external-after-claim")
    consume_invalidations(engine, PRODUCT)
    work = env.work.work(PRODUCT, 17)
    assert env.work.merge_approval(PRODUCT, 31) == approval and not env.sends
    assert store.get_attempt(OP, EffectName.MERGE, attempt.generation, attempt.attempt_id) == prior
    if outcome == "unknown":
        assert work.reservation == request and work.terminal is None and not settlements
        assert env.work.final(request).state == "possible"
    else:
        assert env.work.final(request).state == "released" and work.reservation is None
        assert work.terminal and work.terminal.target.sha == env.head and work.terminal.result_sha == result
        assert settlements == [work.terminal] and work.terminal.request_id.startswith("external-delivery:")
