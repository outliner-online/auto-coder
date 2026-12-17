"""Typed ordinary alternative at the existing native pair/reservation boundary."""

import json
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from .codex_work_accounting import CodexWorkAccounting, WorkAccountingStatus
from .ordinary_repair_proposal import FIELD, INDEX_FIELD, OrdinaryPreparationCheck, PreparedOrdinaryProposal, _already_prepared, _json, _prepare_ordinary_proposal
from .ordinary_repair_provenance import OrdinaryRepairRequest
from .ordinary_source_birth import FIELD as BIRTHS_FIELD
from .ordinary_source_birth import _separate_native_owner, _validate_row
from .strong_correction_scope import owner_binding, strict_native_evidence

ATTEMPTS_FIELD = "ordinary_prepared_attempts"


@dataclass(frozen=True)
class OrdinaryPreparedClaim:
    birth_id: str
    proposal_revision: str
    scope_sha256: str


@dataclass(frozen=True)
class ValidatedOrdinaryClaim:
    claim: OrdinaryPreparedClaim
    checked: OrdinaryPreparationCheck
    context_id: str
    parent_json: str
    proof_json: str


def read_prepared(repository, pr_number, root_id):
    """Read checked private evidence only; this is never current send authority."""
    slots, owner, incarnation, run = owner_binding(repository, pr_number)
    with slots.serialize(owner), slots._state_lock():
        records = slots._read()
        record = CodexWorkAccounting._active_record(records, owner, incarnation)
        accounting = CodexWorkAccounting(slots)._complete_accounting(record)
        inventory = CodexWorkAccounting(slots)._snapshot_from_record(owner, incarnation, record)
        if inventory.accounting_status is not WorkAccountingStatus.COMPLETE:
            raise ValueError("Ordinary pair has incomplete owner accounting")
        proposals = accounting.get(FIELD, {})
        if not isinstance(proposals, dict) or not isinstance(accounting.get(ATTEMPTS_FIELD, {}), dict):
            raise ValueError("Malformed ordinary prepared inventory")
        selected = []
        for value in proposals.values():
            proposal = PreparedOrdinaryProposal(**value["proposal"])
            request = proposal.validate(recompose=False)
            if (proposal.pr_number, request.members[0].root_id) == (pr_number, root_id):
                selected.append((proposal, request))
        if len(selected) != 1:
            return None
        proposal, request = selected[0]
        birth = accounting[BIRTHS_FIELD][proposal.birth_id]
        _validate_row(birth, slots, owner, incarnation)
        _already_prepared(accounting, proposal.birth_id, birth, repository, pr_number, owner, incarnation, run, tuple(member.logical_identity for member in request.members))
        if accounting.get(INDEX_FIELD, {}).get(proposal.birth_id) != proposal.revision or proposal.birth_id in accounting.get(ATTEMPTS_FIELD, {}):
            raise ValueError("Ordinary proposal has no current indexed unclaimed record")
        if _json(birth["coverage"]) != proposal.birth_coverage_json or _json([asdict(operation) for operation in inventory.operations]) != proposal.owner_operations_json:
            raise ValueError("Ordinary proposal coverage or owner inventory changed")
        old = proposal.older[0]
        native = strict_native_evidence(repository)
        if any(key not in native or _json(asdict(native[key])) != _json(value) for key, value in json.loads(old.native_group_json).items()):
            raise ValueError("Ordinary prior physical group changed")
        if any(not _separate_native_owner(slots, records, owner, incarnation, run, pr_number, request.head_sha, row, native) for key, row in native.items() if key not in json.loads(old.native_group_json)):
            raise ValueError("Additional ordinary native history is not provably separate")
        return proposal


def ordinary_pair_context(repository, pr_number, root_id):
    """Full immutable private comparison; public projection exposes digest/IDs only."""
    proposal = read_prepared(repository, pr_number, root_id)
    if proposal is None:
        return None
    request = OrdinaryRepairRequest(**json.loads(proposal.request_json))
    old = OrdinaryRepairRequest(**json.loads(proposal.older[0].capture_json)["request"])
    roots = {str(member.root_id): member.root_sha256 for scope in (request, old) for member in scope.members}
    if len(roots) != 2:
        raise ValueError("Ordinary pair requires two exact independent native roots")
    return {
        "version": 2,
        "kind": "prepared-ordinary",
        "proposal_revision": proposal.revision,
        "proposal": asdict(proposal),
        "in_doubt_operations": [proposal.older[0].operation_id],
        "public_root_hashes": roots,
    }


