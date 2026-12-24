"""Durable, overlap-safe identities for adversarial-validation attempts."""

from __future__ import annotations

import fcntl
import json
import math
import os
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Optional

from .native_test_recovery import NativeRecoveryIdentity, NativeRecoveryPublication, NativeRecoveryRecord, NativeRecoveryReservation
from .runtime_locks import ensure_lock_directory, lock_path

if TYPE_CHECKING:
    from .native_test_preparation import NativeTestReadiness


def _native_recovery_record(value: object) -> NativeRecoveryRecord | None:
    """Reject incomplete records instead of making legacy state executable."""
    if value is None:
        return None
    if not isinstance(value, dict) or value.get("version") != 1:
        raise RuntimeError("Native environment recovery state is invalid")
    identity = NativeRecoveryIdentity.from_dict(value.get("identity"))
    phase = value.get("phase")
    if identity is None or not isinstance(phase, str) or phase not in {"staged", "pending", "reserved", "spent", "consumed", "invalidated"}:
        raise RuntimeError("Native environment recovery identity or phase is invalid")
    deadline = value.get("retry_not_before")
    if deadline is not None and (type(deadline) not in (float, int) or not math.isfinite(deadline) or deadline <= 0):
        raise RuntimeError("Native environment recovery deadline is invalid")
    publication = NativeRecoveryPublication.from_dict(value.get("publication"))
    if phase in {"pending", "reserved", "spent", "consumed"} and (deadline is None or publication is None or not publication.matches(identity, publication.reviewer_app_id)):
        raise RuntimeError("Native environment recovery publication is incomplete")
    for key in ("reservation_id", "successor_attempt_id", "reason", "recheck_outcome"):
        if not isinstance(value.get(key, ""), str):
            raise RuntimeError("Native environment recovery result is invalid")
    successor_sequence = value.get("successor_sequence", 0)
    if type(successor_sequence) is not int or successor_sequence < 0:
        raise RuntimeError("Native environment recovery successor is invalid")
    if phase in {"reserved", "spent", "consumed"} and not value.get("reservation_id"):
        raise RuntimeError("Native environment recovery reservation is missing")
    if phase == "consumed" and (not value.get("successor_attempt_id") or successor_sequence <= identity.attempt_sequence):
        raise RuntimeError("Native environment recovery successor is missing")
    return NativeRecoveryRecord(identity, phase, deadline, publication, value.get("reservation_id", ""), value.get("successor_attempt_id", ""), successor_sequence, value.get("reason", ""), value.get("recheck_outcome", ""))


def _recovery_payload(record: NativeRecoveryRecord) -> dict[str, object]:
    return {"version": 1, **asdict(record)}


@dataclass(frozen=True)
class AdversarialValidationAttempt:
    attempt_id: str = ""
    sequence: int = 0


@dataclass(frozen=True)
class ClosureReviewTarget:
    """Exact review inputs for a confirmed approval or a nonblocking operational error."""

    repository: str
    pr_number: int
    open_epoch: int
    head_sha: str
    base_sha: str
    contract_identity: str
    policy_identity: str
    strong_round_id: str
    finding_set_revision: int


@dataclass(frozen=True)
class ClosureRecovery:
    approval: AdversarialValidationAttempt
    historical_error: AdversarialValidationAttempt | None = None
    prior_approvals: tuple[AdversarialValidationAttempt, ...] = ()


@dataclass(frozen=True)
class RegisteredAttempt:
    """Read-only view of one durably registered attempt."""

    attempt_id: str = ""
    sequence: int = 0
    pr_number: int = 0
    head_sha: str = ""
    status: str = ""


class ScopedReconciliationAlreadyStarted(RuntimeError):
    """An ordinary review already owns this exact scoped reconciliation input."""


