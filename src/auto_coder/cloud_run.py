"""
CloudRun: durable lifecycle abstraction for non-Jules cloud coding runs.

This module models the lifecycle of a single Issue attempt processed by an
asynchronous cloud provider (e.g. Codex Cloud, Claude Routine, or a future
Google Cloud backend), separately from the low-level provider transport
operations represented by `CloudTaskClientBase` (starting/querying/stopping
provider tasks).

Scope note: this module intentionally does not change Jules behavior. Jules
continues to persist its own state and use its existing lifecycle paths;
it must not be migrated to this abstraction here.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .logger_config import get_logger
from .runtime_locks import ensure_lock_directory, lock_path

logger = get_logger(__name__)


def _parse_stored_int(value: object, field_name: str) -> int:
    """Parse an integer stored in the JSON repository."""
    if isinstance(value, bool):
        raise TypeError(f"{field_name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value)
    raise TypeError(f"{field_name} must be an integer")


def _parse_stored_int_list(value: object, field_name: str) -> List[int]:
    """Parse an integer list stored in the JSON repository."""
    if not isinstance(value, list):
        raise TypeError(f"{field_name} must be a list")
    return [_parse_stored_int(item, field_name) for item in value]


@dataclass
class CloudRun:
    """A durable record of one cloud provider run for a single Issue attempt.

    A `CloudRun` is identified by (repo_name, issue_number, attempt) and is
    associated with exactly one provider task/session id. It may accumulate
    zero, one, or multiple pull requests over its lifetime; recording a new
    pull request preserves every previously associated pull request.
    """

    repo_name: str
    issue_number: int
    attempt: int
    provider: str
    task_id: str = ""
    backend_name: str = ""
    environment_id: str = ""
    base_branch: str = ""
    submission_outcome: str = "accepted"
    task_url: str = ""
    pull_request_numbers: List[int] = field(default_factory=list)
    launch_identity: str = ""
    publication_head_repository: str = ""
    publication_head_ref: str = ""
    specification_repository: str = ""
    specification_branch: str = ""
    adoption_id: str = ""
    implementation_attempt: str = ""
    implementation_incarnation: str = ""
    publication_attempt: str = ""
    explicit_destination: bool = False

    @property
    def product_publication_attempt(self) -> str:
        """Read the exact reserved operation, including the identity used by existing runs."""
        return self.publication_attempt or f"codex-cloud:{self.issue_number}:{self.attempt}:{self.launch_identity}"

    def add_pull_request(self, pr_number: int) -> None:
        """Associate a pull request with this run, preserving prior associations."""
        if pr_number not in self.pull_request_numbers:
            self.pull_request_numbers.append(pr_number)

    def to_dict(self) -> Dict[str, object]:
        return {
            "repo_name": self.repo_name,
            "issue_number": self.issue_number,
            "attempt": self.attempt,
            "provider": self.provider,
            "task_id": self.task_id,
            "backend_name": self.backend_name,
            "environment_id": self.environment_id,
            "base_branch": self.base_branch,
            "submission_outcome": self.submission_outcome,
            "task_url": self.task_url,
            "pull_request_numbers": list(self.pull_request_numbers),
            "launch_identity": self.launch_identity,
            "publication_head_repository": self.publication_head_repository,
            "publication_head_ref": self.publication_head_ref,
            "specification_repository": self.specification_repository,
            "specification_branch": self.specification_branch,
            "adoption_id": self.adoption_id,
            "implementation_attempt": self.implementation_attempt,
            "implementation_incarnation": self.implementation_incarnation,
            "publication_attempt": self.publication_attempt,
            "explicit_destination": self.explicit_destination,
        }

    @staticmethod
    def from_dict(data: Dict[str, object]) -> "CloudRun":
        explicit = data.get("explicit_destination", False)
        if not isinstance(explicit, bool):
            raise ValueError("Invalid cloud destination marker")
        return CloudRun(
            repo_name=str(data["repo_name"]),
            issue_number=_parse_stored_int(data["issue_number"], "issue_number"),
            attempt=_parse_stored_int(data["attempt"], "attempt"),
            provider=str(data["provider"]),
            task_id=str(data["task_id"]),
            backend_name=str(data.get("backend_name", "")),
            environment_id=str(data.get("environment_id", "")),
            base_branch=str(data.get("base_branch", "")),
            submission_outcome=str(data.get("submission_outcome", "accepted")),
            task_url=str(data.get("task_url", "")),
            pull_request_numbers=_parse_stored_int_list(data.get("pull_request_numbers", []), "pull_request_numbers"),
            launch_identity=str(data.get("launch_identity", "")),
            publication_head_repository=str(data.get("publication_head_repository", "")),
            publication_head_ref=str(data.get("publication_head_ref", "")),
            specification_repository=str(data.get("specification_repository", "")),
            specification_branch=str(data.get("specification_branch", "")),
            adoption_id=str(data.get("adoption_id", "")),
            implementation_attempt=str(data.get("implementation_attempt", "")),
            implementation_incarnation=str(data.get("implementation_incarnation", "")),
            publication_attempt=str(data.get("publication_attempt", "")),
            explicit_destination=explicit,
        )


def _run_key(issue_number: int, attempt: int) -> str:
    return f"{issue_number}:{attempt}"


class CloudRunRepository:
    """Durable store for `CloudRun` records, keyed by (issue_number, attempt).

    State is persisted as JSON under `~/.auto-coder/<repo>/cloud_runs.json`
    (or a custom path) so it can be recovered after an Auto-Coder process
    restart, independent of any in-memory manager instance. This durability
    is what duplicate-dispatch protection relies on: a fresh
    `CloudRunRepository` instance pointed at the same storage path sees
    every run persisted by a previous process.

    Thread Safety:
    -------------
    A lock guards read-modify-write file operations.
    """

    def __init__(self, repo_name: str, storage_path: Optional[Path] = None):
        self.repo_name = repo_name
        self._lock = threading.Lock()

        if storage_path:
            self.storage_path = storage_path
        else:
            self.storage_path = Path.home() / ".auto-coder" / repo_name / "cloud_runs.json"
        self.lock_path = lock_path(repo_name, self.storage_path, "cloud-run-store")

    def _ensure_dir(self) -> None:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)

    def _read_all(self) -> Dict[str, Dict[str, object]]:
        self._ensure_dir()

        if not self.storage_path.exists():
            return {}

        with open(self.storage_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError(f"Cloud run state at {self.storage_path} is not an object")
        return raw

    def _write_all(self, data: Dict[str, Dict[str, object]]) -> bool:
        self._ensure_dir()

        temporary = self.storage_path.with_suffix(f"{self.storage_path.suffix}.{os.getpid()}.{threading.get_ident()}.tmp")
        fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, self.storage_path)
            directory_fd = os.open(str(self.storage_path.parent), os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            return True
        finally:
            if temporary.exists():
                temporary.unlink()

    def _file_lock(self):
        """Return an opened, exclusively locked cross-process lock file."""
        ensure_lock_directory(self.lock_path)
        lock_file = open(self.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        except Exception:
            lock_file.close()
            raise
        return lock_file

    def acquire_submission_claim(self, run: CloudRun) -> Tuple[CloudRun, bool]:
        """Atomically publish a suppressing claim, or return the existing owner."""
        with self._lock:
            lock_file = self._file_lock()
            try:
                data = self._read_all()
                key = _run_key(run.issue_number, run.attempt)
                raw = data.get(key)
                if raw is not None:
                    existing = CloudRun.from_dict(raw)
                    if existing.repo_name != self.repo_name or existing.provider != run.provider:
                        raise ValueError(f"Contradictory cloud ownership at {key}")
                    return existing, False
                data[key] = run.to_dict()
                self._write_all(data)
                return run, True
            finally:
                lock_file.close()

    def _check_destination(self, current: CloudRun, replacement: CloudRun) -> None:
        """Check again under the writer lock before repairing an existing cloud launch."""
        if not (current.explicit_destination or replacement.explicit_destination):
            return
        if current.explicit_destination and not replacement.explicit_destination:
            raise ValueError("A cloud launch cannot discard its explicit destination")
        if current.repo_name != self.repo_name or (current.repo_name, current.issue_number, current.attempt, current.base_branch, current.launch_identity) != (replacement.repo_name, replacement.issue_number, replacement.attempt, replacement.base_branch, replacement.launch_identity):
            raise ValueError("CloudRun destination differs from the original targeted launch")

    def update_claim(self, run: CloudRun) -> None:
        """Update a claim without permitting its provider task identity to change."""
        with self._lock:
            lock_file = self._file_lock()
            try:
                data = self._read_all()
                key = _run_key(run.issue_number, run.attempt)
                current_raw = data.get(key)
                if current_raw is None:
                    raise ValueError("Submission claim disappeared")
                current = CloudRun.from_dict(current_raw)
                self._check_destination(current, run)
                if (current.adoption_id, current.implementation_attempt, current.implementation_incarnation, current.publication_attempt) != (run.adoption_id, run.implementation_attempt, run.implementation_incarnation, run.publication_attempt):
                    raise ValueError("A cloud task cannot acquire or change its original specification receipt")
                if current.provider != run.provider or (current.task_id and current.task_id != run.task_id):
                    raise ValueError("Contradictory cloud task binding")
                data[key] = run.to_dict()
                self._write_all(data)
            finally:
                lock_file.close()

    def release_definitely_not_submitted(self, issue_number: int, attempt: int) -> None:
        """Release only a claim explicitly proven not to have crossed the boundary."""
        with self._lock:
            lock_file = self._file_lock()
            try:
                data = self._read_all()
                key = _run_key(issue_number, attempt)
                current = CloudRun.from_dict(data[key])
                if current.submission_outcome != "definitely-not-submitted":
                    raise ValueError("Only definitely-not-submitted claims may be released")
                del data[key]
                self._write_all(data)
            finally:
                lock_file.close()

    def list_all(self) -> List[CloudRun]:
        """Enumerate accepted tasks and unresolved claims for this repository."""
        with self._lock:
            return [CloudRun.from_dict(raw) for raw in self._read_all().values()]

    def list_codex_attribution_runs(self) -> List[CloudRun]:
        """Read Codex runs without deserializing unrelated provider history."""
        with self._lock:
            return [CloudRun.from_dict(raw) for raw in self._read_all().values() if raw.get("provider") == "codex-cloud"]

    def save(self, run: CloudRun) -> bool:
        """Persist (create or update) a cloud run durably."""
        with self._lock:
            lock_file = self._file_lock()
            try:
                data = self._read_all()
                key = _run_key(run.issue_number, run.attempt)
                old_raw = data.get(key)
                if old_raw is not None:
                    old = CloudRun.from_dict(old_raw)
                    if old.publication_attempt != run.publication_attempt:
                        raise ValueError("A cloud task cannot change its reserved publication attempt")
                    if old.provider != run.provider or (old.task_id and run.task_id and old.task_id != run.task_id):
                        raise ValueError("Contradictory cloud task binding")
                data[key] = run.to_dict()
                success = self._write_all(data)
            finally:
                lock_file.close()
            if success:
                logger.info(f"Persisted cloud run for issue #{run.issue_number} attempt {run.attempt} " f"(provider={run.provider}, task_id={run.task_id})")
            return success

    def repair_accepted(self, run: CloudRun) -> CloudRun:
        """Create an accepted projection or non-destructively confirm it.

        Replay data is intentionally not allowed to replace configuration or
        monitoring fields already written by the original dispatch.
        """
        with self._lock:
            lock_file = self._file_lock()
            try:
                data = self._read_all()
                key = _run_key(run.issue_number, run.attempt)
                old_raw = data.get(key)
                if old_raw is not None:
                    old = CloudRun.from_dict(old_raw)
                    self._check_destination(old, run)
                    if (old.adoption_id, old.implementation_attempt, old.implementation_incarnation, old.publication_attempt) != (run.adoption_id, run.implementation_attempt, run.implementation_incarnation, run.publication_attempt):
                        raise ValueError("The retained cloud run has a different specification or execution")
                    if not old.task_id and old.submission_outcome == "indeterminate":
                        if (old.provider, old.backend_name, old.environment_id, old.base_branch) != (
                            run.provider,
                            run.backend_name,
                            run.environment_id,
                            run.base_branch,
                        ):
                            raise ValueError("Contradictory accepted cloud run provenance")
                        old.task_id = run.task_id
                        old.task_url = run.task_url
                        old.submission_outcome = "accepted"
                        data[key] = old.to_dict()
                        self._write_all(data)
                        return old
                    if (old.provider, old.task_id, old.backend_name) != (run.provider, run.task_id, run.backend_name):
                        raise ValueError("Contradictory accepted cloud run")
                    if run.task_url and old.task_url != run.task_url:
                        old.task_url = run.task_url
                        data[key] = old.to_dict()
                        self._write_all(data)
                    return old
                if not run.task_id or not run.backend_name or not run.environment_id or not run.base_branch:
                    raise ValueError("Accepted cloud run provenance is incomplete")
                data[key] = run.to_dict()
                self._write_all(data)
                return run
            finally:
                lock_file.close()

    def get(self, issue_number: int, attempt: int) -> Optional[CloudRun]:
        """Load a cloud run for the given issue/attempt, if any."""
        with self._lock:
            data = self._read_all()
            raw = data.get(_run_key(issue_number, attempt))
            if raw is None:
                return None
            return CloudRun.from_dict(raw)

    def get_by_task_id(self, task_id: str) -> Optional[CloudRun]:
        """Reverse lookup a cloud run by its provider task/session id.

        Intended for duplicate-dispatch protection: callers can check
        whether a task id is already durably tracked before starting a new
        provider task for the same Issue attempt.
        """
        with self._lock:
            data = self._read_all()
            for raw in data.values():
                if raw.get("task_id") == task_id:
                    return CloudRun.from_dict(raw)
            return None

    def list_for_issue(self, issue_number: int) -> List[CloudRun]:
        """List all persisted runs (across attempts) for an issue, ordered by attempt."""
        with self._lock:
            data = self._read_all()
            runs = [CloudRun.from_dict(raw) for raw in data.values() if _parse_stored_int(raw.get("issue_number", -1), "issue_number") == issue_number]
            runs.sort(key=lambda r: r.attempt)
            return runs

    def add_pull_request(self, issue_number: int, attempt: int, pr_number: int) -> Optional[CloudRun]:
        """Associate a pull request with an existing run, preserving prior PRs.

        Returns the updated `CloudRun`, or None if no run exists for the
        given issue/attempt.
        """
        with self._lock:
            lock_file = self._file_lock()
            try:
                data = self._read_all()
                key = _run_key(issue_number, attempt)
                raw = data.get(key)
                if raw is None:
                    return None
                run = CloudRun.from_dict(raw)
                run.add_pull_request(pr_number)
                data[key] = run.to_dict()
                self._write_all(data)
                return run
            finally:
                lock_file.close()


@dataclass
class CloudRunEvent:
    """A lifecycle event proposing that a `CloudRun` transition to a new attempt.

    Generic lifecycle code constructs this event and asks a `CloudRunPolicy`
    whether the transition is allowed, without needing to know which
    provider produced the run.
    """

    run: CloudRun
    reason: str
    proposed_attempt: int


class CloudRunPolicy(ABC):
    """Provider-supplied policy for cloud-run lifecycle decisions.

    Implementations encode provider-specific rules (for example, "this
    provider may auto-retry on an empty pull request" vs. "this provider
    never auto-retries") so that generic lifecycle code can ask the policy
    for a decision without branching on a concrete provider name such as
    `codex-cloud`, `claude-routine`, or a future Google backend.
    """

    @abstractmethod
    def allow_new_attempt(self, event: CloudRunEvent) -> bool:
        """Return True if `event` may transition the run to a new attempt."""
        raise NotImplementedError


def evaluate_new_attempt(event: CloudRunEvent, policy: CloudRunPolicy) -> bool:
    """Ask `policy` whether `event` may start a new attempt for its run.

    This is the single generic entry point lifecycle code should use to make
    this decision; it never inspects `event.run.provider` itself, so adding
    a new provider only requires supplying a new `CloudRunPolicy`.
    """
    return policy.allow_new_attempt(event)
