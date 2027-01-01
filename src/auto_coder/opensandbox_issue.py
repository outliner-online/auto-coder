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
from .opensandbox_broker_payload import GIT_ENV, _git, _git_records, tree_entries, valid_path, verify_successor
from .opensandbox_session_binding import Admission, RepairPublication, RepairSource, SessionPublication, admission_digest
from .worktree_utils import DISPOSABLE_DIRECTORY_NAMES

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobRecord, LocalJobStore

OPENSANDBOX_PROVIDER = "codex-opensandbox"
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


def _worker_handoff_seconds(repository: str, number: int) -> int:
    raw = os.environ.get("AUTO_CODER_OPENSANDBOX_JOB_SECONDS")
    if raw is None:
        return _handoff_seconds(_DEFAULT_JOB_SECONDS)
    if not opensandbox_development_worker() or not opensandbox_issue_selected(repository, number) or not re.fullmatch(r"[0-9]{2,4}", raw) or not _MIN_JOB_SECONDS <= int(raw) <= _MAX_JOB_SECONDS:
        raise OpenSandboxIssueError("Custom OpenSandbox lease requires an exact development Issue and bounded job seconds")
    return _handoff_seconds(int(raw))


_CLEANUP_SECONDS = 30


class OpenSandboxIssueError(RuntimeError):
    """A bounded diagnostic safe to retain in the Issue job result."""


@dataclass(frozen=True)
class OpenSandboxResult:
    output: str
    durable_session: bool


def _allows_empty_delta(output: str, *, is_repair: bool, allow_empty_repair: bool = False) -> bool:
    return allow_empty_repair or output.strip() == "CANNOT_FIX" or (not is_repair and is_action_summary(output))


def continuous_repository(repository: str) -> bool:
    selected = os.environ.get("AUTO_CODER_OPENSANDBOX_REPOSITORY")
    if selected is None:
        return False
    if not opensandbox_development_worker() or not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", selected) or any("AUTO_CODER_OPENSANDBOX_" + name in os.environ for name in ("ISSUE", "SESSION_ISSUE", "SESSION_PR", "DIFFICULT_ISSUE")):
        raise OpenSandboxIssueError("Continuous OpenSandbox requires one development repository without fixture selectors")
    return selected == repository


def continuous_route(repository: str) -> str:
    if not continuous_repository(repository):
        return ""
    broker = _Broker.configured()
    return hashlib.sha256(json.dumps([repository, broker.path, broker.uid, broker.image]).encode()).hexdigest()


def require_job_route(job: LocalJobRecord) -> None:
    if job.backend_name != OPENSANDBOX_PROVIDER or job.opensandbox_route != continuous_route(job.repository):
        raise OpenSandboxIssueError("OpenSandbox assignment lost its admitted broker route")


def opensandbox_issue_selected(repository: str, number: int) -> bool:
    return continuous_repository(repository) or os.environ.get("AUTO_CODER_OPENSANDBOX_ISSUE") == f"{repository}#{number}"


def opensandbox_development_worker() -> bool:
    return "AUTO_CODER_CHANNEL" not in os.environ


def opensandbox_session_issue(repository: str, number: int) -> bool:
    return continuous_repository(repository) or (opensandbox_issue_selected(repository, number) and os.environ.get("AUTO_CODER_OPENSANDBOX_SESSION_ISSUE") == f"{repository}#{number}")


def opensandbox_session_pr(repository: str, number: int) -> bool:
    if continuous_repository(repository):
        from .local_job_handoff import LocalJobStore, default_local_job_db_path

        if not default_local_job_db_path().is_file():
            raise OpenSandboxIssueError("Local PR ownership store unavailable")
        owners = LocalJobStore().issue_publications(repository, number)
        if not any(owner.backend_name == OPENSANDBOX_PROVIDER or owner.opensandbox_route for owner in owners):
            return False
        if len(owners) != 1 or owners[0].backend_name != OPENSANDBOX_PROVIDER:
            raise OpenSandboxIssueError("Conflicting local PR ownership")
        return True
    return opensandbox_development_worker() and os.environ.get("AUTO_CODER_OPENSANDBOX_SESSION_PR") == f"{repository}#{number}"