def fresh_preparation(proposal, github) -> OrdinaryPreparationCheck:
    """Re-run the actual pure renderer/source checks without replacing the record."""
    from . import pr_processor as processor

    metadata = github.get_pull_request_metadata_strict(proposal.repository, proposal.pr_number)
    origin = processor._resolve_cloud_task_origin(proposal.repository, metadata, github).origin
    if origin is None or origin.provider != "codex-cloud" or origin.task_id != proposal.task_id:
        raise ValueError("Ordinary pair no longer has its authorized existing task")
    request = proposal.validate()
    threads = github.get_pr_review_threads_strict(proposal.repository, proposal.pr_number)
    pending = []
    for member in request.members:
        matches = [(thread, comment, member.logical_identity) for thread in threads for comment in thread.comments if thread.id == member.thread_id and comment.database_id == member.source_id]
        if len(matches) != 1:
            raise ValueError("Ordinary current native source is missing or ambiguous")
        pending.extend(matches)
    old = OrdinaryRepairRequest(**json.loads(proposal.older[0].capture_json)["request"])
    result = _prepare_ordinary_proposal(proposal.repository, metadata, github, origin, pending, {member.logical_identity for member in old.members}, expected=proposal)
    if not isinstance(result, OrdinaryPreparationCheck):
        raise ValueError("Ordinary immutable proposal did not pass fresh preparation")
    return result


def validate_request(accounting, identity, provenance, claim) -> ValidatedOrdinaryClaim:
    """Mandatory native reader; neither a claim nor a bool callback is authority."""
    from .pr_repair import controller_feedback_client
    from .review_repair_separation import require_ordinary_pair

    if type(claim) is not OrdinaryPreparedClaim or provenance is None or provenance.strong_source or provenance.pr_number is None:
        raise ValueError("Ordinary pair has no typed existing native request")
    github = controller_feedback_client.get()
    if github is None:
        raise ValueError("Ordinary pair requires the existing controller authority reader")
    slots, owner, incarnation, run = owner_binding(identity.repository, provenance.pr_number)
    if (owner.number, incarnation, run.task_id) != (identity.issue_number, identity.incarnation, identity.task_id):
        raise ValueError("Ordinary pair current owner changed")
    with slots._state_lock():
        record = CodexWorkAccounting._active_record(slots._read(), owner, incarnation)
        raw = accounting._complete_accounting(record)[FIELD][claim.birth_id]
        proposal = PreparedOrdinaryProposal(**raw["proposal"])
    request = proposal.validate()
    proposal = read_prepared(identity.repository, provenance.pr_number, request.members[0].root_id)
    if proposal is None or (proposal.birth_id, proposal.revision, proposal.wire_sha256) != (claim.birth_id, claim.proposal_revision, provenance.fingerprint):
        raise ValueError("Native request is not the exact prepared ordinary payload")
    if identity.operation_kind != "follow-up" or identity.source_request_id != ",".join(provenance.logical_identities) or tuple(member.logical_identity for member in request.members) != provenance.logical_identities:
        raise ValueError("Ordinary prepared native membership changed")
    if (provenance.pr_number, provenance.head_sha, provenance.head_branch, provenance.base_branch) != (request.pr_number, request.head_sha, request.head_ref, request.base_ref):
        raise ValueError("Ordinary prepared native target changed")
    # Do not run expensive render/source rechecks without a qualified verdict.
    authority = require_ordinary_pair(proposal, github)
    if authority.scope_sha256 != claim.scope_sha256:
        raise ValueError("Ordinary independent scope digest changed")
    checked = fresh_preparation(proposal, github)
    authority = require_ordinary_pair(proposal, github)
    if authority.scope_sha256 != claim.scope_sha256:
        raise ValueError("Ordinary independent scope digest changed after fresh rendering")
    return ValidatedOrdinaryClaim(claim, checked, authority.context_id, authority.parent_json, authority.proof_json)


