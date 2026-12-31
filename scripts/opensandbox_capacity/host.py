"""One socket-activated read of the paired OpenSandbox allocator's network ledger."""

import ctypes
import hashlib
import ipaddress
import json
import os
import re
import runpy
import select
import sqlite3
import stat
import struct
import sys
from contextlib import closing
from itertools import pairwise
from pathlib import Path

CHALLENGE = b"AC-capacity-v1 "
PRIVATE = tuple(ipaddress.IPv4Network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
ALLOCATOR = Path(__file__).resolve().with_name("opensandbox_allocator.py")

# Linux Landlock ABI 1 on x86-64 and arm64.
CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446
PATH_BENEATH, PR_SET_NO_NEW_PRIVS = 1, 38
WRITE_FILE, READ_FILE, READ_DIR, MAKE_REG = 1 << 1, 1 << 2, 1 << 3, 1 << 8


def require(condition: object) -> None:
    if not condition:
        raise ValueError("Unavailable capacity")


def directory(path: Path, *, private: bool = True) -> None:
    require(path.is_absolute() and path.resolve(strict=True) == path)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & (0o077 if private else 0o022))
    if os.geteuid() == 0:
        for parent in path.parents:
            info = parent.lstat()
            require(info.st_uid == 0 and not info.st_mode & 0o022)


def stamp(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1 and not info.st_mode & 0o077)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def restrict_access(pool: Path, pin: Path, creating: bool) -> None:
    """Keep live name lookups for SQLite, but grant reads only on selected inodes."""
    require(sys.platform == "linux" and os.uname().machine in ("x86_64", "aarch64"))
    directory(pool)
    files = [pool / "plan.json", pool / "allocations.sqlite"]
    if not creating:
        files.append(pin)
    for path in files:
        stamp(path)
    try:
        info = ALLOCATOR.lstat()
    except FileNotFoundError:
        pass
    else:
        directory(ALLOCATOR.parent, private=False)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1 and not info.st_mode & 0o022)
        files.append(ALLOCATOR)

    libc = ctypes.CDLL(None)
    handled = struct.pack("=Q", READ_FILE | READ_DIR | WRITE_FILE | MAKE_REG)
    ruleset = libc.syscall(CREATE_RULESET, handled, len(handled), 0)
    require(ruleset >= 0)

    def allow(path: Path, rights: int) -> None:
        fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
        try:
            if rights == READ_FILE:
                # Never grant a subtree if a selected file has been replaced.
                require(stat.S_ISREG(os.fstat(fd).st_mode))
            rule = struct.pack("=Qi", rights, fd)
            require(libc.syscall(ADD_RULE, ruleset, PATH_BENEATH, rule, 0) == 0)
        finally:
            os.close(fd)

    try:
        for path in files:
            allow(path, READ_FILE)
        # Isolated Python still needs stdlib imports and their shared libraries.
        for library in {(Path(sys.base_prefix) / "lib").resolve(), Path("/usr/lib").resolve()}:
            require(not pool.is_relative_to(library))
            allow(library, READ_FILE | READ_DIR)
        if creating:
            allow(pin.parent, WRITE_FILE | MAKE_REG)
        require(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) == 0)
        require(libc.syscall(RESTRICT_SELF, ruleset, 0) == 0)
    finally:
        os.close(ruleset)


