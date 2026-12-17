"""Optional negative bookkeeping cannot gate native scheduled discovery."""

import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta

import pytest

from auto_coder.automation_engine import AutomationEngine
from auto_coder.entity_invalidation import ClaimedInvalidation, DurableInvalidationQueue, EntityIdentity
from auto_coder.managed_family import ManagedFamilyStore
from auto_coder.managed_issue_intake import ManagedIssueIntake
from auto_coder.specification_work_state import WorkStateStore
from tests.test_native_bot_intake import ACTIVATION, HUMAN, NON_HUMAN_DENIAL, add_issue, cycle, run_inline, scenario
from tests.test_specification_work_state import PRODUCT


def forbid_table_sql(monkeypatch, operation, target_table="specification_intake_denials"):
    transaction = WorkStateStore._transaction

    @contextmanager
    def authorized(store, **options):
        with transaction(store, **options) as db:

            def authorize(action, table, column, database, trigger):
                targeted = table == target_table or (action in {sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_PRAGMA} and column == target_table)
                return sqlite3.SQLITE_DENY if action == operation and targeted else sqlite3.SQLITE_OK

            db.set_authorizer(authorize)
            yield db

    monkeypatch.setattr(WorkStateStore, "_transaction", authorized)
    return transaction


def spy_discovery(monkeypatch, env):
    writes, cursors = [], []
    write = env.engine.invalidations.invalidate_with_transition
    polled = ManagedIssueIntake.polled

    def record_write(identity, *args, **kwargs):
        result = write(identity, *args, **kwargs)
        if result.accepted:
            writes.append((identity.entity_type, identity.number))
        return result

    def record_cursor(intake, repository, through):
        result = polled(intake, repository, through)
        cursors.append(through.isoformat())
        return result

    async def leave_unclaimed(*args, **kwargs):
        pass

    monkeypatch.setattr(env.engine.invalidations, "invalidate_with_transition", record_write)
    monkeypatch.setattr(env.engine, "_enqueue_pending_invalidations", leave_unclaimed)
    monkeypatch.setattr(ManagedIssueIntake, "polled", record_cursor)
    return writes, cursors


def test_optional_denial_select_failure_preserves_native_rows_queue_and_cursor(monkeypatch, scenario):
    env = scenario
    add_issue(env, 8)
    writes, cursors = spy_discovery(monkeypatch, env)
    transaction = forbid_table_sql(monkeypatch, sqlite3.SQLITE_READ)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert [request["page"] for request in env.github.native_lists] == [1]
    assert env.github.native_lists[0]["since"] == ACTIVATION.isoformat()
    assert writes == [("issue", 7), ("issue", 8)]
    assert env.engine.invalidations.pending_count(PRODUCT) == 2
    assert len(cursors) == 1
    with transaction(WorkStateStore()) as db:
        assert db.execute("SELECT observed FROM specification_intake_cursor WHERE repository=?", (PRODUCT,)).fetchone()[0] == cursors[0]
    assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}
    process_discovered_queue(monkeypatch, env)
    assert ManagedFamilyStore().for_issue(PRODUCT, 8) is not None
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
    assert len(env.github.native_lists) == 1


def process_discovered_queue(monkeypatch, env):
    # Restore the actual producer-to-memory adapter after inspecting dirty rows.
    monkeypatch.setattr(env.engine, "_enqueue_pending_invalidations", AutomationEngine._enqueue_pending_invalidations.__get__(env.engine))
    run_inline(env.engine._enqueue_pending_invalidations(PRODUCT))
    while not env.engine.queue.empty():
        candidate = env.engine.queue.get_nowait()
        claim = ClaimedInvalidation(EntityIdentity(PRODUCT, "issue", candidate.data["number"]), candidate.invalidation_generation, candidate.urgent_admission)
        assert env.engine.invalidations.begin_processing(claim)
        result = env.engine._process_single_candidate_unified(PRODUCT, candidate, env.config)
        assert result.target_reason
        assert not env.engine.invalidations.complete(claim)
        env.engine.queue.task_done()
    assert env.engine.invalidations.pending_count(PRODUCT) == 0


@pytest.mark.parametrize("operation", [sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE], ids=["refresh", "revoke"])
def test_optional_denial_maintenance_failure_keeps_authentic_handoff_without_renewal(monkeypatch, scenario, operation):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    add_issue(env, 8)
    with WorkStateStore()._transaction() as db:
        original_denial = tuple(db.execute("SELECT * FROM specification_intake_denials").fetchone())
    env.clock.now += timedelta(minutes=1)
    if operation == sqlite3.SQLITE_DELETE:
        env.github.issues[7]["user"] = deepcopy(HUMAN)
    writes, cursors = spy_discovery(monkeypatch, env)
    transaction = forbid_table_sql(monkeypatch, operation)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert writes == [("issue", 7), ("issue", 8)]
    assert len(env.github.native_lists) == 1
    assert len(cursors) == 1
    with transaction(WorkStateStore()) as db:
        assert tuple(db.execute("SELECT * FROM specification_intake_denials").fetchone()) == original_denial
        assert db.execute("SELECT observed FROM specification_intake_cursor WHERE repository=?", (PRODUCT,)).fetchone()[0] == cursors[0]
    process_discovered_queue(monkeypatch, env)
    humans = (7, 8) if operation == sqlite3.SQLITE_DELETE else (8,)
    assert all(ManagedFamilyStore().for_issue(PRODUCT, number) is not None for number in humans)
    assert env.effects == {"planning": len(humans), "reservation": 0, "provider": 0}


