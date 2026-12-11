"""Successful offset-page overlap must not discard ordinary native observations."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from auto_coder.automation_engine import AutomationEngine
from auto_coder.entity_invalidation import EntityIdentity
from auto_coder.execution_trace import get_trace_collector
from auto_coder.managed_family import FamilyDeferred, ManagedFamilyStore
from auto_coder.managed_issue_intake import DENIAL_FRESHNESS, NON_HUMAN_DENIAL, ManagedIssueIntake
from auto_coder.specification_work_state import WorkStateStore
from tests.test_native_bot_intake import ACTIVATION, BOT, HUMAN, cycle, run_inline, scenario
from tests.test_native_bot_polling_handoff import spy_discovery
from tests.test_specification_work_state import PRODUCT

THROUGH = datetime(2026, 11, 3, 10, tzinfo=timezone.utc)


def native_rows(monkeypatch, env):
    template = deepcopy(env.github.issues[7])
    for field in ("issues", "parents", "children", "dependencies"):
        getattr(env.github, field).clear()
    for number in range(1, 104):
        raw = deepcopy(template)
        raw.update(number=number, id=10000 + number, url=f"https://api.github.com/repos/{PRODUCT}/issues/{number}", user=deepcopy(HUMAN), created_at=(THROUGH - timedelta(seconds=400)).isoformat(), updated_at=(THROUGH - timedelta(seconds=350 - number)).isoformat())
        env.github.issues[number] = raw
        env.github.parents[number], env.github.children[number], env.github.dependencies[number] = None, (), ()
    env.clock.now = THROUGH

    class EngineClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return env.clock.now.astimezone(tz)

    monkeypatch.setattr("auto_coder.automation_engine.datetime", EngineClock)


def successful_pages(monkeypatch, env, tail):
    initial = deepcopy(list(env.github.issues.values()))
    api_for = env.github.api_for

    def api(repository, **options):
        result = api_for(repository, **options)

        def page(owner, repo, **parameters):
            assert owner + "/" + repo == PRODUCT
            assert options == {"required_permissions": {"issues": "read"}, "extra_headers": {"Cache-Control": "no-cache"}}
            assert parameters == {"state": "open", "sort": "updated", "direction": "asc", "since": ACTIVATION.isoformat(), "per_page": 100, "page": len(env.github.native_lists) + 1}
            env.github.native_lists.append(parameters)
            env.github.read_calls.append(("native-list-page", parameters["page"]))
            if parameters["page"] == 1:
                env.clock.now = THROUGH + timedelta(seconds=5)
                return deepcopy(initial[:100])
            assert parameters["page"] == 2
            env.clock.now = THROUGH + timedelta(seconds=20)
            env.github.issues[40] = deepcopy(tail)
            return deepcopy([initial[101], initial[102], tail])

        result.issues.list_for_repo = page
        return result

    monkeypatch.setattr(env.github, "api_for", api)
    return initial, api_for


def deliveries(env):
    with env.engine.invalidations._lock:
        return dict(env.engine.invalidations._connection.execute("SELECT entity_number,delivery_id FROM github_deliveries WHERE repository=? AND event_type='specification-intake'", (PRODUCT,)))


def test_edit_moves_returned_issue_after_frozen_window_without_losing_other_handoffs(monkeypatch, scenario):
    env = scenario
    native_rows(monkeypatch, env)
    newer = deepcopy(env.github.issues[40])
    newer.update(title="Ordinary title edit during pagination", updated_at=(THROUGH + timedelta(seconds=15)).isoformat())
    initial, _ = successful_pages(monkeypatch, env, newer)
    writes, cursors = spy_discovery(monkeypatch, env)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    expected = [*range(1, 101), 102, 103]
    assert writes == [("issue", number) for number in expected]
    assert env.engine.invalidations.pending_count(PRODUCT) == 102
    assert cursors == [THROUGH.isoformat()]
    with WorkStateStore()._transaction() as db:
        assert db.execute("SELECT observed FROM specification_intake_cursor WHERE repository=?", (PRODUCT,)).fetchone()[0] == THROUGH.isoformat()
    observed = deliveries(env)
    assert observed[40] == f"specification-intake:10040:{initial[39]['updated_at']}"
    assert set(observed) == set(expected)
    assert newer["updated_at"] not in observed[40]
    assert env.clock.now > THROUGH
    assert env.github.read_calls == [("native-list-page", 1), ("native-list-page", 2)]
    assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}


def denial(number=40):
    with WorkStateStore()._transaction() as db:
        return db.execute("SELECT evidence,verified_at FROM specification_intake_denials WHERE repository=? AND issue=?", (PRODUCT, number)).fetchone()


@pytest.mark.parametrize("order", ["same", "older-then-newer", "newer-then-older"])
def test_in_window_overlap_keeps_last_observed_revision_and_unrelated_human(monkeypatch, scenario, order):
    env = scenario
    native_rows(monkeypatch, env)
    if order == "same":
        # Equal updated timestamps have no guaranteed stable inter-page order.
        for raw in env.github.issues.values():
            raw["updated_at"] = (THROUGH - timedelta(seconds=30)).isoformat()
    elif order == "newer-then-older":
        env.github.issues[40]["updated_at"] = (THROUGH - timedelta(seconds=5)).isoformat()
    tail = deepcopy(env.github.issues[40])
    if order != "same":
        tail["updated_at"] = (THROUGH - timedelta(seconds=5 if order == "older-then-newer" else 310)).isoformat()
    successful_pages(monkeypatch, env, tail)
    writes, cursors = spy_discovery(monkeypatch, env)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert writes == [("issue", number) for number in [*range(1, 101), 102, 103]]
    assert cursors == [THROUGH.isoformat()]
    assert deliveries(env)[40] == f"specification-intake:10040:{tail['updated_at']}"
    assert env.github.read_calls == [("native-list-page", 1), ("native-list-page", 2)]
    result = cycle(env, 103)
    plan = ManagedFamilyStore().for_issue(PRODUCT, 103)
    assert plan is not None
    assert result.target_outcome.value == "deferred"
    stages = [event for event in get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=103).events if event.stage_id == "issue.specification-intake"]
    assert len(stages) == 1 and stages[0].outcome == "deferred"
    assert stages[0].facts == {"admission": "deferred", "reason": result.target_reason, "plan_id": plan.plan_id}
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
    assert len(env.github.native_lists) == 2


@pytest.mark.parametrize("change", ["after-through", "in-window", "stale", "identity", "human", "unavailable-author", "same-revision-contradiction"])
def test_overlap_changed_scope_revokes_old_denial_independently_of_window(monkeypatch, scenario, change):
    env = scenario
    native_rows(monkeypatch, env)
    env.github.issues[40]["user"] = deepcopy(BOT)
    if change == "stale":
        env.github.issues[40]["created_at"] = (ACTIVATION - timedelta(days=1)).isoformat()
    assert cycle(env, 40).target_reason == NON_HUMAN_DENIAL
    assert denial() is not None
    tail = deepcopy(env.github.issues[40])
    if change == "after-through":
        tail["updated_at"] = (THROUGH + timedelta(seconds=15)).isoformat()
    elif change == "in-window":
        tail["updated_at"] = (THROUGH - timedelta(seconds=5)).isoformat()
    elif change == "stale":
        tail["updated_at"] = (ACTIVATION - timedelta(seconds=1)).isoformat()
    elif change == "identity":
        tail["id"] += 1000
    elif change in {"human", "unavailable-author"}:
        tail["user"] = deepcopy(HUMAN) if change == "human" else None
    else:
        tail["title"] = "Contradictory same-revision title"
    initial, _ = successful_pages(monkeypatch, env, tail)
    writes, cursors = spy_discovery(monkeypatch, env)
    before_reads = len(env.github.reads)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert len(writes) == 102 and cursors == [THROUGH.isoformat()]
    selected = initial[39] if change in {"after-through", "stale"} else tail
    assert deliveries(env)[40] == f"specification-intake:{selected['id']}:{selected['updated_at']}"
    assert denial() is None
    assert len(env.github.reads) == before_reads
    assert len(env.github.native_lists) == 2
    env.engine = AutomationEngine(env.github, env.config)
    result = cycle(env, 40)
    assert env.github.reads[before_reads] == 40
    if change == "human":
        assert ManagedFamilyStore().for_issue(PRODUCT, 40) is not None
        assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
    elif change == "unavailable-author":
        assert result.target_outcome.value == "deferred" and result.target_reason != NON_HUMAN_DENIAL
        assert denial() is None
        env.github.issues[40]["user"] = deepcopy(HUMAN)
        cycle(env, 40)
        assert ManagedFamilyStore().for_issue(PRODUCT, 40) is not None
    else:
        assert result.target_reason == NON_HUMAN_DENIAL
        assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}
    assert len(env.github.native_lists) == 2


def test_identical_bot_overlap_can_renew_exact_evidence_without_new_wire(monkeypatch, scenario):
    env = scenario
    native_rows(monkeypatch, env)
    env.github.issues[40]["user"] = deepcopy(BOT)
    assert cycle(env, 40).target_reason == NON_HUMAN_DENIAL
    before = denial()["verified_at"]
    successful_pages(monkeypatch, env, deepcopy(env.github.issues[40]))
    spy_discovery(monkeypatch, env)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert denial()["verified_at"] > before
    env.engine = AutomationEngine(env.github, env.config)
    assert cycle(env, 40).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [40]
    assert len(env.github.native_lists) == 2
    env.clock.now += DENIAL_FRESHNESS
    assert cycle(env, 40).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [40, 40]
    assert len(env.github.native_lists) == 2
    assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}


def test_post_window_revision_is_observed_in_next_existing_poll_window(monkeypatch, scenario):
    env = scenario
    native_rows(monkeypatch, env)
    tail = deepcopy(env.github.issues[40])
    tail["updated_at"] = (THROUGH + timedelta(seconds=15)).isoformat()
    initial, api_for = successful_pages(monkeypatch, env, tail)
    writes, cursors = spy_discovery(monkeypatch, env)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    old_delivery = f"specification-intake:10040:{initial[39]['updated_at']}"
    new_delivery = f"specification-intake:10040:{tail['updated_at']}"
    assert env.engine.invalidations.get_delivery_metadata(PRODUCT, old_delivery)
    assert env.engine.invalidations.get_delivery_metadata(PRODUCT, new_delivery) == []
    monkeypatch.setattr(env.github, "api_for", api_for)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert writes[-1] == ("issue", 40) and len(writes) == 103
    assert cursors == [THROUGH.isoformat(), (THROUGH + timedelta(seconds=20)).isoformat()]
    assert env.engine.invalidations.get_delivery_metadata(PRODUCT, new_delivery)
    assert [request["page"] for request in env.github.native_lists] == [1, 2, 1]
    assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}


@pytest.mark.parametrize("fault", ["failed-page", "lost-page", "oversized-page", "malformed-id", "malformed-url"])
def test_real_failed_or_malformed_second_page_keeps_primary_failure_and_cursor(monkeypatch, scenario, fault):
    env = scenario
    native_rows(monkeypatch, env)
    tail = deepcopy(env.github.issues[40])
    tail["updated_at"] = (THROUGH + timedelta(seconds=15)).isoformat()
    successful_pages(monkeypatch, env, tail)
    ManagedIssueIntake().polled(PRODUCT, ACTIVATION)
    api_for = env.github.api_for
    primary = OSError("Native second page failed")

    def faulty_api(*args, **kwargs):
        api = api_for(*args, **kwargs)
        read = api.issues.list_for_repo

        def page(*args, **kwargs):
            rows = read(*args, **kwargs)
            if kwargs["page"] == 2:
                if fault == "failed-page":
                    raise primary
                if fault == "lost-page":
                    return None
                if fault == "oversized-page":
                    return rows * 34
                rows[-1]["id"] = True if fault == "malformed-id" else rows[-1]["id"]
                if fault == "malformed-url":
                    rows[-1]["url"] = ""
            return rows

        api.issues.list_for_repo = page
        return api

    monkeypatch.setattr(env.github, "api_for", faulty_api)
    writes, cursors = spy_discovery(monkeypatch, env)
    with pytest.raises(OSError if fault == "failed-page" else FamilyDeferred) as error:
        run_inline(env.engine._discover_changed_submissions(PRODUCT))
    if fault == "failed-page":
        assert error.value is primary
    assert writes == [] and cursors == []
    assert env.engine.invalidations.pending_count(PRODUCT) == 0
    with WorkStateStore()._transaction() as db:
        assert db.execute("SELECT observed FROM specification_intake_cursor WHERE repository=?", (PRODUCT,)).fetchone()[0] == ACTIVATION.isoformat()
    assert env.github.read_calls == [("native-list-page", 1), ("native-list-page", 2)]
    assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}


def test_conflicting_number_for_native_id_cannot_renew_denial(monkeypatch, scenario):
    env = scenario
    native_rows(monkeypatch, env)
    env.github.issues[40]["user"] = deepcopy(BOT)
    assert cycle(env, 40).target_reason == NON_HUMAN_DENIAL
    env.github.issues[102]["id"] = env.github.issues[40]["id"]
    successful_pages(monkeypatch, env, deepcopy(env.github.issues[40]))
    writes, cursors = spy_discovery(monkeypatch, env)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    # These are dirty observations, never positive admission authority. Both
    # repository-qualified rows are well formed, but their shared ID conflicts.
    assert ("issue", 103) in writes and len(writes) == 102
    assert cursors == [THROUGH.isoformat()]
    assert denial() is None
    assert len(env.github.native_lists) == 2
    assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}


def test_native_invalidation_during_matching_overlap_still_fences_restart(monkeypatch, scenario):
    env = scenario
    native_rows(monkeypatch, env)
    env.github.issues[40]["user"] = deepcopy(BOT)
    assert cycle(env, 40).target_reason == NON_HUMAN_DENIAL
    stale = env.github.get_open_issues_json(PRODUCT)
    successful_pages(monkeypatch, env, deepcopy(env.github.issues[40]))
    api_for = env.github.api_for

    def with_native_change(*args, **kwargs):
        api = api_for(*args, **kwargs)
        read = api.issues.list_for_repo

        def page(*args, **kwargs):
            snapshots = read(*args, **kwargs)
            if kwargs["page"] == 2:
                env.github.issues[40]["user"] = deepcopy(HUMAN)
                assert env.engine.invalidations.invalidate(EntityIdentity(PRODUCT, "issue", 40), "edit-during-pages", "issues", "edited")
            return snapshots

        api.issues.list_for_repo = page
        return api

    monkeypatch.setattr(env.github, "api_for", with_native_change)
    spy_discovery(monkeypatch, env)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    with WorkStateStore()._transaction() as db:
        assert db.execute("SELECT invalidation_revision FROM specification_intake_denials WHERE issue=40").fetchone()[0] == 0
    env.engine = AutomationEngine(env.github, env.config)
    assert env.engine.invalidations.issue_change_revision(EntityIdentity(PRODUCT, "issue", 40)) == 1
    monkeypatch.setattr(env.github, "get_open_issues_json", lambda *_: deepcopy(stale))
    result = cycle(env, 40)
    assert result.target_reason != NON_HUMAN_DENIAL
    assert ManagedFamilyStore().for_issue(PRODUCT, 40) is not None
    assert len(env.github.native_lists) == 2
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
