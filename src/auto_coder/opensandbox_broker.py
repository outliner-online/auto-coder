"""Operator process for a single development fixture's OpenSandbox executions."""

from __future__ import annotations

import argparse
import asyncio
import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import time
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Awaitable, BinaryIO, Callable, cast

import httpx
from loguru import logger

from . import opensandbox_broker_payload
from .opensandbox_broker_payload import REGULAR_MODES, TREE_LEAF_MODES, valid_path
from .opensandbox_broker_transport import CODEX_VERSION, EXEC_SERVER_PORT, EXECD_PORT, JOB_UID, BrokerError, Execd, SandboxAPI, executor_relay, object_response, redact_public_output, require_executor_auth, run_codex
from .opensandbox_issue import _CLEANUP_SECONDS, _DEFAULT_JOB_SECONDS, _MAX_JOB_SECONDS, _MIN_JOB_SECONDS, _PROMPT_LIMIT, _PROTOCOL, _REQUEST_LIMIT, _handoff_seconds, _unique_object, opensandbox_development_worker
from .opensandbox_native_session import Evidence, PersistentTurn
from .opensandbox_session_binding import SessionPublication
from .prompt_loader import render_prompt
from .worktree_utils import DISPOSABLE_DIRECTORY_NAMES


@dataclass(frozen=True)
class Settings:
    socket_path: Path
    socket_gid: int
    worker_uid: int
    state: Path
    api: str
    key_file: Path
    image: str
    repository: str
    issue: int
    revision: str
    codex: Path
    codex_home: Path
    model: str
    test_case: str
    port_min: int
    port_max: int
    job_seconds: int
    advertised_endpoint_host: str = "localhost"
    require_failing_baseline: bool = False
    test_script: str = ""
    test_args: tuple[str, ...] = ()
    test_protect: tuple[str, ...] = ()
    disposable_test_logs: tuple[str, ...] = ()
    test_seconds: int = 45
    image_test_setup: bool = False
    server_test_files_only: bool = False
    image_test_env: tuple[str, ...] = ()
    retain_codex_session: bool = False
    repair_test_case: str = ""


@dataclass
class ExecutionProgress:
    stage: str = "lifecycle"
    native: Evidence | None = None
    prior: Evidence | None = None


class ProtectedHarnessChanged(BrokerError):
    def __init__(self, paths: list[str]) -> None:
        super().__init__("Codex changed the configured test harness")
        self.paths = paths


def _test_profile_prompt(prompt: str, settings: Settings, harness: set[str]) -> str:
    if not settings.test_script:
        return prompt
    command = ["env", "NODE_ENV=test", "npm_config_offline=true"]
    if settings.server_test_files_only:
        command.append("SERVER_TEST_FILES_ONLY=1")
    command += ["/bin/bash", settings.test_script]
    cases = " ".join(f'"$PWD/{path}"' for path in (settings.test_case, *settings.test_args))
    rendered = render_prompt(
        "opensandbox.prepared_test_profile",
        include_header=False,
        protected_paths="\n".join(f"- `{path}`" for path in sorted(harness)),
        test_command=shlex.join(command) + " " + cases,
        image_env_names=", ".join(settings.image_test_env) or "none",
    )
    return prompt + "\n\n" + rendered


