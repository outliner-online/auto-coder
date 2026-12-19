"""Immutable prospective ordinary requests. These records grant no send authority.

The renderer is shared with normal ordinary delivery. Staging reads producer
proofs under the owner/state locks but never claims feedback, registers work,
reconstructs old records in place, or calls a sender or adjudicator.
"""

import hashlib
import json
from dataclasses import asdict, dataclass, replace
from string import Template

from .bounded_repair_bundle import RepairHandoffBundle, build_repair_handoff_bundle, render_bounded_repair_payload, validate_repair_handoff_bundle
from .canonical_pr_blocker_ledger import BlockerDisposition, CanonicalPRBlockerLedger
from .cloud_provider_instructions import CloudTaskOperation, prepare_cloud_task
from .codex_work_accounting import CodexWorkAccounting, CodexWorkPhase, WorkAccountingStatus
from .codex_work_fence import CodexWorkFence, CodexWorkIdentity, stable_codex_operation_id
from .ordinary_correction_references import CanonicalCorrectionContext, correction_scope_fingerprint
from .ordinary_repair_provenance import OrdinaryRepairRequest, capture_ordinary_request
from .ordinary_source_birth import FIELD as BIRTHS_FIELD
from .ordinary_source_birth import _binding, _coverage, _cycle, _separate_native_owner, _validate_row
from .pr_repair import build_existing_pr_repair_prompt, resolve_existing_pr_repair_target
from .prompt_loader import get_prompt_template
from .strong_correction_scope import digest, owner_binding, strict_native_evidence

FIELD = "ordinary_prepared_proposals"
INDEX_FIELD = "ordinary_prepared_proposal_revisions"


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class OrdinaryRenderedRepair:
    rendered_scope: str = ""
    message: str = ""


def render_ordinary_repair(target, pending, bundle, github) -> OrdinaryRenderedRepair:
    """Build the existing ordinary instruction without persistence or transport."""
    if bundle is not None:
        scope = render_bounded_repair_payload(bundle)
        external = "\n\n".join(f"Thread `{thread.id}`:\n{comment.body}" for thread, comment, _identity in pending if not comment.body.startswith(("### Auto-Coder adversarial finding", "### Auto-Coder material test-oracle gap")))
        if external:
            scope += "\n\n" + external
    else:
        scope = "\n\n".join(f"Thread `{thread.id}`:\n{comment.body}" for thread, comment, _identity in pending)
    details = Template(get_prompt_template("codex_cloud.review_thread_repair_details")).safe_substitute(actionable_feedback=scope)
    message = build_existing_pr_repair_prompt(target, details, bundle=bundle, github_client=github, native_thread_feedback=True)
    return OrdinaryRenderedRepair(scope, message)


def ordinary_requirement_texts(repository, pr_number, github, target=None):
    """Read adopted text; the existing final renderer still refreshes the PR.

    No extra native metadata lookup is needed for incomplete/bare captures.
    Bind the local target to the exact adoption so the normal renderer's fresh
    resolve cannot silently combine old Requirement text with a new contract.
    """
    from .managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts

    contracts = ManagedImplementationContracts(github)
    role = contracts.product_role(repository, pr_number)
    if role is None:
        return {}  # Existing unadopted normal rendering remains unchanged.
    managed = contracts.current(repository, role.members[0])
    if target is not None:
        if target.adopted_specification_id and target.adopted_specification_id != managed.adoption.adoption_id:
            raise ManagedContractUnavailable("Ordinary Requirement text belongs to another adopted specification")
        target.adopted_specification_id = managed.adoption.adoption_id
    return {f"Issue #{managed.adoption.issue_number}: {item.requirement_id}": item.text for item in managed.artifact.manifest.requirements}


@dataclass(frozen=True)
class OlderOrdinaryScope:
    operation_id: str = ""
    operation_json: str = ""
    capture_json: str = ""
    authoritative_bundle_json: str = ""
    native_group_json: str = ""


