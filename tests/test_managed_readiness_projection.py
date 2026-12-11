"""Production family reconciliation with synthetic native label transport."""

import asyncio
from contextvars import copy_context
from copy import deepcopy
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from auto_coder.automation_engine import AutomationEngine
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.github_pending_work import MAX_THROTTLED_RETRIES, PendingReason, get_pending_work_store
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.managed_family_admission import managed_family_gate
from auto_coder.managed_issue_intake import ManagedIssueIntake
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.webhook_server import process_github_payload
from tests.test_managed_specification_workflow import PRODUCT, FamilyScenario

pytestmark = pytest.mark.usefixtures("_use_real_commands", "inline_offloads")
BOT = ControllerIdentity("controller[bot]", 9001)


async def inline_offload(function, *args, **kwargs):
    """Keep local checks deterministic; merge authorization needs a real thread."""
    if function.__name__ != "send_planning_merge":
        return function(*args, **kwargs)
    return await thread_offload(function, *args, **kwargs)


async def thread_offload(function, *args, **kwargs):
    done, result, errors = Event(), [], []

    def send():
        try:
            result.append(function(*args, **kwargs))
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    thread = Thread(target=copy_context().run, args=(send,))
    thread.start()
    try:
        while not done.is_set():
            await asyncio.sleep(0.001)
    finally:
        thread.join(timeout=5)
    assert not thread.is_alive()
    if errors:
        raise errors[0]
    return result[0]


@pytest.fixture
def inline_offloads(monkeypatch):
    monkeypatch.setattr(asyncio, "to_thread", inline_offload)


class NativeLabels:
    def __init__(self, env, monkeypatch):
        self.env = env
        self.actor_id = BOT.account_id
        self.events = {n: [] for n in env.github.issues}
        self.writes = []
        self.fail_add = False
        self.fail_remove = False
        self.remove_error = None
        self.lose_add = False
        self.lose_remove = False
        self.after_add = lambda n: None
        self.client = GitHubClient()
        monkeypatch.setattr(self.client, "api_for", self.api_for)
        monkeypatch.setattr(env.github, "add_labels", self.client.add_labels, raising=False)
        monkeypatch.setattr(env.github, "remove_labels", self.client.remove_labels, raising=False)
        monkeypatch.setattr(env.github, "get_authenticated_controller_identity", lambda _: BOT, raising=False)
        monkeypatch.setattr(env.github, "get_issue_timeline_strict", lambda r, n: deepcopy(self.events[n]), raising=False)
        for n, issue in env.github.issues.items():
            issue["labels"] = [{"name": "review-ready"}, {"name": "keep-me"}]
            issue["created_at"] = "2026-11-01T00:00:00Z"
            self.event(n, "labeled", "review-ready", 7001)

    def event(self, n, kind, label, actor):
        event = {"id": 1 + len(self.events[n]), "event": kind, "label": {"name": label}, "actor": {"id": actor, "login": "controller[bot]" if actor == BOT.account_id else "owner", "type": "Bot" if actor == BOT.account_id else "User"}, "created_at": f"2026-11-04T00:00:{len(self.events[n]):02d}Z"}
        self.events[n].append(event)

    def api_for(self, repository, **kwargs):
        assert repository == PRODUCT and kwargs["required_permissions"] == {"issues": "write"}
        return SimpleNamespace(issues=SimpleNamespace(add_labels=self.add, remove_label=self.remove))

    def add(self, owner, repo, n, *, labels):
        assert owner + "/" + repo == PRODUCT and labels == ["implementation-ready"]
        self.writes.append(("add", n))
        if self.fail_add:
            raise TimeoutError("Synthetic label API failure")
        self.env.github.issues[n]["labels"].append({"name": labels[0]})
        self.event(n, "labeled", labels[0], self.actor_id)
        self.after_add(n)
        if self.lose_add:
            self.lose_add = False
            raise TimeoutError("Synthetic accepted add response lost")

    def remove(self, owner, repo, n, *, name):
        assert owner + "/" + repo == PRODUCT and name == "review-ready"
        self.writes.append(("remove", n))
        if self.fail_remove:
            if self.remove_error is not None:
                raise self.remove_error
            raise TimeoutError("Synthetic remove response lost before effect")
        self.env.github.issues[n]["labels"] = [x for x in self.env.github.issues[n]["labels"] if x["name"] != name]
        self.event(n, "unlabeled", name, self.actor_id)
        if self.lose_remove:
            self.lose_remove = False
            raise TimeoutError("Synthetic accepted removal response lost")

    def names(self, n):
        return {x["name"] for x in self.env.github.issues[n]["labels"]}


