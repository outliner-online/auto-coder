"""Exercise ordinary, non-webhook progression with real role and adoption stores."""

import asyncio
import json
import threading
import time
from collections import Counter

import httpx
import pytest

from auto_coder.automation_engine import AutomationEngine
from auto_coder.merge_operation_state import EffectName, EffectState, MergeOperationIdentity, get_merge_operation_store
from auto_coder.planning_pr_observer import PlanningPrRoleHandoffStore
from auto_coder.specification_work_state import WorkStateStore
from tests.test_managed_family import FamilyNative
from tests.test_managed_specification_workflow import FamilyScenario
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_use_real_commands")]


def independent_prs(tmp_path, monkeypatch, *, additional=(29,)):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    for number, issue in enumerate(additional, 62):
        member = FamilyNative(PAIR, issue)
        for key in ("issues", "parents", "children", "dependencies"):
            getattr(env.github, key).update(getattr(member, key))
        assert env.workflow.submit(PRODUCT, issue, f"owner-{issue}", capture_submission=True).groups[0].specification_pr == number
    monkeypatch.setattr("auto_coder.managed_issue_intake.ManagedIssueIntake.changed", lambda *_: ())
    # The Git fixture uses a shared current-PR pointer for metadata reads.
    native_lock = threading.Lock()
    read = env.planning.get_pull_request_metadata_strict

    def metadata(repo, number):
        with native_lock:
            return read(repo, number)

    monkeypatch.setattr(env.planning, "get_pull_request_metadata_strict", metadata)
    return env


async def one_pass(engine, monkeypatch):
    async def stop(_):
        engine.request_graceful_shutdown("completed one progression pass")

    monkeypatch.setattr(engine, "_advance_managed_specifications", stop)
    await asyncio.wait_for(engine._specification_progression_loop(PRODUCT), 15)


@pytest.mark.parametrize(("target", "hold"), [(61, "observation"), (62, "observation"), (62, "review"), (62, "final")])
async def test_independent_adoption_before_release(tmp_path, monkeypatch, target, hold):
    env = independent_prs(tmp_path, monkeypatch)
    peer = 62 if target == 61 else 61
    members = {61: 7, 62: 29}
    work = WorkStateStore()
    # Restart with a real passing ticket. Every ready-ticket authorization must
    # still refresh this PR, even while the other PR cannot respond.
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    ready = next(o for o in env.engine.current_planning_pr_observations(PRODUCT, "specification") if o.pr_number == target)
    result = await env.candidates(env.github, PAIR).assess(env.engine, ready)
    assert result.status == "ready", result.detail
    engine = AutomationEngine(env.github, env.config)
    entered = threading.Event()
    release = threading.Event()
    events = []
    started = time.monotonic()

    def record(stage, number):
        events.append((stage, number, round(time.monotonic() - started, 3)))

    def block():
        record("hold", peer)
        entered.set()
        assert release.wait(30)
        raise OSError("peer unavailable")

    read = env.planning.get_pull_request_metadata_strict
    reviews = env.planning.get_pr_reviews_strict
    routes = env.planning.get_pr_merge_routes_strict
    answer = env.answer
    final_read = threading.Event()

    def merge_routes(repo, number):
        if number == target:
            assert entered.wait(5)
        result = routes(repo, number)
        if number == peer:
            final_read.set()
        return result

    def metadata(repo, number):
        record("metadata", number)
        if number == peer and hold == "observation":
            block()
        return read(repo, number)

    def complete_reviews(repo, number, *, require_complete):
        record("reviews", number)
        if number == peer and hold == "final" and final_read.is_set():
            block()
        return reviews(repo, number, require_complete=require_complete)

    def review(prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        if data["members"][0]["issue_number"] == members[peer]:
            if hold == "review":
                block()
            return answer(prompt)
        pytest.fail("The retained target review should still be ready")

    def merge(request):
        record(request.method, int(request.url.path.split("/")[-2]))
        return env.merge(request)

    monkeypatch.setattr(env.planning, "get_pull_request_metadata_strict", metadata)
    monkeypatch.setattr(env.planning, "get_pr_reviews_strict", complete_reviews)
    monkeypatch.setattr(env, "answer", review)
    monkeypatch.setattr(env.planning, "get_pr_merge_routes_strict", merge_routes)
    with httpx.Client(transport=httpx.MockTransport(merge)) as client:
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: client)
        task = asyncio.create_task(engine._specification_progression_loop(PRODUCT))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            async with asyncio.timeout(6):
                while work.work(PRODUCT, members[target]).adopted is None or any(o.pr_number == target for o in engine.current_planning_pr_observations(PRODUCT, "specification")):
                    await asyncio.sleep(0.01)
            record("adopted", target)
            assert not release.is_set()
            assert [n for _, n, _, _ in env.planning.reviewer.history] == ([target, peer] if hold == "final" else [target])
            assert work.work(PRODUCT, members[target]).adopted.commit == git(env.s, "rev-parse", "planned")
            assert work.work(PRODUCT, members[peer]).adopted is None
            assert env.sends == [ready.head_sha]
            assert [o.pr_number for o in PlanningPrRoleHandoffStore(PRODUCT).pending()] == [peer]
            kinds = [(kind, number) for kind, number, _ in events]
            assert kinds.index(("hold", peer)) < kinds.index(("PUT", target)) < kinds.index(("adopted", target))
            assert Counter(n for k, n in kinds if k == "reviews") == Counter({target: 5, peer: {"observation": 0, "review": 1, "final": 3}[hold]})
            if hold == "observation":
                assert kinds.count(("metadata", peer)) == 1
        finally:
            record("drain", peer)
            engine.request_graceful_shutdown("held independent PR")
            try:
                await asyncio.wait_for(engine._complete_graceful_drain([task]), 2)
                assert task.done()
            finally:
                record("release", peer)
                release.set()
                print(events)
        if hold == "final":
            identity = MergeOperationIdentity("https://api.github.com", SPEC, peer)
            async with asyncio.timeout(3):
                while get_merge_operation_store().get(identity).effect(EffectName.MERGE).state != EffectState.CONFIRMED_UNSENT:
                    await asyncio.sleep(0.01)
            assert env.sends == [ready.head_sha]


