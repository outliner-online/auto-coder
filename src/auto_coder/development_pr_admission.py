"""Invocation-only revision fence for the Outliner development supervisor."""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterator, Optional

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobRecord
    from .merge_operation_state import MergeOperationStore

REPOSITORY = "outliner-online/outliner"


class DevelopmentAdmissionRefused(ValueError):
    """The scheduler's admitted PR is no longer the current native target."""


@dataclass(frozen=True)
class DevelopmentPRAdmission:
    number: int
    head: str

    def __post_init__(self) -> None:
        if type(self.number) is not int or self.number <= 0 or re.fullmatch(r"[0-9a-f]{40}", self.head) is None:
            raise ValueError("Invalid development PR admission")

    @property
    def url(self) -> str:
        return f"https://github.com/{REPOSITORY}/pull/{self.number}"

    def _require_identity(self, repository: str, number: object, metadata: object) -> dict:
        if not isinstance(metadata, dict):
            raise DevelopmentAdmissionRefused("Development PR admission changed or scope is unavailable")
        try:
            valid = (
                repository == REPOSITORY
                and type(number) is int
                and number == self.number
                and type(metadata["number"]) is int
                and metadata["number"] == self.number
                and metadata["html_url"] == self.url
                and metadata["base"]["repo"]["full_name"] == REPOSITORY
                and metadata["base"]["ref"] == "main"
                and metadata["head"]["sha"] == self.head
                and metadata["draft"] is False
            )
        except (KeyError, TypeError):
            valid = False
        if not valid:
            raise DevelopmentAdmissionRefused("Development PR admission changed or scope is unavailable")
        return metadata

    def require(self, repository: str, number: object, metadata: object) -> None:
        current = self._require_identity(repository, number, metadata)
        if current.get("state") != "open" or current.get("merged", False) is not False:
            raise DevelopmentAdmissionRefused("Development PR admission is no longer open")

    def _require_merged_observation(self, repository: str, number: int, metadata: object, result_sha: str | None) -> None:
        current = self._require_identity(repository, number, metadata)
        observed = current.get("merge_commit_sha")
        if current.get("state") != "closed" or current.get("merged") is not True or not isinstance(observed, str) or re.fullmatch(r"[0-9a-f]{40}", observed) is None or (result_sha is not None and result_sha != observed):
            raise DevelopmentAdmissionRefused("Development PR has no matching confirmed merge readback")


_admission: ContextVar[Optional[DevelopmentPRAdmission]] = ContextVar("development_pr_admission", default=None)
_merge_observation: ContextVar[tuple[DevelopmentPRAdmission, str | None] | None] = ContextVar("development_merge_observation", default=None)


@contextmanager
def development_pr_scope(admission: Optional[DevelopmentPRAdmission]) -> Iterator[None]:
    token = _admission.set(admission)
    try:
        yield
    finally:
        _admission.reset(token)


def admitted_pr_read(repository: str, number: int) -> bool:
    admission = _admission.get()
    return admission is not None and repository == REPOSITORY and number == admission.number


@contextmanager
def development_merge_observation(repository: str, number: int, operations: MergeOperationStore | None = None, *, allow_unknown: bool = False) -> Iterator[None]:
    """Read terminal facts only while native receipt settlement owns the attempt.

    This never changes ``require`` or authorizes a PR mutation. Unknown delivery
    is admitted only to the native managed reconciliation caller, which verifies
    its ordered work reservation and records the authoritative receipt itself.
    """
    admission = _admission.get()
    if admission is None:
        yield
        return
    if not admitted_pr_read(repository, number):
        raise DevelopmentAdmissionRefused("Merge observation differs from development admission")
    from .merge_operation_state import EffectName, EffectState, MergeOperationIdentity, get_merge_operation_store

    store = operations if operations is not None else get_merge_operation_store()
    operation = store.get(MergeOperationIdentity("https://api.github.com", repository, number))
    if operation is None or operation.expected_head_sha != admission.head:
        yield
        return
    effect = operation.effect(EffectName.MERGE)
    record = store.get_attempt(operation.identity, EffectName.MERGE, effect.generation, effect.attempt_id)
    if effect.generation != operation.generation or record is None or record.expected_head_sha != admission.head:
        yield
        return
    result_sha = effect.receipt.merge_commit_sha if effect.receipt is not None else None
    confirmed = (
        effect.state is EffectState.CONFIRMED_COMPLETE
        and record.outcome == "confirmed_complete"
        and effect.receipt is not None
        and record.receipt == effect.receipt
        and effect.receipt.target_head_sha == admission.head
        and isinstance(result_sha, str)
        and re.fullmatch(r"[0-9a-f]{40}", result_sha) is not None
    )
    unknown = allow_unknown and effect.state is EffectState.DELIVERY_UNKNOWN and record.outcome in {"delivery_unknown", "reopen_delivery_unknown"} and effect.receipt is None and record.receipt is None
    if not (confirmed or unknown):
        yield
        return
    token = _merge_observation.set((admission, result_sha))
    try:
        yield
    finally:
        _merge_observation.reset(token)


_repair_observation: ContextVar[tuple[DevelopmentPRAdmission, str, str] | None] = ContextVar("repair_observation", default=None)


@contextmanager
def development_repair_observation(job: LocalJobRecord, branch: str, candidate: str, *, controller_verified_merge: bool = False) -> Iterator[None]:
    """Scope post-send readback to a controller-verified candidate, never a new edit."""
    admission = _admission.get()
    if admission is None:
        yield
        return
    from .local_job_handoff import LocalJobKind
    from .opensandbox_issue import OPENSANDBOX_PROVIDER, opensandbox_session_pr

    if (
        not admitted_pr_read(job.repository, job.target_number)
        or job.kind not in (LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_REVIEW_CORRECTION, LocalJobKind.PR_MERGE_CONFLICT)
        or job.backend_name != OPENSANDBOX_PROVIDER
        or not (job.provider_entered or (job.kind is LocalJobKind.PR_MERGE_CONFLICT and controller_verified_merge))
        or not opensandbox_session_pr(job.repository, job.target_number)
        or admission.head != job.source_commit
        or not branch
        or candidate == admission.head
        or not re.fullmatch("[0-9a-f]{40}", candidate)
    ):
        raise DevelopmentAdmissionRefused("Repair readback differs from development admission")
    token = _repair_observation.set((admission, branch, candidate))
    try:
        yield
    finally:
        _repair_observation.reset(token)


def require_admitted_pr_read(repository: str, number: int, metadata: dict) -> None:
    admission = _admission.get()
    if admission is not None and admitted_pr_read(repository, number):
        repair = _repair_observation.get()
        if repair and repair[0] == admission:
            DevelopmentPRAdmission(number, repair[2]).require(repository, number, metadata)
            head = metadata["head"]
            if head.get("ref") != repair[1] or (head.get("repo") or {}).get("full_name") != repository:
                raise DevelopmentAdmissionRefused("Repair publication branch changed")
            return
        observation = _merge_observation.get()
        if observation is not None and observation[0] == admission:
            admission._require_merged_observation(repository, number, metadata, observation[1])
        else:
            admission.require(repository, number, metadata)