class AdversarialValidationAttemptRepository:
    """Allocate attempts atomically and update only the identified attempt."""

    def __init__(self, repo_name: str, storage_path: Optional[Path] = None):
        self.repo_name = repo_name
        self.storage_path = storage_path or Path.home() / ".auto-coder" / repo_name / "adversarial_validation_attempts.json"
        self.lock_path = lock_path(repo_name, self.storage_path, "adversarial-attempt-store")
        self.transition_lock_path = lock_path(repo_name, self.storage_path, "adversarial-transition")
        self._recovery_owner = object()
        self._consumption_attempted: set[str] = set()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        ensure_lock_directory(self.lock_path)
        with self.lock_path.open("a+", encoding="utf-8") as lock:
            os.chmod(self.lock_path, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def serialized_transition(self) -> Iterator[None]:
        """Fence publication and merge transitions across processes.

        Attempt-state reads alone cannot close the check-to-merge race. Every
        durable publication and every final merge authority check uses this
        separate lock, while ordinary state mutations retain their short lock.
        """
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        ensure_lock_directory(self.transition_lock_path)
        with self.transition_lock_path.open("a+", encoding="utf-8") as lock:
            os.chmod(self.transition_lock_path, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _read(self) -> dict[str, object]:
        if not self.storage_path.exists():
            return {"next_sequence": 1, "attempts": []}
        with self.storage_path.open(encoding="utf-8") as stream:
            state = json.load(stream)
        if not isinstance(state, dict) or not isinstance(state.get("attempts"), list) or not isinstance(state.get("next_sequence"), int):
            raise RuntimeError("Adversarial-validation attempt state is invalid")
        return state

    def _write(self, state: dict[str, object]) -> None:
        temporary = self.storage_path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(state, stream, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.storage_path)
        directory = os.open(self.storage_path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    @staticmethod
    def _allocate_locked(state: dict[str, object], pr_number: int, head_sha: str, *, recovery_origin: str = "") -> AdversarialValidationAttempt:
        next_sequence = state["next_sequence"]
        if type(next_sequence) is not int or next_sequence <= 0:
            raise RuntimeError("Adversarial-validation attempt sequence is invalid")
        attempts = state["attempts"]
        assert isinstance(attempts, list)
        for item in attempts:
            if not isinstance(item, dict) or item.get("pr_number") != pr_number or item.get("id") == recovery_origin:
                continue
            recovery = item.get("native_recovery")
            if isinstance(recovery, dict) and recovery.get("phase") in {"staged", "pending", "reserved", "spent"}:
                recovery.update(phase="invalidated", reason="superseded_attempt")
        attempt = AdversarialValidationAttempt(uuid.uuid4().hex, next_sequence)
        entry: dict[str, object] = {"id": attempt.attempt_id, "sequence": attempt.sequence, "pr_number": pr_number, "head_sha": head_sha, "status": "IN_PROGRESS", "started_at": time.time()}
        if recovery_origin:
            entry["native_recovery_origin"] = recovery_origin
        attempts.append(entry)
        state["next_sequence"] = next_sequence + 1
        return attempt

    def start(self, pr_number: int, head_sha: str, *, require_unattempted: bool = False, scoped_reconciliation: str = "") -> AdversarialValidationAttempt:
        # Starting an attempt participates in the same transition fence as
        # review-thread mutation/publication. Once an attempt has established
        # authority, a newer start cannot appear midway through those effects.
        with self.serialized_transition():
            with self._locked():
                state = self._read()
                if require_unattempted:
                    attempts = state["attempts"]
                    assert isinstance(attempts, list)
                    if any(isinstance(item, dict) and item.get("pr_number") == pr_number and item.get("head_sha") == head_sha for item in attempts):
                        raise RuntimeError("CI recovery cannot repeat an attempted independent review")
                attempts = state["attempts"]
                assert isinstance(attempts, list)
                if scoped_reconciliation and any(item.get("pr_number") == pr_number and item.get("scoped_reconciliation") == scoped_reconciliation for item in attempts if isinstance(item, dict)):
                    raise ScopedReconciliationAlreadyStarted()
                attempt = self._allocate_locked(state, pr_number, head_sha)
                if scoped_reconciliation:
                    attempts[-1]["scoped_reconciliation"] = scoped_reconciliation
                self._write(state)
                return attempt

    def finish(self, attempt_id: str, status: str, *, closure_review: ClosureReviewTarget | None = None) -> None:
        with self._locked():
            state = self._read()
            attempts = state["attempts"]
            assert isinstance(attempts, list)
            for item in attempts:
                if isinstance(item, dict) and item.get("id") == attempt_id:
                    if closure_review is not None and item.get("published") is True and item["status"] == "IN_PROGRESS":
                        item["closure_review"] = {"target": asdict(closure_review), "status": status, "id": attempt_id, "sequence": item["sequence"]}
                    # Allocation shares this lock, so ordering survives clock changes.
                    item["next_sequence_at_finish"] = state["next_sequence"]
                    item["status"] = status
                    item["finished_at"] = time.time()
                    self._write(state)
                    return
            raise RuntimeError("Adversarial-validation attempt identity is unknown")

    def get(self, attempt_id: str) -> Optional[RegisteredAttempt]:
        """Return the registered attempt with this identity, if any."""
        with self._locked():
            attempts = self._read()["attempts"]
        assert isinstance(attempts, list)
        for item in attempts:
            if isinstance(item, dict) and item.get("id") == attempt_id:
                return RegisteredAttempt(attempt_id, int(item["sequence"]), int(item["pr_number"]), str(item["head_sha"]), str(item.get("status", "")))
        return None

    def latest_published_sequence(self, pr_number: int, head_sha: str) -> int:
        """Return the newest start-ordered attempt with a durable verdict."""
        with self._locked():
            attempts = self._read()["attempts"]
        assert isinstance(attempts, list)
        return max(
            (int(item["sequence"]) for item in attempts if isinstance(item, dict) and item.get("pr_number") == pr_number and item.get("head_sha") == head_sha and item.get("published") is True),
            default=0,
        )

    def latest_completed_sequence(self, pr_number: int, head_sha: str) -> int:
        """Return the newest start-ordered attempt with a terminal result."""
        with self._locked():
            attempts = self._read()["attempts"]
        assert isinstance(attempts, list)
        return max(
            (int(item["sequence"]) for item in attempts if isinstance(item, dict) and item.get("pr_number") == pr_number and item.get("head_sha") == head_sha and isinstance(item.get("status"), str) and item.get("status") != "IN_PROGRESS"),
            default=0,
        )

    def _later_attempts(self, pr_number: int, head_sha: str, sequence: int) -> list[dict]:
        with self._locked():
            state = self._read()
        attempts = state["attempts"]
        assert isinstance(attempts, list)
        # Allocation is repository-wide. Check for missing rows before filtering
        # so a lost ERROR cannot turn a partial history into an all-PASS one.
        suffix = [item for item in attempts if item["sequence"] >= sequence]
        if not suffix or state["next_sequence"] != sequence + len(suffix) or any(item["sequence"] != sequence + offset for offset, item in enumerate(suffix)):
            raise RuntimeError("Incomplete ordinary review attempt history")
        if (suffix[0]["pr_number"], suffix[0]["head_sha"]) != (pr_number, head_sha):
            raise RuntimeError("Closure source belongs to another review target")
        return [item for item in suffix[1:] if item["pr_number"] == pr_number and item["head_sha"] == head_sha]

    def recovery_candidate(self, pr_number: int, head_sha: str, sequence: int) -> ClosureRecovery | None:
        """Select a candidate, never authority. Recheck the suffix after review observation."""
        return self._recovery_candidate(self._later_attempts(pr_number, head_sha, sequence))

    @staticmethod
    def _recovery_candidate(later: list[dict]) -> ClosureRecovery | None:
        if not later or later[-1]["status"] != "PASS" or not any(item["status"] == "ERROR" for item in later):
            return None
        if any(item["status"] not in {"ERROR", "PASS"} or item.get("published") is not True or not item.get("id") for item in later):
            return None
        if len({item["id"] for item in later}) != len(later):
            return None
        approval = AdversarialValidationAttempt(later[-1]["id"], later[-1]["sequence"])
        if all("closure_review" in item for item in later):
            return ClosureRecovery(approval)
        # Old attempts have neither field. Never reinterpret a modern refusal
        # or incomplete write as an older record.
        if [item["status"] for item in later[:2]] != ["ERROR", "PASS"] or any("closure_review" in item or "next_sequence_at_finish" in item for item in later[:2]):
            return None
        for previous, current in zip(later, later[1:]):
            if not 0 < previous["started_at"] <= previous["finished_at"] < current["started_at"] <= current["finished_at"] < math.inf:
                return None
            if "next_sequence_at_finish" in previous and previous["next_sequence_at_finish"] > current["sequence"]:
                return None
        for item in later[2:]:
            boundary = item.get("next_sequence_at_finish")
            if item["status"] != "PASS" or not item.get("closure_review") or type(boundary) is not int or boundary <= item["sequence"]:
                return None
        error = AdversarialValidationAttempt(later[0]["id"], later[0]["sequence"])
        prior = tuple(AdversarialValidationAttempt(item["id"], item["sequence"]) for item in later[1:-1])
        return ClosureRecovery(approval, error, prior)

    def has_unresolved_attempt_after(self, target: ClosureReviewTarget, sequence: int, recovery: ClosureRecovery | None = None) -> bool:
        """Recheck the whole suffix under the transition fence after any remote reads."""
        later = self._later_attempts(target.pr_number, target.head_sha, sequence)
        if recovery is None and all(item.get("status") == "PASS" for item in later):
            return False
        if recovery is None or target.repository != self.repo_name or recovery != self._recovery_candidate(later):
            return True
        if recovery.historical_error is not None:
            # Only the authenticated legacy pair lacks the modern target binding.
            later = later[2:]
        binding = asdict(target)
        for item in later:
            expected = {"target": binding, "status": item["status"], "id": item["id"], "sequence": item["sequence"]}
            if item.get("closure_review") != expected:
                return True
            if item["status"] == "ERROR" and not item["sequence"] < item["next_sequence_at_finish"] <= recovery.approval.sequence:
                return True
        return False

    def latest_sequence(self, pr_number: int, head_sha: str) -> int:
        """Return the newest attempt, including one that is still in progress."""
        with self._locked():
            attempts = self._read()["attempts"]
        assert isinstance(attempts, list)
        return max(
            (int(item["sequence"]) for item in attempts if isinstance(item, dict) and item.get("pr_number") == pr_number and item.get("head_sha") == head_sha),
            default=0,
        )

    def mark_published(self, attempt_id: str) -> None:
        """Mark only one attempt's result as durable without touching siblings."""
        with self._locked():
            state = self._read()
            attempts = state["attempts"]
            assert isinstance(attempts, list)
            for item in attempts:
                if isinstance(item, dict) and item.get("id") == attempt_id:
                    item["published"] = True
                    self._write(state)
                    return
            raise RuntimeError("Adversarial-validation attempt identity is unknown")

    @staticmethod
    def _origin(state: dict[str, object], identity: NativeRecoveryIdentity) -> dict[str, object] | None:
        attempts = state["attempts"]
        assert isinstance(attempts, list)
        for item in attempts:
            if isinstance(item, dict) and item.get("id") == identity.attempt_id and item.get("sequence") == identity.attempt_sequence and item.get("pr_number") == identity.request.pr_number and item.get("head_sha") == identity.request.head_sha:
                return item
        return None

    @staticmethod
    def _origin_current(state: dict[str, object], origin: dict[str, object], identity: NativeRecoveryIdentity) -> bool:
        attempts = state["attempts"]
        assert isinstance(attempts, list)
        latest = max((int(item["sequence"]) for item in attempts if isinstance(item, dict) and item.get("pr_number") == identity.request.pr_number), default=0)
        return latest == identity.attempt_sequence and origin.get("status") in {"IN_PROGRESS", "AWAITING_ACCEPTANCE", "INCONCLUSIVE"} and not origin.get("native_recovery_origin")

    def stage_native_recovery(self, identity: NativeRecoveryIdentity, *, transition_locked: bool = False) -> NativeRecoveryRecord | None:
        """Retain an accepted interruption before publication without granting work."""
        if not identity.is_complete or identity.request.repo_name != self.repo_name:
            return None
        with nullcontext() if transition_locked else self.serialized_transition():
            with self._locked():
                state = self._read()
                origin = self._origin(state, identity)
                if origin is None or not self._origin_current(state, origin, identity):
                    return None
                existing = _native_recovery_record(origin.get("native_recovery"))
                if existing is not None:
                    if existing.identity != identity and existing.phase in {"staged", "pending", "reserved", "spent"}:
                        payload = _recovery_payload(existing)
                        payload.update(phase="invalidated", reason="changed_recovery_identity")
                        origin["native_recovery"] = payload
                        self._write(state)
                        return _native_recovery_record(payload)
                    return existing
                record = NativeRecoveryRecord(identity=identity, reason="awaiting_native_publication")
                origin["native_recovery"] = _recovery_payload(record)
                self._write(state)
                return record

    def activate_native_recovery(
        self,
        identity: NativeRecoveryIdentity,
        publication: NativeRecoveryPublication,
        expected_app_id: int,
        *,
        now: float | None = None,
        delay_seconds: float = 60.0,
        transition_locked: bool = False,
    ) -> NativeRecoveryRecord | None:
        """Atomically acknowledge an exact native publication and its one timer."""
        if not identity.is_complete or identity.request.repo_name != self.repo_name or not publication.matches(identity, expected_app_id):
            return None
        observed_at = time.time() if now is None else now
        if not math.isfinite(observed_at) or not math.isfinite(delay_seconds) or not math.isfinite(observed_at + delay_seconds) or delay_seconds <= 0 or observed_at + delay_seconds <= 0:
            raise ValueError("Native environment recovery requires a finite future deadline")
        with nullcontext() if transition_locked else self.serialized_transition():
            with self._locked():
                state = self._read()
                origin = self._origin(state, identity)
                if origin is None:
                    return None
                record = _native_recovery_record(origin.get("native_recovery"))
                if record is None or record.identity != identity:
                    return None
                if not self._origin_current(state, origin, identity):
                    if record.phase in {"staged", "pending", "reserved", "spent"}:
                        payload = _recovery_payload(record)
                        payload.update(phase="invalidated", reason="superseded_attempt")
                        origin["native_recovery"] = payload
                        self._write(state)
                    return None
                if record.phase != "staged":
                    return record if record.publication == publication else None
                activated = NativeRecoveryRecord(identity=identity, phase="pending", retry_not_before=observed_at + delay_seconds, publication=publication, reason="environment_recheck_pending")
                origin["native_recovery"] = _recovery_payload(activated)
                origin["published"] = True
                self._write(state)
                return activated

    def get_native_recovery(self, pr_number: int, head_sha: str = "") -> NativeRecoveryRecord | None:
        """Read the newest retained origin, including terminal diagnostic states."""
        with self._locked():
            attempts = self._read()["attempts"]
            assert isinstance(attempts, list)
            matching = [item for item in attempts if isinstance(item, dict) and item.get("pr_number") == pr_number and (not head_sha or item.get("head_sha") == head_sha) and "native_recovery" in item]
            if not matching:
                return None
            return _native_recovery_record(max(matching, key=lambda item: int(item["sequence"]))["native_recovery"])

    def invalidate_native_recovery(self, attempt_id: str, reason: str, *, transition_locked: bool = False) -> None:
        """Permanently retire positively superseded work without changing its peer."""
        with nullcontext() if transition_locked else self.serialized_transition():
            with self._locked():
                state = self._read()
                attempts = state["attempts"]
                assert isinstance(attempts, list)
                for origin in attempts:
                    if not isinstance(origin, dict) or origin.get("id") != attempt_id:
                        continue
                    record = _native_recovery_record(origin.get("native_recovery"))
                    if record is not None and record.phase not in {"invalidated", "consumed"}:
                        payload = _recovery_payload(record)
                        payload.update(phase="invalidated", reason=reason[:500])
                        origin["native_recovery"] = payload
                        self._write(state)
                    return

    def reserve_native_recovery(self, identity: NativeRecoveryIdentity, *, now: float | None = None, transition_locked: bool = False) -> NativeRecoveryReservation | None:
        """Durably reserve before preparation; redelivery never recovers an owner."""
        if not identity.is_complete or identity.request.repo_name != self.repo_name:
            return None
        observed_at = time.time() if now is None else now
        if not math.isfinite(observed_at):
            raise ValueError("Native environment recovery requires a finite observation time")
        with nullcontext() if transition_locked else self.serialized_transition():
            with self._locked():
                state = self._read()
                origin = self._origin(state, identity)
                if origin is None:
                    return None
                record = _native_recovery_record(origin.get("native_recovery"))
                if record is None or record.phase != "pending":
                    return None
                if record.identity != identity or not self._origin_current(state, origin, identity):
                    payload = _recovery_payload(record)
                    payload.update(phase="invalidated", reason="changed_recovery_identity" if record.identity != identity else "superseded_attempt")
                    origin["native_recovery"] = payload
                    self._write(state)
                    return None
                if record.retry_not_before is None or observed_at < record.retry_not_before:
                    return None
                reservation = NativeRecoveryReservation(identity, uuid.uuid4().hex, self._recovery_owner, os.getpid())
                payload = _recovery_payload(record)
                payload.update(phase="reserved", reservation_id=reservation.reservation_id, reason="environment_recheck_reserved", recheck_outcome="unobserved")
                origin["native_recovery"] = payload
                self._write(state)
                return reservation

    def _owns_reservation(self, reservation: NativeRecoveryReservation) -> bool:
        return reservation._owner_identity is self._recovery_owner and reservation._owner_pid == os.getpid()

    def spend_native_recovery(self, reservation: NativeRecoveryReservation, reason: str, *, outcome: str = "unavailable", transition_locked: bool = False) -> NativeRecoveryRecord | None:
        """Keep a failed/ambiguous recheck visibly nonpassing, with no new timer."""
        if not self._owns_reservation(reservation):
            return None
        with nullcontext() if transition_locked else self.serialized_transition():
            with self._locked():
                state = self._read()
                origin = self._origin(state, reservation.identity)
                if origin is None:
                    return None
                record = _native_recovery_record(origin.get("native_recovery"))
                if record is None or record.phase != "reserved" or record.reservation_id != reservation.reservation_id or record.identity != reservation.identity:
                    return None
                payload = _recovery_payload(record)
                payload.update(phase="spent", reason=reason[:500], recheck_outcome=outcome[:100])
                origin["native_recovery"] = payload
                self._write(state)
                return _native_recovery_record(payload)

    def consume_native_recovery(
        self,
        reservation: NativeRecoveryReservation,
        current_identity: NativeRecoveryIdentity,
        readiness: NativeTestReadiness,
        *,
        transition_locked: bool = False,
    ) -> AdversarialValidationAttempt | None:
        """Consume matching live readiness and allocate exactly one successor."""
        if not self._owns_reservation(reservation) or reservation.reservation_id in self._consumption_attempted:
            return None
        # A failure, including an uncertain replacement, cannot be retried by
        # this owner. After restart no caller can recreate the private owner.
        self._consumption_attempted.add(reservation.reservation_id)
        from .native_test_preparation import validate_native_recovery_readiness

        if not validate_native_recovery_readiness(reservation.identity.request, readiness):
            self.spend_native_recovery(reservation, "readiness_rejected", outcome="rejected", transition_locked=transition_locked)
            return None
        with nullcontext() if transition_locked else self.serialized_transition():
            with self._locked():
                state = self._read()
                origin = self._origin(state, reservation.identity)
                if origin is None:
                    return None
                record = _native_recovery_record(origin.get("native_recovery"))
                if record is None or record.phase != "reserved" or record.reservation_id != reservation.reservation_id or record.identity != reservation.identity:
                    return None
                if current_identity != reservation.identity or not self._origin_current(state, origin, reservation.identity):
                    payload = _recovery_payload(record)
                    payload.update(phase="invalidated", reason="changed_recovery_identity" if current_identity != reservation.identity else "superseded_attempt")
                    origin["native_recovery"] = payload
                    self._write(state)
                    return None
                successor = self._allocate_locked(state, current_identity.request.pr_number, current_identity.request.head_sha, recovery_origin=current_identity.attempt_id)
                payload = _recovery_payload(record)
                payload.update(phase="consumed", successor_attempt_id=successor.attempt_id, successor_sequence=successor.sequence, reason="environment_recovery_admitted", recheck_outcome="ready")
                origin["native_recovery"] = payload
                self._write(state)
                return successor
