"""Prospective ordinary source births, never transport or separation authority.

Publication and reservation use owner -> state -> canonical-store lock order.
A pending birth is already consumable: publication need not have returned for a
parallel broad operation to cover it. Recovery can seal, but never enroll.
"""

import hashlib
import sqlite3
from dataclasses import asdict

import httpx

from .canonical_pr_blocker_ledger import BlockerDisposition, BlockerLedgerUnavailableError, PublicationIntentExistsError, PublicationSourceProvenance
from .codex_work_accounting import CodexWorkAccounting, WorkAccountingStatus
from .implementation_slots import ImplementationOwner, ImplementationSlotSnapshot, ImplementationSlotUnavailable
from .logger_config import get_logger
from .ordinary_correction_references import CanonicalCorrectionContext, correction_scope_fingerprint
from .ordinary_repair_provenance import target_revision
from .strong_correction_scope import digest, owner_binding, separate_source_subject, strict_native_evidence

FIELD = "ordinary_source_births"
logger = get_logger(__name__)


def _binding(repository, pr_number, metadata, context):
    slots, owner, incarnation, run = owner_binding(repository, pr_number)
    inventory = slots.snapshot()
    bound = next((entry for entry in inventory.owners if entry.owner == owner), None) if isinstance(inventory, ImplementationSlotSnapshot) else None
    if bound is None or bound.incarnation != incarnation or pr_number not in bound.implementation_prs:
        raise ValueError("Ordinary source has no exact current PR owner")
    if (
        not isinstance(context, CanonicalCorrectionContext)
        or not context.validation_snapshot
        or not context.requirement_manifest_identity
        or (context.repository, context.pr_number) != (repository, pr_number)
        or metadata.get("number") != pr_number
        or metadata.get("state") != "open"
        or metadata.get("merged") is True
    ):
        raise ValueError("Ordinary birth requires a complete current typed contract")
    for side in ("head", "base"):
        native = metadata[side]
        if not all(isinstance(value, str) and value for value in (native["ref"], native["sha"], native["repo"]["full_name"])):
            raise ValueError("Ordinary birth requires an exact native target")
    if (metadata["head"]["sha"], metadata["base"]["sha"], metadata["head"]["repo"]["full_name"], metadata["head"]["ref"], metadata["base"]["repo"]["full_name"], metadata["base"]["ref"]) != (
        context.head_sha,
        context.base_sha,
        run.publication_head_repository,
        run.publication_head_ref,
        repository,
        run.base_branch or "main",
    ):
        raise ValueError("Ordinary birth target does not match its owner and review")
    return slots, owner, incarnation, run


def _native_matches(operation, row):
    return operation.task_id == row.task_id and operation.causal_baseline == row.pre_send_turn_id and operation.send_provenance is not None and operation.send_provenance.fingerprint == row.message_fingerprint and row.logical_identity in operation.send_provenance.logical_identities


