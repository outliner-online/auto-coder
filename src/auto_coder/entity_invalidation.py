"""Durable, coalescing invalidations for authoritative GitHub reevaluation."""

import json
import math
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional, TypeVar

from .ci_ready import Completion, ci_ready_enabled
from .ci_ready_store import CIReadyStore
from .issue_provider_deferral import IssueProviderReadDeferral
from .logger_config import get_logger

logger = get_logger(__name__)
_WaitResult = TypeVar("_WaitResult")

ISSUE_STABILIZATION_SECONDS = 60
PROCESSING_FAILURE_BACKOFF_SECONDS = 60
CI_RECONCILIATION_SECONDS = 300
CI_CORRELATION_INTERVAL_SECONDS = 300
EXTERNAL_MERGE_APPROVAL_WAIT = "Awaiting retained open-PR approval"
EXTERNAL_MERGE_APPROVAL_RECHECK_SECONDS = 300
_PRODUCT_APPROVAL_RECHECK_REQUESTED = "Fresh evidence during product approval reconciliation"

# Leave the original deadline durable while a PR worker owns the observation.
# Scheduling, selection and the transaction after a probe must agree, otherwise
# the controller can spin on a blocked timer or race a newly started claim.
_SCHEDULABLE_WATCH = """w.active = 1 AND w.operational_block IS NULL
    AND NOT EXISTS (SELECT 1 FROM entity_invalidations e
                    WHERE e.repository = w.repository AND e.entity_type = 'pr'
                      AND e.entity_number = w.pr_number AND e.state = 'processing')"""


def issue_stabilization_deadline(created_at: str) -> Optional[float]:
    """Return the shared creation-anchored eligibility deadline for an Issue."""
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (created + timedelta(seconds=ISSUE_STABILIZATION_SECONDS)).timestamp()


@dataclass(frozen=True)
class EntityIdentity:
    repository: str
    entity_type: str
    number: int

    def __post_init__(self) -> None:
        if self.entity_type not in {"issue", "pr", "dependency"}:
            raise ValueError("entity_type must be 'issue', 'pr', or 'dependency'")
        if not self.repository or self.number <= 0:
            raise ValueError("repository and a positive entity number are required")


@dataclass(frozen=True)
class ClaimedInvalidation:
    identity: EntityIdentity
    generation: int
    urgent_admission: bool = False


class InvalidationDisposition(str, Enum):
    """The actual committed-transition classification of one `invalidate()` call.

    Observed at the same state-owning boundary that performs the durable
    transition (never guessed from the legacy Boolean, timestamps, or queue
    length): `NEW_PENDING` means no row existed for this identity before this
    transition; `COALESCED` means an existing dirty/queued row absorbed this
    invalidation without requiring a processing follow-up; `FOLLOWUP_REQUIRED`
    means the identity was already `processing` and this call advanced its
    generation so the in-flight worker's `complete()` will re-queue it.
    """

    NEW_PENDING = "new_pending"
    COALESCED = "coalesced"
    FOLLOWUP_REQUIRED = "followup_required"


@dataclass(frozen=True)
class InvalidationTransition:
    """The richer result of one `invalidate()` attempt.

    `accepted` is exactly the legacy Boolean (`False` only for a duplicate
    delivery). `disposition` is `None` when `accepted` is `False`; otherwise
    it is the actual observed transition, never inferred after the fact.
    """

    accepted: bool
    disposition: Optional[InvalidationDisposition] = None


@dataclass(frozen=True)
class ReevaluationReceipt:
    """Immutable evidence that one management command entered the durable queue."""

    schema_version: int
    operation_id: str
    repository: str
    channel: str
    target_type: str
    target_number: int
    requested_process_run_id: str
    requested_deployment_generation: str
    accepting_process_run_id: str
    accepting_deployment_generation: str
    accepted_at: str
    disposition: InvalidationDisposition
    generation: int
    outcome: str = "accepted_for_reevaluation"


class ReevaluationOperationConflict(ValueError):
    """An operation identifier is already bound to a different command."""


class CompletionOutcome(str, Enum):
    """The actual committed-transition classification of one `complete()` call.

    `CLEARED` means the claimed generation was the latest and the identity's
    row was removed: no further work is pending. `FOLLOWUP_PENDING` means a
    newer generation had already been recorded while this claim was
    processing, so the identity was returned to `dirty` for a follow-up
    attempt (the legacy `True` case). `STALE_NO_OP` means the claim no longer
    matched the current row (already completed, released, or claimed by a
    different generation) -- this call committed nothing and must never be
    reported as a successful completion.
    """

    CLEARED = "cleared"
    FOLLOWUP_PENDING = "followup_pending"
    STALE_NO_OP = "stale_no_op"


@dataclass(frozen=True)
class CompletionTransition:
    """The richer result of one `complete()` attempt.

    `has_followup` is exactly the legacy Boolean. `latest_generation` is the
    generation observed to remain pending when `outcome` is
    `FOLLOWUP_PENDING`; it is `None` otherwise.
    """

    outcome: CompletionOutcome
    has_followup: bool
    latest_generation: Optional[int] = None


@dataclass(frozen=True)
class DeferredInvalidation:
    """Persisted admission wait for one authoritative reevaluation."""

    identity: EntityIdentity
    generation: int
    retry_not_before: float
    reason: str
    api_origin: Optional[str] = None


@dataclass(frozen=True)
class GitHubDeliveryMetadata:
    delivery_id: str
    identity: EntityIdentity
    event_type: Optional[str] = None
    action: Optional[str] = None


@dataclass(frozen=True)
class CIWebhookDelivery:
    repository: str
    delivery_id: str
    event_type: str
    action: Optional[str]
    pull_request_numbers: tuple[int, ...]
    head_sha: Optional[str]
    workflow_id: Optional[str] = None
    run_id: Optional[str] = None
    run_attempt: Optional[int] = None
    job_id: Optional[str] = None
    conclusion: Optional[str] = None
    completion: Optional[Completion] = None