@pytest.mark.parametrize("change", ["unavailable", "head", "generation", "dependency"])
async def test_no_send_on_missing_or_superseded_group_evidence(tmp_path, monkeypatch, change):
    env = FamilyScenario(tmp_path, monkeypatch, (17, 19), {19: (17,)})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    monkeypatch.setattr("auto_coder.managed_issue_intake.ManagedIssueIntake.changed", lambda *_: ())
    engine = env.engine
    await engine._reconcile_registered_planning_prs(PRODUCT)
    (prior,) = engine.current_planning_pr_observations(PRODUCT, "specification")
    work = WorkStateStore()
    routes = env.planning.get_pr_merge_routes_strict
    native = env.planning.get_pull_request_metadata_strict
    reads = []
    interventions = []

    def metadata(repo, number):
        reads.append((repo, number))
        if change == "unavailable":
            raise OSError("no current target")
        pr = native(repo, number)
        if interventions and change == "head":
            pr["head"]["sha"] = env.spec_base
        return pr

    def intervene(repo, number):
        result = routes(repo, number)
        interventions.append((repo, number))
        if change == "generation":
            env.candidates(env.github, PAIR).state.invalidate(prior.binding_id)
        if change == "dependency":
            env.github.dependencies[19] = ()
        return result

    monkeypatch.setattr(env.planning, "get_pull_request_metadata_strict", metadata)
    monkeypatch.setattr(env.planning, "get_pr_merge_routes_strict", intervene)
    await one_pass(engine, monkeypatch)
    assert env.sends == [] and git(env.s, "rev-parse", "planned") == env.spec_base
    assert work.possible_spec_merge(prior.binding_id) is None
    assert all(work.work(PRODUCT, n).adopted is None for n in (17, 19))
    if change == "unavailable":
        assert reads == [(SPEC, 61)] and interventions == []
        assert env.planning.reviewer.history == []
        assert engine.current_planning_pr_observations(PRODUCT, "specification") == ()
        assert PlanningPrRoleHandoffStore(PRODUCT).pending() == (prior,)
    else:
        assert interventions == [(SPEC, 61)]
        assert len(env.planning.reviewer.history) == 1
        op = get_merge_operation_store().get(MergeOperationIdentity("https://api.github.com", SPEC, 61))
        assert op.effect(EffectName.MERGE).state is EffectState.CONFIRMED_UNSENT