def _separate_native_owner(slots, records, owner, incarnation, run, pr_number, head_sha, row, native):
    """Prove a raw row belongs to one other active, authenticated subject.

    The caller holds the shared state lock. Read both owners from that snapshot;
    never acquire another owner's serialization lock below the state lock.
    This omits foreign inventory only and grants no scoped send authority.
    """
    from .cloud_run import CloudRunRepository
    from .codex_work_accounting import CodexSendProvenance
    from .codex_work_fence import CodexWorkFence, CodexWorkIdentity, stable_codex_operation_id

    if row.repair_repository != slots.repo_name or type(row.repair_issue_number) is not int or row.repair_issue_number <= 0 or not row.repair_owner_incarnation:
        return False
    foreign = ImplementationOwner("issue", row.repair_issue_number)
    if foreign == owner:
        return False
    foreign_record = CodexWorkAccounting._active_record(records, foreign, row.repair_owner_incarnation)
    # A reused task in another owner or a colliding operation cannot establish
    # unique physical ownership, even when the native row names one owner.
    runs = [candidate for candidate in CloudRunRepository(slots.repo_name).list_all() if candidate.task_id == row.task_id]
    if len(runs) != 1 or (runs[0].provider, runs[0].repo_name, runs[0].issue_number) != ("codex-cloud", slots.repo_name, foreign.number):
        return False
    for key, record in records.items():
        if key == foreign.key:
            continue
        accounting = record.get(CodexWorkAccounting._FIELD, {})
        if not isinstance(accounting, dict):
            return False
        operations = accounting.get("operations", {})
        if not isinstance(operations, dict) or any(not isinstance(operation, dict) or operation.get("task_id") == row.task_id for operation in operations.values()):
            return False
    manager = CodexWorkAccounting(slots)
    manager._complete_accounting(foreign_record)
    inventory = manager._snapshot_from_record(foreign, row.repair_owner_incarnation, foreign_record)
    matches = [operation for operation in inventory.operations if _native_matches(operation, row)]
    if inventory.accounting_status is not WorkAccountingStatus.COMPLETE or len(matches) != 1:
        return False
    operation = matches[0]
    provenance = operation.send_provenance
    if operation.kind != "follow-up" or operation.logical_operation_id != stable_codex_operation_id(operation.kind, operation.source_request_id) or operation.source_request_id != ",".join(provenance.logical_identities) or provenance.outcome not in {"reserved", "unknown", "accepted"}:
        return False
    target = (slots.repo_name, foreign.number, row.repair_owner_incarnation, provenance.pr_number, provenance.head_sha, provenance.head_branch, provenance.base_branch)
    group = [member for member in native.values() if (member.task_id, member.message_fingerprint, member.pre_send_turn_id) == (row.task_id, row.message_fingerprint, row.pre_send_turn_id)]
    if sorted(member.logical_identity for member in group) != list(provenance.logical_identities):
        return False
    for member in group:
        if (member.repair_repository, member.repair_issue_number, member.repair_owner_incarnation, member.repair_pr_number, member.repair_head_sha, member.repair_head_branch, member.repair_base_branch) != target or (provenance.outcome == "accepted" and member.status != "delivered"):
            return False
    fence = CodexWorkFence(manager)
    current = CodexWorkIdentity(slots.repo_name, owner.number, incarnation, "ordinary-birth-observation", "follow-up", "ordinary-birth-observation", run.task_id)
    current_target = CodexSendProvenance("0" * 64, ("ordinary-birth-observation",), pr_number, head_sha, run.publication_head_ref, run.base_branch or "main")
    previous = CodexWorkIdentity(slots.repo_name, foreign.number, row.repair_owner_incarnation, operation.logical_operation_id, operation.kind, operation.source_request_id, operation.task_id, operation.causal_baseline)
    subject, other = fence._subject(current, current_target), fence._subject(previous, provenance)
    return subject is not None and other is not None and subject.separate_from(other)


def _document(slots, owner, incarnation, run, pr_number, head_sha):
    records = slots._read()
    record = CodexWorkAccounting._active_record(records, owner, incarnation)
    manager = CodexWorkAccounting(slots)
    accounting = manager._complete_accounting(record)
    snapshot = manager._snapshot_from_record(owner, incarnation, record)
    if snapshot.accounting_status is not WorkAccountingStatus.COMPLETE:
        raise ValueError("Ordinary birth requires complete parsed accounting")
    # Check consistency without reconstructing, enriching or rewriting old rows.
    from .codex_work_reconstruction import production_codex_reconstructor

    reconstructor = production_codex_reconstructor(slots.repo_name, owner.number)
    CodexWorkAccounting(slots, reconstructor.consistency_ids)._require_current_reconstruction(accounting)
    native = strict_native_evidence(slots.repo_name)
    for row in native.values():
        matches = [operation for operation in snapshot.operations if _native_matches(operation, row)]
        local = len(matches) == 1 and (row.repair_repository, row.repair_issue_number, row.repair_owner_incarnation) == (slots.repo_name, owner.number, incarnation)
        if not local and not (not matches and _separate_native_owner(slots, records, owner, incarnation, run, pr_number, head_sha, row, native)):
            raise ValueError("Unaccounted native work prevents a fresh ordinary birth")
    births = accounting.get(FIELD, {})
    if not isinstance(births, dict):
        raise ValueError("Malformed ordinary birth inventory")
    return records, record, accounting, snapshot, births


