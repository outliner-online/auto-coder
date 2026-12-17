"""Ephemeral controller-owned inputs for one ordinary review evidence phase."""

from __future__ import annotations

import hashlib
import os
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


@dataclass(frozen=True)
class SearchableLog:
    path: str
    redacted_bytes: int
    sha256: str


class ReviewLogs:
    def __init__(self) -> None:
        self.directory: tempfile.TemporaryDirectory[str] | None = None

    def clear(self) -> None:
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
        stream = path.open("xb")
        try:
            with stream:
                stream.write(data)
            path.chmod(0o400)
            if path.read_bytes() != data:
                raise OSError("CI log readback failed")
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return SearchableLog(str(path), len(data), hashlib.sha256(data).hexdigest())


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


def begin_log_phase(backend_type: str) -> ReviewLogs | None:
    logs = _active.get()
    if logs is not None:
        logs.clear()
    return logs if backend_type.lower() in {"codex", "opencode"} else None


def review_runtime_inputs(worker_uid: int | None, worker_gid: int | None) -> tuple[Path, ...]:
    logs = _active.get()
    if logs is None or logs.directory is None:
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
