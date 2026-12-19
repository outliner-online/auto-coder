"""Controller-only evidence for a hosted obligation on a published Issue job."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .ci_observation import CIConclusion, WorkflowObservation
from .reviewer_ci_profiles import scenario_profile

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobStore
    from .managed_implementation_contract import ManagedImplementationContract
    from .specification_product_evidence import ProductRevision


@dataclass(frozen=True)
class HostedJob:
    repository: str
    pr: int
    head: str
    workflow: str
    path: str
    run: str
    attempt: int
    job: int
    name: str
    checkout: str
    check_id: int


# Same outer bound as get_pr_commit_messages_strict. Operator grants can
# extend the ordinary stop budget, but cannot make larger histories enumerable.
_MAX_REPAIR_HISTORY = 250


def _repair_scope(store: LocalJobStore, contract: ManagedImplementationContract, target: ProductRevision, source: str) -> tuple[str, ...]:
    """Follow settled CI publications from the immutable Issue commit."""
    from .local_job_handoff import LocalJobKind
    from .local_job_workspace_cleanup import authenticated_successful_disposition

    binding = contract.binding
    pending = "Hosted verification pending exact controller repair"
    if (
        not binding
        or not target.pr_number
        or not re.fullmatch("[0-9a-f]{40}", target.sha)
        or (binding.state, binding.purpose, binding.members) != ("confirmed", "implementation", (target.issue_number,))
        or (binding.binding_id, binding.repository, binding.head_repository, binding.pr_number, binding.target_branch) != (target.binding_id, target.repository, target.repository, target.pr_number, target.branch)
    ):
        raise ValueError(pending)
    attempts = store.repair_push_attempts(target.repository, target.pr_number, _MAX_REPAIR_HISTORY)
    scope: list[str] = []
    visited = {source}
    while source != target.sha:
        # Consume each source once. Missing links never fall back to ancestry.
        repair = attempts.pop(source, None)
        if not repair or repair.kind != LocalJobKind.PR_CI_FAILURE or not repair.execution_incarnation or (repair.repository, repair.target_number, repair.adopted_specification_id) != (target.repository, target.pr_number, contract.adoption.adoption_id):
            raise ValueError(pending)
        claim = store.get_pr_repair_claim(repair.job_id)
        if (
            not claim
            or claim.repair_kind != "ci_failure"
            or not claim.failed_check_identities
            or not claim.source_evidence_identity
            or (claim.repository, claim.pr_number, claim.head_repository, claim.head_ref, claim.head_sha, claim.base_repository, claim.base_ref) != (target.repository, target.pr_number, target.repository, binding.head_ref, source, target.repository, target.branch)
            or (repair.source_commit, repair.source_ref, repair.upstream_incarnation, repair.owner_incarnation) != (source, claim.workspace_source_ref, claim.upstream_incarnation, claim.upstream_incarnation)
        ):
            raise ValueError(pending)
        receipt = authenticated_successful_disposition(store, repair)
        if not receipt or receipt[0] != repair.result_reference or not re.fullmatch("published:[0-9a-f]{40}", receipt[1]):
            raise ValueError(pending)
        source = receipt[1].removeprefix("published:")
        if source in visited:
            raise ValueError(pending)
        visited.add(source)
        scope.extend((repair.job_id, repair.execution_incarnation, repair.result_reference))
    # A remaining push would be a disconnected history or a superseded target.
    if attempts:
        raise ValueError(pending)
    return tuple(scope)


def obligation(contract: ManagedImplementationContract, target: ProductRevision) -> tuple[str, ...]:
    """Follow the controller's publication binding, never a PR body or title."""
    from .local_job_handoff import LocalJobKind, LocalJobState, LocalJobStore

    binding = contract.binding
    if not target.pr_number or not binding or not re.fullmatch("[0-9a-f]{64}", binding.publication_attempt):
        return ()
    store = LocalJobStore()
    job = store.get(binding.publication_attempt)
    if not job:
        raise ValueError("Missing managed Issue publication record")
    if not job.cloud_hosted_check:
        return ()
    if (
        not job.cloud_predecessor
        or not job.execution_incarnation
        or job.state != LocalJobState.SETTLED
        or job.kind != LocalJobKind.ISSUE_IMPLEMENTATION
        or (job.repository, job.target_number, job.adopted_specification_id, job.work_branch) != (target.repository, target.issue_number, contract.adoption.adoption_id, binding.head_ref)
    ):
        raise ValueError("Hosted verification pending publication identity")
    commit = store.get_effect_strict(job.job_id, job.execution_incarnation, "commit")
    if not commit or commit.state != "completed" or not re.fullmatch("[0-9a-f]{40}", commit.evidence):
        raise ValueError("Hosted verification pending exact published candidate")
    for name, expected in (("push", commit.evidence), ("association", str(target.pr_number))):
        row = store.get_effect_strict(job.job_id, job.execution_incarnation, name)
        if not row or row.state != "completed" or row.evidence != expected:
            raise ValueError("Hosted verification pending exact published candidate")
    # Even the original head must still be the tip of the publication history.
    repair = _repair_scope(store, contract, target, commit.evidence)
    path, _, name = job.cloud_hosted_check.partition("::")
    version = ("scenario-evidence-v1",) if scenario_profile(target.repository, path, name) else ()
    return (job.job_id, job.execution_incarnation, *repair, *version, job.cloud_hosted_check)


def select_job(jobs: tuple[HostedJob, ...], target: ProductRevision, selector: str) -> HostedJob:
    matches = [j for j in jobs if f"{j.path}::{j.name}" == selector]
    if len(matches) != 1 or (matches[0].repository, matches[0].pr, matches[0].head, matches[0].checkout) != (target.repository, target.pr_number, target.sha, target.sha):
        raise ValueError(f"Hosted verification pending for {selector} on {target.sha}")
    return matches[0]


def require_current(job: HostedJob, facts: list, runs: list) -> None:
    workflows = [f for f in facts if isinstance(f, WorkflowObservation) and (f.workflow_path == job.path or f.execution.workflow_id == job.workflow)]
    if len(workflows) != 1 or workflows[0].conclusion != CIConclusion.SUCCESS or (workflows[0].workflow_path, workflows[0].execution.workflow_id, workflows[0].execution.run_id, workflows[0].execution.attempt) != (job.path, job.workflow, job.run, job.attempt):
        raise ValueError("Hosted verification lacks one current successful workflow attempt")
    checks = [r for r in runs if r.get("name") == job.name]
    if len(checks) != 1:
        raise ValueError("Hosted verification lacks one current native check")
    check = checks[0]
    if (check.get("id"), check.get("head_sha"), check.get("status"), check.get("conclusion"), (check.get("app") or {}).get("id"), check.get("details_url")) != (job.check_id, job.head, "completed", "success", 15368, f"https://github.com/{job.repository}/actions/runs/{job.run}/job/{job.job}"):
        raise ValueError("Hosted job is missing, superseded or unsuccessful")


def review_selector(contract: ManagedImplementationContract | None, repository: str, pr: int, head: str) -> str:
    """Authorize local log processing only, from the existing publication ledger."""
    from .specification_product_evidence import ProductRevision

    if not contract or not contract.binding or not re.fullmatch("[0-9a-f]{40}", head):
        return ""
    binding = contract.binding
    if (binding.repository, binding.head_repository, binding.pr_number) != (repository, repository, pr):
        return ""
    target = ProductRevision(repository, contract.adoption.issue_number, binding.target_branch, head, "", pr, binding.binding_id)
    try:
        scope = obligation(contract, target)
    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        return ""
    return scope[-1] if scope else ""