@contextmanager
def reservation_claim(accounting, slots, record, owner, incarnation, operation_id, provenance, claim):
    """Exact CAS/one-use consumption inside the existing register transaction."""
    from . import pr_processor as processor
    from .canonical_pr_blocker_ledger import CanonicalPRBlockerLedger
    from .codex_work_fence import stable_codex_operation_id
    from .codex_work_reconstruction import production_codex_reconstructor
    from .ordinary_source_birth import _cycle
    from .review_adjudication_github import AdjudicationContextStore
    from .specification_work_state import WorkStateStore

    if type(claim) is not ValidatedOrdinaryClaim:
        raise ValueError("Ordinary reservation requires fresh native validation")
    checked = claim.checked
    proposal = checked.proposal
    if _json(record) != checked.owner_json or (proposal.owner_issue, proposal.owner_incarnation) != (owner.number, incarnation) or provenance is None or provenance.fingerprint != proposal.wire_sha256:
        raise ValueError("Ordinary owner or request changed before atomic claim")
    request = proposal.validate(recompose=False)
    members = tuple(member.logical_identity for member in request.members)
    if provenance.logical_identities != members or operation_id != stable_codex_operation_id("follow-up", ",".join(members)):
        raise ValueError("Ordinary atomic claim has different physical membership")
    attempts = accounting.setdefault(ATTEMPTS_FIELD, {})
    if not isinstance(attempts, dict) or proposal.birth_id in attempts:
        raise ValueError("Ordinary prepared source has already been consumed")
    store = AdjudicationContextStore(processor._adjudication_context_store_path())
    with store.pair_reservation_fence(claim.context_id, claim.parent_json, claim.proof_json):
        # A proof writer may have delayed acquisition. Recheck local evidence
        # after that wait, without network access or any owner acquisition.
        native = strict_native_evidence(proposal.repository)
        if _json({key: asdict(row) for key, row in native.items()}) != checked.native_json:
            raise ValueError("Ordinary native inventory changed before atomic claim")
        tokens = production_codex_reconstructor(proposal.repository, owner.number).consistency_ids(tuple(name for name, _token in checked.source_tokens))
        if dict(tokens) != dict(checked.source_tokens):
            raise ValueError("Ordinary observed source inventory changed before atomic claim")
        canonical = CanonicalPRBlockerLedger().get_snapshot("https://api.github.com", proposal.repository, proposal.pr_number, require_retained_state=True)
        if _json(asdict(canonical)) != checked.canonical_json or _json(asdict(_cycle(proposal.repository, proposal.pr_number))) != checked.cycle_json:
            raise ValueError("Ordinary canonical or review source changed before atomic claim")
        work = WorkStateStore().work(proposal.repository, owner.number)
        if work.terminal or work.adopted is None or _json(asdict(work.adopted)) != checked.adoption_json:
            raise ValueError("Ordinary adopted contract changed before atomic claim")
        _slots, current_owner, current_incarnation, run = owner_binding(proposal.repository, proposal.pr_number)
        if (current_owner, current_incarnation, run.task_id, run.launch_identity) != (owner, incarnation, proposal.task_id, proposal.launch_identity):
            raise ValueError("Ordinary owner changed before atomic claim")
        records = slots._read()
        old_keys = json.loads(proposal.older[0].native_group_json)
        if any(not _separate_native_owner(slots, records, owner, incarnation, run, proposal.pr_number, request.head_sha, row, native) for key, row in native.items() if key not in old_keys):
            raise ValueError("Foreign native subject changed before atomic ordinary claim")
        ledger = CanonicalPRBlockerLedger()
        if _json(asdict(checked.bundle)) != proposal.bundle_json:
            raise ValueError("Ordinary prepared canonical custody changed")
        retained = ledger.get_repair_bundle(checked.bundle.bundle_id)
        if retained is not None and _json(asdict(retained)) != proposal.bundle_json:
            raise ValueError("Ordinary prepared canonical bundle identity collision")
        if retained is None:
            # The normal ordinary producer records its exact bundle before
            # physical capture. Preserve that custody without changing any
            # old bundle, canonical obligation or ledger revision.
            ledger.record_repair_bundle(checked.bundle, rendered_payload=proposal.rendered_scope)
        attempts[proposal.birth_id] = {"proposal_revision": proposal.revision, "scope_sha256": claim.claim.scope_sha256, "operation_id": operation_id, "wire_sha256": proposal.wire_sha256, "native_membership": list(provenance.logical_identities)}
        yield


def _persisted_disjoint_hint(repository, pr_number, root_id, expected=None):
    """Cheap wake-up hint only; never permission or cached current authority."""
    from . import pr_processor as processor
    from .review_adjudication import AdjudicationStatus
    from .review_adjudication_github import AdjudicationContextStore

    path = processor._adjudication_context_store_path()
    if not path.exists():
        return False
    store = AdjudicationContextStore(path)
    for parent in store.ledgers_for_pr(repository, pr_number):
        if parent.context.root_comment_id != root_id or parent.context.retired_reason:
            continue
        ledger, _raw = store.load_pair(parent.context)
        result = ledger.current(None, None, "ordinary pair wake-up only")
        if result.status is AdjudicationStatus.APPLICABLE and result.decision_id:
            proof = ledger.context.decisions[result.decision_id].decision.repair_separation
            if proof is not None and proof.relation == "DISJOINT" and (expected is None or proof.scope_sha256 == expected):
                return True
    return False


