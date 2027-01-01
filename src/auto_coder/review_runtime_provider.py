"""Operator-configured local review runtime launcher (also runs standalone)."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import current_thread, main_thread
from time import monotonic, sleep
from typing import Iterator

LAUNCHER = "review_runtime_provider.py"
DESCRIPTOR = "review-runtime-provider.json"
CONFIG = "AUTO_CODER_REVIEW_RUNTIME_PROVIDERS"
GRANT = "review-runtime-scratch.json"
SLOT_COUNT = 16
SCRATCH_LIMIT = 48
RELEASED_FAILURE = 3
CHECKS_FAILED = 4
_SCRATCH = "AUTO_CODER_REVIEW_SCRATCH"
_SLOT = "AUTO_CODER_REVIEW_SLOT"
_COUNT = "AUTO_CODER_REVIEW_SLOT_COUNT"
_RECORD_LIMIT = 16384
_EXPORT = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_CHECK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_RESERVED = {"PATH", "HOME", "TMPDIR", "CI", "BASH_ENV", "ENV", "NODE_OPTIONS", "NODE_PATH", "PYTHONPATH", "PYTHONHOME"}


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _read_object(path: Path, limit: int) -> dict[str, object]:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_size > limit:
            raise ValueError("invalid JSON file type, owner or size")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("JSON file exceeds size limit")
    result = json.loads(data, object_pairs_hook=_unique)
    if not isinstance(result, dict):
        raise ValueError("expected JSON object")
    return result


@dataclass(frozen=True)
class Invocation:
    command: Path
    reported_command: str
    cwd: str
    args: tuple[str, ...]
    report: str = ""

    @classmethod
    def parse(cls, value: object, *, check: bool = False) -> Invocation:
        if not isinstance(value, dict) or not {"command", "cwd", "args"} <= value.keys() <= {"command", "cwd", "args", "reported_command", "report"}:
            raise ValueError("invalid invocation configuration")
        command, cwd, args = (value[key] for key in ("command", "cwd", "args"))
        reported = value.get("reported_command", command)
        report = value.get("report", "")
        if not isinstance(command, str) or not Path(command).is_absolute() or not isinstance(args, list) or len(args) > 64:
            raise ValueError("invocation requires an absolute executable and bounded argv")
        if any(not isinstance(item, str) or not item or len(item) > 2048 or not item.isprintable() for item in [cwd, reported, *args]):
            raise ValueError("invalid invocation argument")
        if not isinstance(report, str) or bool(report) != check:
            raise ValueError("a report is required only for test invocations")
        return cls(Path(command), reported, cwd, tuple(args), report)

    def argv(self, paths: RunPaths) -> list[str]:
        return [str(self.command), *(paths.expand(arg) for arg in self.args)]

    def expected(self, paths: RunPaths) -> dict[str, object]:
        return {"command": self.reported_command, "cwd": paths.expand(self.cwd), "args": [paths.expand(arg) for arg in self.args]}


@dataclass(frozen=True)
class RunPaths:
    workspace: Path
    entry: Path
    runtime: Path | None = None
    cleanup_entry: Path | None = None

    def expand(self, value: str) -> str:
        paths = {"workspace": self.workspace, "entry": self.entry, "runtime": self.runtime, "cleanup_entry": self.cleanup_entry}
        if "{runtime}" in value and self.runtime is None:
            raise ValueError("runtime directory is not available")
        return re.sub(r"\{(workspace|entry|runtime|cleanup_entry)\}", lambda found: str(paths[found[1]]), value)

    def directory(self, value: str) -> Path:
        path = Path(self.expand(value))
        if path.resolve(strict=True) != path or not path.is_dir() or not path.is_relative_to(self.workspace):
            raise ValueError("invocation directory leaves the private checkout")
        return path

    def report_path(self, value: str) -> Path:
        path = Path(self.expand(value))
        if self.runtime is None or not path.is_relative_to(self.runtime) or path.parent.resolve(strict=True) != path.parent or ".." in path.parts:
            raise ValueError("test report leaves the prepared runtime")
        return path


@dataclass(frozen=True)
class Provider:
    entry: str
    sha256: str
    cleanup_entry: Path
    runtime_prefix: str
    prepare: Invocation
    bootstrap: Invocation | None
    release: Invocation
    checks: dict[str, Invocation]
    environment: tuple[str, ...]
    startup_timeout: int
    check_timeout: int
    tool_environment: dict[str, str]
    installed_head: str | None
    supervised_scratch: bool = False
    suite_head: str | None = None

    @classmethod
    def parse(cls, value: object) -> Provider:
        required = {"entry", "sha256", "cleanup_entry", "runtime_prefix", "prepare", "release", "checks", "environment", "startup_timeout", "check_timeout"}
        if not isinstance(value, dict) or not required <= value.keys() <= required | {"tool_environment", "bootstrap", "entry_mode", "head", "supervised_scratch"}:
            raise ValueError("invalid provider configuration fields")
        scratch = value.get("supervised_scratch", False)
        if type(scratch) is not bool:
            raise ValueError("supervised_scratch must be a boolean")
        entry, digest, prefix = (value[key] for key in ("entry", "sha256", "runtime_prefix"))
        mode, head = value.get("entry_mode", "repository"), value.get("head")
        if mode not in ("repository", "installed") or not isinstance(entry, str) or not entry or ".." in Path(entry).parts:
            raise ValueError("invalid provider entry or mode")
        if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("provider requires a SHA-256 pin")
        if mode == "installed":
            if not Path(entry).is_absolute() or not isinstance(head, str) or not re.fullmatch("[a-f0-9]{40}", head):
                raise ValueError("installed provider requires an absolute entry and exact admitted head")
        elif Path(entry).is_absolute() or "head" in value:
            raise ValueError("repository provider requires a relative entry without an installed head")
        if not isinstance(prefix, str) or not re.fullmatch(r"[.A-Za-z0-9_-]{2,64}", prefix) or prefix in (".", ".."):
            raise ValueError("invalid runtime directory prefix")
        exports = value["environment"]
        if not isinstance(exports, list) or len(exports) > 64 or any(not isinstance(key, str) or not _EXPORT.fullmatch(key) or (key in _RESERVED and key != "TMPDIR") or key.startswith(("LD_", "DYLD_", "PYTHON")) for key in exports) or len(set(exports)) != len(exports):
            raise ValueError("invalid provider environment allowlist")
        startup, check = value["startup_timeout"], value["check_timeout"]
        if type(startup) is not int or not 1 <= startup <= 600 or type(check) is not int or not 1 <= check <= 3600:
            raise ValueError("invalid provider timeout")
        checks = value["checks"]
        if not isinstance(checks, dict) or not 1 <= len(checks) <= 16 or any(not _CHECK.fullmatch(key) or key in {"all", "release", "version", "status"} for key in checks):
            raise ValueError("invalid named checks")
        prepare, release = (Invocation.parse(value[key]) for key in ("prepare", "release"))
        cleanup = value["cleanup_entry"]
        if not isinstance(cleanup, str) or not Path(cleanup).is_absolute() or "{entry}" not in prepare.args or "{cleanup_entry}" not in release.args or "{runtime}" not in release.args:
            raise ValueError("prepare and release require pinned entries and a configured runtime argument")
        if mode == "installed" and (prepare.args[0] != "{entry}" or release.args[0] != "{cleanup_entry}"):
            raise ValueError("installed commands must invoke their pinned adapter as the first argument")
        if any("{entry}" in arg for arg in release.args):
            raise ValueError("release must use the operator-installed cleanup entry")
        bootstrap = Invocation.parse(value["bootstrap"]) if "bootstrap" in value else None
        tools = value.get("tool_environment", {})
        if not isinstance(tools, dict) or any(not isinstance(key, str) or not _EXPORT.fullmatch(key) or (key in _RESERVED and key != "PATH") or key.startswith(("LD_", "DYLD_", "PYTHON")) or not isinstance(item, str) or len(item) > 2048 or not item.isprintable() for key, item in tools.items()):
            raise ValueError("invalid trusted tool environment")
        if scratch and {_SCRATCH, _SLOT, _COUNT} & (set(exports) | tools.keys()):
            raise ValueError("review scratch settings are reserved for the supervisor")
        return cls(entry, digest, Path(cleanup), prefix, prepare, bootstrap, release, {key: Invocation.parse(item, check=True) for key, item in checks.items()}, tuple(exports), startup, check, tools, head, scratch)

    def verify(self, workspace: Path, *excluded: Path) -> RunPaths:
        entry = workspace / self.entry
        roots = (workspace.parent, *excluded)
        self.verify_head(workspace)
        if self.installed_head is not None:
            self._verify_installed_file(entry, roots)
            cleanup = self._verify_installed_file(self.cleanup_entry, roots)
            if cleanup.parent != entry.parent:
                raise ValueError("installed release entry must share the pinned installation directory")
        else:
            if entry.resolve(strict=True) != entry or not entry.is_file():
                raise ValueError("pinned entry must be a regular file in the private checkout")
            self._verify_digest(entry, "provider entry")
            cleanup = self.cleanup_entry.resolve(strict=True)
            if any(path.is_relative_to(root) for path in (self.cleanup_entry, cleanup) for root in roots):
                raise ValueError("cleanup entry must be installed outside the review sources")
            self._verify_digest(cleanup, "cleanup entry")
        invocations = (self.prepare, self.release, *self.checks.values())
        if self.bootstrap is not None:
            invocations = (*invocations, self.bootstrap)
        for invocation in invocations:
            command = invocation.command.resolve(strict=True)
            if any(path.is_relative_to(root) for path in (invocation.command, command) for root in (workspace.parent, *excluded)):
                raise ValueError("operator executable must be outside the review sources")
            if not command.is_file() or not os.access(command, os.X_OK):
                raise ValueError("operator executable is unavailable")
        if any(not Path(item).is_absolute() or any(Path(item).resolve().is_relative_to(root) for root in (workspace.parent, *excluded)) for item in self.tool_environment.get("PATH", os.defpath).split(os.pathsep)):
            raise ValueError("tool PATH must use external absolute directories")
        return RunPaths(workspace, entry, cleanup_entry=cleanup)

    def verify_head(self, workspace: Path) -> None:
        expected = self.installed_head or self.suite_head
        if expected is not None:
            _verify_head(workspace, expected, self.startup_timeout, "installed provider" if self.installed_head else "supervised provider")

    def _verify_digest(self, path: Path, label: str) -> None:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != self.sha256:
                raise ValueError(f"{label} does not match its configured SHA-256")

    def _verify_installed_file(self, path: Path, excluded: tuple[Path, ...]) -> Path:
        if path.resolve(strict=True) != path or any(path.is_relative_to(root) for root in excluded):
            raise ValueError("installed provider must use canonical paths outside review sources")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o222 or path.parent.stat().st_mode & 0o222:
                raise ValueError("installed provider file and installation directory must be read-only")
            if hashlib.file_digest(stream, "sha256").hexdigest() != self.sha256:
                raise ValueError("installed provider does not match its configured SHA-256")
        return path


def _verify_head(workspace: Path, expected: str, timeout: int, label: str) -> None:
    git = ["/usr/bin/git", "--no-replace-objects"]
    env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        actual = subprocess.check_output([*git, "rev-parse", "--verify", "HEAD"], cwd=workspace, env=env, text=True, timeout=timeout).strip()
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{label} exact HEAD verification timed out after {timeout}s") from exc
    if actual != expected:
        raise ValueError(f"{label} does not match the admitted head")
    try:
        clean = subprocess.run([*git, "diff", "--quiet", "--no-ext-diff", "--ignore-submodules=none", "HEAD", "--"], cwd=workspace, env=env, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{label} tracked source verification timed out after {timeout}s") from exc
    if clean.returncode:
        raise ValueError(f"{label} requires unmodified tracked files at the admitted head")


def stage_provider(repository: str, workspace: Path, caller: Path, head: str) -> bool:
    configured = os.environ.get(CONFIG)
    if not configured:
        return False
    configured_path = Path(configured)
    path = configured_path.resolve(strict=True)
    if not configured_path.is_absolute() or any(candidate.is_relative_to(root) for candidate in (path, configured_path) for root in (workspace.parent, caller)):
        raise ValueError("provider configuration must be installed outside the review source")
    configurations = _read_object(path, 65536)
    if repository.casefold() not in configurations:
        return False
    value = configurations[repository.casefold()]
    provider = Provider.parse(value)
    if provider.installed_head is not None and provider.installed_head != head:
        raise ValueError("installed provider does not match the admitted head")
    provider.verify(workspace, caller)
    destination = workspace.parent
    (destination / DESCRIPTOR).write_text(json.dumps(value), encoding="utf-8")
    shutil.copyfile(__file__, destination / LAUNCHER)
    return True


def staged_provider(directory: Path) -> Provider:
    return Provider.parse(_read_object(directory / DESCRIPTOR, 65536))


def slot_name(slot: int) -> str:
    return f".ac-r{slot:02d}"


@contextmanager
def scratch_directory(path: Path) -> Iterator[int]:
    """Open the operator path component by component, without resolving links."""
    if not path.is_absolute() or path.anchor != "/" or ".." in path.parts or len(os.fsencode(path)) > SCRATCH_LIMIT:
        raise ValueError("review scratch requires a short absolute canonical directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for name in path.parts[1:]:
            parent = os.fstat(fd)
            if parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX:
                raise ValueError("unsafe writable review scratch ancestor")
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("review scratch requires an owned directory without shared writes")
        yield fd
    finally:
        os.close(fd)


def _scratch_environment(workspace: Path) -> tuple[dict[str, str], str]:
    # This sibling is controller-written only for the supervised suite. Neither
    # the checkout nor the provider's temp tree supplies allocation authority.
    grant = _read_object(workspace.parent / GRANT, 1024)
    head = grant.get("head")
    if not isinstance(head, str) or not re.fullmatch("[a-f0-9]{40}", head):
        raise ValueError("review scratch requires the admitted head")
    slot, path = grant.get("slot"), grant.get("path")
    if type(slot) is not int or not 0 <= slot < SLOT_COUNT or not isinstance(path, str) or str(Path(path)) != path or Path(path).parent.name != slot_name(slot) or not re.fullmatch("[A-Za-z0-9_-]{8}", Path(path).name):
        raise ValueError("invalid supervisor scratch grant")
    with scratch_directory(Path(path)) as fd:
        info = os.fstat(fd)
        expected = dict(head=head, path=path, slot=slot, slots=SLOT_COUNT, device=info.st_dev, inode=info.st_ino)
        if stat.S_IMODE(info.st_mode) != 0o700 or json.dumps(grant, sort_keys=True) != json.dumps(expected, sort_keys=True):
            raise ValueError("review scratch grant does not match the private directory")
    return {_SCRATCH: path, _SLOT: str(slot), _COUNT: str(SLOT_COUNT)}, head


def _run(invocation: Invocation, paths: RunPaths, env: dict[str, str], timeout: int, stdout: int | None = None, *, runtime_fd: int | None = None) -> int:
    cwd = paths.directory(invocation.cwd)
    argv_paths = paths
    if runtime_fd is not None:
        assert paths.runtime is not None
        # Send the release request through the already-open directory even if
        # the configured pathname changes between validation and child startup.
        argv_paths = replace(paths, runtime=Path(f"/proc/self/fd/{runtime_fd}"))
        if cwd.is_relative_to(paths.runtime):
            assert argv_paths.runtime is not None
            cwd = argv_paths.runtime / cwd.relative_to(paths.runtime)
    with subprocess.Popen(
        invocation.argv(argv_paths),
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        pass_fds=() if runtime_fd is None else (runtime_fd,),
        start_new_session=True,
    ) as child:
        try:
            return child.wait(timeout)
        finally:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            else:
                deadline = monotonic() + 8
                while monotonic() < deadline:
                    child.poll()
                    try:
                        os.killpg(child.pid, 0)
                    except ProcessLookupError:
                        break
                    sleep(0.05)
                else:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            child.wait()


@dataclass(frozen=True)
class RuntimeOwner:
    path: Path
    descriptor: int

    def require_current(self) -> None:
        held = os.fstat(self.descriptor)
        try:
            current = self.path.lstat()
        except FileNotFoundError as exc:
            raise RuntimeError("owned runtime release target disappeared or moved") from exc
        if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != (held.st_dev, held.st_ino):
            raise RuntimeError("owned runtime release target was replaced")


@contextmanager
def _runtime_owner(record: dict[str, object], provider: Provider, paths: RunPaths, existing: set[str]) -> Iterator[RuntimeOwner]:
    if type(record.get("version")) is not int or record["version"] != 1:
        raise ValueError("unsupported runtime ownership version")
    release = record.get("release")
    arguments = release.get("args") if isinstance(release, dict) else None
    index = provider.release.args.index("{runtime}")
    if not isinstance(arguments, list) or len(arguments) <= index or not isinstance(arguments[index], str):
        raise ValueError("runtime ownership requires one configured release target")
    target = Path(arguments[index])
    if target.parent != paths.workspace or not target.name.startswith(provider.runtime_prefix) or target.name in existing:
        raise ValueError("release target is outside the new private runtime namespace")
    receipt_paths = replace(paths, runtime=target, cleanup_entry=paths.entry)
    if release != provider.release.expected(receipt_paths):
        raise ValueError("release invocation differs from the configured authority")
    try:
        descriptor = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ValueError("runtime release ownership could not be established") from exc
    try:
        yield RuntimeOwner(target, descriptor)
    finally:
        os.close(descriptor)


def _check_env(record: dict[str, object], invocation: Invocation, provider: Provider, paths: RunPaths) -> dict[str, str]:
    if paths.runtime is None or not paths.directory(invocation.cwd).is_relative_to(paths.runtime):
        raise ValueError("check directory leaves the prepared runtime")
    exports = record.get("env")
    if record != {**invocation.expected(paths), "env": exports, "report": str(paths.report_path(invocation.report))}:
        raise ValueError("check invocation differs from the configured authority")
    if not isinstance(exports, dict) or not exports.keys() <= set(provider.environment) | provider.tool_environment.keys():
        raise ValueError("readiness exports a variable outside the operator allowlist")
    if any(not isinstance(value, str) or len(value) > 2048 or (value and not value.isprintable()) for value in exports.values()):
        raise ValueError("invalid readiness environment value")
    if any(exports[key] != provider.tool_environment[key] for key in exports.keys() & provider.tool_environment.keys()):
        raise ValueError("readiness cannot override the trusted tool environment")
    if "TMPDIR" in exports and (paths.runtime is None or not paths.directory(exports["TMPDIR"]).is_relative_to(paths.runtime)):
        raise ValueError("readiness TMPDIR leaves the prepared runtime")
    return exports


@contextmanager
def _finish_release() -> Iterator[None]:
    # Record an interruption during release, but let the authorized cleanup
    # complete before making the invocation nonpassing.
    pending = False

    def defer(signum: int, frame: object) -> None:
        nonlocal pending
        pending = True

    handlers = {}
    if current_thread() is main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            if signal.getsignal(sig) is _interrupt:
                handlers[sig] = signal.signal(sig, defer)
    try:
        yield
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        if pending:
            raise KeyboardInterrupt


def _prepared_run(provider: Provider, paths: RunPaths, selected: tuple[str, ...], env: dict[str, str], temporary: Path) -> int:
    if provider.bootstrap is not None:
        if _run(provider.bootstrap, paths, env, provider.startup_timeout, stdout=2 if provider.supervised_scratch else None):
            raise RuntimeError("runtime prerequisite preparation exited unsuccessfully")
        paths = provider.verify(paths.workspace)
    existing = {path.name for path in paths.workspace.iterdir() if path.name.startswith(provider.runtime_prefix)}
    receipt = temporary / "ready.json"
    with receipt.open("xb" if provider.supervised_scratch else "wb") as output:
        if _run(provider.prepare, paths, env, provider.startup_timeout, output.fileno()):
            raise RuntimeError("runtime preparation exited unsuccessfully; provider owns incomplete cleanup")
    record = _read_object(receipt, _RECORD_LIMIT)
    with _runtime_owner(record, provider, paths, existing) as owner:
        return _check_and_release(record, provider, replace(paths, runtime=owner.path), owner, selected, env)


def _check_and_release(record: dict[str, object], provider: Provider, runtime: RunPaths, owner: RuntimeOwner, selected: tuple[str, ...], env: dict[str, str]) -> int:
    cleanup_failed = False
    protocol_failed = False
    status = 0
    # Only the trusted launcher writes the supervised result stream. Child
    # diagnostics, including cleanup output, never supply protocol fields.
    output = 2 if provider.supervised_scratch else None
    checks: dict[str, object] = {}
    try:
        if record.get("status") != "ready":
            raise ValueError("invalid runtime readiness")
        if provider.supervised_scratch:
            expected = {"path": env[_SCRATCH], "slot": int(env[_SLOT]), "slots": SLOT_COUNT}
            if json.dumps(record.get("scratch"), sort_keys=True) != json.dumps(expected, sort_keys=True):
                raise ValueError("provider did not acknowledge the assigned scratch partition")
        overlays = {}
        for name, invocation in provider.checks.items():
            description = record.get(name)
            if not isinstance(description, dict):
                raise ValueError("readiness is missing a configured check")
            overlays[name] = _check_env(description, invocation, provider, runtime)
        if not provider.supervised_scratch:
            print("Review runtime provider ready", flush=True)
        for name in selected:
            owner.require_current()
            invocation = provider.checks[name]
            report = runtime.report_path(invocation.report)
            if report.exists() or report.is_symlink():
                raise ValueError("test report already exists before execution")
            result = _run(invocation, runtime, {**env, **overlays[name]}, provider.check_timeout, stdout=output)
            provider.verify_head(runtime.workspace)
            if provider.supervised_scratch:
                if result < 0:
                    raise RuntimeError(f"check {name} terminated by signal {-result}")
                native = _read_object(report, 1024 * 1024)
                if not native:
                    raise ValueError(f"empty report for check {name}")
                checks[name] = {"exit": result, "report": native}
            else:
                if result == 0 or report.exists():
                    print(json.dumps({"check": name, "report": _read_object(report, 1024 * 1024)}), flush=True)
                print(f"Review runtime check {name} exit={result}", flush=True)
            status = status or (result if result >= 0 else 128 - result)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        if not provider.supervised_scratch:
            raise
        print(f"Review runtime unavailable: {exc}", file=sys.stderr)
        protocol_failed = True
    finally:
        with _finish_release():
            try:
                owner.require_current()
                if provider.installed_head is not None:
                    assert runtime.cleanup_entry is not None
                    provider._verify_installed_file(runtime.cleanup_entry, (runtime.workspace.parent,))
                if _run(provider.release, runtime, env, 25, stdout=output, runtime_fd=owner.descriptor):
                    raise RuntimeError("release exited unsuccessfully")
                if owner.path.exists() or owner.path.is_symlink() or os.fstat(owner.descriptor).st_nlink:
                    raise RuntimeError("release left its runtime directory or a replacement")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                cleanup_failed = True
                print(f"Review runtime release failed: {exc}", file=sys.stderr)
                if provider.supervised_scratch:
                    raise
    provider.verify_head(runtime.workspace)
    if protocol_failed:
        return RELEASED_FAILURE
    if provider.supervised_scratch:
        print(json.dumps(dict(head=provider.suite_head, scratch=expected, checks=checks), allow_nan=False), flush=True)
        return CHECKS_FAILED if status else 0
    return status or int(cleanup_failed)


def run_provider(workspace: Path, check: str, provider: Provider) -> int:
    if check not in provider.checks and check != "all":
        raise ValueError("unknown provider check name")
    selected = tuple(provider.checks) if check == "all" else (check,)
    scratch: dict[str, str] = {}
    if provider.supervised_scratch:
        scratch, head = _scratch_environment(workspace)
        if provider.installed_head is not None and provider.installed_head != head:
            raise ValueError("review scratch grant head differs from installed provider")
        provider = replace(provider, suite_head=head)
    paths = provider.verify(workspace)
    lock = os.open(workspace.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(prefix="auto-coder-review-runtime-", dir=scratch.get(_SCRATCH)) as directory:
            temporary = Path(directory)
            home = temporary / "home"
            home.mkdir()
            env = {"HOME": str(home), "TMPDIR": directory, "PATH": os.defpath, "CI": "1", **provider.tool_environment, **scratch}
            return _prepared_run(provider, paths, selected, env, temporary)
    finally:
        os.close(lock)


def _interrupt(signum: int, frame: object) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check")
    args = parser.parse_args()
    signal.signal(signal.SIGINT, _interrupt)
    signal.signal(signal.SIGTERM, _interrupt)
    directory = Path(__file__).resolve().parent
    try:
        return run_provider(directory / "repository", args.check, staged_provider(directory))
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Review runtime unavailable: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