def _covered(slots, owner, incarnation, task_id, provenance, row):
    return not separate_source_subject(slots, owner, incarnation, task_id, provenance, row)


def _cycle(repository, pr_number):
    from .pr_review_cycle import PrReviewCycleRepository

    cycle = PrReviewCycleRepository(repository)
    if not cycle.storage_path.exists():
        raise ValueError("Ordinary birth requires a retained review generation")
    snapshot = cycle.snapshot(pr_number)
    if snapshot.closed:
        raise ValueError("Ordinary review generation is closed")
    return snapshot


def _validate_row(row, slots, owner, incarnation):
    snapshot = row["snapshot"]
    if snapshot["version"] != 1 or row["revision"] != digest(snapshot) or (snapshot["repository"], snapshot["owner_issue"], snapshot["owner_incarnation"]) != (slots.repo_name, owner.number, incarnation) or not isinstance(row["coverage"], dict):
        raise ValueError("Ordinary source birth binding is corrupt")
    if row["seal"] is not None and row.get("sealed_revision") != digest({"birth": row["revision"], "seal": row["seal"]}):
        raise ValueError("Ordinary source seal binding is corrupt")


def _coverage(prior, task_id, kind, source_request_id, baseline, provenance):
    return {
        "prior": prior,
        "task_id": task_id,
        "kind": kind,
        "source_request_id": source_request_id,
        "causal_baseline": baseline,
        "native_membership": list(provenance.logical_identities) if provenance else [],
        "fingerprint": provenance.fingerprint if provenance else None,
    }


def record_publication_intent(ledger, context, metadata, **intent_args):
    """Only a new, typed publisher intent can enroll before its first POST.

    Optional evidence failure leaves publication unchanged and supplies no birth.
    An intent persisted before an interrupted enrollment is permanently legacy.
    """
    repository, pr_number = intent_args["repository"], intent_args["pr_number"]
    try:
        slots, owner, incarnation, run = _binding(repository, pr_number, metadata, context)
    except (ValueError, KeyError, TypeError, OSError, ImplementationSlotUnavailable):
        return ledger.record_publication_intent(**intent_args)
    with slots.serialize(owner), slots._state_lock():
        try:
            intent = ledger.record_publication_intent(**intent_args, require_new=True)
        except PublicationIntentExistsError:
            return ledger.record_publication_intent(**intent_args)
        try:
            if _binding(repository, pr_number, metadata, context)[1:] != (owner, incarnation, run):
                raise ValueError("Ordinary owner changed during enrollment")
            seed = intent_args["source_provenance"]
            if seed is None or seed.version != 1 or type(seed.publisher_app_id) is not int or seed.publisher_app_id <= 0 or not seed.publisher_login or context.api_origin.rstrip("/") != intent_args["api_origin"].rstrip("/") or (seed.head_sha, seed.base_sha) != (context.head_sha, context.base_sha):
                raise ValueError("Ordinary publication has no authenticated producer seed")
            records, record, accounting, inventory, births = _document(slots, owner, incarnation, run, pr_number, context.head_sha)
            canonical = ledger.get_snapshot(intent_args["api_origin"], repository, pr_number, require_retained_state=True)
            cycle = _cycle(repository, pr_number)
            blockers = [canonical.get_blocker(key) for key in sorted(intent.blocker_ids)]
            if not blockers or any(
                blocker is None or blocker.disposition not in {BlockerDisposition.OPEN, BlockerDisposition.RECURRENCE} or not blocker.qualified_requirements or not blocker.required_correction_outcome or blocker.reconciliation_needs or blocker.get_root_comment_ids() for blocker in blockers
            ):
                raise ValueError("Ordinary publication has no complete canonical obligation")
            snapshot = {
                "version": 1,
                "repository": repository,
                "pr_number": pr_number,
                "head_sha": context.head_sha,
                "head_repository": run.publication_head_repository,
                "head_ref": run.publication_head_ref,
                "base_branch": run.base_branch or "main",
                "base_sha": context.base_sha,
                "target_revision": target_revision(metadata),
                "owner_issue": owner.number,
                "owner_incarnation": incarnation,
                "task_id": run.task_id,
                "launch_identity": run.launch_identity,
                "context": asdict(context),
                "intent_id": intent.intent_id,
                "payload_hash": intent.payload_hash,
                "publisher_seed": asdict(seed),
                "obligations": [asdict(blocker) for blocker in blockers],
                "scope_revisions": {blocker.blocker_id: correction_scope_fingerprint(blocker) for blocker in blockers},
                "accounting_revision": inventory.revision,
                "open_epoch": cycle.open_epoch,
            }
            row = {"snapshot": snapshot, "revision": digest(snapshot), "coverage": {}, "seal": None}
            # A reservation which won the lock before enrollment can still be
            # reading future sources. Never let it leave a false fresh birth.
            for operation in inventory.operations:
                if not operation.settled and not operation.definite_non_delivery and _covered(slots, owner, incarnation, operation.task_id, operation.send_provenance, row):
                    row["coverage"][operation.logical_operation_id] = _coverage(True, operation.task_id, operation.kind, operation.source_request_id, operation.causal_baseline, operation.send_provenance)
            if intent.intent_id in births:
                raise ValueError("Ordinary source birth collision")
            births[intent.intent_id] = row
            accounting[FIELD] = births
            CodexWorkAccounting._advance_revision(record)
            slots._write(records)
        except (ValueError, KeyError, TypeError, OSError, ImplementationSlotUnavailable) as exc:
            logger.debug("Optional ordinary source birth unavailable: {}", type(exc).__name__)
        return intent


