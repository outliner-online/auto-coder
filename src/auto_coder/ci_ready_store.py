"""Retain worker-local notification decisions alongside the native delivery ledger."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .ci_ready import _SCHEMA, CIReadyReader, Completion, ReadyBatch, ReadyEvent, ReadyTarget, ReadyUnavailable, ReadyVerdict, _completion, _database, _deadline, _event, _pr_revision, _revision, _schema_seed, _source, _unchanged, ci_ready_enabled, invalidation_path
from .logger_config import get_logger

logger = get_logger(__name__)


def _processing(db: sqlite3.Connection, repository: str, number: int, generation: int) -> bool:
    return (
        db.execute(
            """SELECT 1 FROM entity_invalidations WHERE repository=? AND entity_type='pr' AND entity_number=?
           AND state='processing' AND generation=? AND claimed_generation=?""",
            (repository, number, generation, generation),
        ).fetchone()
        is not None
    )


def _current(db: sqlite3.Connection, batch: ReadyBatch) -> bool:
    target = batch.target
    state = db.execute(
        """SELECT * FROM ci_ready_states WHERE repository=? AND pr_number=? AND head_sha=? AND branch=?
           AND token=? AND generation=? AND phase='pending'""",
        (target.repository, target.pr_number, target.head_sha, target.branch, batch.token, batch.generation),
    ).fetchone()
    return state is not None and _processing(db, target.repository, target.pr_number, batch.generation) and _unchanged(db, state)


class CIReadyStore:
    """Only the worker writes here. No durable lock spans a GitHub request."""

    def __init__(self, path: Path) -> None:
        self.path = path
        info = path.stat()
        self._identity = info.st_dev, info.st_ino
        self._seed: str | None = None

    def reader(self, repository: str) -> CIReadyReader:
        """Bind private reads to the native file opened by this worker."""
        return CIReadyReader(repository, self.path, identity=self._identity, seed=self._seed)

    @classmethod
    def confirmed_merge(cls, repository: str, number: int) -> None:
        """A durable merge receipt can precede the webhook or product settlement."""
        if ci_ready_enabled():
            try:
                cls(invalidation_path()).observe(repository, number, None)
            except OSError:
                logger.warning("CI readiness storage unavailable for confirmed merge {}#{}", repository, number)

    @classmethod
    def open(cls, path: Path, *, identity: tuple[int, int] | None = None) -> CIReadyStore | None:
        """Publish this file-bound handle only after a complete commit."""
        try:
            if not ci_ready_enabled():
                return None
            store = cls(path)
            if identity is not None and identity != store._identity:
                raise ReadyUnavailable()
            with _database(path, write=True, identity=store._identity) as db:
                if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                    raise ReadyUnavailable()
                # Prepare native queries without reading or backfilling any history.
                db.execute("SELECT rowid, repository, delivery_id, event_type, action, head_sha, run_id, run_attempt, job_id, conclusion, received_at FROM ci_webhook_deliveries LIMIT 0")
                db.execute("SELECT rowid, repository, delivery_id, entity_type, entity_number, event_type FROM github_deliveries LIMIT 0")
                db.execute("SELECT repository, entity_type, entity_number, generation, claimed_generation, state FROM entity_invalidations LIMIT 0")
                db.execute("SELECT repository, pr_number FROM ci_pending_prs LIMIT 0")
                # Same-named columns alone do not establish native deduplication.
                for table, key in (
                    ("ci_webhook_deliveries", ("repository", "delivery_id")),
                    ("github_deliveries", ("repository", "delivery_id", "entity_type", "entity_number")),
                    ("entity_invalidations", ("repository", "entity_type", "entity_number")),
                    ("ci_pending_prs", ("repository", "pr_number")),
                ):
                    columns = db.execute("SELECT name FROM pragma_table_info(?) WHERE pk > 0 ORDER BY pk", (table,))
                    if tuple(row[0] for row in columns) != key:
                        raise ReadyUnavailable()
                seed = _schema_seed(db)
                if seed is None:
                    # Only first installation scans the native journal. Keep the
                    # normal busy timeout and abort before commit on overrun.
                    expired = _deadline(db, 1.5)
                    for statement in _SCHEMA:
                        db.execute(statement)
                    seed = uuid4().hex
                    db.execute("INSERT INTO ci_ready_source VALUES(1, ?, 0)", (seed,))
                    if _schema_seed(db) != seed or expired():
                        raise ReadyUnavailable()
            store._seed = seed
            return store
        except (OSError, ReadyUnavailable):
            logger.warning("CI readiness retention unavailable at startup")
            return None

    def retain(self, repository: str, numbers: tuple[int, ...], completion: Completion) -> None:
        """Optional operation identity follows the native commit. Never replay a duplicate."""
        try:
            with _database(self.path, write=True, identity=self._identity, seed=self._seed) as db:
                # Zero denotes a native SHA-only delivery. The durable queue
                # must still associate that delivery with this particular PR.
                operation = json.dumps(asdict(completion), separators=(",", ":"))
                db.executemany("INSERT INTO ci_ready_receipts VALUES(?,?,?,?)", ((repository, completion.delivery_id, number, operation) for number in numbers or (0,)))
        except ReadyUnavailable:
            logger.warning("CI readiness completion unavailable for {}", repository)

    @staticmethod
    def fence_local(db: sqlite3.Connection, repository: str, number: int) -> None:
        """Only ID-less local invalidations lack the native delivery-journal fence."""
        try:
            db.execute("UPDATE ci_ready_states SET phase='fenced' WHERE repository=? AND pr_number=?", (repository, number))
        except sqlite3.Error:
            logger.warning("CI readiness state unavailable for {}#{}", repository, number)

    def begin(self, repository: str, number: int, generation: int) -> None:
        """Reserve newly promoted rows at claim start, even if strict admission later stops."""
        try:
            with _database(self.path, write=True, identity=self._identity, seed=self._seed) as db:
                if not _processing(db, repository, number, generation):
                    return
                key = repository, number
                previous = db.execute("SELECT receipt_count,position FROM ci_ready_states WHERE repository=? AND pr_number=?", key).fetchone()
                if previous is None and db.execute("SELECT 1 FROM ci_ready_events WHERE repository=? AND pr_number=?", key).fetchone():
                    raise ReadyUnavailable()
                count, position = _pr_revision(db, *key)
                after = previous["position"] if previous else 0
                if previous and (previous["receipt_count"] > count or after > position):
                    raise ReadyUnavailable()
                if position == after:
                    # A queue generation may reset to one after completion.
                    # A recovered claim cannot inherit another writer's token.
                    db.execute("UPDATE ci_ready_states SET phase='fenced' WHERE repository=? AND pr_number=? AND phase IN ('reserved','pending')", key)
                    return
                db.execute(
                    """INSERT OR REPLACE INTO ci_ready_states
                       (repository,pr_number,token,phase,head_sha,branch,generation,receipt_count,position,head_count,head_position,start_position)
                       VALUES(?,?,?,'reserved','','',?,?,?,0,0,?)""",
                    (*key, uuid4().hex, generation, count, position, after),
                )
        except ReadyUnavailable:
            logger.warning("CI readiness claim unavailable for {}#{}", repository, number)

    def observe(self, repository: str, number: int, pr: Mapping | None) -> ReadyTarget | None:
        """A strict lifecycle discovery can revoke a decision even before admission."""
        target = ReadyTarget.from_pr(repository, number, pr) if pr else None
        try:
            with _database(self.path, write=True, identity=self._identity, seed=self._seed) as db:
                if target is None:
                    phase = "terminal" if pr is None or pr.get("state") == "closed" or pr.get("merged") is True else "fenced"
                    db.execute("UPDATE ci_ready_states SET phase=? WHERE repository=? AND pr_number=?", (phase, repository, number))
                else:
                    db.execute("UPDATE ci_ready_states SET head_sha=?,branch=? WHERE repository=? AND pr_number=? AND phase='reserved' AND head_sha=''", (target.head_sha, target.branch, repository, number))
                    db.execute("UPDATE ci_ready_states SET phase='fenced' WHERE repository=? AND pr_number=? AND (head_sha<>? OR branch<>?)", (repository, number, target.head_sha, target.branch))
            return target
        except ReadyUnavailable:
            logger.warning("CI readiness lifecycle unavailable for {}#{}", repository, number)
            return None

    def take(self, target: ReadyTarget, generation: int) -> ReadyBatch | None:
        """Consume each promoted completion at most once, including across retries."""
        repo, number, head = target.repository, target.pr_number, target.head_sha
        try:
            with _database(self.path, write=True, identity=self._identity, seed=self._seed) as db:
                if not _processing(db, repo, number, generation) or db.execute("SELECT 1 FROM ci_pending_prs WHERE repository=? AND pr_number=?", (repo, number)).fetchone():
                    return None
                previous = db.execute("SELECT * FROM ci_ready_states WHERE repository=? AND pr_number=? AND generation=? AND phase='reserved'", (repo, number, generation)).fetchone()
                if previous is None or (previous["head_sha"] and (previous["head_sha"], previous["branch"]) != (head, target.branch)):
                    return None
                _source(db, repo, self._seed)
                revision = _revision(db, repo, number, head)
                if (previous["receipt_count"], previous["position"]) != revision[:2]:
                    raise ReadyUnavailable()
                after = previous["start_position"]
                rows = db.execute(
                    """SELECT r.operation,d.* FROM github_deliveries g JOIN ci_ready_receipts r USING(repository,delivery_id)
                       JOIN ci_webhook_deliveries d USING(repository,delivery_id)
                       WHERE g.repository=? AND g.entity_type='pr' AND g.entity_number=? AND g.rowid>?
                         AND r.pr_number IN (0,?) AND d.head_sha=? AND d.event_type=g.event_type
                         AND NOT EXISTS (SELECT 1 FROM github_deliveries p WHERE p.repository=g.repository
                            AND p.entity_type='pr' AND p.entity_number=g.entity_number AND p.event_type='pull_request'
                            AND p.rowid>g.rowid)
                       ORDER BY g.rowid DESC""",
                    (repo, number, after, number, head),
                )
                completions = tuple(_completion(row) for row in rows)
                token = uuid4().hex
                db.execute(
                    """INSERT OR REPLACE INTO ci_ready_states
                       (repository,pr_number,token,phase,head_sha,branch,generation,receipt_count,position,head_count,head_position)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (repo, number, token, "pending" if completions else "fenced", head, target.branch, generation, *revision),
                )
                return ReadyBatch(target, generation, token, completions) if completions else None
        except ReadyUnavailable:
            logger.warning("CI readiness batch unavailable for {}#{}", repo, number)
            return None

    def current(self, batch: ReadyBatch) -> bool:
        with _database(self.path, identity=self._identity, seed=self._seed) as db:
            return _current(db, batch)

    def publish(self, verdict: ReadyVerdict) -> ReadyEvent | None:
        """Validate and publish under one native writer lock after all external reads."""
        batch = verdict.batch
        target = batch.target
        key = target.repository, target.pr_number, target.head_sha
        with _database(self.path, write=True, identity=self._identity, seed=self._seed) as db:
            if not _current(db, batch) or verdict.completion not in batch.completions:
                return None
            stream = _source(db, target.repository, self._seed)
            known = db.execute("SELECT * FROM ci_ready_events WHERE repository=? AND pr_number=? AND head_sha=?", key).fetchone()
            if known is None:
                sequence = stream.watermark + 1
                event_id = "evt_" + uuid4().hex
                db.execute("INSERT INTO ci_ready_events VALUES(?,?,?,?,?,?)", (target.repository, sequence, event_id, verdict.verified_at, target.pr_number, target.head_sha))
                db.execute("INSERT OR REPLACE INTO ci_ready_streams VALUES(?,?)", (target.repository, sequence))
                db.execute("UPDATE ci_ready_source SET total_events=total_events+1 WHERE version=1")
                known = db.execute("SELECT * FROM ci_ready_events WHERE repository=? AND pr_number=? AND head_sha=?", key).fetchone()
            event = _event(known)
            db.execute(
                """UPDATE ci_ready_states SET phase='positive', sequence=?, delivery_id=?, verified_at=?
                   WHERE repository=? AND pr_number=? AND token=?""",
                (event.sequence, verdict.completion.delivery_id, verdict.verified_at, target.repository, target.pr_number, batch.token),
            )
            return event
