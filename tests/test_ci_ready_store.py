"""Continuity, concurrency and failure boundaries of the real worker ledger."""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event

import pytest

from auto_coder.ci_ready import CIReadyReader, ReadyTarget, ReadyUnavailable, ReadyVerdict
from auto_coder.entity_invalidation import CIWebhookDelivery, DurableInvalidationQueue, EntityIdentity
from tests.ci_ready_support import publish_ready, successful_check

REPO = "owner/repo"
HEAD = "a" * 40
NEXT = "b" * 40
TARGET = ReadyTarget(REPO, 7, HEAD, "main")
IDENTITY = EntityIdentity(REPO, "pr", 7)
NOW = "2026-12-20T06:55:40.123456Z"


@pytest.fixture
def path(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTO_CODER_CI_READY_ENABLED", "1")
    return tmp_path / "invalidations.db"


def _processing(queue, target=TARGET):
    assert queue.promote_due_ci(REPO) == 1
    claim = queue.claim(REPO)
    assert claim and queue.begin_processing(claim)
    batch = queue.readiness.take(target, claim.generation)
    assert batch and queue.readiness.current(batch)
    return claim, ReadyVerdict(batch, batch.completions[0], NOW)


def _decision(queue):
    assert queue.accept_ci_delivery(successful_check(REPO, 7, HEAD), now=time.time() - 3)
    return _processing(queue)


def test_two_deliveries_concurrent_publication_keeps_order_time_and_native_obligations(path):
    first, second = DurableInvalidationQueue(path), DurableInvalidationQueue(path)
    reader = CIReadyReader(REPO, path)
    initial = reader.watermark()
    assert initial.watermark == 0
    assert first.ensure_ci_watch(REPO, 7, HEAD)
    a = successful_check(REPO, 7, HEAD, "native-a")
    b = successful_check(REPO, 7, HEAD, "native-b")
    assert first.accept_ci_delivery(a, now=time.time() - 3)
    assert second.accept_ci_delivery(b, now=time.time() - 4)
    assert not second.accept_ci_delivery(a)
    claim, verdict = _processing(first)
    assert {item.delivery_id for item in verdict.batch.completions} == {"native-a", "native-b"}
    assert first.readiness.take(TARGET, claim.generation) is None
    watches = first._connection.execute("SELECT * FROM ci_watches").fetchall()
    assert watches
    at_commit = Barrier(2)

    def attempt(store, completion):
        at_commit.wait(timeout=5)
        return store.publish(replace(verdict, completion=completion))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, (first.readiness, second.readiness), verdict.batch.completions))
    emitted = [event for event in results if event is not None]
    assert len(emitted) == 1
    event = emitted[0]
    assert (event.sequence, event.occurred_at) == (1, NOW)
    assert not first.complete(claim)
    # A different repository cannot reuse a cursor from this database.
    with pytest.raises(ReadyUnavailable):
        CIReadyReader("other/repo", path).read(initial.source_id, 0)
    reopened = DurableInvalidationQueue(path)
    assert reopened._connection.execute("SELECT * FROM ci_watches").fetchall() == watches
    assert reopened._connection.execute("SELECT delivery_id FROM ci_webhook_deliveries ORDER BY 1").fetchall() == [("native-a",), ("native-b",)]
    assert reopened._connection.execute("SELECT COUNT(*) FROM github_deliveries").fetchone() == (2,)
    assert reader.current(initial.source_id, event)
    assert reader.read(initial.source_id, 0).events == (event,)
    assert publish_ready(path, REPO, 7, HEAD) == event
    assert reader.watermark().watermark == 1