@dataclass(frozen=True)
class PreparedOrdinaryProposal:
    version: int = 1
    lane: str = "ordinary-review-thread-repair"
    repository: str = ""
    pr_number: int = 0
    task_id: str = ""
    owner_issue: int = 0
    owner_incarnation: str = ""
    launch_identity: str = ""
    open_epoch: int = 0
    contract_identity: str = ""
    adopted_contract_json: str = ""
    birth_id: str = ""
    birth_revision: str = ""
    sealed_revision: str = ""
    birth_coverage_json: str = ""
    target_json: str = ""
    request_json: str = ""
    bundle_json: str = ""
    rendered_scope: str = ""
    message: str = ""
    message_sha256: str = ""
    prepared_task: str = ""
    wire_sha256: str = ""
    owner_operations_json: str = ""
    observed_inventory_json: str = ""
    older: tuple[OlderOrdinaryScope, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "older", tuple(OlderOrdinaryScope(**item) if isinstance(item, dict) else item for item in self.older))

    @property
    def revision(self) -> str:
        return digest(asdict(self))

    def validate(self, *, recompose=True):
        if type(self.version) is not int or self.version != 1 or self.lane != "ordinary-review-thread-repair" or len(self.older) != 1:
            raise ValueError("Unsupported ordinary prepared proposal")
        request = OrdinaryRepairRequest(**json.loads(self.request_json))
        if type(request.version) is not int or request.version != 1 or request.scope_disposition != "complete" or request.reasons or len(request.members) != 1 or request.request_sha256 != self.message_sha256 or _sha(self.message) != self.message_sha256:
            raise ValueError("Ordinary proposal does not bind its complete rendered request")
        if _sha(self.prepared_task) != self.wire_sha256:
            raise ValueError("Ordinary proposal wire payload changed")
        if recompose and prepare_cloud_task(self.message, recipient="codex-cloud", operation=CloudTaskOperation.CONTINUATION, no_edit=False).prepared_task != self.prepared_task:
            raise ValueError("Ordinary proposal wire payload changed")
        if (request.repository, request.pr_number, request.task_id, request.issue_number, request.owner_incarnation, request.launch_identity) != (self.repository, self.pr_number, self.task_id, self.owner_issue, self.owner_incarnation, self.launch_identity):
            raise ValueError("Ordinary proposal owner binding changed")
        if not self.birth_id or not self.birth_revision or not self.sealed_revision or not self.contract_identity:
            raise ValueError("Ordinary proposal has no positive birth/contract")
        return request


def _already_prepared(accounting, birth_id, birth, repository, pr_number, owner, incarnation, run, members):
    """Check historical integrity only. Never return cached current authority."""
    proposals, revisions = accounting.get(FIELD, {}), accounting.get(INDEX_FIELD, {})
    if not isinstance(proposals, dict) or not isinstance(revisions, dict):
        raise ValueError("Malformed ordinary proposal inventory")
    if birth_id not in proposals:
        if birth_id in revisions:
            raise ValueError("An immutable ordinary prepared proposal is missing")
        return False
    stored = proposals[birth_id]
    previous = PreparedOrdinaryProposal(**stored["proposal"])
    request = previous.validate(recompose=False)
    if previous.revision != stored["revision"] or birth_id in revisions and revisions[birth_id] != previous.revision:
        raise ValueError("Ordinary prepared proposal integrity changed")
    if (previous.repository, previous.pr_number, previous.owner_issue, previous.owner_incarnation, previous.task_id, previous.launch_identity, previous.birth_id, previous.birth_revision, previous.sealed_revision) != (
        repository,
        pr_number,
        owner.number,
        incarnation,
        run.task_id,
        run.launch_identity,
        birth_id,
        birth["revision"],
        birth["sealed_revision"],
    ) or tuple(member.logical_identity for member in request.members) != members:
        raise ValueError("Ordinary prepared proposal immutable birth binding changed")
    # Coverage, target and authorities may since have changed. That is a hold,
    # never a reason to poll, renew, return or upgrade this historical record.
    return True


def _relevant(operation):
    ambiguous = operation.send_provenance.outcome in {"reserved", "unknown"} if operation.send_provenance else operation.phase in {CodexWorkPhase.RESERVED, CodexWorkPhase.DELIVERY_UNKNOWN}
    return ambiguous or (operation.kind in {"follow-up", "repair", "publication"} and not operation.settled and not operation.definite_non_delivery)


