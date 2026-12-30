"""Run one ordinary specification progression decision from the management CLI."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace

from .llm_backend_config import active_repo_context
from .specification_merge_runtime import claim_specification_progression
from .specification_repository import SpecificationPairStore, reuse_workflow_read_auth
from .specification_work_state import WorkStateStore
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrBindingRepository, WorkflowPrPurpose


@dataclass(frozen=True)
class SpecificationSelection:
    binding: WorkflowPrBinding
    head: str
    generations: tuple[tuple[int, int], ...]

    def require_current(self) -> None:
        binding = self.binding
        assert binding.pr_number is not None
        ledger = WorkflowPrBindingRepository(binding.repository)
        current = ledger.get_by_pr(binding.pr_number)
        if current.disposition is not WorkflowBindingDisposition.CONFIRMED or current.binding != binding:
            raise ValueError("The selected specification role is no longer current")
        work = WorkStateStore(existing=True)
        for issue, generation in self.generations:
            state = work.work(binding.implementation_repository, issue)
            if state.generation != generation or state.hold != binding.binding_id or state.reservation or state.terminal:
                raise ValueError(f"Issue #{issue} no longer has the expected generation and specification hold")


@dataclass(frozen=True)
class SpecificationProgressReport:
    repository: str
    specification_repository: str
    pr: int
    head: str
    members: tuple[int, ...]
    status: str
    reason: str
    adopted_commit: str = ""


def advance_registered_specification(repo: str, spec_repo: str, pr: int, head: str, generations: tuple[tuple[int, int], ...]) -> SpecificationProgressReport:
    from .automation_config import AutomationConfig
    from .automation_engine import AutomationEngine
    from .specification_adoption import AdoptionOutcome
    from .specification_candidates import CandidateResult
    from .util.gh_cache import create_controller_client

    work = WorkStateStore(existing=True)
    ledger = WorkflowPrBindingRepository(spec_repo)
    role = ledger.get_by_pr(pr)
    binding = role.binding
    if binding is None or (binding.repository, binding.implementation_repository, binding.pr_number, binding.purpose) != (spec_repo, repo, pr, WorkflowPrPurpose.SPECIFICATION.value):
        raise ValueError("No matching registered specification PR for the selected repositories")

    def report(status: str, reason: str, commit: str = "") -> SpecificationProgressReport:
        return SpecificationProgressReport(repo, spec_repo, pr, head, binding.members, status, reason, commit)

    with claim_specification_progression(binding) as claimed:
        if not claimed:
            return report("pending", "Another progression is active for the selected specification PR")
        operation = work.specification(binding.binding_id)
        if operation is None or (operation.pair.implementation.canonical_name, operation.pair.specification.canonical_name) != (repo, spec_repo) or replace(binding, state=operation.binding.state, revision=operation.binding.revision) != operation.binding:
            raise ValueError("No matching ordered specification operation for the selected PR")
        if tuple(issue for issue, _ in generations) != binding.members:
            raise ValueError("Expected generations must name every registered specification member exactly once")
        pairs = SpecificationPairStore()
        if not pairs.path.is_file() or any(pairs.read(repo, issue, binding.publication_attempt, operation.pair.implementation.repository_id) != operation.pair for issue in binding.members):
            raise ValueError("Recorded repository pair is unavailable or conflicting")
        if operation.state == "adopted" and binding.state in {"confirmed", "superseded"}:
            for issue, generation in generations:
                state = work.work(repo, issue)
                adoption = state.adopted
                if state.generation != generation + 1 or adoption is None or (adoption.adoption_id, adoption.head_sha, adoption.commit) != (binding.binding_id, head, operation.result_sha):
                    raise ValueError("The request does not identify the adopted head and its original work generations")
            return report("already-adopted", operation.reason, operation.result_sha)
        if operation.state not in {"registered", "authorized"} or operation.binding != binding:
            raise ValueError("The selected specification PR has no active matching operation")

        selection = SpecificationSelection(binding, head, generations)
        selection.require_current()

        async def run() -> AdoptionOutcome | CandidateResult:
            with active_repo_context(repo), reuse_workflow_read_auth():
                engine = AutomationEngine(create_controller_client(repo), AutomationConfig(repo_name=repo), specification_selection=selection)
                try:
                    observation = await engine._reconcile_registered_planning_prs(repo, binding_id=binding.binding_id)
                    if observation is None:
                        return AdoptionOutcome("pending", binding.binding_id, "Current registered specification PR observation is unavailable")
                    return await engine._advance_registered_specification_occurrence(repo, observation)
                except asyncio.CancelledError:
                    engine.request_graceful_shutdown("operator interruption")
                    raise

        result = asyncio.run(run())
        if isinstance(result, AdoptionOutcome):
            return report(result.status, result.reason, result.revisions[0].commit if result.revisions else "")
        return report(result.status, result.detail)
