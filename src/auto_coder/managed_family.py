"""Submitted Issue families, fixed dependency graphs and repository-qualified specification groups."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Any

from .adopted_specification_section import issue_author_text
from .markdown_regions import authored_markdown_lines
from .objective_evidence import ObjectiveAnchorStore, ObjectiveEvidenceConflict, ObjectiveExtraction, SubmittedIssueText, extract_objective, submission_source_identity, submitted_native_issue_id
from .parent_issue_reconciliation import ParentDeclarationStatus, parse_parent_declaration
from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .sibling_dependencies import BlockedByDeclarationStatus, GraphValidity, IssueEvidence, IssueState, IssueType, evaluate_family_graph, parse_blocked_by_declaration
from .specification_repository import ResolvedSpecificationPair, SpecificationPairStore, workflow_repository_read_client
from .specification_work_state import AdoptedRevision, WorkConflict, WorkState, WorkStateStore, _encoded, _pair
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowPrBinding

MANAGED_FAMILY_ATTEMPT_PREFIX = "managed-family:"
MANAGED_PUBLICATION_PREFIXES = (MANAGED_FAMILY_ATTEMPT_PREFIX, "operator-amendment-")


class FamilyBlocked(WorkConflict):
    """A positively identified contradiction requires an explicit correction."""


class FamilyDeferred(WorkConflict):
    """Current, complete and attributable family evidence is unavailable."""


class DependencySyncPending(FamilyDeferred):
    """Fresh dependency evidence has not yet confirmed an authorized change."""


@dataclass(frozen=True)
class FamilyMember:
    issue: int
    native_id: int
    objective: str
    source_identity: str
    dependencies: tuple[int, ...]
    submission: SubmittedIssueText | None = None


@dataclass(frozen=True)
class FamilyPlan:
    plan_id: str
    pair: ResolvedSpecificationPair
    root: FamilyMember
    children: tuple[FamilyMember, ...]
    groups: tuple[tuple[int, ...], ...]
    request_id: str

    @property
    def tracking(self) -> bool:
        return bool(self.children)

    @property
    def member_numbers(self) -> tuple[int, ...]:
        return tuple(m.issue for m in self.children) or (self.root.issue,)

    def member(self, issue: int) -> FamilyMember:
        for member in (self.root, *self.children):
            if member.issue == issue:
                return member
        raise FamilyBlocked(f"Issue #{issue} does not belong to the submitted family")

    def group_for(self, issue: int) -> tuple[int, ...]:
        for group in self.groups:
            if issue in group:
                return group
        raise FamilyBlocked(f"Issue #{issue} has no specification group in this submission")

    def group_attempt(self, group: tuple[int, ...]) -> str:
        if group not in self.groups:
            raise FamilyBlocked("The requested publication does not match a submitted specification group")
        return MANAGED_FAMILY_ATTEMPT_PREFIX + self.plan_id + ":" + ",".join(map(str, group))


@dataclass(frozen=True)
class OperatorAmendment:
    plan: FamilyPlan
    revision: AdoptedRevision
    generation: int
    attempt: str


def _partition(members: tuple[int, ...], groups: Sequence[Sequence[int]] | None) -> tuple[tuple[int, ...], ...]:
    if groups is None:
        return (members,)
    if not groups or any(not group or any(type(n) is not int or n <= 0 for n in group) for group in groups):
        raise FamilyBlocked("Every requested specification group requires distinct positive implementation Issue numbers")
    normalized = tuple(sorted(tuple(sorted(g)) for g in groups))
    if sorted(n for g in normalized for n in g) != list(members):
        raise FamilyBlocked("The requested specification groups must partition the complete submitted implementation membership")
    return normalized


def _load(row: sqlite3.Row) -> FamilyPlan:
    def member(raw: dict[str, Any]) -> FamilyMember:
        submission = raw.get("submission")
        return FamilyMember(**{**raw, "dependencies": tuple(raw["dependencies"]), "submission": SubmittedIssueText(**submission) if submission is not None else None})

    try:
        data = json.loads(row["snapshot"])
        plan = FamilyPlan(row["id"], _pair(_encoded(data["pair"])), member(data["root"]), tuple(member(raw) for raw in data["children"]), tuple(tuple(g) for g in data["groups"]), data["request_id"])
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise FamilyDeferred("The durable family snapshot is unreadable; original submission evidence cannot be verified") from exc
    if _digest(plan, row["previous"]) != plan.plan_id or row["repo"] != plan.pair.implementation.canonical_name.casefold() or row["root"] != plan.root.issue:
        raise FamilyDeferred("The durable family snapshot does not match its recorded identity")
    return plan


def _snapshot(plan: FamilyPlan) -> str:
    data = asdict(plan)
    del data["plan_id"]
    for member in (data["root"], *data["children"]):
        if member["submission"] is None:
            del member["submission"]
    return _encoded(data)


def _digest(plan: FamilyPlan, previous: str | None) -> str:
    return hashlib.sha256(_encoded([previous, _snapshot(plan)]).encode()).hexdigest()


class ManagedFamilyStore:
    def __init__(self, work: WorkStateStore | None = None, *, existing: bool = False) -> None:
        self.work = work or WorkStateStore(existing=existing)
        if existing:
            return
        with self.work._transaction(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS managed_publication_closures(plan TEXT PRIMARY KEY, revision TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('held','settled')))")
            db.execute("CREATE TABLE IF NOT EXISTS managed_family_management_requests(request TEXT PRIMARY KEY, scope TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS managed_family_plans(id TEXT PRIMARY KEY, repo TEXT NOT NULL, root INTEGER NOT NULL, request TEXT NOT NULL UNIQUE, previous TEXT, snapshot TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS managed_family_roles(repo TEXT NOT NULL, issue INTEGER NOT NULL, root INTEGER NOT NULL, plan TEXT NOT NULL, active INTEGER NOT NULL, PRIMARY KEY(repo,issue))")
            db.execute("CREATE TABLE IF NOT EXISTS managed_family_groups(repo TEXT NOT NULL, attempt TEXT NOT NULL, plan TEXT NOT NULL, members TEXT NOT NULL, PRIMARY KEY(repo,attempt))")
            db.execute("CREATE INDEX IF NOT EXISTS managed_groups_by_plan ON managed_family_groups(repo,plan)")

    @staticmethod
    def _role(db: sqlite3.Connection, repository: str, issue: int) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM managed_family_roles WHERE repo=? AND issue=?", (repository.casefold(), issue)).fetchone()

    @staticmethod
    def _get(db: sqlite3.Connection, plan_id: str) -> FamilyPlan:
        row = db.execute("SELECT * FROM managed_family_plans WHERE id=?", (plan_id,)).fetchone()
        if not row:
            raise FamilyDeferred("The submitted family record is unavailable")
        return _load(row)

    def for_issue(self, repository: str, issue: int) -> FamilyPlan | None:
        with self.work._transaction() as db:
            row = self._role(db, repository, issue)
            if row and not row["active"]:
                raise FamilyBlocked("This Issue was explicitly removed from its submitted family")
            return self._get(db, row["plan"]) if row else None

    def for_dispatch(self, github: GitHubClient | None, repository: str, issue: int) -> FamilyPlan | None:
        """Exclude incoming children of an active submitted root from legacy dispatch."""
        plan = self.for_issue(repository, issue)
        if plan is not None:
            return plan
        repo = repository.casefold()
        with self.work._transaction() as db:
            # Only a submitted tracking root has another active role under it.
            # Independent repositories and singleton plans need no native hierarchy read.
            rows = db.execute(
                """SELECT DISTINCT r.root, i.native_id FROM managed_family_roles r
                   LEFT JOIN work_issue_identities i ON i.repo=r.repo AND i.issue=r.root
                   WHERE r.repo=? AND r.active=1 AND r.issue<>r.root""",
                (repo,),
            )
            roots = {row["root"]: row["native_id"] for row in rows}
        if not roots:
            return None
        try:
            client = github if github is not None else GitHubClient.get_instance()
            client.invalidate_issue_reads_for_adjudication(repository)
            snapshot = client.get_issue_dispatch_snapshot_strict(repository, issue)
            if _link(repository, snapshot)[0] != issue or "body" not in snapshot or (snapshot["body"] is not None and not isinstance(snapshot["body"], str)):
                raise FamilyDeferred("Cannot identify this unregistered Issue and its declared tracking parent")
            parent = client.get_parent_issue_details_strict(repository, issue)
            if parent is not None:
                if not isinstance(parent, Mapping) or not isinstance(parent.get("url"), str):
                    raise FamilyDeferred("The native parent of the unregistered Issue is unavailable")
                qualified = re.fullmatch(r"https://api\.github\.com/repos/([\w.-]+/[\w.-]+)/issues/[1-9][0-9]*", parent["url"], flags=re.IGNORECASE | re.ASCII)
                if not qualified:
                    raise FamilyDeferred("The native parent is missing its qualified Issue identity")
                parent_repo = qualified[1]
                parent_number, native_id = _link(parent_repo, parent)
                if native_id in roots.values() or (parent_repo.casefold() == repo and parent_number in roots):
                    raise FamilyBlocked(f"Issue #{issue} is attached to a submitted tracking parent but is absent from its intended member set; explicitly revise the family")
            declaration = parse_parent_declaration(snapshot["body"])
            if declaration.status is ParentDeclarationStatus.INVALID:
                raise FamilyBlocked(declaration.reason or "The Issue has an ambiguous tracking parent")
            if declaration.parent_number in roots:
                raise FamilyBlocked(f"Issue #{issue} declares a submitted tracking parent but is absent from its intended member set; explicitly revise the family")
            # A concurrent operator submission can have claimed the member during
            # the native read. Its current role takes priority over legacy routing.
            return self.for_issue(repository, issue)
        except (FamilyBlocked, FamilyDeferred):
            raise
        except Exception as exc:
            raise FamilyDeferred(f"Cannot identify the native parent of the unregistered Issue: {exc}") from exc

    def by_root(self, repository: str, root: int) -> FamilyPlan | None:
        plan = self.for_issue(repository, root)
        return plan if plan and plan.root.issue == root else None

    def by_attempt(self, repository: str, attempt: str) -> tuple[FamilyPlan, tuple[int, ...]] | None:
        with self.work._transaction() as db:
            row = db.execute("SELECT * FROM managed_family_groups WHERE repo=? AND attempt=?", (repository.casefold(), attempt)).fetchone()
            return (self._get(db, row["plan"]), tuple(json.loads(row["members"]))) if row else None

    def active(self, repository: str) -> tuple[FamilyPlan, ...]:
        with self.work._transaction() as db:
            return tuple(self._get(db, row["plan"]) for row in db.execute("SELECT plan FROM managed_family_roles WHERE repo=? AND root=issue AND active=1 ORDER BY root", (repository.casefold(),)))

    def unfinished_publications(self, repository: str) -> tuple[FamilyPlan, ...]:
        with self.work._transaction() as db:
            rows = db.execute(
                """SELECT r.plan FROM managed_family_roles r
                   LEFT JOIN managed_publication_closures c ON c.plan=r.plan
                   WHERE r.repo=? AND r.root=r.issue AND r.active=1
                     AND EXISTS (
                         SELECT 1 FROM managed_family_groups g
                         JOIN json_each(g.members) m
                         JOIN work w ON w.repo=g.repo AND w.issue=m.value
                         LEFT JOIN specifications s
                           ON lower(json_extract(s.binding_json,'$.implementation_repository'))=g.repo
                          AND json_extract(s.binding_json,'$.publication_attempt')=g.attempt
                         WHERE g.repo=r.repo AND g.plan=r.plan
                           AND ((c.status IS NULL AND w.terminal IS NULL)
                                OR (c.status='held' AND s.id IS NOT NULL))
                           AND (s.id IS NULL OR (s.state NOT IN ('withdrawn','rejected','adopted')
                                AND json_extract(s.binding_json,'$.pr_number') IS NULL))
                     ) ORDER BY r.root""",
                (repository.casefold(),),
            )
            return tuple(self._get(db, row["plan"]) for row in rows)

    def settle_closure(self, plan: FamilyPlan) -> None:
        with self.work._transaction(write=True) as db:
            for group in plan.groups:
                op = self.work._prior_intent(db, plan.pair, plan.group_attempt(group))
                if op and not op.binding.pr_number and op.state not in {"withdrawn", "rejected", "adopted"}:
                    return
            db.execute("UPDATE managed_publication_closures SET status='settled' WHERE plan=?", (plan.plan_id,))

    def closed_revision(self, plan: FamilyPlan) -> str | None:
        with self.work._transaction() as db:
            row = db.execute("SELECT revision FROM managed_publication_closures WHERE plan=?", (plan.plan_id,)).fetchone()
            return row[0] if row else None

    def fence_closed_root(self, plan: FamilyPlan, revision: str) -> None:
        source = (plan.root.submission or plan.root).source_identity
        submitted = source.rpartition(":updated-at=")[2]
        observed = datetime.fromisoformat(revision)
        if not observed.tzinfo or (submitted and observed < datetime.fromisoformat(submitted)):
            raise FamilyDeferred("Stale or incomplete root closure revision")
        with self.work._transaction(write=True) as db:
            role = self._role(db, plan.pair.implementation.canonical_name, plan.root.issue)
            if not role or not role["active"] or role["plan"] != plan.plan_id or self._get(db, plan.plan_id) != plan:
                raise FamilyBlocked("Closure belongs to a superseded submission")
            db.execute("INSERT OR IGNORE INTO managed_publication_closures VALUES(?,?,'held')", (plan.plan_id, revision))

    def begin_management_request(self, repository: str, root: int, request_id: str, groups: tuple[tuple[int, ...], ...] | None, expected_plan_id: str | None, *, recover_tracking_parent: bool = False) -> None:
        """Record a new request before any pre-plan operation can defer."""
        _number(root)
        if not request_id.strip():
            raise FamilyBlocked("A submitted family requires an explicit stable request identity")
        normalized = sorted(tuple(sorted(group)) for group in groups) if groups is not None else None
        fields = (_repo_name(repository), root, normalized, expected_plan_id)
        scope = _encoded((*fields, "recover-tracking-parent") if recover_tracking_parent else fields)
        with self.work._transaction(write=True) as db:
            row = db.execute("SELECT scope FROM managed_family_management_requests WHERE request=?", (request_id,)).fetchone()
            if db.execute("SELECT 1 FROM managed_family_plans WHERE request=?", (request_id,)).fetchone():
                if (recover_tracking_parent or (row and len(json.loads(row["scope"])) == 5)) and (not row or row["scope"] != scope):
                    raise FamilyBlocked("The management recovery request already identifies different work")
                return
            if row is not None:
                if row["scope"] != scope:
                    raise FamilyBlocked("The management submission request already identifies different work")
                raise FamilyDeferred("No original Issue snapshot was accepted for this management request. If the original attempt did not complete, submit with a new request ID")
            db.execute("INSERT INTO managed_family_management_requests VALUES(?,?)", (request_id, scope))

    def request(self, request_id: str) -> tuple[FamilyPlan, str | None] | None:
        with self.work._transaction() as db:
            row = db.execute("SELECT * FROM managed_family_plans WHERE request=?", (request_id,)).fetchone()
            return (_load(row), row["previous"]) if row else None

    def require_current(self, plan: FamilyPlan) -> None:
        if self.by_root(plan.pair.implementation.canonical_name, plan.root.issue) != plan:
            raise FamilyBlocked("This submitted family generation is no longer current")

    @staticmethod
    def _require_available(db: sqlite3.Connection, state: WorkState, pair: ResolvedSpecificationPair, *, tracking_root: bool) -> None:
        if state.hold or state.reservation or state.adopted or state.terminal:
            raise FamilyBlocked(f"Issue #{state.issue_number} already has independent ordered work")
        if tracking_root and state.generation:
            # register-successor reserves generation one before the family is submitted.
            # Only that untouched identity can coordinate children without a root contract.
            edge = db.execute(
                """SELECT 1 FROM work_successors s JOIN work w USING(repo,issue)
                   JOIN work_issue_identities i USING(repo,issue)
                   JOIN terminal t ON t.repo=s.repo AND t.issue=s.prior AND t.request=s.prior_request
                   JOIN initial_specification_withdrawals a ON a.request=t.request
                   WHERE s.repo=? AND s.issue=? AND s.native_id=i.native_id AND s.pair_json=w.pair_json
                   AND s.pair_json=? AND t.kind='cancelled'""",
                (state.repository, state.issue_number, _encoded(asdict(pair))),
            ).fetchone()
            if state.generation != 1 or not edge:
                raise FamilyBlocked(f"Issue #{state.issue_number} already has independent ordered work")

    def _change_allowed(self, db: sqlite3.Connection, plan: FamilyPlan, previous: FamilyPlan | None, *, recover_tracking_parent: bool = False) -> None:
        repo, root = plan.pair.implementation.canonical_name.casefold(), plan.root.issue
        if previous:
            if previous.pair != plan.pair or previous.root.native_id != plan.root.native_id or (previous.tracking != plan.tracking and not recover_tracking_parent):
                raise FamilyBlocked("A revision cannot replace the recorded repository pair, root identity or tracking role")
            for old in (previous.root, *previous.children):
                state = self.work._work(db, repo, old.issue)
                if state.hold or state.reservation or (state.adopted and not state.terminal):
                    raise FamilyBlocked(f"Resolve active specification or product work for #{old.issue} before revising its family")
                if state.terminal and old.issue in plan.member_numbers and replace(plan.member(old.issue), submission=None) != replace(old, submission=None):
                    raise FamilyBlocked("A family revision cannot reinterpret an already terminal member")
        for group in plan.groups:
            terminals = [self.work._work(db, repo, n).terminal is not None for n in group]
            if any(terminals) and not all(terminals):
                raise FamilyBlocked("An already terminal work Issue cannot share a new specification publication with open work")
        for member in (plan.root, *plan.children):
            op = self._role(db, repo, member.issue)
            if op and op["root"] != root:
                raise FamilyBlocked(f"Issue #{member.issue} already belongs to another submitted family")
            state = self.work._work(db, repo, member.issue)
            if op and not op["active"] and replace(self._get(db, op["plan"]).member(member.issue), submission=None) != replace(member, submission=None):
                raise FamilyBlocked("A revised family cannot silently repurpose a removed work identity")
            if not op:
                self._require_available(db, state, plan.pair, tracking_root=plan.tracking and member.issue == root)

    def accept(self, plan: FamilyPlan, pairs: SpecificationPairStore, previous: str | None, *, recover_tracking_parent: bool = False) -> FamilyPlan:
        repo = plan.pair.implementation.canonical_name.casefold()
        with self.work._transaction(write=True) as db:
            existing = db.execute("SELECT * FROM managed_family_plans WHERE request=?", (plan.request_id,)).fetchone()
            if existing:
                if _load(existing) != plan or existing["previous"] != previous:
                    raise FamilyBlocked("The submission request has already identified a different family")
                active = self._role(db, repo, plan.root.issue)
                if not active or active["plan"] != plan.plan_id:
                    raise FamilyBlocked("A later family revision superseded this request")
                return plan
            current = self._role(db, repo, plan.root.issue)
            current_id = current["plan"] if current and current["active"] else None
            if current_id != previous:
                raise FamilyBlocked("A new submission or revision requires the exact current family generation")
            if current_id:
                closure = db.execute("SELECT revision FROM managed_publication_closures WHERE plan=?", (current_id,)).fetchone()
                if closure and (not plan.root.submission or datetime.fromisoformat(plan.root.submission.source_identity.rpartition(":updated-at=")[2]) <= datetime.fromisoformat(closure[0])):
                    raise FamilyBlocked("The new request predates root closure")
            prior = self._get(db, current_id) if current_id else None
            if recover_tracking_parent:
                from .tracking_recovery import require_unstarted

                require_unstarted(db, prior, plan)
            self._change_allowed(db, plan, prior, recover_tracking_parent=recover_tracking_parent)
            if recover_tracking_parent:
                # Retire only the proven empty placeholder. Keep the native identity,
                # pair binding, previous request, plan and attempt for audit.
                db.execute("DELETE FROM work WHERE repo=? AND issue=?", (repo, plan.root.issue))
            if pairs.path.resolve() != self.work.path.resolve():
                db.execute("ATTACH DATABASE ? AS family_pairs", (str(pairs.path),))
            pair_json = _encoded(asdict(plan.pair))
            db.execute("INSERT INTO managed_family_plans VALUES(?,?,?,?,?,?)", (plan.plan_id, repo, plan.root.issue, plan.request_id, previous, _snapshot(plan)))
            db.execute("UPDATE managed_family_roles SET active=0 WHERE repo=? AND root=?", (repo, plan.root.issue))
            for member in (plan.root, *plan.children):
                self.work._identify_issue(db, repo, member.issue, member.native_id)
                db.execute("INSERT INTO managed_family_roles VALUES(?,?,?,?,1) ON CONFLICT(repo,issue) DO UPDATE SET active=1,plan=excluded.plan", (repo, member.issue, plan.root.issue, plan.plan_id))
                if plan.tracking and member == plan.root:
                    continue
                if pairs.bind_in_transaction(db, member.issue, plan.request_id, plan.pair) != plan.pair:
                    raise FamilyBlocked("A submitted member's fixed repository pair conflicts with the requested group")
                row = db.execute("SELECT pair_json FROM work WHERE repo=? AND issue=?", (repo, member.issue)).fetchone()
                if row and row["pair_json"] != pair_json:
                    raise FamilyBlocked("An ordered work identity belongs to a different repository pair")
                db.execute("INSERT OR IGNORE INTO work(repo,issue,generation,pair_json) VALUES(?,?,1,?)", (repo, member.issue, pair_json))
            for group in plan.groups:
                db.execute("INSERT INTO managed_family_groups VALUES(?,?,?,?)", (repo, plan.group_attempt(group), plan.plan_id, _encoded(group)))
            return plan

    @classmethod
    def check_registration(cls, db: sqlite3.Connection, pair: ResolvedSpecificationPair, members: tuple[int, ...], attempt: str, binding: WorkflowPrBinding | None = None, *, amendment: OperatorAmendment | None = None) -> None:
        """Order the formal publication claim against the same local family revision as its reviewed inputs."""
        managed_attempt = attempt.startswith(MANAGED_FAMILY_ATTEMPT_PREFIX)
        managed_publication = attempt.startswith(MANAGED_PUBLICATION_PREFIXES)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_family_roles'").fetchone():
            if managed_publication:
                raise FamilyBlocked("The managed specification publication has no family authority")
            return
        repo = pair.implementation.canonical_name.casefold()
        roles = [cls._role(db, repo, n) for n in members]
        if not any(roles) and not managed_publication:
            return
        if not all(r and r["active"] for r in roles) or len({r["plan"] for r in roles if r}) != 1:
            raise FamilyBlocked("This publication combines missing, retired or different submitted family members")
        assert roles[0] is not None
        plan = cls._get(db, roles[0]["plan"])
        row = db.execute("SELECT * FROM managed_family_groups WHERE repo=? AND attempt=?", (repo, attempt)).fetchone()
        operator = attempt.startswith("operator-amendment-")
        if operator and (len(members) != 1 or members[0] not in plan.member_numbers):
            raise FamilyBlocked("Operator amendments require one submitted implementation member")
        if amendment is not None:
            issue = amendment.revision.issue_number
            root = cls._role(db, repo, plan.root.issue)
            current = WorkStateStore._work(db, repo, issue)
            if not operator or attempt != amendment.attempt or plan != amendment.plan or members != (issue,):
                raise FamilyBlocked("Amendment does not match the approved family and member")
            if not root or not root["active"] or root["plan"] != plan.plan_id or WorkStateStore._known_issue_id(db, (repo, issue)) != plan.member(issue).native_id:
                raise FamilyBlocked("Amendment family or native Issue ownership changed")
            if current.adopted != amendment.revision or amendment.revision.pair != pair or current.generation != amendment.generation + (1 if current.hold else 0):
                raise FamilyBlocked("Amendment baseline or generation changed")
            prior = WorkStateStore._get_spec(db, amendment.revision.adoption_id)
            source = db.execute("SELECT plan,members FROM managed_family_groups WHERE repo=? AND attempt=?", (repo, prior.binding.publication_attempt)).fetchone()
            if not source or source["plan"] != plan.plan_id or tuple(json.loads(source["members"])) != prior.binding.members or issue not in prior.binding.members or prior.state != "adopted" or prior.pair != pair or prior.result_sha != amendment.revision.commit:
                raise FamilyBlocked("Adopted specification does not belong to the current submission")
        elif operator:
            # A role or an attempt name alone cannot create a partial-group claim.
            if not row or not WorkStateStore._prior_intent(db, pair, attempt):
                raise FamilyBlocked("Missing operator amendment registration")
        if plan.pair != pair or (not operator and members not in plan.groups):
            raise FamilyBlocked("The product repository pair or specification group differs from the submitted family")
        if binding is not None and (len(members) > 1 or binding.family_issue is not None or binding.member_family_issues):
            if not plan.tracking or binding.family_issue != plan.root.issue or binding.member_family_issues != tuple((n, plan.root.issue) for n in members):
                raise FamilyBlocked("The registered specification role identifies another tracking parent")
        if binding is None and managed_publication and db.execute("SELECT 1 FROM managed_publication_closures WHERE plan=?", (plan.plan_id,)).fetchone():
            raise FamilyBlocked("The closed submission cannot register new publication work")
        if row:
            if row["plan"] != plan.plan_id or tuple(json.loads(row["members"])) != members:
                raise FamilyBlocked("The publication attempt belongs to another family revision or group")
        elif managed_attempt or not all(WorkStateStore._work(db, repo, n).adopted for n in members):
            raise FamilyBlocked("Initial specification publication requires the registered family group attempt")
        else:
            # Record the ordered selection without changing the original partition.
            db.execute("INSERT INTO managed_family_groups VALUES(?,?,?,?)", (repo, attempt, plan.plan_id, _encoded(members)))


@dataclass(frozen=True)
class _Issue:
    number: int
    native_id: int
    body: str
    updated_at: str
    title: str | None
    state: str
    dependencies: tuple[int, ...]

    review_ready: bool = field(default=False, compare=False)

    @property
    def declaration_status(self) -> BlockedByDeclarationStatus:
        return parse_blocked_by_declaration(self.body, parse_parent_declaration(self.body).status).status


@dataclass(frozen=True, order=True)
class _DependencyChange:
    # Sort all removals before additions so reversing an edge never creates a transient cycle.
    add: bool
    child: int
    prerequisite: int


@dataclass(frozen=True)
class _FamilyObservation:
    issues: tuple[_Issue, ...]
    incoming: dict[int, frozenset[int]]
    missing_parents: tuple[int, ...] = ()

    @property
    def changes(self) -> tuple[_DependencyChange, ...]:
        changes: list[_DependencyChange] = []
        for child in self.issues[1:]:
            if child.declaration_status is BlockedByDeclarationStatus.SUPPORTED:
                desired = set(child.dependencies)
                changes.extend(_DependencyChange(target in desired, child.number, target) for target in self.incoming[child.number] ^ desired)
        return tuple(sorted(changes))


def declared_children(body: str) -> tuple[int, ...]:
    """Only an explicit direct checklist names members outside native links."""
    body = issue_author_text(body)
    if "children" not in body.casefold():
        return ()
    children: list[int] = []
    found = active = False
    for _, line in authored_markdown_lines(body):
        line = line.strip()
        if re.fullmatch(r"##\s+children", line, re.IGNORECASE):
            if found:
                raise FamilyBlocked("Multiple Children sections make the submitted family ambiguous")
            found = active = True
        elif re.match(r"#{1,2}\s", line):
            active = False
        elif active and line:
            match = re.fullmatch(r"[-*+]\s+(?:\[[ xX]\]\s+)?#([1-9][0-9]*)(?:\s+(?!.*#[0-9]).*)?", line)
            if not match or int(match[1]) in children:
                raise FamilyBlocked("Each Children entry must name one unique same-repository Issue")
            children.append(int(match[1]))
    if found and not children:
        raise FamilyBlocked("A Children section needs explicit direct members")
    return tuple(sorted(children))


def _submission_scope(issues: tuple[_Issue, ...]) -> tuple[tuple[int, int, str, tuple[int, ...], BlockedByDeclarationStatus, ObjectiveExtraction], ...]:
    """An omitted declaration and explicit consent to manage the same set are distinct."""
    return tuple((item.number, item.native_id, item.state, item.dependencies, item.declaration_status, extract_objective(item.body)) for item in issues)


def _number(value: object) -> int:
    if type(value) is not int or value < 1:
        raise FamilyDeferred("A positive native Issue identity is unavailable")
    return value


def _repo_name(name: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", name) or any(part in {".", ".."} for part in name.split("/")):
        raise FamilyBlocked("An explicit repository in owner/name form is required")
    return name.casefold()


def _link(repo: str, raw: Any) -> tuple[int, int]:
    if not isinstance(raw, Mapping):
        raise FamilyDeferred("The native Issue relationship is unreadable")
    if "pull_request" in raw:
        raise FamilyBlocked("A pull request cannot be a submitted family member or prerequisite")
    n, native_id = _number(raw.get("number")), _number(raw.get("id"))
    api_repo = f"https://api.github.com/repos/{repo}".casefold()
    url = raw.get("url")
    if not isinstance(url, str) or not url:
        raise FamilyDeferred("A native Issue or dependency is missing its repository-qualified URL")
    if url.casefold() != f"{api_repo}/issues/{n}" or ("repository_url" in raw and str(raw["repository_url"]).casefold() != api_repo):
        raise FamilyBlocked(f"The native member or prerequisite #{n} belongs to a different repository or Issue")
    return n, native_id


def _links(repo: str, rows: Any) -> dict[int, int]:
    if not isinstance(rows, list):
        raise FamilyDeferred("A complete native Issue relationship list is unavailable")
    items = [_link(repo, row) for row in rows]
    result = dict(items)
    if len(result) != len(items) or len(set(result.values())) != len(items):
        raise FamilyBlocked("The native family graph contains duplicate Issue identities")
    return result


class ManagedFamilyAuthority:
    def __init__(self, github: GitHubClient, *, store: ManagedFamilyStore | None = None, pairs: SpecificationPairStore | None = None, anchors_for: Callable[[str], ObjectiveAnchorStore] = ObjectiveAnchorStore) -> None:
        self.github = github
        self.store = store or ManagedFamilyStore()
        self.pairs = pairs or SpecificationPairStore()
        self.anchors_for = anchors_for

    def _pair(self, repository: str, pair: ResolvedSpecificationPair) -> None:
        p, s = pair.implementation, pair.specification
        if _repo_name(repository) != _repo_name(p.canonical_name) or _repo_name(p.canonical_name) == _repo_name(s.canonical_name) or _number(p.repository_id) == _number(s.repository_id):
            raise FamilyBlocked("A submitted family must use the fixed distinct implementation and specification repositories")
        for identity in (p, s):
            repo = identity.canonical_name
            owner, name = repo.split("/")
            with workflow_repository_read_client(self.github, repo) as github:
                api = github.api_for(repo, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
                native = api.repos.get(owner, name)
                name_on_github = native.get("full_name")
                if not isinstance(name_on_github, str) or not name_on_github:
                    raise FamilyDeferred("A native repository identity is unavailable")
                if _number(native.get("id")) != identity.repository_id or name_on_github.casefold() != repo.casefold():
                    raise FamilyBlocked("The current repository differs from the submitted pair")
                ref = api.git.get_ref(owner, name, "heads/" + identity.target_branch)
                obj = ref.get("object") or {}
                if not identity.target_branch or not isinstance(ref.get("ref"), str) or obj.get("type") != "commit" or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", str(obj.get("sha", ""))):
                    raise FamilyDeferred("The admitted target branch has no current native commit")
                if ref["ref"] != "refs/heads/" + identity.target_branch:
                    raise FamilyBlocked("The native target branch differs from the admitted repository pair")

    def _read(self, repo: str, root: int, publication: FamilyPlan | None = None, *, declared_members: tuple[int, ...] = ()) -> _FamilyObservation:
        root_snapshot = None
        if publication:
            root_snapshot = self.github.get_issue_dispatch_snapshot_strict(repo, root, fresh=True)
            if _link(repo, root_snapshot) != (root, publication.root.native_id):
                raise FamilyBlocked("Publication root identity changed")
            if root_snapshot.get("state") == "closed":
                self.store.fence_closed_root(publication, root_snapshot["updated_at"])
                raise FamilyBlocked("The submitted root closed before publication")
        members = _links(repo, self.github.get_direct_sub_issues_strict(repo, root, fresh=True))
        native_count = len(members)
        if declared_members and not members.keys() <= set(declared_members):
            raise FamilyBlocked("Native children outside the submitted Children list")
        missing = tuple(n for n in declared_members if n not in members)
        snapshots = {}
        if root_snapshot is not None:
            snapshots[root] = root_snapshot
        for number in missing:
            snapshots[number] = self.github.get_issue_dispatch_snapshot_strict(repo, number, fresh=True)
            _, members[number] = _link(repo, snapshots[number])
        if root in members:
            raise FamilyBlocked("A tracking parent cannot be its own direct child")
        known_ids: dict[int, int] = {}
        issues = []
        evidence: dict[int, IssueEvidence] = {}
        incoming: dict[int, frozenset[int]] = {}
        for number in (root, *sorted(members)):
            raw = snapshots[number] if number in snapshots else self.github.get_issue_dispatch_snapshot_strict(repo, number, fresh=True)
            n, issue_id = _link(repo, raw)
            if n != number or issue_id in known_ids.values() or (number in members and members[number] != issue_id):
                raise FamilyBlocked("A native member has conflicting Issue numbers or stable IDs")
            known_ids[n] = issue_id
            body, updated = raw.get("body"), raw.get("updated_at")
            if not isinstance(body, str) or not isinstance(updated, str) or not updated or raw.get("state") not in {"open", "closed"}:
                raise FamilyDeferred(f"Current Issue text, revision or state is unavailable for #{n}")
            parent = self.github.get_parent_issue_details_strict(repo, n, fresh=True)
            parent_declaration = parse_parent_declaration(body)
            if parent_declaration.status is ParentDeclarationStatus.INVALID:
                raise FamilyBlocked(parent_declaration.reason or f"Malformed parent declaration for #{n}")
            if n == root:
                if parent is not None or parent_declaration.parent_number is not None:
                    raise FamilyBlocked("Submit the native tracking parent of this child")
                if declared_members and declared_children(body) != declared_members:
                    raise FamilyDeferred("The submitted Children list changed")
                summary = raw.get("sub_issues_summary")
                if isinstance(summary, Mapping) and _count(summary.get("total")) != native_count:
                    raise FamilyDeferred("Declared native child count differs from the observed direct list")
            else:
                if declared_members and parent_declaration.parent_number != root:
                    raise FamilyBlocked(f"Declared child #{n} must identify Parent-Issue: #{root}")
                if n in missing and parent is not None:
                    raise DependencySyncPending(f"Child #{n} already has a parent outside the observed child list")
                if n not in missing and parent is None:
                    raise FamilyDeferred(f"Direct child #{n} has no reciprocal native parent observation")
                if (parent is not None and _link(repo, parent) != (root, known_ids[root])) or parent_declaration.parent_number not in (None, root):
                    raise FamilyBlocked(f"Child #{n} identifies a different native or declared tracking parent")
                if _links(repo, self.github.get_direct_sub_issues_strict(repo, n, fresh=True)):
                    raise FamilyBlocked("A tracking member cannot also be an implementation child")
            native = _links(repo, self.github.get_blocked_by_strict(repo, n, fresh=True))
            declared = parse_blocked_by_declaration(body, parent_declaration.status, standalone=n == root)
            if declared.status is BlockedByDeclarationStatus.INVALID:
                raise FamilyBlocked(declared.reason or f"Malformed prerequisites for #{n}")
            if n == root and (native or declared.dependencies):
                raise FamilyBlocked("A submitted root has no sibling prerequisites")
            for target in sorted(set(native) | set(declared.dependencies or ())):
                if target not in members:
                    if target not in native and target != root:
                        # An unreadable edge target is not proof of an unrelated work.
                        target_raw = self.github.get_issue_dispatch_snapshot_strict(repo, target, fresh=True)
                        target_number, _ = _link(repo, target_raw)
                        if target_number != target:
                            raise FamilyDeferred("An external prerequisite could not be identified")
                    raise FamilyBlocked(f"Prerequisite #{target} is outside the submitted direct implementation family")
                if target in native and native[target] != members[target]:
                    raise FamilyBlocked("The prerequisite has a conflicting native Issue identity")
            deps = tuple(sorted(declared.dependencies if declared.dependencies is not None else native))
            if n != root:
                incoming[n] = frozenset(native)
                evidence[n] = IssueEvidence(n, repo, IssueType.ISSUE, IssueState.CLOSED if raw["state"] == "closed" else IssueState.OPEN, root, body, incoming[n])
            title = raw.get("title")
            labels = raw.get("labels")
            review_ready = isinstance(labels, list) and any((item.get("name") if isinstance(item, dict) else item) == "review-ready" for item in labels)
            issues.append(_Issue(n, issue_id, body, updated, title if isinstance(title, str) else None, raw["state"], deps, review_ready))
        graph = evaluate_family_graph(evidence, root, repo)
        for result in graph.results.values():
            if result.is_valid_graph is GraphValidity.INVALID:
                raise FamilyBlocked(result.reason or "The submitted prerequisite graph is invalid")
            if result.is_valid_graph is not GraphValidity.VALID or result.desired_dependencies is None:
                raise FamilyDeferred(result.reason or "The submitted prerequisite graph is unresolved")
        return _FamilyObservation(tuple(issues), incoming, missing)

    def observe_submission(self, repo: str, root: int, publication: FamilyPlan | None = None, *, declared_members: tuple[int, ...] = ()) -> _FamilyObservation:
        """Validate the entire desired graph and require stable native evidence, including the delta."""
        first = self._read(repo, root, publication, declared_members=declared_members)
        if first != self._read(repo, root, publication, declared_members=declared_members):
            raise DependencySyncPending("The native family or a submitted revision changed during observation")
        return first

    def _stable_issues(self, repo: str, root: int, publication: FamilyPlan | None = None) -> tuple[_Issue, ...]:
        observation = self.observe_submission(repo, root, publication)
        if observation.changes:
            raise DependencySyncPending("The declared and native prerequisite graph must be reconciled")
        return observation.issues

    def reconcile_submission(
        self,
        repo: str,
        retained: tuple[_Issue, ...],
        pair: ResolvedSpecificationPair,
        request: str,
        verify_submission: Callable[[tuple[_Issue, ...]], None],
    ) -> None:
        """Only a pinned native owner event can authorize pre-plan sibling writes."""
        root = retained[0].number
        path = lock_path(repo.casefold(), self.store.work.path, "family-dependencies", str(root))
        ensure_lock_directory(path)
        with file_lock(path, reentrant=False):
            self._pair(repo, pair)
            self._pairs(pair, tuple(member.number for member in retained[1:]), request, required=False)
            declared = declared_children(retained[0].body)
            current = self.observe_submission(repo, root, declared_members=declared)
            if _submission_scope(current.issues) != _submission_scope(retained):
                raise FamilyDeferred("The submitted family or dependency declarations changed before synchronization")
            members = {item.number: item for item in current.issues}
            for member in current.issues:
                self._require_unmanaged(repo, member, root, pair)
            verify_submission(current.issues)
            if current.missing_parents:
                for number in current.missing_parents:
                    child = members[number]
                    live = self.github.get_issue_dispatch_snapshot_strict(repo, number, fresh=True)
                    if _link(repo, live) != (number, child.native_id) or live.get("updated_at") != child.updated_at or live.get("body") != child.body or live.get("state") != "open":
                        raise DependencySyncPending(f"Child #{number} changed before linking")
                    if self.github.get_parent_issue_details_strict(repo, number, fresh=True) is not None or _links(repo, self.github.get_direct_sub_issues_strict(repo, number, fresh=True)):
                        raise DependencySyncPending(f"Child #{number} is no longer unattached")
                    self._require_unmanaged(repo, child, root, pair)
                    self._require_unmanaged(repo, members[root], root, pair)
                    verify_submission((members[root], child))
                    self.github.add_sub_issue_strict(repo, root, number, child.native_id)
                    parent = self.github.get_parent_issue_details_strict(repo, number, fresh=True)
                    if parent is None or _link(repo, parent) != (root, members[root].native_id):
                        raise DependencySyncPending(f"The parent of #{number} was not confirmed")
                current = self.observe_submission(repo, root)
                if _submission_scope(current.issues) != _submission_scope(retained):
                    raise DependencySyncPending("The full submitted family was not confirmed after linking")
                verify_submission(current.issues)
                members = {item.number: item for item in current.issues}
            expected = {number: set(edges) for number, edges in current.incoming.items()}
            for change in current.changes:
                # Recheck the two endpoints and owner at the write boundary. The two full
                # graph checks surround the batch rather than scanning every sibling per edge.
                child, target = members[change.child], members[change.prerequisite]
                endpoints = tuple(self._live_endpoint(repo, item, members[root]) for item in (child, target))
                actual = _links(repo, self.github.get_blocked_by_strict(repo, child.number, fresh=True))
                edges = expected[child.number]
                if actual != {number: members[number].native_id for number in edges}:
                    raise DependencySyncPending(f"Incoming dependencies for #{child.number} changed during synchronization")
                for item in (members[root], *endpoints):
                    self._require_unmanaged(repo, item, root, pair)
                verify_submission((members[root], *endpoints))
                self.github.mutate_blocked_by_strict(repo, child.number, target.native_id, add=change.add)
                if change.add:
                    edges.add(target.number)
                else:
                    edges.remove(target.number)
            # submit() requires a fresh, stable, exact readback before it can accept a plan.

    def _require_unmanaged(self, repo: str, member: _Issue, root: int, pair: ResolvedSpecificationPair) -> None:
        if self.store.for_issue(repo, member.number) is not None:
            raise FamilyDeferred("An accepted family already owns this Issue")
        if self.store.work.known_issue_id(repo, member.number) not in (None, member.native_id):
            raise FamilyBlocked(f"Conflicting native Issue identity for #{member.number}")
        with self.store.work._transaction() as db:
            self.store._require_available(db, self.store.work._work(db, repo, member.number), pair, tracking_root=member.number == root)
        if self.store.work.ordered_pair(repo, member.number) not in (None, pair):
            raise FamilyBlocked(f"Conflicting ordered repository pair for #{member.number}")

    def _live_endpoint(self, repo: str, member: _Issue, root: _Issue) -> _Issue:
        raw = self.github.get_issue_dispatch_snapshot_strict(repo, member.number, fresh=True)
        parent = self.github.get_parent_issue_details_strict(repo, member.number, fresh=True)
        if _link(repo, raw) != (member.number, member.native_id) or _link(repo, parent) != (root.number, root.native_id):
            raise FamilyDeferred("An Issue or its tracking parent changed during dependency synchronization")
        if raw.get("state") != "open" or raw.get("body") != member.body or not raw.get("updated_at"):
            raise DependencySyncPending(f"Member #{member.number} changed during dependency synchronization")
        return replace(member, updated_at=raw["updated_at"])

    def _members(self, repo: str, issues: tuple[_Issue, ...], *, capture_request: str | None) -> tuple[FamilyMember, ...]:
        anchors = self.anchors_for(repo)
        result = []
        for raw in issues:
            if extract_objective(raw.body).status != "PRESENT":
                raise FamilyBlocked(f"Issue #{raw.number} requires a single fixed Objective")
            known = self.store.work.known_issue_id(repo, raw.number)
            if known not in (None, raw.native_id):
                raise FamilyBlocked(f"The ordered identity for #{raw.number} differs from the native Issue")
        if capture_request is not None:
            for raw in issues:
                if not raw.title or not raw.title.strip():
                    raise FamilyDeferred(f"Original submitted Issue title is missing for {repo}#{raw.number}")
        for raw in issues:
            submission = None
            if capture_request is not None:
                source = submission_source_identity({"id": raw.native_id, "updated_at": raw.updated_at}, f"managed-family-submission:{capture_request}")
                body = issue_author_text(raw.body)
                anchors.capture_submission(raw.number, body, source)
                assert raw.title is not None
                submission = SubmittedIssueText(repo, raw.number, raw.native_id, source, raw.title, body)
            anchor = anchors.require_confirmed_submission(raw.number, raw.body)
            if not anchor.original_text or anchor.current.text != anchor.original_text or submitted_native_issue_id(anchor.source_identity) not in (None, raw.native_id):
                raise FamilyBlocked(f"Current Objective or native Issue identity differs from the submitted one for #{raw.number}")
            result.append(FamilyMember(raw.number, raw.native_id, anchor.original_text, anchor.source_identity, raw.dependencies, submission))
        return tuple(result)

    def _pairs(self, pair: ResolvedSpecificationPair, numbers: tuple[int, ...], request: str, *, required: bool) -> None:
        repo = pair.implementation
        for n in numbers:
            existing = self.pairs.read(repo.canonical_name, n, request, repo.repository_id)
            if required and not existing:
                raise FamilyDeferred(f"The recorded repository pair for #{n} is unavailable")
            if existing and existing != pair:
                raise FamilyBlocked(f"Child #{n} already belongs to a different specification pair")

    def submit(
        self,
        repository: str,
        root: int,
        request_id: str,
        *,
        pair: ResolvedSpecificationPair,
        groups: Sequence[Sequence[int]] | None = None,
        expected_plan_id: str | None = None,
        capture_submission: bool = False,
        recover_tracking_parent: bool = False,
        submission_graph: tuple[_Issue, ...] | None = None,
        verify_submission: Callable[[tuple[_Issue, ...]], None] | None = None,
    ) -> FamilyPlan:
        """Accept one operator or authenticated intake request; a rescan never replaces the intended set."""
        _number(root)
        if not request_id.strip():
            raise FamilyBlocked("A submitted family requires an explicit stable request identity")
        try:
            known_request = self.store.request(request_id)
            if known_request:
                known, previous = known_request
                if (_repo_name(repository), root, pair, known.groups if groups is None else _partition(known.member_numbers, groups), expected_plan_id) != (known.pair.implementation.canonical_name.casefold(), known.root.issue, known.pair, known.groups, previous):
                    raise FamilyBlocked("The submission request already identifies different work")
                self.store.require_current(known)
                return known
            previous_plan = self.store.by_root(repository, root)
            if (previous_plan.plan_id if previous_plan else None) != expected_plan_id:
                raise FamilyBlocked("Revising the submitted family requires the exact previous plan ID")
            if previous_plan and previous_plan.pair != pair:
                raise FamilyBlocked("A revision must use the recorded pair of the existing family")
            self._pair(repository, pair)
            repo = pair.implementation.canonical_name
            issues = self._stable_issues(repo, root)
            if recover_tracking_parent:
                from .tracking_recovery import verify_recovery

                if not previous_plan or not capture_submission or submission_graph is not None:
                    raise FamilyBlocked("Recovery requires a recorded management target and fresh submission")
                self._pairs(pair, (root,), previous_plan.request_id, required=True)
                verify_recovery(self.github, previous_plan, issues)
                if self._stable_issues(repo, root) != issues:
                    raise FamilyDeferred("Tracking family changed during recovery")
            if previous_plan and (closed := self.store.closed_revision(previous_plan)):
                if issues[0].state != "open" or datetime.fromisoformat(issues[0].updated_at) <= datetime.fromisoformat(closed) or not capture_submission:
                    raise FamilyBlocked("A closed plan requires a fresh open submission")
            if submission_graph is not None and _submission_scope(issues) != _submission_scope(submission_graph):
                raise FamilyDeferred("The submitted native graph changed before admission")
            if verify_submission is not None:
                verify_submission(issues)
            already_intended = {previous_plan.root.issue, *previous_plan.member_numbers} if previous_plan else set()
            for raw in issues:
                if raw.number not in already_intended and raw.state != "open":
                    raise FamilyBlocked(f"A newly submitted Issue must be open: #{raw.number}")
            selected = tuple(m.number for m in issues[1:]) or (root,)
            self._pairs(pair, selected, request_id, required=False)
            if previous_plan and groups is None:
                done = tuple(n for n in selected if self.store.work.work(repo, n).terminal is not None)
                pending = tuple(n for n in selected if n not in done)
                groups = tuple((n,) for n in done) + ((pending,) if pending else ())
            partition = _partition(selected, groups)
            members = self._members(repo, submission_graph if submission_graph is not None else issues, capture_request=request_id if capture_submission else None)
            if previous_plan:
                members = tuple(replace(member, submission=previous_plan.member(member.issue).submission) if member.issue in already_intended and self.store.work.work(repo, member.issue).terminal else member for member in members)
            draft = FamilyPlan("", pair, members[0], members[1:], partition, request_id)
            plan = FamilyPlan(_digest(draft, expected_plan_id), pair, draft.root, draft.children, draft.groups, request_id)
            return self.store.accept(plan, self.pairs, expected_plan_id, recover_tracking_parent=recover_tracking_parent)
        except (FamilyBlocked, FamilyDeferred):
            raise
        except (ObjectiveEvidenceConflict, WorkConflict) as exc:
            raise FamilyBlocked(str(exc)) from exc
        except Exception as exc:
            raise FamilyDeferred(f"Submitted family evidence is unavailable: {exc}") from exc

    def verify(self, plan: FamilyPlan, *, publishing: bool = False, before_publication: tuple[_Issue, ...] | None = None) -> tuple[_Issue, ...]:
        """Re-observe native roles, direct relations, fixed Objectives and the current accepted revision."""
        try:
            self.store.require_current(plan)
            repo = plan.pair.implementation.canonical_name
            self._pair(repo, plan.pair)
            self._pairs(plan.pair, plan.member_numbers, plan.request_id, required=True)
            if before_publication is None:
                if publishing and self.store.closed_revision(plan):
                    raise FamilyBlocked("Publication authority ended on closure")
                issues = self._stable_issues(repo, plan.root.issue, plan if publishing else None)
            else:
                # The immediately preceding review read already verified stable native
                # relationships. Complete the pair across publication, including edges
                # that can change without changing an Issue's updated_at.
                current = self._read(repo, plan.root.issue)
                if current.changes or current.issues != before_publication:
                    raise FamilyBlocked("The submitted family changed during review publication")
                issues = current.issues
            members = self._members(repo, issues, capture_request=None)
            if members != tuple(replace(member, submission=None) for member in (plan.root, *plan.children)):
                raise FamilyBlocked("Native membership, fixed Objectives or direct prerequisites differ from the submitted family")
            self.store.require_current(plan)
            return issues
        except (FamilyBlocked, FamilyDeferred):
            raise
        except (ObjectiveEvidenceConflict, WorkConflict) as exc:
            raise FamilyBlocked(str(exc)) from exc
        except Exception as exc:
            raise FamilyDeferred(f"Current family evidence is unavailable: {exc}") from exc


def _count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise FamilyDeferred("The native child count is unavailable")
    return value