async def adopt(env):
    assert env.submit()["groups"][0]["specification_pr"] == 61
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    await env.engine._advance_registered_specification_merges(PRODUCT)


async def dispatch_pending(env):
    if env.engine.pending_work_scheduler is None:
        env.engine._bind_pending_work_scheduler(PRODUCT)
    scheduler = env.engine.pending_work_scheduler
    await scheduler._dispatch_due()
    if scheduler._tasks:
        await asyncio.gather(*tuple(scheduler._tasks))


async def reconcile(env, *, dispatch=True):
    await env.engine._reconcile_managed_families(PRODUCT)
    if dispatch:
        await dispatch_pending(env)


async def retry(env):
    pending = get_pending_work_store(PRODUCT)
    [obligation] = pending.all_pending()
    assert obligation.reason == PendingReason.EVALUATION_FAILED or obligation.automatically_retryable
    if not obligation.automatically_retryable:
        obligation = pending.manual_retry(obligation.identity)
        assert obligation is not None
    # A new engine and scheduler, backed by the same durable repositories.
    env.engine = AutomationEngine(env.github, env.config)
    env.engine._bind_pending_work_scheduler(PRODUCT)
    scheduler = env.engine.pending_work_scheduler
    scheduler._clock = lambda: obligation.not_before + 1
    await scheduler._dispatch_due()
    if scheduler._tasks:
        await asyncio.gather(*tuple(scheduler._tasks))
    return obligation.identity


@pytest.mark.asyncio
@pytest.mark.parametrize("children", [(), (17, 19)])
async def test_production_entry_projects_ready_with_full_slots_and_excludes_waiting_members(tmp_path, monkeypatch, children):
    env = FamilyScenario(tmp_path, monkeypatch, children, {19: (17,)} if children else {})
    native = NativeLabels(env, monkeypatch)
    writer_reads = []
    monkeypatch.setattr(env.github, "get_authenticated_controller_identity", lambda repository: writer_reads.append(repository) or BOT)
    slots = ImplementationSlotRepository(PRODUCT, 1, tmp_path / "slots.json")
    assert slots.reserve_new(ImplementationOwner("issue", 99))
    env.engine.implementation_slots = slots
    env.submit()
    await reconcile(env)
    assert not native.writes  # An open specification PR is not adoption.
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    await env.engine._advance_registered_specification_merges(PRODUCT)
    number = 17 if children else 7
    generation = managed_family_gate(env.github, PRODUCT, number).generation
    await reconcile(env, dispatch=False)
    assert not native.writes and writer_reads == []
    [intent] = get_pending_work_store(PRODUCT).all_pending()
    assert intent.identity.revision == generation
    env.engine._bind_pending_work_scheduler(PRODUCT)
    shutdown = asyncio.Event()
    scheduler = env.engine.pending_work_scheduler
    task = asyncio.create_task(scheduler.run(shutdown))
    try:
        for _ in range(400):
            if native.names(number) == {"implementation-ready", "keep-me"}:
                break
            await asyncio.sleep(0.005)
        assert native.names(number) == {"implementation-ready", "keep-me"}
    finally:
        shutdown.set()
        scheduler.wake()
        await asyncio.wait_for(task, 5)
    assert get_pending_work_store(PRODUCT).get(intent.identity) is None
    assert writer_reads and set(writer_reads) == {PRODUCT}
    assert slots.available_normal_slots() == 0
    assert native.names(number) == {"implementation-ready", "keep-me"}
    assert native.writes == [("add", number), ("remove", number)]
    row = env.engine.issue_stage_routing.get(PRODUCT, "implementation", number)
    assert row and row.generation == generation
    if children:
        assert native.names(7) == native.names(19) == {"review-ready", "keep-me"}
        assert env.engine.issue_stage_routing.get(PRODUCT, "implementation", 19) is None
    await reconcile(env)
    assert native.writes == [("add", number), ("remove", number)]
    assert env.planning.creations == 1 and len(env.sends) == 1


