"""Internal, controller-owned preparation of isolated Python probe inputs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterator

from .security_utils import redact_string
from .verification_probes import MAX_PROBE_SOURCE_BYTES

_BWRAP = Path("/usr/bin/bwrap")
_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
_BOOTSTRAP = """
import hashlib, json, os, sys
status = None
if len(sys.argv) == 2:
    # Retain an isolated, trusted parent until the controller settles the
    # group. Otherwise PID namespace teardown can hide detached descendants.
    import ctypes, signal
    status = int(sys.argv[1])
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        sys.exit(125)
    child = os.fork()
    if child:
        os.close(0)
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        os.write(status, b'D%d\\n' % code)
        os.close(status)
        while True:
            signal.pause()
    os.write(status, b'R%d\\n' % os.getpid())
source = open('/input/probe.py', 'rb').read()
ready = json.load(open('/input/identity.json'))
ready['source_digest'] = hashlib.sha256(source).hexdigest()
ready['namespaces'] = {n: os.readlink('/proc/self/ns/'+n) for n in ('user','mnt','pid','net')}
print(json.dumps(ready), flush=True)
if os.read(0, 8) != b'release\\n':
    sys.exit(125)
os.close(0)
assert os.open('/dev/null', os.O_RDONLY) == 0
if status is not None:
    os.write(status, b'S\\n')
    os.close(status)
sys.path[:0] = ['/repo/src','/repo']
sys.argv = ['/input/probe.py']
exec(compile(source, sys.argv[0], 'exec'), {'__name__':'__main__','__file__':sys.argv[0]})
"""


class InputsUnavailable(RuntimeError):
    """The trusted helper could not prepare or attest the declared inputs."""


class NetworkUnavailable(InputsUnavailable):
    """No verified, invocation-local network is available for release."""


@dataclass(frozen=True)
class ProbeInputs:
    invocation: str
    repository: str
    commit: str
    source: bytes
    runtime_digest: str
    synthetic: bytes = b""


@dataclass(frozen=True)
class InputReceipt:
    invocation: str
    repository: str
    commit: str
    source_digest: str
    runtime_digest: str
    snapshot_digest: str
    synthetic_digest: str
    profile: str = "rootless-python-inputs-v1"


@dataclass(frozen=True)
class NetworkReceipt:
    """Observed by the controller and the isolated interpreter before release."""

    inputs: InputReceipt
    child_pid: int
    namespace: str
    profile: str = "private-loopback-v1"


def _observe_network(process: subprocess.Popen[bytes], inputs: InputReceipt, child_pid: int) -> NetworkReceipt:
    """Check the live namespace of this bubblewrap instance's private PID 1."""
    if type(child_pid) is not int or child_pid <= 0 or process.poll() is not None:
        raise NetworkUnavailable("missing network namespace owner")
    child = Path("/proc") / str(child_pid)
    try:
        if not re.search(rf"^PPid:\s+{process.pid}$", (child / "status").read_text(), re.MULTILINE):
            raise NetworkUnavailable("unrelated network namespace owner")
        namespace = os.readlink(child / "ns/net")
        if not re.fullmatch(r"net:\[[1-9]\d*\]", namespace) or namespace == os.readlink("/proc/self/ns/net"):
            raise NetworkUnavailable("shared or unknown network namespace")
        devices = (child / "net/dev").read_text().splitlines()[2:]
        if [row.partition(":")[0].strip() for row in devices] != ["lo"]:
            raise NetworkUnavailable("expected only private loopback")
        # The IPv6 table normally contains the loopback address and kernel
        # unreachable entries on lo. No route may use another interface.
        routes = (child / "net/route").read_text().splitlines()
        if not routes or not routes[0].startswith("Iface") or any(row.split()[:1] != ["lo"] for row in routes[1:]):
            raise NetworkUnavailable("unexpected IPv4 routing")
        try:
            routes6 = (child / "net/ipv6_route").read_text().splitlines()
        except FileNotFoundError:
            if (child / "net/if_inet6").exists():
                raise NetworkUnavailable("missing IPv6 routing evidence")
        else:
            if any(row.split()[-1:] != ["lo"] for row in routes6):
                raise NetworkUnavailable("unexpected IPv6 routing")
        return NetworkReceipt(inputs, child_pid, namespace)
    except (OSError, ValueError) as exc:
        raise NetworkUnavailable("cannot observe private network") from exc