def opensandbox_conflict_blocked(repository: str, number: int, store: LocalJobStore | None = None) -> bool:
    """Veto replacement editors independently of current selection. Never authorize a resume."""
    from .issue_job_finalizer import IssueJobFinalizer
    from .issue_publication_recovery import is_local_job_publication_key
    from .local_job_handoff import LocalJobStore, LocalJobStoreUnavailable, default_local_job_db_path
    from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose

    try:
        if opensandbox_development_worker() and os.environ.get("AUTO_CODER_OPENSANDBOX_SESSION_PR") == f"{repository}#{number}":
            return True
        selected = continuous_repository(repository)
        if store is None and default_local_job_db_path().is_file():
            store = LocalJobStore()
        if store is None and selected:
            return True
        owners = store.issue_publications(repository, number) if store is not None else ()
        if any(owner.opensandbox_route or owner.backend_name == OPENSANDBOX_PROVIDER for owner in owners):
            return True

        # A local product role survives a missing job database or lost publication effects.
        ledger = IssueJobFinalizer.publication_ledger(repository, store) if store is not None else WorkflowPrBindingRepository(repository)
        located = ledger.get_by_pr(number)
        if located.disposition in (WorkflowBindingDisposition.UNAVAILABLE, WorkflowBindingDisposition.CONFLICT):
            return True
        role = located.binding
        return bool(role and role.purpose == WorkflowPrPurpose.IMPLEMENTATION.value and is_local_job_publication_key(role.publication_attempt) and not any(owner.job_id == role.publication_attempt for owner in owners))
    except (LocalJobStoreUnavailable, OpenSandboxIssueError, OSError, sqlite3.Error, ValueError):
        return True


def opensandbox_difficult_issue_selected(repository: str, number: int) -> bool:
    return opensandbox_development_worker() and os.environ.get("AUTO_CODER_OPENSANDBOX_DIFFICULT_ISSUE") == f"{repository}#{number}"


@dataclass(frozen=True)
class _Broker:
    path: str
    uid: int
    image: str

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

    def _publication_request(self, operation: str, payload: dict[str, object]) -> None:
        request = {"protocol": _PROTOCOL, operation: payload}
        wire = json.dumps(request, separators=(",", ":")).encode()
        deadline = time.monotonic() + 10
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(5)
                client.connect(self.path)
                self.require_peer(client)
                client.sendall(struct.pack("!I", len(wire)) + wire)
                (length,) = struct.unpack("!I", _receive(client, 4, deadline))
                if not 0 < length <= _RESULT_HEADER_LIMIT:
                    raise OpenSandboxIssueError("Invalid OpenSandbox publication receipt")
                if json.loads(_receive(client, length, deadline), object_pairs_hook=_unique_object) != request:
                    raise OpenSandboxIssueError("OpenSandbox refused the exact publication binding")
        except (OSError, ValueError, RecursionError) as exc:
            raise OpenSandboxIssueError("OpenSandbox publication binding unavailable") from exc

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
        confirmed = None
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

                result = read_header(_PROVISIONAL_HEADER_LIMIT)
                if isinstance(result, dict) and result.get("status") == "started":
                    model = result.get("model")
                    if type(result.get("protocol")) is not int or not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", model) or result != {**identity, "status": "started", "model": model}:
                        raise OpenSandboxIssueError("Invalid OpenSandbox start evidence")
                    if on_started is not None:
                        on_started(model)
                    result = read_header(_PROVISIONAL_HEADER_LIMIT)
                output = _validate_result(result, identity)
                receipt_token = b""

                def finish() -> None:
                    nonlocal receipt_token
                    receipt_token = bytes(_receive(client, 32, deadline))
                    if "merge_tree" in request:
                        _require_merge_snapshot(workspace, str(identity["source_commit"]), str(request["merge_tree"]))
                    elif "repair" in request:
                        _require_clean_source(workspace, str(identity["source_commit"]))

                allow_empty = _allows_empty_delta(output, is_repair="repair" in request, allow_empty_repair=request.get("allow_empty_repair") is True)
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
                confirmed = OpenSandboxResult(output, request.get("durable_session") is True)
                # Completion is already verified. A lost confirmation conservatively retains the sandbox.
                try:
                    client.settimeout(max(deadline - time.monotonic(), 0))
                    client.sendall(bytes.fromhex(confirmation))
                    client.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
            if confirmed is None:
                raise OpenSandboxIssueError("OpenSandbox broker unavailable or returned an unreadable result") from exc
        return confirmed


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
            raise OpenSandboxIssueError("OpenSandbox broker result deadline elapsed")
        client.settimeout(remaining)
        chunk = client.recv(min(length - len(data), 64 * 1024))
        if not chunk:
            raise OpenSandboxIssueError("OpenSandbox broker disconnected before returning a result")
        data.extend(chunk)
    return data


def _require_clean_source(workspace: Path, head: str) -> None:
    if _git(workspace, "rev-parse", "HEAD") != head or _git(workspace, "status", "--porcelain"):
        raise OpenSandboxIssueError("OpenSandbox repair workspace changed")


def _require_merge_snapshot(workspace: Path, head: str, tree: str) -> None:
    if _git(workspace, "rev-parse", "HEAD") != head or _git(workspace, "write-tree") != tree or _git(workspace, "diff", "--name-only") or _git(workspace, "ls-files", "--others", "--exclude-standard"):
        raise OpenSandboxIssueError("OpenSandbox staged merge snapshot changed")


