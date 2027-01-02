"""Development Issue execution through an operator-owned OpenSandbox broker."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sqlite3
import stat
import struct
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, TemporaryFile
from typing import TYPE_CHECKING, BinaryIO, Callable

from .cli_event_stream import is_action_summary
from .llm_backend_config import OPENSANDBOX_PROVIDER
from .opensandbox_broker_payload import GIT_ENV, _git, _git_records, tree_entries, valid_path, verify_successor
from .opensandbox_session_binding import Admission, PRSessionPublication, RepairPublication, RepairSource, SessionPublication, admission_digest
from .worktree_utils import DISPOSABLE_DIRECTORY_NAMES

if TYPE_CHECKING:
    from .issue_dispatch import DispatchResult
    from .local_job_handoff import LocalJobRecord, LocalJobStore

# Only used to interpret manifests checkpointed before terminal output was retained.
OPENSANDBOX_DURABLE_OUTPUT = "ACTION_SUMMARY: Validated durable OpenSandbox implementation changes"
_PROTOCOL = 6
_PROMPT_LIMIT = 256 * 1024
_REQUEST_LIMIT = 6 * _PROMPT_LIMIT + 32 * 1024
_RESULT_HEADER_LIMIT = 32 * 1024
# An app-server event can be up to 1 MiB before public-output redaction.
_PROVISIONAL_HEADER_LIMIT = 3 * 1024 * 1024 + _RESULT_HEADER_LIMIT
_DEFAULT_JOB_SECONDS = 7200
_MIN_JOB_SECONDS = 60
_MAX_JOB_SECONDS = 7200
_HANDOFF_MARGIN_SECONDS = 60


def _handoff_seconds(job_seconds: int) -> int:
    return job_seconds + _HANDOFF_MARGIN_SECONDS


def _worker_handoff_seconds() -> int:
    raw = os.environ.get("AUTO_CODER_OPENSANDBOX_JOB_SECONDS")
    if raw is None:
        return _handoff_seconds(_DEFAULT_JOB_SECONDS)
    if not re.fullmatch(r"[0-9]{2,4}", raw) or not _MIN_JOB_SECONDS <= int(raw) <= _MAX_JOB_SECONDS:
        raise OpenSandboxIssueError("Custom OpenSandbox lease requires bounded job seconds")
    return _handoff_seconds(int(raw))


_CLEANUP_SECONDS = 30


class OpenSandboxIssueError(RuntimeError):
    """A bounded diagnostic safe to retain in the Issue job result."""


class _OpenSandboxReadInterrupted(OpenSandboxIssueError):
    """The response stream ended before delivering its next frame."""


class OpenSandboxStartRefused(OpenSandboxIssueError):
    """An authenticated refusal before the turn, with an optional pending pause."""

    def __init__(self, message: str, *, pending_pause_digest: str = "") -> None:
        super().__init__(message)
        self.pending_pause_digest = pending_pause_digest


START_REFUSAL = "OpenSandbox provider refused thread startup before entering a turn"


def start_refusal_frame(identity: dict[str, object], *, paused: bool = True) -> dict[str, object]:
    return {**identity, "status": "failed", "cleanup_confirmed": paused, "uid": None, "turn_completed": False, "reason": "provider_refused"}


@dataclass(frozen=True)
class OpenSandboxResult:
    output: str
    durable_session: bool


def _allows_empty_delta(output: str, *, is_repair: bool, allow_empty_repair: bool = False) -> bool:
    return allow_empty_repair or output.strip() == "CANNOT_FIX" or (not is_repair and is_action_summary(output))


def require_job_route(job: LocalJobRecord) -> None:
    if job.opensandbox_route and job.opensandbox_route != _Broker.configured().route(job.repository):
        raise OpenSandboxIssueError("OpenSandbox assignment lost its admitted broker route")


def opensandbox_development_worker() -> bool:
    return "AUTO_CODER_CHANNEL" not in os.environ


def retained_issue_handoff(job: LocalJobRecord) -> DispatchResult | None:
    """Read the exact recorded provider without relying on the current alias."""
    from .issue_dispatch import IssueAttemptIdentity, IssueDispatchGuard

    owner, repository = job.repository.split("/", 1)
    identity = IssueAttemptIdentity(owner, repository, job.target_number, job.upstream_attempt)
    dispatch = IssueDispatchGuard().inspect_local_job_authority(identity)
    if not dispatch or dispatch.identity != identity or not dispatch.provider or dispatch.admitted or (dispatch.backend_name, dispatch.claim_incarnation) != (job.backend_name, job.upstream_incarnation) or dispatch.provider_reference not in {"", job.job_id}:
        return None
    return dispatch


def opensandbox_issue_owner(job: LocalJobRecord) -> bool:
    dispatch = retained_issue_handoff(job)
    return bool(dispatch and dispatch.provider == OPENSANDBOX_PROVIDER)


def opensandbox_conflict_blocked(repository: str, number: int, store: LocalJobStore | None = None) -> bool:
    """Veto replacement editors independently of current selection. Never authorize a resume."""
    from .issue_job_finalizer import IssueJobFinalizer
    from .issue_publication_recovery import is_local_job_publication_key
    from .local_job_handoff import LocalJobStore, LocalJobStoreUnavailable, default_local_job_db_path
    from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose

    try:
        if store is None and default_local_job_db_path().is_file():
            store = LocalJobStore()
        owners = store.issue_publications(repository, number) if store is not None else ()
        if any(owner.opensandbox_route or owner.backend_name == OPENSANDBOX_PROVIDER for owner in owners):
            return True
        handoffs = {owner.job_id: retained_issue_handoff(owner) for owner in owners}
        if any(dispatch and dispatch.provider == OPENSANDBOX_PROVIDER for dispatch in handoffs.values()):
            return True

        # A local product role can outlast the job or its provider evidence.
        ledger = IssueJobFinalizer.publication_ledger(repository, store) if store is not None else WorkflowPrBindingRepository(repository)
        located = ledger.get_by_pr(number)
        if located.disposition in (WorkflowBindingDisposition.UNAVAILABLE, WorkflowBindingDisposition.CONFLICT):
            return True
        role = located.binding
        return bool(role and role.purpose == WorkflowPrPurpose.IMPLEMENTATION.value and is_local_job_publication_key(role.publication_attempt) and handoffs.get(role.publication_attempt) is None)
    except (LocalJobStoreUnavailable, OSError, sqlite3.Error, ValueError):
        return True


@dataclass(frozen=True)
class BrokerIssueScope:
    eligible: bool
    continuous: bool = False


def issue_scope_response(header: dict[str, object], repository: str, number: int | None, image: str) -> dict[str, object] | None:
    """Answer only the requester's target query using existing broker pins."""
    scope = header.get("issue_scope")
    if set(header) != {"protocol", "issue_scope"} or type(header["protocol"]) is not int or header["protocol"] != _PROTOCOL or not isinstance(scope, dict):
        return None
    if set(scope) != {"repository", "issue_number", "image"} or type(scope["issue_number"]) is not int or scope["issue_number"] < 1 or not isinstance(scope["repository"], str) or not isinstance(scope["image"], str):
        return None
    eligible = (scope["repository"], scope["image"]) == (repository, image) and (number is None or scope["issue_number"] == number)
    return {**header, "eligible": eligible, "continuous": number is None}


