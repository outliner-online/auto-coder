"""Render a verified contract for implementation and revalidate retained local handoffs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .prompt_loader import render_prompt

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobRecord
    from .managed_implementation_contract import ManagedImplementationContract
    from .workflow_pr_binding import WorkflowBindingResult


def implementation_prompt(contract: ManagedImplementationContract, *, publication_head: str = "", remote: bool = False) -> str:
    """Render the complete adopted requirements and the actual controller-owned publication scope."""
    return render_prompt(
        "issue.adopted_implementation",
        contract=contract.render(),
        navigation=contract.navigation(),
        repository=contract.adoption.pair.implementation.canonical_name,
        branch=contract.adoption.pair.implementation.target_branch,
        issue_number=contract.adoption.issue_number,
        publication_head=publication_head,
        local=not remote,
    )


def current_job_contract(github, job: LocalJobRecord) -> ManagedImplementationContract | None:
    """Refuse old or unqualified prompts once an Issue has entered the adopted-specification workflow."""
    from .managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts

    current = ManagedImplementationContracts(github).resolve_attempt(
        job.repository,
        job.target_number,
        job.upstream_attempt,
        incarnation=job.upstream_incarnation,
        expected_adoption_id=job.adopted_specification_id or None,
        require_managed=bool(job.adopted_specification_id),
    )
    if current is not None and current.adoption.adoption_id != job.adopted_specification_id:
        raise ManagedContractUnavailable("The retained local implementation job does not carry the current adopted specification")
    return current


def retain_product_role(confirmation: WorkflowBindingResult) -> None:
    """Keep the confirmed product PR's role independently discoverable after restart."""
    from .specification_work_state import WorkStateStore

    if confirmation.binding is None:
        raise ValueError("Missing confirmed product PR identity")
    WorkStateStore().retain_implementation_binding(confirmation.binding)
