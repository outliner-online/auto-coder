"""Issue #3187: ordinary durable closure consumption, with real policy and stores."""

import asyncio
import copy
import sqlite3
import time

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.dashboard_detail import evidence_rows
from auto_coder.entity_invalidation import EntityIdentity
from auto_coder.execution_trace import TraceCollector, get_trace_collector
from auto_coder.implementation_reclamation_scheduler import ReclamationObligationStore, run_due_reclamation_checks
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.merge_operation_state import EffectName, MergeOperationIdentity, MergeOperationStore
from auto_coder.specification_product_merge import ProductMergePolicy
from auto_coder.specification_product_verification import ProductVerificationService
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_specification_work_state import HEAD, PRODUCT, SPEC, seed


class Native:
    """Strict read-only native API; unexpected operations fail rather than hit GitHub."""

    def __init__(self):
        self.reads = []
        self.unavailable = False
        self.prs = {
            n: {
                "number": n,
                "title": "Product",
                "body": "Closes #17",
                "state": "closed" if n == 31 else "open",
                "merged": False,
                "user": {"login": "owner", "id": 1},
                "head": {"sha": HEAD, "ref": f"product-{n}", "repo": {"full_name": PRODUCT}},
                "base": {"ref": "main", "repo": {"full_name": PRODUCT}},
            }
            for n in (31, 32)
        }

    def get_pull_request_metadata_strict(self, repo, number):
        assert repo == PRODUCT
        self.reads.append(number)
        if self.unavailable:
            raise TimeoutError("Native evidence unavailable")
        return copy.deepcopy(self.prs[number])

    def get_pr_details(self, pr):
        return pr

    def get_connected_prs(self, repo, number, *, strict=False):
        assert (repo, number) == (PRODUCT, 17)
        return [31, 32]

    def get_open_pull_requests_strict(self, repo):
        assert repo == PRODUCT
        return [copy.deepcopy(pr) for pr in self.prs.values() if pr["state"] == "open"]

    def get_issue_strict(self, repo, number):
        assert (repo, number) == (PRODUCT, 17)
        return {"number": 17, "state": "open"}


def forbidden(*args, **kwargs):
    raise AssertionError("Closure must not execute or settle work")


class Scenario:
    def __init__(self, path, monkeypatch):
        monkeypatch.setattr(TraceCollector, "_instance", None)
        monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(path / "queue.db"))
        self.path = path
        self.unsafe_calls = []

        def reject_execution(*args, **kwargs):
            self.unsafe_calls.append((args, kwargs))
            forbidden(*args, **kwargs)

        self.reject_execution = reject_execution
        self.native = Native()
        self.work = WorkStateStore(path / "work.db")
        seed(self.work, 17)
        self.ledger = WorkflowPrBindingRepository(PRODUCT, path / "roles.json", path / "claims.json")
        for number in (31,):
            result = self.ledger.reserve(
                target_branch="main", head_repository=PRODUCT, head_ref=f"product-{number}", purpose=WorkflowPrPurpose.IMPLEMENTATION, members=(17,), publication_attempt=f"publish-{number}", implementation_repository=PRODUCT, specification_repository=SPEC, specification_branch="plans"
            )
            self.ledger.confirm(result.binding.binding_id, number, repository=PRODUCT, target_branch="main", head_repository=PRODUCT, head_ref=f"product-{number}")
        self.operations = MergeOperationStore(path / "merges.db")
        contracts = ManagedImplementationContracts(self.native, work=self.work, ledger_for=lambda _: self.ledger)
        # Persist the role before taking the unchanged-work snapshot.
        contracts.product_role(PRODUCT, 31)
        self.policy = ProductMergePolicy(ProductVerificationService(self.native, contracts, path=path / "verification.db", reviewer=reject_execution), self.operations)
        monkeypatch.setattr("auto_coder.specification_product_merge.product_merge_policy", lambda *_args, **_kwargs: self.policy)
        monkeypatch.setattr("auto_coder.managed_work_settlement.reconcile_managed_delivery", reject_execution)
        self.slots = ImplementationSlotRepository(PRODUCT, 2, path / "slots.json")
        self.owner = ImplementationOwner("issue", 17)
        assert self.slots.reserve(self.owner, implementation_pr=31)
        assert self.slots.record_implementation_pr(self.owner, 32)
        self.before = self.work.work(PRODUCT, 17)
        self.history = self.work.history(PRODUCT, 17)
        self.engine = self.restart()
        for number in (31, 32):
            assert self.engine.invalidations.ensure_ci_watch(PRODUCT, number, HEAD, now=time.time() + 10000)
        self.identity = EntityIdentity(PRODUCT, "pr", 31)
        self.engine.invalidations.invalidate(self.identity, delivery_id="closed-31")

    def restart(self):
        engine = AutomationEngine(self.native, AutomationConfig())
        engine.implementation_slots = self.slots
        engine._is_pr_author_allowed = lambda _: True
        engine._process_single_candidate = self.reject_execution
        engine.invalidations.recover(PRODUCT)
        return engine

    def consume(self):
        async def run():
            await self.engine._enqueue_pending_invalidations(PRODUCT)
            worker = asyncio.create_task(self.engine._worker_loop(PRODUCT, 0))
            try:
                await asyncio.wait_for(self.engine.queue.join(), 5)
                await asyncio.sleep(0.02)
            finally:
                self.engine.request_graceful_shutdown("test completed")
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

        asyncio.run(run())

    def watches(self):
        with sqlite3.connect(self.path / "queue.db") as db:
            return db.execute("SELECT pr_number, active FROM ci_watches ORDER BY pr_number").fetchall()

    def unchanged_work(self):
        assert self.unsafe_calls == []
        assert WorkStateStore(self.work.path).work(PRODUCT, 17) == self.before
        assert self.work.history(PRODUCT, 17) == self.history
        assert self.slots.active_owners() == (self.owner,)
        assert self.slots.active_execution_ids(self.owner) == ()


