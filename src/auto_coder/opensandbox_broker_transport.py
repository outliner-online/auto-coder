"""Bounded OpenSandbox 1.3.1 and Codex app-server transports for the fixture broker."""

from __future__ import annotations

import asyncio
import base64
import codecs
import json
import mmap
import os
import re
import signal
import socket
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryFile
from typing import AsyncIterator, Awaitable, BinaryIO, Callable, cast

import httpx

from .opensandbox_resources import ResourceProfile

EXECD_PORT = 44772
EXEC_SERVER_PORT = 8080
JOB_UID = 1000
_EXECD_READY_SECONDS = 15
_EXECUTOR_READY_SECONDS = 10


class BrokerError(RuntimeError):
    """A broker failure whose message contains no remote response or credentials."""


def codex_version(version: str) -> str:
    value = version.strip()
    if not re.fullmatch(r"codex-cli (?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", value):
        raise BrokerError("Expected an official stable Codex CLI version diagnostic")
    return value


def require_codex_options(help_text: str, *options: str) -> None:
    if not all(re.search(r"(?m)^\s*(?:-[A-Za-z],\s*)?" + re.escape(option) + r"(?:[ =]|$)", help_text) for option in options):
        raise BrokerError("Codex binary lacks required remote execution options")


def object_response(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise BrokerError("Expected a protocol object")
    return value


def sandbox_identity(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,79}", value):
        raise BrokerError("Invalid OpenSandbox resource identity")
    return value


class SandboxAPI:
    def __init__(self, client: httpx.AsyncClient, origin: str, key: str, port_min: int, port_max: int, *, advertised_host: str = "localhost") -> None:
        self.client = client
        self.root = origin + "/v1/sandboxes"
        self.headers = {"OPEN-SANDBOX-API-KEY": key}
        self.port_min = port_min
        self.port_max = port_max
        if advertised_host in {"localhost", "127.0.0.1"}:
            self.advertised_hosts = frozenset({"localhost", "127.0.0.1"})
        else:
            try:
                self.advertised_hosts = frozenset({str(IPv4Address(advertised_host))})
            except ValueError as exc:
                raise BrokerError("The advertised data-plane host must be localhost or an IPv4 address") from exc

    async def _json(self, method: str, suffix: str, status: int, *, payload: object = None, allow_absent: bool = False) -> dict[str, object]:
        async with self.client.stream(method, self.root + suffix, headers=self.headers, json=payload) as response:
            if allow_absent and response.status_code == 404:
                return {"_authenticated_absence": True}
            if response.status_code != status:
                raise BrokerError(f"Unexpected OpenSandbox HTTP status {response.status_code}")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 128 * 1024:
                    raise BrokerError("OpenSandbox lifecycle response exceeds its limit")
            return object_response(json.loads(data))

    async def require_auth(self) -> None:
        async with self.client.stream("GET", self.root + "?pageSize=1") as response:
            if response.status_code not in {401, 403}:
                raise BrokerError("OpenSandbox lifecycle endpoint must enforce authentication")

    async def create(self, image: str, label: str, verifier: str, ttl: int | None, resources: ResourceProfile) -> str:
        value = await self._json(
            "POST",
            "",
            202,
            payload={
                "image": {"uri": image},
                "entrypoint": ["/bin/sleep", "infinity"],
                "timeout": ttl,
                "resourceLimits": resources.limits,
                "metadata": {"autocoder-lease": label},
                "env": {"EXECD_ACCESS_TOKEN": "sha256:" + verifier},
            },
        )
        return sandbox_identity(value.get("id"))

    async def wait_ready(self, identifier: str, image: str, label: str) -> None:
        while True:
            value = await self._json("GET", "/" + identifier, 200)
            state = object_response(value.get("status")).get("state")
            if state == "Running":
                if value.get("id") != identifier or object_response(value.get("metadata")).get("autocoder-lease") != label or object_response(value.get("image")).get("uri") != image:
                    raise BrokerError("Running sandbox contradicts its admitted lease")
                return
            if state != "Pending":
                raise BrokerError("OpenSandbox did not reach Running")
            await asyncio.sleep(0.4)

    async def endpoint(self, identifier: str, port: int) -> str:
        if port not in {EXECD_PORT, EXEC_SERVER_PORT}:
            raise BrokerError("Unsupported OpenSandbox data-plane service")
        value = await self._json("GET", f"/{identifier}/endpoints/{port}?use_server_proxy=false", 200)
        endpoint = value.get("endpoint")
        path = "" if port == EXEC_SERVER_PORT else f"/proxy/{EXECD_PORT}"
        match = re.fullmatch(r"([a-z0-9.]+):([0-9]{1,5})" + re.escape(path), endpoint) if isinstance(endpoint, str) else None
        if match is None or match[1] not in self.advertised_hosts or not self.port_min <= int(match[2]) <= self.port_max:
            raise BrokerError("OpenSandbox did not return the allocated local data-plane endpoint")
        if value.get("headers") not in (None, {}):
            raise BrokerError("OpenSandbox endpoint unexpectedly requires ingress credentials")
        # Docker publishes the allocation on loopback even when discovery
        # advertises the configured bridge address.
        return f"127.0.0.1:{int(match[2])}{path}"

    async def find(self, label: str) -> str | None:
        result = await self._json("GET", f"?metadata=autocoder-lease%3D{label}&pageSize=2", 200)
        items = result.get("items")
        if not isinstance(items, list) or len(items) > 1 or object_response(result.get("pagination")).get("hasNextPage") is not False:
            raise BrokerError("Ambiguous sandbox lease discovery")
        if not items:
            return None
        item = object_response(items[0])
        if object_response(item.get("metadata")).get("autocoder-lease") != label:
            raise BrokerError("Sandbox lookup did not honor the lease filter")
        return sandbox_identity(item.get("id"))

    async def lease_state(self, identifier: str, image: str, label: str, *, allow_absent: bool = False) -> object:
        value = await self._json("GET", "/" + identifier, 200, allow_absent=allow_absent)
        if allow_absent and value == {"_authenticated_absence": True}:
            return None
        if value.get("id") != identifier or object_response(value.get("metadata")).get("autocoder-lease") != label or object_response(value.get("image")).get("uri") != image:
            raise BrokerError("Sandbox contradicts its retained lease identity")
        state = object_response(value.get("status")).get("state")
        if not isinstance(state, str):
            raise BrokerError("Sandbox state missing from lifecycle readback")
        return state

    async def resume(self, identifier: str, image: str, label: str) -> None:
        if await self.lease_state(identifier, image, label) != "Paused":
            raise BrokerError("Retained sandbox is not paused")
        async with self.client.stream("POST", f"{self.root}/{identifier}/resume", headers=self.headers) as response:
            if response.status_code != 202:
                raise BrokerError("OpenSandbox refused retained sandbox resume")
        while True:
            state = await self.lease_state(identifier, image, label)
            if state == "Running":
                return
            if state not in {"Paused", "Resuming"}:
                raise BrokerError("Retained sandbox did not resume")
            await asyncio.sleep(0.4)

    async def pause(self, identifier: str, image: str, label: str) -> None:
        state = await self.lease_state(identifier, image, label)
        while state in {"Pending", "Resuming"}:
            await asyncio.sleep(0.4)
            state = await self.lease_state(identifier, image, label)
        if state == "Running":
            async with self.client.stream("POST", f"{self.root}/{identifier}/pause", headers=self.headers) as response:
                if response.status_code not in {200, 202, 204}:
                    raise BrokerError("OpenSandbox refused diagnostic pause")
        while state in {"Running", "Pausing"}:
            await asyncio.sleep(0.4)
            state = await self.lease_state(identifier, image, label)
        if state != "Paused":
            raise BrokerError("OpenSandbox did not confirm diagnostic pause")

    async def remove(self, identifier: str) -> bool:
        url = self.root + "/" + identifier
        async with self.client.stream("DELETE", url, headers=self.headers) as removed:
            if removed.status_code not in (204, 404):
                raise BrokerError("OpenSandbox did not accept deletion")
            acknowledged = removed.status_code == 204
        async with self.client.stream("GET", url, headers=self.headers) as observed:
            if observed.status_code != 404:
                raise BrokerError("OpenSandbox sandbox is still present after deletion")
        return acknowledged


@dataclass(frozen=True)
class _CommandReceipt:
    output: str
    command_id: str | None


class Execd:
    """Only called over the discovered Execd mapping, with a per-job credential."""

    def __init__(self, client: httpx.AsyncClient, endpoint: str, token: str) -> None:
        self.client = client
        self.url = "http://" + endpoint
        self.headers = {"X-EXECD-ACCESS-TOKEN": token}

    async def require_auth(self) -> None:
        url = self.url + "/command/status/autocoder-auth-check"
        # The absent command probes an authenticated route without executing
        # anything. Docker may publish the port before Execd starts listening.
        try:
            async with asyncio.timeout(_EXECD_READY_SECONDS):
                status: int | None
                while True:
                    try:
                        async with self.client.stream("GET", url, headers=self.headers, timeout=2) as response:
                            status = response.status_code
                    except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError):
                        status = None
                    if status == 404:
                        break
                    if status not in {None, 502, 503, 504}:
                        raise BrokerError("Execd rejected its authenticated readiness probe")
                    await asyncio.sleep(0.2)
                async with self.client.stream("GET", url, timeout=2) as response:
                    if response.status_code != 401:
                        raise BrokerError("Execd does not enforce per-job authentication")
        except TimeoutError as exc:
            raise BrokerError("Execd did not become ready before its deadline") from exc

    async def upload_source(self, path: str, pack: BinaryIO) -> None:
        files: list[tuple[str, tuple[str, str | BinaryIO, str]]] = [("metadata", ("metadata.json", json.dumps({"path": path}), "application/json")), ("file", (path.rsplit("/", 1)[-1], pack, "application/octet-stream"))]
        url = self.url + f"/v1/filesystem/{JOB_UID}/{JOB_UID}/files/upload"
        async with self.client.stream("POST", url, headers=self.headers, files=files) as response:
            if response.status_code != 200:
                raise BrokerError("Execd did not accept the pinned source pack")

    async def command(self, argv: list[str], *, cwd: str = "/", uid: int = JOB_UID, limit: int = 16 * 1024, seconds: int = 60) -> str:
        receipt = await self._command(argv, cwd=cwd, uid=uid, background=False, limit=limit, seconds=seconds)
        return receipt.output

    async def snapshot(self, argv: list[str], consume: Callable[[str], None], *, uid: int) -> None:
        await self._command(argv, cwd="/", uid=uid, background=False, limit=128 * 1024, consume=consume)

    async def start_background(self, argv: list[str], *, cwd: str, seconds: int = 890) -> str | None:
        receipt = await self._command(argv, cwd=cwd, uid=JOB_UID, background=True, limit=16 * 1024, seconds=seconds)
        return receipt.command_id

    async def background_diagnosis(self, command_id: str | None) -> str:
        """Read one status for the admitted launch, retaining only its state and exit code."""
        if command_id is None or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", command_id):
            return "Execd supplied no usable launcher command ID"
        try:
            async with asyncio.timeout(2):
                async with self.client.stream("GET", self.url + "/command/status/" + command_id, headers=self.headers) as response:
                    if response.status_code != 200:
                        return f"Execd launcher status unavailable (HTTP {response.status_code})"
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > 16 * 1024:
                            return "Execd launcher status exceeded its limit"
                    status = object_response(json.loads(data))
        except (TimeoutError, httpx.HTTPError, ValueError, RecursionError, BrokerError):
            return "Execd launcher status unavailable"
        if status.get("id") != command_id or type(status.get("running")) is not bool:
            return "Execd launcher status could not be verified"
        if status["running"] is True:
            return "Execd reports the launcher is still running"
        exit_code = status.get("exit_code")
        if type(exit_code) is int and -255 <= exit_code <= 255:
            return f"Execd reports the launcher exited with status {exit_code}"
        return "Execd reports the launcher exited without a usable exit status"

    async def _command(self, argv: list[str], *, cwd: str, uid: int, background: bool, limit: int, consume: Callable[[str], None] | None = None, seconds: int = 60) -> _CommandReceipt:
        payload = {"argv": argv, "cwd": cwd, "uid": uid, "gid": uid, "background": background, "timeout": seconds * 1000}
        output: list[str] = []
        command_id: str | None = None
        async with self.client.stream("POST", self.url + "/command", headers=self.headers, json=payload, timeout=65 if background else seconds + 5) as response:
            if response.status_code != 200 or not response.headers.get("content-type", "").startswith("text/event-stream"):
                raise BrokerError("Execd command stream was refused")
            pending = bytearray()
            received = 0
            async for chunk in response.aiter_bytes(chunk_size=16384 if consume is not None else None):
                received += len(chunk)
                if (consume is None and received > limit) or len(pending) + len(chunk) > limit:
                    raise BrokerError("Execd command output exceeded its limit")
                pending.extend(chunk)
                while (newline := pending.find(b"\n")) != -1:
                    line = bytes(pending[:newline]).strip()
                    del pending[: newline + 1]
                    if not line or line.startswith((b":", b"event:", b"id:", b"retry:")):
                        continue
                    if line.startswith(b"data:"):
                        line = line[5:]
                    try:
                        event = object_response(json.loads(line.decode("utf-8")))
                    except ValueError:
                        raise BrokerError("Execd returned a malformed command event") from None
                    kind = event.get("type")
                    if not isinstance(kind, str):
                        raise BrokerError("Execd returned a command event without a type")
                    if kind == "error":
                        raise BrokerError("Execd did not complete the fixed command successfully")
                    if kind == "init" and background:
                        identifier = event.get("id", event.get("text"))
                        if isinstance(identifier, str):
                            command_id = identifier
                    if kind == "stdout":
                        stdout = event.get("text")
                        if not isinstance(stdout, str):
                            raise BrokerError("Execd returned invalid command output")
                        if consume is None:
                            output.append(stdout)
                        else:
                            consume(stdout)
                    if kind == "execution_complete":
                        exit_code = event.get("exit_code")
                        if (type(exit_code) is int and exit_code == 0) or (background and "exit_code" not in event):
                            return _CommandReceipt("".join(output), command_id)
                        raise BrokerError("Execd did not complete the fixed command successfully")
        raise BrokerError("Execd omitted its terminal command receipt")