@pytest.mark.parametrize("mode,expected_pages", [("unavailable", [1]), ("partial", [1, 2])])
def test_primary_native_failure_is_not_masked_by_optional_revoke_failure(monkeypatch, scenario, mode, expected_pages):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    for number in range(8, 258):
        add_issue(env, number)
    ManagedIssueIntake().polled(PRODUCT, ACTIVATION)
    with WorkStateStore()._transaction() as db:
        original_denial = tuple(db.execute("SELECT * FROM specification_intake_denials").fetchone())
    env.clock.now += timedelta(minutes=1)
    env.github.list_mode = mode
    primary = OSError("the native collection failed")
    api_for = env.github.api_for

    def failing_api(*args, **kwargs):
        api = api_for(*args, **kwargs)
        native_page = api.issues.list_for_repo

        def read(*args, **kwargs):
            try:
                return native_page(*args, **kwargs)
            except OSError:
                raise primary

        api.issues.list_for_repo = read
        return api

    monkeypatch.setattr(env.github, "api_for", failing_api)
    writes, cursors = spy_discovery(monkeypatch, env)
    transaction = forbid_table_sql(monkeypatch, sqlite3.SQLITE_DELETE)
    with pytest.raises(OSError) as error:
        run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert error.value is primary
    assert [request["page"] for request in env.github.native_lists] == expected_pages
    assert writes == [] and cursors == []
    assert env.engine.invalidations.pending_count(PRODUCT) == 0
    with transaction(WorkStateStore()) as db:
        assert tuple(db.execute("SELECT * FROM specification_intake_denials").fetchone()) == original_denial
        assert db.execute("SELECT observed FROM specification_intake_cursor WHERE repository=?", (PRODUCT,)).fetchone()[0] == ACTIVATION.isoformat()
    assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}


@pytest.mark.parametrize("schema", ["create", "metadata", "verified_at", "invalidation_revision"])
def test_optional_schema_failure_preserves_mandatory_schema_discovery_and_human_admission(monkeypatch, scenario, schema):
    env = scenario
    add_issue(env, 8)
    with WorkStateStore()._transaction(write=True) as db:
        if schema == "create":
            for table in ("specification_intake_denials", "specification_intake_activation", "specification_intake_cursor", "specification_intake_events"):
                db.execute(f"DROP TABLE {table}")
            env.clock.now = ACTIVATION
        elif schema != "metadata":
            db.execute(f"ALTER TABLE specification_intake_denials DROP COLUMN {schema}")
    operation = sqlite3.SQLITE_CREATE_TABLE if schema == "create" else sqlite3.SQLITE_PRAGMA if schema == "metadata" else sqlite3.SQLITE_ALTER_TABLE
    writes, cursors = spy_discovery(monkeypatch, env)
    transaction = forbid_table_sql(monkeypatch, operation)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert writes == [("issue", 7), ("issue", 8)]
    assert len(env.github.native_lists) == 1 and len(cursors) == 1
    with transaction(WorkStateStore()) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"specification_intake_activation", "specification_intake_cursor", "specification_intake_events"} <= tables
        assert db.execute("SELECT since FROM specification_intake_activation WHERE repository=?", (PRODUCT,)).fetchone()[0] == ACTIVATION.isoformat()
        assert db.execute("SELECT observed FROM specification_intake_cursor WHERE repository=?", (PRODUCT,)).fetchone()[0] == cursors[0]
        if schema == "create":
            assert "specification_intake_denials" not in tables
        elif schema != "metadata":
            assert schema not in {row[1] for row in db.execute("PRAGMA table_info(specification_intake_denials)")}
    process_discovered_queue(monkeypatch, env)
    assert ManagedFamilyStore().for_issue(PRODUCT, 8) is not None
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}


def test_mandatory_schema_failure_still_blocks_discovery(monkeypatch, scenario):
    env = scenario
    with WorkStateStore()._transaction(write=True) as db:
        for table in ("specification_intake_denials", "specification_intake_activation", "specification_intake_cursor", "specification_intake_events"):
            db.execute(f"DROP TABLE {table}")
    writes, cursors = spy_discovery(monkeypatch, env)
    transaction = forbid_table_sql(monkeypatch, sqlite3.SQLITE_CREATE_TABLE, "specification_intake_activation")
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert env.github.native_lists == [] and writes == [] and cursors == []
    with transaction(WorkStateStore()) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "specification_intake_activation" not in tables
        assert "specification_intake_denials" not in tables