@pytest.mark.parametrize("action", ["synchronize", "edited", "closed"])
def test_late_writer_cannot_resurrect_superseded_head(path, action):
    first, second = DurableInvalidationQueue(path), DurableInvalidationQueue(path)
    claim, verdict = _decision(first)
    reader = CIReadyReader(REPO, path)
    stream = reader.watermark()
    ready, resume = Event(), Event()

    def publish():
        assert first.readiness.current(verdict.batch)
        ready.set()
        assert resume.wait(5)
        return first.readiness.publish(verdict)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(publish)
        assert ready.wait(5)
        try:
            assert second.invalidate(IDENTITY, "pr-change", "pull_request", action)
        finally:
            resume.set()
        assert future.result() is None
    assert first.complete(claim)
    assert reader.read(stream.source_id, 0).events == ()
    assert publish_ready(path, REPO, 7, NEXT).head_sha == NEXT


def test_immediate_rerun_fence_before_promotion_and_release_without_reissue(path):
    event = publish_ready(path, REPO, 7, HEAD)
    other = publish_ready(path, REPO, 8, NEXT)
    reader = CIReadyReader(REPO, path)
    before = reader.watermark()
    queue = DurableInvalidationQueue(path)
    assert queue.accept_ci_delivery(CIWebhookDelivery(REPO, "rerun", "workflow_run", "requested", (7,), HEAD), now=time.time() - 3)
    assert not reader.current(before.source_id, event)
    assert reader.current(before.source_id, other)
    assert queue.promote_due_ci(REPO) == 1
    claim = queue.claim(REPO)
    assert claim and queue.begin_processing(claim)
    assert queue.readiness.take(TARGET, claim.generation) is None
    assert not queue.complete(claim)
    assert not reader.current(before.source_id, event)
    assert publish_ready(path, REPO, 7, HEAD) == event
    assert reader.current(before.source_id, event)
    assert reader.watermark() == before


def test_sha_only_early_receipt_and_local_invalidation_fence_without_new_generation(path):
    event = publish_ready(path, REPO, 7, HEAD)
    reader = CIReadyReader(REPO, path)
    source = reader.watermark().source_id
    queue = DurableInvalidationQueue(path)
    assert queue.accept_ci_delivery(CIWebhookDelivery(REPO, "status", "status", None, (), HEAD))
    assert not reader.current(source, event)
    assert queue._connection.execute("SELECT COUNT(*) FROM ci_correlations").fetchone() == (1,)
    assert publish_ready(path, REPO, 7, HEAD) == event
    assert reader.current(source, event)
    assert queue.invalidate(IDENTITY)
    assert not reader.current(source, event)
    claim = queue.claim(REPO)
    assert claim and queue.begin_processing(claim)
    assert not queue.complete(claim)
    assert not reader.current(source, event)


def test_interrupted_processing_does_not_reuse_old_writer_token(path):
    queue = DurableInvalidationQueue(path)
    claim, verdict = _decision(queue)
    reopened = DurableInvalidationQueue(path)
    assert reopened.recover(REPO) == [IDENTITY]
    reclaimed = reopened.claim(REPO)
    assert reclaimed == claim and reopened.begin_processing(reclaimed)
    assert queue.readiness.publish(verdict) is None
    assert reopened.readiness.take(TARGET, reclaimed.generation) is None
    assert not reopened.complete(reclaimed)
    assert CIReadyReader(REPO, path).watermark().watermark == 0


def test_commit_interruption_before_and_after_publication_preserves_one_event(path):
    queue = DurableInvalidationQueue(path)
    claim, verdict = _decision(queue)
    reader = CIReadyReader(REPO, path)
    initial = reader.watermark()
    with queue._connection as db:
        db.execute("""CREATE TRIGGER interrupt_publication BEFORE UPDATE ON ci_ready_states
                      WHEN NEW.phase='positive' BEGIN SELECT RAISE(ABORT,'interrupt'); END""")
    with pytest.raises(ReadyUnavailable):
        queue.readiness.publish(verdict)
    assert reader.watermark() == initial
    assert queue.readiness.current(verdict.batch)
    with queue._connection as db:
        db.execute("DROP TRIGGER interrupt_publication")
    event = queue.readiness.publish(verdict)
    assert event
    # Simulate losing the receipt after the SQLite commit, before native ACK.
    reopened = DurableInvalidationQueue(path)
    assert reopened.recover(REPO) == [IDENTITY]
    assert reader.current(initial.source_id, event)
    assert reopened.readiness.publish(verdict) is None
    assert publish_ready(path, REPO, 7, HEAD) == event
    assert reader.read(initial.source_id, 0).events == (event,)


