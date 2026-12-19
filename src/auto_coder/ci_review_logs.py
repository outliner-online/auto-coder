"""Ephemeral controller-owned inputs for one ordinary review evidence phase."""

from __future__ import annotations

import hashlib
import os
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator


@dataclass(frozen=True)
class SearchableLog:
    path: str
    redacted_bytes: int
    sha256: str


class ReviewLogs:
    def __init__(self) -> None:
        self.directory: tempfile.TemporaryDirectory[str] | None = None
        self.muse = False
        self._originals: dict[Path, SearchableLog] = {}
        self._published: dict[Path, os.stat_result] = {}

    def finish_publication(self) -> None:
        # Capture the directory identity after all entries have been created.
        if self.muse and self.directory is not None:
            root = Path(self.directory.name)
            self._published[root] = root.lstat()

    @staticmethod
    def _verify_contents(stream: BinaryIO, original: SearchableLog) -> None:
        digest = hashlib.sha256()
        remaining = original.redacted_bytes
        while remaining:
            chunk = stream.read(min(remaining, 65536))
            if not chunk:
                raise OSError("Short CI log read")
            digest.update(chunk)
            remaining -= len(chunk)
        if stream.read(1) or digest.hexdigest() != original.sha256:
            raise OSError("CI log readback failed")

    def verify(self) -> None:
        if not self._published or self.directory is None:
            return
        root = Path(self.directory.name)
        try:
            # Anchor all lookups to the published directory. Never follow a
            # replacement link or read beyond the controller's original size.
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                self._check_identity(root, directory)
                for path, original in self._originals.items():
                    fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    with os.fdopen(fd, "rb") as stream:
                        self._check_identity(path, fd)
                        self._verify_contents(stream, original)
            finally:
                os.close(directory)
        except OSError:
            raise PermissionError("Muse CI review input changed during inspection") from None

    def _check_identity(self, path: Path, fd: int) -> None:
        original = self._published[path]
        current = os.fstat(fd)
        if not os.path.samestat(original, current) or original.st_ctime_ns != current.st_ctime_ns:
            raise PermissionError

    def clear(self) -> None:
        try:
            if self.directory is not None and Path(self.directory.name) in self._published:
                self.verify()
        finally:
            self._originals.clear()
            self._published.clear()
            if self.directory is not None:
                self.directory.cleanup()
                self.directory = None

    def publish(self, job_id: int, text: str) -> SearchableLog:
        # Never use provider names, archive paths, project roots or a worker TMPDIR.
        if self.directory is None:
            self.directory = tempfile.TemporaryDirectory(prefix="ac-ci-", dir="/tmp")
        path = Path(self.directory.name) / f"{job_id}.log"
        data = text.encode()
        # An exclusive-open collision must never unlink an earlier published file.
        original = SearchableLog(str(path), len(data), hashlib.sha256(data).hexdigest())
        stream = open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) if self.muse else path.open("xb")
        try:
            with stream:
                stream.write(data)
            if not self.muse:
                path.chmod(0o400)
            with path.open("rb") as reader:
                self._verify_contents(reader, original)
            if self.muse:
                self._published[path] = path.lstat()
                self._originals[path] = original
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return original


_active: ContextVar[ReviewLogs | None] = ContextVar("ordinary_review_logs", default=None)


@contextmanager
def review_log_scope() -> Iterator[None]:
    logs = ReviewLogs()
    token = _active.set(logs)
    try:
        yield
    finally:
        _active.reset(token)
        logs.clear()


def verify_review_copies() -> None:
    logs = _active.get()
    if logs is not None:
        logs.verify()


def begin_log_phase(backend_type: str) -> ReviewLogs | None:
    logs = _active.get()
    if logs is not None:
        logs.clear()
        logs.muse = backend_type.lower() == "muse"
    return logs if backend_type.lower() in {"codex", "opencode", "muse"} else None


def review_runtime_inputs(worker_uid: int | None, worker_gid: int | None) -> tuple[Path, ...]:
    logs = _active.get()
    if logs is None or logs.muse or logs.directory is None:
        return ()
    root = Path(logs.directory.name)
    if worker_uid is not None and worker_uid != os.geteuid():
        # The supervised identity-switching launcher drops supplementary groups.
        if worker_gid is None:
            raise PermissionError("Missing review worker group")
        for path in root.iterdir():
            os.chown(path, -1, worker_gid, follow_symlinks=False)
            path.chmod(0o440)
        os.chown(root, -1, worker_gid)
        root.chmod(0o710)
    return (root,)
