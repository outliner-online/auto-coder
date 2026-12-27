"""Development Issue execution through an operator-owned OpenSandbox broker."""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import stat
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryFile
from typing import TYPE_CHECKING

from .opensandbox_broker_payload import CHANGE_COUNT_LIMIT, GIT_ENV, SOURCE_PACK_LIMIT, _git, tree_entries, valid_path
from .worktree_utils import DISPOSABLE_DIRECTORY_NAMES

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobRecord

OPENSANDBOX_PROVIDER = "codex-opensandbox"
_PROTOCOL = 2
_PROMPT_LIMIT = 256 * 1024
_REQUEST_LIMIT = 86 * 1024 * 1024
_RESULT_LIMIT = 8 * 1024 * 1024
_LEASE_SECONDS = 900
_CLEANUP_SECONDS = 30


class OpenSandboxIssueError(RuntimeError):
    """A bounded diagnostic safe to retain in the Issue job result."""


def opensandbox_issue_selected(repository: str, number: int) -> bool:
    return os.environ.get("AUTO_CODER_OPENSANDBOX_ISSUE") == f"{repository}#{number}"


def opensandbox_development_worker() -> bool:
    return "AUTO_CODER_CHANNEL" not in os.environ


@dataclass(frozen=True)
class _Broker:
    path: str
    uid: int
    image: str

    @classmethod
    def configured(cls) -> _Broker:
        path = os.environ.get("AUTO_CODER_OPENSANDBOX_SOCKET", "")
        uid = os.environ.get("AUTO_CODER_OPENSANDBOX_BROKER_UID", "")
        image = os.environ.get("AUTO_CODER_OPENSANDBOX_IMAGE", "")
        if not opensandbox_development_worker():
            raise OpenSandboxIssueError("OpenSandbox requires a development worker")
        if not Path(path).is_absolute() or not re.fullmatch(r"[0-9]{1,10}", uid) or int(uid) >= 2**32 - 1:
            raise OpenSandboxIssueError("OpenSandbox requires an absolute broker socket and an explicit broker UID")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./:_-]*@sha256:[0-9a-f]{64}", image):
            raise OpenSandboxIssueError("OpenSandbox requires a digest-pinned job image")
        return cls(path, int(uid), image)

    def execute(self, request: dict[str, object]) -> dict[str, object]:
        if not hasattr(socket, "SO_PEERCRED"):
            raise OpenSandboxIssueError("OpenSandbox requires Linux Unix-socket peer authentication")
        wire = json.dumps(request, separators=(",", ":")).encode()
        if len(wire) > _REQUEST_LIMIT:
            raise OpenSandboxIssueError("OpenSandbox invocation exceeds the allowed frame size")
        deadline = time.monotonic() + _LEASE_SECONDS + _CLEANUP_SECONDS
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(5)
                client.connect(self.path)
                credentials = struct.Struct("iII")
                _, uid, _ = credentials.unpack(client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
                if uid != self.uid:
                    raise OpenSandboxIssueError("OpenSandbox broker peer UID did not match configuration")
                client.settimeout(deadline - time.monotonic())
                client.sendall(struct.pack("!I", len(wire)))
                client.settimeout(max(deadline - time.monotonic(), 0))
                client.sendall(wire)
                (length,) = struct.unpack("!I", _receive(client, 4, deadline))
                if not 0 < length <= _RESULT_LIMIT:
                    raise OpenSandboxIssueError("OpenSandbox result exceeds the allowed frame size")
                result = json.loads(_receive(client, length, deadline).decode("utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            raise OpenSandboxIssueError("OpenSandbox broker unavailable or returned an unreadable result") from exc
        if not isinstance(result, dict):
            raise OpenSandboxIssueError("OpenSandbox returned an invalid result")
        return result


def _receive(client: socket.socket, length: int, deadline: float) -> bytearray:
    data = bytearray()
    while len(data) < length:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise OpenSandboxIssueError("OpenSandbox broker result deadline elapsed")
        client.settimeout(remaining)
        chunk = client.recv(min(length - len(data), 64 * 1024))
        if not chunk:
            raise OpenSandboxIssueError("OpenSandbox broker disconnected before returning a result")
        data.extend(chunk)
    return data


def _source_pack(job: LocalJobRecord, workspace: Path) -> str:
    """Pack the pinned commit and its tree explicitly, without traversing parents."""
    branch = f"refs/heads/{job.work_branch}"
    try:
        if _git(workspace, "rev-parse", "--verify", branch) != job.source_commit or _git(workspace, "rev-parse", "HEAD") != job.source_commit:
            raise OpenSandboxIssueError("OpenSandbox source disagrees with the verified Issue revision")
        tree = _git(workspace, "rev-parse", f"{job.source_commit}^{{tree}}")
        entries = tree_entries(workspace, job.source_commit)
        # Gitlinks identify commits in other repositories. Their identifiers
        # are retained in the parent tree, never fetched or packed as objects.
        objects = {job.source_commit, tree} | {oid for mode, oid in entries.values() if mode != "160000"}
        with TemporaryFile(dir=workspace.parent) as pack:
            subprocess.run(
                ["git", "pack-objects", "--stdout", "--window=0", "--no-reuse-delta"],
                cwd=workspace,
                input=("\n".join(sorted(objects)) + "\n").encode("ascii"),
                stdout=pack,
                stderr=subprocess.DEVNULL,
                env=GIT_ENV,
                check=True,
                timeout=60,
            )
            pack.seek(0, os.SEEK_END)
            if not 0 < pack.tell() <= SOURCE_PACK_LIMIT:
                raise OpenSandboxIssueError("OpenSandbox pinned source pack is empty or exceeds 64 MiB")
            pack.seek(0)
            return base64.b64encode(pack.read()).decode("ascii")
    except OpenSandboxIssueError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        raise OpenSandboxIssueError("Could not export the verified OpenSandbox source") from exc


@dataclass(frozen=True)
class _Change:
    path: Path
    data: bytes | None = None
    executable: bool = False
    new: bool = False


def _validate_change(workspace: Path, value: object) -> _Change:
    if not isinstance(value, dict) or not isinstance(name := value.get("path"), str):
        raise OpenSandboxIssueError("OpenSandbox returned an invalid file change")
    # Require canonical relative POSIX paths and protect Git metadata at any depth.
    parts = name.split("/")
    if not valid_path(name):
        raise OpenSandboxIssueError("OpenSandbox returned an unsafe file path")
    path = workspace / PurePosixPath(name)
    for parent in path.relative_to(workspace).parents:
        directory = workspace / parent
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise OpenSandboxIssueError("OpenSandbox result crosses an unsafe parent path")
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise OpenSandboxIssueError("OpenSandbox result targets an unsupported file type")
    new = not path.exists()
    if set(value) == {"path", "delete"} and value["delete"] is True and not new:
        return _Change(path)
    if set(value) != {"path", "data", "executable"} or not isinstance(value["data"], str) or type(value["executable"]) is not bool:
        raise OpenSandboxIssueError("OpenSandbox returned an invalid regular-file edit")
    try:
        data = base64.b64decode(value["data"], validate=True)
    except ValueError as exc:
        raise OpenSandboxIssueError("OpenSandbox returned invalid file data") from exc
    if new and DISPOSABLE_DIRECTORY_NAMES.intersection(parts):
        raise OpenSandboxIssueError("OpenSandbox result contains disposable files")
    executable = value["executable"]
    if not new:
        original = path.stat()
        if original.st_size == len(data) and bool(original.st_mode & stat.S_IXUSR) == executable and path.read_bytes() == data:
            raise OpenSandboxIssueError("OpenSandbox returned a file edit without changes")
    return _Change(path, data, executable, new)


def _import_changes(workspace: Path, raw: object) -> None:
    if not isinstance(raw, list) or not 0 < len(raw) <= CHANGE_COUNT_LIMIT:
        raise OpenSandboxIssueError("OpenSandbox result is empty or exceeds the file count limit")
    changes = [_validate_change(workspace, item) for item in raw]
    paths = {change.path for change in changes}
    if len(paths) != len(changes) or any(paths.intersection(path.parents) for path in paths):
        raise OpenSandboxIssueError("OpenSandbox result contains conflicting paths")
    for change in changes:
        if change.data is None:
            change.path.unlink()
        else:
            change.path.parent.mkdir(parents=True, exist_ok=True)
            change.path.write_bytes(change.data)
            change.path.chmod(0o755 if change.executable else 0o644)
    additions = b"".join(os.fsencode(change.path.relative_to(workspace)) + b"\0" for change in changes if change.new)
    if additions:
        ignored = subprocess.run(["git", "check-ignore", "--no-index", "-z", "--stdin"], cwd=workspace, input=additions, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        if ignored.returncode != 1:
            raise OpenSandboxIssueError("OpenSandbox result adds ignored or unverifiable files")


def invoke_opensandbox_issue(job: LocalJobRecord, workspace: Path, prompt: str) -> str:
    """Submit one isolated turn and import a cleaned-up, exact-source result."""
    broker = _Broker.configured()
    if len(prompt.encode()) > _PROMPT_LIMIT or not re.fullmatch("[0-9a-f]{40}", job.source_commit):
        raise OpenSandboxIssueError("OpenSandbox invocation has an oversized prompt or invalid source revision")
    identity = {
        "protocol": _PROTOCOL,
        "job_id": job.job_id,
        "execution_incarnation": job.execution_incarnation,
        "source_commit": job.source_commit,
        "image": broker.image,
    }
    result = broker.execute(
        {
            **identity,
            "repository": job.repository,
            "issue_number": job.target_number,
            "work_branch": job.work_branch,
            "lease_seconds": _LEASE_SECONDS,
            "prompt": prompt,
            "source_pack": _source_pack(job, workspace),
        }
    )
    if type(result.get("protocol")) is not int or any(result.get(key) != value for key, value in identity.items()):
        raise OpenSandboxIssueError("OpenSandbox result does not match the admitted job, source and image")
    if result.get("cleanup_confirmed") is not True:
        raise OpenSandboxIssueError("OpenSandbox broker did not confirm revocation and cleanup")
    uid = result.get("uid")
    if result.get("status") != "completed" or type(uid) is not int or not 0 < uid < 2**32 - 1:
        raise OpenSandboxIssueError("OpenSandbox job did not complete as a non-root user")
    if result.get("turn_completed") is not True:
        raise OpenSandboxIssueError("OpenSandbox returned no verified turn completion")
    try:
        _import_changes(workspace, result.get("changes"))
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise OpenSandboxIssueError("OpenSandbox result could not be imported safely") from exc
    return "ACTION_SUMMARY: Validated OpenSandbox implementation changes"
