"""Render a verified contract for implementation and revalidate retained local handoffs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .issue_destination import implementation_branch
from .prompt_loader import render_prompt

if TYPE_CHECKING:
    from .issue_destination import IssueDestination
    from .local_job_handoff import LocalJobRecord
    from .managed_implementation_contract import ManagedImplementationContract
    from .workflow_pr_binding import WorkflowBindingResult


def implementation_prompt(contract: ManagedImplementationContract, *, publication_head: str = "", remote: bool = False, destination: IssueDestination | None = None) -> str:
    """Render the complete adopted requirements and the actual controller-owned publication scope."""
    return render_prompt(
        "issue.adopted_implementation",
        contract=contract.render(),
        navigation=contract.navigation(),
        repository=contract.adoption.pair.implementation.canonical_name,
        branch=destination.branch if destination else contract.adoption.pair.implementation.target_branch,
        issue_number=contract.adoption.issue_number,
        publication_head=publication_head,
        local=not remote,
    )


def current_job_contract(github, job: LocalJobRecord, *, recovery: bool = False) -> ManagedImplementationContract:
    """Refuse old or unqualified prompts once an Issue has entered the adopted-specification workflow."""
    from .managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts

    if not job.adopted_specification_id or not job.specification_pair_identity:
        raise ManagedContractUnavailable("Retained Issue job lacks its admitted specification and repository pair")
    current = ManagedImplementationContracts(github).resolve_attempt(
        job.repository,
        job.target_number,
        job.upstream_attempt,
        incarnation=job.upstream_incarnation,
        expected_adoption_id=job.adopted_specification_id or None,
        recovery=recovery,
        for_start=False,
    )
    from .specification_repository import specification_pair_identity

    if current.adoption.adoption_id != job.adopted_specification_id or specification_pair_identity(current.adoption.pair) != job.specification_pair_identity:
        raise ManagedContractUnavailable("The retained local implementation job does not carry the current adopted specification")
    return current


def retain_product_role(confirmation: WorkflowBindingResult) -> None:
    """Keep the confirmed product PR's role independently discoverable after restart."""
    from .specification_work_state import WorkStateStore

    if confirmation.binding is None:
        raise ValueError("Missing confirmed product PR identity")
    WorkStateStore().retain_implementation_binding(confirmation.binding)


def revalidate_issue_provider(github, repository: str, issue: int, contract: ManagedImplementationContract | None, attempt: str | None, incarnation: str, *, slots=None, publication: bool = False) -> ManagedImplementationContract:
    """Check the exact previously issued oracle before a provider or publication effect."""
    from .managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts

    if contract is None or not attempt or not incarnation:
        raise ManagedContractUnavailable("An adopted specification and its admitted implementation attempt and incarnation are required")
    resolver = ManagedImplementationContracts(github)
    resolver.work.pin_implementation_attempt(contract.adoption, attempt, incarnation, require_existing=True)
    resolved = resolver.resolve_attempt(repository, issue, attempt, incarnation=incarnation, expected_adoption_id=contract.adoption.adoption_id, expected_pair=contract.adoption.pair, slots=slots, for_start=not publication)
    if resolved != contract:
        raise ManagedContractUnavailable("The supplied implementation contract differs from the complete adopted specification")
    return resolved


def require_cloud_issue_receipt(run, github=None) -> None:
    """Allow mutations on a cloud Issue task only with its original active work receipt."""
    from .managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts

    if not run.adoption_id or not run.implementation_attempt or not run.implementation_incarnation:
        raise ManagedContractUnavailable("The historical cloud task has no adopted specification and admitted execution")
    resolver = ManagedImplementationContracts(github)
    baseline = resolver.admitted_baseline(run.repo_name, run.issue_number, cloud_owner=True)
    if (baseline.adoption_id, implementation_branch(baseline.pair.implementation, run.issue_number, guard=resolver.dispatch_guard), baseline.pair.specification.canonical_name, baseline.pair.specification.target_branch) != (
        run.adoption_id,
        run.base_branch,
        run.specification_repository,
        run.specification_branch,
    ):
        raise ManagedContractUnavailable("The cloud task no longer owns its adopted specification and product target")
    resolver.work.pin_implementation_attempt(baseline, run.implementation_attempt, run.implementation_incarnation, require_existing=True)
    from .issue_dispatch import IssueAttemptIdentity

    owner, name = run.repo_name.split("/", 1)
    identity = IssueAttemptIdentity(owner, name, run.issue_number, run.implementation_attempt)
    if resolver.dispatch_guard.contract_admission(identity, run.implementation_incarnation) is None:
        raise ManagedContractUnavailable("The accepted cloud execution incarnation is no longer owned")
    from .workflow_pr_binding import WorkflowPrPurpose

    result = resolver.ledger_for(run.repo_name).get_active(run.issue_number, WorkflowPrPurpose.IMPLEMENTATION, implementation_repository=run.repo_name)
    role = result.binding
    if role is None or (role.members, role.target_branch, role.publication_attempt, role.head_repository, role.head_ref, role.specification_repository, role.specification_branch) != (
        (run.issue_number,),
        run.base_branch,
        run.product_publication_attempt,
        run.publication_head_repository,
        run.publication_head_ref,
        run.specification_repository,
        run.specification_branch,
    ):
        raise ManagedContractUnavailable("The cloud task has no matching retained product publication role")
    if role.explicit_destination:
        from .issue_destination import retained_destination

        retained_destination(run.repo_name, run.issue_number, guard=resolver.dispatch_guard, role=role)