def broker_issue_scope(repository: str, number: int) -> tuple[BrokerIssueScope | None, str]:
    """Read scope before offering work and record the exact continuous route."""
    broker = _Broker.configured()
    _worker_handoff_seconds()
    try:
        scope = broker.issue_eligible(repository, number)
    except OpenSandboxIssueError:
        scope = None
    return scope, broker.route(repository) if scope and scope.continuous else ""


@dataclass(frozen=True)
class _Broker:
    path: str
    uid: int
    image: str

    def route(self, repository: str) -> str:
        return hashlib.sha256(json.dumps([repository, self.path, self.uid, self.image]).encode()).hexdigest()

    def require_peer(self, client: socket.socket) -> None:
        if not hasattr(socket, "SO_PEERCRED"):
            raise OpenSandboxIssueError("OpenSandbox requires Linux Unix-socket peer authentication")
        credentials = struct.Struct("iII")
        _, uid, _ = credentials.unpack(client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
        if uid != self.uid:
            raise OpenSandboxIssueError("OpenSandbox broker peer UID did not match configuration")

    def bind_session(self, publication: SessionPublication) -> None:
        self._publication_request("bind_session", asdict(publication))

    def record_repair_publication(self, receipt: RepairPublication) -> None:
        self._publication_request("repair_publication", asdict(receipt))

    def record_clean_merge_publication(self, receipt: RepairPublication) -> None:
        self._publication_request("clean_merge_publication", asdict(receipt))

    def authorize_merge_cleanup(self, proof: dict[str, object]) -> None:
        self._publication_request("merge_cleanup", proof)

    def confirm_start_refusal(self, job: LocalJobRecord, digest: str) -> bool:
        identity = {"protocol": _PROTOCOL, "image": self.image, "job_id": job.job_id, "execution_incarnation": job.execution_incarnation, "source_commit": job.source_commit, "admission_digest": digest}
        return self._read_start_refusal(start_refusal_frame(identity)) is True

    def _read_start_refusal(self, receipt: dict[str, object]) -> bool | None:
        request = {"protocol": _PROTOCOL, "repair_retention": receipt}
        response = self._control(request, timeout=_CLEANUP_SECONDS)
        if response == request:
            return True
        if response == {**request, "repair_retention": start_refusal_frame(receipt, paused=False)}:
            return False
        return None

    def _publication_request(self, operation: str, payload: dict[str, object]) -> None:
        request = {"protocol": _PROTOCOL, operation: payload}
        if self._control(request) != request:
            raise OpenSandboxIssueError("OpenSandbox refused the exact publication binding")

    def _control(self, request: dict[str, object], timeout: float = 10) -> object:
        wire = json.dumps(request, separators=(",", ":")).encode()
        deadline = time.monotonic() + timeout
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(min(5, timeout))
                client.connect(self.path)
                self.require_peer(client)
                client.sendall(struct.pack("!I", len(wire)) + wire)
                (length,) = struct.unpack("!I", _receive(client, 4, deadline))
                if not 0 < length <= _RESULT_HEADER_LIMIT:
                    raise OpenSandboxIssueError("Invalid OpenSandbox control response")
                return json.loads(_receive(client, length, deadline), object_pairs_hook=_unique_object)
        except (OSError, ValueError, RecursionError) as exc:
            raise OpenSandboxIssueError("OpenSandbox broker control unavailable") from exc

    def issue_eligible(self, repository: str, number: int) -> BrokerIssueScope | None:
        request = {"protocol": _PROTOCOL, "issue_scope": {"repository": repository, "issue_number": number, "image": self.image}}
        response = self._control(request, timeout=2)
        if not isinstance(response, dict) or type(eligible := response.get("eligible")) is not bool or type(continuous := response.get("continuous")) is not bool or response != {**request, "eligible": eligible, "continuous": continuous}:
            return None
        return BrokerIssueScope(eligible, continuous)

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

    def execute(self, request: dict[str, object], workspace: Path, identity: dict[str, object], pack: BinaryIO, handoff_seconds: int, *, on_started: Callable[[str], None] | None = None) -> OpenSandboxResult:
        if not hasattr(socket, "SO_PEERCRED"):
            raise OpenSandboxIssueError("OpenSandbox requires Linux Unix-socket peer authentication")
        wire = json.dumps(request, separators=(",", ":")).encode()
        if len(wire) > _REQUEST_LIMIT:
            raise OpenSandboxIssueError("OpenSandbox invocation exceeds the allowed frame size")
        deadline = time.monotonic() + handoff_seconds + _CLEANUP_SECONDS
        completed_result = None
        readback = None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(5)
                client.connect(self.path)
                self.require_peer(client)
                client.settimeout(deadline - time.monotonic())
                client.sendall(struct.pack("!I", len(wire)))
                client.settimeout(max(deadline - time.monotonic(), 0))
                client.sendall(wire)
                while chunk := pack.read(256 * 1024):
                    client.settimeout(max(deadline - time.monotonic(), 0))
                    client.sendall(chunk)

                def read_header(limit: int) -> object:
                    (length,) = struct.unpack("!I", _receive(client, 4, deadline))
                    if not 0 < length <= limit:
                        raise OpenSandboxIssueError("OpenSandbox result header exceeds its frame limit")
                    return json.loads(_receive(client, length, deadline), object_pairs_hook=_unique_object)

                fresh_pr = "pr_number" in request and "repair" not in request
                refusal = start_refusal_frame(identity)
                try:
                    result = read_header(_PROVISIONAL_HEADER_LIMIT)
                except (OSError, _OpenSandboxReadInterrupted):
                    paused = None
                    if fresh_pr:
                        try:
                            paused = self._read_start_refusal(refusal)
                        except OpenSandboxIssueError:
                            pass
                    if paused is None:
                        raise
                    result = start_refusal_frame(identity, paused=paused)
                if fresh_pr and result == refusal:
                    raise OpenSandboxStartRefused(START_REFUSAL)
                if fresh_pr and "admission_digest" in identity and result == start_refusal_frame(identity, paused=False):
                    raise OpenSandboxStartRefused(START_REFUSAL, pending_pause_digest=str(identity["admission_digest"]))
                if isinstance(result, dict) and result.get("status") == "started":
                    model = result.get("model")
                    if type(result.get("protocol")) is not int or not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", model) or result != {**identity, "status": "started", "model": model}:
                        raise OpenSandboxIssueError("Invalid OpenSandbox start evidence")
                    if on_started is not None:
                        on_started(model)
                    result = read_header(_PROVISIONAL_HEADER_LIMIT)
                elif "pr_number" in request:
                    raise OpenSandboxIssueError("PR repair lacks verified OpenSandbox start evidence")
                output = _validate_result(result, identity)
                assert isinstance(result, dict)
                durable = result.get("durable_session", request.get("durable_session", False))
                if type(durable) is not bool or (request.get("durable_session") is True and not durable):
                    raise OpenSandboxIssueError("Invalid OpenSandbox session receipt")
                receipt_token = b""

                def finish() -> None:
                    nonlocal receipt_token
                    receipt_token = bytes(_receive(client, 32, deadline))
                    if "merge_tree" in request:
                        _require_merge_snapshot(workspace, str(identity["source_commit"]), str(request["merge_tree"]))
                    elif "repair" in request or "pr_number" in request:
                        _require_clean_source(workspace, str(identity["source_commit"]))

                allow_empty = _allows_empty_delta(
                    output,
                    is_repair="repair" in request or "pr_number" in request,
                    allow_empty_repair=request.get("allow_empty_repair") is True or request.get("review_correction") is True,
                )
                _import_changes(workspace, lambda size: _receive(client, size, deadline), finish, allow_empty=allow_empty)
                client.settimeout(max(deadline - time.monotonic(), 0))
                client.sendall(receipt_token)
                (length,) = struct.unpack("!I", _receive(client, 4, deadline))
                if not 0 < length <= _RESULT_HEADER_LIMIT:
                    raise OpenSandboxIssueError("Invalid OpenSandbox cleanup receipt size")
                receipt = json.loads(_receive(client, length, deadline), object_pairs_hook=_unique_object)
                confirmation = receipt.pop("confirm", None) if isinstance(receipt, dict) else None
                if not isinstance(confirmation, str) or not re.fullmatch("[0-9a-f]{64}", confirmation) or receipt != {**identity, "status": "completed", "ack": receipt_token.hex()}:
                    raise OpenSandboxIssueError("OpenSandbox broker did not confirm validated completion")
                require_retention = request.get("review_correction") is True or request.get("allow_empty_repair") is True
                expected = {**identity, "status": "completed", "cleanup_confirmed": True, "ack": receipt_token.hex()}
                try:
                    client.settimeout(max(deadline - time.monotonic(), 0))
                    client.sendall(bytes.fromhex(confirmation))
                    client.shutdown(socket.SHUT_WR)
                    if require_retention and read_header(_RESULT_HEADER_LIMIT) != expected:
                        raise OpenSandboxIssueError("OpenSandbox broker did not confirm accepted repair retention")
                except (OSError, _OpenSandboxReadInterrupted):
                    if require_retention:
                        readback = {"protocol": _PROTOCOL, "repair_retention": expected}
                completed_result = OpenSandboxResult(output, durable)
        except _OpenSandboxReadInterrupted as exc:
            raise OpenSandboxIssueError(str(exc)) from exc
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
            if completed_result is None:
                raise OpenSandboxIssueError("OpenSandbox broker unavailable or returned an unreadable result") from exc
        if readback is not None and self._control(readback, timeout=_CLEANUP_SECONDS) != readback:
            raise OpenSandboxIssueError("OpenSandbox broker did not confirm accepted repair retention")
        assert completed_result is not None
        return completed_result


def _unique_object(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for name, value in items:
        if name in result:
            raise OpenSandboxIssueError("OpenSandbox returned a JSON object with duplicate fields")
        result[name] = value
    return result


def _receive(client: socket.socket, length: int, deadline: float) -> bytearray:
    data = bytearray()
    while len(data) < length:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _OpenSandboxReadInterrupted("OpenSandbox broker result deadline elapsed")
        client.settimeout(remaining)
        chunk = client.recv(min(length - len(data), 64 * 1024))
        if not chunk:
            raise _OpenSandboxReadInterrupted("OpenSandbox broker disconnected before returning a result")
        data.extend(chunk)
    return data


def _require_clean_source(workspace: Path, head: str) -> None:
    if _git(workspace, "rev-parse", "HEAD") != head or _git(workspace, "status", "--porcelain"):
        raise OpenSandboxIssueError("OpenSandbox repair workspace changed")


def _require_merge_snapshot(workspace: Path, head: str, tree: str) -> None:
    if _git(workspace, "rev-parse", "HEAD") != head or _git(workspace, "write-tree") != tree or _git(workspace, "diff", "--name-only") or _git(workspace, "ls-files", "--others", "--exclude-standard"):
        raise OpenSandboxIssueError("OpenSandbox staged merge snapshot changed")


def _successor_paths(workspace: Path, repair: RepairSource) -> list[str]:
    if _git(workspace, "cat-file", "-t", repair.parent) != "commit":
        raise OpenSandboxIssueError("Missing predecessor publication commit")
    edges = [(entry.admitted_head, entry.resulting_head) for entry in repair.lineage] or [(repair.parent, repair.head)]
    paths: set[str] = set()
    for parent, head in edges:
        tree = repair.successor_tree if head == repair.head else _git(workspace, "rev-parse", f"{head}^{{tree}}")
        verify_successor(workspace, head, parent, tree)
        paths.update(path.decode() for path in _git_records(workspace, b"\0", "diff-tree", "-r", "-z", "--name-only", "--no-renames", "--ignore-submodules=none", parent, head))
    if (not paths and not repair.lineage) or any(not valid_path(path) for path in paths):
        raise OpenSandboxIssueError("Missing or invalid published-tree changes")
    return sorted(paths)


def _source_pack(job: LocalJobRecord, workspace: Path, pack: BinaryIO, *, detached: bool = False, merge_tree: str = "") -> int:
    """Pack the pinned commit and required trees without traversing parents."""
    branch = f"refs/heads/{job.work_branch}"
    try:
        if _git(workspace, "rev-parse", "HEAD") != job.source_commit or (not detached and _git(workspace, "rev-parse", "--verify", branch) != job.source_commit):
            raise OpenSandboxIssueError("OpenSandbox source disagrees with the verified Issue revision")
        tree = _git(workspace, "rev-parse", f"{job.source_commit}^{{tree}}")
        entries = tree_entries(workspace, job.source_commit)
        # Gitlinks identify commits in other repositories. Their identifiers
        # are retained in the parent tree, never fetched or packed as objects.
        objects = {job.source_commit, tree} | {oid for mode, oid in entries.values() if mode != "160000"}
        if merge_tree:
            objects.add(merge_tree)
            objects.update(oid for mode, oid in tree_entries(workspace, merge_tree).values() if mode != "160000")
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
        size = pack.tell()
        if not size:
            raise OpenSandboxIssueError("OpenSandbox pinned source pack is empty")
        pack.seek(0)
        return size
    except OpenSandboxIssueError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        raise OpenSandboxIssueError("Could not export the verified OpenSandbox source") from exc


def _result_path(workspace: Path, name: str) -> Path:
    if not valid_path(name):
        raise OpenSandboxIssueError("OpenSandbox returned an unsafe file path")
    path = workspace / PurePosixPath(name)
    for parent in path.relative_to(workspace).parents:
        directory = workspace / parent
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise OpenSandboxIssueError("OpenSandbox result crosses an unsafe parent path")
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise OpenSandboxIssueError("OpenSandbox result targets an unsupported file type")
    return path


def _import_changes(workspace: Path, read: Callable[[int], bytes | bytearray], finish: Callable[[], None], *, allow_empty: bool = False) -> None:
    with TemporaryDirectory(dir=workspace.parent) as staging, TemporaryFile(dir=staging) as additions:
        indexed: dict[Path, tuple[Path | None, bool]] = {}
        while length := struct.unpack("!I", read(4))[0]:
            if length > _RESULT_HEADER_LIMIT:
                raise OpenSandboxIssueError("OpenSandbox result record exceeds its frame limit")
            value = json.loads(read(length), object_pairs_hook=_unique_object)
            if not isinstance(value, dict) or not isinstance(name := value.get("path"), str):
                raise OpenSandboxIssueError("OpenSandbox returned an invalid file change")
            path = _result_path(workspace, name)
            if path in indexed:
                raise OpenSandboxIssueError("OpenSandbox result contains duplicate paths")
            new = not path.exists()
            if set(value) == {"path", "delete"} and value["delete"] is True and not new:
                indexed[path] = (None, False)
                continue
            if set(value) != {"path", "size", "digest", "executable"}:
                raise OpenSandboxIssueError("OpenSandbox returned an invalid regular-file edit")
            size, digest, executable = value["size"], value["digest"], value["executable"]
            if type(size) is not int or size < 0 or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest) or type(executable) is not bool:
                raise OpenSandboxIssueError("OpenSandbox returned invalid file identity")
            if new and DISPOSABLE_DIRECTORY_NAMES.intersection(path.relative_to(workspace).parts):
                raise OpenSandboxIssueError("OpenSandbox result contains disposable files")
            stage = Path(staging) / str(len(indexed))
            actual = hashlib.sha256()
            with stage.open("xb") as output:
                while size:
                    chunk = read(min(size, 256 * 1024))
                    if not chunk:
                        raise OpenSandboxIssueError("OpenSandbox result contains a truncated file")
                    output.write(chunk)
                    actual.update(chunk)
                    size -= len(chunk)
            if actual.hexdigest() != digest:
                raise OpenSandboxIssueError("OpenSandbox result content digest did not match")
            if new:
                additions.write(os.fsencode(path.relative_to(workspace)) + b"\0")
            elif bool(path.stat().st_mode & stat.S_IXUSR) == executable:
                with path.open("rb") as original:
                    if hashlib.file_digest(original, "sha256").hexdigest() == digest:
                        raise OpenSandboxIssueError("OpenSandbox returned a file edit without changes")
            indexed[path] = (stage, executable)
        finish()
        if (not indexed and not allow_empty) or any(parent in indexed for path in indexed for parent in path.parents):
            raise OpenSandboxIssueError("OpenSandbox result is empty or contains conflicting paths")
        for path, (staged_file, executable) in indexed.items():
            if staged_file is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                staged_file.chmod(0o755 if executable else 0o644)
                staged_file.replace(path)

        if additions.tell():
            additions.seek(0)
            ignored = subprocess.run(
                ["git", "check-ignore", "--no-index", "-z", "--stdin"],
                cwd=workspace,
                stdin=additions,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            if ignored.returncode != 1:
                raise OpenSandboxIssueError("OpenSandbox result adds ignored or unverifiable files")


def _validate_result(result: object, identity: dict[str, object]) -> str:
    if not isinstance(result, dict) or type(result.get("protocol")) is not int or any(result.get(key) != value for key, value in identity.items()):
        raise OpenSandboxIssueError("OpenSandbox result does not match the admitted job, source and image")
    if result.get("status") == "failed":
        raise OpenSandboxIssueError("OpenSandbox broker reported a failed job")
    if result.get("status") != "provisional":
        raise OpenSandboxIssueError("Invalid OpenSandbox result status")
    if result.get("cleanup_confirmed") is not False:
        raise OpenSandboxIssueError("Invalid provisional OpenSandbox cleanup status")
    if result.get("turn_completed") is not True:
        raise OpenSandboxIssueError("OpenSandbox returned no verified turn completion")
    uid = result.get("uid")
    if type(uid) is not int or not 0 < uid < 2**32 - 1:
        raise OpenSandboxIssueError("OpenSandbox job did not complete as a non-root user")
    if not isinstance(output := result.get("output"), str) or not output.strip():
        raise OpenSandboxIssueError("OpenSandbox returned no terminal agent message")
    return output


def invoke_opensandbox_issue(
    job: LocalJobRecord, workspace: Path, prompt: str, *, repair: RepairSource | None = None, fresh_pr_branch: str = "", authorize_repair: Callable[[], bool] | None = None, authorize_issue: Callable[[], bool] | None = None, on_started: Callable[[str], None] | None = None
) -> OpenSandboxResult:
    """Submit one isolated turn and import a cleaned-up, exact-source result."""
    from .local_job_handoff import LocalJobKind

    require_job_route(job)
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
    if fresh_pr_branch and (repair or not job.opensandbox_route):
        raise OpenSandboxIssueError("Fresh PR repair requires its admitted continuous broker route")
    handoff_seconds = _worker_handoff_seconds()
    session: dict[str, object] = {}
    merge_tree = ""
    if repair:
        session["durable_session"] = True
        if (job.repository, job.target_number, job.source_commit) != (repair.publication.repository, repair.publication.pr, repair.head):
            raise OpenSandboxIssueError("OpenSandbox repair assignment changed")
        session["repair"] = asdict(repair.publication)
        if job.kind is LocalJobKind.PR_CI_FAILURE:
            session["allow_empty_repair"] = True
        elif job.kind is LocalJobKind.PR_REVIEW_CORRECTION:
            session["review_correction"] = True
        if repair.history:
            session["repair_history"] = [asdict(item) for item in repair.history]
        if repair.followup_job:
            session["repair_followup_job"] = repair.followup_job
        if repair.successor_tree:
            session["successor_tree"] = repair.successor_tree
            session["successor_paths"] = _successor_paths(workspace, repair)
            if repair.lineage:
                session["publication_lineage"] = [asdict(receipt) for receipt in repair.lineage]
        if job.kind.value == "pr_merge_conflict":
            # The ordinary conflict runner owns MERGE_HEAD. Send its staged
            # content to the editor while retaining H as the source revision.
            merge_tree = _git(workspace, "write-tree")
            session["merge_tree"] = merge_tree
    if fresh_pr_branch or (repair and isinstance(repair.publication, PRSessionPublication)):
        session.update(pr_number=job.target_number, allow_empty_repair=True)
    else:
        session["issue_number"] = repair.publication.assignment_target if repair else job.target_number
    if job.opensandbox_route:
        session["durable_session"] = True
        session["admission"] = asdict(Admission.from_job(job, repair, fresh_pr_branch=fresh_pr_branch))
    with TemporaryFile(dir=workspace.parent) as pack:
        if merge_tree:
            size = _source_pack(job, workspace, pack, merge_tree=merge_tree)
        else:
            size = _source_pack(job, workspace, pack, detached=True) if repair and job.kind.value == "pr_review_correction" else _source_pack(job, workspace, pack)
        if repair or fresh_pr_branch:
            # The worker has already checkpointed entry. A failed read here
            # must finish this attempt, never release an unentered claim.
            try:
                authorized = authorize_repair is not None and authorize_repair()
            except Exception as exc:
                raise OpenSandboxIssueError("OpenSandbox repair authority unavailable after export") from exc
            if not authorized:
                raise OpenSandboxIssueError("OpenSandbox repair authority changed during export")
            if merge_tree:
                _require_merge_snapshot(workspace, job.source_commit, merge_tree)
            else:
                _require_clean_source(workspace, job.source_commit)
        elif job.opensandbox_route and (authorize_issue is None or not authorize_issue()):
            raise OpenSandboxIssueError("OpenSandbox Issue authority changed during export")
        require_job_route(job)
        header: dict[str, object] = {
            **identity,
            **session,
            "repository": job.repository,
            "work_branch": fresh_pr_branch or (repair.publication.ref if repair else job.work_branch),
            "lease_seconds": handoff_seconds,
            "prompt": prompt,
            "source_size": size,
        }
        if job.opensandbox_route:
            header["admission_digest"] = identity["admission_digest"] = admission_digest(header)
        return broker.execute(header, workspace, identity, pack, handoff_seconds, on_started=on_started)


def record_session_repair_publication(job: LocalJobRecord, *, ref: str, admitted_head: str, resulting_head: str, controller_verified_merge: bool = False) -> None:
    """Send the controller's verified publication, never a model assertion."""
    require_job_route(job)
    from .operator_followup import pr_resubmission_input

    retry = pr_resubmission_input(job)
    receipt = RepairPublication.parse(
        dict(
            repository=job.repository,
            pr=job.target_number,
            ref=ref,
            job=job.job_id,
            incarnation=job.execution_incarnation,
            admitted_head=admitted_head,
            resulting_head=resulting_head,
        ),
        pr_session=retry is not None and retry.backend_type == OPENSANDBOX_PROVIDER,
    )
    broker = _Broker.configured()
    if controller_verified_merge:
        broker.record_clean_merge_publication(receipt)
    else:
        broker.record_repair_publication(receipt)