@pytest.mark.asyncio
async def test_partial_effect_reload_and_native_self_event_preserve_generation_without_new_requests(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)
    from auto_coder.util.github_request_outcome import GitHubApiOutcome
    from tests.test_github_pending_work import _error

    before = managed_family_gate(env.github, PRODUCT, 7)
    native.fail_remove = True
    native.remove_error = _error(GitHubApiOutcome.SECONDARY_THROTTLED, retry_after=1)
    await reconcile(env)
    assert native.names(7) == {"review-ready", "implementation-ready", "keep-me"}
    assert env.engine.issue_stage_routing.get(PRODUCT, "implementation", 7).generation == before.generation
    # Rediscovery preserves the retained obligation and never resets its budget.
    pending = get_pending_work_store(PRODUCT)
    [blocked] = pending.all_pending()
    await reconcile(env, dispatch=False)
    assert pending.all_pending() == [blocked]
    native.fail_remove = False
    identity = await retry(env)
    assert pending.get(identity) is None
    assert native.writes == [("add", 7), ("remove", 7), ("remove", 7)]
    assert native.names(7) == {"implementation-ready", "keep-me"}
    # The actual bot event returns through the native webhook and ordinary intake.
    await process_github_payload("issues", {"action": "labeled", "issue": deepcopy(env.github.issues[7]), "label": {"name": "implementation-ready"}, "sender": native.events[7][1]["actor"]}, env.engine, PRODUCT, delivery_id="controller-label", authenticated_delivery=True)
    intake = ManagedIssueIntake(WorkStateStore())
    admitted = intake.observe(env.workflow, PRODUCT, 7, lambda _: True, fresh_invalidation=True)
    assert admitted == before
    await reconcile(env)
    assert managed_family_gate(env.github, PRODUCT, 7) == before
    assert env.planning.creations == 1 and len(env.sends) == 1
    assert native.writes == [("add", 7), ("remove", 7), ("remove", 7)]
    with WorkStateStore()._transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM specification_intake_events").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw", ["before", "between", "restart"])
async def test_owner_withdrawal_stops_projection_without_reauthorizing_work(tmp_path, monkeypatch, withdraw):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)

    def owner_remove(n):
        env.github.issues[n]["labels"] = [{"name": "keep-me"}]
        native.event(n, "unlabeled", "review-ready", 7001)
        native.event(n, "unlabeled", "implementation-ready", 7001)

    if withdraw == "before":
        await reconcile(env, dispatch=False)
        owner_remove(7)
    elif withdraw == "between":
        native.after_add = owner_remove
    else:
        native.fail_remove = True
    await reconcile(env)
    if withdraw == "restart":
        owner_remove(7)
        native.fail_remove = False
        await retry(env)
    writes = list(native.writes)
    await reconcile(env)
    assert native.names(7) == {"keep-me"} and native.writes == writes
    if withdraw != "restart":
        assert not any(op == "remove" for op, _ in writes)
    else:
        assert len(writes) == 2
    assert WorkStateStore().work(PRODUCT, 7).terminal is None
    assert env.planning.creations == 1 and len(env.sends) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("effect", ["add", "remove"])