def _has_comparable_native_verdict(proposal):
    from .review_repair_separation import pair_context
    from .strong_correction_scope import digest

    request = proposal.validate(recompose=False)
    root_id = request.members[0].root_id
    context = pair_context(proposal.repository, proposal.pr_number, root_id)
    return context is not None and _persisted_disjoint_hint(proposal.repository, proposal.pr_number, root_id, digest(context))


def deliver_prepared_ordinary(repository, metadata, github, origin, pending, state_path, delivered):
    """Only the existing ordinary controller/sender can consume an exact pair."""
    from . import pr_processor as processor
    from .codex_work_fence import CodexWorkAuthorityRefused
    from .pr_repair import ExistingPrRepairTarget
    from .review_repair_separation import require_ordinary_pair

    if origin.provider != "codex-cloud" or len(pending) != 1:
        return None
    pr_number = metadata["number"]
    try:
        root_id = pending[0][0].comments[0].database_id
        if not _persisted_disjoint_hint(repository, pr_number, root_id):
            return None  # No optional private-history or live polling on held polls.
        proposal = read_prepared(repository, pr_number, root_id)
        if proposal is None or not _has_comparable_native_verdict(proposal):
            return None
        request = proposal.validate()
        members = tuple(member.logical_identity for member in request.members)
        if members != (pending[0][2],) or origin.task_id != proposal.task_id:
            return None
        authority = require_ordinary_pair(proposal, github)
    except Exception:
        return None

    def report(accepted, reason):
        processor._record_pr_stage(
            pr_number,
            "pr.repair-delegation",
            f"pr#{pr_number} ordinary pair correction",
            processor.Outcome.ACCEPTED_HANDOFF if accepted else processor.Outcome.DEFERRED,
            {"effect": "ordinary-pair-correction", "examined_head": request.head_sha, "handoff": "DISPATCHED" if accepted else "PENDING", "wait_reason": "" if accepted else processor.WAIT_INDETERMINATE, "reason": reason},
        )
        return processor.CloudReviewRepairResult(
            [f"Ordinary pair correction for PR #{pr_number}: {reason}; older uncertain request remains held"], delivered=accepted, deferred=not accepted, wait_reason="" if accepted else processor.WAIT_INDETERMINATE, diagnostic_reason="" if accepted else "unconfirmed_delivery_receipt"
        )

    target = ExistingPrRepairTarget(**json.loads(proposal.target_json))
    claim = OrdinaryPreparedClaim(proposal.birth_id, proposal.revision, authority.scope_sha256)

    def current():
        if processor._revalidate_cloud_origin(repository, pr_number, origin, github_client=github) or not processor.new_work_allowed():
            return False
        if processor._get_adjudication_effect_store().force_revalidation_needed(repository, pr_number):
            return False
        exhaustion = processor.check_pr_repair_exhaustion(repository, pr_number)
        return not exhaustion or not exhaustion.is_exhausted

    with processor._cloud_review_delivery_lock:
        processor._record_review_feedback_state(state_path, delivered, set(members))
    try:
        with processor._pr_automation_client_scope(github):
            accepted = processor._send_followup_with_quota_admission(origin.client, repository, origin.task_id, proposal.message, members, repair_target=target, recovery_provider="codex-cloud", final_authority_check=current, ordinary_request=request, ordinary_prepared=claim)
    except CodexWorkAuthorityRefused:
        processor._record_review_feedback_state(state_path, delivered, set(), remove_pending=set(members))
        return report(False, "ordinary_pair_authority_refused_no_wire")
    except Exception:
        rejected = processor._consume_review_feedback_rejection(origin.client, "codex-cloud", origin.task_id, members)
        if rejected:
            processor._record_review_feedback_state(state_path, delivered, set(), remove_pending=set(members))
        return report(False, "ordinary_pair_native_rejected" if rejected else "ordinary_pair_native_unconfirmed")
    if not accepted:
        rejected = processor._consume_review_feedback_rejection(origin.client, "codex-cloud", origin.task_id, members)
        if rejected:
            processor._record_review_feedback_state(state_path, delivered, set(), remove_pending=set(members))
        return report(False, "ordinary_pair_native_rejected" if rejected else "ordinary_pair_native_unconfirmed")
    processor._record_review_feedback_state(state_path, delivered | set(members), set(), remove_pending=set(members))
    processor._record_pr_delivered_review_feedback(github, repository, pr_number, members, "Auto-Coder delivered the exact independently verified ordinary correction to its existing owner.")
    return report(True, "ordinary_pair_native_confirmed")
