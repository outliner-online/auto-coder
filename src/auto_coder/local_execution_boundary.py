"""Truthful controller-owned evidence for a finite local backend invocation."""

from __future__ import annotations

import contextlib
import contextvars
import os
import threading
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Generator, Optional

from loguru import logger

from .worktree_utils import LocalWorkspaceBinding

_DIRECT_CODEX_TYPES = frozenset({"codex", "codex-exec-cloud"})


def uses_direct_process_supervision(backend_type: str, *, editable: bool) -> bool:
    """Select the non-root OpenCode review or existing Codex launch policy."""
    backend = backend_type.lower()
    return backend in _DIRECT_CODEX_TYPES or (backend == "opencode" and not editable and os.geteuid() != 0)


class LocalBoundaryError(RuntimeError):
    """Raised when local evidence is contradictory or incomplete."""


class EvidenceStatus(str, Enum):
    """State of a fact that requires an authoritative producer."""

    UNKNOWN = "unknown"
    ESTABLISHED = "established"
    FAILED = "failed"


class BackendOutcome(str, Enum):
    UNKNOWN = "unknown"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True)
class LocalBoundaryEvidence:
    """Immutable, non-transferable snapshot of one invocation's facts."""

    boundary_id: str
    turn_id: str
    invocation_id: str
    backend_type: str
    workspace: Path
    editable: bool
    provider_session_id: Optional[str]
    backend_outcome: BackendOutcome
    filesystem_enforcement: EvidenceStatus
    publication_enforcement: EvidenceStatus
    writer_completion: EvidenceStatus
    violation_observation: EvidenceStatus
    policy_violation: bool
    failure: Optional[str]
    direct_process_completion: EvidenceStatus = EvidenceStatus.UNKNOWN

    @property
    def lifecycle_complete(self) -> bool:
        """Use the backend-specific completion criterion without inventing facts.

        Supervised Codex CLIs and non-root OpenCode review accept direct-process completion. Descendant writer
        settlement remains a separate, potentially unknown observation.
        """
        if self.backend_type.lower() in _DIRECT_CODEX_TYPES:
            return self.direct_process_completion is EvidenceStatus.ESTABLISHED
        if self.backend_type.lower() == "opencode" and not self.editable:
            return self.direct_process_completion is EvidenceStatus.ESTABLISHED or self.writer_completion is EvidenceStatus.ESTABLISHED
        return self.writer_completion is EvidenceStatus.ESTABLISHED

    @property
    def confined_result_authorized(self) -> bool:
        return self.backend_outcome is BackendOutcome.SUCCEEDED and self.filesystem_enforcement is EvidenceStatus.ESTABLISHED and self.lifecycle_complete and self.violation_observation is EvidenceStatus.ESTABLISHED and self.failure is None

    @property
    def promotable(self) -> bool:
        """Compatibility spelling for confined-result authorization."""
        return self.confined_result_authorized

    @property
    def handoff_authorized(self) -> bool:
        """Whether default local result handoff has positive lifecycle evidence.

        Filesystem/publication confinement is deliberately not a prerequisite for
        controller publication. Backend-specific lifecycle completion and violation
        observation remain mandatory. Codex direct completion does not certify
        that descendant writers have stopped.
        """
        return self.editable and self.backend_outcome is BackendOutcome.SUCCEEDED and self.lifecycle_complete and self.violation_observation is EvidenceStatus.ESTABLISHED and self.failure is None


