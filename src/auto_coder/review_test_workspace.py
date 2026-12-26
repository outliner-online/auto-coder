"""Controller-owned preparation for the local Outliner review test runtimes."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Iterator, Literal
from urllib.parse import urlsplit

from .execution_trace import EventKind, Outcome, get_trace_collector
from .logger_config import get_logger
from .review_runtime_provider import stage_provider
from .security_utils import redact_string

logger = get_logger(__name__)
ReviewTier = Literal["ordinary", "strong"]
_REVIEW_TIER: ContextVar[ReviewTier | None] = ContextVar("review_test_workspace_tier", default=None)
_REVIEW_REPOSITORY: ContextVar[tuple[str, ReviewTier] | None] = ContextVar("review_runtime_repository", default=None)
_MANIFESTS = ("package.json", "package-lock.json")
_INSTALL_ARGS = ("ci", "--include=dev", "--ignore-scripts", "--workspaces=false", "--no-audit", "--no-fund", "--registry=https://registry.npmjs.org/")


@dataclass(frozen=True)
class _ReviewPackage:
    directory: Path
    stash_name: str
    executables: tuple[str, ...]
    files: tuple[str, ...]
    args: tuple[str, ...] = _INSTALL_ARGS

    @property
    def modules(self) -> Path:
        return self.directory / "node_modules"


_SERVER = _ReviewPackage(Path("server"), "server-dependencies", (".bin/mocha",), ("ts-node/esm.mjs",))
_SCRIPTS = _ReviewPackage(
    Path("scripts/tests"),
    "script-dependencies",
    (".bin/vitest",),
    ("vitest/vitest.mjs", "yaml/dist/index.js"),
    (*_INSTALL_ARGS, "--engine-strict", "--include=optional"),
)
_SCRIPT_DEPENDENCIES = ("vitest", "yaml")
_DEPENDENCY_FIELDS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
_NPM_NAME = r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*"
_NPM_RANGE_TOKEN = r"(?:[<>=~^]*[0-9][0-9.xX*]*(?:[-+][0-9A-Za-z.]+)?|[xX*]|-|\|\|)"
_NPM_RANGE = re.compile(rf"{_NPM_RANGE_TOKEN}(?: +{_NPM_RANGE_TOKEN})*")


@dataclass(frozen=True)
class _PreparedTree:
    key: str
    seal: str


class ReviewRuntimePreparationError(RuntimeError):
    """The scoped preparation failed before any reviewer or test could start."""


@contextmanager
def bind_review_test_workspace(repository: str, tier: ReviewTier, *, editable: bool = True) -> Iterator[None]:
    token = _REVIEW_TIER.set(tier if editable and repository.casefold() == "outliner-online/outliner" else None)
    repository_token = _REVIEW_REPOSITORY.set((repository, tier) if editable else None)
    try:
        yield
    finally:
        _REVIEW_REPOSITORY.reset(repository_token)
        _REVIEW_TIER.reset(token)


def stage_bound_review_provider(workspace: Path, caller: Path, head: str, invocation_id: str) -> bool:
    binding = _REVIEW_REPOSITORY.get()
    if binding is None:
        return False
    repository, tier = binding
    started = monotonic()
    facts: dict[str, str | bool] = {"tier": tier, "head_sha": head, "invocation_id": invocation_id, "runtime_provider": True}
    try:
        staged = stage_provider(repository, workspace, caller, head)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        reason = redact_string(str(exc))[:1000]
        _record(Outcome.FAILED, {**facts, "reason": reason}, started)
        raise ReviewRuntimePreparationError(f"Review runtime provider configuration failed: {reason}") from exc
    if staged:
        _record(Outcome.COMPLETED, {**facts, "reused": False}, started)
    return staged


def supervised_review_tier() -> ReviewTier:
    binding = _REVIEW_REPOSITORY.get()
    if binding is None:
        raise ReviewRuntimePreparationError("supervised suite requires a bound editable review")
    return binding[1]


@contextmanager
def record_supervised_preparation(head: str, invocation_id: str) -> Iterator[None]:
    started = monotonic()
    facts: dict[str, str | bool] = {"tier": supervised_review_tier(), "head_sha": head, "invocation_id": invocation_id, "runtime_provider": True, "supervised_scratch": True}
    try:
        yield
    except (OSError, ValueError, RuntimeError) as exc:
        _record(Outcome.FAILED, {**facts, "reason": redact_string(str(exc))[:1000]}, started)
        raise
    _record(Outcome.COMPLETED, facts, started)


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _dependency_seal(root: Path) -> str:
    """Include generated entries and modes, and refuse links outside the tree."""
    if root.is_symlink() or not root.is_dir():
        raise ValueError("dependency directory is missing or unsafe")
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        detail = ""
        if stat.S_ISLNK(info.st_mode):
            detail = os.readlink(path)
            # Check both the literal target and its resolution. An absolute link
            # into a previous checkout is invalid even if it resolves here now.
            if Path(detail).is_absolute() or not path.resolve().is_relative_to(root):
                raise ValueError("dependency link leaves the private tree")
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            detail = _file_digest(path)
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("dependency tree contains a shared or special file")
        digest.update(json.dumps((str(path.relative_to(root)), info.st_mode, detail)).encode() + b"\n")
    return digest.hexdigest()


def _validate_lock(manifest: bytes, lock: bytes) -> None:
    if "workspaces" in json.loads(manifest):
        raise ValueError("server npm workspaces are outside the supported review runtime")
    packages = json.loads(lock)["packages"]
    for name, package in packages.items():
        if not name or package.get("inBundle"):
            continue
        url = urlsplit(package.get("resolved", ""))
        if package.get("link") or url.scheme != "https" or url.netloc != "registry.npmjs.org" or not package.get("integrity"):
            raise ValueError("server lock must use integrity-pinned public npm packages")


def _exact_inputs(workspace: Path, head: str, package: _ReviewPackage) -> tuple[bytes, bytes] | None:
    directory = workspace / package.directory
    if any(path.is_symlink() for path in (directory, *directory.parents) if path != workspace and path.is_relative_to(workspace)):
        raise ValueError(f"{package.directory} workspace layout does not permit isolated preparation")
    paths = tuple(package.directory / name for name in _MANIFESTS)
    probes = (*paths, Path("scripts/run-env-tests.sh")) if package == _SCRIPTS else paths
    entries = subprocess.check_output(["git", "--no-replace-objects", "ls-tree", head, "--", *map(str, probes)], cwd=workspace, timeout=30).splitlines()
    if package == _SCRIPTS and not entries and not any((workspace / path).exists() or (workspace / path).is_symlink() for path in probes):
        return None
    modules = workspace / package.modules
    if not directory.is_dir() or modules.exists() or modules.is_symlink():
        raise ValueError(f"{package.directory} workspace layout does not permit isolated preparation")
    blobs = {}
    for entry in entries:
        descriptor, name = entry.split(b"\t")
        relative = Path(os.fsdecode(name))
        if relative not in paths:
            continue
        mode, kind, object_id = descriptor.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError(f"{os.fsdecode(name)} must be a regular file at the admitted commit")
        blobs[relative] = object_id.decode()
    inputs = []
    for relative in paths:
        path = workspace / relative
        oid = blobs.get(relative)
        if oid is None or not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"{relative} must be a regular file at the admitted commit")
        data = subprocess.check_output(["git", "--no-replace-objects", "cat-file", "blob", oid], cwd=workspace, timeout=30)
        if path.read_bytes() != data:
            raise ValueError(f"{relative} differs from the admitted commit")
        inputs.append(data)
    return inputs[0], inputs[1]


def _script_package_versions(manifest: bytes, lock: bytes, node: Path) -> dict[str, str]:
    """Validate the standalone registry-only v3 format used by Outliner's script tests."""
    project = json.loads(manifest)
    locked = json.loads(lock)
    packages = locked["packages"]
    if locked["lockfileVersion"] != 3 or any(key in project for key in ("overrides", "workspaces", "bundleDependencies", "bundledDependencies")):
        raise ValueError("scripts/tests requires a standalone public npm v3 lock without overrides or bundles")
    root = packages[""]
    for dependency_field in _DEPENDENCY_FIELDS:
        if project.get(dependency_field, {}) != root.get(dependency_field, {}):
            raise ValueError(f"scripts/tests lock disagrees with manifest {dependency_field}")
    # Node can run with a different architecture than the Python worker. npm
    # can exit successfully after dropping an optional platform dependency.
    target = json.loads(
        subprocess.check_output(
            [str(node), "-p", 'JSON.stringify({os:process.platform,cpu:process.arch,libc:process.report.getReport().header.glibcVersionRuntime?"glibc":"musl"})'],
            env={"PATH": os.defpath},
            timeout=15,
        )
    )
    versions = {}
    for path, entry in packages.items():
        if any(key in entry for key in ("workspaces", "overrides", "bundleDependencies", "bundledDependencies", "hasShrinkwrap", "inBundle", "link")):
            raise ValueError("scripts/tests lock contains an unsupported dependency layout")
        for dependency_field in _DEPENDENCY_FIELDS:
            for name, spec in entry.get(dependency_field, {}).items():
                if not re.fullmatch(_NPM_NAME, name) or not _NPM_RANGE.fullmatch(spec.strip()):
                    raise ValueError("scripts/tests dependencies must use public npm registry version ranges")
        if not path:
            continue
        if not re.fullmatch(rf"(?:node_modules/{_NPM_NAME}/)*node_modules/{_NPM_NAME}", path):
            raise ValueError("scripts/tests lock contains an invalid package path")
        name = path.removeprefix("node_modules/").rsplit("/node_modules/", 1)[-1]
        version = entry["version"]
        tarball = f"https://registry.npmjs.org/{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)*", version) or entry.get("name", name) != name or entry.get("resolved") != tarball or not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", entry.get("integrity", "")):
            raise ValueError("scripts/tests lock must use integrity-pinned public npm packages")
        platform_fields = target.keys() & entry.keys()
        # The supported lock uses positive OS, CPU and libc allowlists.
        if not entry.get("optional") or (platform_fields and all(target[field] in entry[field] for field in platform_fields)):
            versions[path.removeprefix("node_modules/")] = version
    for name in _SCRIPT_DEPENDENCIES:
        if name not in project.get("devDependencies", {}) or name not in versions:
            raise ValueError(f"scripts/tests lock must include the direct dev dependency {name}")
    return versions


