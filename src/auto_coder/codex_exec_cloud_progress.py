"""Controller-owned start receipts; never session or result authority."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import astuple, dataclass
from pathlib import Path
from uuid import UUID

from .local_job_handoff import LocalJobStore, default_local_job_db_path


@dataclass(frozen=True)
class CloudInvocationIdentity:
    execution_id: str
    invocation_id: str
    workspace: str = ""
    job_id: str = ""
    repository: str = ""
    target_number: int = 0
    execution_incarnation: str = ""
    executor_token: str = ""
    requested_thread: str = ""


@dataclass(frozen=True)
class CloudStartReceipt:
    identity: CloudInvocationIdentity
    thread_id: str | None = None
    status: str = "unobserved"

    def conclusion(self) -> str:
        if self.status == "observed":
            return f"Cloud thread created or attached: {self.thread_id}; turn acceptance and edits unproven"
        if self.status == "invalid":
            return "Cloud thread identity evidence rejected; remote creation unknown"
        if self.status == "unavailable":
            return "Cloud thread receipt unavailable; remote creation unknown"
        return "No Cloud thread UUID observed; remote creation unknown"


class CloudProgressStore:
    """Additive receipt table in protected controller local-job storage.

    Each provider call has its own execution ID, including retained-workspace
    turns. Managed writes are fenced by the running job and executor owner.
    No receipt writes to continuation, result, handoff or publication tables.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_local_job_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS codex_cloud_starts (
                execution_id TEXT PRIMARY KEY, invocation_id TEXT NOT NULL,
                workspace TEXT NOT NULL, job_id TEXT NOT NULL, repository TEXT NOT NULL,
                target_number INTEGER NOT NULL, execution_incarnation TEXT NOT NULL,
                executor_token TEXT NOT NULL, requested_thread TEXT NOT NULL,
                thread_id TEXT, status TEXT NOT NULL
            )""")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA synchronous=FULL")
        return db

    @staticmethod
    def _fence(db: sqlite3.Connection, identity: CloudInvocationIdentity) -> None:
        if (
            identity.job_id
            and db.execute(
                "SELECT 1 FROM local_jobs WHERE job_id=? AND repository=? AND target_number=? " "AND execution_incarnation=? AND runner_owner=? AND state='running'",
                (identity.job_id, identity.repository, identity.target_number, identity.execution_incarnation, identity.executor_token),
            ).fetchone()
            is None
        ):
            raise RuntimeError("Cloud progress does not match the running job owner")

    def begin(self, identity: CloudInvocationIdentity) -> None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._fence(db, identity)
            # Reusing even an identical execution ID cannot rewrite earlier evidence.
            db.execute("INSERT INTO codex_cloud_starts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'unobserved')", astuple(identity))

    def record(self, identity: CloudInvocationIdentity, thread_id: str | None, status: str) -> None:
        if status not in {"observed", "invalid"} or (status == "observed" and thread_uuid(thread_id) is None) or (status == "invalid" and thread_id is not None):
            raise ValueError("Invalid Cloud start receipt")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._fence(db, identity)
            row = db.execute("SELECT * FROM codex_cloud_starts WHERE execution_id=?", (identity.execution_id,)).fetchone()
            if row is None or tuple(row[:9]) != astuple(identity):
                raise RuntimeError("Cloud progress belongs to a different invocation")
            if row[10] == "invalid" or (row[9] is not None and row[9] != thread_id):
                status, thread_id = "invalid", None
            db.execute("UPDATE codex_cloud_starts SET thread_id=?, status=? WHERE execution_id=?", (thread_id, status, identity.execution_id))

    def read(self, execution_id: str, *, owner: CloudInvocationIdentity | None = None) -> CloudStartReceipt | None:
        with self._connect() as db:
            if owner is not None:
                db.execute("BEGIN")
                self._fence(db, owner)
            row = db.execute("SELECT * FROM codex_cloud_starts WHERE execution_id=?", (execution_id,)).fetchone()
        return CloudStartReceipt(CloudInvocationIdentity(*row[:9]), row[9], row[10]) if row else None

    @classmethod
    def for_job_store(cls, store: LocalJobStore) -> CloudProgressStore:
        return cls(store.path)


def thread_uuid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = UUID(value)
    except ValueError:
        return None
    return value if str(parsed) == value and parsed.int != 0 else None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def cloud_disconnect(stderr: str) -> bool:
    last = stderr.strip().split("\n")[-1]
    return last.removeprefix("Error: ") == "app-server stream disconnected: Cloud stream ended. Reopen the conversation to reconnect."


class CloudStartObserver:
    """Frame only complete stdout JSONL lines; retain no transcript in state.

    The reader thread must keep draining on persistence errors. Such errors are
    surfaced by the client before accepting a completed response.
    """

    def __init__(self, store: CloudProgressStore, identity: CloudInvocationIdentity, *, allow_recovery: bool = False) -> None:
        self.store = store
        self.identity = identity
        self.buffer = b""
        self.allow_recovery = allow_recovery
        self.settled_disconnect = False
        self.seen = False
        self.invalid = False
        self.error = False
        store.begin(identity)

    def __call__(self, chunk: bytes) -> None:
        if self.error:
            return
        try:
            self.buffer += chunk
            while b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                self._line(line)
        except Exception:
            self.error = True

    def _reject(self) -> None:
        self.invalid = True
        self.store.record(self.identity, None, "invalid")

    def _line(self, line: bytes) -> None:
        if not line.strip() or self.invalid:
            return
        try:
            event = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        except (ValueError, UnicodeDecodeError):
            self._reject()
            return
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            self._reject()
            return
        if event["type"] != "thread.started":
            # A start event cannot be borrowed from later in an unrelated stream.
            if not self.seen:
                self._reject()
            return
        identity = thread_uuid(event.get("thread_id"))
        if self.seen or identity is None or (self.identity.requested_thread and identity != self.identity.requested_thread):
            self._reject()
            return
        self.seen = True
        self.store.record(self.identity, identity, "observed")
