"""Lock Manager for preventing concurrent auto-coder executions."""

import json
import os
import platform
import stat
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

_FLOCK_HEADER = b"auto-coder flock v1\n"
_LOCAL_FILESYSTEMS = {"btrfs", "ext2/ext3", "f2fs", "overlayfs", "ramfs", "tmpfs", "xfs", "zfs"}


class LockInfo:
    """Information about a lock."""

    def __init__(self, pid: int, hostname: str, started_at: str):
        self.pid = pid
        self.hostname = hostname
        self.started_at = started_at

    @classmethod
    def from_dict(cls, data: Dict) -> "LockInfo":
        """Create LockInfo from dictionary."""
        return cls(
            pid=data["pid"],
            hostname=data["hostname"],
            started_at=data["started_at"],
        )

    def to_dict(self) -> Dict:
        """Convert to dictionary."""
        return {
            "pid": self.pid,
            "hostname": self.hostname,
            "started_at": self.started_at,
        }


class LockManager:
    """Manages lock files to prevent concurrent auto-coder executions.

    This class can be used either with explicit acquire/release calls or as a context manager.

    Examples:
        Using as a context manager (recommended):
        >>> with LockManager() as lock:
        ...     # Lock is automatically acquired here
        ...     do_work()
        ... # Lock is automatically released here, even if an exception occurs

        Using explicit acquire/release:
        >>> lock = LockManager()
        >>> if lock.acquire():
        ...     try:
        ...         do_work()
        ...     finally:
        ...         lock.release()
    """

    def __init__(self, cwd: Path | None = None):
        self.cwd = cwd
        self._legacy_worktree_lock: Path | None = None
        self.lock_file_path = self._get_lock_file_path()
        self._descriptor: int | None = None
        self._owner_pid: int | None = None

    @property
    def uses_flock(self) -> bool:
        return platform.system() == "Linux"

    def _get_lock_file_path(self) -> Path | None:
        """Resolve one unambiguous worktree and its lock directory through Git."""
        if any(name in os.environ for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")):
            return None
        try:
            result = subprocess.run(
                ["git", "rev-parse", "--path-format=absolute", "--show-toplevel", "--absolute-git-dir", "--git-common-dir", "--is-inside-work-tree"],
                capture_output=True,
                text=True,
                check=True,
                cwd=self.cwd,
            )
            paths = result.stdout.splitlines()
            if len(paths) != 4 or paths[3] != "true" or not all(Path(path).is_absolute() for path in paths[:3]):
                return None
            root, git_dir, common_dir = (Path(path).resolve(strict=True) for path in paths[:3])
            if not all(path.is_dir() for path in (root, git_dir, common_dir)):
                return None
            if not (self.cwd or Path.cwd()).resolve(strict=True).is_relative_to(root):
                return None
            configured = os.environ.get("AUTO_CODER_WORKSPACE_ROOT")
            if configured is not None and (not Path(configured).is_absolute() or Path(configured).resolve(strict=True) != root):
                return None
            if self.uses_flock and git_dir != common_dir:
                self._legacy_worktree_lock = git_dir / "auto-coder.lock"
            return (common_dir if self.uses_flock else git_dir) / "auto-coder.lock"
        except (subprocess.SubprocessError, OSError, ValueError, RuntimeError):
            return None

    def _read_header(self, descriptor: int) -> bool:
        return os.pread(descriptor, len(_FLOCK_HEADER), 0) == _FLOCK_HEADER

    def _open_flock(self, *, create: bool) -> int:
        path = self.lock_file_path
        assert path is not None
        if create:
            filesystem = subprocess.run(["stat", "-f", "-c", "%T", "--", str(path.parent)], capture_output=True, text=True, check=True).stdout.strip()
            if filesystem not in _LOCAL_FILESYSTEMS:
                raise OSError(f"Unsupported filesystem for repository lifetime locking: {filesystem}")
        if create and not os.path.lexists(path):
            # Publish a complete protocol header in one step. A crash before
            # publication leaves no ambiguous empty lock at the canonical path.
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".auto-coder-lock-") as stream:
                stream.write(_FLOCK_HEADER)
                stream.flush()
                os.fsync(stream.fileno())
                try:
                    os.link(stream.name, path)
                except FileExistsError:
                    pass
        access = os.O_RDWR if create else os.O_RDONLY
        descriptor = os.open(path, access | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise OSError("Repository lock is not a regular file")
        return descriptor

    def _has_legacy_worktree_lock(self) -> bool:
        if self._legacy_worktree_lock is not None and os.path.lexists(self._legacy_worktree_lock):
            return True
        assert self.lock_file_path is not None
        try:
            return any(os.path.lexists(entry / "auto-coder.lock") for entry in (self.lock_file_path.parent / "worktrees").iterdir())
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def _acquire_flock(self) -> bool:
        import fcntl

        path = self.lock_file_path
        assert path is not None
        if self._has_legacy_worktree_lock():
            return False
        try:
            descriptor = self._open_flock(create=True)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Error opening repository lock: {error}", file=sys.stderr)
            return False
        try:
            if not self._read_header(descriptor):
                return False
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Check the locked inode before writing diagnostics. All updated
            # callers leave the rendezvous in place, including unlock.
            if not os.path.samestat(os.fstat(descriptor), path.lstat()):
                return False
            os.ftruncate(descriptor, len(_FLOCK_HEADER))
            os.pwrite(descriptor, json.dumps(self._owner_info().to_dict()).encode("utf-8"), len(_FLOCK_HEADER))
            self._descriptor = descriptor
            self._owner_pid = os.getpid()
            return True
        except BlockingIOError:
            return False
        except OSError as error:
            print(f"Error acquiring repository lock: {error}", file=sys.stderr)
            return False
        finally:
            if self._descriptor != descriptor:
                os.close(descriptor)

    @staticmethod
    def _owner_info() -> LockInfo:
        return LockInfo(os.getpid(), platform.node(), datetime.now().isoformat())

    def is_flock_file(self) -> bool:
        if self.lock_file_path is None:
            return False
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(self.lock_file_path, flags), "rb") as stream:
                return stat.S_ISREG(os.fstat(stream.fileno()).st_mode) and stream.read(len(_FLOCK_HEADER)) == _FLOCK_HEADER
        except OSError:
            return False

    def acquire_lock(self, force: bool = False) -> bool:
        """Acquire a lock.

        This method is called automatically when using LockManager as a context manager.
        For manual lock management, call this method explicitly and ensure release_lock()
        is called in a finally block.

        Args:
            force: If True, forcibly overwrite existing lock

        Returns:
            True if lock was acquired, False otherwise
        """
        if self.lock_file_path is None:
            return False

        if self.uses_flock:
            if self._descriptor is not None and self._owner_pid == os.getpid():
                return False
            return self._acquire_flock()

        if self.is_flock_file():
            return False
        if not force and self.is_locked():
            # Lock exists and not forcing
            return False

        if force and self.is_locked():
            # Remove existing lock if forcing
            self.release_lock()

        lock_info = self._owner_info()

        try:
            with open(self.lock_file_path, "w") as f:
                json.dump(lock_info.to_dict(), f, indent=2)
            return True
        except Exception as e:
            print(f"Error creating lock file: {e}", file=sys.stderr)
            return False

    def is_locked(self) -> bool:
        """Report an active holder or a legacy or unavailable lock."""
        if self.lock_file_path is None:
            return False
        if not self.uses_flock:
            return self.lock_file_path.exists()
        if self._has_legacy_worktree_lock():
            return True
        import fcntl

        try:
            descriptor = self._open_flock(create=False)
        except FileNotFoundError:
            return os.path.lexists(self.lock_file_path)
        except OSError:
            return True
        try:
            if not self._read_header(descriptor):
                return True
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except OSError:
            return True
        finally:
            os.close(descriptor)

    def release_lock(self) -> None:
        """Release this instance's lifetime lock or remove a legacy file.

        This method is called automatically when using LockManager as a context manager.
        For manual lock management, ensure this is called in a finally block.
        """
        if self.lock_file_path is None:
            return
        if self.uses_flock:
            if self._descriptor is not None and self._owner_pid == os.getpid():
                os.close(self._descriptor)
                self._descriptor = None
                self._owner_pid = None
            return
        if self.is_flock_file():
            return
        try:
            if self.lock_file_path.exists():
                self.lock_file_path.unlink()
        except Exception as e:
            print(f"Error removing lock file: {e}", file=sys.stderr)

    def get_lock_info_obj(self) -> Optional[LockInfo]:
        """Get information about the current lock."""
        path = self.lock_file_path
        if path is None or not self.is_locked():
            return None

        try:
            with path.open("rb") as stream:
                if stream.read(len(_FLOCK_HEADER)) != _FLOCK_HEADER:
                    stream.seek(0)
                data = json.load(stream)
            return LockInfo.from_dict(data)
        except Exception as e:
            print(f"Error reading lock file: {e}", file=sys.stderr)
            return None

    def print_lock_info(self) -> None:
        """Print information about the current lock."""
        if self.lock_file_path is None:
            print("Not in a git repository. No lock file available.")
            return

        lock_info = self.get_lock_info_obj()
        if not lock_info:
            print("No lock file found.")
            return

        print(f"Lock file: {self.lock_file_path}")
        print(f"PID: {lock_info.pid}")
        print(f"Hostname: {lock_info.hostname}")
        print(f"Started at: {lock_info.started_at}")

        # Check if process is still running
        if self._is_process_running(lock_info.pid):
            print("Status: Process is still running")
        else:
            print("Status: Process is no longer running (stale lock)")
            print("You can use '--force' to override or 'auto-coder unlock' to remove the lock.")

    def _is_process_running(self, pid: int) -> bool:
        """Check if a process is still running."""
        try:
            # On Unix systems, we can check if the process exists
            if platform.system() == "Windows":
                import ctypes

                return ctypes.windll.kernel32.OpenProcess(1, False, pid) != 0  # type: ignore
            else:
                # Check if process exists by sending signal 0
                os.kill(pid, 0)
                return True
        except (OSError, ProcessLookupError, AttributeError):
            return False

    # Alias methods with exact names as specified in issue #573

    def acquire(self, force: bool = False) -> bool:
        """Acquire a lock (alias for acquire_lock).

        This method is called automatically when using LockManager as a context manager.
        For manual lock management, call this method explicitly and ensure release()
        is called in a finally block.

        Args:
            force: If True, forcibly overwrite existing lock

        Returns:
            True if lock was acquired, False otherwise
        """
        return self.acquire_lock(force=force)

    def release(self) -> None:
        """Remove the lock file (alias for release_lock).

        This method is called automatically when using LockManager as a context manager.
        For manual lock management, ensure this is called in a finally block.
        """
        self.release_lock()

    def get_lock_info(self) -> dict:
        """Get information about the current lock.

        Returns:
            Dictionary with lock information, or empty dict if no lock exists
        """
        lock_info = self.get_lock_info_obj()
        if lock_info is None:
            return {}
        return lock_info.to_dict()

    def __enter__(self) -> "LockManager":
        """Context manager entry point.

        Acquires the lock when entering the context.

        Returns:
            Self for use in with statement
        """
        if not self.acquire_lock():
            raise RuntimeError("Failed to acquire lock")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        """Context manager exit point.

        Releases the lock when exiting the context.

        Args:
            exc_type: Exception type if an exception occurred
            exc_val: Exception value if an exception occurred
            exc_tb: Exception traceback if an exception occurred
        """
        self.release_lock()
