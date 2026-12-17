"""Exact interrupted native requests and durable single-use recovery identities.

These values describe controller-owned work. They do not grant test execution,
semantic completion, correction, publication or merge authority on their own.
Live readiness is intentionally not serializable here.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Mapping


@dataclass(frozen=True)
class NativeRecoveryRequest:
    """The complete selected request before preparation refused test launch."""

    repo_name: str = ""
    pr_number: int = 0
    head_sha: str = ""
    base_sha: str = ""
    validation_snapshot: str = ""
    requirement_manifest_identity: str = ""
    adopted_specification_id: str = ""
    review_input_context_identity: str = ""
    profile_digest: str = ""
    configuration_digest: str = ""
    requested_target: str = ""
    translated_target: str | None = None
    command: tuple[str, ...] = ()
    remaining_corrections: int = 0
    failure_stage: str = ""

    @property
    def is_complete(self) -> bool:
        required = (
            self.repo_name,
            self.head_sha,
            self.base_sha,
            self.validation_snapshot,
            self.requirement_manifest_identity,
            self.review_input_context_identity,
            self.profile_digest,
            self.configuration_digest,
            self.requested_target,
        )
        return (
            all(isinstance(value, str) and bool(value.strip()) for value in required)
            and type(self.pr_number) is int
            and self.pr_number > 0
            and isinstance(self.adopted_specification_id, str)
            and (self.translated_target is None or isinstance(self.translated_target, str) and bool(self.translated_target))
            and isinstance(self.command, tuple)
            and bool(self.command)
            and all(isinstance(value, str) and bool(value) for value in self.command)
            and type(self.remaining_corrections) is int
            and self.remaining_corrections in (0, 1)
            and isinstance(self.failure_stage, str)
            and self.failure_stage in {"prerequisites", "prepare", "readiness", "runner"}
        )

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: object) -> NativeRecoveryRequest | None:
        if not isinstance(value, dict) or set(value) != {item.name for item in fields(cls)}:
            return None
        command = value.get("command")
        if not isinstance(command, (list, tuple)) or not all(isinstance(argument, str) for argument in command):
            return None
        try:
            request = cls(**{**value, "command": tuple(command)})
        except (TypeError, ValueError):
            return None
        return request if request.is_complete else None


@dataclass(frozen=True)
class NativeRecoveryIdentity:
    """Bind the request to one ordinary attempt and one PR opening."""

    request: NativeRecoveryRequest = field(default_factory=NativeRecoveryRequest)
    opening_token: str = ""
    attempt_id: str = ""
    attempt_sequence: int = 0

    @property
    def is_complete(self) -> bool:
        return self.request.is_complete and isinstance(self.opening_token, str) and bool(self.opening_token) and isinstance(self.attempt_id, str) and bool(self.attempt_id) and type(self.attempt_sequence) is int and self.attempt_sequence > 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: object) -> NativeRecoveryIdentity | None:
        if not isinstance(value, dict) or set(value) != {item.name for item in fields(cls)}:
            return None
        request = NativeRecoveryRequest.from_dict(value.get("request"))
        opening_token, attempt_id, attempt_sequence = value.get("opening_token"), value.get("attempt_id"), value.get("attempt_sequence")
        if request is None or not isinstance(opening_token, str) or not isinstance(attempt_id, str) or type(attempt_sequence) is not int:
            return None
        identity = cls(request, opening_token, attempt_id, attempt_sequence)
        return identity if identity.is_complete else None


@dataclass(frozen=True)
class NativeRecoveryPublication:
    """Exact native publication observed through the dedicated reviewer App."""

    review_id: int = 0
    reviewer_app_id: int = 0
    head_sha: str = ""
    attempt_id: str = ""
    attempt_sequence: int = 0
    verdict: str = ""

    def matches(self, identity: NativeRecoveryIdentity, expected_app_id: int) -> bool:
        return (
            type(self.review_id) is int
            and self.review_id > 0
            and type(expected_app_id) is int
            and expected_app_id > 0
            and type(self.reviewer_app_id) is int
            and self.reviewer_app_id == expected_app_id
            and self.head_sha == identity.request.head_sha
            and self.attempt_id == identity.attempt_id
            and type(self.attempt_sequence) is int
            and self.attempt_sequence == identity.attempt_sequence
            and self.verdict == "INCONCLUSIVE"
        )

    @classmethod
    def from_dict(cls, value: object) -> NativeRecoveryPublication | None:
        if not isinstance(value, dict) or set(value) != {item.name for item in fields(cls)}:
            return None
        try:
            return cls(**value)
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True)
class NativeRecoveryRecord:
    """Read-only durable state; even a consumed record cannot replay readiness."""

    identity: NativeRecoveryIdentity = field(default_factory=NativeRecoveryIdentity)
    phase: str = "staged"
    retry_not_before: float | None = None
    publication: NativeRecoveryPublication | None = None
    reservation_id: str = ""
    successor_attempt_id: str = ""
    successor_sequence: int = 0
    reason: str = ""
    recheck_outcome: str = ""

    @property
    def pending(self) -> bool:
        return self.phase == "pending"

    @property
    def holds_review(self) -> bool:
        return self.phase in {"staged", "pending", "reserved", "spent"}


@dataclass(frozen=True)
class NativeRecoveryReservation:
    """One in-process owner of a successfully persisted reservation."""

    identity: NativeRecoveryIdentity
    reservation_id: str
    _owner_identity: object | None = field(default=None, repr=False, compare=False)
    _owner_pid: int = field(default=0, repr=False, compare=False)


def native_recovery_request_from_dict(value: object) -> NativeRecoveryRequest | None:
    """Restore only complete controller descriptors, never legacy diagnostics."""
    return NativeRecoveryRequest.from_dict(value)


def native_recovery_request_to_dict(request: NativeRecoveryRequest) -> Mapping[str, object]:
    return request.to_dict()
