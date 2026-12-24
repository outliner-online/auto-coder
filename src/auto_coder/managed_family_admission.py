"""Product implementation and tracking-parent admission for submitted specification families."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Literal

from .issue_destination import implementation_branch
from .managed_family import FamilyBlocked, FamilyDeferred, FamilyPlan, ManagedFamilyAuthority, ManagedFamilyStore, _Issue, _link, _links
from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .security_utils import redact_string
from .specification_artifact import canonical_specification_path
from .specification_cleanup_state import CleanupRecord, CleanupStore
from .specification_work_state import AdoptedRevision, WorkState, WorkStateStore

AdmissionStatus = Literal["eligible", "tracking", "terminal", "waiting", "blocked", "deferred"]


@dataclass(frozen=True)
class FamilyAdmission:
    status: AdmissionStatus
    reason: str
    plan_id: str = ""
    generation: str = ""
    native_id: int = 0
    adoption_id: str = ""
    retryable: bool = False
    failure: Exception | None = field(default=None, compare=False, repr=False)
    # None scopes a failure to family authority; a number scopes it to that
    # member's eligibility receipt after successful topology verification.
    failure_member: int | None = field(default=None, compare=False)

    @property
    def eligible(self) -> bool:
        return self.status == "eligible"


@dataclass(frozen=True)
class _RoutingObservation:
    client: object
    fence: tuple[int, ...] | None
    issues: tuple[_Issue, ...]


def _matches_issue(issues: tuple[_Issue, ...], repository: str, number: int, snapshot: dict[str, Any]) -> bool:
    seen = next((issue for issue in issues if issue.number == number), None)
    if seen is None:
        return False
    try:
        return _link(repository, snapshot) == (number, seen.native_id) and "pull_request" not in snapshot and (snapshot.get("body"), snapshot.get("updated_at"), snapshot.get("title"), snapshot.get("state")) == (seen.body, seen.updated_at, seen.title, seen.state)
    except Exception:
        return False


class FamilyRoutingPass:
    """Bound topology reuse to read-only routing, never final authorization.

    A pass has a fixed deadline. Callbacks cannot extend it, and every reuse
    checks the durable plan and all members' native-delivery fences. Receipts
    and eligibility are classified again so a later adoption is not hidden.
    """

    def __init__(self, revision: Callable[[str, int], int], *, clock: Callable[[], float] = time.monotonic) -> None:
        self._revision = revision
        self._clock = clock
        self._started = clock()
        self._expires: float | None = None
        self._observations: dict[FamilyPlan, _RoutingObservation] = {}

    @property
    def current(self) -> bool:
        now = self._clock()
        return self._started <= now and (self._expires is None or now < self._expires)

    def invalidate(self, plan: FamilyPlan | None = None) -> None:
        if plan is None:
            self._observations.clear()
        else:
            self._observations.pop(plan, None)

    def _receipts(self, store: ManagedFamilyStore, plan: FamilyPlan) -> _FamilyReceipts:
        return _FamilyReceipts(store.work, plan)

    def _fence(self, plan: FamilyPlan) -> tuple[int, ...]:
        repository = plan.pair.implementation.canonical_name
        return tuple(self._revision(repository, member.issue) for member in (plan.root, *plan.children))

    def verify(self, github: Any, store: ManagedFamilyStore, plan: FamilyPlan) -> _RoutingObservation:
        store.require_current(plan)
        try:
            before = self._fence(plan)
        except Exception:
            self._observations.clear()
            return _RoutingObservation(github, None, ManagedFamilyAuthority(github, store=store).verify(plan))
        bounded = self.current
        previous = self._observations.pop(plan, None)
        if bounded and previous is not None and previous.client is github and previous.fence == before:
            self._observations[plan] = previous
            return previous
        # Failed or partial verification is never retained. A changed fence
        # revokes the previous observation even when the replacement read fails.
        issues = ManagedFamilyAuthority(github, store=store).verify(plan)
        try:
            after = self._fence(plan)
        except Exception:
            self._observations.clear()
            return _RoutingObservation(github, None, issues)
        if before != after:
            raise FamilyDeferred("The family changed during routing observation")
        if self._expires is None:
            # Initial network verification may take longer than the reuse
            # interval. Start that interval only when stable evidence exists.
            self._expires = self._clock() + 5.0
        observation = _RoutingObservation(github, after, issues)
        if bounded and self.current:
            self._observations[plan] = observation
        return observation


def _failure(exc: Exception, plan_id: str = "", *, member: int | None = None) -> FamilyAdmission:
    return FamilyAdmission("blocked" if isinstance(exc, FamilyBlocked) else "deferred", redact_string(str(exc) or type(exc).__name__), plan_id, retryable=not isinstance(exc, FamilyBlocked), failure=exc, failure_member=member)


def _revision_matches(work: WorkStateStore, plan: FamilyPlan, issue: int, revision: AdoptedRevision) -> bool:
    p, s = plan.pair.implementation, plan.pair.specification
    if revision.pair != plan.pair or revision.issue_number != issue or revision.repository.casefold() != p.canonical_name.casefold() or revision.specification_repository.casefold() != s.canonical_name.casefold() or revision.path != canonical_specification_path(issue):
        return False
    op = work.specification(revision.adoption_id)
    if op is None:
        raise FamilyDeferred("The recorded specification adoption is unavailable")
    binding = op.binding
    member = plan.member(issue)
    ticket = op.ticket
    # The fixed Objective may predate this accepted submission. The candidate
    # ticket binds the exact submitted text used during specification review.
    source = (member.submission or member).source_identity
    if ticket is None or not ticket.identity.family_digest or ticket.identity.head_sha != revision.head_sha or (issue, member.objective, source) not in ticket.identity.members:
        return False
    return (
        op.state == "adopted"
        and op.result_sha == revision.commit
        and op.pair == plan.pair
        and binding.purpose == "specification"
        and binding.pr_number == revision.pr_number
        and binding.target_branch == s.target_branch
        and binding.repository.casefold() == s.canonical_name.casefold()
        and issue in binding.members
        and issue in op.member_digests
    )


def adopted_implementation_generation(plan: FamilyPlan, member: int, adopted: AdoptedRevision) -> str:
    identity = (plan.plan_id, str(plan.member(member).native_id), adopted.adoption_id, adopted.commit, adopted.path)
    return hashlib.sha256("\0".join(identity).encode()).hexdigest()


class _FamilyReceipts:
    def __init__(self, work: WorkStateStore, plan: FamilyPlan) -> None:
        self.work = work
        self.plan = plan
        self.repository = plan.pair.implementation.canonical_name
        self.groups: dict[tuple[int, ...], bool] = {}
        self.states: dict[int, WorkState] = {}

    def state(self, number: int) -> WorkState:
        if number not in self.states:
            self.states[number] = self.work.work(self.repository, number)
        return self.states[number]

    def owns_group(self, number: int) -> bool:
        group = self.plan.group_for(number)
        if group not in self.groups:
            attempt = self.plan.group_attempt(group)
            op = self.work.specification_for_attempt(self.plan.pair, attempt)
            if not op or op.state != "adopted":
                self.groups[group] = False
            else:
                if op.binding.members != group or op.pair != self.plan.pair:
                    raise FamilyBlocked("The adopted specification publication belongs to different family members")
                for member in group:
                    original = next((r for r in self.work.history(self.repository, member) if r.adoption_id == op.binding.binding_id), None)
                    if not original or not _revision_matches(self.work, self.plan, member, original):
                        raise FamilyBlocked("The specification group lacks a complete adoption for every registered member")
                self.groups[group] = True
        return self.groups[group]

    def delivered(self, number: int) -> bool:
        state = self.state(number)
        terminal, adopted = state.terminal, state.adopted
        if not terminal or terminal.kind != "delivered" or not adopted or terminal.adoption_id != adopted.adoption_id or not _revision_matches(self.work, self.plan, number, adopted):
            return False
        if not self.owns_group(number):
            # A revision can retain a terminal child with its original source,
            # identity and prerequisites. Re-prove the original group receipt.
            store = ManagedFamilyStore(self.work)
            op = self.work.specification(adopted.adoption_id)
            historical = store.by_attempt(self.repository, op.binding.publication_attempt) if op else None
            if not historical:
                return False
            previous, _ = historical
            if previous.pair != self.plan.pair or previous.root.native_id != self.plan.root.native_id or previous.member(number) != self.plan.member(number) or not _FamilyReceipts(self.work, previous).owns_group(number):
                return False
        target = terminal.target
        if not target or target.repository.casefold() != self.repository.casefold() or target.branch != implementation_branch(self.plan.pair.implementation, number) or not target.verification_id:
            return False
        return (target.kind == "no_change" and terminal.result_sha == target.sha) or (target.kind == "pr" and bool(target.binding_id and target.pr_number and terminal.result_sha))

    def _prerequisite_closed(self, github: Any, number: int, verified: tuple[_Issue, ...] | None) -> bool:
        native_id = self.plan.member(number).native_id
        if verified is not None:
            state = next((item.state for item in verified if item.number == number and item.native_id == native_id), None)
        else:
            if github is None:
                from .util.gh_cache import GitHubClient

                github = GitHubClient.get_instance()
            snapshot = github.get_issue_dispatch_snapshot_strict(self.repository, number, fresh=True)
            if _link(self.repository, snapshot) != (number, native_id):
                raise FamilyBlocked(f"Prerequisite #{number} differs from the submitted Issue")
            state = snapshot.get("state")
        if state not in ("open", "closed"):
            raise FamilyDeferred(f"Current state of prerequisite #{number} is unavailable")
        return state == "closed"

    def gate(self, github: Any, number: int, *, check_open: bool = True, for_start: bool = True, verified: tuple[_Issue, ...] | None = None) -> FamilyAdmission:
        plan = self.plan
        member = plan.member(number)
        if plan.tracking and plan.root.issue == number:
            return FamilyAdmission("tracking", "Tracking parent awaits verified deliveries and settled specification cleanup", plan.plan_id, native_id=member.native_id)
        state = self.state(number)
        if state.terminal:
            return FamilyAdmission("terminal", f"Work is terminal ({state.terminal.kind})", plan.plan_id)
        if not state.adopted or state.reservation or not self.owns_group(number):
            return FamilyAdmission("waiting", "The submitted group needs a complete current adoption and available product work", plan.plan_id)
        if not _revision_matches(self.work, plan, number, state.adopted):
            raise FamilyBlocked("The current adopted revision belongs to different work")
        if for_start:
            missing = [str(n) for n in member.dependencies if not self._prerequisite_closed(github, n, verified)]
            if missing:
                return FamilyAdmission("waiting", "Awaiting closure of " + ", ".join("#" + n for n in missing), plan.plan_id)
        if check_open and not self._native_open(github, number, member.native_id):
            return FamilyAdmission("waiting", "The submitted implementation Issue is no longer open", plan.plan_id)
        generation = adopted_implementation_generation(plan, number, state.adopted)
        return FamilyAdmission("eligible", "Adopted child contract is current and prerequisites are closed" if for_start else "Adopted child contract is current", plan.plan_id, generation, member.native_id, state.adopted.adoption_id)

    def _native_open(self, github: Any, number: int, native_id: int) -> bool:
        native = github.get_issue_dispatch_snapshot_strict(self.repository, number)
        if native.get("id") != native_id or native.get("number") != number or "pull_request" in native:
            raise FamilyBlocked("The submitted implementation Issue identity has changed")
        return native.get("state") == "open"


def parent_presentation(work: WorkStateStore, plan: FamilyPlan, gate: FamilyAdmission) -> FamilyAdmission:
    """Bind display only to complete current adoption, independently of delivery."""
    if not plan.tracking or gate.status != "tracking" or not plan.children:
        return gate
    receipts = _FamilyReceipts(work, plan)
    revisions = []
    for number in plan.member_numbers:
        revision = receipts.state(number).adopted
        if not revision or not receipts.owns_group(number) or not _revision_matches(work, plan, number, revision):
            return gate
        revisions.append(adopted_implementation_generation(plan, number, revision))
    generation = "spec-adopted:" + hashlib.sha256("".join(revisions).encode()).hexdigest()
    return FamilyAdmission("tracking", gate.reason, plan.plan_id, generation, plan.root.native_id)


def family_gates(github: Any, plan: FamilyPlan, *, store: ManagedFamilyStore | None = None) -> dict[int, FamilyAdmission]:
    """Require complete native evidence for family-wide effects such as readiness labels."""
    numbers = (plan.root.issue, *(child.issue for child in plan.children if child.issue != plan.root.issue))
    try:
        store = store or ManagedFamilyStore()
        verified = ManagedFamilyAuthority(github, store=store).verify(plan)
        receipts = _FamilyReceipts(store.work, plan)
    except Exception as exc:
        return dict.fromkeys(numbers, _failure(exc, plan.plan_id))
    gates = {}
    for number in numbers:
        try:
            gates[number] = receipts.gate(github, number, verified=verified)
        except Exception as exc:
            gates[number] = _failure(exc, plan.plan_id, member=number)
    return gates


def managed_family_gate(github: Any, repository: str, issue: int, *, work: WorkStateStore | None = None) -> FamilyAdmission | None:
    """Independently fresh authority; routing observations cannot enter this gate."""
    return _family_gate(github, repository, issue, work=work)


def registered_issue_gate(github: Any, repository: str, issue: int, *, work: WorkStateStore | None = None, check_open: bool = False, check_dependencies: bool = False, for_start: bool = True) -> FamilyAdmission | None:
    """Check local admission first, then read only declared prerequisites and requested target facts."""
    plan = None
    try:
        store = ManagedFamilyStore(work)
        plan = store.for_dispatch(github, repository, issue)
        if plan is None:
            return None
        if plan.pair.implementation.canonical_name.casefold() != repository.casefold():
            raise FamilyBlocked("The submitted plan belongs to another repository")
        if github is None and (check_open or check_dependencies):
            from .util.gh_cache import GitHubClient

            github = GitHubClient.get_instance()
        gate = _FamilyReceipts(store.work, plan).gate(github, issue, check_open=check_open, for_start=for_start)
        dependencies = plan.member(issue).dependencies
        if gate.eligible and check_dependencies and dependencies:
            expected = {n: plan.member(n).native_id for n in dependencies}
            if _links(repository, github.get_blocked_by_strict(repository, issue, fresh=True)) != expected:
                raise FamilyDeferred("The required native prerequisite links differ from the registered dependencies")
        store.require_current(plan)
        return gate
    except Exception as exc:
        return _failure(exc, plan.plan_id if plan else "", member=issue)


def _family_gate(github: Any, repository: str, issue: int, *, work: WorkStateStore | None = None, routing_pass: FamilyRoutingPass | None = None, for_start: bool = True) -> FamilyAdmission | None:
    plan = None
    try:
        store = ManagedFamilyStore(work)
        plan = store.for_dispatch(github, repository, issue)
        if plan is None:
            return None
        if github is None:
            from .util.gh_cache import GitHubClient

            github = GitHubClient.get_instance()
        if routing_pass is not None:
            verified = routing_pass.verify(github, store, plan).issues
        else:
            verified = ManagedFamilyAuthority(github, store=store).verify(plan)
    except Exception as exc:
        if routing_pass is not None:
            routing_pass.invalidate()
        return _failure(exc, plan.plan_id if plan is not None else "")
    try:
        receipts = routing_pass._receipts(store, plan) if routing_pass is not None else _FamilyReceipts(store.work, plan)
        return receipts.gate(github, issue, verified=verified, for_start=for_start)
    except Exception as exc:
        if routing_pass is not None:
            routing_pass.invalidate()
        return _failure(exc, plan.plan_id, member=issue)


def has_family_role(repository: str, issue: int, github: Any = None) -> bool:
    """A retained or unreadable role precludes using a historical Issue-body admission."""
    try:
        return ManagedFamilyStore().for_dispatch(github, repository, issue) is not None
    except Exception:
        return True


def complete_managed_family(github: Any, repository: str, parent: int, *, work: WorkStateStore | None = None) -> tuple[bool, str]:
    try:
        store = ManagedFamilyStore(work)
        plan = store.for_issue(repository, parent)
        if not plan or not plan.tracking or plan.root.issue != parent:
            return False, "The Issue is not the submitted tracking parent"
        path = lock_path(repository, store.work.path, "family-parent-close", str(parent))
        ensure_lock_directory(path)
        with file_lock(path, reentrant=False):
            return _close_tracking_parent(github, store, plan)
    except Exception as exc:
        return False, _failure(exc).reason


def _close_tracking_parent(github: Any, store: ManagedFamilyStore, plan: FamilyPlan) -> tuple[bool, str]:
    from .managed_issue_projection import _definitely_refused

    repository, parent = plan.pair.implementation.canonical_name, plan.root.issue
    authority = ManagedFamilyAuthority(github, store=store)
    authority.verify(plan)
    receipts = _FamilyReceipts(store.work, plan)
    cleanups = CleanupStore(store.work)
    settled: list[CleanupRecord] = []
    for child in plan.children:
        if not receipts.delivered(child.issue):
            return False, f"Child #{child.issue} lacks verified product delivery for its submitted contract"
        cleanup = cleanups.by_work(repository, child.issue)
        state = receipts.state(child.issue)
        if not cleanup or not cleanup.settled or cleanup.terminal != state.terminal or cleanup.pair != plan.pair or cleanup.adoption != state.adopted:
            return False, f"Child #{child.issue} awaits attributable settled specification cleanup"
        settled.append(cleanup)

    def observe() -> str:
        github.invalidate_issue_reads_for_adjudication(repository)
        issue = github.get_issue_dispatch_snapshot_strict(repository, parent)
        if issue.get("number") != parent or issue.get("id") != plan.root.native_id or "pull_request" in issue:
            raise FamilyBlocked("The native destination differs from the submitted tracking parent")
        if issue.get("state") == "closed" and issue.get("state_reason") == "completed":
            return "confirmed"
        if issue.get("state") != "open":
            raise FamilyDeferred("The native tracking parent lacks a completed disposition")
        timeline = github.get_issue_timeline_strict(repository, parent)
        if not isinstance(timeline, list):
            raise FamilyDeferred("Tracking-parent lifecycle history is unavailable")
        events = [e for e in timeline if e.get("event") in {"closed", "reopened"}]
        if any(type(e.get("id")) is not int or e["id"] <= 0 for e in events) or len({e["id"] for e in events}) != len(events):
            raise FamilyDeferred("Tracking-parent lifecycle history is ambiguous")
        if events:
            if events[-1]["event"] == "reopened":
                return "reopened"
            raise FamilyDeferred("Tracking-parent state and lifecycle history disagree")
        return "open"

    def advance(status: str) -> str:
        with store.work._transaction(write=True) as db:
            current = store._role(db, repository, parent)
            if not current or not current["active"] or current["plan"] != plan.plan_id:
                raise FamilyBlocked("The tracking-parent plan changed before closure")
            if any(cleanups._get(db, c.cleanup_id) != c for c in settled):
                raise FamilyDeferred("A child's specification cleanup changed before tracking-parent closure")
            db.execute("CREATE TABLE IF NOT EXISTS family_parent_closures(plan_id TEXT PRIMARY KEY, native_id INTEGER NOT NULL, status TEXT NOT NULL)")
            row = db.execute("SELECT native_id,status FROM family_parent_closures WHERE plan_id=?", (plan.plan_id,)).fetchone()
            if row and row["native_id"] != plan.root.native_id:
                raise FamilyBlocked("The stored tracking parent identity differs")
            if status == "prepared" and row:
                return str(row["status"])
            db.execute("INSERT OR REPLACE INTO family_parent_closures VALUES(?,?,?)", (plan.plan_id, plan.root.native_id, status))
            return status

    def observed(native: str) -> tuple[bool, str]:
        advance(native)
        if native == "confirmed":
            return True, "All child deliveries and cleanups are settled and the tracking parent is completed"
        return False, "The tracking parent was reopened; its native disposition is preserved"

    native = observe()
    if native != "open":
        return observed(native)
    phase = advance("prepared")
    if phase in {"reopened", "confirmed"}:
        return False, "The tracking parent was reopened after completion"
    if phase == "possible":
        return False, "A prior tracking-parent close awaits native confirmation"

    # Preparation is recoverable after restart. Resolve credentials and perform
    # every remote read before recording the last possible-send boundary.
    api = github.api_for(repository, required_permissions={"issues": "write"})
    authority.verify(plan)
    native = observe()
    if native != "open":
        return observed(native)
    from .util.gh_cache import GitHubClient
    from .util.github_request_outcome import GitHubRequestContext, guard_github_mutations

    wire_claimed = False
    replay_refused = False

    def prepare(_request: Any, context: GitHubRequestContext) -> None:
        nonlocal replay_refused
        if wire_claimed:
            replay_refused = True
            raise FamilyDeferred("The previous native close attempt requires reconciliation")
        if context.method != "PATCH" or context.repository != repository or context.item != str(parent) or context.endpoint_template != f"/repos/{repository}/issues/{{id}}":
            raise FamilyBlocked("The native close targets a different Issue")
        authority.verify(plan)
        if observe() != "open":
            raise FamilyDeferred("The tracking-parent disposition changed before the native request")

    def claim(_request: Any, _context: GitHubRequestContext) -> None:
        nonlocal wire_claimed
        if wire_claimed:
            raise FamilyDeferred("The previous native close attempt requires reconciliation")
        advance("possible")
        wire_claimed = True

    # Production dispatch persists the possible-send fence only after the HTTP
    # governor admits this exact PATCH. Revalidation in its wire slot is local.
    instrumented = isinstance(github, GitHubClient)
    guard = guard_github_mutations(prepare, claim) if instrumented else nullcontext()
    try:
        with guard:
            if not instrumented:
                advance("possible")
            api.issues.update(*repository.split("/"), parent, state="closed", state_reason="completed")
    except Exception as exc:
        if not replay_refused and _definitely_refused(exc):
            advance("retryable")
        raise
    native = observe()
    if native != "open":
        return observed(native)
    return False, "Tracking-parent close awaits native confirmation"