def _runtime(private_parent: Path, caller_root: Path) -> tuple[Path, Path, tuple[str, ...]]:
    paths = []
    for name in ("node", "npm"):
        found = shutil.which(name)
        if found is None:
            raise ValueError(f"{name} is unavailable")
        # Do not select an executable from the admitted source or a relative PATH.
        path = Path(found)
        if not path.is_absolute():
            raise ValueError(f"{name} must be installed on a trusted absolute PATH")
        resolved = path.resolve(strict=True)
        if any(path.is_relative_to(root) or resolved.is_relative_to(root) for root in (private_parent, caller_root)):
            raise ValueError(f"{name} must be installed outside the review checkouts")
        paths.append(resolved)
    node, npm = paths
    npm_manifest = npm.parent.parent / "package.json"
    npm_release = _file_digest(npm_manifest) if npm.name == "npm-cli.js" and npm_manifest.is_file() else ""
    return node, npm, (platform.platform(), str(node), _file_digest(node), str(npm), _file_digest(npm), npm_release)


def _npm_install_environment(staging: Path) -> dict[str, str]:
    # npm indexes loaded configuration by filename, including empty files.
    user_config = staging / "user.npmrc"
    global_config = staging / "global.npmrc"
    for config in (user_config, global_config):
        config.touch(exist_ok=False)
    return {"PATH": os.defpath, "HOME": str(staging), "TMPDIR": str(staging), "NPM_CONFIG_USERCONFIG": str(user_config), "NPM_CONFIG_GLOBALCONFIG": str(global_config)}