def test_confirmed_close_consumed_once_across_restart_with_active_sibling(tmp_path, monkeypatch):
    env = Scenario(tmp_path, monkeypatch)
    assert env.policy.reconcile(PRODUCT, 31).closed_without_delivery
    assert env.engine._reconcile_closed_product_merge(PRODUCT, 31) is False
    assert env.engine._reconcile_terminal_pr_resumption(PRODUCT, env.native.prs[31]) is False
    assert env.watches() == [(31, 1), (32, 1)]
    env.consume()
    assert (env.engine.invalidations.pending_count(PRODUCT), env.watches(), env.engine.invalidations.get_deferred(env.identity) is None) == (0, [(31, 0), (32, 1)], True)
    assert env.operations.get(MergeOperationIdentity("https://api.github.com", PRODUCT, 31)) is None
    obligations = ReclamationObligationStore.for_slots(env.slots).all()
    assert len(obligations) == 1 and obligations[0].owner == env.owner
    assert run_due_reclamation_checks(env.slots, github_client=env.native, now=time.time() + 1, routing=env.engine.issue_stage_routing) == 0
    env.unchanged_work()
    events = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="pr", item_number=31).events
    terminal = [e for e in events if e.stage_id == "pr.closed-nondelivery" and e.kind == "stage-result"]
    assert len(terminal) == 1 and terminal[0].outcome == "completed"
    assert terminal[0].facts["work_settled"] is False
    rows = evidence_rows(terminal)
    assert len(rows) == 1 and "work_settled" in rows[0]["facts"]
    assert not any(e.stage_id == "pr.merge-delivery" and e.outcome == "completed" for e in events)
    reads = list(env.native.reads)
    env.engine = env.restart()
    assert env.engine.invalidations.promote_due_ci_watches(PRODUCT, now=time.time() + 301) == 0
    env.consume()
    assert env.native.reads == reads
    assert env.watches() == [(31, 0), (32, 1)]
    env.unchanged_work()
    # The sibling keeps its own independent recovery obligation.
    assert env.engine.invalidations.promote_due_ci_watches(PRODUCT, now=time.time() + 11000) == 1
    claim = env.engine.invalidations.claim(PRODUCT)
    assert claim.identity == EntityIdentity(PRODUCT, "pr", 32)