def _publication_witness(ledger, confirmation, snapshot, run):
    """Validate the exact retained native/canonical witness using local stores."""
    source = confirmation["source_provenance"]
    if not isinstance(source, PublicationSourceProvenance) or type(source.version) is not int or source.version != 1 or not source.roots or not source.review_revision:
        raise ValueError("Ordinary native confirmation is incomplete")
    if confirmation["api_origin"].rstrip("/") != snapshot["context"]["api_origin"].rstrip("/") or confirmation["intent_id"] != snapshot["intent_id"]:
        raise ValueError("Ordinary publication namespace changed")
    if any(asdict(source)[key] != value for key, value in snapshot["publisher_seed"].items() if key in {"version", "publisher_app_id", "publisher_login", "head_sha", "base_sha"}):
        raise ValueError("Ordinary native source does not match its enrollment")
    repository, pr_number = confirmation["repository"], confirmation["pr_number"]
    if (snapshot["repository"], snapshot["pr_number"]) != (repository, pr_number):
        raise ValueError("Ordinary source target namespace changed")
    retained = ledger.get_publication_intent(confirmation["api_origin"], repository, pr_number, confirmation["intent_id"])
    canonical = ledger.get_snapshot(confirmation["api_origin"], repository, pr_number, require_retained_state=True)
    if (
        retained is None
        or retained.status != "CONFIRMED"
        or (retained.destination_repo, retained.destination_pr, retained.reviewed_head_sha, retained.reviewed_base_sha) != (repository, pr_number, snapshot["head_sha"], snapshot["base_sha"])
        or retained.payload_hash != snapshot["payload_hash"]
        or retained.accepted_review_id != source.review_id
        or retained.source_provenance != source
        or len(retained.confirmed_roots) != len(source.roots)
        or set(retained.confirmed_roots) != {(root.blocker_id, root.comment_id) for root in source.roots}
        or len(source.roots) != len(snapshot["scope_revisions"])
        or {root.blocker_id for root in source.roots} != set(snapshot["scope_revisions"])
        or len({root.comment_id for root in source.roots}) != len(source.roots)
        or any(type(value) is not int or value <= 0 for value in (source.publisher_app_id, source.author_id, source.review_id))
        or any(type(root.comment_id) is not int or root.comment_id <= 0 or root.author_id != source.author_id or not root.created_at or not root.updated_at or not root.body_sha256 for root in source.roots)
    ):
        raise ValueError("Ordinary native membership does not cover the complete publication")
    for key, revision in snapshot["scope_revisions"].items():
        blocker = canonical.get_blocker(key)
        if blocker is None or blocker.disposition not in {BlockerDisposition.OPEN, BlockerDisposition.RECURRENCE} or blocker.reconciliation_needs or correction_scope_fingerprint(blocker) != revision:
            raise ValueError("Ordinary canonical obligation changed before sealing")
    members = sorted(f"{repository}#{pr_number}:codex-cloud:{run.task_id}:" + hashlib.sha256(f"comment:{root.comment_id}".encode()).hexdigest() for root in source.roots)
    return retained, canonical, {"source": asdict(source), "native_membership": members, "canonical_revision": canonical.ledger_revision}