@dataclass(frozen=True)
class FixtureRequest:
    job_id: str
    incarnation: str
    prompt: str
    source_size: int
    repair: SessionPublication | None = None
    branch: str = ""

    @classmethod
    def parse(cls, value: dict[str, object], settings: Settings) -> FixtureRequest:
        expected = {"protocol", "job_id", "execution_incarnation", "source_commit", "image", "repository", "issue_number", "work_branch", "lease_seconds", "prompt", "source_size"}
        durable = value.get("durable_session") is True
        repair = SessionPublication.parse(value["repair"]) if "repair" in value else None
        if durable:
            expected.add("durable_session")
        if repair:
            expected.add("repair")
        if durable != settings.retain_codex_session or (repair and not durable) or set(value) != expected or type(value["protocol"]) is not int or value["protocol"] != _PROTOCOL or type(value["lease_seconds"]) is not int or value["lease_seconds"] != _handoff_seconds(settings.job_seconds):
            raise BrokerError("Unsupported fixture request protocol")
        revision = repair.head if repair else settings.revision
        if (value["image"], value["repository"], value["issue_number"], value["source_commit"]) != (settings.image, settings.repository, settings.issue, revision) or type(value["issue_number"]) is not int:
            raise BrokerError("Request does not match the permitted fixture")
        if repair and (repair.repository, repair.issue, repair.source, repair.ref) != (settings.repository, settings.issue, settings.revision, value["work_branch"]):
            raise BrokerError("Repair does not match the permitted fixture publication")
        job_id, incarnation, branch = (value[key] for key in ("job_id", "execution_incarnation", "work_branch"))
        if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{64}", job_id):
            raise BrokerError("Invalid Issue job identifier")
        if not isinstance(incarnation, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", incarnation):
            raise BrokerError("Invalid Issue execution incarnation")
        if not isinstance(branch, str) or not re.fullmatch(rf"issue-{settings.issue}-attempt-(?:0|[1-9][0-9]{{0,8}})", branch):
            raise BrokerError("Invalid fixture work branch")
        prompt = value["prompt"]
        if not isinstance(prompt, str) or not 0 < len(prompt.encode()) <= _PROMPT_LIMIT:
            raise BrokerError("Invalid fixture prompt")
        size = value["source_size"]
        if type(size) is not int or size <= 0:
            raise BrokerError("Invalid pinned source size")
        return cls(job_id, incarnation, prompt, size, repair, branch)


@dataclass(frozen=True)
class Lease:
    label: str
    recover_until: float
    sandbox_id: str = ""


class LeaseJournal:
    """Durable no-replay admission and discovery of a lost create response."""

    def __init__(self, path: Path, scope: str) -> None:
        self.path = path
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS broker_scope (slot INTEGER PRIMARY KEY CHECK(slot=1), identity TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO broker_scope VALUES (1, ?)", (scope,))
            if db.execute("SELECT identity FROM broker_scope WHERE slot=1").fetchone() != (scope,):
                raise BrokerError("Broker journal belongs to another fixture or lifecycle endpoint")
            db.execute("CREATE TABLE IF NOT EXISTS leases (job TEXT, incarnation TEXT, label TEXT PRIMARY KEY, recover_until REAL, sandbox_id TEXT DEFAULT '', active INTEGER DEFAULT 1, UNIQUE(job, incarnation))")
            if "disposition" not in {row[1] for row in db.execute("PRAGMA table_info(leases)")}:
                db.execute("ALTER TABLE leases ADD COLUMN disposition TEXT NOT NULL DEFAULT 'legacy'")
            if "normal_ack" not in {row[1] for row in db.execute("PRAGMA table_info(leases)")}:
                db.execute("ALTER TABLE leases ADD COLUMN normal_ack TEXT NOT NULL DEFAULT ''")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS single_active ON leases(active) WHERE active = 1")
            db.execute(
                "CREATE TABLE IF NOT EXISTS codex_session (slot INTEGER PRIMARY KEY CHECK(slot=1), job TEXT, incarnation TEXT, ref TEXT, expires REAL, "
                "thread TEXT DEFAULT '', turn TEXT DEFAULT '', sandbox TEXT DEFAULT '', lease_label TEXT DEFAULT '', publication TEXT DEFAULT '', used INTEGER DEFAULT 0, "
                "repair_turn TEXT DEFAULT '', repair_sandbox TEXT DEFAULT '' )"
            )

    def reserve_session(self, request: FixtureRequest) -> None:
        with sqlite3.connect(self.path) as db:
            if db.execute("INSERT OR IGNORE INTO codex_session(slot,job,incarnation,ref,expires) VALUES(1,?,?,?,?)", (request.job_id, request.incarnation, request.branch, time.time() + 86400)).rowcount != 1:
                raise BrokerError("A native session was already reserved")

    def complete_session(self, request: FixtureRequest, lease: Lease, evidence: Evidence) -> None:
        if not evidence.thread or not evidence.turn or evidence.sandbox != lease.sandbox_id or not lease.sandbox_id:
            raise BrokerError("Native session evidence is incomplete")
        with sqlite3.connect(self.path) as db:
            if (
                db.execute(
                    "UPDATE codex_session SET thread=?,turn=?,sandbox=?,lease_label=? WHERE job=? AND incarnation=? AND thread='' AND expires>? " "AND EXISTS (SELECT 1 FROM leases WHERE label=? AND sandbox_id=? AND active=1 AND job=? AND incarnation=?)",
                    (evidence.thread, evidence.turn, evidence.sandbox, lease.label, request.job_id, request.incarnation, time.time(), lease.label, lease.sandbox_id, request.job_id, request.incarnation),
                ).rowcount
                != 1
            ):
                raise BrokerError("Native session completion could not be recorded")

    def bind_session(self, publication: SessionPublication) -> None:
        binding = json.dumps(asdict(publication), sort_keys=True)
        with sqlite3.connect(self.path) as db:
            if (
                db.execute(
                    "UPDATE codex_session SET publication=? WHERE job=? AND incarnation=? AND ref=? AND thread<>'' AND expires>? AND publication IN ('',?) "
                    "AND EXISTS (SELECT 1 FROM leases WHERE label=codex_session.lease_label AND sandbox_id=codex_session.sandbox AND active=0 AND disposition='deleted' AND normal_ack<>'')",
                    (binding, publication.job, publication.incarnation, publication.ref, time.time(), binding),
                ).rowcount
                != 1
            ):
                raise BrokerError("Native session publication cannot be bound")

    def available_session(self, publication: SessionPublication) -> Evidence:
        with sqlite3.connect(self.path) as db:
            row = db.execute(
                "SELECT sandbox,thread,turn FROM codex_session WHERE publication=? AND used=0 AND expires>?",
                (json.dumps(asdict(publication), sort_keys=True), time.time()),
            ).fetchone()
            if row is None:
                raise BrokerError("Native session publication is unavailable, expired or consumed")
            return Evidence(*row)

    def consume_session(self, publication: SessionPublication) -> Evidence:
        binding = json.dumps(asdict(publication), sort_keys=True)
        with sqlite3.connect(self.path) as db:
            row = db.execute(
                "UPDATE codex_session SET used=1 WHERE publication=? AND used=0 AND expires>? RETURNING sandbox,thread,turn",
                (binding, time.time()),
            ).fetchone()
            if row is None:
                raise BrokerError("Native session publication is unavailable, expired or consumed")
            return Evidence(*row)

    def complete_repair(self, publication: SessionPublication, evidence: Evidence) -> None:
        with sqlite3.connect(self.path) as db:
            if (
                db.execute(
                    "UPDATE codex_session SET repair_turn=?,repair_sandbox=? WHERE publication=? AND used=1 AND thread=? AND turn<>? AND sandbox<>? AND repair_turn=''",
                    (evidence.turn, evidence.sandbox, json.dumps(asdict(publication), sort_keys=True), evidence.thread, evidence.turn, evidence.sandbox),
                ).rowcount
                != 1
            ):
                raise BrokerError("Native repair completion could not be recorded")

    def claim(self, job: FixtureRequest, ttl: int) -> Lease:
        lease = Lease(secrets.token_hex(16), time.time() + ttl + 60)
        try:
            with sqlite3.connect(self.path) as db:
                db.execute("INSERT INTO leases(job, incarnation, label, recover_until, disposition) VALUES (?, ?, ?, ?, 'pending')", (job.job_id, job.incarnation, lease.label, lease.recover_until))
        except sqlite3.IntegrityError as exc:
            raise BrokerError("Fixture lease is already recorded or cleanup is pending") from exc
        return lease

    def active(self) -> Lease | None:
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT label, recover_until, sandbox_id FROM leases WHERE active=1").fetchone()
        return Lease(*row) if row else None

    def bind(self, lease: Lease, sandbox_id: str) -> Lease:
        with sqlite3.connect(self.path) as db:
            if db.execute("UPDATE leases SET sandbox_id=? WHERE label=? AND active=1 AND sandbox_id=''", (sandbox_id, lease.label)).rowcount != 1:
                raise BrokerError("Fixture lease changed before sandbox binding")
        return Lease(lease.label, lease.recover_until, sandbox_id)

    def authorize_delete(self, lease: Lease, ack: str) -> None:
        with sqlite3.connect(self.path) as db:
            if db.execute("UPDATE leases SET disposition='delete-authorized', normal_ack=? WHERE label=? AND sandbox_id=? AND active=1 AND disposition='pending'", (ack, lease.label, lease.sandbox_id)).rowcount != 1:
                raise BrokerError("Cannot record normal deletion intent")

    def deletion_authorized(self, lease: Lease) -> bool:
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT disposition FROM leases WHERE label=?", (lease.label,)).fetchone() == ("delete-authorized",)

    def retire(self, lease: Lease, disposition: str = "no-sandbox") -> None:
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE leases SET active=0, disposition=? WHERE label=?", (disposition, lease.label))


@dataclass(frozen=True)
class FileIdentity:
    mode: str
    size: int
    digest: str


def _file_identity(name: str, record: object) -> FileIdentity:
    if not valid_path(name) or not isinstance(record, list) or len(record) != 3:
        raise BrokerError("Sandbox snapshot contains invalid path metadata")
    mode, size, digest = record
    if not isinstance(mode, str) or mode not in TREE_LEAF_MODES or type(size) is not int or size < 0:
        raise BrokerError("Sandbox snapshot contains an unsupported file identity")
    if mode == "160000":
        if (size, digest) != (0, ""):
            raise BrokerError("Sandbox snapshot has an invalid submodule placeholder")
    elif not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise BrokerError("Sandbox snapshot contains an invalid digest")
    return FileIdentity(mode, size, digest)


def _validate_snapshot(files: dict[str, FileIdentity]) -> dict[str, FileIdentity]:
    if any(str(parent) in files for name in files for parent in PurePosixPath(name).parents):
        raise BrokerError("Sandbox snapshot contains overlapping paths")
    return files


class SnapshotRecords:
    def __init__(self) -> None:
        self.files: dict[str, FileIdentity] = {}
        self.pending = ""
        self.previous = ""
        self.ended = False

    def feed(self, text: str) -> None:
        for part in text.splitlines(keepends=True):
            self.pending += part
            if len(self.pending) > 32768 or self.ended:
                raise BrokerError("Invalid snapshot record framing")
            if not part.endswith("\n"):
                continue
            record = json.loads(self.pending)
            self.pending = ""
            if record is None:
                self.ended = True
                continue
            if not isinstance(record, list) or len(record) != 2 or not isinstance(name := record[0], str) or name <= self.previous:
                raise BrokerError("Invalid snapshot record ordering")
            self.files[name] = _file_identity(name, record[1])
            self.previous = name

    def finish(self) -> dict[str, FileIdentity]:
        if not self.ended or self.pending:
            raise BrokerError("Snapshot is missing its terminal record")
        return _validate_snapshot(self.files)


async def _snapshot_records(execd: Execd, argv: list[str], *, uid: int) -> dict[str, FileIdentity]:
    records = SnapshotRecords()
    await execd.snapshot(argv, records.feed, uid=uid)
    return records.finish()


def _changes(before: dict[str, FileIdentity], after: dict[str, FileIdentity]) -> dict[str, FileIdentity | None]:
    result: dict[str, FileIdentity | None] = {}
    for name in sorted(before.keys() | after.keys()):
        original = before.get(name)
        entry = after.get(name)
        if original == entry:
            continue
        if (original and original.mode not in REGULAR_MODES) or (entry and entry.mode not in REGULAR_MODES):
            raise BrokerError("Sandbox changed a symlink or submodule path")
        result[name] = entry
    if not result:
        raise BrokerError("Sandbox result has no file changes")
    if any(str(parent) in result for name in result for parent in PurePosixPath(name).parents):
        raise BrokerError("Sandbox changes overlap an edited parent path")
    return result


async def _read_changes(execd: Execd, command: list[str], changes: dict[str, FileIdentity | None], spool: BinaryIO) -> None:
    """Stage verified file records privately before confirmed cleanup authorizes delivery."""
    for name, entry in changes.items():
        header = json.dumps({"path": name, "size": entry.size, "digest": entry.digest, "executable": entry.mode == "100755"} if entry else {"path": name, "delete": True}).encode()
        spool.write(struct.pack("!I", len(header)))
        spool.write(header)
        if entry is None:
            continue
        digest = hashlib.sha256()
        for offset in range(0, entry.size, 256 * 1024):
            length = min(256 * 1024, entry.size - offset)
            output = await execd.command([*command, json.dumps([name, offset, length])], uid=0, limit=512 * 1024)
            encoded = json.loads("".join(output.splitlines()))
            if not isinstance(encoded, str):
                raise BrokerError("Invalid sparse result chunk")
            decoded = base64.b64decode(encoded, validate=True)
            if len(decoded) != length:
                raise BrokerError("Sandbox sparse result disagrees with the verified file size")
            spool.write(decoded)
            digest.update(decoded)
        if digest.hexdigest() != entry.digest:
            raise BrokerError("Sandbox sparse result disagrees with the verified file digest")
    spool.write(struct.pack("!I", 0))
    spool.seek(0)


def _append_evidence(path: Path, record: dict[str, object]) -> None:
    output = os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600), "a", encoding="utf-8")
    try:
        output.write(json.dumps(record, ensure_ascii=True) + "\n")
        output.flush()
        os.fsync(output.fileno())
    except BaseException:
        with suppress(OSError):
            output.close()
        raise
    output.close()
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class Broker:
    def __init__(self, settings: Settings, client: httpx.AsyncClient, lifecycle: SandboxAPI, journal: LeaseJournal, *, turn_runner: Callable[..., Awaitable[None]] | None = None) -> None:
        self.settings = settings
        self.client = client
        self.lifecycle = lifecycle
        self.journal = journal
        self.turn_runner = turn_runner
        self.busy = False
        self.operation = asyncio.Lock()
        self.payload = Path(opensandbox_broker_payload.__file__).read_text(encoding="utf-8")

    async def _cleanup(self, lease: Lease, *, success: bool = False) -> bool:
        if not lease.sandbox_id:
            identifier = await self.lifecycle.find(lease.label)
            if not identifier:
                raise BrokerError("Creation outcome unresolved; verify lease discovery before operator reconciliation")
            lease = self.journal.bind(lease, identifier)
        if success:
            if not self.journal.deletion_authorized(lease):
                raise BrokerError("Normal deletion lacks durable acknowledgment")
            state = await self.lifecycle.lease_state(lease.sandbox_id, self.settings.image, lease.label, allow_absent=True)
            if state is None:
                self.journal.retire(lease, "absent")
                return False
            acknowledged = await self.lifecycle.remove(lease.sandbox_id)
            self.journal.retire(lease, "deleted" if acknowledged else "absent")
            logger.info("OpenSandbox fixture lease {} sandbox {} absent (delete receipt: {})", lease.label, lease.sandbox_id, acknowledged)
            return acknowledged
        await self.lifecycle.pause(lease.sandbox_id, self.settings.image, lease.label)
        self.journal.retire(lease, "retained")
        logger.warning("OpenSandbox retained paused sandbox {} for lease {}", lease.sandbox_id, lease.label)
        return False

    async def sweep(self) -> None:
        while True:
            async with self.operation:
                lease = self.journal.active()
                if lease:
                    await self._try_cleanup(lease, success=self.journal.deletion_authorized(lease))
            await asyncio.sleep(5)

    async def _try_cleanup(self, lease: Lease, *, success: bool = False) -> bool:
        try:
            async with asyncio.timeout(25):
                return await self._cleanup(lease, success=success)
        except (httpx.HTTPError, BrokerError, ValueError, TimeoutError) as exc:
            logger.warning("OpenSandbox containment pending for lease {} sandbox {} ({})", lease.label, lease.sandbox_id or "unknown", str(exc) if isinstance(exc, BrokerError) else type(exc).__name__)
            return False

    async def _run(self, request: FixtureRequest, spool: BinaryIO, pack: BinaryIO, handoff: Callable[[dict[str, object]], Awaitable[str]] | None = None) -> dict[str, object]:
        async with self.operation:
            settings = self.settings
            progress = ExecutionProgress()
            if settings.retain_codex_session:
                if request.repair:
                    # Read-only preflight. The single active lease reserves
                    # setup and containment; only native resume spends it.
                    progress.prior = self.journal.available_session(request.repair)
                else:
                    self.journal.reserve_session(request)
            revision = request.repair.head if request.repair else settings.revision
            lease = self.journal.claim(request, settings.job_seconds)
            evidence = settings.state / f"{lease.label}.jsonl"
            outcome = "interrupted"
            create_entered = False
            complete = False
            ack = ""
            identity = {"protocol": _PROTOCOL, "job_id": request.job_id, "execution_incarnation": request.incarnation, "source_commit": revision, "image": settings.image}
            rejection: ProtectedHarnessChanged | None = None
            try:
                async with asyncio.timeout(settings.job_seconds):
                    await self.lifecycle.require_auth()
                    token = secrets.token_urlsafe(32)
                    verifier = hashlib.sha256(token.encode()).hexdigest()
                    create_entered = True
                    identifier = await self.lifecycle.create(settings.image, lease.label, verifier, None)
                    lease = self.journal.bind(lease, identifier)
                    if progress.prior is not None and identifier == progress.prior.sandbox:
                        raise BrokerError("Continuation did not receive a distinct sandbox")
                    await self.lifecycle.wait_ready(identifier, settings.image, lease.label)
                    command_endpoint = await self.lifecycle.endpoint(identifier, EXECD_PORT)
                    allocated = await self.lifecycle.endpoint(identifier, EXEC_SERVER_PORT)
                    if command_endpoint.split("/")[0] == allocated:
                        raise BrokerError("OpenSandbox returned overlapping data-plane allocations")
                    execd = Execd(self.client, command_endpoint, token)
                    await execd.require_auth()
                    await self._implement(execd, int(allocated.split(":")[1]), request, lease, spool, pack, progress)
                progress.stage = "handoff"
                if handoff is None:
                    raise BrokerError("No authenticated artifact handoff")
                if settings.retain_codex_session and progress.native is None:
                    raise BrokerError("Native session did not supply completed history")
                if progress.native is not None:
                    if request.repair:
                        self.journal.complete_repair(request.repair, progress.native)
                    else:
                        self.journal.complete_session(request, lease, progress.native)
                _append_evidence(evidence, {"type": "terminal", "outcome": "verified", "stage": progress.stage, "deleted": False})
                ack = await handoff({**identity, "uid": JOB_UID, "status": "provisional", "cleanup_confirmed": False, "turn_completed": True})
                self.journal.authorize_delete(lease, ack)
                complete = True
                outcome = "verified"
            except TimeoutError:
                outcome = "timeout"
                logger.warning("OpenSandbox lease {} timed out (stage={})", lease.label, progress.stage)
            except ProtectedHarnessChanged as exc:
                rejection = exc
                outcome = "protected_harness_changed"
            except (BrokerError, httpx.HTTPError, OSError, ValueError, RecursionError, asyncio.IncompleteReadError) as exc:
                outcome = "failed"
                logger.warning("OpenSandbox execution failed for lease {} ({})", lease.label, str(exc) if isinstance(exc, BrokerError) else type(exc).__name__)
            finally:
                # This uses the independent trusted API, including after a lost
                # create response. An unconfirmed result stays journaled for sweep.
                cleaned = False
                if create_entered:
                    cleaned = await self._try_cleanup(lease, success=complete)
                else:
                    self.journal.retire(lease)
                try:
                    _append_evidence(evidence, {"type": "cleanup" if complete else "terminal", "outcome": outcome, "stage": progress.stage, "deleted": cleaned})
                except OSError:
                    logger.warning("OpenSandbox terminal evidence write failed for lease {}", lease.label)
            if rejection is not None:
                names = json.dumps([path[:200] for path in rejection.paths[:8]], ensure_ascii=True)
                logger.warning(
                    "OpenSandbox rejected lease {} (reason=protected_harness_changed cleanup_confirmed={} affected_count={} affected_paths={})",
                    lease.label,
                    cleaned,
                    len(rejection.paths),
                    names,
                )
            if complete:
                return {**identity, "status": "completed", "cleanup_confirmed": cleaned, "ack": ack}
            return {**identity, "status": "failed", "cleanup_confirmed": False, "uid": None, "turn_completed": False}

    async def _implement(self, execd: Execd, port: int, request: FixtureRequest, lease: Lease, spool: BinaryIO, pack: BinaryIO, progress: ExecutionProgress) -> None:
        progress.stage = "prepare"
        root = f"/tmp/ac-{lease.label}"
        cwd = root + "/checkout"
        revision = request.repair.head if request.repair else self.settings.revision
        disposable = json.dumps(sorted(DISPOSABLE_DIRECTORY_NAMES))
        clean = ["/usr/bin/env", "-i", "PATH=/usr/bin:/bin"]
        non_root = [*clean, "/usr/bin/setpriv", "--no-new-privs"]
        python = ["/usr/bin/python3", "-I", "-S", "-c", self.payload]
        fixed = [*non_root, *python]
        await execd.command([*fixed, "init", root, revision, ""])
        await execd.upload_source(root + "/source.pack", pack)
        before = await _snapshot_records(execd, [*fixed, "prepare", root, revision, disposable], uid=JOB_UID)
        settings = self.settings
        if request.repair:
            settings = replace(settings, test_case=settings.repair_test_case, test_protect=(*settings.test_protect, settings.test_case))
        elif settings.retain_codex_session:
            settings = replace(settings, test_protect=(*settings.test_protect, settings.repair_test_case))
        test_logs = settings.disposable_test_logs
        _check_test_log_source(test_logs, before)
        if test_logs:
            logger.info("OpenSandbox lease {} excludes declared untracked test logs {}", lease.label, json.dumps(test_logs))
        harness = {settings.test_script or "scripts/test.sh", settings.test_case, *settings.test_args, *settings.test_protect}
        if any(name not in before or before[name].mode not in REGULAR_MODES for name in harness):
            raise BrokerError("Pinned checkout has no regular configured test harness")
        version = await execd.command([*non_root, "/usr/local/bin/codex", "--version"])
        if version.strip() != CODEX_VERSION:
            raise BrokerError("Sandbox image requires Codex CLI 0.179.0")
        test = [*fixed, "test", root, revision, settings.test_case]
        if settings.test_script:
            profile = json.dumps([settings.test_script, [settings.test_case, *settings.test_args], settings.test_seconds, settings.server_test_files_only, settings.image_test_env])
            test = [*fixed, "profile-test", root, revision, profile]

        async def run_test() -> str:
            if settings.test_script:
                return await execd.command(test, seconds=settings.test_seconds + 5)
            return await execd.command(test)

        guard = [*clean, *python]
        tracked_disposable = [name for name in before if DISPOSABLE_DIRECTORY_NAMES.intersection(PurePosixPath(name).parts)]
        gitlinks = [name for name, entry in before.items() if entry.mode == "160000"]
        policy_digest = hashlib.sha256()
        with TemporaryFile(dir=self.settings.state) as policy:
            for index, names in enumerate((sorted(DISPOSABLE_DIRECTORY_NAMES), tracked_disposable, gitlinks, test_logs)):
                for name in names:
                    line = json.dumps([index, name]).encode() + b"\n"
                    policy.write(line)
                    policy_digest.update(line)
            policy.seek(0)
            await execd.upload_source(root + "/scan-policy", policy)
        collect = [*guard, "collect", root, revision, policy_digest.hexdigest()]

        async def setup(expected: dict[str, FileIdentity]) -> None:
            if settings.image_test_setup:
                await execd.command([*fixed, "image-test-setup", root, revision, ""])
                if await _snapshot_records(execd, collect, uid=0) != expected:
                    raise BrokerError("Image test setup changed the verified checkout")

        progress.stage = "baseline"
        await setup(before)
        if self.settings.require_failing_baseline:
            if (await run_test()).strip() != "1":
                raise BrokerError("Fixture baseline did not produce the expected failing test exit")
            if await _snapshot_records(execd, collect, uid=0) != before:
                raise BrokerError("Fixture baseline test modified the source snapshot")
        # Native Codex rejects helper setup under the system temp directory.
        # This new home contains no login or configuration from the image.
        executor_home = f"/home/node/.autocoder-{lease.label}"
        try:
            await execd.command([*fixed, "executor-home", root, revision, executor_home])
        except BrokerError as exc:
            raise BrokerError("Could not prepare the private executor home under /home/node as UID 1000") from exc
        progress.stage = "executor-start"
        bearer = secrets.token_urlsafe(32)
        try:
            command_id = await execd.start_background(
                [
                    "/usr/bin/env",
                    "-i",
                    "PATH=/usr/bin:/bin",
                    f"HOME={executor_home}",
                    f"CODEX_HOME={executor_home}/.codex",
                    f"TMPDIR={root}/tmp",
                    "/usr/bin/setpriv",
                    "--no-new-privs",
                    "/usr/local/bin/codex",
                    "exec-server",
                    "--listen",
                    "ws://0.0.0.0:8080",
                    "--ws-auth",
                    "capability-token",
                    "--ws-token-sha256",
                    hashlib.sha256(bearer.encode()).hexdigest(),
                ],
                cwd=cwd,
                seconds=settings.job_seconds + 50,
            )
        except (httpx.HTTPError, BrokerError) as exc:
            raise BrokerError("Execd did not acknowledge the authenticated executor launch") from exc
        try:
            await require_executor_auth(self.client, port)
        except BrokerError as exc:
            diagnosis = await execd.background_diagnosis(command_id)
            raise BrokerError(f"{exc}. {diagnosis}") from None
        logger.info("OpenSandbox lease {} verified fixture revision {} as UID {}", lease.label, revision, JOB_UID)
        progress.stage = "model"
        async with executor_relay(port) as endpoint:
            with TemporaryDirectory(dir=self.settings.state) as trusted:
                output_failure: OSError | None = None

                def public_output(message: str) -> None:
                    nonlocal output_failure
                    if output_failure is not None:
                        raise output_failure
                    if message:
                        try:
                            _append_evidence(settings.state / f"{lease.label}.jsonl", {"type": "agent_message", "text": redact_public_output(message, bearer)})
                        except OSError as exc:
                            output_failure = exc
                            raise

                prompt = _test_profile_prompt(request.prompt, settings, harness)
                if settings.retain_codex_session:
                    if not settings.test_script:
                        prompt += "\n\n" + render_prompt(
                            "opensandbox.session_acceptance",
                            include_header=False,
                            command=shlex.join(["bash", "scripts/test.sh", settings.test_case]),
                            protected_paths="\n".join(f"- `{path}`" for path in sorted(harness)),
                        )
                    native = Evidence(lease.sandbox_id)

                    def enter_resume() -> None:
                        if request.repair is None or self.journal.active() != lease:
                            raise BrokerError("Continuation lost its active sandbox lease")
                        self.journal.consume_session(request.repair)

                    await run_codex(
                        settings.codex,
                        settings.codex_home,
                        trusted,
                        settings.model,
                        cwd,
                        endpoint,
                        bearer,
                        prompt,
                        public_output,
                        turn_factory=lambda reader, writer, output, partial: PersistentTurn(reader, writer, settings.codex_home, lambda _entry: None, native, progress.prior, output, partial, before_resume=enter_resume),
                    )
                    if not native.thread or not native.turn:
                        raise BrokerError("Native session did not confirm a completed turn")
                    progress.native = native
                else:
                    runner = self.turn_runner or run_codex
                    await runner(settings.codex, settings.codex_home, trusted, settings.model, cwd, endpoint, bearer, prompt, public_output)
                if output_failure is not None:
                    raise output_failure
        # Collection first removes every job UID writer. The fixed payload drops
        # its own privileges before opening any model-writable path.
        progress.stage = "collection"
        changed = await _snapshot_records(execd, collect, uid=0)
        affected = sorted(path for path in harness if changed.get(path) != before[path])
        if affected:
            raise ProtectedHarnessChanged(affected)
        delta = _changes(before, changed)
        progress.stage = "acceptance"
        await setup(changed)
        if (await run_test()).strip() != "0":
            raise BrokerError("Configured acceptance test did not pass after implementation")
        after = await _snapshot_records(execd, collect, uid=0)
        if after != changed:
            affected_names = sorted(name for name in after.keys() | changed.keys() if after.get(name) != changed.get(name))
            sample = json.dumps([name[:200] for name in affected_names[:8]])
            logger.warning("OpenSandbox lease {} acceptance snapshot changed (affected_count={} affected_paths={})", lease.label, len(affected_names), sample)
            raise BrokerError("Configured acceptance test modified the result snapshot")
        logger.info("OpenSandbox lease {} verified acceptance test exit 0 (required failing baseline: {})", lease.label, self.settings.require_failing_baseline)
        progress.stage = "collection"
        await _read_changes(execd, [*guard, "read-changes", root, revision], delta, spool)

    async def connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        admitted = False
        try:
            peer = cast(socket.socket, writer.get_extra_info("socket"))
            credentials = struct.Struct("iII")
            _, uid, _ = credentials.unpack(peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
            if uid != self.settings.worker_uid or self.busy:
                return
            self.busy = admitted = True
            async with asyncio.timeout(10):
                (length,) = struct.unpack("!I", await reader.readexactly(4))
                if not 0 < length <= _REQUEST_LIMIT:
                    return
                header = object_response(json.loads((await reader.readexactly(length)).decode("utf-8"), object_pairs_hook=_unique_object))
                if set(header) == {"protocol", "bind_session"} and type(header["protocol"]) is int and header["protocol"] == _PROTOCOL and self.settings.retain_codex_session:
                    publication = SessionPublication.parse(header["bind_session"])
                    if (publication.repository, publication.issue, publication.source) != (self.settings.repository, self.settings.issue, self.settings.revision):
                        raise BrokerError("Publication is outside the broker scope")
                    async with self.operation:
                        self.journal.bind_session(publication)
                    payload = json.dumps(header, separators=(",", ":")).encode()
                    writer.write(struct.pack("!I", len(payload)) + payload)
                    await writer.drain()
                    return
                request = FixtureRequest.parse(header, self.settings)
            with TemporaryFile(dir=self.settings.state) as spool, TemporaryFile(dir=self.settings.state) as pack:
                async with asyncio.timeout(self.settings.job_seconds):
                    remaining = request.source_size
                    while remaining:
                        chunk = await reader.readexactly(min(remaining, 256 * 1024))
                        pack.write(chunk)
                        remaining -= len(chunk)
                pack.seek(0)

                async def send(value: dict[str, object]) -> None:
                    payload = json.dumps(value).encode()
                    writer.write(struct.pack("!I", len(payload)) + payload)
                    await writer.drain()

                completion_sent = False

                async def handoff(provisional: dict[str, object]) -> str:
                    nonlocal completion_sent
                    disconnected.cancel()
                    premature = (await asyncio.gather(disconnected, return_exceptions=True))[0]
                    if not isinstance(premature, asyncio.CancelledError):
                        raise BrokerError("Disconnected or sent data before provisional result")
                    async with asyncio.timeout(_CLEANUP_SECONDS):
                        await send(provisional)
                        while chunk := spool.read(64 * 1024):
                            writer.write(chunk)
                            await writer.drain()
                        challenge = secrets.token_bytes(32)
                        writer.write(challenge)
                        await writer.drain()
                        if await reader.readexactly(len(challenge)) != challenge:
                            raise BrokerError("Invalid artifact acknowledgment")
                    confirmation = secrets.token_bytes(32)
                    identity = {key: provisional[key] for key in ("protocol", "job_id", "execution_incarnation", "source_commit", "image")}
                    async with asyncio.timeout(_CLEANUP_SECONDS):
                        await send({**identity, "status": "completed", "ack": challenge.hex(), "confirm": confirmation.hex()})
                        completion_sent = True
                        if await reader.readexactly(len(confirmation)) != confirmation or await reader.read(1):
                            raise BrokerError("Invalid completion acknowledgment")
                    return challenge.hex()

                disconnected = asyncio.create_task(reader.read(1))
                operation = asyncio.create_task(self._run(request, spool, pack, handoff))
                try:
                    done, _ = await asyncio.wait((operation, disconnected), return_when=asyncio.FIRST_COMPLETED)
                    if disconnected in done and not disconnected.cancelled():
                        return
                    result = await operation
                    if not completion_sent:
                        async with asyncio.timeout(_CLEANUP_SECONDS):
                            await send(result)
                finally:
                    for task in (operation, disconnected):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(operation, disconnected, return_exceptions=True)
        except (OSError, ValueError, BrokerError, TimeoutError, RecursionError, asyncio.IncompleteReadError, sqlite3.Error) as exc:
            logger.warning("OpenSandbox broker connection refused ({})", type(exc).__name__)
        finally:
            if admitted:
                self.busy = False
            writer.close()


async def _serve(settings: Settings, key: str, journal: LeaseJournal) -> None:
    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    async with httpx.AsyncClient(timeout=httpx.Timeout(12, read=20), trust_env=False, follow_redirects=False) as client:
        lifecycle = SandboxAPI(client, settings.api, key, settings.port_min, settings.port_max, advertised_host=settings.advertised_endpoint_host)
        broker = Broker(settings, client, lifecycle, journal)
        tasks: set[asyncio.Task[None]] = set()

        def accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.create_task(broker.connection(reader, writer))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(settings.socket_path))
            try:
                os.chown(settings.socket_path, -1, settings.socket_gid)
                settings.socket_path.chmod(0o660)
                service = await asyncio.start_unix_server(accepted, sock=listener, backlog=4)
                sweep = asyncio.create_task(broker.sweep())
                stop_task = asyncio.create_task(stop.wait())
                try:
                    done, _ = await asyncio.wait((sweep, stop_task), return_when=asyncio.FIRST_COMPLETED)
                    if sweep in done:
                        sweep.result()
                finally:
                    service.close()
                    outstanding = (*tasks, sweep, stop_task)
                    for task in outstanding:
                        task.cancel()
                    await asyncio.gather(*outstanding, return_exceptions=True)
                    await service.wait_closed()
            finally:
                settings.socket_path.unlink(missing_ok=True)


