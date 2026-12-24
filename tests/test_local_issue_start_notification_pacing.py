"""Physical transport regressions for ordinary durable notification recovery (#3184)."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

import httpx
import pytest

from auto_coder.github_request_governor import GitHubRequestDeferred
from auto_coder.invocation_admission import InvocationAdmissionGate
from auto_coder.issue_local_job import IssueJobAuthorizationPorts, IssueLocalJobAdapter
from auto_coder.local_issue_start_notification import notification_marker
from auto_coder.local_job_handoff import LocalJobKind, LocalJobRecord, LocalJobState, LocalJobStore, StartNotificationState
from auto_coder.local_job_runner import LocalJobRunner
from auto_coder.util.gh_cache import GitHubClient, get_caching_client


@dataclass
class Clock:
    now: float = 2000000000.0


@pytest.mark.parametrize("legacy_schema", [False, True])
def test_runner_readback_pacing_survives_restart_and_eventually_confirms(tmp_path, monkeypatch, legacy_schema):
    clock = Clock()
    monkeypatch.setattr("auto_coder.local_job_handoff.time.time", lambda: clock.now)
    monkeypatch.chdir(tmp_path)
    reads: list[int] = []
    posts: list[int] = []
    response = "missing"
    job = LocalJobRecord("ambiguous", LocalJobKind.ISSUE_IMPLEMENTATION, "owner/repo", 5919, "1", "original", "codex", "input", "", LocalJobState.SETTLED, provider_entered=True)

    def wire(_transport, request):
        number = int(request.url.path.split("/")[-2])
        if request.method == "POST":
            posts.append(number)
            return httpx.Response(201, json={"id": len(posts)})
        assert request.method == "GET"
        assert request.headers["Cache-Control"] == "no-cache"
        reads.append(number)
        if response == "failure":
            raise httpx.ReadTimeout("read unavailable", request=request)
        body = notification_marker(job.job_id) if response == "match" else notification_marker("another-attempt")
        return httpx.Response(200, json=[{"id": 1, "body": body}, {"id": 2, "body": "unrelated"}])

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", wire)
    path = tmp_path / "jobs.sqlite3"
    if legacy_schema:
        with sqlite3.connect(path) as connection:
            connection.execute(
                "CREATE TABLE local_start_notifications (job_id TEXT PRIMARY KEY, repository TEXT NOT NULL, "
                "issue_number INTEGER NOT NULL, backend_name TEXT NOT NULL, model_name TEXT NOT NULL, "
                "marker TEXT NOT NULL UNIQUE, state TEXT NOT NULL, diagnostic TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)"
            )
            connection.execute("INSERT INTO local_start_notifications VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (job.job_id, job.repository, job.target_number, "codex", "model", notification_marker(job.job_id), "indeterminate", "original evidence", clock.now - 86400))
    store = LocalJobStore(path)

    def retain(record, state):
        assert store.observe_issue_start(record, backend_name="codex", model_name="model", marker=notification_marker(record.job_id)) is not None
        if state is not StartNotificationState.PENDING:
            assert store.claim_start_notification(record.job_id) is not None
            assert store.set_start_notification_state(record.job_id, StartNotificationState.INDETERMINATE, state, "original evidence")

    if not legacy_schema:
        retain(job, StartNotificationState.INDETERMINATE)
    retain(replace(job, job_id="confirmed", target_number=5920), StartNotificationState.CONFIRMED)
    retain(replace(job, job_id="different-repository", repository="other/repo"), StartNotificationState.INDETERMINATE)

    def runner_for(current_store):
        ports = IssueJobAuthorizationPorts(GitHubClient("fake-token"), "main", lambda _: True, lambda *_: None, lambda *_: "generation")
        adapter = IssueLocalJobAdapter(ports, "owner/repo", current_store, None, tmp_path)
        return LocalJobRunner(current_store, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters={LocalJobKind.ISSUE_IMPLEMENTATION: adapter})

    def polls(runner, count):
        for _ in range(count):
            assert runner.poll() == 0  # No implementation envelope is reopened.
            # Drain each asynchronous recovery to exercise successive, not just
            # overlapping, ordinary polls without clock or scheduling sleeps.
            runner._notification_executor.submit(lambda: None).result(timeout=5)
        assert runner.active_count() == 0

    blocked_until = 0.0

    def admission(context):
        if clock.now < blocked_until:
            raise GitHubRequestDeferred(context, "origin_cooldown", blocked_until)
        return True

    with get_caching_client(admission_hook=admission) as client:
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda *args: client)
        runner = runner_for(store)
        try:
            polls(runner, 1)
            assert (reads, posts) == ([5919], [])
            original = store.get_start_notification(job.job_id)
            assert original.state is StartNotificationState.INDETERMINATE
            assert original.diagnostic == "original evidence"
            polls(runner, 25)
            print(f"after 26 completed polls: physical GET={len(reads)}, POST={len(posts)}")
            assert (reads, posts) == ([5919], [])
        finally:
            runner.close(wait=True)

        store = LocalJobStore(store.path)
        runner = runner_for(store)
        try:
            clock.now += 59
            polls(runner, 25)
            assert (reads, posts) == ([5919], [])
            # A distinct actual-start fact and a definitely-unsent delivery keep
            # their established POST paths despite the ambiguous row's deadline.
            retain(replace(job, job_id="new-start", target_number=5921), StartNotificationState.PENDING)
            retain(replace(job, job_id="unsent", target_number=5922), StartNotificationState.DEFINITELY_UNSENT)
            polls(runner, 1)
            assert (reads, posts) == ([5919], [5921, 5922])
            response = "failure"
            clock.now += 1
            polls(runner, 1)
            assert (reads, posts) == ([5919, 5919], [5921, 5922])
            assert store.get_start_notification(job.job_id).state is StartNotificationState.INDETERMINATE
            polls(runner, 25)
            assert (reads, posts) == ([5919, 5919], [5921, 5922])
            response = "match"
            clock.now += 59
            polls(runner, 1)
            assert len(reads) == 2
            clock.now += 1
            blocked_until = clock.now + 180
            polls(runner, 1)
            assert len(reads) == 2  # Governor refused before physical transport.
            assert store.get_start_notification(job.job_id).state is StartNotificationState.INDETERMINATE
            clock.now += 179
            polls(runner, 25)
            assert len(reads) == 2
            clock.now += 1
            polls(runner, 1)
            assert store.get_start_notification(job.job_id).state is StartNotificationState.CONFIRMED
            clock.now += 600
            polls(runner, 25)
            assert (reads, posts) == ([5919, 5919, 5919], [5921, 5922])
            confirmed = store.get_start_notification("confirmed")
            assert confirmed.state is StartNotificationState.CONFIRMED
            assert confirmed.diagnostic == "original evidence"
            assert store.get_start_notification("different-repository").state is StartNotificationState.INDETERMINATE
            print("final physical GET=3, POST=2; ambiguous POST=0; provider executions=0")
        finally:
            runner.close(wait=True)


def test_reopened_stores_atomically_reserve_one_readback(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr("auto_coder.local_job_handoff.time.time", lambda: clock.now)
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    job = LocalJobRecord("ambiguous", LocalJobKind.ISSUE_IMPLEMENTATION, "owner/repo", 5919, "1", "original", "codex", "input", "", LocalJobState.SETTLED)
    assert store.observe_issue_start(job, backend_name="codex", model_name="model", marker=notification_marker(job.job_id)) is not None
    assert store.claim_start_notification(job.job_id) is not None
    stores = [LocalJobStore(store.path), LocalJobStore(store.path)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(lambda reopened: reopened.claim_start_notification_readback(job.job_id), stores)) == [False, True]
    assert store.get_start_notification(job.job_id).state is StartNotificationState.INDETERMINATE
    clock.now += 60
    assert store.claim_start_notification_readback(job.job_id)


def test_concurrent_legacy_store_migration_preserves_eligible_notification(tmp_path, monkeypatch):
    """Both real constructors must serialize the new migration's check-and-add."""
    from threading import Barrier

    clock = Clock()
    monkeypatch.setattr("auto_coder.local_job_handoff.time.time", lambda: clock.now)
    path = tmp_path / "legacy.sqlite3"
    store = LocalJobStore(path)
    job = LocalJobRecord("legacy-ambiguous", LocalJobKind.ISSUE_IMPLEMENTATION, "owner/repo", 5919, "1", "original", "codex", "input", "", LocalJobState.SETTLED)
    assert store.observe_issue_start(job, backend_name="codex", model_name="model", marker=notification_marker(job.job_id)) is not None
    assert store.claim_start_notification(job.job_id) is not None
    assert store.set_start_notification_state(job.job_id, StartNotificationState.INDETERMINATE, StartNotificationState.INDETERMINATE, "retained delivery evidence")
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE local_start_notifications DROP COLUMN reconcile_after")
        connection.execute("ALTER TABLE local_start_notifications DROP COLUMN cloud_thread")
        original_row = connection.execute("SELECT * FROM local_start_notifications").fetchone()

    contenders = Barrier(2)
    column_observations: list[tuple[bool, bool]] = []
    connect = sqlite3.connect

    class MigrationCursor(sqlite3.Cursor):
        def __iter__(self):
            # Fetch first: synchronizing only before PRAGMA does not force the
            # original race, because one caller could finish ALTER first.
            rows = self.fetchall()
            column_observations.append((self.connection.in_transaction, any(row["name"] == "reconcile_after" for row in rows)))
            if not self.connection.in_transaction:
                contenders.wait(timeout=5)
            return iter(rows)

    class MigrationConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql == "PRAGMA table_info(local_start_notifications)":
                return self.cursor(factory=MigrationCursor).execute(sql, parameters)
            return super().execute(sql, parameters)

    def observed_connect(*args, **kwargs):
        return connect(*args, **kwargs, factory=MigrationConnection)

    monkeypatch.setattr(sqlite3, "connect", observed_connect)
    with ThreadPoolExecutor(max_workers=2) as executor:
        constructors = [executor.submit(LocalJobStore, path) for _ in range(2)]
        reopened = [future.result(timeout=10) for future in constructors]

    assert column_observations == [(False, False), (False, False), (True, False), (True, True)]
    for caller in reopened:
        notification = caller.get_start_notification(job.job_id)
        assert notification is not None
        assert notification.state is StartNotificationState.INDETERMINATE
        assert notification.diagnostic == "retained delivery evidence"
        assert notification.marker == notification_marker(job.job_id)
        assert notification.reconcile_after == 0.0
        assert notification.cloud_thread is None
        assert caller.recoverable_start_notifications() == (notification,)
    with connect(path) as connection:
        migrated_row = connection.execute("SELECT * FROM local_start_notifications").fetchone()
        assert migrated_row == (*original_row, 0.0, None)