@dataclass
class ReviewTestSlot:
    parent: Path
    tier: ReviewTier
    trees: dict[_ReviewPackage, _PreparedTree] = field(default_factory=dict)
    identity: tuple[int, int] = field(init=False)

    def __post_init__(self) -> None:
        info = self.parent.stat()
        self.identity = (info.st_dev, info.st_ino)

    def owns_directory(self) -> bool:
        try:
            info = self.parent.lstat()
        except OSError:
            return False
        return stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == self.identity

    def discard(self) -> None:
        if self.owns_directory():
            shutil.rmtree(self.parent, ignore_errors=True)

    def prepare(self, head: str, invocation_id: str, caller_root: Path) -> None:
        started = monotonic()
        facts = {"tier": self.tier, "head_sha": head, "invocation_id": invocation_id}
        try:
            shared = self.parent / "repository" / "shared"
            shared_modules = shared / "node_modules"
            if shared.is_symlink() or not shared.is_dir() or shared_modules.is_symlink() or shared_modules.exists():
                raise ValueError("shared workspace layout does not permit isolated preparation")
            server_inputs = _exact_inputs(self.parent / "repository", head, _SERVER)
            assert server_inputs is not None
            _validate_lock(*server_inputs)
            script_inputs = _exact_inputs(self.parent / "repository", head, _SCRIPTS)
            runtime = _runtime(self.parent, caller_root)
            versions = _script_package_versions(*script_inputs, runtime[0]) if script_inputs is not None else {}
            reused = self._prepare(_SERVER, server_inputs, runtime, {})
            if script_inputs is not None:
                reused = self._prepare(_SCRIPTS, script_inputs, runtime, versions) and reused
            else:
                self.trees.pop(_SCRIPTS, None)
            # Shared sources have bare imports beyond those pinned by the test
            # loader. Recreate the server-only layout without running postinstall.
            shared_modules.symlink_to("../server/node_modules", target_is_directory=True)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
            self.trees.clear()
            reason = redact_string(str(exc))[:1000]
            _record(Outcome.FAILED, {**facts, "reason": reason}, started)
            raise ReviewRuntimePreparationError(f"Review test workspace preparation failed: {reason}") from exc
        _record(Outcome.COMPLETED, {**facts, "reused": reused}, started)

    def _prepare(
        self,
        package: _ReviewPackage,
        inputs: tuple[bytes, bytes],
        runtime: tuple[Path, Path, tuple[str, ...]],
        versions: dict[str, str],
    ) -> bool:
        dependency_root = self.parent / "repository" / package.modules
        stash = self.parent / package.stash_name
        node, npm, identity = runtime
        key = hashlib.sha256(json.dumps((*identity, *package.args, versions, *(hashlib.sha256(value).hexdigest() for value in inputs))).encode()).hexdigest()
        previous = self.trees.get(package)
        if previous is not None and key == previous.key:
            try:
                reusable = _dependency_seal(stash) == previous.seal
            except (OSError, ValueError, RuntimeError):
                reusable = False
            if reusable:
                stash.rename(dependency_root)
                return True
        if stash.is_symlink():
            stash.unlink()
        elif stash.exists():
            shutil.rmtree(stash)

        # npm sees only the locked inputs, a fresh HOME and no ambient auth,
        # target configuration, lifecycle scripts or repository executables.
        with tempfile.TemporaryDirectory(prefix="npm-", dir=self.parent) as directory:
            staging = Path(directory)
            for name, data in zip(_MANIFESTS, inputs, strict=True):
                (staging / name).write_bytes(data)
            environment = _npm_install_environment(staging)
            command = [str(node), str(npm), *package.args]
            # Prove npm can resolve the scripts lock using an empty cache before
            # reification is allowed to download any registry artifacts.
            preflight = (("--offline", "--dry-run"),) if package == _SCRIPTS else ()
            for extra_args in (*preflight, ()):
                result = subprocess.run(
                    [*command, *extra_args],
                    cwd=staging,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60 if extra_args else 600,
                )
                if result.returncode:
                    phase = " lock preflight" if extra_args else ""
                    raise ValueError(f"npm ci exit={result.returncode} for {package.directory}{phase}: {result.stderr.strip()[-700:]}")
            installed = staging / "node_modules"
            seal = _dependency_seal(installed)
            for name in package.executables:
                path = installed / name
                if not path.is_file() or not os.access(path, os.X_OK):
                    raise ValueError(f"{package.directory} npm install lacks executable {name}")
            for name in package.files:
                if not (installed / name).is_file():
                    raise ValueError(f"{package.directory} npm install lacks {name}")
            for name, version in versions.items():
                manifest = installed / name / "package.json"
                if not manifest.is_file() or json.loads(manifest.read_bytes()).get("version") != version:
                    raise ValueError(f"{package.directory} npm install lacks locked {name}@{version}")
            installed.rename(dependency_root)
            self.trees[package] = _PreparedTree(key, seal)
        return False

    def release(self) -> None:
        """Keep only the sealed dependency tree after execution and handoff settle."""
        workspace = self.parent / "repository"
        retained = False
        try:
            if not self.owns_directory() or workspace.is_symlink() or not self.trees:
                return
            stashes = set()
            for package in self.trees:
                dependencies = workspace / package.modules
                stash = self.parent / package.stash_name
                if any(path.is_symlink() for path in (dependencies, *dependencies.parents) if path.is_relative_to(workspace)) or not dependencies.is_dir() or stash.exists() or stash.is_symlink():
                    return
                dependencies.rename(stash)
                stashes.add(stash)
            for child in self.parent.iterdir():
                if child not in stashes:
                    if child.is_symlink() or not child.is_dir():
                        child.unlink()
                    else:
                        shutil.rmtree(child)
            with _LOCK:
                if self.tier not in _IDLE:
                    _IDLE[self.tier] = self
                    retained = True
                    return
        except (OSError, ValueError, RuntimeError) as exc:
            logger.debug("Discarding review test slot: {}", redact_string(str(exc)))
        finally:
            if not retained:
                self.discard()


def _record(outcome: Outcome, facts: dict[str, str | bool], started: float) -> None:
    elapsed = monotonic() - started
    logger.info("Review test workspace preparation {} in {:.3f}s {}", outcome.value, elapsed, facts)
    try:
        get_trace_collector().record_event(EventKind.STAGE_RESULT, "local.review-test-preparation", "local-backend", label="Review test workspace preparation", outcome=outcome, facts={**facts, "duration_seconds": elapsed})
    except Exception:
        logger.warning("Unable to record review test workspace preparation trace")


_LOCK = Lock()
_IDLE: dict[ReviewTier, ReviewTestSlot] = {}


def acquire_review_test_slot() -> ReviewTestSlot | None:
    tier = _REVIEW_TIER.get()
    if tier is None:
        return None
    with _LOCK:
        idle = _IDLE.pop(tier, None)
    if idle is not None and idle.owns_directory():
        return idle
    return ReviewTestSlot(Path(tempfile.mkdtemp(prefix=f"auto_coder_review_{tier}_")).resolve(), tier)


@atexit.register
def clear_idle_review_test_slots() -> None:
    with _LOCK:
        slots = tuple(_IDLE.values())
        _IDLE.clear()
    for slot in slots:
        slot.discard()