@dataclass
class LocalExecutionBoundary:
    """Invocation-local evidence record; it does not implement enforcement."""

    binding: LocalWorkspaceBinding
    backend_type: str
    editable: bool
    boundary_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    turn_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    _provider_session_id: Optional[str] = field(default=None, init=False, repr=False)
    _backend_outcome: BackendOutcome = field(default=BackendOutcome.UNKNOWN, init=False, repr=False)
    _filesystem_enforcement: EvidenceStatus = field(default=EvidenceStatus.UNKNOWN, init=False, repr=False)
    _publication_enforcement: EvidenceStatus = field(default=EvidenceStatus.UNKNOWN, init=False, repr=False)
    _writer_completion: EvidenceStatus = field(default=EvidenceStatus.UNKNOWN, init=False, repr=False)
    _direct_process_completion: EvidenceStatus = field(default=EvidenceStatus.UNKNOWN, init=False, repr=False)
    _violation_observation: EvidenceStatus = field(default=EvidenceStatus.UNKNOWN, init=False, repr=False)
    _policy_violation: bool = field(default=False, init=False, repr=False)
    _failure: Optional[str] = field(default=None, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.backend_type.strip() or not self.binding.invocation_id or not self.turn_id:
            raise LocalBoundaryError("local turn identity is incomplete")
        if self.binding.workspace.resolve() in {
            self.binding.caller_root.resolve(),
            self.binding.caller_git_dir.resolve(),
            self.binding.caller_common_dir.resolve(),
        }:
            raise LocalBoundaryError("local execution workspace aliases caller-owned Git state")

    def record_provider_session(self, invocation_id: str, session_id: Optional[str]) -> None:
        """Associate provider metadata with this turn without granting continuation."""
        with self._lock:
            self._accept(invocation_id)
            normalized = session_id.strip() if session_id else None
            if self._provider_session_id is not None and normalized != self._provider_session_id:
                raise LocalBoundaryError("provider session identity changed during one local turn")
            self._provider_session_id = normalized

    def _accept(self, invocation_id: str) -> None:
        if invocation_id != self.binding.invocation_id:
            raise LocalBoundaryError("evidence belongs to a different local invocation")
        if self._closed:
            raise LocalBoundaryError("local invocation evidence is closed")

    def record_backend_success(self, invocation_id: str) -> None:
        with self._lock:
            self._accept(invocation_id)
            if self._backend_outcome is not BackendOutcome.FAILED:
                self._backend_outcome = BackendOutcome.SUCCEEDED

    def record_backend_failure(self, invocation_id: str, reason: str) -> None:
        with self._lock:
            self._accept(invocation_id)
            self._backend_outcome = BackendOutcome.FAILED
            self._failure = self._failure or reason.strip() or "local backend execution failed"

    def record_enforcement(
        self,
        invocation_id: str,
        *,
        filesystem: EvidenceStatus,
        publication: EvidenceStatus,
        writers: EvidenceStatus,
        violations_observed: EvidenceStatus,
    ) -> None:
        """Consume facts from future trusted runtime producers for this invocation."""
        with self._lock:
            self._accept(invocation_id)
            self._filesystem_enforcement = filesystem
            self._publication_enforcement = publication
            self._writer_completion = writers
            self._violation_observation = violations_observed
            if EvidenceStatus.FAILED in (filesystem, publication, writers, violations_observed):
                self._failure = self._failure or "local execution enforcement failed"

    def record_writer_completion(self, invocation_id: str) -> None:
        """Accept positive settlement only from an invocation supervisor."""
        with self._lock:
            self._accept(invocation_id)
            self._writer_completion = EvidenceStatus.ESTABLISHED

    def record_direct_process_completion(self, invocation_id: str) -> None:
        """Accept direct-child termination without certifying descendant settlement."""
        with self._lock:
            self._accept(invocation_id)
            self._direct_process_completion = EvidenceStatus.ESTABLISHED

    def record_filesystem_enforcement(self, invocation_id: str, status: EvidenceStatus) -> None:
        """Accept installation/lifetime truth from the filesystem producer."""
        with self._lock:
            self._accept(invocation_id)
            self._filesystem_enforcement = status
            if status is EvidenceStatus.FAILED:
                self._failure = self._failure or "filesystem enforcement failed"

    def record_violation_observation(self, invocation_id: str) -> None:
        """Record that the enforcing launcher observed this turn until settlement."""
        with self._lock:
            self._accept(invocation_id)
            self._violation_observation = EvidenceStatus.ESTABLISHED

    def report_policy_violation(self, invocation_id: str, reason: str) -> None:
        """Retain a blocked operation as advisory evidence, not execution failure."""
        with self._lock:
            self._accept(invocation_id)
            self._policy_violation = True
            logger.warning("Local execution policy denied an operation for invocation {}: {}", invocation_id, reason.strip() or "unspecified denial")

    def close(self) -> LocalBoundaryEvidence:
        with self._lock:
            self._closed = True
            return self._evidence_unlocked()

    def _evidence_unlocked(self) -> LocalBoundaryEvidence:
        return LocalBoundaryEvidence(
            boundary_id=self.boundary_id,
            turn_id=self.turn_id,
            invocation_id=self.binding.invocation_id,
            backend_type=self.backend_type,
            workspace=self.binding.workspace,
            editable=self.editable,
            provider_session_id=self._provider_session_id,
            backend_outcome=self._backend_outcome,
            filesystem_enforcement=self._filesystem_enforcement,
            publication_enforcement=self._publication_enforcement,
            writer_completion=self._writer_completion,
            direct_process_completion=self._direct_process_completion,
            violation_observation=self._violation_observation,
            policy_violation=self._policy_violation,
            failure=self._failure,
        )

    def evidence(self) -> LocalBoundaryEvidence:
        with self._lock:
            return self._evidence_unlocked()

    def require_confined_result(self, invocation_id: str, *, for_edit_promotion: bool = False) -> LocalBoundaryEvidence:
        with self._lock:
            if invocation_id != self.binding.invocation_id:
                raise LocalBoundaryError("evidence belongs to a different local invocation")
            evidence = self._evidence_unlocked()
        if for_edit_promotion and not evidence.editable:
            raise LocalBoundaryError("no-edit evidence cannot authorize edit promotion")
        if not evidence.confined_result_authorized:
            detail = f": {evidence.failure}" if evidence.failure else ""
            raise LocalBoundaryError(f"local execution lacks complete confined-result evidence{detail}")
        return evidence

    def require_promotable(self) -> LocalBoundaryEvidence:
        return self.require_confined_result(self.binding.invocation_id)

    def require_handoff_authorized(self, invocation_id: str) -> LocalBoundaryEvidence:
        with self._lock:
            if invocation_id != self.binding.invocation_id:
                raise LocalBoundaryError("evidence belongs to a different local invocation")
            evidence = self._evidence_unlocked()
        if not evidence.handoff_authorized:
            detail = f": {evidence.failure}" if evidence.failure else ""
            raise LocalBoundaryError(f"local execution lacks complete result-handoff evidence{detail}")
        return evidence


_CURRENT_BOUNDARY: contextvars.ContextVar[Optional[LocalExecutionBoundary]] = contextvars.ContextVar("auto_coder_local_execution_boundary", default=None)


def get_current_local_execution_boundary() -> Optional[LocalExecutionBoundary]:
    return _CURRENT_BOUNDARY.get()


@contextlib.contextmanager
def bind_local_execution_boundary(binding: LocalWorkspaceBinding, *, backend_type: str, editable: bool) -> Generator[LocalExecutionBoundary, None, None]:
    if _CURRENT_BOUNDARY.get() is not None:
        raise LocalBoundaryError("a local execution boundary is already active")
    boundary = LocalExecutionBoundary(binding=binding, backend_type=backend_type, editable=editable)
    token = _CURRENT_BOUNDARY.set(boundary)
    try:
        yield boundary
    finally:
        boundary.close()
        _CURRENT_BOUNDARY.reset(token)