def _check_test_log_source(test_logs: tuple[str, ...], before: dict[str, FileIdentity]) -> None:
    for name in test_logs:
        if name in before or any(str(parent) in before for parent in PurePosixPath(name).parents) or any(path.startswith(name + "/") for path in before):
            raise BrokerError(f"Disposable test log overlaps pinned source: {name}")


def _validate_test_profile(settings: Settings) -> None:
    paths = (settings.test_case, *settings.test_args, *settings.test_protect)
    if settings.test_script:
        paths += (settings.test_script,)
    elif settings.test_args or settings.test_protect or settings.disposable_test_logs or settings.image_test_setup or settings.image_test_env or settings.server_test_files_only or settings.test_seconds != 45:
        raise ValueError("Configure --test-script to enable a prepared test profile")
    if any(not valid_path(path) or path.startswith("-") for path in paths):
        raise ValueError("Test profile paths must be safe relative files")
    if settings.test_script and any(not re.fullmatch(r"[A-Za-z0-9_./-]+", path) for path in paths):
        raise ValueError("Prepared test profiles require literal file paths")
    if len(set(paths)) != len(paths) or len(json.dumps(paths)) > 16384:
        raise ValueError("Duplicate or oversized test profile")
    logs = settings.disposable_test_logs
    if len(logs) > 16 or len(set(logs)) != len(logs) or any(not opensandbox_broker_payload.valid_test_log_path(name) for name in logs):
        raise ValueError("Disposable test logs require unique exact client/logs or server/logs test log paths")
    if len(settings.image_test_env) > 32 or len(set(settings.image_test_env)) != len(settings.image_test_env) or any(not opensandbox_broker_payload.valid_test_env_name(name) for name in settings.image_test_env):
        raise ValueError("Invalid image test environment names")
    if not 1 <= settings.test_seconds <= 180 or settings.test_seconds + 10 >= settings.job_seconds:
        raise ValueError("Test deadline must be bounded within the job lease")


