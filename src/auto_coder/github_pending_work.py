"""Durable application obligations interrupted by GitHub availability.

The request governor controls wire admission.  This store controls the distinct
application question: whether unfinished semantic work may be forgotten.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import threading
import time
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import quote

from .logger_config import get_logger
from .util.github_request_outcome import GitHubApiOutcome, GitHubRequestError

logger = get_logger(__name__)
_LOCK = threading.Lock()
_REGISTRY_LOCK = threading.Lock()
# Ready stores are cached by their repository-specific destination path, so a
# store constructed for one repository can never be handed out for another.
_READY_STORES: dict[Path, PendingWorkStore] = {}
MAX_THROTTLED_RETRIES = 3
DEFAULT_POLL_INTERVAL_SECONDS = 1.0
# The minimum interval between this process's own re-executions of the same
# obligation after a local (pre-send) GitHub admission deferral. This is a
# local re-execution floor, not a GitHub rate limit or send permission: the
# governor remains the sole authority on when a request may actually be
# sent, and every resumed attempt still goes through its ordinary admission.
MIN_LOCAL_RETRY_INTERVAL_SECONDS = 1.0
LOCAL_PR_REPAIR_FINALIZATION_STAGE = "local-pr-repair-finalization"


class ObligationStatus(str, Enum):
    WAITING = "waiting"
    RUNNING = "running"


class PendingReason(str, Enum):
    COMMIT_PROOF = "indeterminate_local_commit"
    THROTTLED = "throttled"
    ADMISSION_DEFERRED = "admission_deferred"
    AUTHENTICATION = "authentication_failure"
    FORBIDDEN = "forbidden"
    INDETERMINATE = "indeterminate_delivery"
    RETRIES_EXHAUSTED = "throttle_retries_exhausted"
    EVALUATION_FAILED = "evaluation_failed"


@dataclass(frozen=True)
class WorkIdentity:
    repository: str
    entity: str
    stage: str
    revision: str = ""

    def key(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class PendingObligation:
    identity: WorkIdentity
    reason: PendingReason
    not_before: float
    unfinished_effects: tuple[str, ...] = field(default_factory=tuple)
    throttle_attempts: int = 0
    last_error: str = ""
    status: str = ObligationStatus.WAITING.value

    @property
    def automatically_retryable(self) -> bool:
        return self.reason in {PendingReason.THROTTLED, PendingReason.ADMISSION_DEFERRED, PendingReason.COMMIT_PROOF}


_ACTIVE_PENDING_CLAIM: ContextVar[PendingObligation | None] = ContextVar("active_pending_work_claim", default=None)


def is_current_pending_work_claim(obligation: PendingObligation) -> bool:
    """Recognize only the unchanged obligation admitted by the scheduler.

    Due selection uses the scheduler's clock; consumers must not re-admit that
    same work against a different clock. A later deferral or another identity
    is not covered, and the running-status transition alone is not a new wait.
    """
    claim = _ACTIVE_PENDING_CLAIM.get()
    return claim is not None and replace(claim, status=obligation.status) == obligation


def default_pending_work_path() -> Path:
    """Return the preserved legacy shared database path (a migration source only)."""
    return Path.home() / ".auto-coder" / "github_pending_work.db"


def repository_pending_work_path(repository: str, *, home: Path | None = None) -> Path:
    """Return the collision-resistant database path for one repository owner."""
    key = repository_ownership_key(repository)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    root = home if home is not None else Path.home()
    return root / ".auto-coder" / "repositories" / digest / "github_pending_work.db"


class PendingWorkPersistenceError(RuntimeError):
    """Persistence uncertainty; dependent effects must stop (fail closed)."""


class PendingWorkOwnershipError(PendingWorkPersistenceError):
    """The configured repository does not own the requested obligation."""


class PendingWorkReadiness(str, Enum):
    READY = "READY"
    MIGRATION_REQUIRED = "MIGRATION_REQUIRED"
    UNAVAILABLE = "UNAVAILABLE"


class PendingWorkNotReadyError(PendingWorkPersistenceError):
    """The repository's pending-work destination is not READY; dependent work must not run."""

    def __init__(self, resolution: "PendingWorkResolution") -> None:
        self.resolution = resolution
        message = f"Pending-work storage for repository {resolution.repository} is {resolution.readiness.value} " f"(destination={resolution.destination}, legacy source={resolution.source}): {resolution.detail}."
        if resolution.readiness is PendingWorkReadiness.MIGRATION_REQUIRED:
            message += f" Stop every legacy controller, then run: auto-coder pending-work migrate --repository {resolution.repository} --offline"
        super().__init__(message)


@dataclass(frozen=True)
class PendingWorkResolution:
    repository: str
    source: Path
    destination: Path
    readiness: PendingWorkReadiness
    detail: str
    store: PendingWorkStore | None = None


_REPOSITORY_COMPONENT = re.compile(r"^[^/\\\x00\s]+$")
_ASCII_UPPER_TO_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def repository_ownership_key(repository: str) -> str:
    """Return the strict, case-insensitive owner/repository ownership key."""
    stripped = repository.strip(" \t\n\r\v\f")
    parts = stripped.split("/")
    if len(parts) != 2 or any(not part or part in {".", ".."} for part in parts) or any(_REPOSITORY_COMPONENT.fullmatch(part) is None for part in parts) or any(character in stripped for character in "@:"):
        raise PendingWorkOwnershipError(f"Invalid pending-work repository binding: {repository!r}")
    return "/".join(part.translate(_ASCII_UPPER_TO_LOWER) for part in parts)


_WORK_COLUMNS = (
    "work_key",
    "repository",
    "entity",
    "stage",
    "revision",
    "reason",
    "not_before",
    "unfinished_effects",
    "throttle_attempts",
    "last_error",
    "updated_at",
    "status",
)


def _create_work_schema(connection: sqlite3.Connection) -> None:
    connection.execute("""CREATE TABLE IF NOT EXISTS github_pending_work (
        work_key TEXT PRIMARY KEY, repository TEXT NOT NULL, entity TEXT NOT NULL,
        stage TEXT NOT NULL, revision TEXT NOT NULL, reason TEXT NOT NULL,
        not_before REAL NOT NULL, unfinished_effects TEXT NOT NULL,
        throttle_attempts INTEGER NOT NULL, last_error TEXT NOT NULL,
        updated_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'waiting')""")


def _create_owner_schema(connection: sqlite3.Connection) -> None:
    connection.execute("CREATE TABLE IF NOT EXISTS pending_work_owner (singleton INTEGER PRIMARY KEY CHECK(singleton=1), repository_key TEXT NOT NULL)")
    connection.execute("CREATE TABLE IF NOT EXISTS pending_work_initialization (singleton INTEGER PRIMARY KEY CHECK(singleton=1), kind TEXT NOT NULL, source_path TEXT NOT NULL, completed_at REAL NOT NULL)")


