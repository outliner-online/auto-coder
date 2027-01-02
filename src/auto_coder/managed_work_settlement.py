"""Project ordered work decisions and the independent planning cleanup to their original Issue."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .issue_destination import implementation_branch
from .managed_issue_projection import DesiredIssueProjection, IssueProjectionResult, ManagedIssueProjector
from .planning_pr_observer import PlanningPrObservation
from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .security_utils import redact_string
from .specification_cleanup import CleanupResult, SpecificationCleanupService
from .specification_cleanup_state import CleanupRecord, CleanupStore
from .specification_repository import workflow_repository_client
from .specification_work_state import TerminalDecision, WorkConflict
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowPrBindingRepository


@dataclass(frozen=True)
class WorkSettlement:
    repository: str
    issue_number: int
    managed: bool
    terminal: TerminalDecision | None = None
    cleanup: CleanupResult | None = None
    projection: IssueProjectionResult | None = None
    reason: str = ""

    @property
    def verified_product_delivery(self) -> bool:
        return self.terminal is not None and self.terminal.kind == "delivered"

    @property
    def cleanup_settled(self) -> bool:
        return self.cleanup is not None and self.cleanup.settled

    @property
    def workflow_settled(self) -> bool:
        return self.cleanup_settled and self.projection is not None and self.projection.settlement_confirmed and self.projection.closure_confirmed and self.projection.status in {"confirmed", "reopened"}


def _cleanup_snapshot(repository: str, issue: int, terminal: TerminalDecision, row: CleanupRecord | None) -> CleanupResult:
    if row is None:
        return CleanupResult(repository, issue, "pending", "Awaiting specification cleanup")
    if row.terminal != terminal:
        return CleanupResult(repository, issue, "conflict", "The retained cleanup belongs to a different work decision")
    return CleanupResult(repository, issue, "conflict" if row.discrepancy else row.status, row.discrepancy or row.reason, row)


class ManagedWorkSettlementService:
    def __init__(
        self,
        github: GitHubClient,
        *,
        cleanup: SpecificationCleanupService | None = None,
        ledger_for: Callable[[str], WorkflowPrBindingRepository] = WorkflowPrBindingRepository,
    ) -> None:
        self.github = github
        self.cleanup = cleanup or SpecificationCleanupService(github)
        self.store: CleanupStore = self.cleanup.store
        self.work = self.store.work
        self.ledger_for = ledger_for

    def _projector(self, repository: str) -> ManagedIssueProjector:
        return ManagedIssueProjector(workflow_repository_client(self.github, repository), state_path=self.work.path, observe_issue_id=self.work.observe_issue_id)

    def read(self, repository: str, issue: int) -> WorkSettlement:
        """Read family eligibility and public projection separately, without a remote mutation."""
        state = self.work.work(repository, issue)
        terminal = state.terminal
        if not terminal:
            managed = bool(state.generation or state.adopted or state.hold or state.reservation or self.store.pairs.read(repository, issue, "family-status"))
            return WorkSettlement(repository, issue, managed)
        cleanup = _cleanup_snapshot(repository, issue, terminal, self.store.by_work(repository, issue))
        try:
            projection = self._projector(repository).status(terminal)
        except Exception as exc:
            return WorkSettlement(repository, issue, True, terminal, cleanup, reason=redact_string(str(exc)))
        return WorkSettlement(repository, issue, True, terminal, cleanup, projection)

    def advance(self, repository: str, issue: int, observation: PlanningPrObservation | None = None) -> WorkSettlement:
        """Resume only this decision's remaining cleanup and Issue effects."""
        identity = repository.casefold()
        lock = lock_path(identity, self.work.path, "terminal-issue-settlement", str(issue))
        ensure_lock_directory(lock)
        with file_lock(lock):
            state = self.work.work(repository, issue)
            terminal = state.terminal
            if terminal is None:
                return self.read(repository, issue)
            try:
                _reconcile_retained_sandbox(self.github, terminal)
            except Exception as exc:
                from .logger_config import get_logger

                get_logger(__name__).warning("Retained OpenSandbox cleanup remains pending ({})", type(exc).__name__)
            target = terminal.target
            if target and target.pr_number is not None:
                from .opensandbox_ci_repair import reconcile_native_pr_cleanup

                try:
                    reconcile_native_pr_cleanup(None, self.github, repository, target.pr_number)
                except Exception as exc:
                    from .logger_config import get_logger

                    get_logger(__name__).warning("Native PR cleanup remains pending ({})", type(exc).__name__)
            try:
                cleanup = self.cleanup.advance(repository, issue, observation)
            except Exception as exc:
                row = self.store.by_work(repository, issue)
                cleanup = CleanupResult(repository, issue, "unknown", redact_string(f"Specification cleanup unavailable: {exc}"), row)

            def current() -> DesiredIssueProjection:
                fresh = self.work.work(repository, issue)
                if fresh.terminal != terminal:
                    raise WorkConflict("The ordered work decision changed while projecting the Issue")
                row = self.store.by_work(repository, issue)
                current_cleanup = cleanup if row == cleanup.record else _cleanup_snapshot(repository, issue, terminal, row)
                if (current_cleanup.repository.casefold(), current_cleanup.issue_number) != (identity, issue) or (row and row.terminal != terminal):
                    raise WorkConflict("The observed specification cleanup belongs to a different work")
                adopted = self.work.history(repository, issue)
                if (adopted[-1] if adopted else None) != fresh.adopted or (fresh.adopted.adoption_id if fresh.adopted else None) != terminal.adoption_id:
                    raise WorkConflict("The adopted history differs from the terminal work")
                pair = row.pair if row else fresh.adopted.pair if fresh.adopted else self.store.pairs.read(repository, issue, terminal.request_id)
                if not pair or pair.implementation.canonical_name.casefold() != identity or any(r.pair != pair or r.issue_number != issue for r in adopted):
                    raise WorkConflict("The terminal work has no consistent recorded repository pair")
                roles = self.ledger_for(pair.implementation.canonical_name).implementation_history(issue)
                branch = implementation_branch(pair.implementation, issue)
                if terminal.target and terminal.target.branch != branch:
                    raise WorkConflict("The terminal work differs from its bound Issue destination")
                if any(
                    (role.implementation_repository, role.repository, role.target_branch, role.specification_repository, role.specification_branch) != (pair.implementation.canonical_name, pair.implementation.canonical_name, branch, pair.specification.canonical_name, pair.specification.target_branch)
                    for role in roles
                ):
                    raise WorkConflict("The historical implementation PRs differ from the recorded repository pair")
                specs = self.work.specification_publications(repository, issue)
                if any((role.repository, role.target_branch, role.implementation_repository, role.specification_repository) != (pair.specification.canonical_name, pair.specification.target_branch, pair.implementation.canonical_name, pair.specification.canonical_name) for role in specs):
                    raise WorkConflict("The historical specification PRs differ from the fixed repository pair")
                return DesiredIssueProjection(pair.implementation.repository_id, terminal, adopted, current_cleanup, roles, self.work.predecessor_url(repository, issue), self.work.successor_urls(repository, issue), specifications=specs, issue_id=self.work.known_issue_id(repository, issue))

            try:
                projection = self._projector(repository).project(current(), refresh=current)
                return WorkSettlement(repository, issue, True, terminal, cleanup, projection, projection.reason)
            except Exception as exc:
                return WorkSettlement(repository, issue, True, terminal, cleanup, reason=redact_string(f"Managed Issue projection pending: {exc}"))