def _older_scope(operation, native, proposal_request, ledger, github, identity, slots):
    """Validate captured ordinary scope; never reconstruct historical wording."""
    provenance = operation.send_provenance
    if operation.kind != "follow-up" or operation.phase not in {CodexWorkPhase.RESERVED, CodexWorkPhase.DELIVERY_UNKNOWN} or provenance is None or provenance.strong_source or provenance.outcome not in {"reserved", "unknown"} or not operation.causal_baseline:
        raise ValueError("Older operation lacks exact indeterminate ordinary provenance")
    if operation.logical_operation_id != stable_codex_operation_id(operation.kind, operation.source_request_id) or operation.source_request_id != ",".join(provenance.logical_identities):
        raise ValueError("Older operation/native identity disagrees")
    group = {key: row for key, row in native.items() if (row.task_id, row.message_fingerprint, row.pre_send_turn_id) == (operation.task_id, provenance.fingerprint, operation.causal_baseline)}
    if len(group) != 1 or tuple(sorted(row.logical_identity for row in group.values())) != provenance.logical_identities:
        raise ValueError("Older ordinary physical group is missing or unsupported")
    row = next(iter(group.values()))
    evidence = row.ordinary_provenance
    if evidence is None or row.status != "indeterminate":
        raise ValueError("Older ordinary capture or indeterminate native receipt is missing")
    request = evidence.request
    if type(request.version) is not int or request.version != 1 or request.reasons:
        raise ValueError("Unsupported or incomplete older ordinary capture")
    if (
        request.scope_disposition != "complete"
        or len(request.members) != 1
        or (evidence.wire_sha256, evidence.operation_id, evidence.source_request_id, evidence.causal_baseline, evidence.owner_incarnation) != (provenance.fingerprint, operation.logical_operation_id, operation.source_request_id, operation.causal_baseline, identity.incarnation)
    ):
        raise ValueError("Older captured scope is not bound to this physical operation")
    if tuple(member.logical_identity for member in request.members) != provenance.logical_identities or (request.repository, request.pr_number, request.task_id, request.issue_number, request.owner_incarnation, request.launch_identity, request.target_revision) != (
        proposal_request.repository,
        proposal_request.pr_number,
        proposal_request.task_id,
        proposal_request.issue_number,
        proposal_request.owner_incarnation,
        proposal_request.launch_identity,
        proposal_request.target_revision,
    ):
        raise ValueError("Older ordinary scope owner/target generation changed")
    if (row.repair_repository, row.repair_issue_number, row.repair_owner_incarnation, row.repair_pr_number, row.repair_head_sha, row.repair_head_branch, row.repair_base_branch) != (
        request.repository,
        request.issue_number,
        request.owner_incarnation,
        request.pr_number,
        request.head_sha,
        request.head_ref,
        request.base_ref,
    ):
        raise ValueError("Older native target binding is incomplete")
    if (provenance.pr_number, provenance.head_sha, provenance.head_branch, provenance.base_branch) != (request.pr_number, request.head_sha, request.head_ref, request.base_ref) or request.refresh_capture(github, identity) != request:
        raise ValueError("Older ordinary source is no longer authenticated and applicable")
    subject = CodexWorkFence(CodexWorkAccounting(slots))._subject(identity, provenance)
    head_repository = json.loads(request.target_revision)["head"]["repository"]
    if subject is None or (subject.pr_number, subject.head_repository, subject.head_ref) != (request.pr_number, head_repository, request.head_ref):
        raise ValueError("Older ordinary request lacks authenticated subject ownership")
    bundle = ledger.get_repair_bundle(request.bundle_id)
    if bundle is None or len(bundle.blockers) != 1 or _sha(json.dumps(asdict(bundle.blockers[0]), sort_keys=True)) != request.members[0].obligation_revision or bundle.blockers[0].blocker_id != request.members[0].blocker_id:
        raise ValueError("Older authoritative obligations are missing or changed")
    if (bundle.repo_name, bundle.pr_number, bundle.head_branch, bundle.base_branch, bundle.reviewed_head_sha, bundle.bundle_id) != (request.repository, request.pr_number, request.head_ref, request.base_ref, request.head_sha, request.bundle_id):
        raise ValueError("Older authoritative bundle target contradicts the capture")
    if request.members[0].blocker_id == proposal_request.members[0].blocker_id or set(provenance.logical_identities) & {member.logical_identity for member in proposal_request.members} or request.request_sha256 == proposal_request.request_sha256:
        raise ValueError("Candidate repeats an earlier ordinary obligation or physical payload")
    return OlderOrdinaryScope(operation.logical_operation_id, _json(asdict(operation)), _json(asdict(evidence)), _json(asdict(bundle)), _json({key: asdict(value) for key, value in group.items()}))


def stage_ordinary_proposal(repository, metadata, github, origin, pending, indeterminate):
    return _prepare_ordinary_proposal(repository, metadata, github, origin, pending, indeterminate)


