"""Private, revision-fenced management storage for verified event endpoints."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .action_scopes import AcceptedAuthority
from .oauth_grants import Unavailable


@dataclass(frozen=True)
class Subscription:
    """Non-secret descriptor for one forward-only activation."""

    subscription_id: str
    revision: int
    activation_id: str
    target_id: str
    repository: str
    pr_number: int | None
    watermark: str
    expires_at: float


@dataclass(frozen=True)
class DeliverySubscription(Subscription):
    callback_url: str = field(repr=False)
    secret: str = field(repr=False)
    previous_secret: str | None = field(repr=False)
    previous_until: float | None


@dataclass(frozen=True, repr=False)
class StoredSubscription:
    delivery: DeliverySubscription
    owner: AcceptedAuthority
    binding: str

    def descriptor(self) -> Subscription:
        item = self.delivery
        return Subscription(item.subscription_id, item.revision, item.activation_id, item.target_id, item.repository, item.pr_number, item.watermark, item.expires_at)


def _decode(row: sqlite3.Row) -> StoredSubscription:
    value = json.loads(row["record"])
    owner = value["owner"]
    owner["accepted_scopes"] = tuple(owner["accepted_scopes"])
    item = DeliverySubscription(**value["delivery"])
    if (item.subscription_id, item.revision, item.target_id, item.expires_at) != (row["id"], row["revision"], row["target"], row["expires"]) or not math.isfinite(item.expires_at):
        raise Unavailable()
    return StoredSubscription(item, AcceptedAuthority(**owner), value["binding"])


class SubscriptionStore:
    """One connection per operation. Never keep a DB lock across external work."""

    def __init__(self, root: Path, issuer: str, project: str, clock: Callable[[], float]) -> None:
        self.clock = clock
        directory = root.absolute() / "event-subscriptions"
        self.path = directory / "subscriptions.sqlite"
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            self._check_private(directory, directory=True)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                self._identity = os.fstat(fd)
            finally:
                os.close(fd)
            with self.connection(write=True) as db:
                db.execute("CREATE TABLE IF NOT EXISTS authority (id INTEGER PRIMARY KEY CHECK(id=1),issuer TEXT NOT NULL,project TEXT NOT NULL,id_key BLOB NOT NULL)")
                db.execute("INSERT OR IGNORE INTO authority VALUES (1,?,?,?)", (issuer, project, secrets.token_bytes(32)))
                row = db.execute("SELECT * FROM authority WHERE id=1").fetchone()
                if row["issuer"] != issuer or row["project"] != project or not isinstance(row["id_key"], bytes) or len(row["id_key"]) != 32:
                    raise Unavailable()
                self._id_key: bytes = row["id_key"]
                db.execute("CREATE TABLE IF NOT EXISTS subscriptions (id TEXT PRIMARY KEY,revision INTEGER NOT NULL,target TEXT,expires REAL,record TEXT)")
                db.execute("CREATE INDEX IF NOT EXISTS subscription_targets ON subscriptions(target,id)")
        except OSError:
            raise Unavailable() from None

    @staticmethod
    def _check_private(path: Path, *, directory: bool) -> os.stat_result:
        entry = path.lstat()
        correct_type = stat.S_ISDIR(entry.st_mode) if directory else stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1
        if not correct_type or entry.st_uid != os.geteuid() or entry.st_mode & 0o077:
            raise Unavailable()
        return entry

    @contextmanager
    def connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            self._check_private(self.path.parent, directory=True)
            if not os.path.samestat(self._identity, self._check_private(self.path, directory=False)):
                raise Unavailable()
            # mode=rw prevents a lost database from being silently recreated.
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=1, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA secure_delete=ON")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
                db.commit()
        except (sqlite3.Error, OSError, TypeError, KeyError, ValueError, OverflowError):
            raise Unavailable() from None

    def identity(self, owner: AcceptedAuthority, name: str, target: str, pr_number: int | None, callback_url: str) -> tuple[str, str]:
        principal = [owner.issuer, owner.project_id, owner.uid, owner.client_id, owner.resource, owner.grant_id]
        scope = hmac.digest(self._id_key, json.dumps(principal).encode(), hashlib.sha256).hex()
        key = json.dumps([scope, name, target, pr_number, callback_url], separators=(",", ":")).encode()
        return "sub_" + hmac.digest(self._id_key, key, hashlib.sha256).hex(), scope

    def read(self, identity: str, *, reserve: bool = False) -> tuple[int, StoredSubscription | None]:
        with self.connection(write=reserve) as db:
            if reserve:
                # The revision exists before the challenge, even for a first
                # subscribe. Removing it during verification invalidates the reply.
                db.execute("INSERT OR IGNORE INTO subscriptions(id,revision) VALUES(?,0)", (identity,))
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (identity,)).fetchone()
            if row is None:
                return 0, None
            if row["record"] is None or not self.clock() < row["expires"]:
                return row["revision"], None
            return row["revision"], _decode(row)

    def activate(self, record: StoredSubscription, *, preserve_until: float | None, lifetime: float, grant_deadline: float) -> Subscription:
        item = record.delivery
        encoded = json.dumps(asdict(record), allow_nan=False)
        with self.connection(write=True) as db:
            now = self.clock()
            if not now < item.expires_at or (preserve_until is not None and not now < preserve_until):
                raise Unavailable()
            changed = db.execute(
                "UPDATE subscriptions SET revision=?,target=?,expires=?,record=? WHERE id=? AND revision=?",
                (item.revision, item.target_id, item.expires_at, encoded, item.subscription_id, item.revision - 1),
            )
            if changed.rowcount == 1:
                return record.descriptor()
            # Concurrent identical creations may share the winner's response.
            # Never overwrite a later refresh or a tombstone, even after restart.
            row = db.execute("SELECT * FROM subscriptions WHERE id=? AND revision=? AND expires>?", (item.subscription_id, item.revision, now)).fetchone()
            if row is not None:
                current = _decode(row)
                # A later request can commit first. Compare remaining lifetime
                # when the lock is held, respecting this caller's grant and TTL.
                if current.binding == record.binding and current.delivery.secret == item.secret and current.delivery.expires_at <= min(now + lifetime, grant_deadline):
                    return current.descriptor()
            raise Unavailable()

    def active(self, target_id: str, after: str, limit: int) -> tuple[Subscription, ...]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid subscription page limit")
        with self.connection() as db:
            rows = db.execute("SELECT * FROM subscriptions WHERE target=? AND id>? AND expires>? ORDER BY id LIMIT ?", (target_id, after, self.clock(), limit))
            return tuple(_decode(row).descriptor() for row in rows)

    def remove(self, identity: str, revision: int | None = None) -> bool:
        with self.connection(write=True) as db:
            # Retain only the opaque identity and revision, never an old URL or key.
            changed = db.execute(
                "UPDATE subscriptions SET revision=revision+1,target=NULL,expires=NULL,record=NULL WHERE id=? AND (? IS NULL OR revision=?)",
                (identity, revision, revision),
            )
            return changed.rowcount == 1
