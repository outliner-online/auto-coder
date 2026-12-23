"""Read-only attribution of a native product integration to one adopted work."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Mapping

from .merge_operation_state import EffectName, EffectState, MergeOperationIdentity, OperationStatus
from .specification_artifact import SpecificationArtifactReference, validate_artifact_reference
from .specification_product_evidence import ProductRevision, full_sha
from .specification_work_state import AdoptedRevision, FinalTarget, TerminalDecision, WorkConflict
from .workflow_pr_binding import WorkflowPrBinding, WorkflowPrPurpose

if TYPE_CHECKING:
    from .specification_product_merge import ProductMergePolicy


@dataclass(frozen=True)
class ExternalDelivery:
    repository: str
    issue: int
    pr: int
    head: str
    result: str
    branch: str
    generation: int
    specification: str

    def target(self, binding: WorkflowPrBinding) -> FinalTarget:
        reference = f"external-delivery:{binding.binding_id}:{self.generation}:{self.result}"
        return FinalTarget("pr", self.repository, self.branch, self.head, self.pr, binding.binding_id, reference)


def association(policy: ProductMergePolicy, binding: WorkflowPrBinding, adopted: AdoptedRevision) -> str | None:
    """Identify the adoption at publication, or from retained inputs for an older role."""
    repo, issue, pr = binding.repository, adopted.issue_number, binding.pr_number
    active = policy.contracts.ledger_for(repo).get_active(issue, WorkflowPrPurpose.IMPLEMENTATION, implementation_repository=repo)
    if active.binding != binding or not adopted.adoption_id:
        raise WorkConflict("Ambiguous implementation ownership")
    reference = SpecificationArtifactReference(repo, adopted.specification_repository, issue, adopted.commit, adopted.path)
    if validate_artifact_reference(adopted.pair.specification.canonical_name, reference):
        raise WorkConflict("Invalid adopted implementation artifact")
    if binding.implementation_adoption:
        if binding.implementation_adoption != adopted.adoption_id:
            raise WorkConflict("Implementation publication belongs to another adoption")
        return binding.implementation_adoption

    path = policy.verification.path
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT artifact,adoption,target FROM product_verifications WHERE repo=? AND issue=? AND subject=? ORDER BY seq DESC LIMIT 1", (repo, issue, f"pr:{pr}")).fetchone()
    if not row:
        return None
    target = ProductRevision(**json.loads(row[2]))
    if row[1] != adopted.adoption_id or json.loads(row[0]) != asdict(reference) or target != ProductRevision(repo, issue, binding.target_branch, full_sha(target.sha), full_sha(target.base_sha), pr, binding.binding_id):
        raise WorkConflict("Retained implementation inputs differ from the registered work")
    return adopted.adoption_id


def integration_identity(pr: Mapping) -> tuple:
    """Compare native merge facts across reads, excluding editable metadata."""
    head, base = pr["head"], pr["base"]
    source, destination = head["repo"], base["repo"]
    return (
        pr.get("id"),
        pr["number"],
        pr["state"],
        pr.get("merged") is True,
        pr.get("merged_at"),
        pr.get("merge_commit_sha"),
        source.get("id"),
        source["full_name"],
        head["ref"],
        head.get("sha"),
        destination.get("id"),
        destination["full_name"],
        base["ref"],
    )


def prove_integration(github, expected: ExternalDelivery, tip: str) -> None:
    """GitHub identifies the merged result. Verify that the target still contains it."""
    if tip == expected.result:
        return
    owner, name = expected.repository.split("/")
    api = github.api_for(expected.repository, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
    comparison = api.repos.compare_commits(owner, name, f"{expected.result}...{tip}")
    if comparison.get("status") != "ahead" or comparison["merge_base_commit"]["sha"] != expected.result:
        raise WorkConflict("External result is outside the target branch")


def settle_external(policy: ProductMergePolicy, expected: ExternalDelivery, *, apply: bool, observed: Mapping | None = None) -> TerminalDecision:
    repo, issue, pr = expected.repository, expected.issue, expected.pr
    state = policy.work.work(repo, issue)
    adopted = state.adopted
    binding = policy.contracts.ledger_for(repo).get_by_pr(pr).binding
    if not binding or not adopted or adopted.commit != full_sha(expected.specification) or adopted.pair.implementation.canonical_name != repo or state.hold or state.reservation:
        raise WorkConflict("No matching available adopted product work")
    target = expected.target(binding)
    service = policy._finalizer()
    service._product_binding(issue, target, adopted)
    if state.terminal:
        prior = state.terminal
        if state.generation == expected.generation + 1 and prior.kind == "delivered" and prior.target == target and prior.request_id == target.verification_id and prior.adoption_id == adopted.adoption_id and prior.result_sha == expected.result:
            return prior
        raise WorkConflict("Conflicting terminal work or stale generation")
    if state.generation != expected.generation or policy.work.retained_implementation_binding(repo, pr) != binding.binding_id:
        raise WorkConflict("Stale generation or missing implementation ownership")
    approval = policy.work.merge_approval(repo, pr)
    if approval:
        # Earlier review evidence may identify this work, never the verdict on a new head.
        prior_target = replace(target, sha=approval.target.sha, verification_id=approval.target.verification_id)
        if (approval.issue, approval.adoption, approval.target) != (issue, adopted.adoption_id, prior_target):
            raise WorkConflict("Retained approval belongs to different work")
    identity = MergeOperationIdentity("https://api.github.com", repo, pr)
    scope = f"implementation:{binding.binding_id}"
    with service.operations.inspect_external(identity, external_head=expected.head, attempt_scope=scope) as operation:
        if operation:
            full_sha(operation.expected_head_sha)
        if operation and (operation.status in {OperationStatus.RUNNING, OperationStatus.MERGE_CONFIRMED} or operation.effect(EffectName.MERGE).state == EffectState.CONFIRMED_COMPLETE or any(e.state in {EffectState.RUNNING, EffectState.DELIVERY_UNKNOWN} for e in operation.effects.values())):
            raise WorkConflict("Conflicting or unresolved native operation")
    full_sha(expected.head)
    evidence = association(policy, binding, adopted)
    if approval and approval.generation != state.generation:
        # Reserving and releasing a rejected send advances work without changing adoption.
        if not evidence or not operation or operation.expected_head_sha != approval.target.sha or expected.head == approval.target.sha or approval.generation >= state.generation:
            raise WorkConflict("Retained approval belongs to different work")
    if not evidence and not approval:
        raise WorkConflict("Missing adopted implementation evidence")
    initial = integration_identity(observed) if observed is not None else None
    native = service._product_pr(binding, target, adopted)
    integration = integration_identity(native)
    if initial is not None and integration != initial:
        raise WorkConflict("Native integration changed before external verification")
    if type(native["number"]) is not int or native.get("state") != "closed" or native.get("merged") is not True or native.get("merge_commit_sha") != full_sha(expected.result):
        raise WorkConflict("Native PR is not the expected completed merge")
    merged = datetime.fromisoformat(native["merged_at"].replace("Z", "+00:00"))
    if not merged.tzinfo:
        raise WorkConflict("Missing authoritative merge time")
    tip = service._target_commit(target, adopted)
    prove_integration(policy.github, expected, tip)
    latest_pr = service._product_pr(binding, target, adopted)
    if integration_identity(latest_pr) != integration:
        raise WorkConflict("Native integration changed during external verification")
    if service._target_commit(target, adopted) != tip:
        raise WorkConflict("Product destination changed during external verification")
    if service._product_binding(issue, target, adopted) != binding or association(policy, binding, adopted) != evidence:
        raise WorkConflict("Product evidence changed during external verification")
    with service.operations.inspect_external(identity, fence=apply, external_head=expected.head, attempt_scope=scope) as latest:
        if latest != operation:
            raise WorkConflict("Native operation changed during external verification")
        return policy.work.record_external_delivery(state, target, expected.result, apply=apply, approval=approval)