@dataclass(frozen=True)
class OrdinaryPreparationCheck:
    proposal: PreparedOrdinaryProposal
    owner_json: str
    native_json: str
    source_tokens: tuple[tuple[str, str], ...]
    canonical_json: str
    cycle_json: str
    adoption_json: str
    bundle: RepairHandoffBundle


def _prepare_ordinary_proposal(repository, metadata, github, origin, pending, indeterminate, *, expected=None):
    """Freeze one complete prospective pair without granting admission.

    Caller owns authenticated controller intake. All old/native reads are strict
    and observational. A failed or changed stage cannot replace an earlier one.
    """
    from .adversarial_validator import _requirement_manifest_identity
    from .codex_work_reconstruction import production_codex_reconstructor
    from .issue_context import IssueOracleResolution
    from .managed_implementation_contract import ManagedImplementationContracts

    if origin.provider != "codex-cloud" or len(pending) != 1 or not indeterminate:
        return None
    pr_number = metadata["number"]
    slots, owner, incarnation, run = owner_binding(repository, pr_number)
    with slots.serialize(owner):
        with slots._state_lock():
            if origin.task_id != run.task_id:
                raise ValueError("Ordinary proposal owner task changed")
            records = slots._read()
            record = CodexWorkAccounting._active_record(records, owner, incarnation)
            manager = CodexWorkAccounting(slots)
            accounting = manager._complete_accounting(record)
            inventory = manager._snapshot_from_record(owner, incarnation, record)
            if inventory.accounting_status is not WorkAccountingStatus.COMPLETE:
                raise ValueError("Ordinary proposal accounting is incomplete")
            members = (pending[0][2],)
            births = accounting.get(BIRTHS_FIELD, {})
            selected = [(key, row) for key, row in births.items() if row.get("seal") and tuple(row["seal"]["native_membership"]) == members]
            if len(selected) != 1:
                raise ValueError("Ordinary proposal requires one sealed single-root birth")
            birth_id, birth = selected[0]
            _validate_row(birth, slots, owner, incarnation)
            snapshot = birth["snapshot"]
            existing = _already_prepared(accounting, birth_id, birth, repository, pr_number, owner, incarnation, run, members)
            if expected is None and existing:
                return None
            if expected is not None and (not existing or accounting[FIELD][birth_id]["revision"] != expected.revision or accounting.get("ordinary_prepared_attempts", {}).get(birth_id) is not None):
                raise ValueError("Ordinary prepared proposal is missing, changed or already attempted")
            pinned_owner = _json(record)
            native = strict_native_evidence(repository)
            pinned_native = {key: asdict(row) for key, row in native.items()}
        from .managed_implementation_contract import reuse_verified_implementation_artifacts

        with reuse_verified_implementation_artifacts():
            # Missing/legacy births do not trigger new native polling. A real
            # prospective source repeats the existing origin reader under its lock.
            from . import pr_processor

            if pr_processor._revalidate_cloud_origin(repository, pr_number, origin, github_client=github):
                raise ValueError("Ordinary proposal origin is no longer authorized")
            metadata = github.get_pull_request_metadata_strict(repository, pr_number)
            if _binding(repository, pr_number, metadata, CanonicalCorrectionContext(**snapshot["context"]))[1:] != (owner, incarnation, run):
                raise ValueError("Ordinary proposal has no active exact owner/target")
            managed = ManagedImplementationContracts(github).resolve_pr(repository, pr_number)
            if managed is None or managed.adoption.issue_number != owner.number:
                raise ValueError("Ordinary proposal has no exact adopted implementation contract")
            adopted_identity = IssueOracleResolution(managed_contract=managed).adopted_identity
            contract_identity = _requirement_manifest_identity(managed.artifact.manifest.requirements, adopted_identity)
            if snapshot["context"]["requirement_manifest_identity"] != contract_identity:
                raise ValueError("Ordinary birth and current adopted contract disagree")
            requirements = {f"#{owner.number}/{item.requirement_id}": item.text for item in managed.artifact.manifest.requirements}
            cycle = _cycle(repository, pr_number)
            if (snapshot["repository"], snapshot["pr_number"], snapshot["owner_issue"], snapshot["owner_incarnation"], snapshot["task_id"], snapshot["launch_identity"], snapshot["open_epoch"]) != (repository, pr_number, owner.number, incarnation, run.task_id, run.launch_identity, cycle.open_epoch):
                raise ValueError("Ordinary proposal birth generation changed")
            target = resolve_existing_pr_repair_target(repository, metadata)
            if target is None:
                raise ValueError("Ordinary proposal has no current target")
            ledger = CanonicalPRBlockerLedger()
            canonical = ledger.get_snapshot("https://api.github.com", repository, pr_number, require_retained_state=True)
            blocker = canonical.get_blocker(next(iter(snapshot["scope_revisions"]))) if len(snapshot["scope_revisions"]) == 1 else None
            if blocker is None or blocker.disposition not in {BlockerDisposition.OPEN, BlockerDisposition.RECURRENCE} or blocker.reconciliation_needs or snapshot["scope_revisions"][blocker.blocker_id] != correction_scope_fingerprint(blocker):
                raise ValueError("Ordinary proposal canonical obligation changed")
            bundle = build_repair_handoff_bundle(
                snapshot=canonical,
                repo_name=repository,
                pr_number=pr_number,
                head_branch=target.head_branch,
                base_branch=target.base_branch,
                reviewed_head_sha=target.head_sha,
                requirement_manifest_revision=metadata.get("requirement_manifest_revision", ""),
                target_blocker_ids=[blocker.blocker_id],
                requirement_texts=ordinary_requirement_texts(repository, pr_number, github, target),
            )
            bundle = replace(bundle, created_at="")  # Time is not part of the rendered instruction.
            if not validate_repair_handoff_bundle(bundle, target.head_sha, metadata.get("requirement_manifest_revision", ""), canonical).is_valid:
                raise ValueError("Ordinary proposal bundle is stale")
            rendered = render_ordinary_repair(target, pending, bundle, github)
            request = capture_ordinary_request(repository, target, pending, rendered.message, bundle, ledger, metadata, run.task_id, canonical)
            identity = CodexWorkIdentity(repository, owner.number, incarnation, "proposal-observation", "follow-up", "proposal-observation", run.task_id)
            if request.scope_disposition != "complete" or request.refresh_capture(github, identity) != request or request.target_revision != snapshot["target_revision"]:
                raise ValueError("Ordinary proposal source or target is not complete/current")
            # Reconcile by observation, never by rewriting old operation objects.
            receipt = production_codex_reconstructor(repository, owner.number).reconstruct()
            if not receipt.complete:
                raise ValueError("Ordinary proposal has no complete observed inventory")
            operations = [operation for operation in inventory.operations if _relevant(operation)]
            if len(operations) != 1:
                raise ValueError("Ordinary proposal requires exactly one relevant older operation")
            observed = [operation for operation in receipt.operations if _relevant(operation)]
            if len(observed) != 1 or (observed[0].logical_operation_id, observed[0].task_id, observed[0].causal_baseline, observed[0].request_fingerprint, observed[0].native_membership) != (
                operations[0].logical_operation_id,
                run.task_id,
                operations[0].causal_baseline,
                operations[0].send_provenance.fingerprint if operations[0].send_provenance else None,
                operations[0].send_provenance.logical_identities if operations[0].send_provenance else (),
            ):
                raise ValueError("Observed native inventory and complete owner accounting disagree")
            if observed[0].phase is not CodexWorkPhase.DELIVERY_UNKNOWN:
                raise ValueError("Observed native receipt is no longer indeterminate")
            older = _older_scope(operations[0], native, request, ledger, github, identity, slots)
            old_bundle = json.loads(older.authoritative_bundle_json)
            for blockers in (json.loads(_json(asdict(bundle)))["blockers"], old_bundle["blockers"]):
                for obligation in blockers:
                    qualified = obligation["qualified_requirements"]
                    texts = obligation["requirement_texts"]
                    if len(qualified) != len(texts) or any(requirements.get(f"#{key['issue_number']}/{key['requirement_id']}") != text for key, text in zip(qualified, texts)):
                        raise ValueError("Captured ordinary obligations do not match adopted Requirements")
            old_members = set(operations[0].send_provenance.logical_identities)
            if set(indeterminate) != old_members or set(birth["coverage"]) != {older.operation_id}:
                raise ValueError("Ordinary proposal lacks positive exhaustive prior coverage")
            coverage = birth["coverage"][older.operation_id]
            operation = operations[0]
            if type(coverage.get("prior")) is not bool or coverage != _coverage(coverage["prior"], operation.task_id, operation.kind, operation.source_request_id, operation.causal_baseline, operation.send_provenance):
                raise ValueError("Ordinary birth coverage and physical request disagree")
            for key, row in native.items():
                if key not in json.loads(older.native_group_json) and not _separate_native_owner(slots, records, owner, incarnation, run, pr_number, target.head_sha, row, native):
                    raise ValueError("Additional or incomplete native work prevents ordinary proposal")
            prepared = prepare_cloud_task(rendered.message, recipient="codex-cloud", operation=CloudTaskOperation.CONTINUATION, no_edit=False).prepared_task
            proposal = PreparedOrdinaryProposal(
                repository=repository,
                pr_number=pr_number,
                task_id=run.task_id,
                owner_issue=owner.number,
                owner_incarnation=incarnation,
                launch_identity=run.launch_identity,
                open_epoch=cycle.open_epoch,
                contract_identity=contract_identity,
                adopted_contract_json=_json({"identity": adopted_identity, "adoption_id": managed.adoption.adoption_id, "artifact_text": managed.artifact.text, "requirements": [asdict(item) for item in managed.artifact.manifest.requirements]}),
                birth_id=birth_id,
                birth_revision=birth["revision"],
                sealed_revision=birth["sealed_revision"],
                birth_coverage_json=_json(birth["coverage"]),
                target_json=_json(asdict(target)),
                request_json=_json(asdict(request)),
                bundle_json=_json(asdict(bundle)),
                rendered_scope=rendered.rendered_scope,
                message=rendered.message,
                message_sha256=_sha(rendered.message),
                prepared_task=prepared,
                wire_sha256=_sha(prepared),
                owner_operations_json=_json([asdict(operation) for operation in inventory.operations]),
                observed_inventory_json=_json({"sources": receipt.source_consistency_ids, "operations": [asdict(operation) for operation in receipt.operations]}),
                older=(older,),
            )
            proposal.validate()
            if expected is not None and proposal != expected:
                raise ValueError("Fresh ordinary proposal differs from immutable prepared scope")
        # No live GitHub or contract reads below this point. The shared lock
        # protects a compare-and-set against the exact owner/native pin.
        with slots._state_lock():
            current = slots._read()
            record = CodexWorkAccounting._active_record(current, owner, incarnation)
            if _json(record) != pinned_owner or owner_binding(repository, pr_number)[1:] != (owner, incarnation, run):
                raise ValueError("Owner state changed during ordinary proposal preparation")
            if {key: asdict(row) for key, row in strict_native_evidence(repository).items()} != pinned_native:
                raise ValueError("Native inventory changed during ordinary proposal preparation")
            if dict(production_codex_reconstructor(repository, owner.number).consistency_ids(tuple(name for name, _token in receipt.source_consistency_ids))) != dict(receipt.source_consistency_ids):
                raise ValueError("Observed source inventory changed during ordinary preparation")
            if _json(asdict(_cycle(repository, pr_number))) != _json(asdict(cycle)) or _json(asdict(ledger.get_snapshot("https://api.github.com", repository, pr_number, require_retained_state=True))) != _json(asdict(canonical)):
                raise ValueError("Canonical source or review generation changed during preparation")
            work = ManagedImplementationContracts(github).work.work(repository, owner.number)
            if work.terminal or work.adopted != managed.adoption:
                raise ValueError("Adopted contract changed during ordinary preparation")
            for key, row in native.items():
                if key not in json.loads(older.native_group_json) and not _separate_native_owner(slots, current, owner, incarnation, run, pr_number, target.head_sha, row, native):
                    raise ValueError("Foreign subject ownership changed during preparation")
            accounting = manager._complete_accounting(record)
            if expected is not None:
                return OrdinaryPreparationCheck(proposal, pinned_owner, _json(pinned_native), receipt.source_consistency_ids, _json(asdict(canonical)), _json(asdict(cycle)), _json(asdict(managed.adoption)), bundle)
            proposals = accounting.setdefault(FIELD, {})
            revisions = accounting.setdefault(INDEX_FIELD, {})
            if birth_id in proposals or birth_id in revisions:
                raise ValueError("Ordinary prepared proposal was concurrently registered")
            proposals[birth_id] = {"proposal": asdict(proposal), "revision": proposal.revision}
            revisions[birth_id] = proposal.revision
            CodexWorkAccounting._advance_revision(record)
            slots._write(current)
            return proposal
