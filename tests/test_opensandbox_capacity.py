"""Offline Linux tests of the actual socket-activated reader and controller CLI."""

import json
import os
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from auto_coder.opensandbox_capacity import additional_assignments

pytestmark = pytest.mark.usefixtures("_use_real_commands")

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / "scripts" / "opensandbox_capacity"
CLI = [sys.executable, "-I", "-S", "-B", str(ROOT / "src/auto_coder/opensandbox_capacity.py"), "--connected"]
UNKNOWN = b'{"status":"unknown","additional_assignments":null}\n'


def command(pool, action, installation):
    return [sys.executable, "-I", "-S", "-B", str(installation / "host.py"), action, str(pool), str(pool.parent / "pin")]


def create_pool(folder, cidr="10.211.0.0/28"):
    pool = folder / "allocator"
    pool.mkdir(mode=0o700)
    plan = pool / "plan.json"
    plan.write_text(json.dumps({"pool": cidr, "broker": "private-broker", "resources": {"pool": "unrelated"}}))
    plan.chmod(0o600)
    ledger = pool / "allocations.sqlite"
    ledger.touch(mode=0o600)
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("CREATE TABLE plan(identity TEXT)")
        db.execute("INSERT INTO plan VALUES (?)", ("a" * 64,))
        db.execute("CREATE TABLE allocations(label TEXT PRIMARY KEY, job TEXT UNIQUE, subnet TEXT UNIQUE, stage TEXT)")
        db.execute("CREATE TABLE transitions(label TEXT, stage TEXT, PRIMARY KEY(label,stage))")
    return pool


def execute(pool, statement, args=()):
    with closing(sqlite3.connect(pool / "allocations.sqlite")) as db, db:
        db.execute(statement, args)


def allocate(pool, label, subnet, stage):
    execute(pool, "INSERT INTO allocations VALUES (?,?,?,?)", (label, "job-" + label, subnet, stage))
    execute(pool, "INSERT INTO transitions VALUES (?, 'allocating')", (label,))


def pin(pool, expected=0, *, installation=HOST):
    result = subprocess.run(command(pool, "pin", installation), capture_output=True, timeout=5)
    assert (result.returncode, result.stdout, result.stderr) == (expected, b"", b"")


