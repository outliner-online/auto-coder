"""Durable, incarnation-bound accounting for admitted Codex work.

This module deliberately does not submit work or retire a slot.  It supplies the
durable authority which later producer adapters and retirement code can use.
The authority is stored in the slot record so its revision and membership are
committed atomically with the slot's existing cross-process fencing token.
"""

from __future__ import annotations

import copy
import re
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Callable, Iterator, Mapping, Optional

from .implementation_slots import ImplementationOwner, ImplementationSlotRepository, ImplementationSlotUnavailable

if TYPE_CHECKING:
    from .ordinary_pair_admission import ValidatedOrdinaryClaim


class WorkAccountingStatus(str, Enum):
    """Completeness of the obligation inventory."""

    COMPLETE = "complete"
    UNINITIALIZED = "uninitialized"
    UNAVAILABLE = "unavailable"
    UNRECONCILED = "unreconciled"


class CodexWorkPhase(str, Enum):
    """Decisive lifecycle state of one logical operation."""

    RESERVED = "reserved"
    DELIVERY_UNKNOWN = "delivery_unknown"
    ACCEPTED = "accepted"
    SETTLED = "settled"


class RetirementValidation(str, Enum):
    AUTHORIZED = "AUTHORIZED"
    STALE = "STALE"
    NON_RELEASABLE = "NON_RELEASABLE"


@dataclass(frozen=True)
class ReconstructionReceipt:
    """Proof that all named durable sources were consistently enumerated."""

    receipt_id: str
    sources: tuple[str, ...]
    consistent_sources: tuple[str, ...]
    source_operation_ids: tuple[tuple[str, tuple[str, ...]], ...] = ()
    operations: tuple["CodexWorkOperation", ...] = ()
    source_consistency_ids: tuple[tuple[str, str], ...] = ()

    @property
    def complete(self) -> bool:
        source_ids = tuple(source for source, _operation_ids in self.source_operation_ids)
        manifested_operation_ids = {operation_id for _source, operation_ids in self.source_operation_ids for operation_id in operation_ids}
        supplied_operation_ids = {operation.logical_operation_id for operation in self.operations}
        consistency_sources = tuple(source for source, _identity in self.source_consistency_ids)
        return bool(
            self.receipt_id
            and self.sources
            and len(set(self.sources)) == len(self.sources)
            and set(self.sources) == set(self.consistent_sources) == set(source_ids)
            and len(source_ids) == len(set(source_ids))
            and manifested_operation_ids == supplied_operation_ids
            and len(supplied_operation_ids) == len(self.operations)
            and set(consistency_sources) == set(self.sources)
            and len(consistency_sources) == len(set(consistency_sources))
            and all(identity for _source, identity in self.source_consistency_ids)
        )