def test_locked_mandatory_work_state_is_not_treated_as_optional(monkeypatch, scenario):
    env = scenario
    ManagedIssueIntake().polled(PRODUCT, ACTIVATION)
    connect = sqlite3.connect
    locker = connect(WorkStateStore().path)
    locker.execute("BEGIN IMMEDIATE")

    def immediate_connect(*args, **kwargs):
        kwargs.setdefault("timeout", 0)
        return connect(*args, **kwargs)

    writes, cursors = spy_discovery(monkeypatch, env)
    monkeypatch.setattr(sqlite3, "connect", immediate_connect)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            run_inline(env.engine._discover_changed_submissions(PRODUCT))
        assert env.github.native_lists == [] and writes == [] and cursors == []
    finally:
        locker.rollback()
        locker.close()
    with WorkStateStore()._transaction() as db:
        assert db.execute("SELECT observed FROM specification_intake_cursor WHERE repository=?", (PRODUCT,)).fetchone()[0] == ACTIVATION.isoformat()


def test_mandatory_cursor_failure_remains_visible_after_durable_handoff(monkeypatch, scenario):
    env = scenario
    add_issue(env, 8)
    ManagedIssueIntake().polled(PRODUCT, ACTIVATION)
    writes, cursors = spy_discovery(monkeypatch, env)
    transaction = forbid_table_sql(monkeypatch, sqlite3.SQLITE_INSERT, "specification_intake_cursor")
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert writes == [("issue", 7), ("issue", 8)]
    assert len(env.github.native_lists) == 1 and cursors == []
    assert env.engine.invalidations.pending_count(PRODUCT) == 2
    with transaction(WorkStateStore()) as db:
        assert db.execute("SELECT observed FROM specification_intake_cursor WHERE repository=?", (PRODUCT,)).fetchone()[0] == ACTIVATION.isoformat()


def test_optional_journal_index_failure_does_not_gate_existing_queue(monkeypatch, tmp_path):
    connect = sqlite3.connect
    denied = []

    def indexed_connect(*args, **kwargs):
        db = connect(*args, **kwargs)

        def authorize(action, name, table, database, trigger):
            if action == sqlite3.SQLITE_CREATE_INDEX and name == "github_delivery_entity_events":
                denied.append(name)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(authorize)
        return db

    monkeypatch.setattr(sqlite3, "connect", indexed_connect)
    queue = DurableInvalidationQueue(tmp_path / "queue.sqlite3")
    target = EntityIdentity(PRODUCT, "issue", 8)
    assert denied == ["github_delivery_entity_events"]
    assert queue.invalidate(target, "human-edit", "issues", "edited")
    assert queue.issue_change_revision(target) == 1
    claim = queue.claim(PRODUCT)
    assert claim.identity == target and queue.begin_processing(claim)
    assert not queue.complete(claim)
    assert queue.issue_change_revision(target) == 1


def test_real_journal_read_failure_falls_back_to_strict_human_admission(monkeypatch, scenario):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    stale = env.github.get_open_issues_json(PRODUCT)
    env.github.issues[7]["user"] = deepcopy(HUMAN)
    monkeypatch.setattr(env.github, "get_open_issues_json", lambda *_: deepcopy(stale))
    denied = []

    def authorize(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ and table == "github_deliveries":
            denied.append(table)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db = env.engine.invalidations._connection
    db.set_authorizer(authorize)
    try:
        result = cycle(env)
    finally:
        db.set_authorizer(None)
    assert denied and result.target_reason != NON_HUMAN_DENIAL
    assert ManagedFamilyStore().for_issue(PRODUCT, 7) is not None
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
    assert env.github.native_lists == []


def test_failed_multi_issue_maintenance_rolls_back_earlier_refresh(monkeypatch, scenario):
    env = scenario
    add_issue(env, 8, bot=True)
    assert cycle(env, 7).target_reason == NON_HUMAN_DENIAL
    assert cycle(env, 8).target_reason == NON_HUMAN_DENIAL
    with WorkStateStore()._transaction() as db:
        before = [tuple(row) for row in db.execute("SELECT * FROM specification_intake_denials ORDER BY issue")]
    env.clock.now += timedelta(minutes=1)
    env.github.issues[8]["user"] = deepcopy(HUMAN)
    writes, cursors = spy_discovery(monkeypatch, env)
    transaction = forbid_table_sql(monkeypatch, sqlite3.SQLITE_DELETE)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert writes == [("issue", 7), ("issue", 8)]
    assert len(cursors) == 1 and len(env.github.native_lists) == 1
    with transaction(WorkStateStore()) as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM specification_intake_denials ORDER BY issue")] == before
    process_discovered_queue(monkeypatch, env)
    assert ManagedFamilyStore().for_issue(PRODUCT, 8) is not None
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