class DurableInvalidationQueue:
    """SQLite-backed dirty-entity set with generation-based in-flight coalescing."""

    def __init__(self, path: Path, *, for_ci_watch: bool = False) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(path, check_same_thread=False)
        try:
            native = path.stat() if ci_ready_enabled() and str(path) != ":memory:" else None
        except OSError:
            native = None
            logger.warning("CI readiness file identity unavailable")
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.Lock()
        # A standalone watch may be the first opener of a new or legacy queue.
        # SQLite advances schema_version for actual DDL, not IF NOT EXISTS no-ops.
        prior_schema = self._connection.execute("PRAGMA schema_version").fetchone() if for_ci_watch else None
        self._connection.executescript("""
            CREATE TABLE IF NOT EXISTS entity_invalidations (
                repository TEXT NOT NULL,
                entity_type TEXT NOT NULL CHECK(entity_type IN ('issue', 'pr', 'dependency')),
                entity_number INTEGER NOT NULL,
                generation INTEGER NOT NULL,
                claimed_generation INTEGER,
                state TEXT NOT NULL CHECK(state IN ('dirty', 'queued', 'processing')),
                not_before REAL,
                retry_not_before REAL,
                deferral_reason TEXT,
                deferral_api_origin TEXT,
                urgent_admission INTEGER NOT NULL DEFAULT 0 CHECK(urgent_admission IN (0, 1)),
                PRIMARY KEY(repository, entity_type, entity_number)
            );
            CREATE TABLE IF NOT EXISTS github_deliveries (
                repository TEXT NOT NULL,
                delivery_id TEXT NOT NULL,
                entity_type TEXT NOT NULL CHECK(entity_type IN ('issue', 'pr', 'dependency')),
                entity_number INTEGER NOT NULL,
                event_type TEXT,
                action TEXT,
                PRIMARY KEY(repository, delivery_id, entity_type, entity_number)
            );
            CREATE TABLE IF NOT EXISTS registered_open_pull_requests (
                repository TEXT NOT NULL,
                number INTEGER NOT NULL,
                PRIMARY KEY(repository, number)
            );
            CREATE TABLE IF NOT EXISTS legacy_github_deliveries (
                repository TEXT NOT NULL,
                delivery_id TEXT NOT NULL,
                PRIMARY KEY(repository, delivery_id)
            );
            CREATE TABLE IF NOT EXISTS ci_webhook_deliveries (
                repository TEXT NOT NULL, delivery_id TEXT NOT NULL,
                event_type TEXT NOT NULL, action TEXT, head_sha TEXT,
                workflow_id TEXT, run_id TEXT, run_attempt INTEGER,
                job_id TEXT, conclusion TEXT, received_at REAL NOT NULL,
                PRIMARY KEY(repository, delivery_id)
            );
            CREATE TABLE IF NOT EXISTS ci_delivery_targets (
                repository TEXT NOT NULL, delivery_id TEXT NOT NULL,
                pr_number INTEGER NOT NULL, applied INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(repository, delivery_id, pr_number),
                FOREIGN KEY(repository, delivery_id) REFERENCES ci_webhook_deliveries(repository, delivery_id)
            );
            CREATE TABLE IF NOT EXISTS ci_provisional_wakes (
                repository TEXT NOT NULL, delivery_id TEXT NOT NULL,
                pr_number INTEGER NOT NULL, applied INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(repository, delivery_id, pr_number),
                FOREIGN KEY(repository, delivery_id) REFERENCES ci_webhook_deliveries(repository, delivery_id)
            );
            CREATE TABLE IF NOT EXISTS ci_pending_prs (
                repository TEXT NOT NULL, pr_number INTEGER NOT NULL,
                observation_epoch INTEGER NOT NULL, first_seen REAL NOT NULL,
                latest_seen REAL NOT NULL, eligible_at REAL NOT NULL,
                PRIMARY KEY(repository, pr_number)
            );
            CREATE TABLE IF NOT EXISTS ci_correlations (
                repository TEXT NOT NULL, head_sha TEXT NOT NULL,
                observation_epoch INTEGER NOT NULL, first_seen REAL NOT NULL,
                latest_seen REAL NOT NULL, eligible_at REAL NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending', 'processing')),
                PRIMARY KEY(repository, head_sha)
            );
            CREATE TABLE IF NOT EXISTS ci_correlation_schedule (
                repository TEXT NOT NULL, head_sha TEXT NOT NULL,
                not_before REAL NOT NULL,
                PRIMARY KEY(repository, head_sha)
            );
            CREATE TABLE IF NOT EXISTS ci_watches (
                repository TEXT NOT NULL, pr_number INTEGER NOT NULL,
                head_sha TEXT NOT NULL, workflow_id TEXT NOT NULL DEFAULT '',
                run_id TEXT, run_number INTEGER, run_attempt INTEGER,
                observation_availability TEXT NOT NULL DEFAULT 'unavailable',
                observation_epoch INTEGER NOT NULL DEFAULT 0,
                last_attempt_at REAL, next_reconcile_at REAL NOT NULL,
                publication_state TEXT NOT NULL DEFAULT 'none',
                throttle_attempts INTEGER NOT NULL DEFAULT 0,
                operational_block TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(repository, pr_number, head_sha, workflow_id)
            );
            CREATE TABLE IF NOT EXISTS management_reevaluations (
                operation_id TEXT PRIMARY KEY,
                canonical_payload TEXT NOT NULL,
                repository TEXT NOT NULL,
                channel TEXT NOT NULL,
                target_type TEXT NOT NULL CHECK(target_type IN ('issue', 'pr')),
                target_number INTEGER NOT NULL,
                requested_process_run_id TEXT NOT NULL,
                requested_deployment_generation TEXT NOT NULL,
                accepting_process_run_id TEXT NOT NULL,
                accepting_deployment_generation TEXT NOT NULL,
                accepted_at TEXT NOT NULL,
                disposition TEXT NOT NULL,
                generation INTEGER NOT NULL
            );
            """)
        schema = self._connection.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'entity_invalidations'").fetchone()[0]
        if "'queued'" not in schema:
            # Migrate databases created by the first durable-queue release.
            self._connection.executescript("""
                ALTER TABLE entity_invalidations RENAME TO entity_invalidations_v1;
                CREATE TABLE entity_invalidations (
                    repository TEXT NOT NULL,
                    entity_type TEXT NOT NULL CHECK(entity_type IN ('issue', 'pr')),
                    entity_number INTEGER NOT NULL,
                    generation INTEGER NOT NULL,
                    claimed_generation INTEGER,
                    state TEXT NOT NULL CHECK(state IN ('dirty', 'queued', 'processing')),
                    not_before REAL,
                    PRIMARY KEY(repository, entity_type, entity_number)
                );
                INSERT INTO entity_invalidations(repository, entity_type, entity_number,
                    generation, claimed_generation, state)
                    SELECT * FROM entity_invalidations_v1;
                DROP TABLE entity_invalidations_v1;
                """)

        # Dependency reevaluation is represented by one coalescing repository
        # obligation.  Rebuild older CHECK-constrained databases before that
        # identity can be persisted.
        schema = self._connection.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'entity_invalidations'").fetchone()[0]
        if "'dependency'" not in schema:
            self._connection.executescript("""
                ALTER TABLE entity_invalidations RENAME TO entity_invalidations_v2;
                CREATE TABLE entity_invalidations (
                    repository TEXT NOT NULL,
                    entity_type TEXT NOT NULL CHECK(entity_type IN ('issue', 'pr', 'dependency')),
                    entity_number INTEGER NOT NULL, generation INTEGER NOT NULL,
                    claimed_generation INTEGER,
                    state TEXT NOT NULL CHECK(state IN ('dirty', 'queued', 'processing')),
                    not_before REAL, urgent_admission INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(repository, entity_type, entity_number)
                );
                INSERT INTO entity_invalidations(
                    repository, entity_type, entity_number, generation,
                    claimed_generation, state, not_before, urgent_admission
                )
                SELECT repository, entity_type, entity_number, generation,
                    claimed_generation, state, not_before, 0
                FROM entity_invalidations_v2;
                DROP TABLE entity_invalidations_v2;
                """)

        invalidation_columns = {row[1] for row in self._connection.execute("PRAGMA table_info(entity_invalidations)")}
        if "not_before" not in invalidation_columns:
            self._connection.execute("ALTER TABLE entity_invalidations ADD COLUMN not_before REAL")
        if "urgent_admission" not in invalidation_columns:
            self._connection.execute("ALTER TABLE entity_invalidations ADD COLUMN urgent_admission INTEGER NOT NULL DEFAULT 0")
        if "retry_not_before" not in invalidation_columns:
            self._connection.execute("ALTER TABLE entity_invalidations ADD COLUMN retry_not_before REAL")
        if "deferral_reason" not in invalidation_columns:
            self._connection.execute("ALTER TABLE entity_invalidations ADD COLUMN deferral_reason TEXT")
        if "deferral_api_origin" not in invalidation_columns:
            self._connection.execute("ALTER TABLE entity_invalidations ADD COLUMN deferral_api_origin TEXT")
        if "capacity_waiting" not in invalidation_columns:
            self._connection.execute("ALTER TABLE entity_invalidations ADD COLUMN capacity_waiting INTEGER NOT NULL DEFAULT 0")
        ci_delivery_columns = {row[1] for row in self._connection.execute("PRAGMA table_info(ci_webhook_deliveries)")}
        if "correlation_pending" not in ci_delivery_columns:
            with self._connection:
                self._connection.execute("BEGIN IMMEDIATE")
                self._connection.execute("ALTER TABLE ci_webhook_deliveries ADD COLUMN correlation_pending INTEGER NOT NULL DEFAULT 0")
        for column in ("job_id", "conclusion"):
            if column not in ci_delivery_columns:
                self._connection.execute(f"ALTER TABLE ci_webhook_deliveries ADD COLUMN {column} TEXT")

        watch_columns = {row[1] for row in self._connection.execute("PRAGMA table_info(ci_watches)")}
        for column in ("batch_first_seen", "batch_watchdog_at"):
            if column not in watch_columns:
                self._connection.execute(f"ALTER TABLE ci_watches ADD COLUMN {column} REAL")

        delivery_columns = {row[1] for row in self._connection.execute("PRAGMA table_info(github_deliveries)")}
        if "entity_type" not in delivery_columns:
            # Preserve old delivery IDs as repository-wide deduplication
            # tombstones because the previous schema did not record entities.
            self._connection.executescript("""
                INSERT OR IGNORE INTO legacy_github_deliveries(repository, delivery_id)
                    SELECT repository, delivery_id FROM github_deliveries;
                DROP TABLE github_deliveries;
                CREATE TABLE github_deliveries (
                    repository TEXT NOT NULL, delivery_id TEXT NOT NULL,
                    entity_type TEXT NOT NULL CHECK(entity_type IN ('issue', 'pr')),
                    entity_number INTEGER NOT NULL, event_type TEXT, action TEXT,
                    PRIMARY KEY(repository, delivery_id, entity_type, entity_number)
                );
                """)
            legacy_rows = self._connection.execute("SELECT repository, delivery_id FROM legacy_github_deliveries").fetchall()
            with self._connection:
                self._connection.executemany(
                    "INSERT OR IGNORE INTO legacy_github_deliveries(repository, delivery_id) VALUES (?, ?)",
                    ((repository, self._raw_legacy_delivery_id(delivery_id)) for repository, delivery_id in legacy_rows),
                )
        delivery_schema = self._connection.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'github_deliveries'").fetchone()[0]
        if "'dependency'" not in delivery_schema:
            self._connection.executescript("""
                ALTER TABLE github_deliveries RENAME TO github_deliveries_v2;
                CREATE TABLE github_deliveries (
                    repository TEXT NOT NULL, delivery_id TEXT NOT NULL,
                    entity_type TEXT NOT NULL CHECK(entity_type IN ('issue', 'pr', 'dependency')),
                    entity_number INTEGER NOT NULL, event_type TEXT, action TEXT,
                    PRIMARY KEY(repository, delivery_id, entity_type, entity_number)
                );
                INSERT INTO github_deliveries SELECT * FROM github_deliveries_v2;
                DROP TABLE github_deliveries_v2;
                """)
        try:
            self._connection.execute("CREATE INDEX IF NOT EXISTS github_delivery_entity_events ON github_deliveries(repository,entity_type,entity_number,event_type)")
        except sqlite3.Error:
            pass  # Optional negative-reuse indexing cannot gate queue initialization.
        if not for_ci_watch or prior_schema != self._connection.execute("PRAGMA schema_version").fetchone():
            self._reconcile_ci_correlations()
        self._queue_path = path.absolute()
        self.readiness: CIReadyStore | None = None
        self._readiness_thread: threading.Thread | None = None
        if native is not None:
            try:
                identity = native.st_dev, native.st_ino
                # Scheduling hint only. Recheck all objects under the writer lock.
                if not self._connection.execute("SELECT 1 FROM sqlite_master WHERE lower(name) GLOB 'ci_ready_*' LIMIT 1").fetchone() and self._connection.execute("SELECT 1 FROM ci_webhook_deliveries LIMIT 1").fetchone():
                    self._readiness_thread = threading.Thread(target=self._open_readiness, args=(identity,), daemon=True)
                    self._readiness_thread.start()
                else:
                    self._open_readiness(identity)
            except (OSError, RuntimeError, sqlite3.Error):
                logger.warning("CI readiness initialization unavailable")
        self._ci_waits_available = str(path) != ":memory:" and bool(self._with_ci_waits(lambda _: True, initialize=True))

    def _open_readiness(self, identity: tuple[int, int]) -> None:
        self.readiness = CIReadyStore.open(self._queue_path, identity=identity)

    def _with_ci_waits(self, operation: Callable[[sqlite3.Connection], _WaitResult], *, initialize: bool = False) -> Optional[_WaitResult]:
        """Never attach comparison storage to the queue or wait for its locks."""
        columns = """(
                repository TEXT NOT NULL, pr_number INTEGER NOT NULL,
                head_sha TEXT NOT NULL, workflow_id TEXT NOT NULL,
                observation_epoch INTEGER NOT NULL, last_attempt_at REAL,
                next_reconcile_at REAL NOT NULL, fingerprint TEXT NOT NULL,
                PRIMARY KEY(repository, pr_number, head_sha, workflow_id)
            )"""
        try:
            side = Path(str(self._queue_path.resolve()) + ".ci-waits")
            directory = side.resolve().parent
            if not directory.stat().st_mode & 0o222 or not os.access(directory, os.W_OK):
                raise PermissionError("CI comparison journal directory is not writable")
            if side.exists() and (not side.is_file() or not side.stat().st_mode & 0o222):
                raise PermissionError("CI comparison file is read-only")
            # Only startup may initialize a new file. Reopen for every operation
            # so an unlinked file or a revoked permission cannot supply evidence.
            uri = side.as_uri() + ("?mode=rwc" if initialize else "?mode=rw")
            with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db, db:
                db.execute("BEGIN" if initialize else "BEGIN IMMEDIATE")
                if initialize and db.execute("PRAGMA page_count").fetchone()[0] == 0:
                    db.execute("CREATE TABLE ci_waits " + columns)
                schema = db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL LIMIT 2").fetchall()
                if schema != [("CREATE TABLE ci_waits " + columns,)]:
                    raise sqlite3.DatabaseError("Unrecognized CI comparison schema")
                db.execute("DELETE FROM ci_waits WHERE 0")
                return operation(db)
        except Exception as exc:
            # Only comparison I/O runs inside this boundary. Native SQL errors
            # must still propagate and roll back the queue transaction.
            logger.warning(f"CI wait evidence unavailable, retaining ordinary admission: {exc}")
            return None

    def _reconcile_ci_correlations(self) -> None:
        """Resume normal legacy handoffs without reinterpreting settled history."""
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            # A scope's epoch counts its deduplicated numberless receipts.
            # They are the newest unmapped receipts for that repository/SHA:
            # legacy completion atomically maps them all (or settles empty)
            # and deletes the scope. Use insertion order, not wall-clock time,
            # so older settled-empty receipts cannot reenter a later scope.
            self._connection.execute("""WITH ranked AS (
                SELECT d.rowid AS receipt_rowid, c.observation_epoch,
                    ROW_NUMBER() OVER (PARTITION BY d.repository, d.head_sha ORDER BY d.rowid DESC) AS position
                FROM ci_webhook_deliveries d JOIN ci_correlations c
                    ON c.repository = d.repository AND c.head_sha = d.head_sha
                WHERE NOT EXISTS (SELECT 1 FROM ci_delivery_targets t
                    WHERE t.repository = d.repository AND t.delivery_id = d.delivery_id))
                UPDATE ci_webhook_deliveries SET correlation_pending = rowid IN (
                    SELECT receipt_rowid FROM ranked WHERE position <= observation_epoch)
                WHERE correlation_pending = 1 OR EXISTS (SELECT 1 FROM ci_correlations c
                    WHERE c.repository = ci_webhook_deliveries.repository
                      AND c.head_sha = ci_webhook_deliveries.head_sha)""")
            self._connection.execute("""UPDATE ci_provisional_wakes SET applied = 1
                WHERE applied = 0 AND EXISTS (SELECT 1 FROM ci_delivery_targets t
                    WHERE t.repository = ci_provisional_wakes.repository
                      AND t.delivery_id = ci_provisional_wakes.delivery_id
                      AND t.pr_number = ci_provisional_wakes.pr_number AND t.applied = 1)""")
            # Legacy promotion can consume the batch without marking our
            # provisional pair. Requeue that unacknowledged wake once; normal
            # candidate promotion always marks the pair in the same transaction.
            self._connection.execute("""INSERT INTO ci_pending_prs
                SELECT p.repository, p.pr_number, COUNT(*), MIN(d.received_at), MAX(d.received_at),
                    MIN(MIN(d.received_at) + 10, MAX(d.received_at) + 2)
                FROM ci_provisional_wakes p JOIN ci_webhook_deliveries d USING(repository, delivery_id)
                WHERE p.applied = 0 AND NOT EXISTS (SELECT 1 FROM ci_pending_prs b
                    WHERE b.repository = p.repository AND b.pr_number = p.pr_number)
                GROUP BY p.repository, p.pr_number""")
            # Preserve both candidate success floors and legacy retry deadlines.
            self._connection.execute("""INSERT INTO ci_correlation_schedule
                SELECT repository, head_sha, eligible_at FROM ci_correlations WHERE 1
                ON CONFLICT(repository, head_sha) DO UPDATE
                SET not_before = MAX(not_before, excluded.not_before)""")
            self._connection.execute("""UPDATE ci_correlations SET eligible_at = MAX(eligible_at,
                (SELECT not_before FROM ci_correlation_schedule s
                 WHERE s.repository = ci_correlations.repository AND s.head_sha = ci_correlations.head_sha))""")

    @staticmethod
    def _receipt(row: tuple[Any, ...]) -> ReevaluationReceipt:
        operation_id, raw_payload, repository, channel, target_type, target_number = row[:6]
        requested_process, requested_deployment, accepting_process, accepting_deployment = row[6:10]
        accepted_at, raw_disposition, generation = row[10:13]
        strings = (operation_id, repository, channel, requested_process, requested_deployment, accepting_process, accepting_deployment, accepted_at)
        if any(not isinstance(value, str) or not value for value in strings):
            raise ValueError("management reevaluation receipt contains an invalid identity")
        if target_type not in {"issue", "pr"} or isinstance(target_number, bool) or not isinstance(target_number, int) or target_number <= 0:
            raise ValueError("management reevaluation receipt contains an invalid target")
        if isinstance(generation, bool) or not isinstance(generation, int) or generation <= 0:
            raise ValueError("management reevaluation receipt contains an invalid generation")
        if not isinstance(raw_payload, str) or not isinstance(raw_disposition, str):
            raise ValueError("management reevaluation receipt contains invalid encoded values")
        try:
            accepted_timestamp = datetime.fromisoformat(accepted_at)
            disposition = InvalidationDisposition(raw_disposition)
            payload = json.loads(raw_payload)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("management reevaluation receipt is corrupt") from exc
        if accepted_timestamp.tzinfo is None:
            raise ValueError("management reevaluation receipt contains an invalid timestamp")
        expected_payload = {
            "channel": channel,
            "expected_deployment_generation": requested_deployment,
            "expected_process_run_id": requested_process,
            "repository": repository,
            "target": {"number": target_number, "type": target_type},
        }
        if payload != expected_payload:
            raise ValueError("management reevaluation receipt canonical payload is inconsistent")
        return ReevaluationReceipt(1, operation_id, repository, channel, target_type, target_number, requested_process, requested_deployment, accepting_process, accepting_deployment, accepted_at, disposition, generation)

    def get_reevaluation_receipt(self, operation_id: str) -> Optional[ReevaluationReceipt]:
        """Read authoritative admission evidence without consulting queue appearance."""
        with self._lock:
            row = self._connection.execute(
                """SELECT operation_id, canonical_payload, repository, channel,
                          target_type, target_number, requested_process_run_id,
                          requested_deployment_generation, accepting_process_run_id,
                          accepting_deployment_generation, accepted_at, disposition, generation
                   FROM management_reevaluations WHERE operation_id = ?""",
                (operation_id,),
            ).fetchone()
        return None if row is None else self._receipt(row)

    def accept_management_reevaluation(
        self,
        *,
        operation_id: str,
        repository: str,
        channel: str,
        target: EntityIdentity,
        requested_process_run_id: str,
        requested_deployment_generation: str,
        accepting_process_run_id: str,
        accepting_deployment_generation: str,
        associated_prs: tuple[int, ...] = (),
    ) -> tuple[ReevaluationReceipt, bool]:
        """Atomically bind a command receipt and all of its queue transitions."""
        payload = json.dumps(
            {
                "channel": channel,
                "expected_deployment_generation": requested_deployment_generation,
                "expected_process_run_id": requested_process_run_id,
                "repository": repository,
                "target": {"number": target.number, "type": target.entity_type},
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        accepted_at = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connection:
            existing = self._connection.execute(
                """SELECT operation_id, canonical_payload, repository, channel,
                          target_type, target_number, requested_process_run_id,
                          requested_deployment_generation, accepting_process_run_id,
                          accepting_deployment_generation, accepted_at, disposition, generation
                   FROM management_reevaluations WHERE operation_id = ?""",
                (operation_id,),
            ).fetchone()
            if existing is not None:
                if str(existing[1]) != payload:
                    raise ReevaluationOperationConflict(operation_id)
                return self._receipt(existing), True

            disposition, generation = self._management_invalidate(target)
            for number in sorted(set(associated_prs)):
                self._management_invalidate(EntityIdentity(repository, "pr", number))
            if target.entity_type == "issue":
                self._connection.execute(
                    """UPDATE entity_invalidations SET retry_not_before = NULL, deferral_reason = NULL
                       WHERE repository = ? AND state = 'dirty'
                         AND deferral_reason = 'cached_dependency_wait'""",
                    (repository,),
                )
            self._connection.execute(
                """INSERT INTO management_reevaluations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (operation_id, payload, repository, channel, target.entity_type, target.number, requested_process_run_id, requested_deployment_generation, accepting_process_run_id, accepting_deployment_generation, accepted_at, disposition.value, generation),
            )
            receipt = ReevaluationReceipt(
                1,
                operation_id,
                repository,
                channel,
                target.entity_type,
                target.number,
                requested_process_run_id,
                requested_deployment_generation,
                accepting_process_run_id,
                accepting_deployment_generation,
                accepted_at,
                disposition,
                generation,
            )
            return receipt, False

    def _management_invalidate(self, identity: EntityIdentity) -> tuple[InvalidationDisposition, int]:
        row = self._connection.execute(
            """SELECT state, generation FROM entity_invalidations
               WHERE repository = ? AND entity_type = ? AND entity_number = ?""",
            (identity.repository, identity.entity_type, identity.number),
        ).fetchone()
        self._connection.execute(
            """INSERT INTO entity_invalidations(repository, entity_type, entity_number, generation, state)
               VALUES (?, ?, ?, 1, 'dirty')
               ON CONFLICT(repository, entity_type, entity_number) DO UPDATE SET
                 generation = CASE WHEN state = 'processing' THEN generation + 1 ELSE generation END""",
            (identity.repository, identity.entity_type, identity.number),
        )
        self._release_passive_product_wait(identity)
        if row is None:
            return InvalidationDisposition.NEW_PENDING, 1
        disposition = InvalidationDisposition.FOLLOWUP_REQUIRED if row[0] == "processing" else InvalidationDisposition.COALESCED
        return disposition, int(row[1]) + (1 if row[0] == "processing" else 0)

    def _release_passive_product_wait(self, identity: EntityIdentity) -> None:
        """Inside an intake transaction, revoke only the unchanged approval wait."""
        if identity.entity_type == "pr":
            # The existing reason field carries a one-evaluation wake marker;
            # no shared-queue schema change or native evidence is manufactured.
            # An independent future retry retains both its reason and deadline.
            self._connection.execute(
                """UPDATE entity_invalidations
                   SET retry_not_before = CASE WHEN deferral_reason = ? THEN NULL ELSE retry_not_before END,
                       deferral_api_origin = CASE WHEN deferral_reason = ? THEN NULL ELSE deferral_api_origin END,
                       deferral_reason = CASE
                           WHEN state = 'processing' AND
                               (deferral_reason = ? OR retry_not_before IS NULL OR retry_not_before <= ?)
                           THEN ?
                           WHEN deferral_reason = ? THEN NULL
                           ELSE deferral_reason END
                   WHERE repository = ? AND entity_type = 'pr' AND entity_number = ?
                   """,
                (EXTERNAL_MERGE_APPROVAL_WAIT, EXTERNAL_MERGE_APPROVAL_WAIT, EXTERNAL_MERGE_APPROVAL_WAIT, time.time(), _PRODUCT_APPROVAL_RECHECK_REQUESTED, EXTERNAL_MERGE_APPROVAL_WAIT, identity.repository, identity.number),
            )

    def accept_ci_delivery(self, delivery: CIWebhookDelivery, now: Optional[float] = None) -> bool:
        """Atomically retain a CI delivery and advance its durable observation scopes."""
        received = time.time() if now is None else now
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """INSERT OR IGNORE INTO ci_webhook_deliveries
                   (repository, delivery_id, event_type, action, head_sha,
                    workflow_id, run_id, run_attempt, job_id, conclusion, received_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (delivery.repository, delivery.delivery_id, delivery.event_type, delivery.action, delivery.head_sha, delivery.workflow_id, delivery.run_id, delivery.run_attempt, delivery.job_id, delivery.conclusion, received),
            )
            if cursor.rowcount == 0:
                return False
            # Local watches route a wake, never settle authoritative membership.
            numbers = set(delivery.pull_request_numbers)
            if delivery.head_sha:
                numbers.update(
                    row[0]
                    for row in self._connection.execute(
                        "SELECT DISTINCT pr_number FROM ci_watches WHERE repository = ? AND head_sha = ? AND active = 1",
                        (delivery.repository, delivery.head_sha),
                    )
                )
            for number in sorted(numbers):
                target_table = "ci_delivery_targets" if delivery.pull_request_numbers else "ci_provisional_wakes"
                self._connection.execute(
                    f"INSERT INTO {target_table}(repository, delivery_id, pr_number) VALUES (?, ?, ?)",
                    (delivery.repository, delivery.delivery_id, number),
                )
                prior_batch = self._connection.execute("SELECT first_seen FROM ci_pending_prs WHERE repository = ? AND pr_number = ?", (delivery.repository, number)).fetchone()
                self._advance_ci_pr(delivery.repository, number, received)
                # A webhook is invalidation evidence, not a result.  Move the
                # matching durable observation obligation to the same quiet
                # window; the consumer will still perform an authoritative read.
                self._advance_ci_batch_watches(delivery, number, received, prior_batch is None)
            if not delivery.pull_request_numbers and delivery.head_sha:
                self._connection.execute(
                    "UPDATE ci_webhook_deliveries SET correlation_pending = 1 WHERE repository = ? AND delivery_id = ?",
                    (delivery.repository, delivery.delivery_id),
                )
                schedule = self._connection.execute(
                    "SELECT not_before FROM ci_correlation_schedule WHERE repository = ? AND head_sha = ?",
                    (delivery.repository, delivery.head_sha),
                ).fetchone()
                not_before = float(schedule[0]) if schedule else 0.0
                self._connection.execute(
                    """INSERT INTO ci_correlations(repository, head_sha, observation_epoch,
                           first_seen, latest_seen, eligible_at, state)
                       VALUES (?, ?, 1, ?, ?, ?, 'pending')
                       ON CONFLICT(repository, head_sha) DO UPDATE SET
                           observation_epoch = observation_epoch + 1,
                           latest_seen = excluded.latest_seen,
                           eligible_at = MAX(?, MIN(first_seen + 10, excluded.latest_seen + 2)),
                           state = 'pending'""",
                    (delivery.repository, delivery.head_sha, received, received, max(received + 2, not_before), not_before),
                )
            try:
                from .util.gh_cache import evict_github_entity_cache

                for number in numbers.difference(delivery.pull_request_numbers):
                    evict_github_entity_cache(delivery.repository, "pr", number)
            except Exception as exc:
                logger.debug(f"Failed to evict locally routed CI PR cache: {exc}")
        if self.readiness is not None and delivery.completion is not None and delivery.completion.delivery_id == delivery.delivery_id:
            self.readiness.retain(delivery.repository, delivery.pull_request_numbers, delivery.completion)
        return True

    def ci_recovery_signal_state(self, repository: str, head_sha: str) -> tuple[bool, bool]:
        """Report delivered event capability and a retained cancellation signal.

        Neither fact authorizes a rerun. The ordinary PR evaluator must still
        freshly establish the exact native run, attempt and job before writing.
        Missing individual notifications use its existing bounded CI watch.
        """
        with self._lock:
            events = {
                row[0]
                for row in self._connection.execute(
                    """SELECT DISTINCT event_type FROM ci_webhook_deliveries
                       WHERE repository = ? AND action = 'completed'
                         AND run_id IS NOT NULL
                         AND (event_type = 'workflow_run'
                              OR (event_type = 'workflow_job' AND job_id IS NOT NULL))""",
                    (repository,),
                )
            }
            candidate = self._connection.execute(
                """SELECT 1 FROM ci_webhook_deliveries
                   WHERE repository = ? AND head_sha = ?
                     AND event_type = 'workflow_job' AND action = 'completed'
                     AND conclusion = 'cancelled' AND run_id IS NOT NULL
                     AND job_id IS NOT NULL AND run_attempt > 0 LIMIT 1""",
                (repository, head_sha),
            ).fetchone()
        return {"workflow_job", "workflow_run"}.issubset(events), candidate is not None

    def _advance_ci_batch_watches(self, delivery: CIWebhookDelivery, number: int, received: float, new_batch: bool) -> None:
        """Bind only an exactly headed webhook's own batch, keeping its old clock.

        Called inside the intake transaction. Unknown/mixed-head batches,
        restored legacy rows and independent clock changes stay conservative.
        Every delivery still advances the epoch, independently of scheduling.
        """
        first_seen, eligible_at = self._connection.execute("SELECT first_seen, eligible_at FROM ci_pending_prs WHERE repository = ? AND pr_number = ?", (delivery.repository, number)).fetchone()
        rows = self._connection.execute("SELECT head_sha, workflow_id, next_reconcile_at, operational_block, batch_first_seen, batch_watchdog_at FROM ci_watches WHERE repository = ? AND pr_number = ? AND active = 1", (delivery.repository, number)).fetchall()
        for head, workflow, next_at, block, bound_batch, bound_watchdog in rows:
            watchdog = None
            if delivery.head_sha == head and block is None:
                if new_batch:
                    watchdog = next_at
                elif bound_batch == first_seen and bound_watchdog is not None:
                    watchdog = bound_watchdog
            original_trigger = bound_batch + 2 if bound_batch is not None else next_at
            scheduled = min(watchdog, eligible_at) if watchdog is not None else min(next_at, original_trigger, received + 2)
            self._connection.execute(
                """UPDATE ci_watches SET observation_epoch = observation_epoch + 1,
                       next_reconcile_at = ?, batch_first_seen = ?, batch_watchdog_at = ?
                   WHERE repository = ? AND pr_number = ? AND head_sha = ? AND workflow_id = ?""",
                (scheduled, first_seen if watchdog is not None else None, watchdog, delivery.repository, number, head, workflow),
            )

    def ensure_ci_watch(self, repository: str, pr_number: int, head_sha: str, workflow_id: str = "", *, now: Optional[float] = None) -> bool:
        """Durably create a targeted CI obligation without weakening an existing one."""
        if not repository or pr_number <= 0 or not head_sha:
            return False
        created = time.time() if now is None else now
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO ci_watches(repository, pr_number, head_sha, workflow_id,
                       next_reconcile_at) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(repository, pr_number, head_sha, workflow_id)
                   DO UPDATE SET active = 1, next_reconcile_at = MIN(next_reconcile_at, COALESCE(batch_first_seen + 2, next_reconcile_at)), batch_first_seen = NULL, batch_watchdog_at = NULL""",
                (repository, pr_number, head_sha, workflow_id, created),
            )
        return True

    def record_ci_wait(self, repository: str, number: int, head: str, fingerprint: str, *, dispatch_complete: bool = False) -> None:
        """Bind the fallback only to the same verified snapshot as the ordinary wait."""
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._clear_ci_wait(repository, number)
            if not self._ci_waits_available or not fingerprint:
                return
            group = self._idle_watch_group(repository, number, head, "unavailable")
            if not group or (len(group) == 2 and not dispatch_complete):
                return
            self._save_ci_wait(repository, number, head, group, fingerprint)

    def _clear_ci_wait(self, repository: str, number: int) -> None:
        # Revocation belongs to the native transaction, including when the
        # comparison file is missing, locked or restored from an older copy.
        self._connection.execute(
            """UPDATE ci_watches SET observation_availability = 'unavailable',
                      batch_watchdog_at = CASE WHEN batch_first_seen IS NOT NULL THEN batch_watchdog_at END
               WHERE repository = ? AND pr_number = ? AND observation_availability GLOB 'ci-wait-v1:*'""",
            (repository, number),
        )

    def _idle_watch_group(self, repository: str, number: int, head: str, version: str) -> list[tuple]:
        """Return the exact native membership and clocks to fence across a read."""
        # Both deployed and current writers clear the saved watchdog on
        # ensure/retire/restore, even when epoch and deadline are identical.
        # With no batch bound, it is only a copy of the periodic deadline.
        rows = self._connection.execute(
            """SELECT workflow_id, observation_epoch, next_reconcile_at, last_attempt_at,
                      head_sha = ? AND observation_availability = ? AND operational_block IS NULL
                      AND publication_state = 'none' AND throttle_attempts = 0
                      AND batch_first_seen IS NULL
                      AND CASE WHEN observation_availability = 'unavailable' THEN batch_watchdog_at IS NULL
                               ELSE batch_watchdog_at = next_reconcile_at END
                      AND (workflow_id = '' OR (run_id IS NULL AND run_attempt IS NULL AND run_number IS NULL))
                 FROM ci_watches WHERE repository = ? AND pr_number = ? AND active = 1 ORDER BY workflow_id""",
            (head, version, repository, number),
        ).fetchall()
        if [row[0] for row in rows] not in ([""], ["", "ci.yml"]) or not all(row[4] for row in rows):
            return []
        return [row[:4] for row in rows]

    @staticmethod
    def _read_ci_wait(db: sqlite3.Connection, key: tuple[str, int, str], group: list[tuple], version: str) -> Optional[str]:
        rows = db.execute(
            """SELECT workflow_id, observation_epoch, next_reconcile_at, last_attempt_at, fingerprint
               FROM ci_waits WHERE repository = ? AND pr_number = ? AND head_sha = ? ORDER BY workflow_id LIMIT 3""",
            key,
        ).fetchall()
        if not rows or [row[:4] for row in rows] != group:
            return None
        value = rows[0][4]
        if not isinstance(value, str) or not value.startswith(version + ":") or any(row[4] != value for row in rows):
            return None
        return value[len(version) + 1 :] or None

    def _save_ci_wait(self, repository: str, number: int, head: str, group: list[tuple], fingerprint: str, *, previous: Optional[str] = None, attempted: Optional[float] = None) -> bool:
        # Publish side first, then bind a fresh nonce in the caller's native
        # transaction. A rollback or crash leaves an unmatchable side record.
        key = (repository, number, head)

        def publish(db: sqlite3.Connection) -> Optional[str]:
            if previous is not None and self._read_ci_wait(db, key, group, previous) != fingerprint:
                return None
            version = "ci-wait-v1:" + secrets.token_hex(16)
            db.execute("DELETE FROM ci_waits WHERE repository = ? AND pr_number = ?", key[:2])
            for workflow, epoch, deadline, last in group:
                if attempted is not None:
                    last, deadline = attempted, attempted + CI_RECONCILIATION_SECONDS
                db.execute("INSERT INTO ci_waits VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (*key, workflow, epoch, last, deadline, version + ":" + fingerprint))
            return version

        version = self._with_ci_waits(publish)
        if version is None:
            return False
        self._connection.execute(
            """UPDATE ci_watches SET observation_availability = ?, batch_watchdog_at = next_reconcile_at
               WHERE repository = ? AND pr_number = ? AND head_sha = ? AND active = 1""",
            (version, *key),
        )
        return True

    def ci_watch_due(self, repository: str) -> bool:
        with self._lock:
            row = self._connection.execute(
                f"SELECT 1 FROM ci_watches w WHERE w.repository = ? AND {_SCHEDULABLE_WATCH} AND next_reconcile_at <= ? LIMIT 1",
                (repository, time.time()),
            ).fetchone()
            return row is not None

    def promote_due_ci_watches(self, repository: str, now: Optional[float] = None, *, observe: Optional[Callable[[int, str, bool], Optional[str]]] = None, stopping: Optional[Callable[[], bool]] = None) -> int:
        """Probe idle timers outside SQLite. A crash leaves the original deadline due."""
        due_at = time.time() if now is None else now
        query = f"""SELECT pr_number, head_sha, workflow_id, observation_epoch, next_reconcile_at,
                     CASE WHEN observation_availability GLOB 'ci-wait-v1:*' AND batch_watchdog_at = next_reconcile_at
                       AND publication_state = 'none' AND throttle_attempts = 0 AND batch_first_seen IS NULL
                       AND NOT EXISTS (SELECT 1 FROM ci_pending_prs WHERE repository = w.repository AND pr_number = w.pr_number)
                       AND NOT EXISTS (SELECT 1 FROM entity_invalidations WHERE repository = w.repository AND entity_type = 'pr' AND entity_number = w.pr_number)
                     THEN observation_availability END AS idle_wait
                   FROM ci_watches w WHERE w.repository = ? AND {_SCHEDULABLE_WATCH}
                     AND next_reconcile_at <= ?"""
        with self._lock:
            # Queue independent work before starting potentially slow probes.
            rows = self._connection.execute(query + " ORDER BY idle_wait IS NOT NULL, next_reconcile_at", (repository, due_at)).fetchall()
        single_watch = query + " AND pr_number = ? AND head_sha = ? AND workflow_id = ?"
        promoted = 0
        for row in rows:
            if stopping and stopping():
                break
            number, head_sha, workflow_id, epoch, deadline, version = row
            attempted = time.time() if now is None else now
            params = (repository, attempted, number, head_sha, workflow_id)
            current = None
            group: list[tuple] = []
            prior = None
            if version and observe and self._ci_waits_available:
                # A previous probe may have taken long enough for a webhook or retirement.
                with self._lock:
                    if self._connection.execute(single_watch, params).fetchone() != row:
                        continue
                    group = self._idle_watch_group(repository, number, head_sha, version)
                if group:
                    prior = self._with_ci_waits(lambda db: self._read_ci_wait(db, (repository, number, head_sha), group, version))
                if prior:
                    current = observe(number, head_sha, len(group) == 2)
            if stopping and stopping():
                break
            with self._lock, self._connection:
                self._connection.execute("BEGIN IMMEDIATE")
                # A webhook, lifecycle change or independent retry owns its new clock.
                latest = self._connection.execute(single_watch, params).fetchone()
                if latest != row:
                    continue
                if group and self._idle_watch_group(repository, number, head_sha, version) != group:
                    continue
                unchanged = bool(prior and current == prior and self._save_ci_wait(repository, number, head_sha, group, prior, previous=version, attempted=attempted))
                # Only a verified match may service a sibling before its own deadline.
                workflows = [member[0] for member in group if unchanged or member[2] <= attempted] if group else [workflow_id]
                deadline_after_attempt = attempted + CI_RECONCILIATION_SECONDS
                updates = [(attempted, deadline_after_attempt, deadline_after_attempt if unchanged else None, repository, number, head_sha, workflow) for workflow in workflows]
                self._connection.executemany(
                    """UPDATE ci_watches SET last_attempt_at = ?, next_reconcile_at = ?, batch_first_seen = NULL, batch_watchdog_at = ?
                       WHERE repository = ? AND pr_number = ? AND head_sha = ? AND workflow_id = ?""",
                    updates,
                )
                if unchanged:
                    logger.info(f"Unchanged CI watch repository={repository} pr={number} head={head_sha} epoch={epoch} deadline={deadline}")
                    continue
                self._clear_ci_wait(repository, number)
                promoted += 1
                self._connection.execute(
                    """INSERT INTO entity_invalidations(repository, entity_type, entity_number, generation, state)
                       VALUES (?, 'pr', ?, 1, 'dirty')
                       ON CONFLICT(repository, entity_type, entity_number) DO NOTHING""",
                    (repository, number),
                )
        return promoted

    def retire_ci_watches(self, repository: str, pr_number: int, current_head: Optional[str] = None) -> None:
        """Stop obsolete periodic work while retaining watch and claim history."""
        with self._lock, self._connection:
            if current_head is None:
                self._connection.execute(
                    "UPDATE ci_watches SET active = 0, next_reconcile_at = MIN(next_reconcile_at, COALESCE(batch_first_seen + 2, next_reconcile_at)), batch_first_seen = NULL, batch_watchdog_at = NULL WHERE repository = ? AND pr_number = ?",
                    (repository, pr_number),
                )
            else:
                self._connection.execute(
                    "UPDATE ci_watches SET active = 0, next_reconcile_at = MIN(next_reconcile_at, COALESCE(batch_first_seen + 2, next_reconcile_at)), batch_first_seen = NULL, batch_watchdog_at = NULL WHERE repository = ? AND pr_number = ? AND head_sha <> ?",
                    (repository, pr_number, current_head),
                )

    def restore_ci_watches_for_open_lifecycle(self, repository: str, pr_number: int, current_head: str) -> bool:
        """Restore current-head recovery only when this PR has watch history.

        The strict authoritative refresh calls this before processing admission.
        Consequently a reopened lifecycle can recover a retired obligation even
        when implementation policy now excludes the PR, without creating watch
        obligations for open PRs that have never entered the supported watch
        path.
        """
        if not repository or pr_number <= 0 or not current_head:
            return False
        with self._lock, self._connection:
            history = self._connection.execute(
                "SELECT 1 FROM ci_watches WHERE repository = ? AND pr_number = ? LIMIT 1",
                (repository, pr_number),
            ).fetchone()
            if history is None:
                return False
            self._connection.execute(
                "UPDATE ci_watches SET active = 0, next_reconcile_at = MIN(next_reconcile_at, COALESCE(batch_first_seen + 2, next_reconcile_at)), batch_first_seen = NULL, batch_watchdog_at = NULL WHERE repository = ? AND pr_number = ? AND head_sha <> ?",
                (repository, pr_number, current_head),
            )
            current = self._connection.execute(
                "SELECT 1 FROM ci_watches WHERE repository = ? AND pr_number = ? AND head_sha = ? LIMIT 1",
                (repository, pr_number, current_head),
            ).fetchone()
            if current is None:
                self._connection.execute(
                    "INSERT INTO ci_watches(repository, pr_number, head_sha, workflow_id, next_reconcile_at) VALUES (?, ?, ?, '', ?)",
                    (repository, pr_number, current_head, time.time()),
                )
            else:
                self._connection.execute(
                    "UPDATE ci_watches SET active = 1, next_reconcile_at = MIN(next_reconcile_at, COALESCE(batch_first_seen + 2, next_reconcile_at)), batch_first_seen = NULL, batch_watchdog_at = NULL WHERE repository = ? AND pr_number = ? AND head_sha = ?",
                    (repository, pr_number, current_head),
                )
        return True

    def schedule_ci_watch_recheck(self, repository: str, pr_number: int, head_sha: str, delay_seconds: float = 30.0) -> bool:
        """Advance next_reconcile_at for an active watch when checks remain in progress."""
        if not repository or pr_number <= 0 or not head_sha:
            return False
        target = time.time() + delay_seconds
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """UPDATE ci_watches SET batch_first_seen = NULL, batch_watchdog_at = NULL, next_reconcile_at = MIN(next_reconcile_at, COALESCE(batch_first_seen + 2, next_reconcile_at), ?)
                   WHERE repository = ? AND pr_number = ? AND head_sha = ? AND active = 1""",
                (target, repository, pr_number, head_sha),
            )
            if cursor.rowcount:
                self._clear_ci_wait(repository, pr_number)
            return cursor.rowcount > 0

    def _advance_ci_pr(self, repository: str, number: int, received: float) -> None:
        self._connection.execute(
            """INSERT INTO ci_pending_prs(repository, pr_number, observation_epoch,
                   first_seen, latest_seen, eligible_at)
               VALUES (?, ?, 1, ?, ?, ?)
               ON CONFLICT(repository, pr_number) DO UPDATE SET
                   observation_epoch = observation_epoch + 1,
                   latest_seen = excluded.latest_seen,
                   eligible_at = MIN(first_seen + 10, excluded.latest_seen + 2)""",
            (repository, number, received, received, received + 2),
        )

    def claim_ci_correlation(self, repository: str) -> Optional[str]:
        """Claim one due SHA lookup; an interrupted claim is recovered on startup."""
        with self._lock, self._connection:
            row = self._connection.execute(
                """UPDATE ci_correlations SET state = 'processing'
                   WHERE rowid = (SELECT rowid FROM ci_correlations
                     WHERE repository = ? AND state = 'pending' AND eligible_at <= ?
                     ORDER BY eligible_at LIMIT 1)
                   RETURNING head_sha""",
                (repository, time.time()),
            ).fetchone()
            return str(row[0]) if row else None

    def finish_ci_correlation(self, repository: str, sha: str, numbers: list[int]) -> bool:
        """Fan a completely resolved correlation into recoverable delivery targets."""
        with self._lock, self._connection:
            # Fence other queue connections before reading the generation.
            # Otherwise intake could supersede it between SELECT and first INSERT.
            self._connection.execute("BEGIN IMMEDIATE")
            scope = self._connection.execute(
                """SELECT observation_epoch, first_seen, latest_seen, eligible_at, state
                   FROM ci_correlations WHERE repository = ? AND head_sha = ?""",
                (repository, sha),
            ).fetchone()
            if scope is None:
                raise RuntimeError("CI correlation claim is no longer current")
            if scope[4] == "pending":
                # A delivery received during the lookup supersedes its result.
                # Retain that delivery's quiet window and durable retry instead
                # of terminating the controller or applying stale PR membership.
                return False
            deliveries = self._connection.execute(
                """SELECT delivery_id, received_at FROM ci_webhook_deliveries
                   WHERE repository = ? AND head_sha = ? AND correlation_pending = 1""",
                (repository, sha),
            ).fetchall()
            additions: dict[int, list[float]] = {}
            for delivery_id, received_at in deliveries:
                for number in sorted(set(numbers)):
                    provisional = self._connection.execute(
                        "SELECT applied FROM ci_provisional_wakes WHERE repository = ? AND delivery_id = ? AND pr_number = ?",
                        (repository, delivery_id, number),
                    ).fetchone()
                    inserted = self._connection.execute(
                        "INSERT OR IGNORE INTO ci_delivery_targets(repository, delivery_id, pr_number, applied) VALUES (?, ?, ?, ?)",
                        (repository, delivery_id, number, provisional[0] if provisional else 0),
                    )
                    if inserted.rowcount and provisional is None:
                        additions.setdefault(number, []).append(float(received_at))
            epoch, first_seen, latest_seen, eligible_at, _ = scope
            # An already locally targeted delivery has its epoch and wake.
            # Only newly discovered delivery/PR pairs advance them again.
            for number, receipts in additions.items():
                epoch, first_seen, latest_seen = len(receipts), min(receipts), max(receipts)
                self._connection.execute(
                    """INSERT INTO ci_pending_prs(repository, pr_number, observation_epoch,
                           first_seen, latest_seen, eligible_at) VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(repository, pr_number) DO UPDATE SET
                           observation_epoch = observation_epoch + excluded.observation_epoch,
                           latest_seen = MAX(latest_seen, excluded.latest_seen),
                           eligible_at = MIN(first_seen + 10, MAX(eligible_at, excluded.eligible_at))""",
                    (repository, number, epoch, first_seen, latest_seen, eligible_at),
                )
                self._connection.execute(
                    """UPDATE ci_watches SET observation_epoch = observation_epoch + ?,
                           batch_first_seen = NULL, batch_watchdog_at = NULL, next_reconcile_at = MIN(next_reconcile_at, COALESCE(batch_first_seen + 2, next_reconcile_at), ?)
                       WHERE repository = ? AND pr_number = ? AND active = 1""",
                    (epoch, eligible_at, repository, number),
                )
            self._connection.execute("UPDATE ci_webhook_deliveries SET correlation_pending = 0 WHERE repository = ? AND head_sha = ? AND correlation_pending = 1", (repository, sha))
            self._connection.execute(
                """INSERT INTO ci_correlation_schedule VALUES (?, ?, ?)
                   ON CONFLICT(repository, head_sha) DO UPDATE SET not_before = MAX(not_before, excluded.not_before)""",
                (repository, sha, time.time() + CI_CORRELATION_INTERVAL_SECONDS),
            )
            self._connection.execute("DELETE FROM ci_correlations WHERE repository = ? AND head_sha = ?", (repository, sha))
            try:
                from .util.gh_cache import evict_github_entity_cache

                for number in sorted(set(numbers)):
                    evict_github_entity_cache(repository, "pr", number)
            except Exception as exc:
                logger.debug(f"Failed to evict PR cache in finish_ci_correlation: {exc}")
            return True

    def release_ci_correlation(self, repository: str, sha: str, retry_after: float = 60) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO ci_correlation_schedule VALUES (?, ?, ?)
                   ON CONFLICT(repository, head_sha) DO UPDATE SET not_before = MAX(not_before, excluded.not_before)""",
                (repository, sha, time.time() + retry_after),
            )
            self._connection.execute(
                "UPDATE ci_correlations SET state = 'pending', eligible_at = MAX(eligible_at, ?) WHERE repository = ? AND head_sha = ?",
                (time.time() + retry_after, repository, sha),
            )

    def promote_due_ci(self, repository: str) -> int:
        """Atomically turn due PR batches into ordinary authoritative reevaluations."""
        promoted = 0
        attempted = time.time()
        with self._lock, self._connection:
            rows = self._connection.execute(
                "SELECT pr_number, observation_epoch FROM ci_pending_prs WHERE repository = ? AND eligible_at <= ?",
                (repository, attempted),
            ).fetchall()
            for number, epoch in rows:
                target_rows = self._connection.execute(
                    """SELECT t.delivery_id, d.event_type, d.action FROM ci_delivery_targets t
                       JOIN ci_webhook_deliveries d USING(repository, delivery_id)
                       WHERE t.repository = ? AND t.pr_number = ? AND t.applied = 0
                       UNION SELECT t.delivery_id, d.event_type, d.action FROM ci_provisional_wakes t
                       JOIN ci_webhook_deliveries d USING(repository, delivery_id)
                       WHERE t.repository = ? AND t.pr_number = ? AND t.applied = 0""",
                    (repository, number, repository, number),
                ).fetchall()
                for delivery_id, event_type, action in target_rows:
                    self._connection.execute(
                        """INSERT OR IGNORE INTO github_deliveries
                           (repository, delivery_id, entity_type, entity_number, event_type, action)
                           VALUES (?, ?, 'pr', ?, ?, ?)""",
                        (repository, delivery_id, number, event_type, action),
                    )
                    self._connection.execute(
                        "UPDATE ci_delivery_targets SET applied = 1 WHERE repository = ? AND delivery_id = ? AND pr_number = ?",
                        (repository, delivery_id, number),
                    )
                    self._connection.execute(
                        "UPDATE ci_provisional_wakes SET applied = 1 WHERE repository = ? AND delivery_id = ? AND pr_number = ?",
                        (repository, delivery_id, number),
                    )
                if target_rows:
                    self._release_passive_product_wait(EntityIdentity(repository, "pr", number))
                self._connection.execute(
                    """INSERT INTO entity_invalidations(repository, entity_type, entity_number, generation, state)
                       VALUES (?, 'pr', ?, 1, 'dirty')
                       ON CONFLICT(repository, entity_type, entity_number) DO UPDATE SET
                         generation = CASE WHEN state = 'processing' THEN generation + 1 ELSE generation END""",
                    (repository, number),
                )
                # The due batch already schedules the same authoritative PR
                # read as a due webhook-advanced watch. Service that watch's
                # bookkeeping in this transaction, rather than incrementing an
                # in-flight generation twice in the following watch pass.
                # Future/blocked watches and already-serviced observations keep
                # their independent clocks. No payload becomes authority.
                self._connection.execute(
                    """UPDATE ci_watches SET last_attempt_at = ?, next_reconcile_at = ?, batch_first_seen = NULL, batch_watchdog_at = NULL
                       WHERE repository = ? AND pr_number = ? AND active = 1
                         AND operational_block IS NULL AND next_reconcile_at <= ?
                         AND observation_epoch > 0
                         AND (last_attempt_at IS NULL OR last_attempt_at < (
                             SELECT latest_seen FROM ci_pending_prs
                             WHERE repository = ? AND pr_number = ?))""",
                    (attempted, attempted + CI_RECONCILIATION_SECONDS, repository, number, attempted, repository, number),
                )
                self._connection.execute("DELETE FROM ci_pending_prs WHERE repository = ? AND pr_number = ? AND observation_epoch = ?", (repository, number, epoch))
                promoted += 1
        return promoted

    def seconds_until_next_ci_correlation(self, repository: str) -> Optional[float]:
        """Return the next residual deadline without known-PR watch timers."""
        with self._lock:
            row = self._connection.execute(
                "SELECT MIN(eligible_at) FROM ci_correlations WHERE repository = ? AND state = 'pending'",
                (repository,),
            ).fetchone()
        return None if not row or row[0] is None else max(0.0, float(row[0]) - time.time())

    def seconds_until_next_ci(self, repository: str, *, include_correlations: bool = True) -> Optional[float]:
        return self._ci_delay(repository, include_correlations=include_correlations, include_watches=True)

    def seconds_until_next_ci_webhook(self, repository: str, *, include_correlations: bool = True) -> Optional[float]:
        return self._ci_delay(repository, include_correlations=include_correlations, include_watches=False)

    def _ci_delay(self, repository: str, *, include_correlations: bool, include_watches: bool) -> Optional[float]:
        with self._lock:
            row = self._connection.execute(
                f"""SELECT MIN(eligible_at) FROM (
                     SELECT eligible_at FROM ci_pending_prs WHERE repository = ?
                     UNION ALL SELECT eligible_at FROM ci_correlations WHERE repository = ? AND state = 'pending' AND ?
                     UNION ALL SELECT next_reconcile_at FROM ci_watches w
                       WHERE w.repository = ? AND {_SCHEDULABLE_WATCH} AND ?)""",
                (repository, repository, include_correlations, repository, include_watches),
            ).fetchone()
        return None if not row or row[0] is None else max(0.0, float(row[0]) - time.time())

    @staticmethod
    def _raw_legacy_delivery_id(delivery_id: str) -> str:
        """Undo the former adapter's ``:<entity index>`` delivery suffix."""
        raw_delivery_id, separator, index = delivery_id.rpartition(":")
        if separator and raw_delivery_id and index.isdigit():
            return raw_delivery_id
        return delivery_id

    def recover(self, repository: str) -> list[EntityIdentity]:
        """Make work interrupted by process termination claimable again.

        Returns every identity that was actually `queued`/`processing` and
        got reset to `dirty` by this call, for diagnostic recovery evidence
        (Issue #2001). No existing caller consumed the previous `None`
        return, so this is purely additive.
        """
        self._reconcile_ci_correlations()
        with self._lock, self._connection:
            rows = self._connection.execute(
                """UPDATE entity_invalidations SET state = 'dirty', claimed_generation = NULL
                   WHERE repository = ? AND state IN ('queued', 'processing')
                   RETURNING entity_type, entity_number""",
                (repository,),
            ).fetchall()
            self._connection.execute(
                "UPDATE ci_correlations SET state = 'pending' WHERE repository = ? AND state = 'processing'",
                (repository,),
            )
        return [EntityIdentity(repository, entity_type, number) for entity_type, number in rows]

    def invalidate(
        self,
        identity: EntityIdentity,
        delivery_id: Optional[str] = None,
        event_type: Optional[str] = None,
        action: Optional[str] = None,
        not_before: Optional[float] = None,
        urgent_admission: bool = False,
    ) -> bool:
        """Persist an invalidation; return False only for a duplicate delivery."""
        return self.invalidate_with_transition(identity, delivery_id, event_type, action, not_before, urgent_admission).accepted

    def _pr_registered(self, repository: str, number: int) -> bool:
        return (
            self._connection.execute(
                """SELECT 1 FROM registered_open_pull_requests WHERE repository = ? AND number = ?
               UNION ALL
               SELECT 1 FROM entity_invalidations WHERE repository = ? AND entity_type = 'pr' AND entity_number = ?
               LIMIT 1""",
                (repository, number, repository, number),
            ).fetchone()
            is not None
        )

    def unregistered_pull_requests(self, repository: str, numbers: Iterable[int]) -> list[int]:
        """Filter the listing before taking a write lock for each new identity."""
        with self._lock:
            return [number for number in dict.fromkeys(numbers) if not self._pr_registered(repository, number)]

    def observe_pr_registration(self, repository: str, number: int, state: str) -> None:
        """Remember strict open observations of registered work until a strict removal."""
        with self._lock, self._connection:
            if state == "open":
                self._connection.execute(
                    """INSERT OR IGNORE INTO registered_open_pull_requests(repository, number)
                       SELECT repository, entity_number FROM entity_invalidations
                       WHERE repository = ? AND entity_type = 'pr' AND entity_number = ?""",
                    (repository, number),
                )
            elif state in {"closed", "absent"}:
                self._connection.execute(
                    "DELETE FROM registered_open_pull_requests WHERE repository = ? AND number = ?",
                    (repository, number),
                )

    def invalidate_with_transition(
        self,
        identity: EntityIdentity,
        delivery_id: Optional[str] = None,
        event_type: Optional[str] = None,
        action: Optional[str] = None,
        not_before: Optional[float] = None,
        urgent_admission: bool = False,
        *,
        undiscovered_pr_only: bool = False,
    ) -> InvalidationTransition:
        """`invalidate()`, additionally reporting the actual committed transition.

        The prior row's state is observed under the same lock/transaction
        that performs the upsert, so the returned disposition describes the
        real transition this call committed, never a guess from a later
        unlocked read.
        """
        with self._lock, self._connection:
            if undiscovered_pr_only:
                # Serialize discovery with both native enqueue and completion.
                self._connection.execute("BEGIN IMMEDIATE")
                if self._pr_registered(identity.repository, identity.number):
                    return InvalidationTransition(False, None)
            if delivery_id:
                legacy = self._connection.execute(
                    "SELECT 1 FROM legacy_github_deliveries WHERE repository = ? AND delivery_id = ?",
                    (identity.repository, delivery_id),
                ).fetchone()
                if legacy is not None:
                    return InvalidationTransition(False, None)
                cursor = self._connection.execute(
                    """INSERT OR IGNORE INTO github_deliveries
                       (repository, delivery_id, entity_type, entity_number, event_type, action)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (identity.repository, delivery_id, identity.entity_type, identity.number, event_type, action),
                )
                if cursor.rowcount == 0:
                    return InvalidationTransition(False, None)
            elif identity.entity_type == "pr" and self.readiness is not None:
                # Keep this fence and the native queue upsert atomic. It runs
                # first so even an optional SQL failure cannot roll back work.
                self.readiness.fence_local(self._connection, identity.repository, identity.number)
            existing = self._connection.execute(
                "SELECT state FROM entity_invalidations WHERE repository = ? AND entity_type = ? AND entity_number = ?",
                (identity.repository, identity.entity_type, identity.number),
            ).fetchone()
            self._connection.execute(
                """
                INSERT INTO entity_invalidations(repository, entity_type, entity_number, generation, state, not_before, urgent_admission)
                VALUES (?, ?, ?, 1, 'dirty', ?, ?)
                ON CONFLICT(repository, entity_type, entity_number) DO UPDATE SET
                    generation = CASE
                        WHEN state = 'processing' THEN generation + 1
                        ELSE generation
                    END,
                    not_before = CASE
                        WHEN entity_invalidations.not_before IS NULL THEN excluded.not_before
                        WHEN excluded.not_before IS NULL THEN entity_invalidations.not_before
                        ELSE MIN(entity_invalidations.not_before, excluded.not_before)
                    END,
                    urgent_admission = MAX(entity_invalidations.urgent_admission, excluded.urgent_admission)
                """,
                (identity.repository, identity.entity_type, identity.number, not_before, int(urgent_admission)),
            )
            if existing is None:
                disposition = InvalidationDisposition.NEW_PENDING
            elif existing[0] == "processing":
                disposition = InvalidationDisposition.FOLLOWUP_REQUIRED
            else:
                disposition = InvalidationDisposition.COALESCED
            if event_type in {"pull_request", "pull_request_review", "pull_request_review_comment", "pull_request_review_thread", "issue_comment"}:
                self._release_passive_product_wait(identity)
            return InvalidationTransition(True, disposition)

    def issue_change_revision(self, identity: EntityIdentity) -> int:
        """Read the scoped native-delivery fence from the existing append-only journal.

        Queue generations coalesce while dirty and disappear on completion;
        accepted native deliveries persist across both transitions and restart.
        Scheduled unchanged specification observations are not native changes.
        This revision can only revoke negative reuse, never authorize work.
        """
        if identity.entity_type != "issue":
            raise ValueError("A native Issue change fence requires an Issue identity")
        with self._lock:
            row = self._connection.execute(
                """SELECT COUNT(*) FROM github_deliveries
                   WHERE repository=? AND entity_type='issue' AND entity_number=?
                     AND event_type IN ('issues','issue_comment')""",
                (identity.repository, identity.number),
            ).fetchone()
        return int(row[0])

    def observe_product_refresh(self, repository: str, number: int, key: str | None) -> bool:
        """Return whether a separate strict observation matches an existing wait."""
        wait = self.get_deferred(EntityIdentity(repository, "pr", number))
        if not wait or wait.reason != EXTERNAL_MERGE_APPROVAL_WAIT or not (wait.api_origin or "").startswith("external-v1:"):
            return False
        if wait.api_origin == key:
            return True
        with self._lock, self._connection:
            self._connection.execute(
                """UPDATE entity_invalidations SET retry_not_before = NULL, deferral_reason = NULL, deferral_api_origin = NULL
                   WHERE repository = ? AND entity_type = 'pr' AND entity_number = ? AND state = 'dirty'
                   AND deferral_reason = ? AND deferral_api_origin = ? AND generation = ?""",
                (repository, number, EXTERNAL_MERGE_APPROVAL_WAIT, wait.api_origin, wait.generation),
            )
        return False

    def refresh_approval_waits(self, repository: str, unchanged: Callable[[int, str], bool]) -> None:
        """Check only local evidence outside the lock. A concurrent wake always wins."""
        with self._lock:
            waits = self._connection.execute(
                """SELECT entity_number, generation, retry_not_before, deferral_api_origin
                   FROM entity_invalidations WHERE repository = ? AND entity_type = 'pr'
                   AND state = 'dirty' AND deferral_reason = ? AND deferral_api_origin LIKE 'external-v1:%'""",
                (repository, EXTERNAL_MERGE_APPROVAL_WAIT),
            ).fetchall()
        for number, generation, deadline, key in waits:
            same = unchanged(number, key)
            now = time.time()
            if same and deadline is not None and deadline > now:
                continue
            with self._lock, self._connection:
                self._connection.execute(
                    """UPDATE entity_invalidations SET retry_not_before = ?, deferral_reason = ?, deferral_api_origin = ?
                       WHERE repository = ? AND entity_type = 'pr' AND entity_number = ? AND state = 'dirty'
                       AND generation = ? AND retry_not_before IS ? AND deferral_reason = ? AND deferral_api_origin = ?""",
                    (now + EXTERNAL_MERGE_APPROVAL_RECHECK_SECONDS if same else None, EXTERNAL_MERGE_APPROVAL_WAIT if same else None, key if same else None, repository, number, generation, deadline, EXTERNAL_MERGE_APPROVAL_WAIT, key),
                )

    def claim(self, repository: str) -> Optional[ClaimedInvalidation]:
        """Atomically reserve one dirty identity for the in-memory queue."""
        with self._lock, self._connection:
            row = self._connection.execute(
                """UPDATE entity_invalidations
                   SET state = 'queued', claimed_generation = generation
                   WHERE rowid = (
                       SELECT rowid FROM entity_invalidations
                       WHERE repository = ? AND state = 'dirty'
                         AND capacity_waiting = 0
                         -- A deadline may pass between the local comparison and this claim.
                         AND NOT (entity_type = 'pr' AND deferral_reason IS ? AND COALESCE(deferral_api_origin, '') LIKE 'external-v1:%')
                         AND (not_before IS NULL OR not_before <= ?)
                         AND (retry_not_before IS NULL OR retry_not_before <= ?)
                       ORDER BY rowid LIMIT 1
                   ) AND state = 'dirty'
                   RETURNING entity_type, entity_number, generation, urgent_admission""",
                (repository, EXTERNAL_MERGE_APPROVAL_WAIT, time.time(), time.time()),
            ).fetchone()
            if row is None:
                return None
            entity_type, number, generation, urgent_admission = row
            return ClaimedInvalidation(EntityIdentity(repository, entity_type, number), generation, bool(urgent_admission))

    def seconds_until_next_ready(self, repository: str) -> Optional[float]:
        """Return the delay until the earliest dirty invalidation is eligible."""
        with self._lock:
            row = self._connection.execute(
                """SELECT MIN(MAX(COALESCE(not_before, 0), COALESCE(retry_not_before, 0)))
                   FROM entity_invalidations WHERE repository = ? AND state = 'dirty'
                     AND capacity_waiting = 0
                     AND (not_before IS NOT NULL OR retry_not_before IS NOT NULL)""",
                (repository,),
            ).fetchone()
        if row is None or row[0] is None:
            return None
        return max(0.0, float(row[0]) - time.time())

    def begin_processing(self, claim: ClaimedInvalidation) -> bool:
        """Mark queued work active at the point a worker actually receives it."""
        identity = claim.identity
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """UPDATE entity_invalidations SET state = 'processing',
                       deferral_reason = CASE WHEN deferral_reason = ? THEN NULL ELSE deferral_reason END
                   WHERE repository = ? AND entity_type = ? AND entity_number = ?
                     AND state = 'queued' AND claimed_generation = ?""",
                (_PRODUCT_APPROVAL_RECHECK_REQUESTED, identity.repository, identity.entity_type, identity.number, claim.generation),
            )
            if cursor.rowcount and identity.entity_type == "pr":
                self._clear_ci_wait(identity.repository, identity.number)
        if cursor.rowcount and identity.entity_type == "pr" and self.readiness is not None:
            self.readiness.begin(identity.repository, identity.number, claim.generation)
        return cursor.rowcount == 1

    @contextmanager
    def latest_processing_claim(self, claim: ClaimedInvalidation) -> Iterator[bool]:
        """Fence newer deliveries across a short local decision, never a network read."""
        identity = claim.identity
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            yield self._connection.execute(
                "SELECT 1 FROM entity_invalidations WHERE repository=? AND entity_type=? AND entity_number=? " "AND state='processing' AND claimed_generation=? AND generation=?",
                (identity.repository, identity.entity_type, identity.number, claim.generation, claim.generation),
            ).fetchone() is not None

    def complete(self, claim: ClaimedInvalidation) -> bool:
        """Complete evaluated generation; return True when a later generation remains."""
        return self.complete_with_outcome(claim).has_followup

    def complete_with_outcome(self, claim: ClaimedInvalidation) -> CompletionTransition:
        """`complete()`, additionally reporting the actual committed transition.

        `STALE_NO_OP` distinguishes a claim that no longer matched the
        current row (already completed/released/reclaimed) from a genuine
        `CLEARED` completion; the legacy Boolean alone conflates both as
        `False`.
        """
        identity = claim.identity
        with self._lock, self._connection:
            row = self._connection.execute(
                """SELECT generation, claimed_generation, state, deferral_reason FROM entity_invalidations
                   WHERE repository = ? AND entity_type = ? AND entity_number = ?""",
                (identity.repository, identity.entity_type, identity.number),
            ).fetchone()
            if row is None or row[1] != claim.generation or row[2] != "processing":
                return CompletionTransition(CompletionOutcome.STALE_NO_OP, False, None)
            if row[0] > claim.generation:
                if row[3] == "issue_provider_read_deferred":
                    self._connection.execute(
                        """UPDATE entity_invalidations SET state = 'dirty', claimed_generation = NULL
                           WHERE repository = ? AND entity_type = ? AND entity_number = ?""",
                        (identity.repository, identity.entity_type, identity.number),
                    )
                else:
                    self._connection.execute(
                        """UPDATE entity_invalidations SET state = 'dirty', claimed_generation = NULL,
                           retry_not_before = NULL, deferral_reason = NULL, deferral_api_origin = NULL
                       WHERE repository = ? AND entity_type = ? AND entity_number = ?""",
                        (identity.repository, identity.entity_type, identity.number),
                    )
                return CompletionTransition(CompletionOutcome.FOLLOWUP_PENDING, True, int(row[0]))
            self._connection.execute(
                "DELETE FROM entity_invalidations WHERE repository = ? AND entity_type = ? AND entity_number = ?",
                (identity.repository, identity.entity_type, identity.number),
            )
            return CompletionTransition(CompletionOutcome.CLEARED, False, None)

    def retain_pr_capacity_wait(self, claim: ClaimedInvalidation, retry_not_before: Optional[float] = None) -> int:
        """Keep the entire current generation unfinished, without a timed retry.

        A notification racing the evaluation belongs to this same obligation.
        Independent retry and stabilization bounds are deliberately untouched.
        """
        identity = claim.identity
        if identity.entity_type != "pr":
            raise ValueError("Only PR claims can wait for implementation capacity")
        if retry_not_before is not None and (not math.isfinite(retry_not_before) or retry_not_before < 0):
            raise ValueError("Capacity wait retry bound must be finite and non-negative")
        with self._lock, self._connection:
            row = self._connection.execute(
                """UPDATE entity_invalidations
                   SET state = 'dirty', claimed_generation = NULL, capacity_waiting = 1,
                       retry_not_before = CASE WHEN ? IS NULL THEN retry_not_before
                           ELSE MAX(COALESCE(retry_not_before, 0), ?) END
                   WHERE repository = ? AND entity_type = 'pr' AND entity_number = ?
                     AND state = 'processing' AND claimed_generation = ?
                   RETURNING generation""",
                (retry_not_before, retry_not_before, identity.repository, identity.number, claim.generation),
            ).fetchone()
            if row is None:
                raise RuntimeError("Capacity deferral claim is no longer current")
        return int(row[0])

    def wake_pr_capacity_waiters(self, repository: str) -> tuple[EntityIdentity, ...]:
        """Release only the capacity guard; this grants no processing authority."""
        with self._lock, self._connection:
            rows = self._connection.execute(
                """UPDATE entity_invalidations SET capacity_waiting = 0
                   WHERE repository = ? AND entity_type = 'pr'
                     AND state = 'dirty' AND capacity_waiting = 1
                   RETURNING entity_number""",
                (repository,),
            ).fetchall()
        return tuple(EntityIdentity(repository, "pr", number) for (number,) in rows)

    def release(self, claim: ClaimedInvalidation) -> None:
        """Return an interrupted or failed reevaluation to the dirty set."""
        identity = claim.identity
        with self._lock, self._connection:
            self._connection.execute(
                """UPDATE entity_invalidations SET state = 'dirty', claimed_generation = NULL
                   WHERE repository = ? AND entity_type = ? AND entity_number = ?
                     AND state = 'processing' AND claimed_generation = ?""",
                (identity.repository, identity.entity_type, identity.number, claim.generation),
            )

    def defer(
        self,
        claim: ClaimedInvalidation,
        reason: str,
        retry_at: Optional[float],
        api_origin: Optional[str] = None,
        now: Optional[float] = None,
    ) -> DeferredInvalidation:
        """Atomically retain a claimed reevaluation behind a durable retry guard."""
        handled_at = time.time() if now is None else now
        supplied = retry_at if retry_at is not None and math.isfinite(retry_at) and retry_at >= 0 else 0.0
        identity = claim.identity
        with self._lock, self._connection:
            row = self._connection.execute(
                """SELECT generation, not_before, retry_not_before, deferral_reason FROM entity_invalidations
                   WHERE repository = ? AND entity_type = ? AND entity_number = ?
                     AND state = 'processing' AND claimed_generation = ?""",
                (identity.repository, identity.entity_type, identity.number, claim.generation),
            ).fetchone()
            if row is None:
                raise RuntimeError("invalidation deferral claim is no longer current")
            generation, stabilization, retained_retry, prior_reason = row
            if reason == EXTERNAL_MERGE_APPROVAL_WAIT and prior_reason == _PRODUCT_APPROVAL_RECHECK_REQUESTED:
                # A notification during the read requires a normal follow-up;
                # the older observation cannot impose a new passive wait.
                supplied = 0.0
                api_origin = "pr-merge-reconciliation"
            deadline = max(
                handled_at + 1.0,
                supplied,
                float(stabilization or 0.0),
                float(retained_retry or 0.0),
            )
            cursor = self._connection.execute(
                """UPDATE entity_invalidations
                   SET state = 'dirty', claimed_generation = NULL, retry_not_before = ?,
                       deferral_reason = ?, deferral_api_origin = ?
                   WHERE repository = ? AND entity_type = ? AND entity_number = ?
                     AND state = 'processing' AND claimed_generation = ?""",
                (deadline, reason, api_origin, identity.repository, identity.entity_type, identity.number, claim.generation),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("invalidation deferral transition was not committed")
        return DeferredInvalidation(identity, int(generation), deadline, reason, api_origin)

    def retain_issue_dispatch_wait(self, evidence: IssueProviderReadDeferral, retry_at: float) -> DeferredInvalidation:
        """Transfer an already-proven unsent dispatch wait into ordinary queue custody.

        Unlike a claimed worker deferral, refill and pending-work callers may
        have no native invalidation yet. Never steal an existing queue claim or
        clear a stricter stabilization/retry bound. An in-flight older evaluation
        must leave a follow-up generation rather than acknowledge this wait.
        """
        identity = EntityIdentity(evidence.repository, "issue", evidence.issue_number)
        if not math.isfinite(retry_at) or retry_at < evidence.retry_at:
            raise ValueError("Dispatch wake cannot precede its proven read deadline")
        deadline = max(time.time() + 1, retry_at)
        reason = "issue_provider_read_deferred"
        with self._lock, self._connection:
            row = self._connection.execute(
                """INSERT INTO entity_invalidations
                   (repository, entity_type, entity_number, generation, state,
                    retry_not_before, deferral_reason)
                   VALUES (?, 'issue', ?, 1, 'dirty', ?, ?)
                   ON CONFLICT(repository, entity_type, entity_number) DO UPDATE SET
                       generation = CASE WHEN state = 'processing' THEN generation + 1 ELSE generation END,
                       retry_not_before = MAX(COALESCE(retry_not_before, 0), COALESCE(not_before, 0), excluded.retry_not_before),
                       deferral_reason = excluded.deferral_reason, deferral_api_origin = NULL
                   RETURNING generation, retry_not_before""",
                (identity.repository, identity.number, deadline, reason),
            ).fetchone()
        return DeferredInvalidation(identity, int(row[0]), float(row[1]), reason, None)

    def wake_dependency_waiters(self, repository: str) -> None:
        """Issue notifications may release advisory waits, never GitHub cooldowns."""
        with self._lock, self._connection:
            self._connection.execute(
                """UPDATE entity_invalidations
                   SET retry_not_before = NULL, deferral_reason = NULL
                   WHERE repository = ? AND state = 'dirty'
                     AND deferral_reason = 'cached_dependency_wait'""",
                (repository,),
            )

    def get_deferred(self, identity: EntityIdentity) -> Optional[DeferredInvalidation]:
        """Return persisted retry metadata for diagnostics and tests."""
        with self._lock:
            row = self._connection.execute(
                """SELECT generation, retry_not_before, deferral_reason, deferral_api_origin
                   FROM entity_invalidations WHERE repository = ? AND entity_type = ? AND entity_number = ?
                     AND retry_not_before IS NOT NULL""",
                (identity.repository, identity.entity_type, identity.number),
            ).fetchone()
        if row is None:
            return None
        return DeferredInvalidation(identity, int(row[0]), float(row[1]), str(row[2]), row[3])

    def pending_count(self, repository: str) -> int:
        with self._lock:
            row = self._connection.execute("SELECT COUNT(*) FROM entity_invalidations WHERE repository = ?", (repository,)).fetchone()
            return int(row[0])

    def get_delivery_metadata(self, repository: str, delivery_id: str) -> list[GitHubDeliveryMetadata]:
        """Expose preserved provider metadata for diagnostics and deduplication audits."""
        with self._lock:
            rows = self._connection.execute(
                """SELECT entity_type, entity_number, event_type, action
                   FROM github_deliveries WHERE repository = ? AND delivery_id = ?
                   ORDER BY entity_type, entity_number""",
                (repository, delivery_id),
            ).fetchall()
        return [GitHubDeliveryMetadata(delivery_id, EntityIdentity(repository, entity_type, number), event_type, action) for entity_type, number, event_type, action in rows]