@pytest.mark.parametrize("change", ["closed", "merged", "absent", "head", "branch", "other-repository", "unknown"])
def test_terminal_and_changed_strict_observations_revoke_stored_result(path, change):
    event = publish_ready(path, REPO, 7, HEAD)
    reader = CIReadyReader(REPO, path)
    source = reader.watermark().source_id
    queue = DurableInvalidationQueue(path)
    pr = {"number": 7, "state": "open", "merged": False, "head": {"sha": HEAD}, "base": {"ref": "main", "repo": {"full_name": REPO}}}
    assert queue.readiness.observe(REPO, 7, pr) == TARGET
    assert reader.current(source, event)
    if change == "closed":
        pr["state"] = "closed"
    elif change == "merged":
        pr["merged"] = True
    elif change == "absent":
        pr = None
    elif change == "head":
        pr["head"]["sha"] = NEXT
    elif change == "branch":
        pr["base"]["ref"] = "release"
    elif change == "other-repository":
        pr["base"]["repo"]["full_name"] = "other/repo"
    else:
        pr.pop("merged")
    queue.readiness.observe(REPO, 7, pr)
    assert not reader.current(source, event)
    new = publish_ready(path, REPO, 7, NEXT)
    assert new.event_id != event.event_id and new.sequence == event.sequence + 1
    assert not reader.current(source, event)
    assert reader.current(source, new)


def test_worker_view_has_order_bounds_and_exact_identity(path):
    events = tuple(publish_ready(path, REPO, number, f"{number:040x}") for number in range(1, 4))
    reader = CIReadyReader(REPO, path)
    stream = reader.watermark()
    assert stream.watermark == 3 and not stream.events
    assert reader.read(stream.source_id, 0, 2).events == events[:2]
    assert reader.read(stream.source_id, 2, 2).events == events[2:]
    assert reader.read(stream.source_id, 3) == stream
    for after, limit in ((4, 1), (-1, 1), (True, 1), (0, 51), (0, 0), (0, False)):
        with pytest.raises(ReadyUnavailable):
            reader.read(stream.source_id, after, limit)
    for change in ({"sequence": True}, {"head_sha": NEXT}, {"event_id": "evt_" + "0" * 32}, {"occurred_at": NOW}, {"pr_number": 31}, {"repository": "other/repo"}):
        with pytest.raises(ReadyUnavailable):
            reader.current(stream.source_id, replace(events[0], **change))


@pytest.mark.parametrize("loss", ["interior", "tail", "all", "raw", "state", "receipt", "operation", "table", "db"])
def test_unavailable_or_incomplete_history_never_reports_current(path, loss):
    events = [publish_ready(path, REPO, number, f"{number:040x}") for number in (1, 2, 3)]
    reader = CIReadyReader(REPO, path)
    source = reader.watermark().source_id
    with sqlite3.connect(path) as db:
        if loss == "interior":
            db.execute("DELETE FROM ci_ready_events WHERE sequence=2")
        elif loss == "tail":
            db.execute("DELETE FROM ci_ready_events WHERE sequence=3")
        elif loss == "all":
            db.execute("DELETE FROM ci_ready_events")
            db.execute("DELETE FROM ci_ready_streams")
        elif loss == "raw":
            db.execute("DELETE FROM github_deliveries")
        elif loss == "state":
            db.execute("DELETE FROM ci_ready_states")
        elif loss == "receipt":
            db.execute("DELETE FROM ci_ready_receipts")
        elif loss == "operation":
            db.execute("UPDATE ci_ready_receipts SET operation='{}'")
        elif loss == "table":
            db.execute("DROP TABLE ci_ready_states")
    db.close()
    if loss == "db":
        path.rename(path.with_suffix(".lost"))
        with pytest.raises(ReadyUnavailable):
            reader.watermark()
        assert not path.exists()
    queue = DurableInvalidationQueue(path)
    assert queue.invalidate(EntityIdentity(REPO, "issue", 21))
    if loss == "table":
        assert queue.readiness is None
    with pytest.raises(ReadyUnavailable):
        reader.current(source, events[0])
    if loss in {"interior", "tail", "all", "table", "db"}:
        with pytest.raises(ReadyUnavailable):
            reader.read(source, 0)


