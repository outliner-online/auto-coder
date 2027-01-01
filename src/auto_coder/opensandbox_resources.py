"""Operator-owned development sandbox limits and shared host reservations."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sqlite3
import stat
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterator


class ResourceError(ValueError):
    """A safe, broker-private resource refusal."""


def _host_capacity() -> tuple[int, int, int]:
    """Local Docker host, in logical CPUs and whole GiB (rounded down)."""
    try:
        fields = dict(re.findall(r"^(MemTotal|MemAvailable):\s+([0-9]+) kB$", Path("/proc/meminfo").read_text(), re.MULTILINE))
        return len(os.sched_getaffinity(0)), int(fields["MemTotal"]) >> 20, int(fields["MemAvailable"]) >> 20
    except (OSError, KeyError, ValueError) as exc:
        raise ResourceError("Host resource measurements unavailable") from exc


def _positive(*values: int) -> None:
    if any(type(n) is not int or n <= 0 for n in values):
        raise ResourceError("Resource quantities must be positive whole CPUs and GiB")


@dataclass(frozen=True)
class HostBudget:
    identity: str
    cpu: int
    memory_gib: int
    reserve_gib: int

    def __post_init__(self) -> None:
        _positive(self.cpu, self.memory_gib, self.reserve_gib)
        if not isinstance(self.identity, str) or not re.fullmatch("[0-9a-f]{32}", self.identity):
            raise ResourceError("Invalid host budget identity")

    def available(self) -> int:
        cpu, total, available = _host_capacity()
        if self.cpu > cpu or self.memory_gib + self.reserve_gib > total:
            raise ResourceError("Sandbox budget exceeds host CPU or physical memory after reserve")
        return available - self.reserve_gib


def _private_path(path: Path) -> None:
    parent = path.parent.lstat()
    if not path.is_absolute() or path.resolve() != path or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise ResourceError("Use a canonical path in a private broker-owned budget directory")


def initialize_pool(path: Path, cpu: int, memory_gib: int, reserve_gib: int) -> None:
    """Explicit one-time provisioning. Broker admission never initializes a missing pool."""
    budget = HostBudget(secrets.token_hex(16), cpu, memory_gib, reserve_gib)
    budget.available()
    _private_path(path)
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE budget (identity TEXT, cpu INTEGER, memory_gib INTEGER, reserve_gib INTEGER) STRICT")
        db.execute("INSERT INTO budget VALUES (?,?,?,?)", (budget.identity, cpu, memory_gib, reserve_gib))
        db.execute("CREATE TABLE bookings (label TEXT PRIMARY KEY, cpu INTEGER NOT NULL CHECK(cpu>0), memory_gib INTEGER NOT NULL CHECK(memory_gib>0), active INTEGER NOT NULL CHECK(active IN (0,1))) STRICT")


@contextmanager
def _pool(path: Path, journal: Path | None = None) -> Iterator[tuple[sqlite3.Connection, HostBudget]]:
    try:
        _private_path(path)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise ResourceError("Unsafe sandbox resource pool")
        with closing(sqlite3.connect((journal or path).as_uri() + "?mode=rw", uri=True, timeout=1)) as db, db:
            if journal is not None:
                db.execute("ATTACH DATABASE ? AS pool", (path.as_uri() + "?mode=rw",))
                # SQLite's multi-file atomic commit requires on-disk rollback
                # journals. Never silently downgrade to independent WAL commits.
                for schema in ("main", "pool"):
                    db.execute(f"PRAGMA {schema}.synchronous=FULL")
                    if db.execute(f"PRAGMA {schema}.journal_mode").fetchone() != ("delete",):
                        raise ResourceError("Resource transactions require SQLite DELETE journaling")
            db.execute("BEGIN IMMEDIATE")
            source = "pool.budget" if journal is not None else "main.budget"
            rows = db.execute(f"SELECT identity,cpu,memory_gib,reserve_gib FROM {source} LIMIT 2").fetchall()
            if len(rows) != 1:
                raise ResourceError("Missing or ambiguous sandbox budget")
            yield db, HostBudget(*rows[0])
    except (sqlite3.Error, OSError) as exc:
        raise ResourceError("Sandbox resource pool unavailable") from exc


@dataclass(frozen=True)
class ResourceProfile:
    cpu: int
    memory_gib: int
    pool: Path
    budget: HostBudget

    @classmethod
    def load(cls, cpu: int, memory_gib: int, pool: Path) -> ResourceProfile:
        with _pool(pool) as (_, budget):
            budget.available()
            return cls(cpu, memory_gib, pool, budget)

    def __post_init__(self) -> None:
        _positive(self.cpu, self.memory_gib)
        if self.cpu > self.budget.cpu or self.memory_gib > self.budget.memory_gib:
            raise ResourceError("Sandbox profile exceeds the operator CPU or memory budget")

    @property
    def identity(self) -> str:
        return json.dumps(["resources-v1", str(self.pool), self.cpu, self.memory_gib, asdict(self.budget)])

    @property
    def limits(self) -> dict[str, str]:
        return {"cpu": str(self.cpu), "memory": f"{self.memory_gib}Gi"}

    @contextmanager
    def transaction(self, journal: Path, scope: str) -> Iterator[sqlite3.Connection]:
        """Commit the scoped lease and its host reservation together."""
        with _pool(self.pool, journal) as (db, budget):
            if budget != self.budget or db.execute("SELECT identity,resources FROM main.broker_scope WHERE slot=1").fetchone() != (scope, self.identity):
                raise ResourceError("Sandbox host budget or lease scope changed")
            yield db

    def reserve(self, db: sqlite3.Connection, label: str, *, resume: bool = False) -> None:
        """Serialize physical checks and bookings across independent broker journals."""
        available = self.budget.available()
        if resume:
            if db.execute("UPDATE pool.bookings SET active=1 WHERE label=? AND cpu=? AND memory_gib=? AND active=0", (label, self.cpu, self.memory_gib)).rowcount != 1:
                raise ResourceError("Missing or incompatible retained sandbox reservation")
        else:
            db.execute("INSERT INTO pool.bookings VALUES (?,?,?,1)", (label, self.cpu, self.memory_gib))
        cpu, memory, active_memory = db.execute("SELECT SUM(cpu*active), SUM(memory_gib), SUM(memory_gib*active) FROM pool.bookings").fetchone()
        if cpu > self.budget.cpu or memory > self.budget.memory_gib:
            raise ResourceError(f"Sandbox budget exhausted (requested total CPU={cpu}, memory_gib={memory})")
        # Count active limits even before the first page fault so
        # concurrent starts cannot reserve the same headroom twice.
        if active_memory > available:
            raise ResourceError(f"Insufficient host memory (active_gib={active_memory}, available_after_reserve_gib={available})")

    def require_active(self, db: sqlite3.Connection, label: str) -> None:
        if db.execute("SELECT cpu,memory_gib,active FROM pool.bookings WHERE label=?", (label,)).fetchone() != (self.cpu, self.memory_gib, 1):
            raise ResourceError("Active sandbox reservation unavailable before send")

    def paused(self, db: sqlite3.Connection, label: str) -> None:
        # A frozen cgroup still holds memory. Only CPU becomes available.
        if db.execute("UPDATE pool.bookings SET active=0 WHERE label=? AND cpu=? AND memory_gib=? AND active=1", (label, self.cpu, self.memory_gib)).rowcount != 1:
            raise ResourceError("Missing active sandbox reservation at pause")

    def release(self, db: sqlite3.Connection, label: str, *, active: bool) -> None:
        if db.execute("DELETE FROM pool.bookings WHERE label=? AND cpu=? AND memory_gib=? AND active=?", (label, self.cpu, self.memory_gib, active)).rowcount != 1:
            raise ResourceError("Sandbox reservation changed before release")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Provision one new private sandbox resource pool on a quiescent development host.")
    parser.add_argument("path", type=Path)
    parser.add_argument("--cpu", required=True, type=int)
    parser.add_argument("--memory-gib", required=True, type=int)
    parser.add_argument("--reserve-gib", required=True, type=int)
    args = parser.parse_args()
    try:
        initialize_pool(args.path, args.cpu, args.memory_gib, args.reserve_gib)
    except (ResourceError, OSError, sqlite3.Error) as error:
        parser.error(str(error))