@pytest.mark.parametrize("control", ["running", "unknown", "unavailable", "external", "hold", "reopened"])
def test_uncertain_or_ineligible_closure_still_defers(tmp_path, monkeypatch, control):
    env = Scenario(tmp_path, monkeypatch)
    identity = MergeOperationIdentity("https://api.github.com", PRODUCT, 31)
    if control in {"running", "unknown"}:
        env.operations.get_or_create(identity, expected_head_sha=HEAD, merge_method="squash", approval_credential_role="role", reviewer_identity="", needs_approval=False)
        env.operations.reserve_attempt(identity, EffectName.MERGE)
        if control == "unknown":
            env.operations.recover_after_restart()
    elif control == "external":
        env.native.prs[31].update(merged=True, merge_commit_sha="b" * 40)
    elif control == "hold":
        from tests.test_specification_work_state import binding, register

        register(env.work, binding("amendment", (17,)))
        env.before = env.work.work(PRODUCT, 17)
    elif control == "reopened":
        # First strict consumer read sees closed; the policy's newer read sees open.
        original = env.native.get_pull_request_metadata_strict

        def reopen(repo, number):
            result = original(repo, number)
            env.native.prs[31]["state"] = "open"
            return result

        env.native.get_pull_request_metadata_strict = reopen
    else:
        # First refresh succeeds; authoritative policy evidence is then unavailable.
        original = env.native.get_pull_request_metadata_strict

        def lose_evidence(repo, number):
            result = original(repo, number)
            env.native.unavailable = True
            return result

        env.native.get_pull_request_metadata_strict = lose_evidence
    operation = env.operations.get(identity)
    env.consume()
    deferred = env.engine.invalidations.get_deferred(env.identity)
    assert deferred is not None and deferred.generation == 1
    assert deferred.retry_not_before > time.time() + 50
    assert env.watches() == [(31, 1), (32, 1)]
    assert env.operations.get(identity) == operation
    env.engine = env.restart()
    assert env.engine.invalidations.claim(PRODUCT) is None
    env.unchanged_work()


def test_watch_retirement_failure_keeps_generation_retryable(tmp_path, monkeypatch):
    env = Scenario(tmp_path, monkeypatch)

    def fail_retirement(*_args):
        raise OSError("Cannot persist watch retirement")

    monkeypatch.setattr(env.engine.invalidations, "retire_ci_watches", fail_retirement)
    env.consume()
    assert env.engine.invalidations.pending_count(PRODUCT) == 1
    assert env.engine.invalidations.get_deferred(env.identity) is not None
    assert env.watches() == [(31, 1), (32, 1)]
    env.engine = env.restart()
    assert env.engine.invalidations.pending_count(PRODUCT) == 1
    retry_at = env.engine.invalidations.get_deferred(env.identity).retry_not_before
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: retry_at + 1)
    env.consume()
    assert env.engine.invalidations.pending_count(PRODUCT) == 0
    assert env.watches() == [(31, 0), (32, 1)]
    env.unchanged_work()


def test_new_generation_and_reopening_survive_terminal_completion(tmp_path, monkeypatch):
    env = Scenario(tmp_path, monkeypatch)
    retire = env.engine.invalidations.retire_ci_watches

    def newer_generation(*args, **kwargs):
        env.engine.invalidations.invalidate(env.identity, delivery_id="reopened-31")
        env.native.prs[31]["state"] = "open"
        retire(*args, **kwargs)
        env.engine.request_graceful_shutdown("restart before newer generation")

    monkeypatch.setattr(env.engine.invalidations, "retire_ci_watches", newer_generation)
    env.consume()
    assert env.engine.invalidations.pending_count(PRODUCT) == 1
    assert env.watches() == [(31, 0), (32, 1)]
    with sqlite3.connect(env.path / "queue.db") as db:
        assert db.execute("SELECT generation FROM entity_invalidations WHERE entity_number=31").fetchone() == (2,)
    env.engine = env.restart()
    # Normal reopened refresh restores watch history even if author admission refuses.
    env.engine._is_pr_author_allowed = lambda _: False
    env.consume()
    assert env.engine.invalidations.pending_count(PRODUCT) == 0
    assert env.watches() == [(31, 1), (32, 1)]
    env.unchanged_work()