def test_unavailable_retention_cannot_disrupt_acknowledgement_or_watch(path):
    queue = DurableInvalidationQueue(path)
    assert queue.ensure_ci_watch(REPO, 7, HEAD, now=123)
    with queue._connection as db:
        db.execute("DROP TABLE ci_ready_receipts")
    assert queue.accept_ci_delivery(successful_check(REPO, 7, HEAD), now=130)
    assert queue._connection.execute("SELECT COUNT(*) FROM ci_webhook_deliveries").fetchone() == (1,)
    # The earlier native deadline wins over the new 132-second quiet window.
    assert queue._connection.execute("SELECT observation_epoch,next_reconcile_at FROM ci_watches").fetchone() == (1, 123.0)
    assert queue.promote_due_ci(REPO) == 1
    claim = queue.claim(REPO)
    assert claim and queue.begin_processing(claim)
    assert queue.readiness.take(TARGET, claim.generation) is None
    assert not queue.complete(claim)


def test_disabled_worker_adds_no_tables_and_cannot_serve_prior_evidence(path, monkeypatch):
    monkeypatch.delenv("AUTO_CODER_CI_READY_ENABLED")
    queue = DurableInvalidationQueue(path)
    assert queue.readiness is None
    assert not queue._connection.execute("SELECT name FROM sqlite_master WHERE name GLOB 'ci_ready_*'").fetchall()
    with pytest.raises(ReadyUnavailable):
        CIReadyReader(REPO, path).watermark()


def test_skipped_authoritative_candidate_cannot_turn_periodic_work_into_branch_reads(path):
    queue = DurableInvalidationQueue(path)
    assert queue.accept_ci_delivery(successful_check(REPO, 7, HEAD), now=time.time() - 3)
    assert queue.promote_due_ci(REPO) == 1
    claim = queue.claim(REPO)
    assert claim and queue.begin_processing(claim)
    # Author or lifecycle admission ended before the ordinary decision.
    assert not queue.complete(claim)
    assert queue.ensure_ci_watch(REPO, 7, HEAD, now=10)
    assert queue.promote_due_ci_watches(REPO, now=11) == 1
    timer = queue.claim(REPO)
    assert timer and queue.begin_processing(timer)
    assert queue.readiness.take(TARGET, timer.generation) is None
    assert not queue.complete(timer)
    assert CIReadyReader(REPO, path).watermark().watermark == 0


def test_file_replacement_cannot_rebind_an_active_worker_reader(path):
    event = publish_ready(path, REPO, 7, HEAD)
    queue = DurableInvalidationQueue(path)
    reader = queue.readiness.reader(REPO)
    stream = reader.watermark()
    backup = path.with_suffix(".backup")
    with sqlite3.connect(backup) as copy:
        queue._connection.backup(copy)
    copy.close()
    backup.replace(path)
    # Even a pristine copy with the same source and sequence is disconnected
    # from the native queue connection still owned by this worker.
    with pytest.raises(ReadyUnavailable):
        reader.current(stream.source_id, event)
    with pytest.raises(ReadyUnavailable):
        queue.readiness.reader(REPO).watermark()