def test_readback_migration_propagates_database_errors_and_rolls_back(tmp_path, monkeypatch):
    path = tmp_path / "legacy.sqlite3"
    LocalJobStore(path)
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE local_start_notifications DROP COLUMN reconcile_after")
    connect = LocalJobStore._connect

    def deny_alter(store):
        connection = connect(store)
        connection.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_ALTER_TABLE else sqlite3.SQLITE_OK)
        return connection

    with monkeypatch.context() as scoped:
        scoped.setattr(LocalJobStore, "_connect", deny_alter)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            LocalJobStore(path)
    # A failed migration releases its transaction; a later real opener can
    # still migrate the same database instead of retaining a poisoned lock.
    reopened = LocalJobStore(path)
    with reopened._connect() as connection:
        assert "reconcile_after" in {row["name"] for row in connection.execute("PRAGMA table_info(local_start_notifications)")}


def test_mature_store_constructor_does_not_wait_for_independent_writer(tmp_path, monkeypatch):
    path = tmp_path / "mature.sqlite3"
    LocalJobStore(path)
    connect = sqlite3.connect
    constructor_transactions: list[str] = []

    class BoundedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql.startswith("PRAGMA busy_timeout="):
                sql = "PRAGMA busy_timeout=50"
            if sql.startswith("BEGIN"):
                constructor_transactions.append(sql)
            return super().execute(sql, parameters)

    def bounded_connect(*args, **kwargs):
        return connect(*args, **kwargs, factory=BoundedConnection)

    # Keep a real WAL writer active throughout construction. A constructor that
    # tries to acquire a writer lock fails within 50ms instead of stalling 30s.
    with connect(path, isolation_level=None) as writer:
        assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        writer.execute("BEGIN IMMEDIATE")
        try:
            with monkeypatch.context() as scoped:
                scoped.setattr(sqlite3, "connect", bounded_connect)
                reopened = LocalJobStore(path)
                assert reopened.recoverable_start_notifications() == ()
            assert writer.in_transaction
            assert constructor_transactions == []
        finally:
            writer.rollback()