async def test_accepted_write_lost_response_is_read_back_after_reload(tmp_path, monkeypatch, effect):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)
    before = managed_family_gate(env.github, PRODUCT, 7)
    setattr(native, "lose_" + effect, True)
    await reconcile(env)
    await retry(env)
    assert native.names(7) == {"implementation-ready", "keep-me"}
    assert native.writes == [("add", 7), ("remove", 7)]
    assert managed_family_gate(env.github, PRODUCT, 7) == before
    assert env.planning.creations == len(env.sends) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", ["repository", "issue", "objective", "writer"])
async def test_changed_destination_or_authority_between_effects_prevents_removal(tmp_path, monkeypatch, identity):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)

    def change(n):
        if identity == "repository":
            original = env.github.get_repository
            monkeypatch.setattr(env.github, "get_repository", lambda repo: {**original(repo), "id": 9090})
        elif identity == "issue":
            env.github.issues[n]["id"] += 1
        elif identity == "objective":
            env.github.issues[n]["body"] += "Additional Objective text."
        else:
            monkeypatch.setattr(env.github, "get_authenticated_controller_identity", lambda _: ControllerIdentity("other[bot]", 9090))

    native.after_add = change
    await reconcile(env)
    assert native.writes == [("add", 7)]
    assert native.names(7) == {"implementation-ready", "review-ready", "keep-me"}
    assert WorkStateStore().work(PRODUCT, 7).terminal is None


@pytest.mark.asyncio
async def test_owner_change_after_completed_projection_is_never_reverted(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)
    await reconcile(env)
    env.github.issues[7]["labels"] = [{"name": "review-ready"}, {"name": "keep-me"}]
    native.event(7, "unlabeled", "implementation-ready", 7001)
    native.event(7, "labeled", "review-ready", 7001)
    env.engine = AutomationEngine(env.github, env.config)
    await reconcile(env)
    assert native.writes == [("add", 7), ("remove", 7)]
    assert native.names(7) == {"review-ready", "keep-me"}
    assert WorkStateStore().work(PRODUCT, 7).terminal is None


@pytest.mark.asyncio
async def test_label_throttling_uses_existing_bounded_budget_without_rediscovery_reset(tmp_path, monkeypatch):
    from auto_coder.util.github_request_outcome import GitHubApiOutcome
    from tests.test_github_pending_work import _error

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)
    native.fail_remove = True
    native.remove_error = _error(GitHubApiOutcome.SECONDARY_THROTTLED, retry_after=1)
    await reconcile(env)
    pending = get_pending_work_store(PRODUCT)
    env.engine._bind_pending_work_scheduler(PRODUCT)
    scheduler = env.engine.pending_work_scheduler
    for attempt in range(1, MAX_THROTTLED_RETRIES + 1):
        [retained] = pending.all_pending()
        assert retained.reason is PendingReason.THROTTLED and retained.throttle_attempts == attempt
        await reconcile(env, dispatch=False)
        assert pending.all_pending() == [retained]
        scheduler._clock = lambda: retained.not_before + 1
        await scheduler._dispatch_due()
        if scheduler._tasks:
            await asyncio.gather(*tuple(scheduler._tasks))
    [exhausted] = pending.all_pending()
    assert exhausted.reason is PendingReason.RETRIES_EXHAUSTED
    assert exhausted.throttle_attempts == MAX_THROTTLED_RETRIES + 1
    writes = list(native.writes)
    await reconcile(env)
    await scheduler._dispatch_due()
    assert native.writes == writes
    assert native.names(7) == {"implementation-ready", "review-ready", "keep-me"}
    assert env.engine.issue_stage_routing.get(PRODUCT, "implementation", 7) is not None


@pytest.mark.asyncio
async def test_app_identity_resolves_native_bot_account_without_using_app_id_as_actor(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)
    monkeypatch.setattr(env.github, "get_authenticated_controller_identity", lambda _: ControllerIdentity(BOT.login, app_id=123))
    original = env.github.api_for
    lookups = []

    def api(repository, **options):
        result = original(repository, **options)

        def user(*, username):
            assert username == BOT.login
            lookups.append(username)
            return {"id": BOT.account_id, "login": BOT.login}

        result.users = SimpleNamespace(get_by_username=user)
        return result

    monkeypatch.setattr(env.github, "api_for", api)
    await reconcile(env)
    assert lookups and native.names(7) == {"implementation-ready", "keep-me"}
    assert native.writes == [("add", 7), ("remove", 7)]
    assert {event["actor"]["id"] for event in native.events[7][1:]} == {BOT.account_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "between", "restart"])
