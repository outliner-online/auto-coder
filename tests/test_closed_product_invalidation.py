"""Issue #3187: ordinary durable closure consumption, with real policy and stores."""

import asyncio
import copy
import sqlite3
import time

import httpx
import pytest

from auto_coder.automation_config import AutomationConfig, CandidateProcessingResult, PRProcessingOutcome
from auto_coder.automation_engine import AutomationEngine
from auto_coder.dashboard_detail import evidence_rows
from auto_coder.entity_invalidation import EXTERNAL_MERGE_APPROVAL_WAIT, CIWebhookDelivery, DurableInvalidationQueue, EntityIdentity
from auto_coder.execution_trace import TraceCollector, get_trace_collector
from auto_coder.implementation_reclamation_scheduler import ReclamationObligationStore, run_due_reclamation_checks
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.merge_operation_state import EffectName, MergeOperationIdentity, MergeOperationStore
from auto_coder.specification_product_merge import ProductMergePendingCause, ProductMergePolicy
from auto_coder.specification_product_verification import ProductVerificationService
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.util.gh_cache import GitHubClient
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


def consume_invalidations(engine, repository, *, shutdown=True):
    async def run():
        await engine._enqueue_pending_invalidations(repository)
        worker = asyncio.create_task(engine._worker_loop(repository, 0))
        try:
            await asyncio.wait_for(engine.queue.join(), 5)
            await asyncio.sleep(0.02)
        finally:
            if shutdown:
                engine.request_graceful_shutdown("test completed")
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())


class Scenario:
    def __init__(self, path, monkeypatch, *, sibling_head=HEAD):
        monkeypatch.setattr(TraceCollector, "_instance", None)
        monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(path / "queue.db"))
        self.path = path
        self.unsafe_calls = []

        def reject_execution(*args, **kwargs):
            self.unsafe_calls.append((args, kwargs))
            forbidden(*args, **kwargs)

        self.reject_execution = reject_execution
        self.native = Native()
        self.native.prs[32]["head"]["sha"] = sibling_head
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
            assert self.engine.invalidations.ensure_ci_watch(PRODUCT, number, self.native.prs[number]["head"]["sha"], now=time.time() + 10000)
        self.identity = EntityIdentity(PRODUCT, "pr", 31)
        self.engine.invalidations.invalidate(self.identity, delivery_id="closed-31")

    def restart(self):
        engine = AutomationEngine(self.native, AutomationConfig())
        engine.implementation_slots = self.slots
        engine._is_pr_author_allowed = lambda _: True
        engine._process_single_candidate = self.reject_execution
        engine.invalidations.recover(PRODUCT)
        return engine

    def consume(self, *, shutdown=True):
        consume_invalidations(self.engine, PRODUCT, shutdown=shutdown)

    def strict_transport(self, monkeypatch):
        """Use the production authenticated strict reader and count physical GETs."""
        client = GitHubClient("isolated-fixture-token")

        def wire(_transport, request):
            assert request.method == "GET", "No native writes are allowed"
            assert request.headers["Authorization"] == "Bearer isolated-fixture-token"
            assert request.url.host == "api.github.com"
            number = int(request.url.path.rsplit("/", 1)[1])
            assert request.url.path == f"/repos/{PRODUCT}/pulls/{number}"
            self.native.reads.append(number)
            return httpx.Response(200, json=self.native.prs[number], request=request)

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", wire)
        self.native.get_pull_request_metadata_strict = client.get_pull_request_metadata_strict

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
    assert (env.policy.reconcile(PRODUCT, 31).pending_cause is ProductMergePendingCause.MISSING_RETAINED_APPROVAL) == (control == "external")
    if control == "external":
        assert deferred.retry_not_before > time.time() + 290
    else:
        assert deferred.retry_not_before < time.time() + 61
    assert env.watches() == [(31, 1), (32, 1)]
    assert env.operations.get(identity) == operation
    env.engine = env.restart()
    assert env.engine.invalidations.claim(PRODUCT) is None
    env.unchanged_work()