def check_capacity(pool, remaining, *, installation=HOST):
    # systemd Accept=yes hands the service a connected socket on stdin.
    host, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with host, client, subprocess.Popen(command(pool, "serve", installation), stdin=host, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as reader:
        host.close()
        result = subprocess.run(CLI, stdin=client, capture_output=True, timeout=6)
        client.close()
        assert reader.communicate(timeout=5) == (b"", b"")
        assert reader.returncode == (1 if remaining is None else 0)
    expected = UNKNOWN if remaining is None else b'{"status":"known","additional_assignments":%d}\n' % remaining
    assert (result.returncode, result.stdout, result.stderr) == (int(remaining is None), expected, b"")


def test_monotonic_count_through_cli(tmp_path):
    pool = create_pool(tmp_path)
    pin(pool)
    check_capacity(pool, 2)
    allocate(pool, "private-label", "10.211.0.0/29", "reserved")
    check_capacity(pool, 1)
    allocate(pool, "other-label", "10.211.0.8/29", "live")
    before = {p.name: p.read_bytes() for p in pool.iterdir()}
    check_capacity(pool, 0)
    assert {p.name: p.read_bytes() for p in pool.iterdir()} == before
    execute(pool, "UPDATE allocations SET stage='deleted'")
    check_capacity(pool, 0)


@pytest.mark.parametrize("stage", ["allocating", "checking", "admitted", "creating", "created", "bound", "deleting", "deleted"])
def test_each_assignment_consumes_a_slot(tmp_path, stage):
    pool = create_pool(tmp_path, "172.16.0.0/27")
    allocate(pool, "secret", "172.16.0.0/29", stage)
    pin(pool)
    check_capacity(pool, 3)


@pytest.mark.parametrize("raw", [b'{"pool":"8.0.0.0/8"}', b'{"pool":"10.1.0.1/28"}', b'{"pool":"10.0.0.0/30"}', b'{"pool":"10.0.0.0/29","pool":"10.0.0.0/28"}', b'{"pool":null}', b"{}", b"invalid"])
def test_bad_plan_cannot_be_selected(tmp_path, raw):
    pool = create_pool(tmp_path)
    (pool / "plan.json").write_bytes(raw)
    pin(pool, 1)
    assert not (tmp_path / "pin").exists()


@pytest.mark.parametrize("change", ["plan", "identity", "journal", "wal", "shm", "missing", "replaced", "corrupt", "perms", "symlink", "pin", "schema", "gap", "overfull"])
def test_unknown_instead_of_capacity(tmp_path, change):
    pool = create_pool(tmp_path)
    pin(pool)
    ledger = pool / "allocations.sqlite"
    if change == "plan":
        (pool / "plan.json").write_text('{"pool":"10.211.0.0/27"}')
        pin(pool, 1)  # Never silently rebind.
    elif change == "identity":
        execute(pool, "UPDATE plan SET identity=?", ("b" * 64,))
    elif change in ("journal", "wal", "shm"):
        (pool / ("allocations.sqlite-" + change)).touch()
    elif change == "missing":
        ledger.unlink()
    elif change == "replaced":
        ledger.rename(pool / "old")
        ledger.touch(mode=0o600)
        ledger.write_bytes((pool / "old").read_bytes())
    elif change == "corrupt":
        ledger.write_bytes(b"private data")
    elif change == "perms":
        ledger.chmod(0o644)
    elif change == "symlink":
        ledger.rename(pool / "old")
        ledger.symlink_to(pool / "old")
    elif change == "pin":
        (tmp_path / "pin").unlink()
    elif change == "schema":
        execute(pool, "DROP TABLE allocations")
    elif change == "gap":
        allocate(pool, "a", "10.211.0.8/29", "deleted")
    elif change == "overfull":
        for index in range(3):
            allocate(pool, str(index), f"10.211.0.{index * 8}/29", "deleted")
    before = {p.name: p.read_bytes() for p in pool.iterdir()}
    check_capacity(pool, None)
    assert {p.name: p.read_bytes() for p in pool.iterdir()} == before


@pytest.mark.parametrize("damage", ["DELETE FROM allocations", "DELETE FROM transitions", "UPDATE transitions SET label='other'", "UPDATE allocations SET rowid=2", "DROP TABLE transitions"])
def test_unextended_history_must_match_before_and_after_pin(tmp_path, damage):
    pool = create_pool(tmp_path)
    allocate(pool, "first", "10.211.0.0/29", "deleted")
    pin(pool)
    check_capacity(pool, 1)
    execute(pool, damage)
    check_capacity(pool, None)
    (tmp_path / "pin").unlink()
    pin(pool, 1)
    assert not (tmp_path / "pin").exists()


def test_checkpointed_wal_rejected_before_sqlite_open(tmp_path):
    pool = create_pool(tmp_path)
    pin(pool)
    ledger = pool / "allocations.sqlite"
    with closing(sqlite3.connect(ledger)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    assert ledger.read_bytes()[18:20] == b"\x02\x02"
    assert set(pool.iterdir()) == {ledger, pool / "plan.json"}
    os.utime(pool, (1, 1))
    check_capacity(pool, None)
    (tmp_path / "pin").unlink()
    pin(pool, 1)
    assert not (tmp_path / "pin").exists()
    assert pool.stat().st_mtime_ns == 1_000_000_000  # Even transient sidecars change this.
    assert set(pool.iterdir()) == {ledger, pool / "plan.json"}


def test_busy_then_available(tmp_path):
    pool = create_pool(tmp_path, "192.168.1.0/29")
    pin(pool)
    with closing(sqlite3.connect(pool / "allocations.sqlite")) as db:
        db.execute("BEGIN EXCLUSIVE")
        check_capacity(pool, None)
    check_capacity(pool, 1)


def test_host_protocol_exposes_only_count(tmp_path):
    pool = create_pool(tmp_path)
    pin(pool)
    nonce = bytes(range(32))
    for request, reply in [(b"AC-capacity-v1 " + nonce, nonce + bytes.fromhex("00000002")), (b"AC-capacity-v1 " + nonce + b"/other/pool", b""), (b"read plan", b"")]:
        host, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with host, client:
            os.write(client.fileno(), request)
            result = subprocess.run(command(pool, "serve", HOST), stdin=host, capture_output=True, timeout=5)
            host.close()
            assert (result.returncode, result.stdout, result.stderr) == (int(not reply), b"", b"")
            assert os.read(client.fileno(), 8192) == reply


@pytest.mark.parametrize("reply", [bytes(36), bytes(4), b"private" * 500])
def test_replay_short_or_oversized_reply(reply):
    host, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with host, client:
        os.write(host.fileno(), reply)
        assert additional_assignments(connected_fd=client.fileno()) is None


@pytest.mark.parametrize("count", [2_236_417, 0xFFFFFFFF])
def test_invalid_count(count):
    host, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with host, client, subprocess.Popen(CLI, stdin=client, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        client.close()
        assert select.select([host], [], [], 5)[0] == [host]
        request = os.read(host.fileno(), 128)
        assert request.startswith(b"AC-capacity-v1 ") and len(request) == 47
        os.write(host.fileno(), request[-32:] + count.to_bytes(4, "big"))
        assert proc.communicate(timeout=5) == (UNKNOWN, b"")
        assert proc.returncode == 1


def test_silent_peer_times_out():
    host, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with host, client:
        result = subprocess.run(CLI, stdin=client, capture_output=True, timeout=6)
        assert (result.returncode, result.stdout, result.stderr) == (1, UNKNOWN, b"")


def test_standalone_client_leaves_home_untouched(tmp_path):
    host, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with host, client:
        host.close()
        result = subprocess.run(CLI, cwd=tmp_path, env={"HOME": str(tmp_path)}, stdin=client, capture_output=True, timeout=5)
    assert (result.returncode, result.stdout, result.stderr) == (1, UNKNOWN, b"")
    assert list(tmp_path.iterdir()) == []


def test_cli_does_not_accept_pool():
    result = subprocess.run([*CLI[:-1], "--pool", "/other/pool"], capture_output=True, timeout=5)
    assert (result.returncode, result.stdout, result.stderr) == (1, UNKNOWN, b"")


def test_units_select_one_pool_and_no_other_service():
    listener = (HOST / "auto-coder-capacity.socket").read_text().splitlines()
    service = (HOST / "auto-coder-capacity@.service").read_text().splitlines()
    assert {"Accept=yes", "SocketGroup=ac-capacity-reader", "SocketMode=0660", "ListenSequentialPacket=/run/auto-coder-capacity.sock"} <= set(listener)
    assert [line for line in service if line.startswith("Exec")] == ["ExecStart=/usr/bin/python3 -I -S -B /opt/auto-coder-capacity/host.py serve /var/lib/ac-allocator /run/auto-coder-capacity/pin"]
    assert {"StandardInput=socket", "CapabilityBoundingSet=", "ProtectSystem=strict", "BindReadOnlyPaths=/var/lib/ac-allocator /run/auto-coder-capacity", "PrivateNetwork=yes", "TemporaryFileSystem=/var:ro,mode=0755 /run:ro,mode=0755 /tmp:ro"} <= set(service)


@pytest.fixture
def installation(tmp_path):
    folder = tmp_path / "installed"
    folder.mkdir(mode=0o755)
    shutil.copyfile(HOST / "host.py", folder / "host.py")
    return folder


def add_blocks(pool, *blocks):
    execute(pool, "CREATE TABLE network_blocks(position INTEGER PRIMARY KEY, cidr TEXT)")
    for cidr in blocks:
        execute(pool, "INSERT INTO network_blocks(cidr) VALUES (?)", (cidr,))


def install_projection(installation, extensions, remaining, candidate):
    # Fixed contract vectors for checkouts without the separate allocator product.
    source = installation / "opensandbox_allocator.py"
    source.write_text(f"""from ipaddress import IPv4Network
import sys

def network_capacity(db, initial):
    assert sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
    assert db.in_transaction and db.execute("PRAGMA query_only").fetchone() == (1,)
    return (initial, *map(IPv4Network, {extensions!r})), {remaining!r}, {candidate!r}

if __name__ == "__main__":
    raise AssertionError("Service entry point invoked")
""")
    source.chmod(0o644)
    return source


def test_paired_allocator_can_refuse_before_first_append(tmp_path, installation):
    pool = create_pool(tmp_path)
    source = install_projection(installation, (), 2, "10.211.0.0/29")
    pin(pool, installation=installation)
    check_capacity(pool, 2, installation=installation)
    source.write_text("def network_capacity(db, initial): raise ValueError('Missing allocation')")
    check_capacity(pool, None, installation=installation)
    (tmp_path / "pin").unlink()
    pin(pool, 1, installation=installation)


def test_reader_denied_top_level_and_job_keys(tmp_path, installation):
    pool = create_pool(tmp_path)
    job = pool / ("job-" + "a" * 32)
    job.mkdir(mode=0o700)
    keys = [pool / "lifecycle.key", job / "lifecycle.key"]
    for key in keys:
        key.touch(mode=0o600)
    source = install_projection(installation, (), 2, "10.211.0.0/29")
    # Probe from the actual isolated process at module load, before projection.
    with source.open("a") as stream:
        stream.write(f"""
for path in {[str(key) for key in keys]!r}:
    try:
        open(path, "rb").close()
    except PermissionError:
        continue
    raise AssertionError("Unexpected key access")
""")
    pin(pool, installation=installation)
    check_capacity(pool, 2, installation=installation)


def test_foreign_history_cannot_authorize_extension(tmp_path, installation):
    pool = create_pool(tmp_path)
    pin(pool, installation=installation)
    execute(pool, "CREATE TABLE plan_history(identity TEXT PRIMARY KEY)")
    execute(pool, "INSERT INTO plan_history VALUES (?)", ("b" * 64,))
    extensions = ("10.212.0.0/29",)
    add_blocks(pool, *extensions)
    install_projection(installation, extensions, 3, "10.211.0.0/29")
    check_capacity(pool, None, installation=installation)


def test_pin_binds_plan_history_in_order(tmp_path):
    pool = create_pool(tmp_path)
    execute(pool, "CREATE TABLE plan_history(identity TEXT PRIMARY KEY)")
    execute(pool, "INSERT INTO plan_history VALUES (?), (?)", ("b" * 64, "c" * 64))
    pin(pool)
    check_capacity(pool, 2)
    execute(pool, "UPDATE plan_history SET rowid=3 WHERE rowid=1")
    check_capacity(pool, None)


def test_disjoint_extensions_exceed_single_block_limit(tmp_path, installation):
    pool = create_pool(tmp_path, "172.16.0.0/12")
    pin(pool, installation=installation)
    extensions = ("192.168.0.0/16", "10.0.0.0/8")
    add_blocks(pool, *extensions)
    install_projection(installation, extensions, 2_236_416, "172.16.0.0/29")
    before = {p.name: p.read_bytes() for p in pool.iterdir()}
    check_capacity(pool, 2_236_416, installation=installation)
    assert {p.name: p.read_bytes() for p in pool.iterdir()} == before
    assert not (installation / "__pycache__").exists()


def test_extended_pin_and_exhaustion(tmp_path, installation):
    pool = create_pool(tmp_path, "192.168.0.0/29")
    extensions = ("10.0.0.0/29",)
    add_blocks(pool, *extensions)
    allocate(pool, "first", "192.168.0.0/29", "deleted")
    install_projection(installation, extensions, 1, "10.0.0.0/29")
    pin(pool, installation=installation)
    check_capacity(pool, 1, installation=installation)
    allocate(pool, "second", "10.0.0.0/29", "reserved")
    install_projection(installation, extensions, 0, None)
    check_capacity(pool, 0, installation=installation)


@pytest.mark.parametrize("change", ["missing", "symlink", "writable", "incompatible", "refused", "view", "case"])
def test_never_fall_back_to_initial_block(tmp_path, installation, change, monkeypatch):
    pool = create_pool(tmp_path)
    pin(pool, installation=installation)
    extensions = ("10.212.0.0/29",)
    add_blocks(pool, *extensions)
    # Neither the pool, working directory nor Python search path supplies code.
    decoy = install_projection(pool, extensions, 3, "10.211.0.0/29")
    monkeypatch.chdir(pool)
    monkeypatch.setenv("PYTHONPATH", str(pool))
    source = installation / decoy.name
    if change == "symlink":
        source.symlink_to(decoy)
    elif change == "writable":
        shutil.copyfile(decoy, source)
        source.chmod(0o666)
    elif change == "incompatible":
        source.write_text("class Ledger: pass")
    elif change == "refused":
        source.write_text("def network_capacity(db, initial): raise ValueError('private history')")
    elif change in ("view", "case"):
        shutil.copyfile(decoy, source)
        execute(pool, "ALTER TABLE network_blocks RENAME TO original")
        if change == "case":
            execute(pool, "ALTER TABLE original RENAME TO NETWORK_BLOCKS")
        else:
            execute(pool, "CREATE VIEW network_blocks AS SELECT * FROM original")
    check_capacity(pool, None, installation=installation)
    (tmp_path / "pin").unlink()
    pin(pool, 1, installation=installation)
    assert not (tmp_path / "pin").exists()


@pytest.mark.parametrize(
    "cidr,remaining,candidate",
    [
        ("10.212.0.0/29", 2.0, "10.211.0.8/29"),
        ("10.212.0.0/29", 3, "10.211.0.8/29"),
        ("10.212.0.0/29", 2, "10.212.0.0/29"),
        ("10.212.0.0/29", 2, None),
        ("10.211.0.0/29", 2, "10.211.0.8/29"),
        ("8.8.8.0/29", 2, "10.211.0.8/29"),
    ],
)
def test_reject_invalid_projection(tmp_path, installation, cidr, remaining, candidate):
    pool = create_pool(tmp_path)
    pin(pool, installation=installation)
    allocate(pool, "first", "10.211.0.0/29", "reserved")
    add_blocks(pool, cidr)
    install_projection(installation, (cidr,), remaining, candidate)
    check_capacity(pool, None, installation=installation)


def test_reject_projection_in_different_append_order(tmp_path, installation):
    pool = create_pool(tmp_path)
    pin(pool, installation=installation)
    extensions = ("10.212.0.0/29", "10.213.0.0/29")
    add_blocks(pool, *extensions)
    install_projection(installation, extensions[::-1], 4, "10.211.0.0/29")
    check_capacity(pool, None, installation=installation)


def test_empty_extension_history_cannot_be_ignored(tmp_path, installation):
    pool = create_pool(tmp_path)
    pin(pool, installation=installation)
    add_blocks(pool)
    install_projection(installation, (), 2, "10.211.0.0/29")
    check_capacity(pool, None, installation=installation)