async def test_tracking_root_submission_withdrawal_protects_child_projection(tmp_path, monkeypatch, when):
    env = FamilyScenario(tmp_path, monkeypatch, (17, 19), {19: (17,)})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)

    def withdraw(_n):
        env.github.issues[7]["labels"] = [{"name": "keep-me"}]
        native.event(7, "unlabeled", "review-ready", 7001)

    if when == "before":
        await reconcile(env, dispatch=False)
        withdraw(7)
    elif when == "between":
        native.after_add = withdraw
    else:
        native.fail_remove = True
    await reconcile(env)
    if when == "restart":
        withdraw(7)
        native.fail_remove = False
        await retry(env)
    assert native.writes == ([] if when == "before" else [("add", 17)] if when == "between" else [("add", 17), ("remove", 17)])
    assert native.names(7) == {"keep-me"}
    assert WorkStateStore().work(PRODUCT, 17).terminal is None


@pytest.mark.asyncio
async def test_changed_snapshot_with_delayed_native_event_is_unavailable_until_reread(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)
    native.after_add = lambda n: env.github.issues[n].update(labels=[{"name": "keep-me"}])
    await reconcile(env)
    assert native.writes == [("add", 7)]
    native.event(7, "unlabeled", "review-ready", 7001)
    native.event(7, "unlabeled", "implementation-ready", 7001)
    await retry(env)
    assert native.writes == [("add", 7)] and native.names(7) == {"keep-me"}


@pytest.mark.asyncio
async def test_personal_controller_does_not_misattribute_owner_withdrawal_as_its_own_effect(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)
    native.actor_id = 7001
    monkeypatch.setattr(env.github, "get_authenticated_controller_identity", lambda _: ControllerIdentity("owner", 7001))
    native.fail_add = True
    await reconcile(env)
    env.github.issues[7]["labels"] = [{"name": "keep-me"}]
    native.event(7, "unlabeled", "review-ready", 7001)
    native.fail_add = False
    await retry(env)
    assert native.writes == [("add", 7)] and native.names(7) == {"keep-me"}


@pytest.mark.asyncio
async def test_close_reopen_after_submission_before_initial_projection_does_not_restore_readiness(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)
    native.event(7, "closed", "", 7001)
    native.event(7, "reopened", "", 7001)
    await reconcile(env)
    assert not native.writes
    assert native.names(7) == {"review-ready", "keep-me"}


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_personal_controller_receipt_is_not_owner_submission_but_later_owner_action_is(tmp_path, monkeypatch, uncertain):
    from datetime import datetime, timezone

    from auto_coder.managed_family import FamilyDeferred

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)
    native.actor_id = 7001
    native.lose_add = uncertain
    monkeypatch.setattr(env.github, "get_authenticated_controller_identity", lambda _: ControllerIdentity("owner", 7001))
    await reconcile(env)
    intake = ManagedIssueIntake(WorkStateStore())
    since = datetime(2026, 11, 1, tzinfo=timezone.utc)
    if uncertain:
        # The original owner review label still exists during the partial effect.
        # Reusing its event is not a new submission from the controller's add.
        event, _ = intake._event(env.workflow, PRODUCT, env.github.issues[7], since, lambda _: True)
        assert event == "10007:event:1:7001"
        await retry(env)
    else:
        with pytest.raises(FamilyDeferred, match="Submit the fixed Objective"):
            intake._event(env.workflow, PRODUCT, env.github.issues[7], since, lambda _: True)
    native.event(7, "unlabeled", "implementation-ready", 7001)
    native.event(7, "labeled", "implementation-ready", 7001)
    event, _ = intake._event(env.workflow, PRODUCT, env.github.issues[7], since, lambda _: True)
    assert event == f"10007:event:{native.events[7][-1]['id']}:7001"