@pytest.mark.parametrize("reason", [EXTERNAL_MERGE_APPROVAL_WAIT, "request_in_flight"])
def test_ci_event_and_duplicates_preserve_independent_retry_guards(tmp_path, monkeypatch, reason):
    clock = [100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    queue = DurableInvalidationQueue(tmp_path / "queue.db")
    identity = EntityIdentity(PRODUCT, "pr", 31)
    queue.invalidate(identity)
    claim = queue.claim(PRODUCT)
    assert queue.begin_processing(claim)
    queue.defer(claim, reason, 400.0)
    event = CIWebhookDelivery(PRODUCT, "ci-31", "workflow_run", "completed", (31,), HEAD)
    assert queue.accept_ci_delivery(event)
    clock[0] = 102.0
    assert queue.promote_due_ci(PRODUCT) == 1
    if reason == EXTERNAL_MERGE_APPROVAL_WAIT:
        assert queue.get_deferred(identity) is None
        claim = queue.claim(PRODUCT)
        assert queue.begin_processing(claim)
        queue.defer(claim, reason, 402.0)
    assert queue.accept_ci_delivery(event) is False
    assert queue.invalidate(identity, "review-31", "pull_request_review", "submitted")
    if reason == EXTERNAL_MERGE_APPROVAL_WAIT:
        assert queue.get_deferred(identity) is None
        claim = queue.claim(PRODUCT)
        assert queue.begin_processing(claim)
        queue.defer(claim, reason, 402.0)
        assert queue.invalidate(identity, "review-31", "pull_request_review", "submitted") is False
    assert queue.get_deferred(identity).retry_not_before == (402.0 if reason == EXTERNAL_MERGE_APPROVAL_WAIT else 400.0)


@pytest.mark.parametrize("source", ["native", "unchanged", "unsupported", "other-target", "duplicate"])
def test_notification_during_old_reconciliation_only_releases_fresh_wait(tmp_path, monkeypatch, source):
    monkeypatch.setattr(time, "time", lambda: 100.0)
    queue = DurableInvalidationQueue(tmp_path / "queue.db")
    identity = EntityIdentity(PRODUCT, "pr", 31)
    queue.invalidate(identity)
    if source == "duplicate":
        assert queue.invalidate(identity, "fresh-review", "pull_request_review", "submitted")
    claim = queue.claim(PRODUCT)
    assert queue.begin_processing(claim)
    if source in {"native", "duplicate"}:
        assert queue.invalidate(identity, "fresh-review", "pull_request_review", "submitted") is (source == "native")
    elif source == "unsupported":
        queue.invalidate(identity, "poll-31", "poller", "observed")
    elif source == "other-target":
        queue.invalidate(EntityIdentity(PRODUCT, "pr", 32), "review-32", "pull_request_review", "submitted")
    else:
        queue.invalidate(identity)
    wait = queue.defer(claim, EXTERNAL_MERGE_APPROVAL_WAIT, 400.0)
    assert (wait.generation, wait.retry_not_before) == (1 if source in {"duplicate", "other-target"} else 2, 101.0 if source == "native" else 400.0)


@pytest.mark.parametrize("source", ["native", "operator", "ci", "duplicate", "unchanged"])
def test_processing_recheck_survives_shared_queue_connections_without_schema_change(tmp_path, monkeypatch, source):
    clock = [1800000000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    env = Scenario(tmp_path, monkeypatch, sibling_head="c" * 40)
    env.native.prs[31].update(merged=True, merge_commit_sha="b" * 40)
    producer = DurableInvalidationQueue(tmp_path / "queue.db")
    schema = producer._connection.execute("SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
    if source == "duplicate":
        assert producer.invalidate(env.identity, "review-31", "pull_request_review", "submitted")
    env.strict_transport(monkeypatch)
    original_wire = httpx.HTTPTransport.handle_request
    delivery_errors = []

    def wire(transport, request):
        response = original_wire(transport, request)
        if env.native.reads == [31] * 3:
            # Commit on another queue connection while the real consumer's
            # final authoritative read is still processing its old generation.
            if source in {"native", "duplicate"}:
                assert producer.invalidate(env.identity, "review-31", "pull_request_review", "submitted") is (source == "native")
            elif source == "operator":
                receipt, duplicate = producer.accept_management_reevaluation(
                    operation_id="explicit-31", repository=PRODUCT, channel="test", target=env.identity, requested_process_run_id="old", requested_deployment_generation="one", accepting_process_run_id="new", accepting_deployment_generation="one"
                )
                assert receipt.target_number == 31 and not duplicate
            elif source == "ci":
                try:
                    assert producer.accept_ci_delivery(CIWebhookDelivery(PRODUCT, "ci-31", "workflow_run", "completed", (31,), HEAD))
                    clock[0] += 2
                    assert producer.promote_due_ci(PRODUCT) == 1
                except Exception as exc:
                    delivery_errors.append(exc)
                    raise
            else:
                assert producer.invalidate(env.identity)
        return response

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", wire)
    env.consume()
    assert delivery_errors == []
    assert env.native.reads == [31] * 3
    fresh = source in {"native", "operator", "ci"}
    wait = producer.get_deferred(env.identity)
    assert (wait.generation, wait.reason, wait.retry_not_before) == (1 if source == "duplicate" else 2, EXTERNAL_MERGE_APPROVAL_WAIT, clock[0] + (1 if fresh else 300))
    assert env.watches() == [(31, 1), (32, 1)]
    assert env.engine.invalidations.pending_count(PRODUCT) == 1
    env.unchanged_work()
    # Restart before the wake, then prove the fresh marker is consumed exactly
    # once: the new unchanged read restores the ordinary passive 300s deadline.
    env.engine = env.restart()
    assert env.engine.invalidations.claim(PRODUCT) is None
    clock[0] = wait.retry_not_before
    env.consume()
    assert env.native.reads == [31] * 6
    assert env.engine.invalidations.get_deferred(env.identity).retry_not_before == clock[0] + 300
    assert producer._connection.execute("SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall() == schema
    env.unchanged_work()


@pytest.mark.parametrize("reason", ["request_in_flight", "operational_processing_failure"])
def test_processing_native_recheck_keeps_independent_retry_metadata(tmp_path, monkeypatch, reason):
    monkeypatch.setattr(time, "time", lambda: 100.0)
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    identity = EntityIdentity(PRODUCT, "pr", 31)
    queue.invalidate(identity)
    claim = queue.claim(PRODUCT)
    assert queue.begin_processing(claim)
    # An independent controller guard may be retained while work is active.
    with queue._connection:
        queue._connection.execute("UPDATE entity_invalidations SET retry_not_before=500, deferral_reason=?, deferral_api_origin='https://api.github.com'", (reason,))
    before = queue.get_deferred(identity)
    producer = DurableInvalidationQueue(path)
    producer.invalidate(identity, "new-review", "pull_request_review", "submitted")
    observed = queue.get_deferred(identity)
    assert (observed.reason, observed.retry_not_before, observed.api_origin) == (before.reason, before.retry_not_before, before.api_origin)
    assert queue.defer(claim, reason, 160.0, "https://api.github.com").retry_not_before == 500.0
    assert producer.claim(PRODUCT) is None


def test_processing_recheck_does_not_shorten_other_pending_outcome(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 100.0)
    queue = DurableInvalidationQueue(tmp_path / "queue.db")
    identity = EntityIdentity(PRODUCT, "pr", 31)
    queue.invalidate(identity)
    claim = queue.claim(PRODUCT)
    assert queue.begin_processing(claim)
    queue.invalidate(identity, "review-31", "pull_request_review", "submitted")
    wait = queue.defer(claim, "Awaiting attributable product integration", 160.0)
    assert (wait.generation, wait.retry_not_before, wait.reason) == (2, 160.0, "Awaiting attributable product integration")


def test_restart_before_passive_deferral_rereads_then_consumes_old_wake(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 100.0)
    path = tmp_path / "queue.db"
    queue = DurableInvalidationQueue(path)
    identity = EntityIdentity(PRODUCT, "pr", 31)
    queue.invalidate(identity)
    old_claim = queue.claim(PRODUCT)
    assert queue.begin_processing(old_claim)
    producer = DurableInvalidationQueue(path)
    assert producer.invalidate(identity, "review-31", "pull_request_review", "submitted")
    recovered = DurableInvalidationQueue(path)
    assert recovered.recover(PRODUCT) == [identity]
    fresh_claim = recovered.claim(PRODUCT)
    assert fresh_claim.generation == 2 and recovered.begin_processing(fresh_claim)
    # A restarted consumer now reads current evidence; the old native signal
    # must not shorten another passive wait after that fresh processing pass.
    wait = recovered.defer(fresh_claim, EXTERNAL_MERGE_APPROVAL_WAIT, 400.0)
    assert wait.retry_not_before == 400.0
    with pytest.raises(RuntimeError, match="claim is no longer current"):
        queue.defer(old_claim, EXTERNAL_MERGE_APPROVAL_WAIT, 400.0)
    assert producer.get_deferred(identity) == wait


@pytest.mark.parametrize("control", ["running", "unknown", "stale-target"])
def test_external_merge_with_other_uncertainty_keeps_ordinary_retry(tmp_path, monkeypatch, control):
    clock = [1800000000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    env = Scenario(tmp_path, monkeypatch)
    env.native.prs[31].update(merged=True, merge_commit_sha="b" * 40)
    identity = MergeOperationIdentity("https://api.github.com", PRODUCT, 31)
    if control == "stale-target":
        env.native.prs[31]["head"]["ref"] = "another-branch"
    else:
        env.operations.get_or_create(identity, expected_head_sha=HEAD, merge_method="squash", approval_credential_role="role", reviewer_identity="", needs_approval=False)
        env.operations.reserve_attempt(identity, EffectName.MERGE)
        if control == "unknown":
            env.operations.recover_after_restart()
    operation = env.operations.get(identity)
    env.strict_transport(monkeypatch)
    env.consume()
    wait = env.engine.invalidations.get_deferred(env.identity)
    assert (wait.reason, wait.retry_not_before) == ("Awaiting attributable product integration", clock[0] + 60)
    assert env.native.reads == [31, 31, 31]
    assert env.operations.get(identity) == operation
    assert env.watches() == [(31, 1), (32, 1)]
    env.unchanged_work()


@pytest.mark.parametrize(
    "revision, retry_seconds",
    [
        pytest.param({}, 60, id="missing"),
        pytest.param({"merge_commit_sha": None}, 60, id="null"),
        pytest.param({"merge_commit_sha": ""}, 60, id="empty"),
        pytest.param({"merge_commit_sha": "b" * 7}, 60, id="abbreviated"),
        pytest.param({"merge_commit_sha": "b" * 41}, 60, id="wrong-length"),
        pytest.param({"merge_commit_sha": "g" * 40}, 60, id="non-hex"),
        pytest.param({"merge_commit_sha": 123}, 60, id="non-string"),
        pytest.param({"merge_commit_sha": "b" * 40}, 300, id="valid-sha1"),
        pytest.param({"merge_commit_sha": "b" * 64}, 300, id="valid-sha256"),
    ],
)
def test_external_approval_wait_requires_valid_native_merge_revision(tmp_path, monkeypatch, revision, retry_seconds):
    clock = [1800000000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    env = Scenario(tmp_path, monkeypatch)
    env.native.prs[31].update(merged=True, **revision)
    env.strict_transport(monkeypatch)
    env.consume()
    wait = env.engine.invalidations.get_deferred(env.identity)
    reason = EXTERNAL_MERGE_APPROVAL_WAIT if retry_seconds == 300 else "Awaiting attributable product integration"
    assert (wait.reason, wait.retry_not_before) == (reason, clock[0] + retry_seconds)
    assert env.native.reads == [31] * 3
    assert env.engine.invalidations.pending_count(PRODUCT) == 1
    assert env.watches() == [(31, 1), (32, 1)]
    assert env.operations.get(MergeOperationIdentity("https://api.github.com", PRODUCT, 31)) is None
    assert ReclamationObligationStore.for_slots(env.slots).all() == ()
    env.unchanged_work()
    clock[0] += 60
    env.engine = env.restart()
    env.consume()
    # Incomplete revisions retain the ordinary wake, even across restart.
    assert env.native.reads == [31] * (6 if retry_seconds == 60 else 3)
    assert env.engine.invalidations.get_deferred(env.identity).retry_not_before == (clock[0] + 60 if retry_seconds == 60 else wait.retry_not_before)
    assert env.engine.invalidations.pending_count(PRODUCT) == 1
    assert env.watches() == [(31, 1), (32, 1)]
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


def test_external_merge_passive_reads_are_bounded_across_restart(tmp_path, monkeypatch):
    clock = [1800000000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    env = Scenario(tmp_path, monkeypatch)
    env.native.prs[31].update(merged=True, merge_commit_sha="b" * 40)
    env.strict_transport(monkeypatch)
    env.consume(shutdown=False)
    # Initial refresh and both existing reconciliation boundaries read strictly.
    assert env.native.reads == [31, 31, 31]
    wait = env.engine.invalidations.get_deferred(env.identity)
    assert (wait.reason, wait.retry_not_before) == (EXTERNAL_MERGE_APPROVAL_WAIT, clock[0] + 300)
    assert env.watches() == [(31, 1), (32, 1)]
    env.unchanged_work()
    for elapsed in (60, 120, 240, 299):
        clock[0] = 1800000000.0 + elapsed
        if elapsed == 120:
            env.engine = env.restart()
        # An unchanged periodic hint must not release this target's wait.
        env.engine.invalidations.invalidate(env.identity)
        env.consume(shutdown=False)
        assert env.native.reads == [31, 31, 31]
        assert env.engine.invalidations.get_deferred(env.identity) == wait
        env.unchanged_work()
    clock[0] = wait.retry_not_before
    env.consume(shutdown=False)
    assert env.native.reads == [31] * 6
    assert env.engine.invalidations.get_deferred(env.identity).retry_not_before == clock[0] + 300
    assert env.engine.invalidations.pending_count(PRODUCT) == 1
    assert env.operations.get(MergeOperationIdentity("https://api.github.com", PRODUCT, 31)) is None
    assert ReclamationObligationStore.for_slots(env.slots).all() == ()
    env.unchanged_work()
    events = get_trace_collector().get_snapshot().events
    results = [e for e in events if e.stage_id == "pr.merge-delivery" and e.kind == "stage-result"]
    assert results and all(e.outcome == "deferred" for e in results)
    assert not any(e.stage_id == "pr.closed-nondelivery" for e in events)
    assert all(row["outcome"] == "deferred" for row in evidence_rows(results))


@pytest.mark.parametrize("wake", ["native", "explicit"])
def test_fresh_recheck_releases_only_external_approval_wait(tmp_path, monkeypatch, wake):
    clock = [1800000000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    env = Scenario(tmp_path, monkeypatch)
    env.native.prs[31].update(merged=True, merge_commit_sha="b" * 40)
    env.strict_transport(monkeypatch)
    env.consume(shutdown=False)
    clock[0] += 10
    env.engine = env.restart()
    # Fresh native evidence now confirms non-delivery. It must really be read.
    env.native.prs[31]["merged"] = False
    if wake == "native":
        assert env.engine.invalidations.invalidate(env.identity, delivery_id="fresh-31", event_type="pull_request", action="closed")
    else:
        env.engine.invalidations.accept_management_reevaluation(operation_id="explicit-31", repository=PRODUCT, channel="test", target=env.identity, requested_process_run_id="old", requested_deployment_generation="one", accepting_process_run_id="new", accepting_deployment_generation="one")
    assert env.engine.invalidations.get_deferred(env.identity) is None
    # Unaffected sibling remains independently eligible at its ordinary cadence.
    env.native.prs[32]["state"] = "closed"
    env.engine.invalidations.invalidate(EntityIdentity(PRODUCT, "pr", 32), delivery_id="peer-32")
    env.consume(shutdown=False)
    assert env.native.reads == [31] * 6 + [32]
    assert env.engine.invalidations.pending_count(PRODUCT) == 0
    assert env.watches() == [(31, 0), (32, 0)]
    env.unchanged_work()


def test_reopened_target_reenters_ordinary_actionable_pr_route(tmp_path, monkeypatch):
    clock = [1800000000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    env = Scenario(tmp_path, monkeypatch)
    env.native.prs[31].update(merged=True, merge_commit_sha="b" * 40)
    env.strict_transport(monkeypatch)
    env.consume(shutdown=False)
    clock[0] += 10
    env.engine = env.restart()
    env.native.prs[31].update(state="open", merged=False, merge_commit_sha=None)
    routed = []

    def ordinary_route(repository, candidate, **_kwargs):
        assert (repository, candidate.type, candidate.data["number"], candidate.data["state"]) == (PRODUCT, "pr", 31, "open")
        assert env.work.merge_approval(PRODUCT, 31) is None
        assert env.policy.reconcile(PRODUCT, 31).open_for_attempt
        routed.append(31)
        return CandidateProcessingResult(type="pr", number=31, success=True, outcome=PRProcessingOutcome.DEFERRED, actions=["Independent approval is still required"], retry_not_before=clock[0] + 60)

    env.engine._process_single_candidate = ordinary_route
    env.engine.invalidations.invalidate(env.identity, "reopened-31", "pull_request", "reopened")
    env.consume()
    assert routed == [31]
    assert env.engine.invalidations.get_deferred(env.identity).reason == "two-tier review work remains pending"
    assert env.watches() == [(31, 1), (32, 1)]
    env.unchanged_work()
