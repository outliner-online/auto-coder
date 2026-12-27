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
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import cast

import httpx
from loguru import logger

from . import opensandbox_broker_payload
from .opensandbox_broker_payload import CHANGE_BYTES_LIMIT, CHANGE_COUNT_LIMIT, METADATA_LIMIT, REGULAR_MODES, SOURCE_PACK_LIMIT, TREE_BYTES_LIMIT, TREE_ENTRIES_LIMIT, TREE_LEAF_MODES, valid_path
from .opensandbox_broker_transport import CODEX_VERSION, EXEC_SERVER_PORT, EXECD_PORT, JOB_UID, BrokerError, Execd, SandboxAPI, executor_relay, object_response, require_executor_auth, run_codex
from .opensandbox_issue import _LEASE_SECONDS, _PROMPT_LIMIT, _PROTOCOL, _REQUEST_LIMIT, _RESULT_LIMIT, opensandbox_development_worker
from .worktree_utils import DISPOSABLE_DIRECTORY_NAMES

_PAYLOAD_ARGUMENT_LIMIT = 64 * 1024
_PAYLOAD_OUTPUT_LIMIT = METADATA_LIMIT + 1024 * 1024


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


@dataclass(frozen=True)
class FixtureRequest:
    job_id: str
    incarnation: str
    prompt: str
    pack: bytes

    @classmethod
    def parse(cls, value: dict[str, object], settings: Settings) -> FixtureRequest:
        expected = {"protocol", "job_id", "execution_incarnation", "source_commit", "image", "repository", "issue_number", "work_branch", "lease_seconds", "prompt", "source_pack"}
        if set(value) != expected or type(value["protocol"]) is not int or value["protocol"] != _PROTOCOL or type(value["lease_seconds"]) is not int or value["lease_seconds"] != _LEASE_SECONDS:
            raise BrokerError("Unsupported fixture request protocol")
        if (value["image"], value["repository"], value["issue_number"], value["source_commit"]) != (settings.image, settings.repository, settings.issue, settings.revision) or type(value["issue_number"]) is not int:
            raise BrokerError("Request does not match the permitted fixture")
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
        encoded = value["source_pack"]
        if not isinstance(encoded, str) or len(encoded) > 4 * ((SOURCE_PACK_LIMIT + 2) // 3):
            raise BrokerError("Invalid pinned source pack")
        pack = base64.b64decode(encoded, validate=True)
        if not 0 < len(pack) <= SOURCE_PACK_LIMIT:
            raise BrokerError("Invalid fixture source size")
        return cls(job_id, incarnation, prompt, pack)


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
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS single_active ON leases(active) WHERE active = 1")

    def claim(self, job: FixtureRequest, ttl: int) -> Lease:
        lease = Lease(secrets.token_hex(16), time.time() + ttl + 60)
        try:
            with sqlite3.connect(self.path) as db:
                db.execute("INSERT INTO leases(job, incarnation, label, recover_until) VALUES (?, ?, ?, ?)", (job.job_id, job.incarnation, lease.label, lease.recover_until))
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

    def retire(self, lease: Lease) -> None:
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE leases SET active=0 WHERE label=?", (lease.label,))


@dataclass(frozen=True)
class FileIdentity:
    mode: str
    size: int
    digest: str


def _decode_snapshot(output: str) -> dict[str, FileIdentity]:
    records = object_response(json.loads("".join(output.splitlines())))
    if len(records) > TREE_ENTRIES_LIMIT:
        raise BrokerError("Sandbox snapshot exceeds its entry budget")
    files: dict[str, FileIdentity] = {}
    total = 0
    for name, record in records.items():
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
        total += size
        if total > TREE_BYTES_LIMIT:
            raise BrokerError("Sandbox snapshot exceeded its scan byte budget")
        files[name] = FileIdentity(mode, size, digest)
    if any(str(parent) in files for name in files for parent in PurePosixPath(name).parents):
        raise BrokerError("Sandbox snapshot contains overlapping paths")
    return files


def _changes(before: dict[str, FileIdentity], after: dict[str, FileIdentity]) -> dict[str, FileIdentity | None]:
    result: dict[str, FileIdentity | None] = {}
    total = 0
    for name in sorted(before.keys() | after.keys()):
        original = before.get(name)
        entry = after.get(name)
        if original == entry:
            continue
        if (original and original.mode not in REGULAR_MODES) or (entry and entry.mode not in REGULAR_MODES):
            raise BrokerError("Sandbox changed a symlink or submodule path")
        total += entry.size if entry else 0
        result[name] = entry
    if not 0 < len(result) <= CHANGE_COUNT_LIMIT or total > CHANGE_BYTES_LIMIT:
        raise BrokerError("Sandbox result has no bounded file changes")
    if any(str(parent) in result for name in result for parent in PurePosixPath(name).parents):
        raise BrokerError("Sandbox changes overlap an edited parent path")
    return result


async def _read_changes(execd: Execd, command: list[str], changes: dict[str, FileIdentity | None]) -> list[dict[str, object]]:
    """Retrieve only changed bytes and verify them against the quiesced metadata."""
    batches: list[list[str]] = []
    batch: list[str] = []
    size = 2
    for name, entry in changes.items():
        if entry is None:
            continue
        encoded_size = len(json.dumps(name)) + 2
        if size + encoded_size > _PAYLOAD_ARGUMENT_LIMIT:
            batches.append(batch)
            batch, size = [], 2
        batch.append(name)
        size += encoded_size
    if batch:
        batches.append(batch)
    transferred: dict[str, object] = {}
    for names in batches:
        output = await execd.command([*command, json.dumps(names)], uid=0, limit=_PAYLOAD_OUTPUT_LIMIT)
        contents = object_response(json.loads("".join(output.splitlines())))
        if contents.keys() != set(names):
            raise BrokerError("Sandbox sparse result paths differ from the verified metadata")
        transferred.update(contents)
    result: list[dict[str, object]] = []
    for name, entry in changes.items():
        if entry is None:
            result.append({"path": name, "delete": True})
            continue
        data = transferred[name]
        if not isinstance(data, str) or len(data) > 4 * ((entry.size + 2) // 3):
            raise BrokerError("Sandbox sparse result exceeds the verified file size")
        decoded = base64.b64decode(data, validate=True)
        if len(decoded) != entry.size or hashlib.sha256(decoded).hexdigest() != entry.digest:
            raise BrokerError("Sandbox sparse result disagrees with the verified file digest")
        result.append({"path": name, "data": data, "executable": entry.mode == "100755"})
    if len(json.dumps(result).encode()) > _RESULT_LIMIT - 4096:
        raise BrokerError("Sandbox sparse result exceeds the response frame budget")
    return result


class Broker:
    def __init__(self, settings: Settings, client: httpx.AsyncClient, lifecycle: SandboxAPI, journal: LeaseJournal) -> None:
        self.settings = settings
        self.client = client
        self.lifecycle = lifecycle
        self.journal = journal
        self.busy = False
        self.operation = asyncio.Lock()
        self.payload = Path(opensandbox_broker_payload.__file__).read_text(encoding="utf-8")

    async def _cleanup(self, lease: Lease) -> bool:
        if not lease.sandbox_id:
            identifier = await self.lifecycle.find(lease.label)
            if not identifier:
                if time.time() >= lease.recover_until:
                    self.journal.retire(lease)
                return False
            lease = self.journal.bind(lease, identifier)
        acknowledged = await self.lifecycle.remove(lease.sandbox_id)
        self.journal.retire(lease)
        logger.info("OpenSandbox fixture lease {} removed sandbox {} (delete receipt: {})", lease.label, lease.sandbox_id, acknowledged)
        return acknowledged

    async def sweep(self) -> None:
        while True:
            async with self.operation:
                lease = self.journal.active()
                if lease:
                    await self._try_cleanup(lease)
            await asyncio.sleep(5)

    async def _try_cleanup(self, lease: Lease) -> bool:
        try:
            async with asyncio.timeout(25):
                return await self._cleanup(lease)
        except (httpx.HTTPError, BrokerError, ValueError, TimeoutError) as exc:
            logger.warning("OpenSandbox cleanup pending for lease {} ({})", lease.label, type(exc).__name__)
            return False

    async def _run(self, request: FixtureRequest) -> dict[str, object]:
        async with self.operation:
            settings = self.settings
            ttl = settings.job_seconds + 30
            lease = self.journal.claim(request, ttl)
            create_entered = False
            complete = False
            changes: list[dict[str, object]] = []
            try:
                async with asyncio.timeout(settings.job_seconds):
                    await self.lifecycle.require_auth()
                    token = secrets.token_urlsafe(32)
                    verifier = hashlib.sha256(token.encode()).hexdigest()
                    create_entered = True
                    identifier = await self.lifecycle.create(settings.image, lease.label, verifier, ttl)
                    lease = self.journal.bind(lease, identifier)
                    await self.lifecycle.wait_ready(identifier, settings.image, lease.label)
                    command_endpoint = await self.lifecycle.endpoint(identifier, EXECD_PORT)
                    allocated = await self.lifecycle.endpoint(identifier, EXEC_SERVER_PORT)
                    if command_endpoint.split("/")[0] == allocated:
                        raise BrokerError("OpenSandbox returned overlapping data-plane allocations")
                    execd = Execd(self.client, command_endpoint, token)
                    await execd.require_auth()
                    changes = await self._implement(execd, int(allocated.split(":")[1]), request, lease)
                    complete = True
            except (BrokerError, httpx.HTTPError, OSError, ValueError, RecursionError, TimeoutError) as exc:
                logger.warning("OpenSandbox execution failed for lease {} ({})", lease.label, str(exc) if isinstance(exc, BrokerError) else type(exc).__name__)
            finally:
                # This uses the independent trusted API, including after a lost
                # create response. An unconfirmed result stays journaled for sweep.
                cleaned = False
                if create_entered:
                    cleaned = await self._try_cleanup(lease)
                else:
                    self.journal.retire(lease)
            return {
                "protocol": _PROTOCOL,
                "job_id": request.job_id,
                "execution_incarnation": request.incarnation,
                "source_commit": settings.revision,
                "image": settings.image,
                "uid": JOB_UID if complete else None,
                "status": "completed" if complete and cleaned else "failed",
                "cleanup_confirmed": cleaned,
                "changes": changes if complete and cleaned else [],
                "turn_completed": complete and cleaned,
            }

    async def _implement(self, execd: Execd, port: int, request: FixtureRequest, lease: Lease) -> list[dict[str, object]]:
        root = f"/tmp/ac-{lease.label}"
        cwd = root + "/checkout"
        revision = self.settings.revision
        disposable = json.dumps(sorted(DISPOSABLE_DIRECTORY_NAMES))
        clean = ["/usr/bin/env", "-i", "PATH=/usr/bin:/bin"]
        non_root = [*clean, "/usr/bin/setpriv", "--no-new-privs"]
        python = ["/usr/bin/python3", "-I", "-S", "-c", self.payload]
        fixed = [*non_root, *python]
        await execd.command([*fixed, "init", root, revision, ""])
        await execd.upload_source(root + "/source.pack", request.pack)
        before = _decode_snapshot(await execd.command([*fixed, "prepare", root, revision, disposable], limit=_PAYLOAD_OUTPUT_LIMIT))
        harness = {"scripts/test.sh", self.settings.test_case}
        if any(name not in before or before[name].mode not in REGULAR_MODES for name in harness):
            raise BrokerError("Pinned checkout has no regular configured test harness")
        version = await execd.command([*non_root, "/usr/local/bin/codex", "--version"])
        if version.strip() != CODEX_VERSION:
            raise BrokerError("Sandbox image requires Codex CLI 0.179.0")
        test = [*fixed, "test", root, revision, self.settings.test_case]
        guard = [*clean, *python]
        tracked_disposable = [name for name in before if DISPOSABLE_DIRECTORY_NAMES.intersection(PurePosixPath(name).parts)]
        gitlinks = [name for name, entry in before.items() if entry.mode == "160000"]
        scan_policy = json.dumps([sorted(DISPOSABLE_DIRECTORY_NAMES), tracked_disposable, gitlinks])
        if len(scan_policy) > _PAYLOAD_ARGUMENT_LIMIT:
            raise BrokerError("Pinned disposable paths or submodule placeholders exceed the scan policy budget")
        collect = [*guard, "collect", root, revision, scan_policy]
        if self.settings.require_failing_baseline:
            if (await execd.command(test)).strip() != "1":
                raise BrokerError("Fixture baseline did not produce the expected failing test exit")
            if _decode_snapshot(await execd.command(collect, uid=0, limit=_PAYLOAD_OUTPUT_LIMIT)) != before:
                raise BrokerError("Fixture baseline test modified the source snapshot")
        # Native Codex rejects helper setup under the system temp directory.
        # This new home contains no login or configuration from the image.
        executor_home = f"/home/node/.autocoder-{lease.label}"
        try:
            await execd.command([*fixed, "executor-home", root, revision, executor_home])
        except BrokerError as exc:
            raise BrokerError("Could not prepare the private executor home under /home/node as UID 1000") from exc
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
            )
        except (httpx.HTTPError, BrokerError) as exc:
            raise BrokerError("Execd did not acknowledge the authenticated executor launch") from exc
        try:
            await require_executor_auth(self.client, port)
        except BrokerError as exc:
            diagnosis = await execd.background_diagnosis(command_id)
            raise BrokerError(f"{exc}. {diagnosis}") from None
        logger.info("OpenSandbox lease {} verified fixture revision {} as UID {}", lease.label, revision, JOB_UID)
        async with executor_relay(port) as endpoint:
            with TemporaryDirectory(dir=self.settings.state) as trusted:
                await run_codex(self.settings.codex, self.settings.codex_home, trusted, self.settings.model, cwd, endpoint, bearer, request.prompt)
        # Collection first removes every job UID writer. The fixed payload drops
        # its own privileges before opening any model-writable path.
        changed = _decode_snapshot(await execd.command(collect, uid=0, limit=_PAYLOAD_OUTPUT_LIMIT))
        if any(changed.get(path) != before[path] for path in harness):
            raise BrokerError("Codex changed the configured test harness")
        delta = _changes(before, changed)
        if (await execd.command(test)).strip() != "0":
            raise BrokerError("Configured acceptance test did not pass after implementation")
        after = _decode_snapshot(await execd.command(collect, uid=0, limit=_PAYLOAD_OUTPUT_LIMIT))
        if after != changed:
            raise BrokerError("Configured acceptance test modified the result snapshot")
        logger.info("OpenSandbox lease {} verified acceptance test exit 0 (required failing baseline: {})", lease.label, self.settings.require_failing_baseline)
        return await _read_changes(execd, [*guard, "read-changes", root, revision], delta)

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
                request = FixtureRequest.parse(object_response(json.loads((await reader.readexactly(length)).decode("utf-8"))), self.settings)
            operation = asyncio.create_task(self._run(request))
            disconnected = asyncio.create_task(reader.read(1))
            try:
                done, _ = await asyncio.wait((operation, disconnected), return_when=asyncio.FIRST_COMPLETED)
                if disconnected in done:
                    return
                payload = json.dumps(operation.result()).encode()
                if len(payload) <= _RESULT_LIMIT:
                    async with asyncio.timeout(5):
                        writer.write(struct.pack("!I", len(payload)) + payload)
                        await writer.drain()
            finally:
                for task in (operation, disconnected):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(operation, disconnected, return_exceptions=True)
        except (OSError, ValueError, BrokerError, TimeoutError, RecursionError, asyncio.IncompleteReadError) as exc:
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
    parser.add_argument("--require-failing-baseline", action="store_true", help="Require exit 1 before editing for a deterministic canary.")
    parser.add_argument("--port-min", type=int, default=40000)
    parser.add_argument("--port-max", type=int, default=60000)
    parser.add_argument("--advertised-endpoint-host", default="localhost", help="Expected discovery host (localhost or exact IPv4 address). The broker connects only to 127.0.0.1.")
    parser.add_argument("--job-seconds", type=int, default=600)
    settings = Settings(**vars(parser.parse_args()))
    if not all(path.is_absolute() for path in (settings.socket_path, settings.state, settings.key_file, settings.codex, settings.codex_home)):
        parser.error("Operator paths must be absolute")
    api = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", settings.api)
    if not api or not 0 < int(api[1]) < 65536 or settings.port_min <= int(api[1]) <= settings.port_max:
        parser.error("The lifecycle API must use a distinct numeric IPv4 loopback port")
    if not (1024 <= settings.port_min <= settings.port_max <= 65535 and 60 <= settings.job_seconds <= 840 and 0 < settings.worker_uid < 2**32 - 1 and 0 <= settings.socket_gid < 2**32 - 1):
        parser.error("Invalid job bounds, peer UID or socket GID")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./:_-]*@sha256:[0-9a-f]{64}", settings.image) or not re.fullmatch(r"[0-9a-f]{40}", settings.revision):
        parser.error("Use a digest-pinned image and exact fixture commit")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", settings.repository) or settings.issue < 1 or not re.fullmatch(r"[a-zA-Z0-9_.-]+", settings.model):
        parser.error("Invalid fixture repository, Issue or model")
    if not valid_path(settings.test_case) or settings.test_case.startswith("-"):
        parser.error("The test case must be a safe relative file path")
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
            scope = json.dumps([settings.api, settings.image, settings.repository, settings.issue, settings.revision, settings.worker_uid])
            asyncio.run(_serve(settings, key, LeaseJournal(settings.state / "leases.sqlite", scope)))
    except (BrokerError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc) if isinstance(exc, BrokerError) else f"OpenSandbox broker startup or service failed ({type(exc).__name__})") from None


if __name__ == "__main__":
    main()