@pytest.mark.asyncio
async def test_producer_dispatches_same_adoption_while_real_label_client_is_blocked(tmp_path, monkeypatch):
    from auto_coder.automation_config import CandidateProcessingResult
    from auto_coder.issue_dispatch import DispatchOutcome, DispatchResult, IssueAttemptIdentity
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)
    engine = env.engine
    engine.implementation_slots = ImplementationSlotRepository(PRODUCT, 1, tmp_path / "slots.json")
    engine.config.ISSUE_ALLOWLIST = [7001]
    gate = managed_family_gate(env.github, PRODUCT, 7)
    adoption = WorkStateStore().work(PRODUCT, 7).adopted
    entered, release, dispatched = Event(), Event(), asyncio.Event()
    original_add = native.add
    requests = []

    def blocked_add(*args, **kwargs):
        entered.set()
        assert release.wait(10), "test did not release its synthetic label transport"
        return original_add(*args, **kwargs)

    async def offload(function, *args, **kwargs):
        if function.__name__ == "route_managed_family" or function.__qualname__ in {"ManagedReadinessHandler.dispatch", "ManagedReadinessHandler.recover"}:
            return await thread_offload(function, *args, **kwargs)
        return await inline_offload(function, *args, **kwargs)

    original_critical = engine._run_local_critical

    async def critical(phase, action, *args, **kwargs):
        if phase == "adopted Issue implementation dispatch":
            for _ in range(1000):
                if entered.is_set():
                    break
                await asyncio.sleep(0.005)
            assert entered.is_set(), "scheduled label transport never entered"
            assert not release.is_set()
        return await original_critical(phase, action, *args, **kwargs)

    def accept(repository, candidate, *_args):
        assert not release.is_set() and entered.is_set()
        execution = engine.implementation_slots.current_execution_id(ImplementationOwner("issue", 7))
        attempt = IssueAttemptIdentity(*repository.split("/"), 7, "pending-label-attempt")
        contract = ManagedImplementationContracts(env.github).resolve_attempt(repository, 7, attempt.implementation_attempt_id, incarnation=execution, slots=engine.implementation_slots)
        requests.append(contract.adoption)
        dispatched.set()
        return CandidateProcessingResult(type="issue", number=7, success=True, dispatch_result=DispatchResult(attempt, DispatchOutcome.LOCAL_ACCEPTED))

    async def unrelated(*_args):
        pass

    monkeypatch.setattr(native, "add", blocked_add)
    monkeypatch.setattr(asyncio, "to_thread", offload)
    monkeypatch.setattr(engine, "_run_local_critical", critical)
    monkeypatch.setattr(engine, "_process_single_candidate_reserved", accept)
    monkeypatch.setattr(engine, "_check_and_handle_closed_branch", lambda _: True)
    monkeypatch.setattr(engine, "_claim_local_job_workspace_reclamation", lambda: False)
    for name in ("_reconcile_registered_planning_prs", "_advance_registered_specification_merges", "_reconcile_terminal_specification_cleanup", "_discover_changed_submissions"):
        monkeypatch.setattr(engine, name, unrelated)
    engine._bind_pending_work_scheduler(PRODUCT)
    scheduler = engine.pending_work_scheduler
    scheduler._poll_interval = 0.005
    shutdown = asyncio.Event()
    scheduled = asyncio.create_task(scheduler.run(shutdown))
    producer = asyncio.create_task(engine._producer_loop(PRODUCT))
    try:
        await asyncio.wait_for(dispatched.wait(), 5)
        assert entered.is_set() and not release.is_set() and native.writes == []
        assert requests == [adoption]
        assert engine.issue_stage_routing.is_implementation_owned(PRODUCT, 7, gate.generation)
        [pending] = get_pending_work_store(PRODUCT).all_pending()
        assert pending.identity.revision == gate.generation
        assert pending.status == "running"
        assert env.planning.creations == len(env.sends) == 1
        # Repeat the ordinary producer while the real POST remains pending.
        await engine._reconcile_managed_families(PRODUCT)
        assert requests == [adoption] and native.writes == []
        release.set()
        for _ in range(1000):
            if get_pending_work_store(PRODUCT).get(pending.identity) is None:
                break
            await asyncio.sleep(0.005)
        assert get_pending_work_store(PRODUCT).get(pending.identity) is None
        assert native.names(7) == {"implementation-ready", "keep-me"}
        assert managed_family_gate(env.github, PRODUCT, 7).generation == gate.generation
        await process_github_payload("issues", {"action": "labeled", "issue": deepcopy(env.github.issues[7]), "label": {"name": "implementation-ready"}, "sender": native.events[7][1]["actor"]}, engine, PRODUCT, delivery_id="blocked-label-self-event", authenticated_delivery=True)
        assert requests == [adoption] and env.planning.creations == 1
    finally:
        release.set()
        engine.request_graceful_shutdown("blocked transport test finished")
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)
        shutdown.set()
        scheduler.wake()
        await asyncio.wait_for(scheduled, 5)


