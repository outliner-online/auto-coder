"""Crash-safe state storage for the in-container worker supervisor."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class SupervisorStore:
    """A small, single-writer durable JSON store owned by the supervisor."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @staticmethod
    def initial_state() -> dict[str, Any]:
        return {"schema_version": 1, "operations": {}, "worker": None, "stopped": False}

    def is_pristine(self) -> bool:
        # read() also supplies defaults for a missing file. Require the exact
        # durable encoding, rejecting duplicate keys and lookalike JSON types.
        try:
            info = self.path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return False
            expected = (json.dumps(self.initial_state(), sort_keys=True, separators=(",", ":")) + "\n").encode()
            return info.st_size == len(expected) and self.path.read_bytes() == expected
        except OSError:
            return False

    def read(self) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text())
        except FileNotFoundError:
            return self.initial_state()
        if not isinstance(value, dict) or value.get("schema_version") != 1:
            raise ValueError("invalid supervisor state")
        selected = value.get("selected_runtime_id")
        if "selected_runtime_id" in value:
            if not isinstance(selected, str) or not 1 <= len(selected) <= 128 or not selected.isalnum():
                raise ValueError("invalid selected runtime pointer")
        elif value.get("worker") is not None or value.get("last_worker") is not None or value.get("launch_intent") is not None or value.get("stopped") is True:
            raise ValueError("missing selected runtime pointer for prior worker")
        worker = value.get("worker")
        if isinstance(worker, dict) and worker.get("runtime_id") != selected:
            raise ValueError("selected runtime differs from recorded worker")
        return value

    def write(self, value: dict[str, Any]) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".supervisor-", dir=self.path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(value, handle, sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            directory = os.open(self.path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


@contextmanager
def exclusive_runtime_owner(directory: Path) -> Iterator[None]:
    """Share canonical lifetime and transition exclusion with offline operations."""
    descriptors: list[int] = []
    try:
        for name in ("owner.lock", "worker-transition.lock"):
            descriptor = os.open(directory / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            descriptors.append(descriptor)
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise RuntimeError("untrusted Supervisor exclusion file")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("Supervisor runtime is already owned") from error
        yield
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