async def test_shared_base_allows_only_one_sender_and_retries_the_other(tmp_path, monkeypatch):
    env = independent_prs(tmp_path, monkeypatch)
    routes = env.planning.get_pr_merge_routes_strict
    contenders = threading.Barrier(2)
    sent = threading.Event()
    release = threading.Event()
    requests = []
    work = WorkStateStore()

    def synchronize(repo, number):
        result = routes(repo, number)
        contenders.wait(8)
        return result

    def hold_put(request):
        requests.append(int(request.url.path.split("/")[-2]))
        sent.set()
        assert release.wait(15)
        return env.merge(request)

    with monkeypatch.context() as patch, httpx.Client(transport=httpx.MockTransport(hold_put)) as client:
        patch.setattr(env.planning, "get_pr_merge_routes_strict", synchronize)
        patch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: client)
        task = asyncio.create_task(one_pass(env.engine, patch))
        try:
            assert await asyncio.to_thread(sent.wait, 10)
            other = 62 if requests[0] == 61 else 61
            identity = MergeOperationIdentity("https://api.github.com", SPEC, other)
            async with asyncio.timeout(3):
                while get_merge_operation_store().get(identity).effect(EffectName.MERGE).state != EffectState.CONFIRMED_UNSENT:
                    await asyncio.sleep(0.01)
            assert len(requests) == 1
            assert all(work.work(PRODUCT, n).adopted is None for n in (7, 29))
        finally:
            release.set()
            await task
    assert len(env.sends) == 1
    assert [o.pr_number for o in PlanningPrRoleHandoffStore(PRODUCT).pending()] == [other]
    assert sum(work.work(PRODUCT, n).adopted is not None for n in (7, 29)) == 1
    # Let the fixture integrate both independent documents on the moved base.
    git(env.s, "read-tree", "planned")
    number = 29 if other == 62 else 7
    head_ref = env.planning.pulls[other]["head"]["ref"]
    path = f"changes/{number}.md"
    git(env.s, "update-index", "--add", "--cacheinfo", "100644", git(env.s, "rev-parse", f"{head_ref}:{path}"), path)
    env.merge_tree = git(env.s, "write-tree")
    await one_pass(AutomationEngine(env.github, env.config), monkeypatch)
    assert len(set(env.sends)) == len(env.sends) == 2
    assert [work.work(PRODUCT, n).adopted.pr_number for n in (7, 29)] == [61, 62]


async def test_worker_reuses_free_capacity_without_waiting_for_the_pair(tmp_path, monkeypatch):
    env = independent_prs(tmp_path, monkeypatch, additional=(29, 41))
    native = env.planning.get_pull_request_metadata_strict
    work = WorkStateStore()
    entered = {n: threading.Event() for n in (61, 62)}
    release = {n: threading.Event() for n in entered}
    started = []

    def metadata(repo, number):
        started.append(number)
        if number in entered:
            entered[number].set()
            assert release[number].wait(15)
            raise OSError("held metadata unavailable")
        return native(repo, number)

    monkeypatch.setattr(env.planning, "get_pull_request_metadata_strict", metadata)
    task = asyncio.create_task(one_pass(env.engine, monkeypatch))
    try:
        for event in entered.values():
            assert await asyncio.to_thread(event.wait, 5)
        assert sorted(started) == [61, 62]
        release[62].set()
        async with asyncio.timeout(6):
            while work.work(PRODUCT, 41).adopted is None:
                await asyncio.sleep(0.01)
        assert not release[61].is_set()
        assert work.work(PRODUCT, 41).adopted.pr_number == 63
        assert started.count(61) == started.count(62) == 1
        assert len(env.sends) == 1
    finally:
        for event in release.values():
            event.set()
        await task
    assert env.engine.current_planning_pr_observations(PRODUCT, "specification") == ()