def _readonly_connection(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{quote(str(path.resolve()), safe='/')}?mode=ro", uri=True, timeout=1)


def _validated_source_rows(path: Path, repository_key: str) -> list[tuple[object, ...]]:
    """Read and strictly validate selected committed rows without changing source."""
    with _readonly_connection(path) as connection:
        tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "github_pending_work" not in tables:
            raise PendingWorkPersistenceError("Legacy database has no pending-work table")
        columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(github_pending_work)")}
        required = set(_WORK_COLUMNS) - {"status"}
        if not required.issubset(columns):
            raise PendingWorkPersistenceError("Legacy pending-work schema is unsupported")
        status_expression = "status" if "status" in columns else "'waiting' AS status"
        rows = connection.execute(f"SELECT {','.join(_WORK_COLUMNS[:-1])},{status_expression} FROM github_pending_work").fetchall()
    selected: list[tuple[object, ...]] = []
    for row in rows:
        try:
            row_key = repository_ownership_key(str(row[1]))
        except PendingWorkOwnershipError:
            # A foreign malformed row remains part of the untouched backup, but
            # cannot match the valid requested key and is not selected for import.
            continue
        if row_key != repository_key:
            continue
        identity = WorkIdentity(str(row[1]), str(row[2]), str(row[3]), str(row[4]))
        if row[0] != identity.key():
            raise PendingWorkPersistenceError("Legacy selected row has an inconsistent work key")
        try:
            PendingReason(str(row[5]))
            effects = json.loads(str(row[7]))
            if not isinstance(effects, list) or not all(isinstance(effect, str) for effect in effects):
                raise ValueError("unfinished effects are not a string list")
            if str(row[11]) not in {status.value for status in ObligationStatus}:
                raise ValueError("unsupported status")
            float(row[6])
            int(row[8])
            float(row[10])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise PendingWorkPersistenceError(f"Legacy selected row {row[0]!r} is malformed") from exc
        selected.append(tuple(row))
    return selected


def _destination_state(path: Path, repository_key: str) -> tuple[bool, bool]:
    """Return (ready, conflicting) without creating or repairing the database."""
    if not path.exists():
        return False, False
    try:
        with _readonly_connection(path) as connection:
            tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables:
                return False, False
            if not {"pending_work_owner", "pending_work_initialization", "github_pending_work"}.issubset(tables):
                return False, True
            owner = connection.execute("SELECT repository_key FROM pending_work_owner WHERE singleton=1").fetchone()
            receipt = connection.execute("SELECT kind FROM pending_work_initialization WHERE singleton=1").fetchone()
            work_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(github_pending_work)")}
            if not set(_WORK_COLUMNS).issubset(work_columns):
                return False, True
            count = int(connection.execute("SELECT COUNT(*) FROM github_pending_work").fetchone()[0])
            if owner is not None and owner[0] != repository_key:
                return False, True
            if receipt is not None:
                return owner is not None and owner[0] == repository_key, owner is None
            return False, owner is not None or count != 0
    except (OSError, sqlite3.Error) as exc:
        raise PendingWorkPersistenceError(f"Destination database cannot be validated: {exc}") from exc


def resolve_pending_work_store(repository: str, *, home: Path | None = None) -> PendingWorkResolution:
    """Resolve readiness without silently importing legacy work."""
    key = repository_ownership_key(repository)
    root = home if home is not None else Path.home()
    source = root / ".auto-coder" / "github_pending_work.db"
    destination = repository_pending_work_path(repository, home=root)
    try:
        ready, conflict = _destination_state(destination, key)
        if conflict:
            return PendingWorkResolution(key, source, destination, PendingWorkReadiness.UNAVAILABLE, "destination has incompatible or uninitialized state")
        if ready:
            return PendingWorkResolution(key, source, destination, PendingWorkReadiness.READY, "destination is initialized", PendingWorkStore(destination, repository=repository, require_owner=True))
        rows = _validated_source_rows(source, key) if source.exists() else []
        if rows:
            return PendingWorkResolution(key, source, destination, PendingWorkReadiness.MIGRATION_REQUIRED, f"legacy source contains {len(rows)} owned row(s)")
        return _initialize_destination(repository, source, destination, kind="empty")
    except (OSError, sqlite3.Error, PendingWorkPersistenceError) as exc:
        return PendingWorkResolution(key, source, destination, PendingWorkReadiness.UNAVAILABLE, str(exc))


def _initialize_destination(repository: str, source: Path, destination: Path, *, kind: str, rows: list[tuple[object, ...]] | None = None) -> PendingWorkResolution:
    key = repository_ownership_key(repository)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        connection = sqlite3.connect(destination, timeout=1, isolation_level=None)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            existing_tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if existing_tables and not existing_tables.issubset({"github_pending_work", "pending_work_owner", "pending_work_initialization", "sqlite_sequence"}):
                raise PendingWorkPersistenceError("Destination contains incompatible state")
            _create_work_schema(connection)
            _create_owner_schema(connection)
            owner = connection.execute("SELECT repository_key FROM pending_work_owner WHERE singleton=1").fetchone()
            receipt = connection.execute("SELECT kind FROM pending_work_initialization WHERE singleton=1").fetchone()
            count = int(connection.execute("SELECT COUNT(*) FROM github_pending_work").fetchone()[0])
            if receipt is not None:
                if owner is None or owner[0] != key:
                    raise PendingWorkOwnershipError("Destination owner conflicts with requested repository")
                connection.commit()
            else:
                if owner is not None or count:
                    raise PendingWorkPersistenceError("Destination has state without a completed initialization record")
                connection.execute("INSERT INTO pending_work_owner VALUES (1, ?)", (key,))
                for row in rows or []:
                    connection.execute(f"INSERT INTO github_pending_work ({','.join(_WORK_COLUMNS)}) VALUES ({','.join('?' for _ in _WORK_COLUMNS)})", row)
                connection.execute("INSERT INTO pending_work_initialization VALUES (1, ?, ?, ?)", (kind, str(source), time.time()))
                connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        ready, conflict = _destination_state(destination, key)
        if not ready or conflict:
            raise PendingWorkPersistenceError("Destination commit result could not be confirmed")
        return PendingWorkResolution(key, source, destination, PendingWorkReadiness.READY, "migration completed" if kind == "legacy" else "empty initialization completed", PendingWorkStore(destination, repository=repository, require_owner=True))
    except (OSError, sqlite3.Error, PendingWorkPersistenceError) as exc:
        # A failed commit call can have an unknown result. Durable reopened
        # state, rather than control flow, is authoritative.
        try:
            ready, conflict = _destination_state(destination, key)
            if ready and not conflict:
                return PendingWorkResolution(key, source, destination, PendingWorkReadiness.READY, "migration commit confirmed after uncertain result", PendingWorkStore(destination, repository=repository, require_owner=True))
        except PendingWorkPersistenceError:
            pass
        return PendingWorkResolution(key, source, destination, PendingWorkReadiness.UNAVAILABLE, str(exc))


def migrate_pending_work_store(repository: str, *, offline: bool, home: Path | None = None) -> PendingWorkResolution:
    """Perform the explicitly acknowledged, source-preserving legacy cutover."""
    key = repository_ownership_key(repository)
    root = home if home is not None else Path.home()
    source = root / ".auto-coder" / "github_pending_work.db"
    destination = repository_pending_work_path(repository, home=root)
    try:
        ready, conflict = _destination_state(destination, key)
        if ready:
            return PendingWorkResolution(key, source, destination, PendingWorkReadiness.READY, "already initialized", PendingWorkStore(destination, repository=repository, require_owner=True))
        if conflict:
            return PendingWorkResolution(key, source, destination, PendingWorkReadiness.UNAVAILABLE, "destination has incompatible or uninitialized state")
        if not offline:
            return PendingWorkResolution(key, source, destination, PendingWorkReadiness.MIGRATION_REQUIRED, "legacy transfer requires --offline acknowledgement")
        if not source.exists():
            return _initialize_destination(repository, source, destination, kind="empty")
        rows = _validated_source_rows(source, key)
        return _initialize_destination(repository, source, destination, kind="legacy" if rows else "empty", rows=rows)
    except (OSError, sqlite3.Error, PendingWorkPersistenceError) as exc:
        return PendingWorkResolution(key, source, destination, PendingWorkReadiness.UNAVAILABLE, str(exc))


class PendingWorkStore:
    """SQLite-backed semantic retry queue, shared across workers and restarts."""

    def __init__(self, db_path: Path, *, repository: str | None = None, require_owner: bool = False) -> None:
        self._db_path = db_path
        self._repository = repository
        self._repository_key = repository_ownership_key(repository) if repository is not None else None
        # A store opened through the readiness resolver never creates or
        # repairs its database and re-verifies the durable owner on every use.
        self._require_owner = require_owner
        if require_owner and self._repository_key is None:
            raise PendingWorkOwnershipError("An owner-verified pending-work store requires a repository binding")

    @property
    def db_path(self) -> Path:
        return self._db_path

    def scoped(self, repository: str) -> "PendingWorkStore":
        """Return an immutable repository-authorized view of this database."""
        return PendingWorkStore(self._db_path, repository=repository, require_owner=self._require_owner)

    def _owns(self, identity: WorkIdentity) -> bool:
        if self._repository_key is None:
            return True
        try:
            return repository_ownership_key(identity.repository) == self._repository_key
        except PendingWorkOwnershipError:
            return False

    def _require_owned(self, identity: WorkIdentity) -> None:
        if not self._owns(identity):
            logger.error(
                "Pending-work ownership refused: configured repository={!r}, obligation repository={!r}",
                self._repository,
                identity.repository,
            )
            raise PendingWorkOwnershipError(f"Pending-work repository {identity.repository!r} is not owned by {self._repository!r}")

    def _owned_only(self, obligations: list[PendingObligation]) -> list[PendingObligation]:
        return [obligation for obligation in obligations if self._owns(obligation.identity)]

    def _require_stored_row_owned(self, connection: sqlite3.Connection, identity: WorkIdentity) -> None:
        """Reject a row whose repository column disagrees with scoped authority."""
        if self._repository_key is None:
            return
        row = connection.execute(
            "SELECT repository FROM github_pending_work WHERE work_key=?",
            (identity.key(),),
        ).fetchone()
        if row is not None and repository_ownership_key(str(row[0])) != self._repository_key:
            logger.error(
                "Pending-work stored-row ownership refused: configured repository={!r}, obligation repository={!r}",
                self._repository,
                row[0],
            )
            raise PendingWorkOwnershipError(f"Stored pending-work repository {row[0]!r} is not owned by {self._repository!r}")

    def _verify_owner(self, connection: sqlite3.Connection) -> None:
        tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        owner = connection.execute("SELECT repository_key FROM pending_work_owner WHERE singleton=1").fetchone() if "pending_work_owner" in tables else None
        receipt = connection.execute("SELECT kind FROM pending_work_initialization WHERE singleton=1").fetchone() if "pending_work_initialization" in tables else None
        if receipt is None or owner is None or owner[0] != self._repository_key:
            logger.error("Pending-work storage refused: repository={!r} storage={} has no matching durable owner/initialization record", self._repository, self._db_path)
            raise PendingWorkOwnershipError(f"Pending-work storage {self._db_path} is not initialized for {self._repository!r}")

    def _connect(self) -> sqlite3.Connection:
        if self._require_owner:
            if not self._db_path.exists():
                logger.error("Pending-work storage refused: repository={!r} storage={} is missing", self._repository, self._db_path)
                raise PendingWorkOwnershipError(f"Pending-work storage {self._db_path} is missing for {self._repository!r}")
            connection = sqlite3.connect(self._db_path, timeout=30)
            try:
                self._verify_owner(connection)
            except BaseException:
                connection.close()
                raise
            connection.execute("PRAGMA journal_mode=WAL")
            return connection
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self._db_path, timeout=30)
        connection.execute("PRAGMA journal_mode=WAL")
        _create_work_schema(connection)
        # Preflight-schema databases predate the status column. A pre-existing
        # row cannot be safely interpreted as anything but eligible for
        # resumption, so it defaults to waiting rather than being dropped.
        columns = {row[1] for row in connection.execute("PRAGMA table_info(github_pending_work)")}
        if "status" not in columns:
            connection.execute("ALTER TABLE github_pending_work ADD COLUMN status TEXT NOT NULL DEFAULT 'waiting'")
        return connection

    def defer(
        self,
        identity: WorkIdentity,
        error: GitHubRequestError,
        unfinished_effects: tuple[str, ...],
        *,
        governor_deadline: float | None = None,
        now: float | None = None,
    ) -> PendingObligation:
        """Atomically retain work; only actual throttle responses spend retries."""
        self._require_owned(identity)
        current_time = time.time() if now is None else now
        classification = error.outcome.classification
        if classification is GitHubApiOutcome.REFUSED:
            reason = PendingReason.ADMISSION_DEFERRED
        elif classification is GitHubApiOutcome.AUTHENTICATION_FAILURE:
            reason = PendingReason.AUTHENTICATION
        elif classification is GitHubApiOutcome.FORBIDDEN:
            reason = PendingReason.FORBIDDEN
        elif error.outcome.delivery.value == "indeterminate_after_possible_send":
            reason = PendingReason.INDETERMINATE
        elif classification in {GitHubApiOutcome.PRIMARY_THROTTLED, GitHubApiOutcome.SECONDARY_THROTTLED, GitHubApiOutcome.THROTTLED}:
            reason = PendingReason.THROTTLED
        else:
            reason = PendingReason.EVALUATION_FAILED
        last_error = str(error)
        if reason is PendingReason.EVALUATION_FAILED:
            # Only typed classification/status are safe diagnostic evidence;
            # request context and provider messages may contain raw data.
            status = f" (HTTP {error.outcome.status})" if error.outcome.status is not None else ""
            last_error = f"GitHub request failed: {classification.value}{status}. Check the referenced resource, repository and access; correct the cause, then use pending-work retry for this obligation."
        retry_after = error.outcome.metadata.retry_after_seconds or 0.0
        # A local admission deferral (e.g. GitHubRequestDeferred) carries the
        # governor's own computed retry_at, derived from real cooldown/queue
        # state; an explicit governor_deadline argument still takes priority
        # when the caller has a more specific deadline to enforce.
        known_deadline = governor_deadline if governor_deadline is not None else getattr(error, "retry_at", None)
        due = max(current_time + retry_after, known_deadline if known_deadline is not None else current_time)
        if classification is GitHubApiOutcome.REFUSED:
            # REQ-001: self-notifications, unrelated completions, and generic
            # wake calls must never let this same obligation re-run sooner
            # than one second after this deferral was handled, regardless of
            # whether the governor's own retry_at is now-or-earlier, missing,
            # or otherwise cannot be trusted as a positive future deadline.
            due = max(due, current_time + MIN_LOCAL_RETRY_INTERVAL_SECONDS)
        try:
            with _LOCK, self._connect() as connection:
                self._require_stored_row_owned(connection, identity)
                row = connection.execute(
                    "SELECT throttle_attempts, not_before, unfinished_effects FROM github_pending_work WHERE work_key=?",
                    (identity.key(),),
                ).fetchone()
                attempts = int(row[0]) if row else 0
                if reason is PendingReason.THROTTLED:
                    attempts += 1
                    if attempts > MAX_THROTTLED_RETRIES:
                        reason = PendingReason.RETRIES_EXHAUSTED
                prior_due = float(row[1]) if row else 0.0
                prior_effects = tuple(json.loads(row[2])) if row else ()
                effects = tuple(dict.fromkeys((*prior_effects, *unfinished_effects)))
                # Evaluation failures, auth, forbidden, ambiguity and exhausted retries are
                # operational blocks: they are never timer-driven.
                if reason not in {PendingReason.THROTTLED, PendingReason.ADMISSION_DEFERRED}:
                    due = 0.0
                scheduled_for = max(due, prior_due) if reason in {PendingReason.THROTTLED, PendingReason.ADMISSION_DEFERRED} else 0.0
                # A defer() call always follows work that is no longer actively
                # dispatched (either newly retained or re-armed after a stage
                # handler reported an error), so it releases any running claim.
                obligation = PendingObligation(identity, reason, scheduled_for, effects, attempts, last_error, ObligationStatus.WAITING.value)
                connection.execute(
                    "INSERT OR REPLACE INTO github_pending_work VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        identity.key(),
                        identity.repository,
                        identity.entity,
                        identity.stage,
                        identity.revision,
                        reason.value,
                        obligation.not_before,
                        json.dumps(effects),
                        attempts,
                        obligation.last_error,
                        current_time,
                        obligation.status,
                    ),
                )
                return obligation
        except PendingWorkOwnershipError:
            raise
        except Exception as exc:
            logger.error("Could not persist GitHub pending obligation {}: {}", identity.key(), exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be persisted") from exc

    def block(self, identity: WorkIdentity, reason: PendingReason, error: str) -> PendingObligation:
        """Preserve unfinished effects as a non-automatic operational block."""
        self._require_owned(identity)
        if reason in {PendingReason.THROTTLED, PendingReason.ADMISSION_DEFERRED}:
            raise ValueError("An automatically retryable reason cannot be stored as an operational block")
        try:
            with _LOCK, self._connect() as connection:
                self._require_stored_row_owned(connection, identity)
                row = connection.execute(
                    "SELECT unfinished_effects, throttle_attempts FROM github_pending_work WHERE work_key=?",
                    (identity.key(),),
                ).fetchone()
                if row is None:
                    raise PendingWorkPersistenceError(f"Pending obligation {identity.key()} does not exist")
                effects = tuple(json.loads(row[0]))
                attempts = int(row[1])
                connection.execute(
                    "UPDATE github_pending_work SET reason=?, not_before=0, last_error=?, status=?, updated_at=? WHERE work_key=?",
                    (reason.value, error, ObligationStatus.WAITING.value, time.time(), identity.key()),
                )
                return PendingObligation(identity, reason, 0.0, effects, attempts, error, ObligationStatus.WAITING.value)
        except PendingWorkPersistenceError:
            raise
        except Exception as exc:
            logger.error("Could not block GitHub pending obligation {}: {}", identity.key(), exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be updated") from exc

    def due(self, now: float | None = None) -> list[PendingObligation]:
        """Obligations eligible for a fresh dispatch: waiting and past their deadline."""
        current_time = time.time() if now is None else now
        try:
            with _LOCK, self._connect() as connection:
                rows = connection.execute(
                    "SELECT repository,entity,stage,revision,reason,not_before,unfinished_effects,throttle_attempts,last_error " "FROM github_pending_work WHERE status=? AND not_before > 0 AND not_before <= ? ORDER BY not_before",
                    (ObligationStatus.WAITING.value, current_time),
                ).fetchall()
            return self._owned_only([PendingObligation(WorkIdentity(*row[:4]), PendingReason(row[4]), row[5], tuple(json.loads(row[6])), row[7], row[8]) for row in rows])
        except Exception as exc:
            logger.error("Could not read GitHub pending obligations: {}", exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be read") from exc

    def next_due_at(self) -> float | None:
        """Earliest not-before among waiting obligations, or None if none are scheduled."""
        try:
            with _LOCK, self._connect() as connection:
                row = connection.execute(
                    "SELECT MIN(not_before) FROM github_pending_work WHERE status=? AND not_before > 0",
                    (ObligationStatus.WAITING.value,),
                ).fetchone()
            if self._repository_key is None:
                return float(row[0]) if row and row[0] is not None else None
            deadlines = [item.not_before for item in self.due(float("inf"))]
            return min(deadlines) if deadlines else None
        except Exception as exc:
            logger.error("Could not read next GitHub pending obligation deadline: {}", exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be read") from exc

    def interrupted(self) -> list[PendingObligation]:
        """Obligations left 'running' by a process that stopped before completing dispatch."""
        try:
            with _LOCK, self._connect() as connection:
                rows = connection.execute(
                    "SELECT repository,entity,stage,revision,reason,not_before,unfinished_effects,throttle_attempts,last_error " "FROM github_pending_work WHERE status=?",
                    (ObligationStatus.RUNNING.value,),
                ).fetchall()
            return self._owned_only([PendingObligation(WorkIdentity(*row[:4]), PendingReason(row[4]), row[5], tuple(json.loads(row[6])), row[7], row[8], ObligationStatus.RUNNING.value) for row in rows])
        except Exception as exc:
            logger.error("Could not read interrupted GitHub pending obligations: {}", exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be read") from exc

    def has_pending_entity(self, entity: str) -> bool:
        """Include running and blocked work without loading unrelated obligations."""
        with _LOCK, self._connect() as connection:
            rows = connection.execute("SELECT repository FROM github_pending_work WHERE entity = ?", (entity,))
            return any(self._repository_key is None or repository_ownership_key(repository) == self._repository_key for (repository,) in rows)

    def all_pending(self) -> list[PendingObligation]:
        """Every retained obligation, for status/observability views."""
        try:
            with _LOCK, self._connect() as connection:
                rows = connection.execute("SELECT repository,entity,stage,revision,reason,not_before,unfinished_effects,throttle_attempts,last_error,status " "FROM github_pending_work ORDER BY updated_at").fetchall()
            return self._owned_only([PendingObligation(WorkIdentity(*row[:4]), PendingReason(row[4]), row[5], tuple(json.loads(row[6])), row[7], row[8], row[9]) for row in rows])
        except Exception as exc:
            logger.error("Could not read GitHub pending obligations: {}", exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be read") from exc

    def get(self, identity: WorkIdentity) -> PendingObligation | None:
        """Current state of one obligation, regardless of status or deadline."""
        self._require_owned(identity)
        try:
            with _LOCK, self._connect() as connection:
                self._require_stored_row_owned(connection, identity)
                row = connection.execute(
                    "SELECT reason,not_before,unfinished_effects,throttle_attempts,last_error,status FROM github_pending_work WHERE work_key=?",
                    (identity.key(),),
                ).fetchone()
            if row is None:
                return None
            return PendingObligation(identity, PendingReason(row[0]), row[1], tuple(json.loads(row[2])), row[3], row[4], row[5])
        except PendingWorkOwnershipError:
            raise
        except Exception as exc:
            logger.error("Could not read GitHub pending obligation {}: {}", identity.key(), exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be read") from exc

    def mark_running(self, identity: WorkIdentity) -> None:
        """Claim an obligation for an in-progress handler dispatch."""
        self._require_owned(identity)
        try:
            with _LOCK, self._connect() as connection:
                self._require_stored_row_owned(connection, identity)
                connection.execute(
                    "UPDATE github_pending_work SET status=?, updated_at=? WHERE work_key=?",
                    (ObligationStatus.RUNNING.value, time.time(), identity.key()),
                )
        except PendingWorkOwnershipError:
            raise
        except Exception as exc:
            logger.error("Could not mark GitHub pending obligation running {}: {}", identity.key(), exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be updated") from exc

    def mark_waiting(self, identity: WorkIdentity, *, commit_fallback: float | None = None) -> None:
        """Release a claim, optionally extending the schedule for missing commit proof."""
        self._require_owned(identity)
        try:
            with _LOCK, self._connect() as connection:
                self._require_stored_row_owned(connection, identity)
                if commit_fallback is not None:
                    connection.execute(
                        "UPDATE github_pending_work SET status=?, reason=CASE WHEN not_before > ? THEN reason ELSE ? END, not_before=MAX(not_before, ?), last_error=?, updated_at=? WHERE work_key=? AND status=?",
                        (ObligationStatus.WAITING.value, commit_fallback, PendingReason.COMMIT_PROOF.value, commit_fallback, PendingReason.COMMIT_PROOF.value, time.time(), identity.key(), ObligationStatus.RUNNING.value),
                    )
                    return
                connection.execute(
                    "UPDATE github_pending_work SET status=?, updated_at=? WHERE work_key=?",
                    (ObligationStatus.WAITING.value, time.time(), identity.key()),
                )
        except PendingWorkOwnershipError:
            raise
        except Exception as exc:
            logger.error("Could not mark GitHub pending obligation waiting {}: {}", identity.key(), exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be updated") from exc

    def wake_commit_receipt(self, held: PendingObligation) -> bool:
        """Advance only the observed local wait, preserving concurrent admission changes."""
        identity = held.identity
        self._require_owned(identity)
        if identity.stage != LOCAL_PR_REPAIR_FINALIZATION_STAGE:
            return False
        now = time.time()
        with _LOCK, self._connect() as connection:
            self._require_stored_row_owned(connection, identity)
            return (
                connection.execute(
                    "UPDATE github_pending_work SET not_before=?, updated_at=? WHERE work_key=? AND status=? AND reason=? AND not_before=? AND not_before>?",
                    (now, now, identity.key(), ObligationStatus.WAITING.value, PendingReason.COMMIT_PROOF.value, held.not_before, now),
                ).rowcount
                == 1
            )

    def manual_retry(self, identity: WorkIdentity, now: float | None = None) -> PendingObligation | None:
        """Explicit operator retry: clear only the selected retry block/count.

        Confirmed effect receipts (``unfinished_effects`` already trimmed by
        ``complete_effect``) and the original reason are preserved; only the
        deadline and throttle counter are reset so the scheduler may offer the
        obligation to its stage handler again, which still goes through the
        shared governor for admission.
        """
        self._require_owned(identity)
        current_time = time.time() if now is None else now
        try:
            with _LOCK, self._connect() as connection:
                self._require_stored_row_owned(connection, identity)
                row = connection.execute(
                    "SELECT reason,unfinished_effects,last_error,not_before,status FROM github_pending_work WHERE work_key=?",
                    (identity.key(),),
                ).fetchone()
                if row is None:
                    return None
                # An exact operator retry may advance a local proof wait,
                # but cannot override HTTP admission or steal a running claim.
                if identity.stage == LOCAL_PR_REPAIR_FINALIZATION_STAGE and (row[4] == ObligationStatus.RUNNING.value or (row[3] > current_time and row[0] != PendingReason.COMMIT_PROOF.value)):
                    return None
                connection.execute(
                    "UPDATE github_pending_work SET not_before=?, throttle_attempts=0, status=?, updated_at=? WHERE work_key=?",
                    (current_time, ObligationStatus.WAITING.value, current_time, identity.key()),
                )
                return PendingObligation(identity, PendingReason(row[0]), current_time, tuple(json.loads(row[1])), 0, row[2], ObligationStatus.WAITING.value)
        except PendingWorkOwnershipError:
            raise
        except Exception as exc:
            logger.error("Could not manually retry GitHub pending obligation {}: {}", identity.key(), exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be updated") from exc

    def schedule_reevaluation(
        self,
        identity: WorkIdentity,
        effects: tuple[str, ...] = (),
        now: float | None = None,
    ) -> PendingObligation:
        """Schedule a durable normal re-evaluation obligation (e.g. following an operator grant).

        Ensures the obligation is in WAITING status with not_before <= current_time,
        making it immediately due for dispatch without requiring a new commit or --force.
        """
        self._require_owned(identity)
        current_time = time.time() if now is None else now
        try:
            with _LOCK, self._connect() as connection:
                self._require_stored_row_owned(connection, identity)
                row = connection.execute(
                    "SELECT unfinished_effects FROM github_pending_work WHERE work_key=?",
                    (identity.key(),),
                ).fetchone()
                prior_effects = tuple(json.loads(row[0])) if row else ()
                all_effects = tuple(dict.fromkeys((*prior_effects, *effects)))
                obligation = PendingObligation(
                    identity=identity,
                    reason=PendingReason.ADMISSION_DEFERRED,
                    not_before=current_time,
                    unfinished_effects=all_effects,
                    throttle_attempts=0,
                    last_error="",
                    status=ObligationStatus.WAITING.value,
                )
                connection.execute(
                    "INSERT OR REPLACE INTO github_pending_work VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        identity.key(),
                        identity.repository,
                        identity.entity,
                        identity.stage,
                        identity.revision,
                        obligation.reason.value,
                        obligation.not_before,
                        json.dumps(obligation.unfinished_effects),
                        0,
                        "",
                        current_time,
                        obligation.status,
                    ),
                )
                return obligation
        except PendingWorkOwnershipError:
            raise
        except Exception as exc:
            logger.error("Could not schedule GitHub reevaluation obligation {}: {}", identity.key(), exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be persisted") from exc

    def ensure_reevaluation(
        self,
        identity: WorkIdentity,
        effects: tuple[str, ...] = (),
        now: float | None = None,
    ) -> PendingObligation:
        """Create a due obligation without disturbing an existing retry claim.

        Recovery discovery is level-triggered and can run repeatedly.  Unlike
        :meth:`schedule_reevaluation`, rediscovery must not reset a retained
        deadline, retry count, operational block, or running claim.
        """
        self._require_owned(identity)
        current_time = time.time() if now is None else now
        try:
            with _LOCK, self._connect() as connection:
                self._require_stored_row_owned(connection, identity)
                row = connection.execute(
                    "SELECT reason,not_before,unfinished_effects,throttle_attempts,last_error,status " "FROM github_pending_work WHERE work_key=?",
                    (identity.key(),),
                ).fetchone()
                if row is not None:
                    prior_effects = tuple(json.loads(row[2]))
                    merged = tuple(dict.fromkeys((*prior_effects, *effects)))
                    if merged != prior_effects:
                        connection.execute(
                            "UPDATE github_pending_work SET unfinished_effects=?, updated_at=? WHERE work_key=?",
                            (json.dumps(merged), current_time, identity.key()),
                        )
                    return PendingObligation(
                        identity,
                        PendingReason(row[0]),
                        float(row[1]),
                        merged,
                        int(row[3]),
                        str(row[4]),
                        str(row[5]),
                    )
                obligation = PendingObligation(
                    identity,
                    PendingReason.ADMISSION_DEFERRED,
                    current_time,
                    tuple(dict.fromkeys(effects)),
                    0,
                    "",
                    ObligationStatus.WAITING.value,
                )
                connection.execute(
                    "INSERT INTO github_pending_work VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        identity.key(),
                        identity.repository,
                        identity.entity,
                        identity.stage,
                        identity.revision,
                        obligation.reason.value,
                        obligation.not_before,
                        json.dumps(obligation.unfinished_effects),
                        0,
                        "",
                        current_time,
                        obligation.status,
                    ),
                )
                return obligation
        except PendingWorkOwnershipError:
            raise
        except Exception as exc:
            logger.error("Could not ensure GitHub pending obligation {}: {}", identity.key(), exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be persisted") from exc

    def complete_effect(self, identity: WorkIdentity, effect: str) -> bool:
        """Confirm one durable effect without completing its independent siblings."""
        self._require_owned(identity)
        try:
            with _LOCK, self._connect() as connection:
                self._require_stored_row_owned(connection, identity)
                row = connection.execute("SELECT unfinished_effects FROM github_pending_work WHERE work_key=?", (identity.key(),)).fetchone()
                if row is None:
                    return False
                remaining = tuple(item for item in json.loads(row[0]) if item != effect)
                if remaining:
                    connection.execute(
                        "UPDATE github_pending_work SET unfinished_effects=?, updated_at=? WHERE work_key=?",
                        (json.dumps(remaining), time.time(), identity.key()),
                    )
                else:
                    connection.execute("DELETE FROM github_pending_work WHERE work_key=?", (identity.key(),))
                return True
        except PendingWorkOwnershipError:
            raise
        except Exception as exc:
            logger.error("Could not complete GitHub pending effect {}: {}", identity.key(), exc)
            raise PendingWorkPersistenceError("GitHub pending effect could not be persisted") from exc

    def supersede(self, identity: WorkIdentity) -> None:
        """Discard effects after an authoritative refresh proves the revision stale."""
        self._require_owned(identity)
        try:
            with _LOCK, self._connect() as connection:
                self._require_stored_row_owned(connection, identity)
                connection.execute("DELETE FROM github_pending_work WHERE work_key=?", (identity.key(),))
        except PendingWorkOwnershipError:
            raise
        except Exception as exc:
            logger.error("Could not supersede GitHub pending obligation {}: {}", identity.key(), exc)
            raise PendingWorkPersistenceError("GitHub pending work could not be updated") from exc


def get_pending_work_store(repository: str) -> PendingWorkStore:
    """Return the READY store owned by ``repository`` or refuse.

    The repository must be the explicit engine/invocation target or the
    identity of the obligation being processed; there is no ambient default.
    A destination that is not READY raises :class:`PendingWorkNotReadyError`
    rather than falling back to any other database.
    """
    repository_ownership_key(repository)
    destination = repository_pending_work_path(repository)
    with _REGISTRY_LOCK:
        cached = _READY_STORES.get(destination)
        if cached is not None:
            # A cached store is not proof of readiness: re-verify the durable
            # owner and initialization record for every invocation, and never
            # re-initialize a destination that has since disappeared.
            key = repository_ownership_key(repository)
            source = default_pending_work_path()
            try:
                ready, conflict = _destination_state(destination, key)
                detail = "destination has incompatible state" if conflict else "destination is no longer initialized"
            except PendingWorkPersistenceError as exc:
                ready, detail = False, str(exc)
            if ready:
                return cached
            del _READY_STORES[destination]
            resolution = PendingWorkResolution(key, source, destination, PendingWorkReadiness.UNAVAILABLE, detail)
            logger.error("Pending-work readiness refused: repository={} readiness={} storage={} detail={}", key, resolution.readiness.value, destination, detail)
            raise PendingWorkNotReadyError(resolution)
        resolution = resolve_pending_work_store(repository)
        if resolution.readiness is not PendingWorkReadiness.READY or resolution.store is None:
            logger.error("Pending-work readiness refused: repository={} readiness={} storage={} detail={}", resolution.repository, resolution.readiness.value, resolution.destination, resolution.detail)
            raise PendingWorkNotReadyError(resolution)
        _READY_STORES[destination] = resolution.store
        return resolution.store


def resolve_existing_pending_work_store(repository: str, *, home: Path | None = None) -> PendingWorkResolution:
    """Like :func:`resolve_pending_work_store` but never creates a destination.

    Operator commands that only mutate retained work use this so that a
    missing or unmigrated repository is reported instead of initialized.
    """
    key = repository_ownership_key(repository)
    root = home if home is not None else Path.home()
    source = root / ".auto-coder" / "github_pending_work.db"
    destination = repository_pending_work_path(repository, home=root)
    try:
        ready, conflict = _destination_state(destination, key)
        if conflict:
            return PendingWorkResolution(key, source, destination, PendingWorkReadiness.UNAVAILABLE, "destination has incompatible or uninitialized state")
        if ready:
            return PendingWorkResolution(key, source, destination, PendingWorkReadiness.READY, "destination is initialized", PendingWorkStore(destination, repository=repository, require_owner=True))
        rows = _validated_source_rows(source, key) if source.exists() else []
        if rows:
            return PendingWorkResolution(key, source, destination, PendingWorkReadiness.MIGRATION_REQUIRED, f"legacy source contains {len(rows)} owned row(s)")
        return PendingWorkResolution(key, source, destination, PendingWorkReadiness.UNAVAILABLE, "no initialized destination exists")
    except (OSError, sqlite3.Error, PendingWorkPersistenceError) as exc:
        return PendingWorkResolution(key, source, destination, PendingWorkReadiness.UNAVAILABLE, str(exc))


class PendingWorkStorageState(str, Enum):
    INITIALIZED = "initialized"
    MIGRATION_REQUIRED = "migration-required"


@dataclass(frozen=True)
class PendingWorkView:
    """Retained work observed in one storage location by read-only inspection."""

    repository: str
    storage: Path
    state: PendingWorkStorageState
    obligations: tuple[PendingObligation, ...] = ()


@dataclass(frozen=True)
class PendingWorkInspection:
    views: tuple[PendingWorkView, ...] = ()
    errors: tuple[str, ...] = ()


def _read_obligations(connection: sqlite3.Connection, repository_key: str | None = None) -> list[PendingObligation]:
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(github_pending_work)")}
    if not (set(_WORK_COLUMNS) - {"status"}).issubset(columns):
        raise PendingWorkPersistenceError("pending-work schema is unsupported")
    status_expression = "status" if "status" in columns else "'waiting'"
    rows = connection.execute(f"SELECT repository,entity,stage,revision,reason,not_before,unfinished_effects,throttle_attempts,last_error,{status_expression} FROM github_pending_work ORDER BY updated_at").fetchall()
    obligations = [PendingObligation(WorkIdentity(*row[:4]), PendingReason(row[4]), row[5], tuple(json.loads(row[6])), row[7], row[8], row[9]) for row in rows]
    return obligations


def _repository_bucket(repository: str) -> str:
    try:
        return repository_ownership_key(repository)
    except PendingWorkOwnershipError:
        return repository


def inspect_pending_work(repository: str | None = None, *, home: Path | None = None) -> PendingWorkInspection:
    """Read-only aggregate view of retained work; it grants no execution authority.

    Initialized repository stores are shown from their destinations. Legacy
    rows are shown only for repositories without a valid completed
    destination record, so an initialized repository's preserved backup is
    never presented as live work. Nothing is created, imported, or modified.
    """
    root = home if home is not None else Path.home()
    filter_key = repository_ownership_key(repository) if repository is not None else None
    repositories_dir = root / ".auto-coder" / "repositories"
    legacy = root / ".auto-coder" / "github_pending_work.db"
    views: list[PendingWorkView] = []
    errors: list[str] = []
    initialized: set[str] = set()

    if filter_key is not None:
        candidates = [repository_pending_work_path(filter_key, home=root)]
    else:
        candidates = sorted(repositories_dir.glob("*/github_pending_work.db")) if repositories_dir.is_dir() else []
    for path in candidates:
        if not path.exists():
            continue
        try:
            with _readonly_connection(path) as connection:
                tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not tables:
                    continue
                if not {"pending_work_owner", "pending_work_initialization", "github_pending_work"}.issubset(tables):
                    raise PendingWorkPersistenceError("destination has incompatible or uninitialized state")
                owner = connection.execute("SELECT repository_key FROM pending_work_owner WHERE singleton=1").fetchone()
                receipt = connection.execute("SELECT kind FROM pending_work_initialization WHERE singleton=1").fetchone()
                if owner is None or receipt is None:
                    raise PendingWorkPersistenceError("destination has no completed owner/initialization record")
                owner_key = str(owner[0])
                if hashlib.sha256(owner_key.encode("utf-8")).hexdigest() != path.parent.name:
                    raise PendingWorkPersistenceError(f"destination owner {owner_key!r} does not match its storage location")
                all_rows = _read_obligations(connection)
                obligations = tuple(item for item in all_rows if _repository_bucket(item.identity.repository) == owner_key)
                if len(obligations) != len(all_rows):
                    raise PendingWorkPersistenceError(f"destination owned by {owner_key!r} retains {len(all_rows) - len(obligations)} obligation(s) for another repository")
        except (OSError, sqlite3.Error, PendingWorkPersistenceError, ValueError) as exc:
            errors.append(f"storage {path} is unavailable or inconsistent: {exc}")
            continue
        initialized.add(owner_key)
        if filter_key is None or owner_key == filter_key:
            views.append(PendingWorkView(owner_key, path, PendingWorkStorageState.INITIALIZED, obligations))

    if legacy.exists():
        try:
            with _readonly_connection(legacy) as connection:
                tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                legacy_obligations = _read_obligations(connection) if "github_pending_work" in tables else []
        except (OSError, sqlite3.Error, PendingWorkPersistenceError, ValueError) as exc:
            errors.append(f"legacy storage {legacy} is unavailable or inconsistent: {exc}")
            legacy_obligations = []
        buckets: dict[str, list[PendingObligation]] = {}
        for obligation in legacy_obligations:
            bucket = _repository_bucket(obligation.identity.repository)
            if bucket in initialized or (filter_key is not None and bucket != filter_key):
                continue
            buckets.setdefault(bucket, []).append(obligation)
        for bucket, items in sorted(buckets.items()):
            views.append(PendingWorkView(bucket, legacy, PendingWorkStorageState.MIGRATION_REQUIRED, tuple(items)))
    return PendingWorkInspection(tuple(views), tuple(errors))


@dataclass(frozen=True)
class StageOutcome:
    """What a stage handler accomplished for one dispatch or recovery call.

    ``error`` re-defers the obligation's still-unfinished effects through the
    normal semantic-retry accounting; a handler must not resend a mutation
    itself when delivery is merely uncertain, so an indeterminate result
    should be reported through ``error`` (``DeliveryCertainty.INDETERMINATE``)
    rather than silently retried inside the handler.
    """

    completed_effects: tuple[str, ...] = ()
    error: GitHubRequestError | None = None
    superseded: bool = False
    governor_deadline: float | None = None
    blocked_reason: PendingReason | None = None
    blocked_error: str = ""
    wait_for_commit_proof: bool = False


class StageHandler(Protocol):
    """A registered semantic stage that owns current-input validation and delivery."""

    def dispatch(self, obligation: PendingObligation) -> StageOutcome:
        """Attempt the obligation's unfinished effects for the first time this claim."""
        ...

    def recover(self, obligation: PendingObligation) -> StageOutcome:
        """Resume an obligation left 'running' by a controller that stopped mid-dispatch.

        Delivery may or may not have happened; this must not blindly resend a
        mutation and should consult the owning stage's own delivery evidence.
        """
        ...


class PendingWorkScheduler:
    """Daemon service that dispatches durable obligations to their stage handlers.

    The governor owns HTTP admission; this service owns *when* a registered
    semantic stage may resume retained work, waking on due deadlines or an
    explicit :meth:`wake` call (for example from an admission-change
    notification) rather than polling tightly.
    """

    def __init__(
        self,
        store: PendingWorkStore,
        *,
        repository: str | None,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._repository = repository
        self._repository_key = repository_ownership_key(repository) if repository is not None else None
        self._store = store.scoped(repository) if repository is not None else store
        self._poll_interval = poll_interval
        self._clock = clock
        self._handlers: dict[str, StageHandler] = {}
        self._wake_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._in_flight: set[str] = set()
        self._in_flight_lock = threading.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self._wake_generation = 0
        self._regular_wait_deadline = 0.0
        # These are references to an already armed regular wait, not new
        # durable retry deadlines or admission authority.
        self._unchanged_waits: dict[str, tuple[float, int]] = {}

    def register_handler(self, stage: str, handler: StageHandler) -> None:
        """Register the owning handler for a semantic stage before the loop starts."""
        self._handlers[stage] = handler

    def wake(self) -> None:
        """Interrupt an idle wait, e.g. after an admission-change notification."""
        with self._in_flight_lock:
            self._wake_generation += 1
        self._notify()

    def _notify(self) -> None:
        """Request a scan without manufacturing an independent external wake."""
        event = self._wake_event
        loop = self._loop
        if event is not None and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(event.set)

    def manual_retry(self, identity: WorkIdentity) -> PendingObligation | None:
        """Operator-triggered retry of one selected retry-blocked obligation."""
        obligation = self._store.manual_retry(identity)
        if obligation is not None:
            self.wake()
        return obligation

    def snapshot(self) -> list[dict[str, object]]:
        """Observable view of every retained obligation for daemon status reporting."""
        try:
            obligations = self._store.all_pending()
        except PendingWorkPersistenceError as exc:
            logger.error("Pending-work status snapshot unavailable: {}", exc)
            return []
        result: list[dict[str, object]] = []
        for obligation in obligations:
            blocked_reason: str | None = None
            if obligation.status == ObligationStatus.WAITING.value and obligation.identity.stage not in self._handlers:
                blocked_reason = "no registered stage handler"
            elif not obligation.automatically_retryable and obligation.status == ObligationStatus.WAITING.value:
                blocked_reason = f"operational block: {obligation.reason.value}"
            result.append(
                {
                    "repository": obligation.identity.repository,
                    "entity": obligation.identity.entity,
                    "stage": obligation.identity.stage,
                    "revision": obligation.identity.revision,
                    "reason": obligation.reason.value,
                    "status": obligation.status,
                    "not_before": obligation.not_before,
                    "unfinished_effects": list(obligation.unfinished_effects),
                    "throttle_attempts": obligation.throttle_attempts,
                    "blocked": blocked_reason,
                }
            )
        return result

    async def run(self, shutdown_event: asyncio.Event) -> None:
        """Recover interrupted work, then dispatch due obligations until shutdown.

        Cancellation (e.g. from the daemon's drain) leaves any in-flight
        dispatch's row as 'running' in the store rather than marking it
        waiting or complete, so a genuine crash and a cooperative shutdown are
        recovered identically on the next start.
        """
        if self._repository_key is None:
            raise PendingWorkOwnershipError("Pending-work scheduler cannot run without a repository binding")
        self._loop = asyncio.get_running_loop()
        self._wake_event = asyncio.Event()
        self._regular_wait_deadline = self._clock() + self._poll_interval
        try:
            await self._recover_interrupted()
            while not shutdown_event.is_set():
                delay = self._next_delay()
                # A nearer unrelated deadline may advance the eligibility scan,
                # but cannot change this wait's configured no-progress cadence.
                self._regular_wait_deadline = self._clock() + self._poll_interval
                wake_wait = asyncio.ensure_future(self._wake_event.wait())
                shutdown_wait = asyncio.ensure_future(shutdown_event.wait())
                try:
                    await asyncio.wait({wake_wait, shutdown_wait}, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in (wake_wait, shutdown_wait):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(wake_wait, shutdown_wait, return_exceptions=True)
                self._wake_event.clear()
                if shutdown_event.is_set():
                    return
                # A failed outcome-store write can leave a durable RUNNING row
                # after its in-memory dispatch has exited. Re-scan interrupted
                # claims on every controller turn so repaired storage can
                # resume the same identity without requiring a daemon restart.
                # The in-flight guard excludes genuinely active
                # dispatches from this recovery path.
                await self._recover_interrupted()
                await self._dispatch_due()
        finally:
            # Cancelling here (rather than letting them run loose) keeps a
            # forced shutdown and a real crash equivalent: an in-flight claim
            # is interrupted before it can mark completion, so it is picked up
            # by _recover_interrupted() on the next start instead of being
            # silently abandoned as an orphaned task.
            pending_tasks = list(self._tasks)
            for pending_task in pending_tasks:
                pending_task.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            self._loop = None

    def _next_delay(self) -> float:
        try:
            pending = self._store.due(float("inf"))
        except PendingWorkPersistenceError:
            return self._poll_interval
        now = self._clock()
        deadlines = []
        settled_due = False
        with self._in_flight_lock:
            in_flight = set(self._in_flight)
        retained_keys = {item.identity.key() for item in pending}
        for key in tuple(self._unchanged_waits):
            if key not in retained_keys and key not in self._in_flight:
                self._unchanged_waits.pop(key, None)
        for item in pending:
            if item.identity.key() in in_flight:
                continue
            deadline = item.not_before
            wait = self._unchanged_waits.get(item.identity.key())
            if wait is not None:
                expiry, generation = wait
                if generation == self._wake_generation:
                    deadline = max(deadline, expiry)
                settled_due = settled_due or deadline <= now
            deadlines.append(deadline)
        upcoming = min(deadlines, default=None)
        if settled_due:
            return 0.0
        if upcoming is None:
            return self._poll_interval
        if upcoming <= now:
            # A due-now obligation that cannot make progress (missing handler,
            # or a handler that just re-deferred it) must not spin the loop at
            # zero delay; wait at least one poll interval unless an explicit
            # wake (e.g. admission became available) cuts the wait short.
            future = min((deadline for deadline in deadlines if deadline > now), default=now + self._poll_interval)
            return min(self._poll_interval, future - now)
        return min(upcoming - now, max(self._poll_interval, 3600.0))

    async def _recover_interrupted(self) -> None:
        try:
            interrupted = await asyncio.to_thread(self._store.interrupted)
        except PendingWorkPersistenceError as exc:
            logger.error("Could not read interrupted GitHub pending work for recovery: {}", exc)
            return
        for obligation in interrupted:
            handler = self._handlers.get(obligation.identity.stage)
            if handler is None:
                logger.warning("No stage handler registered for interrupted obligation {}; leaving blocked", obligation.identity.key())
                continue
            key = obligation.identity.key()
            with self._in_flight_lock:
                if key in self._in_flight:
                    continue
                self._in_flight.add(key)
            self._spawn(obligation, handler.recover)

    async def _dispatch_due(self) -> None:
        try:
            due = await asyncio.to_thread(self._store.due, self._clock())
        except PendingWorkPersistenceError as exc:
            logger.error("Could not read due GitHub pending work: {}", exc)
            return
        for obligation in due:
            key = obligation.identity.key()
            wait = self._unchanged_waits.get(key)
            if wait is not None and wait[1] == self._wake_generation and self._clock() < wait[0]:
                continue
            with self._in_flight_lock:
                if key in self._in_flight:
                    continue
                self._in_flight.add(key)
            handler = self._handlers.get(obligation.identity.stage)
            if handler is None:
                logger.warning("No stage handler registered for stage {!r}; obligation {} stays blocked", obligation.identity.stage, key)
                with self._in_flight_lock:
                    self._in_flight.discard(key)
                continue
            self._unchanged_waits.pop(key, None)
            self._spawn(obligation, handler.dispatch)

    def _spawn(self, obligation: PendingObligation, entry: Callable[[PendingObligation], StageOutcome]) -> None:
        # Bind the wait that preceded this scan, not the following loop's wait.
        task = asyncio.ensure_future(self._run_claimed(obligation, entry, wake_generation=self._wake_generation, regular_expiry=self._regular_wait_deadline))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _claim_and_run(self, obligation: PendingObligation, entry: Callable[[PendingObligation], StageOutcome]) -> None:
        key = obligation.identity.key()
        with self._in_flight_lock:
            if key in self._in_flight:
                return
            self._in_flight.add(key)
        await self._run_claimed(obligation, entry)

    async def _run_claimed(self, obligation: PendingObligation, entry: Callable[[PendingObligation], StageOutcome], *, wake_generation: int | None = None, regular_expiry: float | None = None) -> None:
        identity = obligation.identity
        key = identity.key()
        generation = self._wake_generation if wake_generation is None else wake_generation
        regular_expiry = self._regular_wait_deadline if regular_expiry is None else regular_expiry
        unchanged_issue = False
        try:
            if repository_ownership_key(identity.repository) != self._repository_key:
                logger.error(
                    "Pending-work dispatch ownership refused: configured repository={!r}, obligation repository={!r}",
                    self._repository,
                    identity.repository,
                )
                return
            try:
                await asyncio.to_thread(self._store.mark_running, identity)
            except PendingWorkPersistenceError as exc:
                logger.error("Could not claim GitHub pending obligation {} for dispatch: {}", key, exc)
                return
            try:
                token = _ACTIVE_PENDING_CLAIM.set(obligation)
                try:
                    outcome = await asyncio.to_thread(entry, obligation)
                finally:
                    _ACTIVE_PENDING_CLAIM.reset(token)
            except Exception as exc:
                logger.opt(exception=True).error("Stage handler {!r} raised while processing {}: {}", identity.stage, key, exc)
                try:
                    await asyncio.to_thread(self._store.mark_waiting, identity)
                except PendingWorkPersistenceError:
                    pass
                return
            try:
                await asyncio.to_thread(self._apply_outcome, identity, outcome)
                unchanged_issue = identity.stage == "specification-intake" and outcome == StageOutcome()
                if unchanged_issue:
                    self._unchanged_waits[key] = (regular_expiry, generation)
                else:
                    self._unchanged_waits.pop(key, None)
            except PendingWorkPersistenceError as exc:
                logger.error("Could not persist outcome for GitHub pending obligation {}: {}", key, exc)
                return
        finally:
            with self._in_flight_lock:
                self._in_flight.discard(key)
        self._notify()

    def _apply_outcome(self, identity: WorkIdentity, outcome: StageOutcome) -> None:
        if outcome.superseded:
            self._store.supersede(identity)
            return
        for effect in outcome.completed_effects:
            self._store.complete_effect(identity, effect)
        if outcome.blocked_reason is not None:
            self._store.block(identity, outcome.blocked_reason, outcome.blocked_error)
        elif outcome.error is not None:
            current = self._store.get(identity)
            remaining = current.unfinished_effects if current is not None else ()
            self._store.defer(identity, outcome.error, remaining, governor_deadline=outcome.governor_deadline)
        elif outcome.wait_for_commit_proof:
            self._store.mark_waiting(identity, commit_fallback=max(self._clock() + 3600, outcome.governor_deadline or 0.0))
        elif self._store.get(identity) is not None:
            self._store.mark_waiting(identity)