def _input_digest(entries: Iterator[tuple[Path, int, bytes | None]]) -> str:
    digest = hashlib.sha256()
    for name, mode, data in entries:
        digest.update(os.fsencode(name) + b"\0")
        digest.update(mode.to_bytes(4, "big"))
        if data is not None:
            digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def tree_digest(root: Path) -> str:
    """Hash a plain input tree without accepting links, devices or sockets."""
    if not root.is_dir() or root.resolve() != root:
        raise InputsUnavailable("invalid or redirected input root")

    def entries() -> Iterator[tuple[Path, int, bytes | None]]:
        for path in sorted(root.rglob("*")):
            mode = path.lstat().st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise InputsUnavailable("unsupported input entry")
            yield path.relative_to(root), mode, path.read_bytes() if stat.S_ISREG(mode) else None

    return _input_digest(entries())


def _commit_entries(repository: Path, commit: str) -> Iterator[tuple[Path, int, bytes | None]]:
    """Read normalized entries from Git objects, without checkout filters or working files."""
    if repository.resolve() != repository or not re.fullmatch("[0-9a-f]{40}", commit):
        raise InputsUnavailable("invalid repository or commit")

    def git(*args: str, data: bytes = b"") -> bytes:
        return subprocess.run(["/usr/bin/git", "--no-replace-objects", *args], cwd=repository, env={**_ENV, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_LAZY_FETCH": "1"}, input=data, capture_output=True, check=True, timeout=30).stdout

    if git("cat-file", "-t", commit) != b"commit\n":
        raise InputsUnavailable("expected a commit")
    blobs = []
    for record in git("ls-tree", "-rz", commit).split(b"\0"):
        if not record:
            continue
        metadata, raw = record.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        name = raw.decode("utf-8")
        if kind != b"blob" or mode not in (b"100644", b"100755") or any(part in ("", ".", "..", ".git") for part in name.split("/")):
            raise InputsUnavailable("unsupported snapshot entry")
        blobs.append((Path(name), mode, oid))
    content = git("cat-file", "--batch", data=b"".join(oid + b"\n" for _, _, oid in blobs))
    offset = 0
    entries: dict[Path, tuple[int, bytes | None]] = {}
    for path, mode, oid in blobs:
        end = content.index(b"\n", offset)
        actual, kind, size = content[offset:end].split()
        start = end + 1
        offset = start + int(size) + 1
        blob = content[start : offset - 1]
        if actual != oid or kind != b"blob" or content[offset - 1 : offset] != b"\n" or hashlib.sha1(b"blob " + size + b"\0" + blob).hexdigest().encode() != oid:
            raise InputsUnavailable("invalid snapshot blob")
        for parent in path.parents:
            if parent != Path("."):
                entries[parent] = stat.S_IFDIR | 0o755, None
        entries[path] = int(mode, 8), blob
    if offset != len(content):
        raise InputsUnavailable("unexpected snapshot data")
    for path in sorted(entries):
        yield path, *entries[path]


def snapshot_digest(repository: Path, commit: str) -> str:
    """Predict the exact checkout digest before admission without creating a worktree."""
    return _input_digest(_commit_entries(repository, commit))


def _snapshot(repository: Path, commit: str, target: Path) -> None:
    for name, mode, data in _commit_entries(repository, commit):
        path = target / name
        if data is None:
            path.mkdir()
        else:
            with path.open("xb") as output:
                output.write(data)
        path.chmod(stat.S_IMODE(mode))


class PreparedInputs:
    """One-shot release. The caller owns the released process inside the context."""

    def __init__(self, process: subprocess.Popen[bytes], receipt: InputReceipt, network: NetworkReceipt):
        self._process = process
        self._receipt = receipt
        self._network = network
        self._consumed = False

    @property
    def receipt(self) -> InputReceipt:
        return self._receipt

    @property
    def network(self) -> NetworkReceipt:
        return self._network

    def verify_ready(self, expected: InputReceipt, network: NetworkReceipt) -> None:
        if self._receipt != expected or self._process.poll() is not None:
            raise InputsUnavailable("prepared identity unavailable or mismatched")
        if network != self._network or _observe_network(self._process, expected, self._network.child_pid) != self._network:
            raise NetworkUnavailable("network identity unavailable or mismatched")

    def release(self, expected: InputReceipt, network: NetworkReceipt, *, before_release: Callable[[], None] | None = None) -> subprocess.Popen[bytes]:
        if self._consumed:
            raise InputsUnavailable("release already consumed")
        self._consumed = True
        self.verify_ready(expected, network)
        stream = self._process.stdin
        assert stream is not None
        if before_release is not None:
            before_release()
        try:
            stream.write(b"release\n")
            stream.close()
            self._process.stdin = None
        except OSError as exc:
            raise InputsUnavailable("release failed") from exc
        return self._process


def _readable_pipes(channels: list[int], timeout: float) -> list[int]:
    # A busy controller can own pipes above select()'s FD_SETSIZE. poll
    # also reports hangup so the caller can drain data and verify EOF.
    with selectors.PollSelector() as selector:
        for fd in channels:
            selector.register(fd, selectors.EVENT_READ)
        return [key.fd for key, _ in selector.select(timeout)]


def _ready(process: subprocess.Popen[bytes], receipt: InputReceipt) -> object:
    assert process.stdout is not None
    if not _readable_pipes([process.stdout.fileno()], 15):
        raise NetworkUnavailable("private namespace launch timed out")
    line = os.read(process.stdout.fileno(), 4096)
    if not line.endswith(b"\n"):
        # No release has been sent. Only the trusted bootstrap can have
        # produced stderr. Keep a bounded, redacted setup diagnostic.
        detail = ""
        if process.stderr is not None and _readable_pipes([process.stderr.fileno()], 0):
            detail = redact_string(os.read(process.stderr.fileno(), 1024).decode(errors="replace")).strip()
        raise NetworkUnavailable(f"private namespace launch unavailable: {detail}")
    report = json.loads(line)
    if not isinstance(report, dict) or line != json.dumps(report).encode() + b"\n":
        raise InputsUnavailable("malformed readiness")
    namespaces = report.pop("namespaces", None)
    network = namespaces.pop("net", None) if isinstance(namespaces, dict) else None
    if report != asdict(receipt) or not isinstance(namespaces, dict) or set(namespaces) != {"user", "mnt", "pid"}:
        raise InputsUnavailable("input identity mismatch")
    for name, value in namespaces.items():
        if not isinstance(value, str) or not re.fullmatch(name + r":\[\d+\]", value) or value == os.readlink("/proc/self/ns/" + name):
            raise InputsUnavailable("private namespace unavailable")
    return network


def _prepare(inputs: ProbeInputs, repository: Path, runtime: Path, root: Path, *, owned_launcher: Callable[[list[str], dict[str, str], int], subprocess.Popen[bytes]] | None = None) -> PreparedInputs:
    if os.geteuid() == 0 or _BWRAP.is_symlink() or _BWRAP.stat().st_mode & (stat.S_ISUID | stat.S_ISGID) or _BWRAP.stat().st_uid != 0:
        raise InputsUnavailable("rootless bubblewrap required")
    if not re.fullmatch("[a-zA-Z0-9._-]{1,128}", inputs.invocation) or not re.fullmatch("[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", inputs.repository):
        raise InputsUnavailable("invalid invocation identity")
    if not isinstance(inputs.source, bytes) or not isinstance(inputs.synthetic, bytes) or not 0 < len(inputs.source) <= MAX_PROBE_SOURCE_BYTES or not inputs.source.decode().strip():
        raise InputsUnavailable("invalid source")
    if not isinstance(runtime, Path) or not isinstance(repository, Path):
        raise InputsUnavailable("expected local input paths")
    if tree_digest(runtime) != inputs.runtime_digest:
        raise InputsUnavailable("unverified runtime")
    private = root / "runtime"
    shutil.copytree(runtime, private, symlinks=True)
    if tree_digest(private) != inputs.runtime_digest or not (private / "usr/bin/python3").is_file():
        raise InputsUnavailable("invalid private runtime")
    snapshot, files = root / "snapshot", root / "inputs"
    snapshot.mkdir()
    files.mkdir()
    _snapshot(repository, inputs.commit, snapshot)
    receipt = InputReceipt(inputs.invocation, inputs.repository, inputs.commit, hashlib.sha256(inputs.source).hexdigest(), inputs.runtime_digest, tree_digest(snapshot), hashlib.sha256(inputs.synthetic).hexdigest())
    (files / "identity.json").write_text(json.dumps(asdict(receipt)))
    (files / "probe.py").write_bytes(inputs.source)
    (files / "synthetic").write_bytes(inputs.synthetic)
    argv = [
        str(_BWRAP),
        "--unshare-user",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-net",
        "--new-session",
        "--die-with-parent",
        "--ro-bind",
        str(private),
        "/",
        "--ro-bind",
        str(snapshot),
        "/repo",
        "--ro-bind",
        str(files),
        "/input",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/tmp/home",
        "--dir",
        "/tmp/cache",
        "--chdir",
        "/repo",
        "--",
        "/usr/bin/python3",
        "-I",
        "-S",
        "-B",
        "-c",
        _BOOTSTRAP,
    ]
    # This private setup channel is consumed by bubblewrap before exec. Even
    # the trusted interpreter cannot choose which process we inspect.
    with tempfile.TemporaryFile() as info:
        argv[1:1] = ["--info-fd", str(info.fileno())]
        environment = {**_ENV, "HOME": "/tmp/home", "TMPDIR": "/tmp", "XDG_CACHE_HOME": "/tmp/cache"}
        if owned_launcher is None:
            process = subprocess.Popen(argv, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True, pass_fds=(info.fileno(),))
        else:
            process = owned_launcher(argv, environment, info.fileno())
        try:
            namespace = _ready(process, receipt)
            try:
                info.seek(0)
                metadata = json.loads(info.read(4096))
                if not isinstance(metadata, dict) or "child-pid" not in metadata:
                    raise NetworkUnavailable("missing launcher metadata")
                network = _observe_network(process, receipt, metadata["child-pid"])
                if network.namespace != namespace:
                    raise NetworkUnavailable("interpreter and launcher network mismatch")
            except (OSError, ValueError) as exc:
                raise NetworkUnavailable("invalid launcher network evidence") from exc
            return PreparedInputs(process, receipt, network)
        except BaseException:
            if owned_launcher is None:
                _stop(process)
            raise


def _stop(process: subprocess.Popen[bytes]) -> None:
    with process:
        if process.poll() is None:
            process.kill()


@contextmanager
def prepare_inputs(inputs: ProbeInputs, *, repository: Path, runtime: Path) -> Iterator[PreparedInputs]:
    """Keep private inputs alive only for the lifetime of this launch."""
    with tempfile.TemporaryDirectory(prefix="probe-input-") as directory:
        try:
            prepared = _prepare(inputs, repository, runtime, Path(directory))
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            raise InputsUnavailable("could not establish private probe inputs") from exc
        try:
            yield prepared
        finally:
            _stop(prepared._process)
