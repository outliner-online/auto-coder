"""Correlate native ERROR reviews with signed deliveries in either arrival order."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .adversarial_validator import adversarial_validation_comment_marker
from .logger_config import get_logger

logger = get_logger(__name__)


def _database() -> Path:
    return Path.home() / ".auto-coder" / "review_diagnostic_echo.db"


def _key(repository: str, number: int, head: str, login: str, body: str) -> bytes:
    # The controller-rendered body includes the unique ordinary attempt marker.
    return hashlib.sha256(json.dumps([repository.casefold(), number, head, login.casefold(), body]).encode()).digest()


def prepare_diagnostic(repository: str, number: int, head: str, login: str, body: str) -> bytes | None:
    """Commit before transmission. Never make diagnostic publication depend on this index."""
    key = _key(repository, number, head, login, body)
    try:
        path = _database()
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS diagnostics (fingerprint BLOB PRIMARY KEY, review_id INTEGER)")
            db.execute("INSERT OR IGNORE INTO diagnostics(fingerprint) VALUES (?)", (key,))
        return key
    except (OSError, sqlite3.Error):
        logger.warning("Could not index the outgoing review diagnostic")
        return None


def reject_diagnostic(key: bytes) -> None:
    """A definite rejection cannot establish a new native review identity."""
    try:
        with closing(sqlite3.connect(_database())) as db, db:
            db.execute("DELETE FROM diagnostics WHERE fingerprint=? AND review_id IS NULL", (key,))
    except (OSError, sqlite3.Error):
        logger.warning("Could not retire the rejected review diagnostic")


def confirm_diagnostic(key: bytes, review_id: object) -> bool:
    """The POST receipt or the signed submission may bind the native ID first."""
    if not isinstance(review_id, int) or isinstance(review_id, bool) or review_id <= 0:
        return False
    try:
        path = _database()
        if not path.is_file():
            return False
        with closing(sqlite3.connect(path)) as db, db:
            return db.execute("UPDATE diagnostics SET review_id=? WHERE fingerprint=? AND (review_id IS NULL OR review_id=?)", (review_id, key, review_id)).rowcount == 1
    except (OSError, sqlite3.Error, OverflowError):
        logger.warning("Could not confirm the native review diagnostic")
        return False


def matches_diagnostic(repository: str, payload: dict[str, object]) -> bool:
    """Only called for authenticated pull_request_review/submitted deliveries."""
    pr, review = payload.get("pull_request"), payload.get("review")
    if not isinstance(pr, dict) or not isinstance(review, dict):
        return False
    number, head = pr.get("number"), pr.get("head")
    if not isinstance(number, int) or isinstance(number, bool) or not isinstance(head, dict):
        return False
    sha, author, body = review.get("commit_id"), review.get("user"), review.get("body")
    if not isinstance(sha, str) or not sha or sha != head.get("sha") or review.get("state") not in ("commented", "COMMENTED"):
        return False
    if not isinstance(author, dict) or author.get("type") != "Bot" or not isinstance(body, str) or not body.startswith(adversarial_validation_comment_marker(sha)):
        return False
    login = author.get("login")
    sender = payload.get("sender")
    if not isinstance(login, str) or not login.casefold().endswith("[bot]"):
        return False
    if sender is not None and (not isinstance(sender, dict) or sender.get("login") != login):
        return False
    return confirm_diagnostic(_key(repository, number, sha, login, body), review.get("id"))
