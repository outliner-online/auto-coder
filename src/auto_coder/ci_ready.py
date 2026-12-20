"""Delivery-only view of positive, exact-head worker CI decisions."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid5


def ci_ready_enabled() -> bool:
    """A worker must explicitly opt in, independently of any subscriptions."""
    return os.environ.get("AUTO_CODER_CI_READY_ENABLED") == "1"


def invalidation_path() -> Path:
    return Path(os.environ.get("AUTO_CODER_INVALIDATION_DB", "~/.auto-coder/entity-invalidations.sqlite3")).expanduser()


class ReadyUnavailable(RuntimeError):
    """The caller cannot establish continuity and must retain its cursor."""


@dataclass(frozen=True)
class ReadyEvent:
    sequence: int
    event_id: str
    occurred_at: str
    repository: str
    pr_number: int
    head_sha: str


@dataclass(frozen=True)
class ReadyPage:
    source_id: str
    watermark: int
    events: tuple[ReadyEvent, ...]


@dataclass(frozen=True)
class ReadyTarget:
    repository: str
    pr_number: int
    head_sha: str
    branch: str

    @classmethod
    def from_pr(cls, repository: str, number: int, pr: Mapping) -> ReadyTarget | None:
        """Use the canonical base repository from a strict open PR read."""
        if type(pr.get("number")) is not int or pr.get("number") != number or number <= 0 or pr.get("state") != "open" or pr.get("merged") is not False:
            return None
        head, base = pr.get("head"), pr.get("base")
        if not isinstance(head, Mapping) or not isinstance(base, Mapping):
            return None
        sha, branch, origin = head.get("sha"), base.get("ref"), base.get("repo")
        if not isinstance(origin, Mapping) or origin.get("full_name") != repository or not isinstance(branch, str) or not branch.strip():
            return None
        if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
            return None
        return cls(repository, number, sha, branch)


@dataclass(frozen=True)
class Completion:
    """A native delivery may identify an operation. Its result is never sufficient."""

    delivery_id: str
    kind: str
    operation: int
    context: str
    publisher: int | None
    conclusion: str
    run_id: int | None = None
    run_attempt: int | None = None
    job_id: int | None = None


@dataclass(frozen=True)
class ReadyBatch:
    target: ReadyTarget
    generation: int
    token: str
    completions: tuple[Completion, ...]


@dataclass(frozen=True)
class ReadyVerdict:
    batch: ReadyBatch
    completion: Completion
    verified_at: str


_MAX = 2**63 - 1
_SCHEMA = (
    "CREATE INDEX ci_ready_head_history ON ci_webhook_deliveries(repository,head_sha)",
    """CREATE TABLE ci_ready_source (
        version INTEGER PRIMARY KEY CHECK(version=1), seed TEXT NOT NULL, total_events INTEGER NOT NULL)""",
    """CREATE TABLE ci_ready_streams (
        repository TEXT PRIMARY KEY, watermark INTEGER NOT NULL)""",
    """CREATE TABLE ci_ready_events (
        repository TEXT NOT NULL, sequence INTEGER NOT NULL, event_id TEXT NOT NULL UNIQUE,
        occurred_at TEXT NOT NULL, pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL,
        PRIMARY KEY(repository, sequence), UNIQUE(repository, pr_number, head_sha))""",
    """CREATE TABLE ci_ready_receipts (
        repository TEXT NOT NULL, delivery_id TEXT NOT NULL, pr_number INTEGER NOT NULL,
        operation TEXT NOT NULL, PRIMARY KEY(repository, delivery_id, pr_number))""",
    """CREATE TABLE ci_ready_states (
        repository TEXT NOT NULL, pr_number INTEGER NOT NULL, token TEXT NOT NULL,
        phase TEXT NOT NULL, head_sha TEXT NOT NULL, branch TEXT NOT NULL, generation INTEGER NOT NULL,
        receipt_count INTEGER NOT NULL, position INTEGER NOT NULL, head_count INTEGER NOT NULL,
        head_position INTEGER NOT NULL, start_position INTEGER, sequence INTEGER, delivery_id TEXT, verified_at TEXT,
        PRIMARY KEY(repository, pr_number))""",
)


def _schema_seed(db: sqlite3.Connection) -> str | None:
    """Recognize only the complete worker-owned DDL, including the native index."""
    objects = {row[0] for row in db.execute("SELECT sql FROM sqlite_master WHERE lower(name) GLOB 'ci_ready_*'")}
    if not objects:
        return None
    if objects != set(_SCHEMA):
        raise ReadyUnavailable()
    row = db.execute("SELECT seed,total_events FROM ci_ready_source WHERE version=1").fetchone()
    if not row or not re.fullmatch("[0-9a-f]{32}", row[0]) or row[1] != db.execute("SELECT COUNT(*) FROM ci_ready_events").fetchone()[0]:
        raise ReadyUnavailable()
    return row[0]


def _deadline(db: sqlite3.Connection, seconds: float) -> Callable[[], bool]:
    deadline = time.monotonic() + seconds

    def expired() -> bool:
        return time.monotonic() > deadline

    db.set_progress_handler(expired, 5000)
    return expired


@contextmanager
def _database(path: Path, *, write: bool = False, identity: tuple[int, int] | None = None, seed: str | None = None) -> Iterator[sqlite3.Connection]:
    """Always reopen the native file. A reader cannot create, repair or migrate."""
    try:
        info = path.stat()
        if not ci_ready_enabled() or not path.is_file() or not info.st_mode & 0o444 or (write and not info.st_mode & 0o222):
            raise ReadyUnavailable()
        if identity is not None and identity != (info.st_dev, info.st_ino):
            raise ReadyUnavailable()
        uri = path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1 if write else 0)) as db, db:
            _deadline(db, 0.25)
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if seed is not None and _schema_seed(db) != seed:
                raise ReadyUnavailable()
            yield db
            if not ci_ready_enabled() or not os.path.samestat(info, path.stat()):
                raise ReadyUnavailable()
    except ReadyUnavailable:
        raise
    except Exception as exc:
        raise ReadyUnavailable("Worker decision storage unavailable") from exc


def _source(db: sqlite3.Connection, repository: str, seed: str | None) -> ReadyPage:
    # Bound handles already validated the seed in this same transaction.
    if seed is None:
        seed = _schema_seed(db)
    if not seed or not repository:
        raise ReadyUnavailable()
    source_id = uuid5(UUID(hex=seed), repository).hex
    row = db.execute("SELECT watermark FROM ci_ready_streams WHERE repository=?", (repository,)).fetchone()
    watermark = row[0] if row else 0
    # A missing interior row, a missing tail or an orphan stream is a gap.
    totals = db.execute("SELECT COUNT(*), COALESCE(MIN(sequence),1), COALESCE(MAX(sequence),0) FROM ci_ready_events WHERE repository=?", (repository,)).fetchone()
    if type(watermark) is not int or not 0 <= watermark <= _MAX or tuple(totals) != (watermark, 1, watermark):
        raise ReadyUnavailable()
    return ReadyPage(source_id, watermark, ())


def _event(row: sqlite3.Row) -> ReadyEvent:
    event = ReadyEvent(row["sequence"], row["event_id"], row["occurred_at"], row["repository"], row["pr_number"], row["head_sha"])
    if type(event.pr_number) is not int or event.pr_number <= 0 or type(event.sequence) is not int or event.sequence <= 0:
        raise ReadyUnavailable()
    if not re.fullmatch("evt_[0-9a-f]{32}", event.event_id) or not re.fullmatch("[0-9a-f]{40}", event.head_sha):
        raise ReadyUnavailable()
    if not event.occurred_at.endswith("Z") or datetime.fromisoformat(event.occurred_at).tzinfo is None:
        raise ReadyUnavailable()
    return event


def _completion(row: sqlite3.Row) -> Completion:
    """Refuse incomplete or mismatched operation metadata after reopening."""
    item = Completion(**json.loads(row["operation"]))
    if item.delivery_id != row["delivery_id"] or item.kind != row["event_type"] or not isinstance(item.context, str) or not item.context.strip() or type(item.operation) is not int or item.operation <= 0:
        raise ReadyUnavailable()
    if item.kind == "status":
        valid = item.publisher is None and item.conclusion == "success" and row["run_id"] == str(item.operation)
    else:
        valid = row["action"] == "completed" and item.conclusion == row["conclusion"] and item.conclusion in {"success", "neutral", "skipped"} and type(item.publisher) is int and item.publisher > 0
        if item.kind == "workflow_job":
            valid &= (str(item.run_id), item.run_attempt, str(item.job_id)) == (row["run_id"], row["run_attempt"], row["job_id"])
        else:
            valid &= item.kind == "check_run" and row["run_id"] == str(item.operation)
    if not valid:
        raise ReadyUnavailable()
    return item


def _pr_revision(db: sqlite3.Connection, repository: str, number: int) -> tuple[int, int]:
    pr = db.execute("SELECT COUNT(*), COALESCE(MAX(rowid),0) FROM github_deliveries WHERE repository=? AND entity_type='pr' AND entity_number=?", (repository, number)).fetchone()
    return pr[0], pr[1]


def _revision(db: sqlite3.Connection, repository: str, number: int, sha: str) -> tuple[int, int, int, int]:
    """Count persistent native evidence across coalescing, completion and restart."""
    # A SHA-only delivery can arrive before a watch or PR mapping exists.
    head = db.execute("SELECT COUNT(*), COALESCE(MAX(rowid),0) FROM ci_webhook_deliveries WHERE repository=? AND head_sha=?", (repository, sha)).fetchone()
    return *_pr_revision(db, repository, number), head[0], head[1]


def _unchanged(db: sqlite3.Connection, state: sqlite3.Row) -> bool:
    repository, number, head = state["repository"], state["pr_number"], state["head_sha"]
    prior = state["receipt_count"], state["position"], state["head_count"], state["head_position"]
    observed = _revision(db, repository, number, head)
    if any(current < saved for current, saved in zip(observed, prior, strict=True)):
        raise ReadyUnavailable("Native delivery history is incomplete")
    if observed != prior:
        return False
    return not db.execute("SELECT 1 FROM ci_pending_prs WHERE repository=? AND pr_number=?", (repository, number)).fetchone()


class CIReadyReader:
    """Read bounded committed worker events without triggering evaluation."""

    def __init__(self, repository: str, path: Path | None = None, *, identity: tuple[int, int] | None = None, seed: str | None = None) -> None:
        self.repository = repository
        self.path = path or invalidation_path()
        self._identity = identity
        self._seed = seed

    def watermark(self) -> ReadyPage:
        with _database(self.path, identity=self._identity, seed=self._seed) as db:
            return _source(db, self.repository, self._seed)

    def read(self, source_id: str, after: int, limit: int = 50) -> ReadyPage:
        if type(limit) is not int or not 1 <= limit <= 50 or type(after) is not int or not 0 <= after <= _MAX:
            raise ReadyUnavailable()
        with _database(self.path, identity=self._identity, seed=self._seed) as db:
            stream = _source(db, self.repository, self._seed)
            if stream.source_id != source_id or after > stream.watermark:
                raise ReadyUnavailable()
            events = tuple(_event(row) for row in db.execute("SELECT * FROM ci_ready_events WHERE repository=? AND sequence>? ORDER BY sequence LIMIT ?", (self.repository, after, limit)))
            if tuple(event.sequence for event in events) != tuple(range(after + 1, min(after + limit, stream.watermark) + 1)):
                raise ReadyUnavailable()
            return ReadyPage(source_id, stream.watermark, events)

    def current(self, source_id: str, event: ReadyEvent) -> bool:
        with _database(self.path, identity=self._identity, seed=self._seed) as db:
            if _source(db, self.repository, self._seed).source_id != source_id or event.repository != self.repository or type(event.sequence) is not int or type(event.pr_number) is not int:
                raise ReadyUnavailable()
            known = db.execute("SELECT * FROM ci_ready_events WHERE repository=? AND sequence=?", (self.repository, event.sequence)).fetchone()
            if known is None or _event(known) != event:
                raise ReadyUnavailable()
            state = db.execute("SELECT * FROM ci_ready_states WHERE repository=? AND pr_number=?", (self.repository, event.pr_number)).fetchone()
            if state is None or state["phase"] not in {"reserved", "pending", "fenced", "positive", "terminal"}:
                raise ReadyUnavailable()
            if state["phase"] != "positive" or state["sequence"] != event.sequence:
                return False
            if state["head_sha"] != event.head_sha or not state["branch"] or not state["verified_at"] or not state["delivery_id"] or not state["generation"]:
                raise ReadyUnavailable()
            evidence = db.execute(
                """SELECT r.operation,d.* FROM ci_ready_receipts r JOIN ci_webhook_deliveries d USING(repository, delivery_id)
                   JOIN github_deliveries g USING(repository, delivery_id)
                   WHERE r.repository=? AND r.delivery_id=? AND r.pr_number IN (0,?)
                     AND g.entity_type='pr' AND g.entity_number=? AND d.head_sha=? AND d.event_type=g.event_type""",
                (event.repository, state["delivery_id"], event.pr_number, event.pr_number, event.head_sha),
            ).fetchone()
            if not evidence:
                raise ReadyUnavailable()
            _completion(evidence)
            return _unchanged(db, state)
