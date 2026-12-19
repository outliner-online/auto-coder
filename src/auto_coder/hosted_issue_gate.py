"""Controller-only evidence for a hosted obligation on a published Issue job."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .ci_observation import CIConclusion, WorkflowObservation
from .reviewer_ci_profiles import scenario_profile

if TYPE_CHECKING:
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
    for name, expected in (("commit", target.sha), ("push", target.sha), ("association", str(target.pr_number))):
        row = store.get_effect_strict(job.job_id, job.execution_incarnation, name)
        if not row or row.state != "completed" or row.evidence != expected:
            raise ValueError("Hosted verification pending exact published candidate")
    path, _, name = job.cloud_hosted_check.partition("::")
    version = ("scenario-evidence-v1",) if scenario_profile(target.repository, path, name) else ()
    return (job.job_id, job.execution_incarnation, *version, job.cloud_hosted_check)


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