def _successor_paths(workspace: Path, repair: RepairSource) -> list[str]:
    parent = repair.parent
    verify_successor(workspace, repair.head, parent, repair.successor_tree)
    if _git(workspace, "cat-file", "-t", parent) != "commit":
        raise OpenSandboxIssueError("Missing predecessor publication commit")
    paths = [path.decode() for path in _git_records(workspace, b"\0", "diff-tree", "-r", "-z", "--name-only", "--no-renames", "--ignore-submodules=none", parent, repair.head)]
    if not paths or any(not valid_path(path) for path in paths):
        raise OpenSandboxIssueError("Missing or invalid published-tree changes")
    return paths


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
    if result.get("cleanup_confirmed") is not False:
        raise OpenSandboxIssueError("Invalid provisional OpenSandbox cleanup status")
    uid = result.get("uid")
    if result.get("status") != "provisional" or type(uid) is not int or not 0 < uid < 2**32 - 1:
        raise OpenSandboxIssueError("OpenSandbox job did not complete as a non-root user")
    if result.get("turn_completed") is not True:
        raise OpenSandboxIssueError("OpenSandbox returned no verified turn completion")
    if not isinstance(output := result.get("output"), str) or not output.strip():
        raise OpenSandboxIssueError("OpenSandbox returned no terminal agent message")
    return output


def invoke_opensandbox_issue(job: LocalJobRecord, workspace: Path, prompt: str, *, repair: RepairSource | None = None, authorize_repair: Callable[[], bool] | None = None, authorize_issue: Callable[[], bool] | None = None, on_started: Callable[[str], None] | None = None) -> OpenSandboxResult:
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
    issue = repair.publication.issue if repair else job.target_number
    handoff_seconds = _worker_handoff_seconds(job.repository, issue)
    session: dict[str, object] = {}
    merge_tree = ""
    if opensandbox_session_issue(job.repository, issue):
        session["durable_session"] = True
    if repair:
        if not session or not opensandbox_session_pr(job.repository, job.target_number):
            raise OpenSandboxIssueError("OpenSandbox repair selectors are unavailable")
        if (job.repository, job.target_number, job.source_commit) != (repair.publication.repository, repair.publication.pr, repair.head):
            raise OpenSandboxIssueError("OpenSandbox repair assignment changed")
        session["repair"] = asdict(repair.publication)
        if job.kind is LocalJobKind.PR_CI_FAILURE:
            session["allow_empty_repair"] = True
        if repair.history:
            session["repair_history"] = [asdict(item) for item in repair.history]
        if repair.followup_job:
            session["repair_followup_job"] = repair.followup_job
        if repair.successor_tree:
            session["successor_tree"] = repair.successor_tree
            session["successor_paths"] = _successor_paths(workspace, repair)
        if job.kind.value == "pr_merge_conflict":
            # The ordinary conflict runner owns MERGE_HEAD. Send its staged
            # content to the editor while retaining H as the source revision.
            merge_tree = _git(workspace, "write-tree")
            session["merge_tree"] = merge_tree
    if job.opensandbox_route:
        session["admission"] = asdict(Admission.from_job(job, repair))
    with TemporaryFile(dir=workspace.parent) as pack:
        if merge_tree:
            size = _source_pack(job, workspace, pack, merge_tree=merge_tree)
        else:
            size = _source_pack(job, workspace, pack, detached=True) if repair and job.kind.value == "pr_review_correction" else _source_pack(job, workspace, pack)
        if repair:
            # The worker has already checkpointed entry. A failed read here
            # must finish this attempt, never release an unentered claim.
            try:
                authorized = authorize_repair is not None and authorize_repair()
            except Exception as exc:
                raise OpenSandboxIssueError("OpenSandbox repair authority unavailable after export") from exc
            if not authorized or not opensandbox_session_issue(job.repository, issue) or not opensandbox_session_pr(job.repository, job.target_number):
                raise OpenSandboxIssueError("OpenSandbox repair authority changed during export")
            if merge_tree:
                _require_merge_snapshot(workspace, repair.head, merge_tree)
            else:
                _require_clean_source(workspace, repair.head)
        elif job.opensandbox_route and (authorize_issue is None or not authorize_issue()):
            raise OpenSandboxIssueError("OpenSandbox Issue authority changed during export")
        require_job_route(job)
        header: dict[str, object] = {
            **identity,
            **session,
            "repository": job.repository,
            "issue_number": issue,
            "work_branch": repair.publication.ref if repair else job.work_branch,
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
    receipt = RepairPublication.parse(
        dict(
            repository=job.repository,
            pr=job.target_number,
            ref=ref,
            job=job.job_id,
            incarnation=job.execution_incarnation,
            admitted_head=admitted_head,
            resulting_head=resulting_head,
        )
    )
    broker = _Broker.configured()
    if controller_verified_merge:
        broker.record_clean_merge_publication(receipt)
    else:
        broker.record_repair_publication(receipt)
