"""Controller-owned preparation for the local Outliner server review runtime."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import platform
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
from .security_utils import redact_string

logger = get_logger(__name__)
ReviewTier = Literal["ordinary", "strong"]
_REVIEW_TIER: ContextVar[ReviewTier | None] = ContextVar("review_test_workspace_tier", default=None)
_DEPENDENCIES = Path("server/node_modules")
_READY_FILES = (".bin/mocha", "ts-node/esm.mjs")
_MANIFESTS = ("package.json", "package-lock.json")
_INSTALL_ARGS = ("ci", "--include=dev", "--ignore-scripts", "--no-audit", "--no-fund", "--registry=https://registry.npmjs.org/")


class ReviewRuntimePreparationError(RuntimeError):
    """The scoped preparation failed before any reviewer or test could start."""


@contextmanager
def bind_review_test_workspace(repository: str, tier: ReviewTier, *, editable: bool = True) -> Iterator[None]:
    token = _REVIEW_TIER.set(tier if editable and repository.casefold() == "outliner-online/outliner" else None)
    try:
        yield
    finally:
        _REVIEW_TIER.reset(token)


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
    key: str = ""
    seal: str = ""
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
            reused = self._prepare(caller_root)
            # Shared sources have bare imports beyond those pinned by the test
            # loader. Recreate the server-only layout without running postinstall.
            shared_modules.symlink_to("../server/node_modules", target_is_directory=True)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
            self.key = self.seal = ""
            reason = redact_string(str(exc))[:1000]
            _record(Outcome.FAILED, {**facts, "reason": reason}, started)
            raise ReviewRuntimePreparationError(f"Review test workspace preparation failed: {reason}") from exc
        _record(Outcome.COMPLETED, {**facts, "reused": reused}, started)

    def _prepare(self, caller_root: Path) -> bool:
        workspace = self.parent / "repository"
        server = workspace / "server"
        dependency_root = workspace / _DEPENDENCIES
        stash = self.parent / "dependencies"
        if server.is_symlink() or not server.is_dir() or dependency_root.exists() or dependency_root.is_symlink():
            raise ValueError("server workspace layout does not permit isolated preparation")
        inputs = []
        for name in _MANIFESTS:
            path = server / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"server/{name} must be a regular file")
            inputs.append(path.read_bytes())
        _validate_lock(*inputs)
        node, npm, identity = _runtime(self.parent.resolve(), caller_root)
        key = hashlib.sha256(json.dumps((*identity, *_INSTALL_ARGS, *(hashlib.sha256(value).hexdigest() for value in inputs))).encode()).hexdigest()
        if key == self.key and self.seal:
            try:
                reusable = _dependency_seal(stash) == self.seal
            except (OSError, ValueError, RuntimeError):
                reusable = False
            if reusable:
                stash.rename(dependency_root)
                return True
        if stash.exists():
            shutil.rmtree(stash)

        # npm sees only the locked inputs, a fresh HOME and no ambient auth,
        # target configuration, lifecycle scripts or repository executables.
        with tempfile.TemporaryDirectory(prefix="npm-", dir=self.parent) as directory:
            staging = Path(directory)
            for name, data in zip(_MANIFESTS, inputs, strict=True):
                (staging / name).write_bytes(data)
            result = subprocess.run(
                [str(node), str(npm), *_INSTALL_ARGS],
                cwd=staging,
                env=_npm_install_environment(staging),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=600,
            )
            if result.returncode:
                raise ValueError(f"npm ci exit={result.returncode}: {result.stderr.strip()[-700:]}")
            (staging / "node_modules").rename(dependency_root)
        mocha, ts_node = (dependency_root / name for name in _READY_FILES)
        if not mocha.is_file() or not os.access(mocha, os.X_OK) or not ts_node.is_file():
            raise ValueError("npm install lacks executable Mocha or the ts-node ESM loader")
        self.seal = _dependency_seal(dependency_root)
        self.key = key
        return False

    def release(self) -> None:
        """Keep only the sealed dependency tree after execution and handoff settle."""
        workspace = self.parent / "repository"
        dependencies = workspace / _DEPENDENCIES
        retained = False
        try:
            if not self.owns_directory():
                return
            stash = self.parent / "dependencies"
            if not self.seal or workspace.is_symlink() or dependencies.parent.is_symlink() or dependencies.is_symlink() or not dependencies.is_dir() or stash.exists() or stash.is_symlink():
                return
            dependencies.rename(stash)
            for child in self.parent.iterdir():
                if child.name != "dependencies":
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