def _reconcile_retained_sandbox(github: GitHubClient, terminal: TerminalDecision) -> None:
    from .local_job_handoff import LocalJobStore, default_local_job_db_path
    from .opensandbox_ci_repair import issue_resubmission_cleanup_receipts
    from .opensandbox_issue import OpenSandboxIssueError, _Broker, opensandbox_issue_owner, require_job_route
    from .specification_product_merge import product_merge_policy

    target = terminal.target
    if target is None or target.pr_number is None or not default_local_job_db_path().is_file():
        return
    store = LocalJobStore()
    jobs = {job.job_id: job for job in store.issue_publications(terminal.repository, target.pr_number) if job.target_number == terminal.issue_number and opensandbox_issue_owner(job)}
    if not jobs:
        return
    policy = product_merge_policy(github)
    role = policy.contracts.product_role(terminal.repository, target.pr_number, require_managed=True)
    if role is None:
        return
    job = jobs.get(role.publication_attempt)
    if job is None:
        return
    session = store.get_effect_strict(job.job_id, job.execution_incarnation, "opensandbox_session")
    if session is None or session.state != "completed":
        return
    require_job_route(job)
    verified = policy.verified_retained_delivery(terminal.repository, target.pr_number, expected_head=target.sha, publication_attempt=job.job_id)
    if verified == terminal:
        client = _Broker.configured()
        proof = dict(repository=terminal.repository, pr=target.pr_number, publication_attempt=job.job_id, head=target.sha, merge=terminal.result_sha)
        try:
            client.authorize_merge_cleanup(proof)
        except OpenSandboxIssueError:
            receipts = issue_resubmission_cleanup_receipts(store, job, target.pr_number, role.target_branch, target.sha)
            if not receipts:
                raise
            client.authorize_merge_cleanup({**proof, "publication_lineage": receipts})


def reconcile_managed_delivery(github: GitHubClient, terminal: TerminalDecision) -> None:
    """The native delivery remains final even when its downstream projection is unavailable."""
    from .logger_config import get_logger

    try:
        result = ManagedWorkSettlementService(github).advance(terminal.repository, terminal.issue_number)
        if not result.workflow_settled:
            get_logger(__name__).info("Managed settlement for {}#{} remains pending: {}", terminal.repository, terminal.issue_number, result.reason or (result.cleanup.reason if result.cleanup else "awaiting cleanup"))
    except Exception as exc:
        get_logger(__name__).warning("Managed settlement for {}#{} awaits recovery: {}", terminal.repository, terminal.issue_number, redact_string(str(exc)))