def _settings() -> Settings:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", dest="socket_path", type=Path, required=True)
    parser.add_argument("--socket-gid", type=int, required=True)
    parser.add_argument("--worker-uid", type=int, required=True)
    parser.add_argument("--state-dir", dest="state", type=Path, required=True)
    parser.add_argument("--opensandbox-origin", dest="api", required=True)
    parser.add_argument("--api-key-file", dest="key_file", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--codex", type=Path, required=True)
    parser.add_argument("--codex-home", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--test-case", required=True)
    parser.add_argument("--test-script", default="")
    parser.add_argument("--test-arg", dest="test_args", action="append", default=[])
    parser.add_argument("--disposable-test-log", dest="disposable_test_logs", action="append", default=[])
    parser.add_argument("--test-protect", action="append", default=[])
    parser.add_argument("--test-seconds", type=int, default=45)
    parser.add_argument("--image-test-env", action="append", default=[])
    parser.add_argument("--image-test-setup", action="store_true")
    parser.add_argument("--server-test-files-only", action="store_true")
    parser.add_argument("--require-failing-baseline", action="store_true", help="Require exit 1 before editing for a deterministic canary.")
    parser.add_argument("--retain-codex-session", action="store_true", help="Enable private durable Codex state for this dedicated development fixture.")
    parser.add_argument("--repair-test-case", default="", help="Independent pinned acceptance case for the CI continuation.")
    parser.add_argument("--port-min", type=int, default=40000)
    parser.add_argument("--port-max", type=int, default=60000)
    parser.add_argument("--advertised-endpoint-host", default="localhost", help="Expected discovery host (localhost or exact IPv4 address). The broker connects only to 127.0.0.1.")
    parser.add_argument("--retain-failed-sandboxes", action="store_true", required=True, help="Acknowledge a dedicated pause-capable lifecycle endpoint with no automatic expiry")
    parser.add_argument("--job-seconds", type=int, default=_DEFAULT_JOB_SECONDS)
    options = vars(parser.parse_args())
    options.pop("retain_failed_sandboxes")
    for key in ("test_args", "test_protect", "image_test_env", "disposable_test_logs"):
        options[key] = tuple(options[key])
    settings = Settings(**options)
    if not all(path.is_absolute() for path in (settings.socket_path, settings.state, settings.key_file, settings.codex, settings.codex_home)):
        parser.error("Operator paths must be absolute")
    api = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", settings.api)
    if not api or not 0 < int(api[1]) < 65536 or settings.port_min <= int(api[1]) <= settings.port_max:
        parser.error("The lifecycle API must use a distinct numeric IPv4 loopback port")
    if not (1024 <= settings.port_min <= settings.port_max <= 65535 and _MIN_JOB_SECONDS <= settings.job_seconds <= _MAX_JOB_SECONDS and 0 < settings.worker_uid < 2**32 - 1 and 0 <= settings.socket_gid < 2**32 - 1):
        parser.error("Invalid job bounds, peer UID or socket GID")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./:_-]*@sha256:[0-9a-f]{64}", settings.image) or not re.fullmatch(r"[0-9a-f]{40}", settings.revision):
        parser.error("Use a digest-pinned image and exact fixture commit")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", settings.repository) or settings.issue < 1 or not re.fullmatch(r"[a-zA-Z0-9_.-]+", settings.model):
        parser.error("Invalid fixture repository, Issue or model")
    try:
        _validate_test_profile(settings)
        if settings.retain_codex_session:
            if settings.repair_test_case == settings.test_case:
                raise ValueError("Use distinct implementation and repair acceptance cases")
            _validate_test_profile(replace(settings, test_case=settings.repair_test_case))
        elif settings.repair_test_case:
            raise ValueError("Repair acceptance requires a durable session")
    except ValueError as exc:
        parser.error(str(exc))
    return settings


def main() -> None:
    settings = _settings()
    os.umask(0o077)
    try:
        owner = os.geteuid()
        if not opensandbox_development_worker() or owner in {0, settings.worker_uid}:
            raise BrokerError("Use a distinct non-root development broker UID")
        for path, permissions in ((settings.state, 0o077), (settings.codex_home, 0o077), (settings.socket_path.parent, 0o022)):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & permissions:
                raise BrokerError("Broker directories are not privately controlled")
        if os.path.lexists(settings.socket_path):
            raise BrokerError("Broker socket path is already occupied")
        with os.fdopen(os.open(settings.key_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding="utf-8") as key_stream:
            info = os.fstat(key_stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, owner} or info.st_mode & 0o077 or info.st_size > 4096:
                raise BrokerError("Lifecycle key file must be a restricted regular file")
            key = key_stream.read(4097).strip()
        if not key or not key.isascii() or any(ord(char) < 33 or ord(char) > 126 for char in key):
            raise BrokerError("Invalid lifecycle API key")
        with (settings.state / "broker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.lexists(settings.socket_path):
                raise BrokerError("Broker socket path became occupied")
            with TemporaryDirectory(dir=settings.state) as trusted:
                version = subprocess.check_output([str(settings.codex), "--version"], cwd=trusted, env={"PATH": "/usr/bin:/bin", "HOME": trusted}, stderr=subprocess.DEVNULL, timeout=5, text=True).strip()
            if version != CODEX_VERSION:
                raise BrokerError("Broker requires Codex CLI 0.179.0")
            identity = [settings.api, settings.image, settings.repository, settings.issue, settings.revision, settings.worker_uid]
            if settings.retain_codex_session:
                identity.extend(["durable-session", str(settings.codex_home), settings.model, settings.test_case, settings.repair_test_case])
            scope = json.dumps(identity)
            asyncio.run(_serve(settings, key, LeaseJournal(settings.state / "leases.sqlite", scope)))
    except (BrokerError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc) if isinstance(exc, BrokerError) else f"OpenSandbox broker startup or service failed ({type(exc).__name__})") from None


if __name__ == "__main__":
    main()
