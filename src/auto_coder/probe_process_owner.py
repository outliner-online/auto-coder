"""Non-root, controller-owned cgroup-v2 lifetimes for isolated Python probes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from .invocation_process_supervisor import _OutputCapture
from .probe_input_runtime import InputReceipt, InputsUnavailable, NetworkReceipt, PreparedInputs, ProbeInputs, _prepare, tree_digest
from .verification_probes import MAX_PROBE_OUTPUT_BYTES, MAX_PROBE_TIMEOUT_SECONDS

_CGROUP = Path("/sys/fs/cgroup")
_SETTLE_SECONDS = 3.0
# The helper has no editable inputs and cannot launch bubblewrap before the
# kernel admits its own migration. No Python preexec_fn runs in the controller.
_JOIN = """
import os, sys
fd = int(sys.argv[1])
if os.write(fd, b'0') != 1:
    sys.exit(125)
os.close(fd)
os.execv(sys.argv[2], sys.argv[2:])
"""


class OwnershipUnavailable(InputsUnavailable):
    """The operator's delegation or the invocation's membership is unverified."""


@dataclass(frozen=True)
class OwnershipReceipt:
    inputs: InputReceipt
    leader_pid: int
    child_pid: int
    group_id: tuple[int, int]
    members: tuple[int, ...]
    profile: str = "delegated-cgroup-v2-v1"


@dataclass(frozen=True)
class ProbeExecution:
    start: str
    returncode: int | None
    settled: bool
    timed_out: bool
    cancelled: bool
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool
    stdout_complete: bool
    stderr_complete: bool
    inputs_verified: bool

    @property
    def usable(self) -> bool:
        """A completed nonzero exit is still evidence for semantic adjudication."""
        return self.start == "started" and self.returncode is not None and self.returncode >= 0 and self.settled and not self.timed_out and not self.cancelled and self.stdout_complete and self.stderr_complete and self.inputs_verified


def _membership(pid: int) -> Path:
    rows = (Path("/proc") / str(pid) / "cgroup").read_text().splitlines()
    if len(rows) != 1 or not rows[0].startswith("0::/") or ".." in Path(rows[0][3:]).parts:
        raise OwnershipUnavailable("unified cgroup membership required")
    return _CGROUP / rows[0][4:]


def _require_cgroupfs(fd: int) -> None:
    mount_id = next((line.split()[1] for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines() if line.startswith("mnt_id:")), None)
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    if not any(line.split()[0] == mount_id and line.split()[4] == str(_CGROUP) and " - cgroup2 " in line for line in mounts):
        raise OwnershipUnavailable("expected the kernel cgroup-v2 filesystem")


def _delegation(root: Path) -> None:
    if sys.platform != "linux" or os.getuid() == 0 or os.geteuid() == 0 or not isinstance(root, Path) or not root.is_relative_to(_CGROUP) or root == _CGROUP or root.resolve(strict=True) != root:
        raise OwnershipUnavailable("expected a non-root controller and a predelegated cgroup-v2 subtree")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _require_cgroupfs(fd)
        # The kernel also checks migration authority at the common ancestor.
        os.close(os.open("cgroup.procs", os.O_WRONLY | os.O_NOFOLLOW, dir_fd=fd))
    finally:
        os.close(fd)
    leaf = _membership(os.getpid())
    if leaf.parent != root or str(os.getpid()) not in (leaf / "cgroup.procs").read_text().split() or any(path.is_dir() for path in leaf.iterdir()):
        raise OwnershipUnavailable("the probe controller must be in a separate delegated leaf")
    if (root / "cgroup.type").read_text().strip() != "domain" or (root / "cgroup.procs").read_text().strip():
        raise OwnershipUnavailable("expected an empty delegated domain parent")


class _ProbeGroup:
    """Own one live kernel directory and the private files reachable from it."""

    def __init__(self, delegation: Path):
        _delegation(delegation)
        self.path = delegation / f"probe-{uuid.uuid4().hex}"
        self.process: subprocess.Popen[bytes] | None = None
        self.status = -1
        self.member_ready = False
        self.settled: bool | None = None
        self.path.mkdir()
        try:
            self.fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                _require_cgroupfs(self.fd)
                stat = os.fstat(self.fd)
                self.identity = (stat.st_dev, stat.st_ino)
                if self.read("cgroup.type").strip() != "domain" or self.populated():
                    raise OwnershipUnavailable("expected a fresh empty invocation domain")
                self.write("cgroup.kill", "1")
                self.directory = Path(tempfile.mkdtemp(prefix="probe-input-"))
            except BaseException:
                os.close(self.fd)
                raise
        except BaseException:
            self.path.rmdir()
            raise

    def _open(self, name: str, flags: int) -> int:
        if "/" in name or name.startswith("."):
            raise ValueError("expected a single cgroup control")
        return os.open(name, flags | os.O_NOFOLLOW, dir_fd=self.fd)

    def read(self, name: str) -> str:
        with os.fdopen(self._open(name, os.O_RDONLY)) as stream:
            return stream.read()

    def write(self, name: str, value: str) -> None:
        with os.fdopen(self._open(name, os.O_WRONLY), "wb", buffering=0) as stream:
            if stream.write(value.encode("ascii")) != len(value):
                raise OwnershipUnavailable("short kernel cgroup control write")

    def populated(self) -> bool:
        rows = [line.split() for line in self.read("cgroup.events").splitlines() if line.startswith("populated ")]
        if rows not in ([["populated", "1"]], [["populated", "0"]]):
            raise OwnershipUnavailable("cannot observe cgroup population")
        return rows[0][1] == "1"

    def launch(self, argv: list[str], environment: dict[str, str], info: int) -> subprocess.Popen[bytes]:
        if self.process is not None:
            raise OwnershipUnavailable("probe group already launched")
        self.status, writer = os.pipe()
        try:
            os.set_blocking(self.status, False)
            with os.fdopen(self._open("cgroup.procs", os.O_WRONLY), "wb", buffering=0) as migration:
                join = ["/usr/bin/python3", "-I", "-S", "-B", "-c", _JOIN, str(migration.fileno())]
                self.process = subprocess.Popen(
                    [*join, argv[0], "--unshare-cgroup", *argv[1:], str(writer)],
                    cwd="/",
                    env=environment,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    close_fds=True,
                    pass_fds=(migration.fileno(), info, writer),
                )
                return self.process
        finally:
            os.close(writer)

    def observe(self, prepared: PreparedInputs, interpreter: int) -> OwnershipReceipt:
        process = self.process
        members = tuple(sorted(map(int, self.read("cgroup.procs").split())))
        if not process or process.poll() is not None or not self.populated() or process.pid not in members or prepared.network.child_pid not in members:
            raise OwnershipUnavailable("the prepared launcher is outside the owned domain")
        # Follow the actual host PID ancestry. The trusted Python child reports
        # its private PID on a separate channel before its input handshake.
        parents = {}
        interpreters = []
        for pid in members:
            if _membership(pid) != self.path:
                raise OwnershipUnavailable("probe membership changed")
            status = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines())
            parents[pid] = int(status["PPid"])
            if int(status["NSpid"].split()[-1]) == interpreter and pid != process.pid:
                interpreters.append(pid)
        if len(interpreters) != 1 or parents.get(parents[interpreters[0]]) != prepared.network.child_pid or parents[prepared.network.child_pid] != process.pid:
            raise OwnershipUnavailable("interpreter and launcher ancestry differ")
        if set(members) != {interpreters[0], parents[interpreters[0]], prepared.network.child_pid, process.pid}:
            raise OwnershipUnavailable("unexpected members before release")
        self.member_ready = True
        return OwnershipReceipt(prepared.receipt, process.pid, prepared.network.child_pid, self.identity, members)

    def settle(self) -> bool:
        deadline = time.monotonic() + _SETTLE_SECONDS
        self.settled = False
        try:
            # On an interrupted setup the still-unreaped trampoline might
            # itself be waiting to join. Stop it before draining its subtree.
            if not self.member_ready and self.process is not None:
                self.process.kill()
            self.write("cgroup.kill", "1")
            if self.process is not None:
                self.process.wait(timeout=max(0.0, deadline - time.monotonic()))
            while self.populated():
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.01)
            self.settled = True
        except (OSError, ValueError, OwnershipUnavailable, subprocess.TimeoutExpired):
            pass
        return self.settled

    def discard(self) -> None:
        if not self.settled:
            raise OwnershipUnavailable("cannot discard an unsettled invocation")
        if self.process is not None:
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                if stream is not None:
                    stream.close()
        if self.status != -1:
            os.close(self.status)
            self.status = -1
        if not os.path.samestat(os.fstat(self.fd), self.path.stat(follow_symlinks=False)):
            raise OwnershipUnavailable("cgroup identity changed before disposal")
        if self.directory.exists():
            shutil.rmtree(self.directory)
        self.path.rmdir()
        os.close(self.fd)


_retained: dict[tuple[int, int], _ProbeGroup] = {}
_retained_lock = threading.Lock()


def pending_probe_cleanup() -> tuple[tuple[int, int], ...]:
    """Return only original kernel identities held for bounded cleanup."""
    with _retained_lock:
        return tuple(_retained)


def retry_probe_cleanup(identity: tuple[int, int]) -> bool:
    """A cleanup retry cannot relaunch a probe or upgrade execution evidence."""
    with _retained_lock:
        group = _retained.get(identity)
        if group is None or not group.settle():
            return False
        try:
            group.discard()
        except (OSError, OwnershipUnavailable):
            return False
        del _retained[identity]
        return True


def _verify_materialized(directory: Path, expected: InputReceipt) -> bool:
    files = directory / "inputs"
    try:
        entries = list(files.iterdir())
        return (
            {path.name for path in entries} == {"identity.json", "probe.py", "synthetic"}
            and all(path.is_file() and not path.is_symlink() for path in entries)
            and not files.is_symlink()
            and json.loads((files / "identity.json").read_bytes()) == asdict(expected)
            and hashlib.sha256((files / "probe.py").read_bytes()).hexdigest() == expected.source_digest
            and hashlib.sha256((files / "synthetic").read_bytes()).hexdigest() == expected.synthetic_digest
            and tree_digest(directory / "runtime") == expected.runtime_digest
            and tree_digest(directory / "snapshot") == expected.snapshot_digest
        )
    except (OSError, ValueError, InputsUnavailable):
        return False


class _Observation:
    """Read trusted lifecycle records separately from bounded program output."""

    def __init__(self, group: _ProbeGroup, maximum: int):
        assert group.process is not None and group.process.stdout is not None and group.process.stderr is not None
        self.group = group
        self.stdout = _OutputCapture(maximum)
        self.stderr = _OutputCapture(maximum)
        self.streams = {group.process.stdout.fileno(): self.stdout, group.process.stderr.fileno(): self.stderr}
        self.status = b""
        self.returncode: int | None = None
        self.timed_out = False
        self.cancelled = False
        self.start = "not_started"

    def _read(self, timeout: float, *, lifecycle: bool) -> None:
        channels = list(self.streams)
        if lifecycle:
            channels.append(self.group.status)
        for fd in select.select(channels, [], [], timeout)[0]:
            data = os.read(fd, 65536)
            if fd == self.group.status:
                self.status += data
                if not data or len(self.status) > 16:
                    raise OwnershipUnavailable("unobserved probe lifecycle")
                if self.status.startswith(b"S\n"):
                    self.start = "started"
                    if match := re.fullmatch(rb"S\nD(-?\d{1,3})\n", self.status):
                        self.returncode = int(match[1])
            elif data:
                self.streams[fd].append(data)
            else:
                self.streams.pop(fd).complete = True

    def wait(self, deadline: float, cancel: threading.Event | None) -> None:
        while self.returncode is None:
            if cancel is not None and cancel.is_set():
                self.cancelled = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.timed_out = True
                break
            self._read(min(0.05, remaining), lifecycle=True)

    def result(self, receipt: InputReceipt) -> ProbeExecution:
        verified = False
        if self.group.settled:
            # All writers must have gone. Independently require EOF on each
            # captured stream and recheck the actual materialized input tree.
            try:
                deadline = time.monotonic() + 1
                while self.streams and time.monotonic() < deadline:
                    self._read(0.05, lifecycle=False)
                verified = _verify_materialized(self.group.directory, receipt)
            except (OSError, ValueError):
                pass
        return ProbeExecution(
            self.start,
            self.returncode,
            self.group.settled is True,
            self.timed_out,
            self.cancelled,
            b"".join(self.stdout.chunks),
            b"".join(self.stderr.chunks),
            self.stdout.truncated,
            self.stderr.truncated,
            self.stdout.complete,
            self.stderr.complete,
            verified,
        )


def _valid_budget(timeout_seconds: float, max_output_bytes: int) -> bool:
    return type(max_output_bytes) is int and 0 < max_output_bytes <= MAX_PROBE_OUTPUT_BYTES and type(timeout_seconds) in (float, int) and 0 < timeout_seconds <= MAX_PROBE_TIMEOUT_SECONDS


class PreparedOwnedProbe:
    """An already-running fixed launcher waiting at a single release barrier."""

    def __init__(self, prepared: PreparedInputs, group: _ProbeGroup):
        self._prepared = prepared
        self._group = group
        ready = re.fullmatch(rb"R([1-9]\d*)\n", os.read(group.status, 128))
        if ready is None:
            raise OwnershipUnavailable("missing private interpreter identity")
        self._interpreter = int(ready[1])
        self._ownership = group.observe(prepared, self._interpreter)
        self._lock = threading.Lock()
        self._consumed = False

    @property
    def receipt(self) -> InputReceipt:
        return self._prepared.receipt

    @property
    def network(self) -> NetworkReceipt:
        return self._prepared.network

    @property
    def ownership(self) -> OwnershipReceipt:
        return self._ownership

    def execute(
        self,
        expected: InputReceipt,
        network: NetworkReceipt,
        ownership: OwnershipReceipt,
        *,
        timeout_seconds: float = 30.0,
        max_output_bytes: int = MAX_PROBE_OUTPUT_BYTES,
        cancel: threading.Event | None = None,
        before_release: Callable[[], None] | None = None,
    ) -> ProbeExecution:
        with self._lock:
            if self._consumed or self._group.settled is not None:
                raise OwnershipUnavailable("owned probe release already consumed")
            self._consumed = True
        if not _valid_budget(timeout_seconds, max_output_bytes):
            raise OwnershipUnavailable("invalid elapsed or output bound")
        observation = _Observation(self._group, max_output_bytes)
        deadline = 0.0

        def check() -> None:
            if not _verify_materialized(self._group.directory, expected):
                raise InputsUnavailable("materialized probe inputs changed")
            if ownership != self._ownership or self._group.observe(self._prepared, self._interpreter) != ownership:
                raise OwnershipUnavailable("owned probe membership changed")
            self._prepared.verify_ready(expected, network)
            if cancel is not None and cancel.is_set():
                observation.cancelled = True
                raise OwnershipUnavailable("cancelled before release")

        def authorize() -> None:
            nonlocal deadline
            check()
            if before_release is not None:
                before_release()
                # Admission callbacks may perform external reads. Recheck
                # this exact interpreter after they return, before any write.
                check()
            deadline = time.monotonic() + timeout_seconds
            # A write or its acknowledgement may be lost. Never reuse a grant.
            observation.start = "unknown"

        try:
            self._prepared.release(expected, network, before_release=authorize)
            observation.wait(deadline, cancel)
        except (InputsUnavailable, OSError, ValueError, KeyError) as exc:
            if observation.start == "not_started" and not observation.cancelled:
                if isinstance(exc, InputsUnavailable):
                    raise
                raise OwnershipUnavailable("cannot verify the owned probe") from exc
        finally:
            self._group.settle()
        return observation.result(self.receipt)


@contextmanager
def prepare_owned_probe(inputs: ProbeInputs, *, repository: Path, runtime: Path, delegation: Path, configure: Callable[[_ProbeGroup], None] | None = None) -> Iterator[PreparedOwnedProbe]:
    """Prepare in a fresh owned group. Never fall back to direct execution."""
    try:
        group = _ProbeGroup(delegation)
    except (OSError, ValueError, TypeError) as exc:
        raise OwnershipUnavailable("cannot establish the delegated probe group") from exc
    try:
        try:
            if configure is not None:
                configure(group)
            bound = PreparedOwnedProbe(_prepare(inputs, repository, runtime, group.directory, owned_launcher=group.launch), group)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
            raise OwnershipUnavailable("cannot prepare the owned probe") from exc
        yield bound
    finally:
        try:
            if group.settled is None:
                group.settle()
            group.discard()
        except (OSError, OwnershipUnavailable):
            with _retained_lock:
                _retained[group.identity] = group