@pytest.mark.asyncio
async def test_pending_label_inspections_use_fresh_scoped_reads_without_repository_invalidation(tmp_path, monkeypatch):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native = NativeLabels(env, monkeypatch)
    await adopt(env)
    reads, timelines = [], []
    original = env.github.get_issue_dispatch_snapshot_strict
    original_timeline = env.github.get_issue_timeline_strict

    def snapshot(repository, number, *, fresh=False):
        reads.append((repository, number, fresh))
        return original(repository, number, fresh=fresh)

    def timeline(repository, number):
        timelines.append((repository, number))
        return original_timeline(repository, number)

    monkeypatch.setattr(env.github, "get_issue_dispatch_snapshot_strict", snapshot)
    monkeypatch.setattr(env.github, "get_issue_timeline_strict", timeline)
    monkeypatch.setattr(env.github, "invalidate_issue_reads_for_adjudication", lambda *_: pytest.fail("projection widened its cache invalidation beyond this Issue"))
    native.lose_remove = True
    await reconcile(env)
    first_fresh = reads.count((PRODUCT, 7, True))
    first_timeline = len(timelines)
    await retry(env)
    assert reads.count((PRODUCT, 7, True)) > first_fresh >= 4
    assert len(timelines) > first_timeline >= 3
    assert set(timelines) == {(PRODUCT, 7)}
    assert {number for _, number, _ in reads} == {7}
    assert native.writes == [("add", 7), ("remove", 7)]
    assert native.names(7) == {"implementation-ready", "keep-me"}


@pytest.mark.asyncio
async def test_queued_intent_cannot_project_a_replaced_adopted_generation(tmp_path, monkeypatch):
    from auto_coder.automation_config import AutomationConfig
    from tests.test_managed_family_admission import Scenario

    scenario = Scenario(tmp_path, monkeypatch)
    first = scenario.adopt((13,))
    scenario.adopt((11, 12))
    scenario.deliver(11)
    scenario.deliver(12)
    config = AutomationConfig(repo_name=PRODUCT)
    env = SimpleNamespace(github=scenario.github, config=config, engine=AutomationEngine(scenario.github, config))
    native = NativeLabels(env, monkeypatch)
    old = scenario.gate(13)
    await reconcile(env, dispatch=False)
    [intent] = get_pending_work_store(PRODUCT).all_pending()
    assert intent.identity.revision == old.generation and native.writes == []
    scenario.ledger.retire(first.binding_id)
    scenario.adopt((13,), "amend")
    current = scenario.gate(13)
    assert current.eligible and current.generation != old.generation
    await dispatch_pending(env)
    assert get_pending_work_store(PRODUCT).get(intent.identity) is None
    assert native.writes == []
    await reconcile(env)
    assert native.writes == [("add", 13), ("remove", 13)]
    assert env.engine.issue_stage_routing.get(PRODUCT, "implementation", 13).generation == current.generation
