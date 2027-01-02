"""Fixed broker payload executed by the pinned sandbox's isolated Python."""

import base64
import hashlib
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

REGULAR_MODES = {"100644", "100755"}
TREE_LEAF_MODES = REGULAR_MODES | {"120000", "160000"}
_GIT_RECORD_TIMEOUT = 30
GIT_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}


def valid_path(name: str) -> bool:
    return name.isprintable() and len(name.encode()) <= 4096 and "\\" not in name and all(part not in {"", ".", ".."} and part.casefold() != ".git" for part in name.split("/"))


def _verify_mounts() -> None:
    allowed_files = {"/", "/etc/hosts", "/etc/hostname", "/etc/resolv.conf"}
    kernel_filesystems = {"proc", "sysfs", "cgroup", "cgroup2", "tmpfs", "devpts", "mqueue"}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        mount = fields[4]
        fs_type = fields[fields.index("-") + 1]
        if mount in allowed_files or mount == "/tmp" and fs_type == "tmpfs":
            continue
        if fs_type in kernel_filesystems and any(mount == path or mount.startswith(path + "/") for path in ("/proc", "/sys", "/dev")):
            continue
        raise RuntimeError("Unexpected sandbox mount")
    for path in ("/var/run/docker.sock", "/run/docker.sock"):
        if os.path.lexists(path):
            raise RuntimeError("Unexpected sandbox control socket")


def _git_bytes(workspace: Path, *arguments: str, stdin=None) -> bytes:
    return subprocess.check_output(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "init.templateDir=", *arguments],
        cwd=workspace,
        stdin=stdin,
        timeout=60,
        env=GIT_ENV,
    )


def _git(workspace: Path, *arguments: str) -> str:
    return _git_bytes(workspace, *arguments).decode().strip()