def _confirm_canonical_once(ledger, confirmation, *, closed_birth=False):
    retained = ledger.get_publication_intent(confirmation["api_origin"], confirmation["repository"], confirmation["pr_number"], confirmation["intent_id"])
    if retained is not None and retained.status == "CONFIRMED" and retained.confirmed_roots:
        pairs = tuple(confirmation["confirmed_root_aliases"])
        if len(pairs) != len(retained.confirmed_roots) or set(pairs) != set(retained.confirmed_roots):
            raise ValueError("Confirmed ordinary canonical membership cannot be replaced")
        return ledger.get_snapshot(confirmation["api_origin"], confirmation["repository"], confirmation["pr_number"], require_retained_state=True)
    if closed_birth:
        raise ValueError("Closed ordinary source has no complete canonical confirmation")
    # Incomplete canonical receipts retain their existing authenticated native
    # reconciliation. This never enrolls or repairs ordinary birth evidence.
    return ledger.confirm_publication_intent(**confirmation)


def confirm_publication_intent(ledger, metadata_reader, **confirmation):
    """Commit canonical publication, then optionally seal without blocking slots.

    Owner serialization spans the read. Only local pin/CAS work holds shared
    state; unavailable optional evidence never undoes canonical confirmation.
    """
    repository, pr_number = confirmation["repository"], confirmation["pr_number"]
    try:
        slots, owner, incarnation, run = owner_binding(repository, pr_number)
    except (ValueError, ImplementationSlotUnavailable):
        return _confirm_canonical_once(ledger, confirmation)
    with slots.serialize(owner):
        with slots._state_lock():
            try:
                known = slots._read().get(owner.key, {}).get(CodexWorkAccounting._FIELD, {}).get(FIELD, {}).get(confirmation["intent_id"])
                closed_birth = isinstance(known, dict) and (known.get("seal") is not None or "sealed_revision" in known)
            except (ValueError, TypeError, AttributeError, OSError, ImplementationSlotUnavailable):
                closed_birth = False  # Unavailable optional evidence cannot seal.
            # This is canonical authority, outside the optional-evidence catch.
            # A previously confirmed intent is not rewritten during recovery.
            result = _confirm_canonical_once(ledger, confirmation, closed_birth=closed_birth)
            try:
                record = CodexWorkAccounting._active_record(slots._read(), owner, incarnation)
                raw = record.get(CodexWorkAccounting._FIELD, {})
                row = raw.get(FIELD, {}).get(confirmation["intent_id"]) if isinstance(raw, dict) else None
                if row is None:
                    return result  # Recovery never enrolls or reconstructs a birth.
                _validate_row(row, slots, owner, incarnation)
                snapshot = row["snapshot"]
                if row["seal"] is None and "sealed_revision" in row:
                    raise ValueError("Partial ordinary seal cannot be reconstructed")
                if (owner.number, incarnation, run.task_id, run.launch_identity) != (snapshot["owner_issue"], snapshot["owner_incarnation"], snapshot["task_id"], snapshot["launch_identity"]):
                    raise ValueError("Ordinary enrollment belongs to another owner run")
                retained, canonical, seal = _publication_witness(ledger, confirmation, snapshot, run)
                if row["seal"] is not None:
                    if row["seal"] != seal:
                        raise ValueError("Ordinary sealed source is immutable")
                    return result  # Exact sealed closure needs no optional read.
                _records, record, _accounting, _inventory, births = _document(slots, owner, incarnation, run, pr_number, snapshot["head_sha"])
                if owner_binding(repository, pr_number)[1:] != (owner, incarnation, run) or _cycle(repository, pr_number).open_epoch != snapshot["open_epoch"]:
                    raise ValueError("Ordinary source owner or generation changed before reading")
                pinned_record, pinned_row = digest(record), digest(row)
                pinned_intent, pinned_canonical, pinned_run = digest(asdict(retained)), digest(asdict(canonical)), digest(asdict(run))
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, OSError, sqlite3.Error, BlockerLedgerUnavailableError, ImplementationSlotUnavailable) as exc:
                logger.debug("Optional ordinary source seal unavailable: {}", type(exc).__name__)
                return result
        try:
            # Authenticated publisher HTTP may take 30s. Other owners must not
            # spend that interval waiting for this repository-wide state lock.
            live = metadata_reader()
            with slots._state_lock():
                fresh_slots, fresh_owner, fresh_incarnation, fresh_run = _binding(repository, pr_number, live, CanonicalCorrectionContext(**snapshot["context"]))
                if (fresh_owner, fresh_incarnation) != (owner, incarnation) or fresh_slots.repo_name != slots.repo_name or digest(asdict(fresh_run)) != pinned_run or _cycle(repository, pr_number).open_epoch != snapshot["open_epoch"]:
                    raise ValueError("Ordinary source owner or generation changed before sealing")
                if (owner.number, incarnation, run.task_id, run.launch_identity) != (snapshot["owner_issue"], snapshot["owner_incarnation"], snapshot["task_id"], snapshot["launch_identity"]) or target_revision(live) != snapshot["target_revision"]:
                    raise ValueError("Ordinary source target changed before sealing")
                records, record, _accounting, _inventory, births = _document(slots, owner, incarnation, fresh_run, pr_number, snapshot["head_sha"])
                row = births.get(confirmation["intent_id"])
                if row is None or digest(row) != pinned_row or digest(record) != pinned_record:
                    raise ValueError("Ordinary source enrollment or coverage changed during optional read")
                _validate_row(row, slots, owner, incarnation)
                retained, canonical, seal = _publication_witness(ledger, confirmation, snapshot, fresh_run)
                if digest(asdict(retained)) != pinned_intent or digest(asdict(canonical)) != pinned_canonical:
                    raise ValueError("Ordinary canonical witness changed during optional read")
                row["seal"] = seal
                row["sealed_revision"] = digest({"birth": row["revision"], "seal": seal})
                CodexWorkAccounting._advance_revision(record)
                slots._write(records)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, OSError, sqlite3.Error, BlockerLedgerUnavailableError, ImplementationSlotUnavailable) as exc:
            logger.debug("Optional ordinary source seal unavailable: {}", type(exc).__name__)
        return result


def claim_sources(accounting, slots, owner, incarnation, operation_id, provenance, task_id, *, kind, source_request_id, causal_baseline):
    """Consume pending or sealed births in register's existing atomic write.

    No membership match is required: unknown/generic work is a wildcard. This
    records possible coverage only and never supplies permission to send.
    """
    births = accounting.get(FIELD, {})
    if not isinstance(births, dict):
        raise ValueError("Malformed ordinary birth inventory")
    changed = False
    for row in births.values():
        _validate_row(row, slots, owner, incarnation)
        if operation_id not in row["coverage"] and _covered(slots, owner, incarnation, task_id, provenance, row):
            row["coverage"][operation_id] = _coverage(False, task_id, kind, source_request_id, causal_baseline, provenance)
            changed = True
    return changed