def read(path: Path, limit: int) -> bytes:
    before = stamp(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        raw = stream.read(limit + 1)
    require(len(raw) == before[2] <= limit and stamp(path) == before)
    return raw


def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    require(len(fields) == len(pairs))
    return fields


def snapshot(pool: Path) -> tuple[tuple[int, ...], tuple[int, ...]]:
    directory(pool)
    ledger = pool / "allocations.sqlite"
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            ledger.with_name(ledger.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise ValueError("Unstable ledger")
    return stamp(pool / "plan.json"), stamp(ledger)


def valid_block(block: ipaddress.IPv4Network) -> bool:
    return isinstance(block, ipaddress.IPv4Network) and block.prefixlen <= 29 and any(block.subnet_of(private) for private in PRIVATE)


def single_block_remaining(db: sqlite3.Connection, block: ipaddress.IPv4Network, used: int) -> int:
    # The original #3523 ledger records the same allocating transitions.
    slots = block.num_addresses // 8
    require(used <= slots)
    rows = db.execute("SELECT rowid,label,subnet FROM allocations ORDER BY rowid")
    history = db.execute("SELECT label FROM transitions WHERE stage='allocating' ORDER BY rowid")
    for index, ((rowid, label, subnet), transition) in enumerate(zip(rows, history, strict=True)):
        require(rowid == index + 1 and transition == (label,) and subnet == f"{block[index * 8]}/29")
    return slots - used


def remaining_slots(db: sqlite3.Connection, initial: ipaddress.IPv4Network, used: int) -> int:
    """Only the paired allocator knows how to verify its append and transition history."""
    schema = db.execute("SELECT type,name FROM sqlite_schema WHERE name='network_blocks' COLLATE NOCASE").fetchall()
    if schema:
        require(schema == [("table", "network_blocks")])
    elif not ALLOCATOR.exists():
        return single_block_remaining(db, initial, used)

    # Run the installed source as a module, without invoking its service entry point.
    project = runpy.run_path(str(ALLOCATOR))["network_capacity"]
    blocks, remaining, candidate = project(db, initial)
    require(isinstance(blocks, tuple) and blocks[0] == initial)
    require(type(remaining) is int and remaining >= 0)
    require(all(map(valid_block, blocks)))
    require(all(not left.overlaps(right) for left, right in pairwise(sorted(blocks))))
    if schema:
        extensions = db.execute("SELECT cidr FROM network_blocks ORDER BY position")
        require(len(blocks) > 1 and tuple(str(block) for block in blocks[1:]) == tuple(cidr for (cidr,) in extensions))
    else:
        require(len(blocks) == 1)

    # Check the projection against the same snapshot without enumerating free /29s.
    require(used + remaining == sum(block.num_addresses // 8 for block in blocks))
    expected = None
    for block in blocks:
        size = block.num_addresses // 8
        if used < size:
            expected = f"{block[used * 8]}/29"
            break
        used -= size
    require(candidate == expected)
    return remaining


def capacity(pool: Path) -> tuple[bytes, int]:
    """Bind the trusted launch inputs without reading the allocator's lifecycle key."""
    before = snapshot(pool)
    raw = read(pool / "plan.json", 8192)
    plan = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    require(isinstance(plan["pool"], str))
    block = ipaddress.IPv4Network(plan["pool"])
    require(valid_block(block))
    ledger = pool / "allocations.sqlite"
    # Even a mode=ro connection can try to create WAL sidecars. Check both
    # SQLite file format versions before letting SQLite open the file.
    with ledger.open("rb") as stream:
        header = stream.read(20)
    require(header[:16] == b"SQLite format 3\0" and header[18:20] == b"\x01\x01")
    uri = ledger.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN")
        require(db.execute("PRAGMA journal_mode").fetchone() == ("delete",))
        require(db.execute("SELECT count(*) FROM sqlite_schema WHERE type='table' AND name IN ('plan','allocations','transitions')").fetchone() == (3,))
        ((identity,),) = db.execute("SELECT identity FROM plan LIMIT 2")
        history = []
        schema = db.execute("SELECT type,name FROM sqlite_schema WHERE name='plan_history' COLLATE NOCASE").fetchall()
        if schema:
            require(schema == [("table", "plan_history")])
            history = [prior for (prior,) in db.execute("SELECT identity FROM plan_history ORDER BY rowid")]
        require(all(re.fullmatch("[0-9a-f]{64}", value) for value in [*history, identity]))
        (used,) = db.execute("SELECT count(*) FROM allocations").fetchone()
        remaining = remaining_slots(db, block, used)
        require(snapshot(pool) == before)
    # The inode is stable across reservations. The active plan pin changes on
    # replacement. Neither value nor the plan itself crosses the socket.
    binding = [str(pool), before[1][:2], hashlib.sha256(raw).hexdigest(), history, identity]
    return hashlib.sha256(json.dumps(binding).encode()).hexdigest().encode(), remaining


def serve(pool: Path, pin: Path) -> None:
    require(stat.S_ISSOCK(os.fstat(0).st_mode))
    os.set_blocking(0, False)
    require(select.select([0], [], [], 2)[0])
    request = os.read(0, len(CHALLENGE) + 33)
    require(request.startswith(CHALLENGE) and len(request) == len(CHALLENGE) + 32)
    expected = read(pin, 64)
    binding, remaining = capacity(pool)
    require(binding == expected == read(pin, 64))
    reply = request[len(CHALLENGE) :] + remaining.to_bytes(4, "big")
    require(os.write(0, reply) == len(reply))


def main() -> None:
    require(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
    _, action, folder, target = sys.argv
    pool, pin = Path(folder), Path(target)
    directory(pin.parent)
    restrict_access(pool, pin, action == "pin")
    if action == "pin":
        binding, _ = capacity(pool)
        with os.fdopen(os.open(pin, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(binding)
    else:
        require(action == "serve")
        serve(pool, pin)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # EOF means unknown. Never forward exceptions, paths or database fields.
        sys.exit(1)