def _git_records(workspace: Path, separator: bytes, *arguments: str):
    deadline = time.monotonic() + _GIT_RECORD_TIMEOUT
    output = bytearray()
    # poll handles high pipe numbers without needing another descriptor.
    with selectors.PollSelector() as selector, subprocess.Popen(["/usr/bin/git", *arguments], cwd=workspace, stdout=subprocess.PIPE, env=GIT_ENV) as git:
        assert git.stdout is not None
        try:
            selector.register(git.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise RuntimeError("Pinned Git object enumeration timed out")
                chunk = os.read(git.stdout.fileno(), 64 * 1024)
                if not chunk:
                    break
                output.extend(chunk)
                while (end := output.find(separator)) >= 0:
                    if end > 8192:
                        raise RuntimeError("Pinned Git record is too long")
                    yield bytes(output[:end])
                    del output[: end + 1]
                if len(output) > 8192:
                    raise RuntimeError("Pinned Git record is too long")
            if output:
                raise RuntimeError("Truncated Git object record")
            if git.wait(timeout=max(0, deadline - time.monotonic())):
                raise RuntimeError("Could not enumerate the bounded Git tree")
        finally:
            if git.poll() is None:
                git.kill()


def tree_entries(workspace: Path, commit: str) -> dict[str, tuple[str, str]]:
    """Read exact Git leaf and tree entries, with blob sizes before expansion."""
    entries: dict[str, tuple[str, str]] = {}
    for record in _git_records(workspace, b"\0", "ls-tree", "-r", "-t", "-l", "-z", commit):
        header, name = record.decode().split("\t", 1)
        mode, _, oid, _ = header.split()
        if not valid_path(name) or mode not in TREE_LEAF_MODES | {"040000"} or not re.fullmatch(r"[0-9a-f]{40}", oid):
            raise RuntimeError("Unsupported path or object in the pinned Git tree")
        entries[name] = (mode, oid)
    return entries


def dependency_inputs(workspace: Path, entries: dict[str, tuple[str, str]], pattern: str, expected: dict[str, str] | None = None):
    """Stream regular Git blobs for both clean preparation and independent admission."""
    selected = {name: (mode, oid) for name, (mode, oid) in entries.items() if re.fullmatch(pattern, Path(name).name)}
    if any(mode == "160000" for mode, _ in entries.values()) or len({name.casefold() for name in selected}) != len(selected) or (expected is not None and set(selected) != set(expected)):
        raise RuntimeError("Pinned dependency inventory does not match prepared stock")
    for name, (mode, oid) in selected.items():
        if mode not in REGULAR_MODES or int(_git(workspace, "cat-file", "-s", oid)) > 32 * 1024 * 1024:
            raise RuntimeError("Unsupported pinned dependency input")
        yield name, _git_bytes(workspace, "cat-file", "blob", oid)


def verify_dependency_inventory(workspace: Path, entries: dict[str, tuple[str, str]], pattern: str, expected: dict[str, str]) -> None:
    for name, data in dependency_inputs(workspace, entries, pattern, expected):
        if hashlib.sha256(data).hexdigest() != expected[name]:
            raise RuntimeError("Pinned dependency bytes do not match prepared stock")


def verify_successor(workspace: Path, commit: str, parent: str, tree: str) -> None:
    """Check the actual object, independent of grafts and shallow revision walks."""
    header = _git_bytes(workspace, "cat-file", "commit", commit).split(b"\n\n", 1)[0].split(b"\n")
    if [line for line in header if line.startswith(b"parent ")] != [b"parent " + parent.encode("ascii")] or header[0] != b"tree " + tree.encode("ascii"):
        raise RuntimeError("Pinned repair source contradicts the native successor")


def _prepare(root: Path, commit: str, disposable: frozenset[str], *, wire: bool = False, parent: str = "", successor_tree: str = "", stock: tuple[str, dict[str, str]] | None = None, merge_tree: str = "") -> None:
    workspace = root / "checkout"
    pack = root / "source.pack"
    workspace.mkdir()
    _git(workspace, "init", "--quiet", "--object-format=sha1")
    (workspace / ".git/shallow").write_text(commit + "\n", encoding="ascii")
    with pack.open("rb") as source:
        _git_bytes(workspace, "index-pack", "--strict", "--stdin", stdin=source)
    pack.unlink()
    if _git(workspace, "cat-file", "-t", commit) != "commit":
        raise RuntimeError("Source pack omitted the pinned Git commit")
    entries = tree_entries(workspace, commit)
    if parent:
        verify_successor(workspace, commit, parent, successor_tree)
    expected = {commit, _git(workspace, "rev-parse", f"{commit}^{{tree}}")} | {oid for mode, oid in entries.values() if mode != "160000"}
    if merge_tree:
        entries = tree_entries(workspace, merge_tree)
        expected.update(oid for mode, oid in entries.values() if mode != "160000")
        expected.add(merge_tree)
    present = {record.decode("ascii") for record in _git_records(workspace, b"\n", "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")}
    if present != expected:
        raise RuntimeError("Source pack object inventory differs from the pinned commit and tree")
    _git(workspace, "fsck", "--strict", "--no-reflogs", commit, *([merge_tree] if merge_tree else []))
    if stock is not None:
        verify_dependency_inventory(workspace, entries, *stock)
    tracked = {name: mode for name, (mode, _) in entries.items() if mode != "040000"}
    _git(workspace, "checkout", "--quiet", "--detach", commit)
    if _git(workspace, "rev-parse", "HEAD") != commit or _git(workspace, "remote") or _git(workspace, "status", "--porcelain"):
        raise RuntimeError("Pinned checkout verification failed")
    if merge_tree:
        _git(workspace, "read-tree", "--reset", "-u", merge_tree)
    retained = {name for name in tracked if disposable.intersection(Path(name).parts)}
    gitlinks = {name for name, mode in tracked.items() if mode == "160000"}
    snapshot = _snapshot(workspace, commit, disposable, retained, gitlinks)
    if {name: entry[0] for name, entry in snapshot.items()} != tracked:
        raise RuntimeError("Materialized checkout does not match the pinned Git tree")
    if wire:
        _emit_snapshot(snapshot)
    else:
        _emit(snapshot)


def _stop_workload(uid: int) -> None:
    # Execd and the inert init are trusted root control processes. Terminate
    # even detached workload processes before reading files. A pidfd prevents
    # a recycled PID from becoming the target of a signal.
    if os.geteuid() != 0 or uid != 1000:
        raise RuntimeError("Unsupported sandbox collection identity")
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        active = False
        for process in Path("/proc").iterdir():
            if not process.name.isdecimal():
                continue
            try:
                fd = os.pidfd_open(int(process.name))
            except ProcessLookupError:
                continue
            try:
                status = (process / "status").read_text().splitlines()
                ids = next(line for line in status if line.startswith("Uid:")).split()[1:]
                state = next(line for line in status if line.startswith("State:")).split()[1]
                if str(uid) in ids and state != "Z":
                    active = True
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
            except (FileNotFoundError, ProcessLookupError):
                continue
            finally:
                os.close(fd)
        if not active:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("Sandbox workload writers are still active")
    os.setgroups([])
    os.setgid(uid)
    os.setuid(uid)


def _verify_head(workspace: Path, commit: str) -> None:
    metadata = workspace / ".git"
    head = metadata / "HEAD"
    if workspace.is_symlink() or workspace.parent.is_symlink() or metadata.is_symlink() or not stat.S_ISREG(head.lstat().st_mode):
        raise RuntimeError("Invalid checkout or HEAD")
    with head.open("rb") as ref:
        if ref.read(42) != commit.encode() + b"\n":
            raise RuntimeError("Pinned HEAD changed")


def _regular_file(path: Path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(descriptor, "rb")
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
        stream.close()
        raise RuntimeError("Result contains an unsupported regular file")
    return stream, info


def valid_test_log_path(name: str) -> bool:
    return bool(re.fullmatch(r"(?:client|server)/logs/(?:test-[a-z0-9-]{1,80}|log-service)\.log", name))


def _check_disposable_logs(workspace: Path, names: frozenset[str] | set[str]) -> None:
    for name in sorted(names):
        if not valid_test_log_path(name):
            raise RuntimeError("Invalid disposable test log path")
        relative = Path(name)
        for parent in reversed(relative.parents):
            try:
                info = (workspace / parent).lstat()
            except FileNotFoundError:
                break
            if not stat.S_ISDIR(info.st_mode):
                raise RuntimeError(f"Disposable test log crosses an unsafe parent: {name}")
        try:
            stream, info = _regular_file(workspace / relative)
        except FileNotFoundError:
            continue
        with stream:
            if info.st_mode & 0o111:
                raise RuntimeError(f"Disposable test log is executable: {name}")


def _snapshot(workspace: Path, commit: str, disposable: frozenset[str], retained: set[str], gitlinks: set[str], test_logs: frozenset[str] | set[str] = frozenset()) -> dict[str, tuple[str, int, str]]:
    _verify_head(workspace, commit)
    _check_disposable_logs(workspace, test_logs)
    entries: dict[str, tuple[str, int, str]] = {}
    retained_parents = {str(parent) for name in retained for parent in Path(name).parents}
    for directory, subdirs, files in os.walk(workspace, followlinks=False, onerror=_raise_walk_error):
        for name in subdirs + files:
            path = Path(directory) / name
            relative = path.relative_to(workspace).as_posix()
            if relative in test_logs:
                continue
            if relative == ".git":
                subdirs.remove(name)
                continue
            if relative not in retained and relative not in retained_parents and disposable.intersection(path.relative_to(workspace).parts):
                if name in subdirs:
                    subdirs.remove(name)
                continue
            if not valid_path(relative):
                raise RuntimeError("Checkout contains an unsafe path")
            info = path.lstat()
            if relative in gitlinks:
                if not stat.S_ISDIR(info.st_mode) or any(path.iterdir()):
                    raise RuntimeError("Pinned submodule placeholder changed")
                subdirs.remove(name)
                entries[relative] = ("160000", 0, "")
            elif stat.S_ISLNK(info.st_mode):
                target = os.fsencode(os.readlink(path))
                entries[relative] = ("120000", len(target), hashlib.sha256(target).hexdigest())
                if name in subdirs:
                    subdirs.remove(name)
            elif stat.S_ISREG(info.st_mode):
                stream, opened = _regular_file(path)
                with stream:
                    digest = hashlib.sha256()
                    remaining = opened.st_size
                    while remaining:
                        chunk = stream.read(min(remaining, 64 * 1024))
                        if not chunk:
                            raise RuntimeError("Checkout file changed during scan")
                        remaining -= len(chunk)
                        digest.update(chunk)
                    if stream.read(1):
                        raise RuntimeError("Checkout file changed during scan")
                entries[relative] = ("100755" if opened.st_mode & stat.S_IXUSR else "100644", opened.st_size, digest.hexdigest())
            elif not stat.S_ISDIR(info.st_mode):
                raise RuntimeError("Checkout contains a special file")
    return entries


def _read_slice(workspace: Path, commit: str, name: str, offset: int, length: int) -> str:
    _verify_head(workspace, commit)
    if not valid_path(name) or offset < 0 or not 0 < length <= 256 * 1024:
        raise RuntimeError("Invalid sparse read selection")
    relative = Path(name)
    if any(not stat.S_ISDIR((workspace / parent).lstat().st_mode) for parent in reversed(relative.parents)):
        raise RuntimeError("Sparse read crosses an unsafe parent")
    stream, info = _regular_file(workspace / relative)
    with stream:
        if offset + length > info.st_size:
            raise RuntimeError("Sparse read exceeds file size")
        stream.seek(offset)
        body = stream.read(length)
    if len(body) != length:
        raise RuntimeError("Sparse result changed during read")
    return base64.b64encode(body).decode("ascii")


def _emit(value: object) -> None:
    encoded = json.dumps(value, separators=(",", ":"), sort_keys=True)
    for offset in range(0, len(encoded), 16 * 1024):
        print(encoded[offset : offset + 16 * 1024], flush=True)


def _emit_snapshot(entries, *, stream=None):
    for name in sorted(entries):
        print(json.dumps([name, entries[name]], separators=(",", ":")), file=stream, flush=True)
    print("null", file=stream, flush=True)


def _load_policy(path: Path, expected: str):
    digest = hashlib.sha256()
    records: list[set[str]] = [set(), set(), set(), set()]
    stream, _ = _regular_file(path)
    with stream:
        while line := stream.readline(32769):
            if len(line) > 32768 or not line.endswith(b"\n"):
                raise RuntimeError("Invalid scan policy framing")
            digest.update(line)
            index, name = json.loads(line)
            if type(index) is not int or not 0 <= index < len(records) or not isinstance(name, str) or not valid_path(name) or name in records[index]:
                raise RuntimeError("Invalid scan policy record")
            records[index].add(name)
    if digest.hexdigest() != expected:
        raise RuntimeError("Scan policy digest mismatch")
    return records


def _raise_walk_error(error: OSError) -> None:
    raise error


def valid_test_env_name(name: str) -> bool:
    reserved_prefixes = (
        "AUTO_CODER_",
        "CODEX_",
        "GIT_",
        "GH_",
        "GITHUB_",
        "NODE_",
        "NPM_",
        "PYTHON",
        "LD_",
        "DYLD_",
        "BASH_",
        "DOCKER_",
        "EXECD_",
        "AWS_",
        "GOOGLE_",
        "OPENAI_",
        "AZURE_",
        "KUBECONFIG",
        "XDG_",
        "SSH_",
        "HTTP_",
        "HTTPS_",
        "SSL_",
        "SERVER_TEST_",
        "PERL",
        "RUBY",
        "JAVA",
        "JDK_",
        "VIRTUAL_ENV",
        "BUNDLE_",
        "GEM_",
        "ZDOTDIR",
        "GCONV_",
        "LOCPATH",
        "GLIBC_",
        "MALLOC_",
    )
    reserved_names = {"PATH", "HOME", "TMP", "TMPDIR", "SHELL", "ENV", "IFS", "CDPATH", "SHELLOPTS", "BASHOPTS", "NODE", "NODE_PATH", "ALL_PROXY", "NO_PROXY"}
    return bool(re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", name)) and name not in reserved_names and not name.startswith(reserved_prefixes) and not re.search(r"TOKEN|PASSWORD|SECRET|PRIVATE|CREDENTIAL|CONFIG|COOKIE|COMMAND|PROXY", name)


def _require_image_owned(path: Path) -> None:
    if path.resolve(strict=True) != path or any(item.stat().st_uid != 0 or item.stat().st_mode & 0o022 for item in (path, *path.parents)):
        raise RuntimeError("Test profile files must be image-owned")


def _test_environment(path: Path, names: list[str]) -> dict[str, str]:
    if not names:
        return {}
    _require_image_owned(path)
    stream, _ = _regular_file(path)
    with stream:
        raw = stream.read(8193)
    if len(raw) > 8192:
        raise RuntimeError("Image test environment exceeds its file budget")
    pairs = json.loads(raw, object_pairs_hook=list)
    if not raw.lstrip().startswith(b"{") or not isinstance(pairs, list) or len(pairs) != len(names):
        raise RuntimeError("Invalid image test environment")
    result: dict[str, str] = {}
    for name, value in pairs:
        if name not in names or name in result or not valid_test_env_name(name) or not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._:/@+-]{1,256}", value):
            raise RuntimeError("Invalid image test environment entry")
        if name.endswith("_KEY") and not value.startswith(("synthetic-", "dummy-")):
            raise RuntimeError("Test keys must be synthetic placeholders")
        result[name] = value
    return result


def check_codex_distribution(binary: Path, cwd: Path, home: Path, *, immutable_to_caller: bool = False) -> Path:
    """Probe the companion associated with the exact native executable."""
    try:
        native = binary.resolve(strict=True)
        companion = native.with_name("codex-code-mode-host").resolve(strict=True)
        if native.samefile(companion) or companion.parent != native.parent:
            raise ValueError("Companion is outside the executable directory")
        for executable in (native, companion):
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise ValueError("Package executable is unavailable")
        if immutable_to_caller and any(os.access(path, os.W_OK) for path in {native, companion, *native.parents}):
            raise ValueError("Workload can replace a package executable")
        subprocess.run(
            [str(companion), "--help"],
            cwd=cwd,
            env={"PATH": "/usr/bin:/bin", "HOME": str(home)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=True,
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Codex requires a runnable code-mode host beside the resolved native executable") from exc
    return native


def _resource_sample(cgroup: Path) -> list[int]:
    quota, period = (cgroup / "cpu.max").read_text().split()
    events = dict(line.split() for line in (cgroup / "memory.events").read_text().splitlines())
    return [int(quota), int(period), int((cgroup / "memory.max").read_text()), int(events["oom"]), int(events["oom_kill"])]


def main() -> None:
    mode, directory, commit, argument = sys.argv[1:]
    root = Path(directory)
    _verify_mounts()
    if mode == "resources":
        if os.geteuid() != 0 or "0::/" not in Path("/proc/self/cgroup").read_text().splitlines():
            raise RuntimeError("Expected a private cgroup v2 namespace")
        _emit(_resource_sample(Path("/sys/fs/cgroup")))
        return
    if mode == "dependency-stock":
        if os.geteuid() != 0:
            raise RuntimeError("Stock attestation requires the control UID")
        path = Path("/opt/auto-coder/dependency-stock.json")
        _require_image_owned(path)
        stream, _ = _regular_file(path)
        with stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise RuntimeError("Stock attestation exceeds its budget")
        print(json.dumps({"architecture": os.uname().machine, "attestation": json.loads(raw)}))
        return
    if mode in {"seal-instance", "verify-instance"}:
        if os.geteuid() != 0 or not re.fullmatch(r"[0-9a-f]{32}", argument):
            raise RuntimeError("Invalid trusted instance marker")
        marker = Path("/.autocoder-instance-" + argument)
        if mode == "seal-instance":
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
            os.close(fd)
        else:
            info = marker.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o400:
                raise RuntimeError("Retained instance marker changed")
            _stop_workload(1000)
        return
    if mode in {"collect", "quiesce", "read-changes"}:
        _stop_workload(1000)
    if os.geteuid() != 1000:
        raise RuntimeError("Fixture operations require the non-root workload UID")
    if mode == "codex-distribution":
        _emit(str(check_codex_distribution(Path("/usr/local/bin/codex"), root, root / "home", immutable_to_caller=True)))
    elif mode == "init":
        root.mkdir(mode=0o700)
        (root / "home").mkdir(mode=0o700)
        (root / "tmp").mkdir(mode=0o700)
    elif mode == "executor-home":
        home = Path(argument)
        if home.parent != Path("/home/node") or home.parent.resolve(strict=True) != home.parent:
            raise RuntimeError("Fixture image has no canonical executor home parent")
        home.mkdir(mode=0o700)
        (home / ".codex").mkdir(mode=0o700)
    elif mode == "prepare-stock":
        disposable, pattern, expected, parent, successor_tree = json.loads(argument)
        _prepare(root, commit, frozenset(disposable), wire=True, parent=parent, successor_tree=successor_tree, stock=(pattern, expected))
    elif mode == "prepare-successor":
        disposable, parent, successor_tree = json.loads(argument)
        _prepare(root, commit, frozenset(disposable), wire=True, parent=parent, successor_tree=successor_tree)
    elif mode == "prepare-conflict":
        disposable, parent, successor_tree, stock, merge_tree = json.loads(argument)
        _prepare(root, commit, frozenset(disposable), wire=True, parent=parent, successor_tree=successor_tree, stock=stock, merge_tree=merge_tree)
    elif mode == "prepare":
        _prepare(root, commit, frozenset(json.loads(argument)), wire=True)
    elif mode == "test":
        workspace = root / "checkout"
        script = workspace / "scripts/test.sh"
        if not script.is_file() or not (workspace / argument).is_file():
            raise RuntimeError("Fixture test files are missing")
        test = subprocess.run(
            ["/bin/bash", "scripts/test.sh", argument],
            cwd=workspace,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=45,
            env={"PATH": "/usr/bin:/bin", "HOME": str(root / "home"), "TMPDIR": str(root / "tmp")},
        )
        print(test.returncode)
    elif mode in {"profile-test", "image-test-setup"}:
        workspace = root / "checkout"
        _verify_head(workspace, commit)
        environment = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(root / "home"), "TMPDIR": str(root / "tmp")}
        if mode == "image-test-setup":
            helper = Path("/opt/auto-coder/prepare-tests")
            _require_image_owned(helper)
            argv = [str(helper)]
            timeout = 45
        else:
            script, cases, timeout, files_only, env_names = json.loads(argument)
            environment["NODE_ENV"] = "test"
            environment.update(_test_environment(Path("/opt/auto-coder/test-env.json"), env_names))
            if files_only:
                environment["SERVER_TEST_FILES_ONLY"] = "1"
            argv = ["/bin/bash", str(workspace / script), *(str(workspace / name) for name in cases)]
        with TemporaryDirectory(dir=root) as private:
            environment.update(HOME=private, TMPDIR=private, npm_config_offline="true")
            result = subprocess.run(argv, cwd=workspace, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout, env=environment, check=mode == "image-test-setup")
        if mode == "profile-test":
            print(result.returncode)
    elif mode == "collect":
        disposable, retained, gitlinks, test_logs = _load_policy(root / "scan-policy", argument)
        _emit_snapshot(_snapshot(root / "checkout", commit, frozenset(disposable), retained, gitlinks, test_logs))
    elif mode == "read-changes":
        _emit(_read_slice(root / "checkout", commit, *json.loads(argument)))


if __name__ == "__main__":
    main()