async def require_executor_auth(client: httpx.AsyncClient, port: int, *, host: str = "127.0.0.1") -> None:
    headers = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode()}
    last_probe = "no HTTP response"
    try:
        async with asyncio.timeout(_EXECUTOR_READY_SECONDS):
            while True:
                try:
                    async with client.stream("GET", f"http://{host}:{port}/", headers=headers) as response:
                        if response.status_code not in {401, 403}:
                            raise BrokerError(f"Remote executor did not reject an unauthenticated connection (HTTP {response.status_code})")
                        return
                except (httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                    last_probe = type(exc).__name__
                    await asyncio.sleep(0.2)
                except httpx.HTTPError as exc:
                    raise BrokerError(f"Remote executor auth probe failed ({type(exc).__name__})") from None
    except TimeoutError:
        raise BrokerError(f"Remote executor startup timed out before an explicit auth rejection (last probe: {last_probe})") from None


@asynccontextmanager
async def executor_relay(port: int, *, host: str = "127.0.0.1", authorize: Callable[[], Awaitable[str]] | None = None) -> AsyncIterator[str]:
    """Relay a few short-lived connections to exactly one discovered loopback port."""
    sessions: set[asyncio.Task[None]] = set()
    connection_count = 0

    async def copy(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
        remaining = 64 * 1024 * 1024
        while data := await source.read(65536):
            remaining -= len(data)
            if remaining < 0:
                raise BrokerError("Executor relay exceeded its transfer limit")
            target.write(data)
            await target.drain()

    async def forward(source: asyncio.StreamReader, client: asyncio.StreamWriter) -> None:
        try:
            if authorize is not None and await authorize() != host:
                raise BrokerError("Executor relay admission changed")
            incoming, remote = await asyncio.open_connection(host, port)
            try:
                async with asyncio.TaskGroup() as group:
                    read = group.create_task(copy(incoming, client))
                    write = group.create_task(copy(source, remote))
                    _, pending = await asyncio.wait((read, write), return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
            finally:
                remote.transport.abort()
        except (OSError, BrokerError, ExceptionGroup):
            pass
        finally:
            client.transport.abort()

    def accepted(source: asyncio.StreamReader, client: asyncio.StreamWriter) -> None:
        nonlocal connection_count
        connection_count += 1
        if connection_count > 8:
            client.close()
            return
        task = asyncio.create_task(forward(source, client))
        sessions.add(task)
        task.add_done_callback(sessions.discard)

    listener = await asyncio.start_server(accepted, "127.0.0.1", 0, family=socket.AF_INET)
    try:
        yield f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}"
    finally:
        listener.close()
        active = tuple(sessions)
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        await listener.wait_closed()


def _public_redaction(bearer: str) -> re.Pattern[bytes]:
    pattern = rb"(?:bearer\s+\S+|(?:token|password|secret|api[_ -]?key)\s*[:=]\s*[^\s,]+|(?:sk-|gh[pousr]_)[A-Za-z0-9_-]+)"
    if bearer:
        pattern += b"|" + re.escape(bearer.encode())
    return re.compile(pattern, re.IGNORECASE)


def _redact_preserving_lines(match: re.Match[bytes]) -> bytes:
    # Match credentials across lines, but keep every splitlines() boundary
    # and mark the masked text on each affected line.
    return re.sub(r"[^\n\r\v\f\x1c-\x1e\x85\u2028\u2029]+", "[redacted]", match[0].decode()).encode()


def redact_public_output(message: str, bearer: str, *, preserve_lines: bool = False) -> str:
    replacement = _redact_preserving_lines if preserve_lines else b"[redacted]"
    return _public_redaction(bearer).sub(replacement, message.encode("utf-8", errors="replace")).decode()


def _emit_partial_public_output(spool: BinaryIO, bearer: str, emit: Callable[[str], None]) -> None:
    if not spool.tell():
        return
    spool.flush()
    decoder = codecs.getincrementaldecoder("utf-8")()

    def copy(data: mmap.mmap, start: int, end: int) -> None:
        for offset in range(start, end, 64 * 1024):
            text = decoder.decode(data[offset : min(offset + 64 * 1024, end)])
            if text:
                emit(text)

    with mmap.mmap(spool.fileno(), 0, access=mmap.ACCESS_READ) as data:
        start = 0
        for match in _public_redaction(bearer).finditer(data):
            copy(data, start, match.start())
            emit("[redacted]")
            start = match.end()
        copy(data, start, len(data))
    if tail := decoder.decode(b"", final=True):
        emit(tail)


class CodexTurn:
    """Single-controller stdio protocol with an explicitly selected remote executor."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, public_output: Callable[[str], None] | None = None, partial_output: BinaryIO | None = None) -> None:
        self.public_output = public_output
        self.partial_output = partial_output
        self.reader = reader
        self.writer = writer
        self.sequence = 0
        self.events = 0
        self.confirmed_model = ""
        self.on_started: Callable[[str], Awaitable[None]] | None = None
        self.thread_id = ""
        self.finished: dict[str, bool] = {}
        self.agent_messages: dict[str, str] = {}
        self.final_answer_turns: set[str] = set()

    async def send(self, value: dict[str, object]) -> None:
        self.writer.write(json.dumps(value).encode() + b"\n")
        await self.writer.drain()

    async def receive(self) -> dict[str, object]:
        self.events += 1
        data = await self.reader.readline()
        if not data or self.events > 20_000:
            raise BrokerError("Codex app-server closed or exceeded its event limit")
        return object_response(json.loads(data))

    def record(self, message: dict[str, object]) -> None:
        if "id" in message:
            raise BrokerError("Unexpected Codex server request or reply")
        if self.public_output and message.get("method") == "item/agentMessage/delta":
            params = message.get("params")
            if isinstance(params, dict) and self.thread_id and params.get("threadId") == self.thread_id and isinstance(params.get("delta"), str):
                if self.partial_output is not None:
                    self.partial_output.write(params["delta"].encode("utf-8", errors="replace"))
        if message.get("method") == "item/completed":
            params = message.get("params")
            if isinstance(params, dict) and self.thread_id and params.get("threadId") == self.thread_id:
                item = params.get("item")
                if isinstance(item, dict) and item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                    phase = item.get("phase")
                    if isinstance(turn_id := params.get("turnId"), str) and turn_id not in self.finished and phase != "commentary":
                        if phase == "final_answer":
                            self.final_answer_turns.add(turn_id)
                        if phase == "final_answer" or turn_id not in self.final_answer_turns:
                            self.agent_messages[turn_id] = item["text"]
                    if self.public_output:
                        self.public_output(item["text"])
                    if self.partial_output is not None:
                        self.partial_output.seek(0)
                        self.partial_output.truncate()
        if message.get("method") != "turn/completed":
            return
        params = object_response(message.get("params"))
        if params.get("threadId") != self.thread_id:
            return
        turn = object_response(params.get("turn"))
        self.finished[sandbox_identity(turn.get("id"))] = turn.get("status") == "completed" and turn.get("error") is None

    async def call(self, method: str, params: dict[str, object]) -> dict[str, object]:
        self.sequence += 1
        await self.send({"id": self.sequence, "method": method, "params": params})
        while True:
            message = await self.receive()
            if message.get("id") == self.sequence and "method" not in message:
                if "error" in message:
                    raise BrokerError(f"Codex refused {method}")
                return object_response(message.get("result"))
            self.record(message)

    async def attach_executor(self, cwd: str, endpoint: str, bearer: str) -> list[dict[str, str]]:
        await self.call("initialize", {"clientInfo": {"name": "autocoder-opensandbox", "version": "1"}, "capabilities": {"experimentalApi": True}})
        await self.send({"method": "initialized"})
        await self.call("environment/add", {"environmentId": "fixture", "execServerUrl": endpoint, "authBearerToken": bearer, "connectTimeoutMs": 15_000})
        info = await self.call("environment/info", {"environmentId": "fixture"})
        if info.get("cwd") != "file://" + cwd:
            raise BrokerError("Codex remote executor did not confirm the job workspace")
        return [{"environmentId": "fixture", "cwd": cwd}]

    async def implement(self, model: str, cwd: str, endpoint: str, bearer: str, prompt: str) -> str:
        environments = await self.attach_executor(cwd, endpoint, bearer)
        shell_env = {"inherit": "none", "set": {"PATH": "/usr/bin:/bin", "HOME": str(Path(cwd).parent / "home"), "TMPDIR": str(Path(cwd).parent / "tmp")}}
        thread = await self.call(
            "thread/start",
            {"model": model, "cwd": cwd, "environments": environments, "approvalPolicy": "never", "sandbox": "danger-full-access", "ephemeral": True, "config": {"shell_environment_policy": shell_env}},
        )
        if (thread.get("cwd"), thread.get("model"), thread.get("approvalPolicy")) != (cwd, model, "never"):
            raise BrokerError("Codex thread did not confirm the fixture execution policy")
        self.confirmed_model = cast(str, thread["model"])
        self.thread_id = sandbox_identity(object_response(thread.get("thread")).get("id"))
        turn_id = await self.complete_turn(environments, prompt)
        return self.agent_messages.get(turn_id, "")

    async def complete_turn(self, environments: list[dict[str, str]], prompt: str, *, previous_turn: str = "") -> str:
        result = await self.call("turn/start", {"threadId": self.thread_id, "environments": environments, "input": [{"type": "text", "text": prompt}]})
        turn = object_response(result.get("turn"))
        turn_id = sandbox_identity(turn.get("id"))
        if turn_id == previous_turn:
            raise BrokerError("Codex reused the prior turn identity")
        if self.on_started is not None and turn.get("status") == "inProgress" and turn.get("error") is None:
            await self.on_started(self.confirmed_model)
        while turn_id not in self.finished:
            self.record(await self.receive())
        if not self.finished[turn_id]:
            raise BrokerError("Codex did not complete the admitted implementation turn")
        return turn_id


async def run_codex(binary: Path, home: Path, working: str, model: str, cwd: str, endpoint: str, bearer: str, prompt: str, public_output: Callable[[str], None] | None = None, *, turn_factory: type[CodexTurn] | Callable[..., CodexTurn] | None = None) -> str:
    # Only the trusted app-server receives CODEX_HOME. Its commands are disabled
    # locally even if the remote environment becomes unavailable mid-turn.
    environment = {"PATH": "/usr/bin:/bin", "HOME": working, "CODEX_HOME": str(home), "CODEX_EXEC_SERVER_URL": "none"}
    process = await asyncio.create_subprocess_exec(
        str(binary),
        "-c",
        "features.apps=false",
        "-c",
        "features.plugins=false",
        "-c",
        "features.hooks=false",
        "-c",
        "mcp_servers={}",
        "app-server",
        "--listen",
        "stdio://",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=working,
        env=environment,
        limit=1024 * 1024,
        start_new_session=True,
    )
    assert process.stdout is not None and process.stdin is not None

    async def stop() -> None:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        async with asyncio.timeout(5):
            await process.communicate()

    partial = None
    partial_attempted = False
    try:
        if public_output is not None:
            partial = TemporaryFile(dir=working)
        factory = turn_factory or CodexTurn
        output = await factory(process.stdout, process.stdin, public_output, partial).implement(model, cwd, endpoint, bearer, prompt)
        await stop()
        if partial is not None and public_output is not None:
            partial_attempted = True
            _emit_partial_public_output(partial, bearer, public_output)
            partial.close()
    except BaseException:
        # Cleanup and partial recovery must not replace the triggering failure.
        with suppress(Exception, asyncio.CancelledError):
            await stop()
        if partial is not None and public_output is not None and not partial.closed:
            if not partial_attempted:
                with suppress(Exception):
                    _emit_partial_public_output(partial, bearer, public_output)
            with suppress(Exception):
                partial.close()
        raise
    return redact_public_output(output, bearer, preserve_lines=True)