@dataclass(frozen=True)
class CodexSendProvenance:
    """Exact before-wire facts; wildcard scope grants no separation authority."""

    fingerprint: str
    logical_identities: tuple[str, ...]
    pr_number: Optional[int] = None
    head_sha: Optional[str] = None
    head_branch: Optional[str] = None
    base_branch: Optional[str] = None
    scope: str = "wildcard"
    outcome: str = "reserved"
    publication_launch_identity: Optional[str] = None
    publication_head_repository: Optional[str] = None
    publication_head_ref: Optional[str] = None
    strong_source: Optional[str] = None
    strong_revision: Optional[str] = None

    def __post_init__(self) -> None:
        if self.scope != "wildcard" or self.outcome not in {"reserved", "unknown", "accepted", "not_delivered"}:
            raise ValueError("Unsupported Codex send provenance scope or outcome")
        if not isinstance(self.fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", self.fingerprint) is None:
            raise ValueError("Malformed Codex send provenance fingerprint")
        members = self.logical_identities
        if not isinstance(members, tuple) or not members or any(not isinstance(member, str) or not member for member in members) or tuple(sorted(set(members))) != members:
            raise ValueError("Codex send membership must be complete, unique and sorted")
        target = (self.pr_number, self.head_sha, self.head_branch, self.base_branch)
        if any(value is not None for value in target) and (
            type(self.pr_number) is not int or self.pr_number <= 0 or not isinstance(self.head_sha, str) or re.fullmatch(r"[0-9a-f]{40}", self.head_sha) is None or any(not isinstance(value, str) or not value for value in (self.head_branch, self.base_branch))
        ):
            raise ValueError("Incomplete Codex send provenance target")

        if (self.strong_source is None) != (self.strong_revision is None) or (self.strong_revision is not None and (not isinstance(self.strong_source, str) or not self.strong_source or re.fullmatch(r"[0-9a-f]{64}", self.strong_revision) is None)):
            raise ValueError("Incomplete accepted Strong source revision")
        publication = (self.publication_launch_identity, self.publication_head_repository, self.publication_head_ref)
        if any(value is not None for value in publication) and (any(not isinstance(value, str) or not value for value in publication) or any(value is not None for value in target)):
            raise ValueError("Incomplete or conflicting Codex publication subject")

    @classmethod
    def from_record(cls, raw: object) -> CodexSendProvenance:
        if not isinstance(raw, dict) or not isinstance(raw.get("logical_identities"), (list, tuple)):
            raise ValueError("Malformed Codex send provenance")
        try:
            return cls(**{**raw, "logical_identities": tuple(raw["logical_identities"])})
        except TypeError as exc:
            raise ValueError("Malformed Codex send provenance") from exc


@dataclass(frozen=True)
class CodexWorkOperation:
    logical_operation_id: str
    kind: str
    source_request_id: str
    causal_baseline: Optional[str]
    task_id: Optional[str]
    phase: CodexWorkPhase
    execution_complete: bool
    publication_complete: bool
    tracking_complete: bool
    settlement_evidence_id: Optional[str]
    accepted: bool = False
    definite_non_delivery: bool = False
    request_fingerprint: Optional[str] = None
    handoff_pr_number: Optional[int] = None
    send_provenance: Optional[CodexSendProvenance] = None
    # Receipt-only native membership; never a source-birth/scope certificate.
    native_membership: tuple[str, ...] = ()

    @property
    def settled(self) -> bool:
        completed = self.execution_complete and self.publication_complete and self.tracking_complete
        return bool(self.phase is CodexWorkPhase.SETTLED and self.settlement_evidence_id and (completed or (self.definite_non_delivery and not self.accepted)))


@dataclass(frozen=True)
class CodexWorkSnapshot:
    repository: str
    owner: ImplementationOwner
    incarnation: str
    revision: int
    accounting_status: WorkAccountingStatus
    operations: tuple[CodexWorkOperation, ...]
    reconstruction_receipt_id: Optional[str] = None
    reconstruction_consistency_ids: tuple[tuple[str, str], ...] = ()

    @property
    def releasable(self) -> bool:
        return self.accounting_status is WorkAccountingStatus.COMPLETE and all(operation.settled for operation in self.operations)


@dataclass(frozen=True)
class CodexWorkRegistration:
    snapshot: CodexWorkSnapshot
    created: bool
    send_authorized: bool


@dataclass(frozen=True)
class RetirementGuard:
    status: RetirementValidation
    snapshot: CodexWorkSnapshot


class CodexWorkAccounting:
    """Manage Codex obligations under a slot owner's serialization domain."""

    _FIELD = "codex_work_accounting"

    def __init__(
        self,
        slots: ImplementationSlotRepository,
        source_consistency_reader: Optional[Callable[[tuple[str, ...]], Mapping[str, str]]] = None,
    ):
        self.slots = slots
        self.source_consistency_reader = source_consistency_reader

    def initialize_fresh(self, owner: ImplementationOwner, incarnation: str) -> CodexWorkSnapshot:
        """Initialize complete-empty accounting only for an active empty admission."""
        return self._initialize(owner, incarnation, None)

    def initialize_from_receipt(self, owner: ImplementationOwner, incarnation: str, receipt: ReconstructionReceipt) -> CodexWorkSnapshot:
        if not receipt.complete:
            raise ValueError("A complete reconstruction receipt must identify every consistent durable source")
        return self._initialize(owner, incarnation, receipt)

    def reconcile_from_receipt(self, owner: ImplementationOwner, incarnation: str, receipt: ReconstructionReceipt) -> CodexWorkSnapshot:
        """Refresh source provenance without weakening already-accounted work."""
        if not receipt.complete:
            raise ValueError("A complete reconstruction receipt must identify every consistent durable source")
        with self.slots.serialize(owner), self.slots._state_lock():
            owners = self.slots._read()
            record = self._active_record(owners, owner, incarnation)
            raw = record.get(self._FIELD)
            if raw is None:
                record[self._FIELD] = {
                    "status": WorkAccountingStatus.COMPLETE.value,
                    "operations": {operation.logical_operation_id: self._operation_record(operation) for operation in receipt.operations},
                    "reconstruction_receipt_id": receipt.receipt_id,
                    "reconstruction_sources": list(receipt.sources),
                    "reconstruction_consistency_ids": dict(receipt.source_consistency_ids),
                }
            else:
                accounting = self._complete_accounting(record)
                operations = accounting["operations"]
                assert isinstance(operations, dict)
                for operation in receipt.operations:
                    encoded = self._operation_record(operation)
                    existing = operations.get(operation.logical_operation_id)
                    if existing is None:
                        operations[operation.logical_operation_id] = encoded
                    elif not isinstance(existing, dict) or any(existing.get(field) != encoded[field] for field in ("kind", "source_request_id", "causal_baseline")):
                        raise ImplementationSlotUnavailable("Reconstruction conflicts with accounted Codex work")
                    else:
                        if existing.get("task_id") != encoded["task_id"]:
                            # A pre-send reservation has no task yet. A durable
                            # accepted receipt may bind it after provider creation,
                            # including recovery after a process restart.
                            if existing.get("task_id") is not None or encoded["task_id"] is None or not operation.accepted or existing.get("definite_non_delivery") is True or existing.get("phase") == CodexWorkPhase.SETTLED.value:
                                raise ImplementationSlotUnavailable("Reconstruction conflicts with accounted Codex work")
                            existing["task_id"] = encoded["task_id"]
                            existing["accepted"] = True
                            existing["phase"] = CodexWorkPhase.ACCEPTED.value
                        # Reconstruction may recover completion facts that were
                        # durably committed after the original admission. These
                        # fields are monotonic and do not by themselves settle
                        # execution; fresh provider evidence still supplies the
                        # causal settlement certificate.
                        for field in ("publication_complete", "tracking_complete"):
                            if encoded[field] is True:
                                existing[field] = True
                        if existing.get("send_provenance") is not None and operation.phase is CodexWorkPhase.ACCEPTED:
                            provenance = CodexSendProvenance.from_record(existing["send_provenance"])
                            if provenance.fingerprint == operation.request_fingerprint and provenance.logical_identities == operation.native_membership:
                                if provenance.outcome == "not_delivered":
                                    raise ImplementationSlotUnavailable("Native acceptance conflicts with definite rejection")
                                existing["send_provenance"] = asdict(replace(provenance, outcome="accepted"))
                        for field in ("request_fingerprint", "handoff_pr_number"):
                            previous = existing.get(field)
                            incoming = encoded[field]
                            if incoming is None and existing.get("send_provenance") is not None and CodexSendProvenance.from_record(existing["send_provenance"]).publication_launch_identity:
                                continue  # Recovery receipts do not contain wire bytes; retain the producer proof.
                            if previous is not None and previous != incoming:
                                raise ImplementationSlotUnavailable("Reconstruction conflicts with the bound Codex follow-up evidence")
                            if incoming is not None:
                                existing[field] = incoming
                accounting["reconstruction_receipt_id"] = receipt.receipt_id
                accounting["reconstruction_sources"] = list(receipt.sources)
                accounting["reconstruction_consistency_ids"] = dict(receipt.source_consistency_ids)
            self._advance_revision(record)
            self.slots._write(owners)
            return self._snapshot_from_record(owner, incarnation, record)

    def _initialize(self, owner: ImplementationOwner, incarnation: str, receipt: Optional[ReconstructionReceipt]) -> CodexWorkSnapshot:
        with self.slots.serialize(owner), self.slots._state_lock():
            owners = self.slots._read()
            record = self._active_record(owners, owner, incarnation)
            existing = record.get(self._FIELD)
            if existing is not None:
                return self._snapshot_from_record(owner, incarnation, record)
            # Existing activity cannot be declared covered by a bare fresh call.
            if receipt is None and self._has_preexisting_activity(record):
                raise ImplementationSlotUnavailable("Fresh accounting cannot establish complete coverage for existing activity")
            record[self._FIELD] = {
                "status": WorkAccountingStatus.COMPLETE.value,
                "operations": {operation.logical_operation_id: self._operation_record(operation) for operation in (receipt.operations if receipt else ())},
                "reconstruction_receipt_id": receipt.receipt_id if receipt else None,
                "reconstruction_sources": list(receipt.sources) if receipt else [],
                "reconstruction_consistency_ids": dict(receipt.source_consistency_ids) if receipt else {},
            }
            self._advance_revision(record)
            self.slots._write(owners)
            snapshot = self._snapshot_from_record(owner, incarnation, record)
            return self._validate_reconstruction(snapshot)

    def snapshot(self, owner: ImplementationOwner, incarnation: str) -> CodexWorkSnapshot:
        with self.slots.serialize(owner), self.slots._state_lock():
            record = self._active_record(self.slots._read(), owner, incarnation)
            return self._validate_reconstruction(self._snapshot_from_record(owner, incarnation, record))

    def register(
        self,
        owner: ImplementationOwner,
        incarnation: str,
        *,
        logical_operation_id: str,
        kind: str,
        source_request_id: str,
        causal_baseline: Optional[str] = None,
        task_id: Optional[str] = None,
        send_provenance: Optional[CodexSendProvenance] = None,
        ordinary_claim: Optional[ValidatedOrdinaryClaim] = None,
    ) -> CodexWorkRegistration:
        """Record already-authorized work; registration grants no send authority."""
        required = (logical_operation_id, kind, source_request_id)
        if any(not value for value in required):
            raise ValueError("Logical operation, kind, and source request identities are required")
        if send_provenance is not None and (send_provenance.outcome != "reserved" or ",".join(send_provenance.logical_identities) != source_request_id):
            raise ValueError("Codex provenance does not match the reserved native membership")
        with self.slots.serialize(owner), self.slots._state_lock():
            owners = self.slots._read()
            record = self._active_record(owners, owner, incarnation)
            accounting = self._complete_accounting(record)
            self._require_current_reconstruction(accounting)
            operations = accounting["operations"]
            assert isinstance(operations, dict)
            proposed: dict[str, object] = {
                "kind": kind,
                "source_request_id": source_request_id,
                "causal_baseline": causal_baseline,
                "task_id": task_id,
                "phase": CodexWorkPhase.RESERVED.value,
                "execution_complete": False,
                "publication_complete": False,
                "tracking_complete": False,
                "settlement_evidence_id": None,
                "accepted": task_id is not None,
                "definite_non_delivery": False,
            }
            if send_provenance is not None:
                proposed["send_provenance"] = asdict(send_provenance)
                proposed["request_fingerprint"] = send_provenance.fingerprint
            from .ordinary_source_birth import claim_sources as claim_ordinary_sources

            existing = operations.get(logical_operation_id)
            if existing is not None:
                if ordinary_claim is not None:
                    raise ValueError("Ordinary prepared reservations cannot be replayed")
                immutable_fields = ("kind", "source_request_id", "causal_baseline", "task_id")
                if not isinstance(existing, dict) or any(existing.get(field) != proposed[field] for field in immutable_fields):
                    raise ValueError("Logical operation identity was replayed with different attributes")
                if send_provenance is not None:
                    previous = existing.get("send_provenance")
                    if previous is None or replace(CodexSendProvenance.from_record(previous), outcome="reserved") != send_provenance:
                        raise ValueError("Codex send provenance collision; legacy work cannot be backfilled")
                # A legacy forced execution can reuse an old operation. It
                # must still consume sources born since that reservation.
                if claim_ordinary_sources(accounting, self.slots, owner, incarnation, logical_operation_id, send_provenance, task_id, kind=kind, source_request_id=source_request_id, causal_baseline=causal_baseline):
                    self._advance_revision(record)
                    self.slots._write(owners)
                return CodexWorkRegistration(self._snapshot_from_record(owner, incarnation, record), False, False)
            from .strong_correction_scope import claim_sources

            guard: AbstractContextManager = nullcontext()
            if ordinary_claim is not None:
                from .ordinary_pair_admission import reservation_claim

                guard = reservation_claim(accounting, self.slots, record, owner, incarnation, logical_operation_id, send_provenance, ordinary_claim)
            with guard:
                if not self.slots._reacquire_parked_capacity(owners, record):
                    raise ImplementationSlotUnavailable("Codex work is waiting for implementation capacity")
                claim_sources(accounting, self.slots, owner, incarnation, logical_operation_id, send_provenance, task_id)
                claim_ordinary_sources(accounting, self.slots, owner, incarnation, logical_operation_id, send_provenance, task_id, kind=kind, source_request_id=source_request_id, causal_baseline=causal_baseline)
                operations[logical_operation_id] = proposed
                self._advance_revision(record)
                self.slots._write(owners)
            return CodexWorkRegistration(self._snapshot_from_record(owner, incarnation, record), True, False)

    def record_send_outcome(self, owner: ImplementationOwner, incarnation: str, operation_id: str, *, source_request_id: str, causal_baseline: Optional[str], task_id: Optional[str], outcome: str) -> None:
        """Retain exact native outcome without settling execution/handoff work."""
        if outcome not in {"accepted", "unknown", "not_delivered"}:
            raise ValueError("Unsupported Codex native send outcome")
        with self.slots.serialize(owner), self.slots._state_lock():
            owners = self.slots._read()
            record = self._active_record(owners, owner, incarnation)
            operations = self._complete_accounting(record)["operations"]
            assert isinstance(operations, dict)
            raw = operations.get(operation_id)
            if not isinstance(raw, dict):
                raise ValueError("Native send outcome has no reservation")
            if raw.get("send_provenance") is None:
                return  # Preserve legacy evidence without invented provenance.
            if any(raw.get(key) != value for key, value in (("source_request_id", source_request_id), ("causal_baseline", causal_baseline), ("task_id", task_id))):
                raise ValueError("Native send outcome does not match its exact reservation")
            provenance = CodexSendProvenance.from_record(raw["send_provenance"])
            if provenance.outcome not in {"reserved", "unknown", outcome} or (provenance.outcome == "unknown" and outcome == "not_delivered"):
                raise ValueError("Native outcome would weaken previous send evidence")
            if provenance.outcome != outcome:
                raw["send_provenance"] = asdict(replace(provenance, outcome=outcome))
                self._advance_revision(record)
                self.slots._write(owners)

    def settle_proven_non_delivery(
        self,
        owner: ImplementationOwner,
        incarnation: str,
        logical_operation_id: str,
        *,
        evidence_id: str,
        source_request_id: str,
        causal_baseline: str,
        task_id: str,
        request_fingerprint: str,
    ) -> CodexWorkSnapshot:
        """Settle an ambiguous follow-up proven never delivered by complete WHAM history.

        Never reclassifies an ``ACCEPTED`` or already ``SETTLED`` operation, and
        requires exact identity, baseline, task, fingerprint, and cryptographic
        non-delivery evidence binding.
        """
        from .codex_followup_causality import NON_DELIVERY_EVIDENCE_PREFIX

        if not isinstance(evidence_id, str) or not evidence_id.startswith(NON_DELIVERY_EVIDENCE_PREFIX) or len(evidence_id) <= len(NON_DELIVERY_EVIDENCE_PREFIX):
            raise ValueError("A complete-graph WHAM non-delivery evidence identity is required")
        with self.slots.serialize(owner), self.slots._state_lock():
            owners = self.slots._read()
            record = self._active_record(owners, owner, incarnation)
            accounting = self._complete_accounting(record)
            operations = accounting["operations"]
            assert isinstance(operations, dict)
            raw = operations.get(logical_operation_id)
            if not isinstance(raw, dict):
                raise KeyError(logical_operation_id)
            if raw.get("kind") != "follow-up":
                raise ValueError("Only follow-up operations can be settled by WHAM turn-graph non-delivery evidence")
            if raw.get("phase") not in {CodexWorkPhase.RESERVED.value, CodexWorkPhase.DELIVERY_UNKNOWN.value}:
                raise ValueError("Only reserved or delivery_unknown follow-ups can be settled as proven non-delivered")
            if any(
                raw.get(field) != expected
                for field, expected in (
                    ("source_request_id", source_request_id),
                    ("causal_baseline", causal_baseline),
                    ("task_id", task_id),
                    ("request_fingerprint", request_fingerprint),
                )
            ):
                raise ValueError("Non-delivery evidence does not match the accounted follow-up identity")
            if raw.get("send_provenance") is not None:
                provenance = CodexSendProvenance.from_record(raw["send_provenance"])
                if provenance.outcome not in {"reserved", "unknown"}:
                    raise ValueError("Non-delivery evidence cannot weaken an already-confirmed send outcome")
                raw["send_provenance"] = asdict(replace(provenance, outcome="not_delivered"))
            raw.update(
                task_id=None,
                accepted=False,
                definite_non_delivery=True,
                settlement_evidence_id=evidence_id,
                phase=CodexWorkPhase.SETTLED.value,
            )
            self._advance_revision(record)
            self.slots._write(owners)
            return self._snapshot_from_record(owner, incarnation, record)

    def transition(
        self,
        owner: ImplementationOwner,
        incarnation: str,
        logical_operation_id: str,
        phase: CodexWorkPhase,
        *,
        evidence_id: str,
        evidence_causal_baseline: Optional[str] = None,
        evidence_source_request_id: Optional[str] = None,
        task_id: Optional[str] = None,
        execution_complete: bool = False,
        publication_complete: bool = False,
        tracking_complete: bool = False,
        definite_non_delivery: bool = False,
    ) -> CodexWorkSnapshot:
        """Apply causally identified evidence without weakening unsettled state."""
        if not evidence_id:
            raise ValueError("A causal evidence identity is required")
        with self.slots.serialize(owner), self.slots._state_lock():
            owners = self.slots._read()
            record = self._active_record(owners, owner, incarnation)
            accounting = self._complete_accounting(record)
            operations = accounting["operations"]
            assert isinstance(operations, dict)
            raw = operations.get(logical_operation_id)
            if not isinstance(raw, dict):
                raise KeyError(logical_operation_id)
            old = copy.deepcopy(raw)
            existing_task = raw.get("task_id")
            if existing_task and task_id and existing_task != task_id:
                raise ValueError("Evidence task identity does not match the operation")
            if task_id and not existing_task:
                raw["task_id"] = task_id
                raw["accepted"] = True
            if phase is CodexWorkPhase.ACCEPTED:
                raw["accepted"] = True
            accepted = raw.get("accepted") is True or existing_task is not None
            if phase is CodexWorkPhase.SETTLED:
                if evidence_source_request_id != raw.get("source_request_id"):
                    raise ValueError("Settlement evidence does not match the operation's source request")
                if existing_task is not None and task_id != existing_task:
                    raise ValueError("Settlement evidence must identify the operation's task")
                admitted_baseline = raw.get("causal_baseline")
                if admitted_baseline is not None and evidence_causal_baseline != admitted_baseline:
                    raise ValueError("Settlement evidence does not match the operation's causal baseline")
                completed = execution_complete and publication_complete and tracking_complete
                if not completed and not (definite_non_delivery and not accepted and task_id is None):
                    raise ValueError("Settlement requires matching execution and handoff completion evidence")
                raw.update(
                    execution_complete=execution_complete,
                    publication_complete=publication_complete,
                    tracking_complete=tracking_complete,
                    settlement_evidence_id=evidence_id,
                    definite_non_delivery=definite_non_delivery,
                )
            raw["phase"] = phase.value
            if raw != old:
                self._advance_revision(record)
                self.slots._write(owners)
            return self._snapshot_from_record(owner, incarnation, record)

    @contextmanager
    def retirement_guard(self, snapshot: CodexWorkSnapshot) -> Iterator[RetirementGuard]:
        """Hold owner serialization across validation and the caller's removal boundary."""
        with self.slots.serialize(snapshot.owner), self.slots._state_lock():
            owners = self.slots._read()
            record = owners.get(snapshot.owner.key)
            status = RetirementValidation.STALE
            current = snapshot
            if snapshot.repository == self.slots.repo_name and isinstance(record, dict) and record.get("incarnation") == snapshot.incarnation:
                current = self._validate_reconstruction(self._snapshot_from_record(snapshot.owner, snapshot.incarnation, record))
                if current.revision == snapshot.revision:
                    status = RetirementValidation.AUTHORIZED if current.releasable else RetirementValidation.NON_RELEASABLE
            yield RetirementGuard(status, current)

    def _snapshot_from_record(self, owner: ImplementationOwner, incarnation: str, record: dict[str, object]) -> CodexWorkSnapshot:
        revision = record.get("activity_revision")
        if isinstance(revision, bool) or not isinstance(revision, int):
            raise ImplementationSlotUnavailable("Codex accounting requires a valid slot activity revision")
        raw = record.get(self._FIELD)
        if raw is None:
            status = WorkAccountingStatus.UNINITIALIZED
            operations: tuple[CodexWorkOperation, ...] = ()
            receipt_id = None
        elif not isinstance(raw, dict) or not isinstance(raw.get("operations"), dict):
            status, operations, receipt_id = WorkAccountingStatus.UNAVAILABLE, (), None
        else:
            try:
                status = WorkAccountingStatus(str(raw.get("status")))
                operations = tuple(self._parse_operation(key, value) for key, value in sorted(raw["operations"].items()))
                receipt = raw.get("reconstruction_receipt_id")
                receipt_id = receipt if isinstance(receipt, str) else None
            except (TypeError, ValueError):
                status, operations, receipt_id = WorkAccountingStatus.UNAVAILABLE, (), None
        consistency: tuple[tuple[str, str], ...] = ()
        if isinstance(raw, dict):
            raw_consistency = raw.get("reconstruction_consistency_ids", {})
            if isinstance(raw_consistency, dict) and all(isinstance(key, str) and isinstance(value, str) for key, value in raw_consistency.items()):
                consistency = tuple(sorted(raw_consistency.items()))
            elif raw_consistency:
                status = WorkAccountingStatus.UNAVAILABLE
        return CodexWorkSnapshot(self.slots.repo_name, owner, incarnation, revision, status, operations, receipt_id, consistency)

    def _validate_reconstruction(self, snapshot: CodexWorkSnapshot) -> CodexWorkSnapshot:
        """Invalidate a reconstructed inventory when any source identity changed."""
        if snapshot.reconstruction_receipt_id is None:
            return snapshot
        if self.source_consistency_reader is None:
            return replace(snapshot, accounting_status=WorkAccountingStatus.UNRECONCILED)
        expected = dict(snapshot.reconstruction_consistency_ids)
        if not expected:
            return replace(snapshot, accounting_status=WorkAccountingStatus.UNRECONCILED)
        try:
            current = dict(self.source_consistency_reader(tuple(sorted(expected))))
        except Exception:
            current = {}
        if current == expected:
            return snapshot
        return replace(snapshot, accounting_status=WorkAccountingStatus.UNRECONCILED)

    @staticmethod
    def _parse_operation(key: object, raw: object) -> CodexWorkOperation:
        if not isinstance(key, str) or not isinstance(raw, dict):
            raise ValueError("Malformed Codex operation")
        required_strings = ("kind", "source_request_id", "phase")
        if any(not isinstance(raw.get(field), str) or not raw[field] for field in required_strings):
            raise ValueError("Malformed Codex operation identity")
        optional_strings = ("causal_baseline", "task_id", "settlement_evidence_id")
        if any(raw.get(field) is not None and (not isinstance(raw[field], str) or not raw[field]) for field in optional_strings):
            raise ValueError("Malformed Codex operation evidence identity")
        boolean_fields = (
            "execution_complete",
            "publication_complete",
            "tracking_complete",
            "accepted",
            "definite_non_delivery",
        )
        if any(not isinstance(raw.get(field), bool) for field in boolean_fields):
            raise ValueError("Malformed Codex operation completion evidence")
        fingerprint = raw.get("request_fingerprint")
        handoff_pr = raw.get("handoff_pr_number")
        if fingerprint is not None and (not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None):
            raise ValueError("Malformed Codex prepared-message fingerprint")
        if handoff_pr is not None and (type(handoff_pr) is not int or handoff_pr <= 0):
            raise ValueError("Malformed Codex follow-up handoff PR")
        provenance = None if raw.get("send_provenance") is None else CodexSendProvenance.from_record(raw["send_provenance"])
        if provenance is not None and (",".join(provenance.logical_identities) != raw["source_request_id"] or provenance.fingerprint != fingerprint):
            raise ValueError("Codex provenance conflicts with operation membership or payload")
        phase = CodexWorkPhase(raw["phase"])
        accepted = raw["accepted"]
        definite_non_delivery = raw["definite_non_delivery"]
        settlement_evidence_id = raw.get("settlement_evidence_id")
        completed = raw["execution_complete"] and raw["publication_complete"] and raw["tracking_complete"]
        if raw.get("task_id") is not None and not accepted:
            raise ValueError("Malformed Codex acceptance evidence")
        if phase is CodexWorkPhase.SETTLED and (settlement_evidence_id is None or not (completed or (definite_non_delivery and not accepted))):
            raise ValueError("Malformed Codex settlement evidence")
        return CodexWorkOperation(
            key,
            str(raw["kind"]),
            str(raw["source_request_id"]),
            raw.get("causal_baseline"),
            raw.get("task_id"),
            CodexWorkPhase(str(raw["phase"])),
            raw["execution_complete"],
            raw["publication_complete"],
            raw["tracking_complete"],
            settlement_evidence_id,
            accepted,
            definite_non_delivery,
            fingerprint,
            handoff_pr,
            provenance,
        )

    @staticmethod
    def _operation_record(operation: CodexWorkOperation) -> dict[str, object]:
        return {
            "kind": operation.kind,
            "source_request_id": operation.source_request_id,
            "causal_baseline": operation.causal_baseline,
            "task_id": operation.task_id,
            "phase": operation.phase.value,
            "execution_complete": operation.execution_complete,
            "publication_complete": operation.publication_complete,
            "tracking_complete": operation.tracking_complete,
            "settlement_evidence_id": operation.settlement_evidence_id,
            "accepted": operation.accepted,
            "definite_non_delivery": operation.definite_non_delivery,
            "request_fingerprint": operation.request_fingerprint,
            "handoff_pr_number": operation.handoff_pr_number,
            **({"send_provenance": asdict(operation.send_provenance)} if operation.send_provenance is not None else {}),
        }

    @staticmethod
    def _active_record(owners: dict[str, dict[str, object]], owner: ImplementationOwner, incarnation: str) -> dict[str, object]:
        record = owners.get(owner.key)
        if record is None or record.get("incarnation") != incarnation:
            raise ImplementationSlotUnavailable("Reservation incarnation is absent, retired, or stale")
        return record

    def _complete_accounting(self, record: dict[str, object]) -> dict[str, object]:
        raw = record.get(self._FIELD)
        if not isinstance(raw, dict) or raw.get("status") != WorkAccountingStatus.COMPLETE.value or not isinstance(raw.get("operations"), dict):
            raise ImplementationSlotUnavailable("Codex accounting is not positively initialized and complete")
        return raw

    def _require_current_reconstruction(self, accounting: dict[str, object]) -> None:
        receipt_id = accounting.get("reconstruction_receipt_id")
        if receipt_id is None:
            return
        expected_raw = accounting.get("reconstruction_consistency_ids")
        if not isinstance(expected_raw, dict) or not expected_raw or self.source_consistency_reader is None:
            raise ImplementationSlotUnavailable("Codex reconstruction consistency cannot be verified")
        if not all(isinstance(source, str) and isinstance(identity, str) and identity for source, identity in expected_raw.items()):
            raise ImplementationSlotUnavailable("Codex reconstruction consistency is malformed")
        try:
            current = dict(self.source_consistency_reader(tuple(sorted(expected_raw))))
        except Exception as exc:
            raise ImplementationSlotUnavailable("Codex reconstruction sources are unreadable") from exc
        if current != expected_raw:
            raise ImplementationSlotUnavailable("Codex reconstruction receipt is stale")

    @staticmethod
    def _advance_revision(record: dict[str, object]) -> None:
        revision = record.get("activity_revision")
        if isinstance(revision, bool) or not isinstance(revision, int):
            raise ImplementationSlotUnavailable("Cannot advance an invalid activity revision")
        record["activity_revision"] = revision + 1

    @staticmethod
    def _has_preexisting_activity(record: dict[str, object]) -> bool:
        return any(record.get(field) for field in ("implementation_prs", "provider_sessions", "executions"))
