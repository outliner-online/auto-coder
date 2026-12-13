"""Submit an identified product Issue family and resume its specification publications."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .automation_config import AutomationConfig
from .managed_family import FamilyBlocked, FamilyDeferred, FamilyPlan, ManagedFamilyAuthority, ManagedFamilyStore
from .managed_family_admission import FamilyAdmission, FamilyRoutingPass
from .security_utils import redact_string
from .specification_merge_runtime import specification_candidates_for_pair
from .specification_repository import ResolvedSpecificationPair, resolve_configuration_ownership_conflict, resolve_specification_pair
from .specification_work_state import WorkStateStore
from .util.gh_cache import GitHubClient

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
    ) -> FamilySubmission:
        if capture_submission:
            self.plans.begin_management_request(repository, root, request_id, groups, expected_plan_id)
        plan = self.authority.submit(repository, root, request_id, pair=self._pair(repository, root), groups=groups, expected_plan_id=expected_plan_id, capture_submission=capture_submission)
        return self.advance(plan)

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
        self.authority.verify(plan)
        members = {n: self.work.work(repository, n) for n in group}
        if all(member.terminal is not None and member.terminal.kind == "delivered" for member in members.values()):
            return GroupPublication(group, "delivered")
        if any(member.terminal is not None for member in members.values()):
            raise FamilyBlocked("A terminal member cannot enter a new specification publication")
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
        return FamilySubmission(plan.plan_id, plan.root.issue, tuple(results))


def route_managed_family(engine: AutomationEngine, plan: FamilyPlan, routing_repository: str, *, routing_pass: FamilyRoutingPass | None = None, failure: FamilyAdmission | None = None) -> bool:
    """Reconcile child execution rows and identify tracking parents ready for a settlement check."""
    from .automation_engine import _reconciliation_request_error
    from .issue_stage_routing import IMPLEMENTATION_STAGE, REVIEW_STAGE, implementation_classification
    from .logger_config import get_logger
    from .managed_family_admission import family_routing_decision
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
        routing.reconcile(implementation_classification(routing_repository, number, gate.generation, engine._issue_refill_priority(snapshot), True, (), family_parent_number=plan.root.issue if plan.tracking else None))
        try:
            ManagedReadinessProjection(engine.github).schedule(plan, number, gate)
            engine._wake_pending_work()
        except Exception as exc:
            get_logger(__name__).warning("Optional readiness intent persistence failed for {}#{}: {}", repository, number, redact_string(str(exc)))
    if request_failure is not None:
        raise request_failure
    return plan.tracking and all(gates[n].status == "terminal" for n in plan.member_numbers)
