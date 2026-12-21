"""Submit an identified product Issue family and resume its specification publications."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .automation_config import AutomationConfig
from .managed_family import FamilyBlocked, FamilyDeferred, FamilyPlan, ManagedFamilyAuthority, ManagedFamilyStore, OperatorAmendment, family_inspection_allowed
from .managed_family_admission import FamilyAdmission, FamilyRoutingPass
from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .security_utils import redact_string
from .specification_candidate_family import remote_publication_pending
from .specification_candidate_publication import SpecificationCandidatePublisher
from .specification_candidate_state import CandidateStore
from .specification_merge_runtime import specification_candidates_for_pair
from .specification_repository import ResolvedSpecificationPair, resolve_configuration_ownership_conflict, resolve_specification_pair, specification_pair_identity, workflow_repository_client
from .specification_work_state import SpecOperation, WorkStateStore
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose

if TYPE_CHECKING:
    from .automation_engine import AutomationEngine


@dataclass(frozen=True)
class GroupPublication:
    members: tuple[int, ...]
    status: str
    detail: str = ""
    specification_pr: int | None = None
    decision_request: str = ""
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class FamilySubmission:
    plan_id: str
    root: int
    groups: tuple[GroupPublication, ...]


@dataclass(frozen=True)
class AmendmentReceipt:
    repository: str
    issue: int
    adopted_commit: str
    specification_repository: str
    specification_pr: int
    binding_id: str
    status: str


class ManagedSpecificationWorkflow:
    def __init__(self, github: GitHubClient, config: AutomationConfig, work: WorkStateStore | None = None) -> None:
        self.github = github
        self.config = config
        self.work = work or WorkStateStore()
        self.plans = ManagedFamilyStore(self.work)
        self.authority = ManagedFamilyAuthority(github, store=self.plans)

    def _pair(self, repository: str, root: int) -> ResolvedSpecificationPair:
        previous = self.plans.by_root(repository, root)
        if previous:
            return previous.pair
        return self._configured_pair(repository)

    def _configured_pair(self, repository: str) -> ResolvedSpecificationPair:
        conflict = self.config.SPECIFICATION_REPOSITORY_CONFLICT or resolve_configuration_ownership_conflict(self.github, self.config.SPECIFICATION_REPOSITORY_ASSIGNMENTS)
        if conflict:
            raise FamilyDeferred(conflict)
        resolution = resolve_specification_pair(self.github, repository, self.config.MAIN_BRANCH, self.config.SPECIFICATION_REPOSITORY, self.config.SPECIFICATION_TARGET_BRANCH)
        if resolution.pair is None:
            raise FamilyDeferred(resolution.diagnostic)
        return resolution.pair

    def submit(
        self,
        repository: str,
        root: int,
        request_id: str,
        *,
        groups: tuple[tuple[int, ...], ...] | None = None,
        expected_plan_id: str | None = None,
        capture_submission: bool = False,
        recover_tracking_parent: bool = False,
    ) -> FamilySubmission:
        if recover_tracking_parent:
            from .tracking_recovery import authorize_recovery

            if not capture_submission or not expected_plan_id:
                raise FamilyBlocked("Tracking recovery requires management submission and --expected-plan")
            authorize_recovery(self.github, repository)
        if capture_submission:
            self.plans.begin_management_request(repository, root, request_id, groups, expected_plan_id, recover_tracking_parent=recover_tracking_parent)
        plan = self.authority.submit(
            repository, root, request_id, pair=self._configured_pair(repository) if recover_tracking_parent else self._pair(repository, root), groups=groups, expected_plan_id=expected_plan_id, capture_submission=capture_submission, recover_tracking_parent=recover_tracking_parent
        )
        return self.advance(plan)

    def _closed_group(self, plan: FamilyPlan, group: tuple[int, ...], op: SpecOperation | None) -> GroupPublication:
        reason = "Root closed before specification publication"
        if op is None:
            return GroupPublication(group, "closed", reason)
        binding = op.binding
        ledger = WorkflowPrBindingRepository(binding.repository)
        repository = plan.pair.implementation.canonical_name
        key = binding.binding_id
        lock = lock_path(binding.repository, ledger.path, "specification-publication", key)
        ensure_lock_directory(lock)
        # Never initialize an absent evidence database to infer an empty history.
        with file_lock(lock), closing(sqlite3.connect(CandidateStore.default_path().as_uri() + "?mode=rw", uri=True)) as evidence, evidence:
            if not evidence.execute("SELECT 1 FROM source_pins WHERE attempt=?", (binding.publication_attempt,)).fetchone():
                publisher = SpecificationCandidatePublisher(workflow_repository_client(self.github, binding.repository))
                if remote_publication_pending(publisher, binding.repository, binding.head_ref):
                    raise FamilyDeferred("A native publication exists without a matching source pin")
            # Order the negative observation against any concurrent first source pin.
            evidence.execute("BEGIN IMMEDIATE")
            pins = evidence.execute("SELECT pair FROM source_pins WHERE attempt=?", (binding.publication_attempt,)).fetchall()
            active = ledger.get_active(group[0], WorkflowPrPurpose.SPECIFICATION, implementation_repository=repository)
            if not pins:
                # A crash may leave a withdrawn role before the work transaction commits.
                # Only an existing, matching tombstone may complete that transition.
                resume = active.disposition == WorkflowBindingDisposition.NOT_FOUND
                reserved = active.binding == binding and active.disposition == WorkflowBindingDisposition.RESERVED
                if not (reserved or resume) or op.state != "registered" or evidence.execute("SELECT 1 FROM occurrences WHERE binding=?", (key,)).fetchone():
                    raise FamilyDeferred("Unresolved specification publication evidence")
                with self.work._transaction(write=True) as db:
                    if self.work._get_spec(db, key) != op or self.work._spec_merge(db, key) or any(self.work._work(db, repository, n).adopted for n in group):
                        raise FamilyDeferred("Specification ownership changed")
                    self.work._owned(db, op)
                    retired = ledger.retire(key, prepared_binding=binding, require_unpublished=True, resume_withdrawal=resume)
                    if retired.disposition != WorkflowBindingDisposition.CONFIRMED:
                        raise FamilyDeferred("Specification role could not be released")
                    self.work._release_specification(db, key, "withdrawn", reason)
                return GroupPublication(group, "withdrawn", reason)
        if pins != [(specification_pair_identity(plan.pair),)]:
            raise FamilyDeferred("Conflicting candidate source identity")
        candidates = specification_candidates_for_pair(self.github, plan.pair)
        source = candidates.state.source(pins[0][0], binding.publication_attempt)
        if source and source[0] == group:
            generations = {n: self.work.work(repository, n).generation for n in group}
            recovered = candidates.publisher.reconcile(binding, plan.pair, source[1], candidates.specification_checkout, allow_create=False)
            if recovered:
                self.work.register(recovered, plan.pair, generations)
                return GroupPublication(group, "submitted", specification_pr=recovered.pr_number)
        return GroupPublication(group, "deferred", "Closed root with possible specification publication")

    def amend(self, repository: str, issue: int, request_id: str, commit: str, generation: int, evidence: str, document: str) -> AmendmentReceipt:
        """Serialize identical requests through native publication and local attachment."""
        from .specification_candidates import _digest

        if not request_id.strip() or not evidence.strip() or not document.strip():
            raise FamilyBlocked("Request ID, owner evidence and amended document are required")
        key = _digest(request_id)
        lock = lock_path(repository, self.work.path, "specification-amendment", key)
        ensure_lock_directory(lock)
        with file_lock(lock):
            member = self.work.work(repository, issue)
            revision = member.adopted
            if member.terminal or member.reservation:
                raise FamilyBlocked("Terminal work or unresolved product finalization")
            if not revision or revision.commit != commit or revision.issue_number != issue or revision.pair.implementation.canonical_name != repository:
                raise FamilyBlocked("Expected current adopted specification commit for this Issue")
            plan = self.plans.for_issue(repository, issue)
            if not plan or plan.pair != revision.pair or issue not in plan.member_numbers or self.plans.closed_revision(plan):
                raise FamilyBlocked("Amendment requires a current open submission for this implementation member")
            self.plans.require_current(plan)
            pair = self._configured_pair(repository)
            if pair != revision.pair:
                raise FamilyBlocked("Configured pair differs from adoption")
            attempt = f"operator-amendment-{key}-{_digest((issue, commit, generation, evidence))}-{_digest(document)}"
            amendment = OperatorAmendment(plan, revision, generation, attempt)
            op = self.work.amendment_request(repository, key)
            group = (issue,)
            if op:
                if op.binding.publication_attempt != attempt or op.pair != pair or op.binding.members != group:
                    raise FamilyBlocked("Request ID already registered with different inputs")
                if member.hold != op.binding.binding_id or member.generation != generation + 1 or self.plans.by_attempt(repository, attempt) != (plan, group):
                    raise FamilyBlocked("Amendment is no longer active")
                if op.binding.pr_number:
                    return AmendmentReceipt(repository, issue, commit, pair.specification.canonical_name, op.binding.pr_number, op.binding.binding_id, "submitted")
            elif member.hold or member.generation != generation:
                raise FamilyBlocked("Stale work generation or conflicting specification hold")
            candidates = specification_candidates_for_pair(self.github, pair)
            candidates.validate_amendment(amendment, document)
            if not op or op.state == "preparing":
                op = candidates.register_formal_change(self.work, group, attempt, {issue: generation}, amendment=amendment)
            result = candidates.author_registered(self.work, op.binding.binding_id, amendment=document)
            if not result.binding or not result.binding.pr_number:
                raise FamilyDeferred(result.detail or result.status)
            return AmendmentReceipt(repository, issue, commit, pair.specification.canonical_name, result.binding.pr_number, op.binding.binding_id, result.status)

    def _group(self, plan: FamilyPlan, group: tuple[int, ...]) -> GroupPublication:
        repository = plan.pair.implementation.canonical_name
        attempt = plan.group_attempt(group)
        op = self.work.specification_for_attempt(plan.pair, attempt)
        if op is not None:
            if op.pair != plan.pair or op.binding.members != group:
                raise FamilyBlocked("A registered specification attempt belongs to different work")
            if op.binding.pr_number or op.state in {"withdrawn", "rejected", "adopted"}:
                return GroupPublication(group, op.state, op.reason, op.binding.pr_number)
        # Re-read the proposed family before creating or resuming a publication.
        # Prerequisite delivery and cleanup do not participate in specification drafting.
        self.plans.require_current(plan)
        if self.plans.closed_revision(plan):
            return self._closed_group(plan, group, op)
        # Another group can keep this plan eligible after local settlement.
        members = {n: self.work.work(repository, n) for n in group}
        if all(member.terminal is not None and member.terminal.kind == "delivered" for member in members.values()):
            return GroupPublication(group, "delivered")
        if any(member.terminal is not None for member in members.values()):
            raise FamilyBlocked("A terminal member cannot enter a new specification publication")
        try:
            self.authority.verify(plan, publishing=True)
        except FamilyBlocked:
            if not self.plans.closed_revision(plan):
                raise
        if self.plans.closed_revision(plan):
            return self._closed_group(plan, group, op)
        if any(self.work.work(repository, n) != member for n, member in members.items()):
            raise FamilyDeferred("Specification work changed during family verification")
        candidates = specification_candidates_for_pair(self.github, plan.pair)
        if op is None or op.state == "preparing":
            op = candidates.register_formal_change(self.work, group, attempt, {n: member.generation for n, member in members.items()})
        result = candidates.author_registered(self.work, op.binding.binding_id)
        return GroupPublication(group, result.status, result.detail, result.binding.pr_number if result.binding else None, result.request_id, result.options)

    def advance(self, plan: FamilyPlan) -> FamilySubmission:
        """Each selected group owns an independently recoverable specification attempt."""
        results = []
        for group in plan.groups:
            try:
                results.append(self._group(plan, group))
            except FamilyBlocked as exc:
                results.append(GroupPublication(group, "blocked", redact_string(str(exc))))
            except Exception as exc:
                results.append(GroupPublication(group, "deferred", redact_string(str(exc) or type(exc).__name__)))
        if self.plans.closed_revision(plan):
            self.plans.settle_closure(plan)
        return FamilySubmission(plan.plan_id, plan.root.issue, tuple(results))


def route_managed_family(engine: AutomationEngine, plan: FamilyPlan, routing_repository: str, *, routing_pass: FamilyRoutingPass | None = None, failure: FamilyAdmission | None = None) -> bool:
    """Reconcile child execution rows and identify tracking parents ready for a settlement check."""
    from .automation_engine import _reconciliation_request_error
    from .issue_stage_routing import IMPLEMENTATION_STAGE, REVIEW_STAGE, implementation_classification
    from .logger_config import get_logger
    from .managed_family_admission import family_routing_decision, parent_presentation
    from .managed_readiness_projection import ManagedReadinessProjection
    from .util.github_request_outcome import GitHubRequestError

    repository = plan.pair.implementation.canonical_name
    if routing_repository.casefold() != repository.casefold():
        raise FamilyBlocked("The implementation lane does not belong to this submitted repository")
    routing_pass = routing_pass or engine._family_routing_pass()
    routing = engine.issue_stage_routing
    if plan.tracking:
        routing.remove_target(routing_repository, plan.root.issue)
        routing.remove_departed_family_children(routing_repository, plan.root.issue, plan.member_numbers)
    if failure is not None and failure.failure_member is None:
        gates = dict.fromkeys(plan.member_numbers, failure)
        decision = None
    else:
        decision = family_routing_decision(engine.github, plan, routing_pass=routing_pass, member_failure=failure)
        gates = decision.gates
    projections = []
    request_failure: Exception | None = None
    revoked = False
    for number in plan.member_numbers:
        if not family_inspection_allowed():
            return False
        routing.remove(routing_repository, REVIEW_STAGE, number)
        gate = gates[number]
        if not gate.eligible:
            routing.remove(routing_repository, IMPLEMENTATION_STAGE, number)
            continue
        try:
            snapshot = engine.github.get_issue_dispatch_snapshot_strict(repository, number)
        except Exception as exc:
            if routing_pass is not None:
                routing_pass.invalidate()
            if not family_inspection_allowed():
                return False
            routing.remove(routing_repository, IMPLEMENTATION_STAGE, number)
            if isinstance(exc, GitHubRequestError) or _reconciliation_request_error(exc) is not None:
                # Preserve native cooldown/transport handling without discarding
                # siblings already positively checked against this decision.
                request_failure = exc
                break
            get_logger(__name__).warning("Managed family member projection {}#{} remains deferred: {}", repository, number, redact_string(str(exc)))
            continue
        if decision is None or not decision.matches_issue(repository, number, snapshot):
            if routing_pass is not None:
                routing_pass.observe_issue(repository, number, snapshot, plan=plan)
            revoked = True
            break
        if snapshot.get("id") != plan.member(number).native_id or snapshot.get("state") != "open":
            routing.remove(routing_repository, IMPLEMENTATION_STAGE, number)
            continue
        projections.append((number, gate, snapshot))
    if not family_inspection_allowed():
        return False
    if revoked or (decision is not None and any(gate.eligible for gate in gates.values()) and not decision.publication_current(engine.github, routing_pass)):
        # The exact revision boundary survives member-local cache eviction.
        # A known change on any member revokes all gates before publication;
        # the normal durable invalidation claim remains untouched for retry.
        routing_pass.invalidate(plan)
        for member in plan.member_numbers:
            routing.remove(routing_repository, REVIEW_STAGE, member)
            routing.remove(routing_repository, IMPLEMENTATION_STAGE, member)
        if request_failure is not None:
            raise request_failure
        return False
    for number, gate, snapshot in projections:
        if not family_inspection_allowed():
            return False
        routing.reconcile(implementation_classification(routing_repository, number, gate.generation, engine._issue_refill_priority(snapshot), True, (), family_parent_number=plan.root.issue if plan.tracking else None))
        try:
            ManagedReadinessProjection(engine.github).schedule(plan, number, gate)
            engine._wake_pending_work()
        except Exception as exc:
            get_logger(__name__).warning("Optional readiness intent persistence failed for {}#{}: {}", repository, number, redact_string(str(exc)))
    submitted_parent = plan.tracking and decision is not None and decision.observation is not None and any(issue.number == plan.root.issue and issue.state == "open" and issue.review_ready for issue in decision.observation.issues)
    if submitted_parent and not request_failure and all(gates[n].status not in {"blocked", "deferred"} for n in plan.member_numbers):
        try:
            projector = ManagedReadinessProjection(engine.github)
            parent = parent_presentation(projector.plans.work, plan, gates[plan.root.issue])
            if parent.generation:
                projector.schedule(plan, plan.root.issue, parent)
                engine._wake_pending_work()
        except Exception as exc:
            get_logger(__name__).warning("Optional parent presentation deferred for {}#{}: {}", repository, plan.root.issue, redact_string(str(exc)))
    if request_failure is not None:
        raise request_failure
    return plan.tracking and all(gates[n].status == "terminal" for n in plan.member_numbers)
