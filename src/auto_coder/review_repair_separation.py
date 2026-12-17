"""Independent native pair adjudication for blocked ordinary corrections.

The proposer supplies no authority here. The existing native adjudication
reader accepts a different allowlisted principal's immutable v3 decision.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from .codex_work_accounting import CodexWorkAccounting, CodexWorkPhase
from .strong_correction_scope import _rows, current_source, digest, older_inventory, owner_binding


def pair_context(repository: str, pr_number: int, root_id: int) -> dict | None:
    """Construct complete comparable evidence, never infer separation.

    Only already accepted, canonically sealed, unattempted v2 proposals with
    complete prior native provenance can expose this optional assessment.
    """
    from .canonical_pr_blocker_ledger import BlockerLedgerUnavailableError, CanonicalPRBlockerLedger

    try:
        from .ordinary_pair_admission import ordinary_pair_context

        ordinary = ordinary_pair_context(repository, pr_number, root_id)
        if ordinary is not None:
            return ordinary
        slots, owner, incarnation, _run = owner_binding(repository, pr_number)
        with slots.serialize(owner), slots._state_lock():
            _records, _record, _accounting, sources = _rows(slots, owner, incarnation)
            candidates = [(key, row) for key, row in sources.items() if row["snapshot"]["pr_number"] == pr_number and row["snapshot"]["attestation"]["version"] == 2 and str(root_id) in row.get("root_bodies", {}) and row["attempt"] is None]
            if len(candidates) != 1:
                return None
            source, row = candidates[0]
            if not current_source(repository, source, row):
                return None
            older = older_inventory(slots, owner, incarnation, pr_number, sources, current_source_key=source)
            if not older:
                return None
            relevant = {item["operation_id"] for item in older}
            inventory = CodexWorkAccounting(slots).snapshot(owner, incarnation)
            in_doubt = sorted(op.logical_operation_id for op in inventory.operations if op.logical_operation_id in relevant and (op.send_provenance.outcome in {"reserved", "unknown"} if op.send_provenance else op.phase in {CodexWorkPhase.RESERVED, CodexWorkPhase.DELIVERY_UNKNOWN}))
            ledger = CanonicalPRBlockerLedger().get_snapshot("https://api.github.com", repository, pr_number, require_retained_state=True)
            # Freeze actual canonical ownership, not just a proposer-created
            # alias or a DISTINCT_DEFECT identity-matching result.
            blockers = []
            public_roots = dict(row.get("root_bodies", {}))
            for old in older:
                previous = next(item for item in sources.values() if item.get("sealed_revision") == old["scope"]["sealed_revision"])
                blocker = ledger.get_blocker(previous["canonical_blocker"])
                if blocker is None or blocker.reconciliation_needs:
                    return None
                blockers.append(asdict(blocker))
                public_roots.update(previous.get("root_bodies", {}))
            return {
                "version": 1,
                "source": source,
                "current": json.loads(json.dumps(row)),
                "older_operations": older,
                "older_canonical_scopes": blockers,
                "ledger_revision": ledger.ledger_revision,
                "in_doubt_operations": in_doubt,
                "public_root_hashes": public_roots,
            }
    except (BlockerLedgerUnavailableError, ValueError, TypeError, KeyError, OSError, StopIteration):
        return None


@dataclass(frozen=True)
class PublicPairReference:
    """The entire allowlist for a PR projection; never contains private scope."""

    scope_sha256: str
    comment_ids: tuple[int, ...]


def public_pair_reference(repository, pr_number, root_id, threads, reviewer_ids) -> PublicPairReference | None:
    private = pair_context(repository, pr_number, root_id)
    if private is None or not private["in_doubt_operations"]:
        return None
    observed = {str(thread.comments[0].database_id): thread.comments[0] for thread in threads if thread.comments and not thread.comments_truncated}
    roots = private["public_root_hashes"]
    if any(not key.isdigit() or int(key) <= 0 for key in roots):
        return None
    from .ordinary_repair_provenance import digest as ordinary_digest

    body_digest = ordinary_digest if private.get("kind") == "prepared-ordinary" else digest
    if not roots or any(key not in observed or observed[key].author_id not in reviewer_ids or observed[key].author_type != "Bot" or body_digest(observed[key].body) != body_hash for key, body_hash in roots.items()):
        return None
    return PublicPairReference(digest(private), tuple(sorted(int(key) for key in roots)))


def require_independent_pair(repository: str, source: str, row: dict, github) -> None:
    """Re-read the existing authenticated/native producer before admission.

    Called both at ordinary intake and under the native owner reservation lock.
    This performs no assessment, provider call, or GitHub mutation.
    """
    if github is None:
        raise ValueError("Independent native pair authority reader is unavailable")
    snapshot = row["snapshot"]
    roots = tuple(row.get("root_bodies", {}))
    if len(roots) != 1:
        raise ValueError("Complete pair authority requires one canonical native root")
    context = pair_context(repository, snapshot["pr_number"], int(roots[0]))
    if context is None or context.get("kind") == "prepared-ordinary" or context["source"] != source or context["current"] != row:
        raise ValueError("Comparable complete canonical repair scopes are unavailable")
    if not context["in_doubt_operations"]:
        return  # No uncertainty partition assessment for an ordinarily eligible send.
    finding = snapshot["finding"]
    required = dict(zip(finding["requirement_ids"], finding["requirement_texts"]))
    for _native, _ledger in _matching_native_pairs(repository, snapshot["pr_number"], int(roots[0]), digest(context), required, github):
        return
    raise ValueError("No current independently accepted exhaustive DISJOINT pair verdict")


def _matching_native_pairs(repository, pr_number, root_id, expected, required, github):
    """Shared native proof gate for the typed Strong and ordinary comparisons."""
    from . import pr_processor as processor
    from .review_adjudication import AdjudicationLedger, AdjudicationStatus

    for native in processor._current_adjudication_ledger_snapshots(repository, pr_number, github):
        accepted = native.proof_context
        if accepted is None or accepted.root_comment_id != root_id:
            continue
        ledger = AdjudicationLedger(accepted, proof_only=True)
        result = ledger.current(None, None, "independent proof admission")
        if result.status is not AdjudicationStatus.APPLICABLE or not result.decision_id:
            continue
        record = accepted.decisions[result.decision_id]
        proof = record.decision.repair_separation
        if proof is None or proof.relation != "DISJOINT" or proof.scope_sha256 != expected or record.source.author_id in (processor.get_pr_review_allowlist_from_config(repo_name=repository) or ()):
            continue
        requirements = {f"#{contract.issue_number}/{req.id}": req.text for contract in accepted.contracts for req in contract.requirements}
        if all(requirements.get(key) == text for key, text in required.items()):
            yield native, ledger


@dataclass(frozen=True)
class AcceptedOrdinaryPair:
    context_id: str
    parent_json: str
    proof_json: str
    scope_sha256: str


def require_ordinary_pair(proposal, github) -> AcceptedOrdinaryPair:
    """Use the same native parser, applicability and distinct-principal policy."""
    from . import pr_processor as processor
    from .review_adjudication import AdjudicationLedger
    from .review_adjudication_github import AdjudicationContextStore

    request = proposal.validate()
    root_id = request.members[0].root_id
    context = pair_context(proposal.repository, proposal.pr_number, root_id)
    if github is None or context is None or context.get("kind") != "prepared-ordinary" or context["proposal_revision"] != proposal.revision:
        raise ValueError("Complete ordinary comparison is unavailable")
    expected = digest(context)
    contracts = json.loads(proposal.adopted_contract_json)["requirements"]
    required = {f"#{proposal.owner_issue}/{item['requirement_id']}": item["text"] for item in contracts}
    for native, ledger in _matching_native_pairs(proposal.repository, proposal.pr_number, root_id, expected, required, github):
        accepted = ledger.context
        store = AdjudicationContextStore(processor._adjudication_context_store_path())
        persisted, raw = store.load_pair(accepted)
        if raw is None or persisted.dumps() != ledger.dumps():
            raise ValueError("Independent ordinary proof changed during observation")
        return AcceptedOrdinaryPair(accepted.context_id, AdjudicationLedger(native.context).dumps(), raw, expected)
    raise ValueError("No current independently accepted exhaustive ordinary DISJOINT verdict")
