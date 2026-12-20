"""Read-only attribution of a native product integration to one adopted work."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from .managed_implementation_contract import ManagedContractUnavailable
from .merge_operation_state import EffectName, EffectState, MergeOperationIdentity, OperationStatus
from .specification_artifact import SpecificationArtifactReference
from .specification_product_evidence import ProductRevision, check_product_navigation, full_sha
from .specification_work_state import AdoptedRevision, FinalTarget, TerminalDecision, WorkConflict
from .workflow_pr_binding import WorkflowPrBinding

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


def association(policy: ProductMergePolicy, binding: WorkflowPrBinding, adopted: AdoptedRevision, head: str) -> ProductRevision | None:
    """Use retained inputs only. A review verdict is neither required nor inferred."""
    repo, issue, pr = binding.repository, adopted.issue_number, binding.pr_number
    path = policy.verification.path
    if path.exists():
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT artifact,adoption,target FROM product_verifications WHERE repo=? AND issue=? AND subject=? ORDER BY seq DESC LIMIT 1", (repo, issue, f"pr:{pr}")).fetchone()
        if row:
            target = ProductRevision(**json.loads(row[2]))
            if row[1] != adopted.adoption_id or target != ProductRevision(repo, issue, binding.target_branch, head, full_sha(target.base_sha), pr, binding.binding_id):
                raise WorkConflict("Retained product revision differs from the adopted implementation")
            reference = SpecificationArtifactReference(repo, adopted.specification_repository, issue, adopted.commit, adopted.path)
            if json.loads(row[0]) != asdict(reference):
                raise WorkConflict("Retained specification artifact differs from adoption")
            return target
    return None


def _changes(comparison, count):
    files = comparison["files"]
    if type(count) is not int or not 0 < count < 300 or len(files) != count:
        raise WorkConflict("Incomplete native integration comparison")
    changes = {(f["filename"], f["status"], f.get("previous_filename"), full_sha(f["sha"])) for f in files}
    if len(changes) != count:
        raise WorkConflict("Ambiguous native integration comparison")
    return changes


def prove_integration(github, expected: ExternalDelivery, tip: str, native, revision: ProductRevision) -> None:
    repo, head, result = expected.repository, expected.head, expected.result
    owner, name = repo.split("/")
    api = github.api_for(repo, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
    commit = api.git.get_commit(owner, name, result)
    parents = [full_sha(p["sha"]) for p in commit["parents"]]
    if commit["sha"] != result or len(parents) not in (1, 2) or head == parents[0] or result in parents:
        raise WorkConflict("Invalid external result or integration parents")
    base = parents[0]
    if revision.base_sha != base:
        prior = api.repos.compare_commits(owner, name, f"{revision.base_sha}...{base}")
        if prior["status"] != "ahead" or prior["merge_base_commit"]["sha"] != revision.base_sha:
            raise WorkConflict("Integration base does not descend from the retained product base")
    if len(parents) == 2:
        if parents[1] != head:
            raise WorkConflict("Merged second parent differs from the product head")
    else:
        source = api.repos.compare_commits(owner, name, f"{base}...{head}")
        ancestor = full_sha(source["merge_base_commit"]["sha"])
        if ancestor == base:
            product = api.git.get_commit(owner, name, head)
            if product["sha"] != head or full_sha(product["tree"]["sha"]) != full_sha(commit["tree"]["sha"]):
                raise WorkConflict("Squash tree differs from the product head")
        else:
            # A squash onto an advanced branch preserves unrelated base changes.
            integrated = api.repos.compare_commits(owner, name, f"{base}...{result}")
            count = native["changed_files"]
            if source["status"] != "diverged" or integrated["merge_base_commit"]["sha"] != base or _changes(source, count) != _changes(integrated, count):
                raise WorkConflict("Squash changes differ from the merged product")
    if tip != result:
        comparison = api.repos.compare_commits(owner, name, f"{result}...{tip}")
        if comparison.get("status") != "ahead" or comparison["merge_base_commit"]["sha"] != result:
            raise WorkConflict("External result is outside the target branch")


def settle_external(policy: ProductMergePolicy, expected: ExternalDelivery, *, apply: bool) -> TerminalDecision:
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
    if state.generation != expected.generation or policy.work.retained_implementation_binding(repo, pr) != binding.binding_id or policy.work.merge_approval(repo, pr):
        raise WorkConflict("Stale generation, missing ownership or retained approval")
    identity = MergeOperationIdentity("https://api.github.com", repo, pr)
    with service.operations.inspect_external(identity) as operation:
        if operation and (
            operation.expected_head_sha != expected.head
            or operation.status in {OperationStatus.RUNNING, OperationStatus.MERGE_CONFIRMED}
            or operation.effect(EffectName.MERGE).state == EffectState.CONFIRMED_COMPLETE
            or any(e.state in {EffectState.RUNNING, EffectState.DELIVERY_UNKNOWN} for e in operation.effects.values())
        ):
            raise WorkConflict("Conflicting or unresolved native operation")
    evidence = association(policy, binding, adopted, full_sha(expected.head))
    if not evidence:
        raise WorkConflict("Missing adopted implementation evidence")
    native = service._product_pr(binding, target, adopted)
    if type(native["number"]) is not int or native.get("state") != "closed" or native.get("merged") is not True or native.get("merge_commit_sha") != full_sha(expected.result):
        raise WorkConflict("Native PR is not the expected completed merge")
    merged = datetime.fromisoformat(native["merged_at"].replace("Z", "+00:00"))
    if not merged.tzinfo or datetime.fromisoformat(native["updated_at"].replace("Z", "+00:00")) > merged:
        raise WorkConflict("Cannot date product metadata to the merge")
    try:
        contract = policy.contracts.current(repo, issue, expected_adoption_id=adopted.adoption_id)
    except ManagedContractUnavailable:
        # The active-contract reader rejects even an identical concurrent winner.
        if policy.work.work(repo, issue).terminal:
            return policy.work.record_external_delivery(state, target, expected.result, apply=False)
        raise
    check_product_navigation(contract, native)
    prove_integration(policy.github, expected, service._target_commit(target, adopted), native, evidence)
    latest_pr = service._product_pr(binding, target, adopted)
    if any(latest_pr.get(k) != native.get(k) for k in ("id", "state", "merged", "merged_at", "updated_at", "merge_commit_sha", "body", "changed_files")) or service._product_binding(issue, target, adopted) != binding or association(policy, binding, adopted, expected.head) != evidence:
        raise WorkConflict("Product evidence changed during external verification")
    with service.operations.inspect_external(identity, fence=apply) as latest:
        if latest != operation:
            raise WorkConflict("Native operation changed during external verification")
        return policy.work.record_external_delivery(state, target, expected.result, apply=apply)