def test_large_native_history_has_separate_one_time_budget(path, monkeypatch):
    from types import SimpleNamespace

    from auto_coder import ci_ready
    from auto_coder.ci_ready import _SCHEMA, _database
    from tests.ci_ready_support import finish_install, populated_queue

    populated_queue(path, REPO, monkeypatch)

    def clock(elapsed):
        readings = iter((0, 0))
        monkeypatch.setattr(ci_ready, "time", SimpleNamespace(monotonic=lambda: next(readings, elapsed)))

    # Execute the former first statement under the actual live guard.
    clock(0.3)
    with pytest.raises(ReadyUnavailable) as failure:
        with _database(path, write=True) as db:
            db.execute(_SCHEMA[0])
    assert failure.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT

    clock(2)
    failed = DurableInvalidationQueue(path)
    finish_install(failed)
    assert failed.readiness is None
    assert failed._connection.execute("SELECT name FROM sqlite_master WHERE name GLOB 'ci_ready_*'").fetchall() == []
    assert failed.invalidate(EntityIdentity("other/repo", "issue", 2))
    clock(0.3)
    queue = DurableInvalidationQueue(path)
    finish_install(queue)
    assert queue.readiness is not None
    reader = queue.readiness.reader(REPO)
    initial = reader.watermark()
    assert initial.watermark == 0
    assert queue._connection.execute("SELECT COUNT(*) FROM ci_ready_receipts").fetchone() == (0,)
    assert queue._connection.execute("SELECT COUNT(*) FROM ci_webhook_deliveries").fetchone() == (288423,)
    assert queue._connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    for write in (False, True):
        clock(0.3)
        with pytest.raises(ReadyUnavailable) as failure:
            with _database(path, write=write) as db:
                db.execute("SELECT sum(received_at) FROM ci_webhook_deliveries")
        assert failure.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
    reopened = DurableInvalidationQueue(path)
    assert reopened._readiness_thread is None
    assert reopened.readiness.reader(REPO).watermark() == initial
    assert reopened.claim("other/repo").identity == EntityIdentity("other/repo", "issue", 2)


def test_install_is_invisible_until_commit_and_rolls_back_after_ddl(path, monkeypatch):
    from auto_coder import ci_ready_store
    from tests.ci_ready_support import finish_install, populated_queue

    populated_queue(path, REPO, monkeypatch, 10)
    entered, release = Event(), Event()

    def interrupt():
        entered.set()
        release.wait(5)
        raise OSError("interrupted before seed")

    with monkeypatch.context() as fault:
        fault.setattr(ci_ready_store, "uuid4", interrupt)
        queue = DurableInvalidationQueue(path)
        try:
            assert entered.wait(5)
            assert queue.readiness is None
            assert queue._connection.execute("SELECT COUNT(*) FROM ci_webhook_deliveries").fetchone() == (10,)
            assert not queue._connection.execute("SELECT name FROM sqlite_master WHERE name GLOB 'ci_ready_*'").fetchall()
            assert ci_ready_store.CIReadyStore.open(path) is None
            with pytest.raises(ReadyUnavailable):
                CIReadyReader(REPO, path).watermark()
        finally:
            release.set()
            finish_install(queue)
    assert queue.readiness is None
    assert not queue._connection.execute("SELECT name FROM sqlite_master WHERE name GLOB 'ci_ready_*'").fetchall()
    assert queue.accept_ci_delivery(successful_check(REPO, 7, HEAD, "missed"))
    retry = DurableInvalidationQueue(path)
    finish_install(retry)
    assert retry.readiness.reader(REPO).watermark().watermark == 0
    assert not retry.accept_ci_delivery(successful_check(REPO, 7, HEAD, "missed"))
    assert retry._connection.execute("SELECT COUNT(*) FROM ci_ready_receipts").fetchone() == (0,)


