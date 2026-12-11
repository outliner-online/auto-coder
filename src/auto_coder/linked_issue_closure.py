"""Durable, at-most-once delivery for post-merge linked-Issue closure."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Iterable


class CloseState(int, Enum):
    OUTSTANDING = 0
    CLOSED = 1
    DELIVERY_UNKNOWN = 2


class NotificationState(str, Enum):
    NOT_ATTEMPTED = "not_attempted"
    DELIVERY_UNKNOWN = "delivery_unknown"
    DELIVERED = "delivered"


@dataclass(frozen=True)
class ClosureRecord:
    state: NotificationState
    comment_id: str = ""
    close_state: CloseState = CloseState.OUTSTANDING

    @property
    def issue_closed(self) -> bool:
        return self.close_state is CloseState.CLOSED


def default_linked_issue_closure_path() -> Path:
    return Path.home() / ".auto-coder" / "linked_issue_closure.db"


class LinkedIssueClosureStore:
    """SQLite journal whose reservation is committed before the comment POST."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or default_linked_issue_closure_path()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("""CREATE TABLE IF NOT EXISTS linked_issue_closures (
            repository TEXT NOT NULL, pr_number INTEGER NOT NULL,
            merge_commit_sha TEXT NOT NULL, issue_number INTEGER NOT NULL,
            notification_state TEXT NOT NULL, comment_id TEXT NOT NULL,
            issue_closed INTEGER NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY(repository, pr_number, merge_commit_sha, issue_number))""")
        return connection

    @staticmethod
    def _key(repository: str, pr_number: int, merge_commit_sha: str, issue_number: int) -> tuple[object, ...]:
        return repository.casefold(), pr_number, merge_commit_sha, issue_number

    def reserve_notification(self, repository: str, pr_number: int, merge_commit_sha: str, issue_number: int) -> bool:
        """Atomically fence all peers before any transport call."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            key = self._key(repository, pr_number, merge_commit_sha, issue_number)
            row = connection.execute(
                "SELECT notification_state FROM linked_issue_closures WHERE repository=? AND pr_number=? AND merge_commit_sha=? AND issue_number=?",
                key,
            ).fetchone()
            if row is not None:
                return False
            connection.execute(
                "INSERT INTO linked_issue_closures VALUES (?,?,?,?,?,?,?,?)",
                (*key, NotificationState.DELIVERY_UNKNOWN.value, "", 0, time.time()),
            )
            return True

    def record_delivery(self, repository: str, pr_number: int, merge_commit_sha: str, issue_number: int, comment_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE linked_issue_closures SET notification_state=?,comment_id=?,updated_at=? WHERE repository=? AND pr_number=? AND merge_commit_sha=? AND issue_number=?",
                (NotificationState.DELIVERED.value, comment_id, time.time(), *self._key(repository, pr_number, merge_commit_sha, issue_number)),
            )

    def reserve_close(self, repository: str, pr_number: int, merge_commit_sha: str, issue_number: int) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            key = self._key(repository, pr_number, merge_commit_sha, issue_number)
            changed = connection.execute(
                "UPDATE linked_issue_closures SET issue_closed=2,updated_at=? WHERE repository=? AND pr_number=? AND merge_commit_sha=? AND issue_number=? AND issue_closed=0",
                (time.time(), *key),
            ).rowcount
            return changed == 1

    def release_close(self, repository: str, pr_number: int, merge_commit_sha: str, issue_number: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE linked_issue_closures SET issue_closed=0,updated_at=? WHERE repository=? AND pr_number=? AND merge_commit_sha=? AND issue_number=? AND issue_closed=2",
                (time.time(), *self._key(repository, pr_number, merge_commit_sha, issue_number)),
            )

    def record_closed(self, repository: str, pr_number: int, merge_commit_sha: str, issue_number: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE linked_issue_closures SET issue_closed=1,updated_at=? WHERE repository=? AND pr_number=? AND merge_commit_sha=? AND issue_number=?",
                (time.time(), *self._key(repository, pr_number, merge_commit_sha, issue_number)),
            )

    def get(self, repository: str, pr_number: int, merge_commit_sha: str, issue_number: int) -> ClosureRecord:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT notification_state,comment_id,issue_closed FROM linked_issue_closures WHERE repository=? AND pr_number=? AND merge_commit_sha=? AND issue_number=?",
                self._key(repository, pr_number, merge_commit_sha, issue_number),
            ).fetchone()
        if row is None:
            return ClosureRecord(NotificationState.NOT_ATTEMPTED)
        return ClosureRecord(NotificationState(row[0]), row[1], CloseState(row[2]))


def native_comment_receipt(comments: Iterable[Any], body: str, sender_login: str) -> str:
    """Return an exact native receipt only for this payload and controller."""
    if not sender_login:
        return ""
    for comment in comments:
        if not isinstance(comment, dict) or comment.get("body") != body:
            continue
        user = comment.get("user") or {}
        if str(user.get("login") or "").casefold() != sender_login.casefold():
            continue
        comment_id = comment.get("id")
        if isinstance(comment_id, (str, int)) and str(comment_id):
            return str(comment_id)
    return ""


def dump_record(record: ClosureRecord) -> str:
    """Stable representation used by diagnostics and regression traces."""
    return json.dumps({"notification_state": record.state.value, "comment_id": record.comment_id, "issue_closed": record.issue_closed, "close_state": record.close_state.name.lower()}, sort_keys=True)
