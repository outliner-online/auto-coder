"""Coordinate one terminal work decision with its separate specification-repository cleanup."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .merge_operation_state import MergeOperationStore
from .planning_pr_observer import PlanningPrObservation, PlanningPrObservationStore, PlanningPrObserver
from .security_utils import redact_string
from .specification_cleanup_merge import CleanupMergeService
from .specification_cleanup_publication import CleanupPublicationConflict, CleanupPublicationPending, CleanupPublisher
from .specification_cleanup_state import CleanupConflict, CleanupOwnership, CleanupRecord, CleanupStatus, CleanupStore
from .specification_merge_runtime import _object_checkout
from .specification_repository import ResolvedRepositoryIdentity, workflow_repository_client
from .specification_work_state import WorkConflict, WorkStateStore
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrPurpose


@dataclass(frozen=True)
class CleanupResult:
    repository: str
    issue_number: int
    status: str
    reason: str
    record: CleanupRecord | None = None

    @property
    def settled(self) -> bool:
        return self.record is not None and self.record.settled and self.status not in {"pending", "unknown", "conflict", "rejected"}


class SpecificationCleanupService:
    def __init__(
        self,
        github: GitHubClient,
        *,
        store: CleanupStore | None = None,
        operations: MergeOperationStore | None = None,
        checkout_for: Callable[[ResolvedRepositoryIdentity], Path] = _object_checkout,
    ) -> None:
        self.github = github
        self.store = store or CleanupStore(WorkStateStore())
        self.operations = operations
        self.checkout_for = checkout_for

    @staticmethod
    def _result(record: CleanupRecord) -> CleanupResult:
        terminal = record.terminal
        return CleanupResult(terminal.repository, terminal.issue_number, "conflict" if record.discrepancy else record.status, record.discrepancy or record.reason, record)

    def _note(self, record: CleanupRecord, status: CleanupStatus, reason: str) -> CleanupResult:
        reason = redact_string(reason)
        fresh = self.store.get(record.cleanup_id)
        if fresh is not None and (fresh.version != record.version or fresh.settled):
            # A late read failure cannot overwrite a sibling worker's receipt.
            return self._result(fresh)
        return self._result(self.store.note(record, status, reason))

    @staticmethod
    def _retire(record: CleanupRecord, publisher: CleanupPublisher) -> None:
        """Release the exact completed role; replay also repairs a partial member-claim release."""
        if not record.binding_id or record.pr_number is None:
            return
        ledger = publisher.ledger_for(record.pair.specification.canonical_name)
        role = ledger.get_by_pr(record.pr_number).binding
        if not role:
            raise CleanupPublicationPending("The completed cleanup role is unavailable for retirement")
        if (role.binding_id, role.publication_attempt, role.members, role.purpose, role.implementation_repository, role.repository) != (
            record.binding_id,
            record.cleanup_id,
            (record.terminal.issue_number,),
            WorkflowPrPurpose.CANCELLATION_CLEANUP.value,
            record.pair.implementation.canonical_name,
            record.pair.specification.canonical_name,
        ):
            raise CleanupConflict("The completed cleanup role no longer identifies the terminal work")
        retired = ledger.retire(record.binding_id, superseded=True, prepared_binding=role)
        if retired.disposition is not WorkflowBindingDisposition.CONFIRMED:
            raise CleanupPublicationPending(retired.diagnostic or "The completed cleanup role awaits retirement")

    def advance(self, repository: str, issue_number: int, observation: PlanningPrObservation | None = None) -> CleanupResult:
        """Recover publication/merge before interpreting current absence, including after native Issue closure."""
        record: CleanupRecord | None = None
        status: CleanupStatus
        try:
            record = self.store.prepare(repository, issue_number)
            if observation is not None and (
                observation.role != WorkflowPrPurpose.CANCELLATION_CLEANUP.value
                or observation.implementation_repository != record.pair.implementation.canonical_name
                or observation.repository != record.pair.specification.canonical_name
                or (record.binding_id and (record.binding_id, record.pr_number) != (observation.binding_id, observation.pr_number))
            ):
                return CleanupResult(repository, issue_number, "conflict", "The cleanup observation does not identify this terminal work's registered planning PR", record)
            adoption = record.adoption
            if adoption is None:
                return self._result(record)
            planning = workflow_repository_client(self.github, record.pair.specification.canonical_name)
            checkout = self.checkout_for(record.pair.specification)
            publisher = CleanupPublisher(planning, checkout)
            ownership = CleanupOwnership(self.store, planning, checkout, publisher)
            if record.status in {"already_clean", "merged"}:
                try:
                    self._retire(record, publisher)
                    actual = ownership.inspect(record)
                    if actual.present:
                        record = self.store.discrepancy(record, "The terminal specification path is present again in the recorded branch")
                except CleanupConflict as exc:
                    record = self.store.discrepancy(record, redact_string(str(exc)))
                except Exception as exc:
                    return CleanupResult(repository, issue_number, "unknown", redact_string(f"Current specification evidence unavailable ({type(exc).__name__}): {exc}"), record)
                return self._result(record)

            binding: WorkflowPrBinding | None = None
            unresolved_publication = ""
            if record.parent_sha:
                try:
                    binding = publisher.publication_for(record.pair, record.terminal, adoption, cleanup_id=record.cleanup_id, parent_sha=record.parent_sha)
                except CleanupPublicationPending as exc:
                    unresolved_publication = str(exc)
            if binding is None:
                if observation is not None and record.pr_number is None:
                    return CleanupResult(repository, issue_number, "unknown", "The observed PR has no verified binding for this terminal work", record)
                if record.pr_number is not None:
                    return self._note(record, "unknown", unresolved_publication or "Awaiting readback of the registered cleanup PR")
                inspection = ownership.inspect(record)
                if not inspection.present:
                    if unresolved_publication:
                        return self._note(record, "unknown", unresolved_publication)
                    return self._result(self.store.already_clean(record, inspection.target_sha, publication_absent=bool(record.parent_sha and not unresolved_publication)))
                if not record.parent_sha:
                    record = self.store.pin_parent(record, inspection.target_sha)
                prepared = record

                def authorize() -> None:
                    self.store.authorize(prepared)
                    if not ownership.inspect(prepared).present:
                        raise CleanupPublicationPending("Current specification file is absent before cleanup publication")

                binding = publisher.publish(record.pair, record.terminal, adoption, cleanup_id=record.cleanup_id, parent_sha=record.parent_sha, authorize=authorize)

            if observation is not None and (binding.binding_id, binding.pr_number) != (observation.binding_id, observation.pr_number):
                return CleanupResult(repository, issue_number, "conflict", "The observed cleanup PR differs from the terminal work's registered PR", record)
            record = self.store.bind(record, binding)
            if observation is None:
                observer = PlanningPrObserver(planning, PlanningPrObservationStore(repository))
                observation = observer.observe(binding)
            outcome = CleanupMergeService(self.store, publisher, self.operations).advance(record.cleanup_id, observation)
            if outcome.status in {"already_clean", "merged"}:
                confirmed = self.store.get(record.cleanup_id)
                if confirmed is None or confirmed.status != outcome.status or confirmed.result_sha != outcome.result_sha:
                    return self._note(record, "unknown", "Awaiting the durable native cleanup result")
                try:
                    self._retire(confirmed, publisher)
                except Exception as exc:
                    return CleanupResult(repository, issue_number, "unknown", redact_string(f"Awaiting cleanup role retirement: {exc}"), confirmed)
                return self._result(confirmed)
            return self._note(outcome.record or record, outcome.status, outcome.reason)
        except (CleanupConflict, CleanupPublicationConflict) as exc:
            status, reason = "conflict", str(exc)
        except CleanupPublicationPending as exc:
            status, reason = "unknown", str(exc)
        except WorkConflict as exc:
            status, reason = "pending", str(exc)
        except Exception as exc:
            status, reason = "pending", f"Cleanup evidence unavailable ({type(exc).__name__}): {exc}"
        reason = redact_string(reason)
        if record is not None:
            try:
                return self._note(record, status, reason)
            except Exception:
                pass
        return CleanupResult(repository, issue_number, status, reason, record)
