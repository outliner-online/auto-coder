"""Internal, controller-owned preparation of isolated Python probe inputs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import shutil
import stat
import subprocess
import tempfile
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
source = open('/input/probe.py', 'rb').read()
ready = json.load(open('/input/identity.json'))
ready['source_digest'] = hashlib.sha256(source).hexdigest()
ready['namespaces'] = {n: os.readlink('/proc/self/ns/'+n) for n in ('user','mnt','pid')}
print(json.dumps(ready), flush=True)
if os.read(0, 8) != b'release\\n':
    sys.exit(125)
os.close(0)
assert os.open('/dev/null', os.O_RDONLY) == 0
sys.path[:0] = ['/repo/src','/repo']
sys.argv = ['/input/probe.py']
exec(compile(source, sys.argv[0], 'exec'), {'__name__':'__main__','__file__':sys.argv[0]})
"""


class InputsUnavailable(RuntimeError):
    """The trusted helper could not prepare or attest the declared inputs."""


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


def tree_digest(root: Path) -> str:
    """Hash a plain input tree without accepting links, devices or sockets."""
    if not root.is_dir() or root.resolve() != root:
        raise InputsUnavailable("invalid or redirected input root")
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        mode = path.lstat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise InputsUnavailable("unsupported input entry")
        digest.update(os.fsencode(path.relative_to(root)) + b"\0")
        digest.update(mode.to_bytes(4, "big"))
        if stat.S_ISREG(mode):
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _snapshot(repository: Path, commit: str, target: Path) -> None:
    """Materialize blobs from commit objects, without checkout filters or working files."""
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
        blobs.append((target / name, mode, oid))
    content = git("cat-file", "--batch", data=b"".join(oid + b"\n" for _, _, oid in blobs))
    offset = 0
    for path, mode, oid in blobs:
        end = content.index(b"\n", offset)
        actual, kind, size = content[offset:end].split()
        start = end + 1
        offset = start + int(size) + 1
        blob = content[start : offset - 1]
        if actual != oid or kind != b"blob" or content[offset - 1 : offset] != b"\n" or hashlib.sha1(b"blob " + size + b"\0" + blob).hexdigest().encode() != oid:
            raise InputsUnavailable("invalid snapshot blob")
        path.parent.mkdir(exist_ok=True, parents=True)
        with path.open("xb") as output:
            output.write(blob)
        path.chmod(0o755 if mode == b"100755" else 0o644)
    if offset != len(content):
        raise InputsUnavailable("unexpected snapshot data")


class PreparedInputs:
    """One-shot release. The caller owns the released process inside the context."""

    def __init__(self, process: subprocess.Popen[bytes], receipt: InputReceipt):
        self._process = process
        self._receipt = receipt
        self._consumed = False

    @property
    def receipt(self) -> InputReceipt:
        return self._receipt

    def release(self, expected: InputReceipt) -> subprocess.Popen[bytes]:
        if self._consumed:
            raise InputsUnavailable("release already consumed")
        self._consumed = True
        if self._receipt != expected or self._process.poll() is not None:
            raise InputsUnavailable("prepared identity unavailable or mismatched")
        stream = self._process.stdin
        assert stream is not None
        try:
            stream.write(b"release\n")
            stream.close()
            self._process.stdin = None
        except OSError as exc:
            raise InputsUnavailable("release failed") from exc
        return self._process


def _ready(process: subprocess.Popen[bytes], receipt: InputReceipt) -> None:
    assert process.stdout is not None
    if not select.select([process.stdout], [], [], 15)[0]:
        raise InputsUnavailable("input readiness timed out")
    line = os.read(process.stdout.fileno(), 4096)
    if not line.endswith(b"\n"):
        # No release has been sent. Only the trusted bootstrap can have
        # produced stderr. Keep a bounded, redacted setup diagnostic.
        detail = ""
        if process.stderr is not None and select.select([process.stderr], [], [], 0)[0]:
            detail = redact_string(os.read(process.stderr.fileno(), 1024).decode(errors="replace")).strip()
        raise InputsUnavailable(f"missing input readiness: {detail}")
    report = json.loads(line)
    if not isinstance(report, dict) or line != json.dumps(report).encode() + b"\n":
        raise InputsUnavailable("malformed readiness")
    namespaces = report.pop("namespaces", None)
    if report != asdict(receipt) or not isinstance(namespaces, dict) or set(namespaces) != {"user", "mnt", "pid"}:
        raise InputsUnavailable("input identity mismatch")
    for name, value in namespaces.items():
        if not isinstance(value, str) or not re.fullmatch(name + r":\[\d+\]", value) or value == os.readlink("/proc/self/ns/" + name):
            raise InputsUnavailable("private namespace unavailable")


def _prepare(inputs: ProbeInputs, repository: Path, runtime: Path, root: Path) -> PreparedInputs:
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
    process = subprocess.Popen(argv, env={**_ENV, "HOME": "/tmp/home", "TMPDIR": "/tmp", "XDG_CACHE_HOME": "/tmp/cache"}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True)
    try:
        _ready(process, receipt)
        return PreparedInputs(process, receipt)
    except BaseException:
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