@pytest.mark.parametrize("damage", ["index", "table", "seed", "missing"])
def test_no_repair_or_auxiliary_receipt_on_invalid_schema(path, damage):
    queue = DurableInvalidationQueue(path)
    reader = queue.readiness.reader(REPO)
    with queue._connection as db:
        if damage == "index":
            db.execute("DROP INDEX ci_ready_head_history")
            db.execute("CREATE INDEX ci_ready_head_history ON ci_webhook_deliveries(delivery_id)")
        elif damage == "table":
            db.execute("ALTER TABLE ci_ready_states ADD COLUMN unknown")
        elif damage == "seed":
            db.execute("UPDATE ci_ready_source SET seed='invalid'")
        else:
            db.execute("DELETE FROM ci_ready_source")
    before = db.execute("SELECT * FROM ci_ready_source").fetchall()
    assert DurableInvalidationQueue(path).readiness is None
    assert queue.accept_ci_delivery(successful_check(REPO, 7, HEAD))
    assert db.execute("SELECT * FROM ci_ready_source").fetchall() == before
    assert db.execute("SELECT COUNT(*) FROM ci_ready_receipts").fetchone() == (0,)
    with pytest.raises(ReadyUnavailable):
        reader.watermark()


def test_active_store_cannot_follow_changed_source_in_same_file(path):
    queue = DurableInvalidationQueue(path)
    reader = queue.readiness.reader(REPO)
    original = reader.watermark()
    with queue._connection as db:
        db.execute("UPDATE ci_ready_source SET seed=?", ("f" * 32,))
    assert queue.accept_ci_delivery(successful_check(REPO, 7, HEAD))
    assert db.execute("SELECT COUNT(*) FROM ci_ready_receipts").fetchone() == (0,)
    with pytest.raises(ReadyUnavailable):
        reader.watermark()
    with pytest.raises(ReadyUnavailable):
        CIReadyReader(REPO, path).read(original.source_id, 0)


def test_unrelated_completion_cannot_supply_missed_native_receipt(path):
    queue = DurableInvalidationQueue(path)
    missed = successful_check(REPO, 7, HEAD, "old")
    assert queue.accept_ci_delivery(replace(missed, completion=None))
    assert queue.accept_ci_delivery(replace(missed, delivery_id="new"))
    assert queue._connection.execute("SELECT COUNT(*) FROM ci_ready_receipts").fetchone() == (0,)


def test_index_alone_and_incomplete_native_schema_cannot_create_source(path, monkeypatch):
    from auto_coder.ci_ready_store import CIReadyStore
    from tests.ci_ready_support import populated_queue

    populated_queue(path, REPO, monkeypatch, 10)
    with sqlite3.connect(path) as db:
        db.execute("CREATE INDEX ci_ready_head_history ON ci_webhook_deliveries(repository,head_sha)")
        assert CIReadyStore.open(path) is None
        db.execute("DROP INDEX ci_ready_head_history")
        db.execute("ALTER TABLE github_deliveries RENAME TO saved")
        assert CIReadyStore.open(path) is None
        db.execute("CREATE TABLE github_deliveries AS SELECT * FROM saved")
        assert CIReadyStore.open(path) is None
        assert not db.execute("SELECT name FROM sqlite_master WHERE name GLOB 'ci_ready_*'").fetchall()


def test_only_original_wal_queue_can_initialize(path, monkeypatch):
    from auto_coder.ci_ready_store import CIReadyStore
    from tests.ci_ready_support import populated_queue

    populated_queue(path, REPO, monkeypatch, 1)
    original = path.stat()
    path.rename(path.with_suffix(".lost"))
    populated_queue(path, REPO, monkeypatch, 1)
    assert CIReadyStore.open(path, identity=(original.st_dev, original.st_ino)) is None
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        assert CIReadyStore.open(path) is None
        assert not db.execute("SELECT name FROM sqlite_master WHERE name GLOB 'ci_ready_*'").fetchall()
