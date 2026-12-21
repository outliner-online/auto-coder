"""Admit post-activation native Issue submissions into the specification PR lifecycle."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from .github_request_governor import GitHubRequestDeferred
from .managed_family import DependencySyncPending, FamilyBlocked, FamilyDeferred, _Issue, _link, _submission_scope, declared_children
from .managed_family_admission import FamilyAdmission, FamilyRoutingPass, managed_family_gate, routing_family_gate
from .managed_specification_workflow import ManagedSpecificationWorkflow
from .objective_evidence import extract_objective
from .security_utils import redact_string
from .specification_candidate_assessment import submitted_text_exceeds_prompt_budget
from .specification_work_state import WorkStateStore

LIFECYCLE_EVENTS = frozenset({"closed", "reopened"})
SUBMISSION_LABELS = frozenset({"implementation-ready", "review-ready"})
SUBMIT_AGAIN = "Submit the fixed Objective with management submit-work or apply a submission label as the Issue owner"
NON_HUMAN_DENIAL = "A positively identified non-human Issue author cannot submit native work"
DENIAL_FRESHNESS = timedelta(minutes=5)


def _request_id(repository: str, event: str) -> str:
    digest = hashlib.sha256(f"{repository.casefold()}:{event}".encode()).hexdigest()
    return f"native-issue-submission:{digest}"


class _NonHumanSubmission(FamilyBlocked):
    """Complete native evidence denies this automatic submission."""


def _bot_evidence(repository: str, snapshot: object) -> str | None:
    """Bind a denial only to complete native Bot identity and source revision."""
    if not isinstance(snapshot, dict) or snapshot.get("state") != "open":
        return None
    try:
        number, native_id = _link(repository, snapshot)
        updated = _time(snapshot.get("updated_at"))
        created = _time(snapshot.get("created_at"))
    except (FamilyBlocked, FamilyDeferred):
        return None
    user = snapshot.get("user")
    if not isinstance(user, Mapping) or user.get("type") != "Bot":
        return None
    actor, login = user.get("id"), user.get("login")
    if type(actor) is not int or actor <= 0 or not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*(?:\[bot\])?", login) or created > updated:
        return None
    return json.dumps((repository.casefold(), number, native_id, updated.isoformat(), created.isoformat(), actor, login), separators=(",", ":"))


class _OwnerSubmissionRequired(FamilyDeferred):
    """A complete native observation requires a new owner action."""


def _time(value: object) -> datetime:
    if not isinstance(value, str):
        raise FamilyDeferred("The native submission timestamp is unavailable")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError
        return stamp.astimezone(timezone.utc)
    except ValueError as exc:
        raise FamilyDeferred("The native submission timestamp is ambiguous") from exc


def _user(value: object) -> int | None:
    if not isinstance(value, Mapping) or value.get("type", "User") != "User" or str(value.get("login", "")).casefold().endswith("[bot]"):
        return None
    actor = value.get("id")
    return actor if type(actor) is int and actor > 0 else None


class ManagedIssueIntake:
    def __init__(self, work: WorkStateStore | None = None) -> None:
        self.work = work or WorkStateStore()
        with self.work._transaction(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS specification_intake_activation(repository TEXT PRIMARY KEY, since TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS specification_intake_cursor(repository TEXT PRIMARY KEY, observed TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS specification_intake_events(request TEXT PRIMARY KEY, snapshot TEXT NOT NULL)")
        # Mandatory intake schema must commit independently. A denied optional
        # CREATE/ALTER must not roll it back or prevent discovery/admission.
        self._denials_available = False
        try:
            with self.work._transaction(write=True) as db:
                db.execute("CREATE TABLE IF NOT EXISTS specification_intake_denials(repository TEXT NOT NULL, issue INTEGER NOT NULL, evidence TEXT NOT NULL, verified_at TEXT NOT NULL DEFAULT '', invalidation_revision INTEGER NOT NULL DEFAULT -1, PRIMARY KEY(repository,issue))")
                columns = {row[1] for row in db.execute("PRAGMA table_info(specification_intake_denials)")}
                if "verified_at" not in columns:
                    db.execute("ALTER TABLE specification_intake_denials ADD COLUMN verified_at TEXT NOT NULL DEFAULT ''")
                if "invalidation_revision" not in columns:
                    db.execute("ALTER TABLE specification_intake_denials ADD COLUMN invalidation_revision INTEGER NOT NULL DEFAULT -1")
            self._denials_available = True
        except sqlite3.Error:
            pass

    def activate(self, repository: str, *, since: datetime | None = None) -> datetime:
        """Keep the first activation instant across restarts and overlapping consumers."""
        stamp = since or datetime.now(timezone.utc)
        if stamp.tzinfo is None:
            raise ValueError("An activation timestamp must have a timezone")
        with self.work._transaction(write=True) as db:
            db.execute("INSERT OR IGNORE INTO specification_intake_activation VALUES(?,?)", (repository.casefold(), stamp.isoformat()))
            row = db.execute("SELECT since FROM specification_intake_activation WHERE repository=?", (repository.casefold(),)).fetchone()
            return _time(row[0])

    def polling_window(self, repository: str, through: datetime) -> tuple[datetime, datetime]:
        activation = self.activate(repository)
        with self.work._transaction() as db:
            cursor = db.execute("SELECT observed FROM specification_intake_cursor WHERE repository=?", (repository.casefold(),)).fetchone()
        previous = _time(cursor[0]) if cursor else activation
        # Overlap GitHub's whole-second event timestamps and an in-flight page.
        # Delivery identities coalesce the same observations after a restart.
        return max(activation, previous - timedelta(seconds=60)), through

    def polled(self, repository: str, through: datetime) -> None:
        with self.work._transaction(write=True) as db:
            db.execute(
                "INSERT INTO specification_intake_cursor VALUES(?,?) ON CONFLICT(repository) DO UPDATE SET observed=MAX(observed,excluded.observed)",
                (repository.casefold(), through.astimezone(timezone.utc).isoformat()),
            )

    def _open_snapshots(self, github: Any, repository: str, after: datetime) -> tuple[dict[str, Any], ...]:
        """Read complete fresh native list evidence, also used by regular discovery."""
        owner, repo = repository.split("/")
        api = github.api_for(repository, required_permissions={"issues": "read"}, extra_headers={"Cache-Control": "no-cache"})
        since = after.replace(microsecond=0).isoformat()
        result: list[dict[str, Any]] = []
        for page in range(1, 101):
            rows = api.issues.list_for_repo(owner, repo, state="open", sort="updated", direction="asc", since=since, per_page=100, page=page)
            if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)) or len(rows) > 100:
                raise FamilyDeferred("The changed Issue collection is incomplete")
            for raw in rows:
                if not isinstance(raw, Mapping) or raw.get("state") != "open":
                    raise FamilyDeferred("The changed Issue collection contains an unidentified item")
                if "pull_request" in raw:
                    continue
                _link(repository, raw)
                _time(raw.get("updated_at"))
                # Offset pages may overlap when an Issue is edited or tied
                # timestamps reorder. Preserve observations until windowing;
                # a later out-of-window row must not erase an earlier one.
                result.append(dict(raw))
            if len(rows) < 100:
                return tuple(result)
        raise FamilyDeferred("The changed Issue collection exceeded the complete observation bound")

    def changed(self, github: Any, repository: str, after: datetime, through: datetime) -> tuple[tuple[int, int, str], ...]:
        """Enumerate changed Issues; incomplete pages never advance the cursor."""
        try:
            snapshots = self._open_snapshots(github, repository, after)
        except Exception:
            # A failed/partial scheduled collection cannot keep negative scope
            # current. The next entry uses a targeted strict read, never a scan.
            try:
                self.invalidate(repository)
            except sqlite3.Error:
                self._denials_available = False
            raise
        current = {raw["number"]: raw for raw in snapshots if after <= _time(raw["updated_at"]) <= through}
        if self._denials_available:
            try:
                self._refresh_denials(repository, current, snapshots)
            except sqlite3.Error:
                # Native rows belong to the ordinary durable handoff even when
                # optional bookkeeping cannot read, refresh or revoke a denial.
                self._denials_available = False
        return tuple((raw["number"], raw["id"], _time(raw["updated_at"]).isoformat()) for raw in current.values())

    def _refresh_denials(self, repository: str, current: Mapping[int, dict[str, Any]], snapshots: Sequence[dict[str, Any]]) -> None:
        observed: dict[int, list[dict[str, Any]]] = {}
        numbers_by_id: dict[int, set[int]] = {}
        for raw in snapshots:
            observed.setdefault(raw["number"], []).append(raw)
            numbers_by_id.setdefault(raw["id"], set()).add(raw["number"])
        with self.work._transaction(write=True) as db:
            rows = db.execute("SELECT issue,evidence FROM specification_intake_denials WHERE repository=?", (repository.casefold(),)).fetchall()
            for row in rows:
                observations = observed.get(row["issue"])
                if not observations:
                    # Absence from this incremental open list proves nothing.
                    continue
                raw = observations[0]
                # Inspect all evidence, including rows outside the frozen
                # window. Discovery deduplication cannot attest a stable denial
                # if another page observed a changed or contradictory scope.
                trustworthy = all(item == raw and len(numbers_by_id[item["id"]]) == 1 for item in observations)
                if not trustworthy or _bot_evidence(repository, raw) != row["evidence"]:
                    db.execute("DELETE FROM specification_intake_denials WHERE repository=? AND issue=?", (repository.casefold(), row["issue"]))
                elif row["issue"] in current:
                    db.execute("UPDATE specification_intake_denials SET verified_at=? WHERE repository=? AND issue=?", (datetime.now(timezone.utc).isoformat(), repository.casefold(), row["issue"]))

    def invalidate(self, repository: str, issue: int | None = None) -> None:
        """Revoke negative evidence only; an invalidation cannot authorize work."""
        if not self._denials_available:
            return
        try:
            with self.work._transaction(write=True) as db:
                if issue is None:
                    db.execute("DELETE FROM specification_intake_denials WHERE repository=?", (repository.casefold(),))
                else:
                    db.execute("DELETE FROM specification_intake_denials WHERE repository=? AND issue=?", (repository.casefold(), issue))
        except sqlite3.Error:
            self._denials_available = False

    def _retained_denial(self, repository: str, issue: int, observation: Mapping[str, object] | None, invalidation_revision: int) -> bool:
        with self.work._transaction() as db:
            row = db.execute("SELECT evidence,verified_at,invalidation_revision FROM specification_intake_denials WHERE repository=? AND issue=?", (repository.casefold(), issue)).fetchone()
        if row is None:
            return False
        if row[2] != invalidation_revision:
            # The queue's native receipt survives acknowledgement and restart.
            # No deletion in this optional store is needed to fence old evidence.
            return False
        try:
            evidence = row[0]
            repo, number, native_id, updated, created, actor, login = json.loads(evidence)
            stored = {"number": number, "id": native_id, "url": f"https://api.github.com/repos/{repository}/issues/{number}", "state": "open", "updated_at": updated, "created_at": created, "user": {"id": actor, "login": login, "type": "Bot"}}
            if repo != repository.casefold() or number != issue or _bot_evidence(repository, stored) != evidence:
                raise ValueError("Incomplete denial scope")
            verified = _time(row[1])
            if not verified <= datetime.now(timezone.utc) < verified + DENIAL_FRESHNESS:
                raise ValueError("Expired denial scope")
            if observation is not None:
                # Lossy/cached collector facts may revoke a negative decision,
                # but never create or renew one. Native snapshots are compared
                # in full when available; summaries require known matching hints.
                if "user" in observation or "id" in observation:
                    if _bot_evidence(repository, dict(observation)) != evidence:
                        raise ValueError("Changed or incomplete native hint")
                elif observation.get("number") != issue or observation.get("state") != "open" or _time(observation.get("updated_at")) != _time(updated) or type(observation.get("author_id")) is not int or observation["author_id"] != actor:
                    raise ValueError("Changed or incomplete collector hint")
            return True
        except (ValueError, TypeError, FamilyBlocked, FamilyDeferred):
            pass
        with self.work._transaction(write=True) as db:
            db.execute("DELETE FROM specification_intake_denials WHERE repository=? AND issue=? AND evidence=?", (repository.casefold(), issue, row[0]))
        return False

    def _event(self, workflow: ManagedSpecificationWorkflow, repo: str, snapshot: dict[str, Any], since: datetime, allowed: Callable[[dict[str, Any]], bool]) -> tuple[str, datetime]:
        number, native_id = _link(repo, snapshot)
        if _bot_evidence(repo, snapshot) is not None:
            raise _NonHumanSubmission(NON_HUMAN_DENIAL)
        actor = _user(snapshot.get("user"))
        if actor is not None and not allowed(snapshot):
            raise FamilyBlocked("An allowed owner must submit the Issue")
        if snapshot.get("state") == "closed":
            raise _OwnerSubmissionRequired("An open Issue is required for submission")
        if snapshot.get("state") != "open" or actor is None:
            raise FamilyDeferred("An open, identified Issue from an allowed owner is required")
        updated = _time(snapshot.get("updated_at"))
        created = _time(snapshot.get("created_at"))
        if since < created == updated:
            return f"{native_id}:opened:{actor}", created
        labels = snapshot.get("labels")
        if not isinstance(labels, list):
            raise FamilyDeferred("The native Issue label collection is unavailable")
        names = [label.get("name") if isinstance(label, Mapping) else label for label in labels]
        if not all(isinstance(name, str) and name for name in names):
            raise FamilyDeferred("The native Issue contains an unidentified label")
        current_labels = SUBMISSION_LABELS.intersection(names)
        if not current_labels and created <= since:
            raise _OwnerSubmissionRequired(SUBMIT_AGAIN)
        events = workflow.github.get_issue_timeline_strict(repo, number)
        if not isinstance(events, list) or not all(isinstance(event, dict) for event in events):
            raise FamilyDeferred("The current native submission timeline is unavailable")
        # Each label's last transition must be an identified post-activation
        # owner action. An old owner label followed by another actor's re-add
        # must never stand in for the current submission.
        latest: dict[str, tuple[datetime, int, dict[str, Any]]] = {}
        ambiguous: set[str] = set()
        submission_barrier: datetime | None = None
        additions = []
        readiness_transition = False
        for event in events:
            kind = event.get("event")
            if not isinstance(kind, str) or not kind:
                raise FamilyDeferred("The native submission timeline contains an unidentified event")
            # Closing or reopening ends the authority of earlier submissions.
            if kind == "sub_issue_added":
                additions.append(event)
            if kind in LIFECYCLE_EVENTS or kind in {"sub_issue_removed", "blocked_by_added", "blocked_by_removed", "parent_issue_added", "parent_issue_removed"}:
                change = _time(event.get("created_at"))
                submission_barrier = max(change, submission_barrier) if submission_barrier else change
            if kind not in {"labeled", "unlabeled"}:
                continue
            label = event.get("label")
            name = label.get("name") if isinstance(label, Mapping) else None
            if not isinstance(name, str) or not name:
                raise FamilyDeferred("The native label event is missing its label")
            readiness_transition |= name in SUBMISSION_LABELS
            if name not in current_labels:
                continue
            event_id = event.get("id")
            if type(event_id) is not int or event_id <= 0:
                raise FamilyDeferred("The native submission event identity is unavailable")
            timestamp = _time(event.get("created_at"))
            if name in latest and timestamp == latest[name][0] and event_id != latest[name][1]:
                ambiguous.add(name)
            if name not in latest or timestamp > latest[name][0]:
                ambiguous.discard(name)
                latest[name] = timestamp, event_id, event
        if ambiguous:
            raise FamilyDeferred("The current owner submission timeline is ambiguous")
        from .managed_readiness_projection import is_controller_readiness_event

        def confirmed_event(identity: str, stamp: datetime) -> tuple[str, datetime]:
            recent = [item for item in additions if _time(item.get("created_at")) >= stamp]
            if recent:
                # Only links in this already pinned owner submission can advance
                # the root timeline without requiring another submission.
                retained = self._retained(_request_id(repo, identity), stamp)
                intended = declared_children(retained[0].body) if retained else ()
                for item in recent:
                    child = item.get("sub_issue")
                    if not isinstance(child, dict) or type(child.get("number")) is not int or child["number"] not in intended or not isinstance(child.get("repository"), dict) or str(child["repository"].get("full_name")).casefold() != repo.casefold():
                        raise _OwnerSubmissionRequired(SUBMIT_AGAIN)
            return identity, stamp

        for stamp, event_id, event in sorted(latest.values(), key=lambda item: item[:2], reverse=True):
            if submission_barrier is not None and submission_barrier >= stamp:
                continue
            if stamp > since and event["event"] == "labeled" and _user(event.get("actor")) == actor and not is_controller_readiness_event(self.work, repo, number, native_id, event, timeline=events):
                return confirmed_event(f"{native_id}:event:{event_id}:{actor}", stamp)
        if since < created and not current_labels and not readiness_transition and submission_barrier is None:
            return confirmed_event(f"{native_id}:opened:{actor}", created)
        raise _OwnerSubmissionRequired(SUBMIT_AGAIN)

    def _pin(self, request: str, graph: tuple[_Issue, ...], snapshot: dict[str, Any], stamp: datetime) -> None:
        root = graph[0]
        if root.native_id != snapshot["id"] or root.number != snapshot["number"] or root.title != snapshot.get("title") or root.body != snapshot.get("body") or _time(root.updated_at) != _time(snapshot["updated_at"]):
            raise _OwnerSubmissionRequired("The submitted Issue changed during intake; repeat the owner submission")
        rows = []
        for member in graph:
            if member.state != "open" or _time(member.updated_at) > stamp:
                raise _OwnerSubmissionRequired(f"Member #{member.number} changed after submission; repeat the owner submission")
            objective = extract_objective(member.body)
            if objective.status != "PRESENT":
                raise FamilyBlocked(f"Issue #{member.number} requires a single fixed Objective")
            if not member.title or not member.title.strip():
                raise FamilyDeferred(f"Original submitted Issue title is missing for #{member.number}")
            rows.append((member.number, member.native_id, member.updated_at, member.title, member.body, member.dependencies))
        snapshot_key = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
        checksum = hashlib.sha256(f"{request}:{stamp.isoformat()}:{snapshot_key}".encode()).hexdigest()
        retained = json.dumps([checksum, snapshot_key], separators=(",", ":"))
        with self.work._transaction(write=True) as db:
            db.execute("INSERT OR IGNORE INTO specification_intake_events VALUES(?,?)", (request, retained))
            if db.execute("SELECT snapshot FROM specification_intake_events WHERE request=?", (request,)).fetchone()[0] != retained:
                raise _OwnerSubmissionRequired("The complete original Issue text does not match the retained intake; repeat the owner submission")

    def _retained(self, request: str, stamp: datetime) -> tuple[_Issue, ...] | None:
        with self.work._transaction() as db:
            row = db.execute("SELECT snapshot FROM specification_intake_events WHERE request=?", (request,)).fetchone()
        if row is None:
            return None
        try:
            rows = json.loads(row[0])
            if isinstance(rows, list) and len(rows) == 2 and all(isinstance(value, str) for value in rows):
                checksum, payload = rows
                if checksum != hashlib.sha256(f"{request}:{stamp.isoformat()}:{payload}".encode()).hexdigest():
                    raise ValueError
                rows = json.loads(payload)
            # Complete pre-checksum rows are still keyed by the authenticated
            # event. Older Objective-only rows cannot reconstruct its text.
            if not isinstance(rows, list) or not rows:
                raise ValueError
            result = []
            for number, native_id, revision, title, body, dependencies in rows:
                if (
                    type(number) is not int
                    or number <= 0
                    or type(native_id) is not int
                    or native_id <= 0
                    or _time(revision) > stamp
                    or not isinstance(title, str)
                    or not title.strip()
                    or not isinstance(body, str)
                    or extract_objective(body).status != "PRESENT"
                    or not isinstance(dependencies, list)
                    or any(type(dep) is not int or dep <= 0 for dep in dependencies)
                ):
                    raise ValueError
                result.append(_Issue(number, native_id, body, revision, title, "open", tuple(dependencies)))
            return tuple(result)
        except (TypeError, ValueError) as exc:
            raise _OwnerSubmissionRequired("Complete original Issue text is unavailable in the retained intake; repeat the owner submission") from exc

    @staticmethod
    def _verify_changed_children(workflow: ManagedSpecificationWorkflow, repository: str, retained: tuple[_Issue, ...], current: tuple[_Issue, ...], submitted_at: datetime) -> None:
        # The caller has matched either the entire graph or the two endpoints of a pending write.
        originals = {item.number: item for item in retained[1:]}
        for live in current[1:]:
            original = originals[live.number]
            if original == live:
                continue
            events = workflow.github.get_issue_timeline_strict(repository, live.number)
            if not isinstance(events, list) or any(not isinstance(event, dict) or not isinstance(event.get("event"), str) or not event["event"] for event in events):
                raise FamilyDeferred(f"The current submission timeline is unavailable for member #{live.number}")
            for event in events:
                if event["event"] not in LIFECYCLE_EVENTS:
                    continue
                event_id = event.get("id")
                if type(event_id) is not int or event_id <= 0:
                    raise FamilyDeferred(f"A lifecycle event is unidentified for member #{live.number}")
                if _time(event.get("created_at")) >= submitted_at:
                    raise _OwnerSubmissionRequired(f"Member #{live.number} closed or reopened after submission; repeat the owner submission")

    def observe(
        self, workflow: ManagedSpecificationWorkflow, repository: str, issue: int, allowed: Callable[[dict[str, Any]], bool], *, observation: Mapping[str, object] | None = None, invalidation_revision: int | None = None, fresh_invalidation: bool = False, routing_pass: FamilyRoutingPass | None = None
    ) -> FamilyAdmission:
        try:
            since = self.activate(repository)
            # Registered work always takes precedence. An unregistered Bot's
            # completed automatic denial needs no repeated family topology read;
            # it cannot grant any specification or implementation authority.
            retained_denial = False
            if self._denials_available and not fresh_invalidation and invalidation_revision is not None and workflow.plans.for_issue(repository, issue) is None:
                try:
                    retained_denial = self._retained_denial(repository, issue, observation, invalidation_revision)
                except sqlite3.Error:
                    # Failure of negative acceleration must reach native intake.
                    self._denials_available = False
                    retained_denial = False
            if retained_denial:
                # A management submission may have arrived during the state read.
                if workflow.plans.for_issue(repository, issue) is None:
                    return FamilyAdmission("blocked", NON_HUMAN_DENIAL)
            if routing_pass is not None:
                if fresh_invalidation:
                    routing_pass.invalidate()
                if observation is not None:
                    routing_pass.observe_issue(repository, issue, dict(observation))
            existing = managed_family_gate(workflow.github, repository, issue, work=self.work) if routing_pass is None else routing_family_gate(workflow.github, repository, issue, routing_pass, work=self.work)
            if existing is not None:
                return existing
            invalidate = getattr(workflow.github, "invalidate_issue_reads_for_adjudication", None)
            fetch = getattr(workflow.github, "get_issue_dispatch_snapshot_strict", None)
            if not callable(fetch):
                raise FamilyDeferred("A fresh authoritative native Issue snapshot is unavailable")
            if callable(invalidate):
                invalidate(repository)
            raw = fetch(repository, issue)
            if not isinstance(raw, dict) or raw.get("number") != issue:
                raise FamilyDeferred("The native submission Issue is unavailable")
            try:
                event, stamp = self._event(workflow, repository, raw, since, allowed)
            except _NonHumanSubmission:
                if self._denials_available and invalidation_revision is not None:
                    try:
                        with self.work._transaction(write=True) as db:
                            db.execute(
                                "INSERT INTO specification_intake_denials(repository,issue,evidence,verified_at,invalidation_revision) VALUES(?,?,?,?,?) "
                                "ON CONFLICT(repository,issue) DO UPDATE SET evidence=excluded.evidence,verified_at=excluded.verified_at,invalidation_revision=excluded.invalidation_revision",
                                (repository.casefold(), issue, _bot_evidence(repository, raw), datetime.now(timezone.utc).isoformat(), invalidation_revision),
                            )
                    except sqlite3.Error:
                        # The native denial is complete even without acceleration.
                        self._denials_available = False
                raise
            request = _request_id(repository, event)
            # Preserve the exact accepted intent even if the specification pair
            # is temporarily unavailable and a later observation must retry.
            declared = declared_children(raw.get("body") or "")
            family = workflow.authority.observe_submission(repository, issue, declared_members=declared)
            graph = family.issues
            retained = self._retained(request, stamp)
            if retained is None:
                self._pin(request, graph, raw, stamp)
                # Presentation evidence is optional and cannot grant admission.
                # Capture only alongside the first authenticated native intent.
                from .managed_readiness_projection import ManagedReadinessProjection

                try:
                    ManagedReadinessProjection(workflow.github, workflow.plans).retain_admission(repository, request, event, raw, stamp)
                except Exception as exc:
                    from .logger_config import get_logger

                    get_logger(__name__).debug("Optional readiness admission capture failed: {}", redact_string(str(exc)))
                retained = graph
            if declared != declared_children(retained[0].body) or _submission_scope(graph) != _submission_scope(retained):
                raise _OwnerSubmissionRequired("The retained owner submission no longer matches the live family or fixed Objective")
            pair = workflow._pair(repository, issue)

            def verify_submission(current: tuple[_Issue, ...]) -> None:
                self._verify_changed_children(workflow, repository, retained, current, stamp)
                root = fetch(repository, issue, fresh=True)
                if declared:
                    originals = {member.number: member for member in retained}
                    if (root.get("title"), root.get("body")) != (retained[0].title, retained[0].body) or any((item.title, item.body) != (originals[item.number].title, originals[item.number].body) for item in current):
                        raise _OwnerSubmissionRequired("The declared family text changed after submission")
                if self._event(workflow, repository, root, since, allowed) != (event, stamp):
                    raise _OwnerSubmissionRequired("The owner submission changed before admission; retry the current event")

            if family.missing_parents or family.changes:
                workflow.authority.reconcile_submission(repository, retained, pair, request, verify_submission)
            # Choose the partition before registration. Once a grouped publication is
            # reserved it cannot be split on retry without replacing the owner's plan.
            children = retained[1:]
            groups = None
            if len(children) > 1 and submitted_text_exceeds_prompt_budget(tuple((item.title or "", item.body) for item in children)):
                groups = tuple((item.number,) for item in children)
            plan = workflow.authority.submit(repository, issue, request, pair=pair, groups=groups, capture_submission=True, submission_graph=retained, verify_submission=verify_submission)
            publication = workflow.advance(plan)
            gate = managed_family_gate(workflow.github, repository, issue, work=self.work)
            if gate is None:
                raise FamilyDeferred("The accepted specification family cannot yet be read back")
            failures = [group.detail for group in publication.groups if group.status in {"blocked", "deferred"} and group.detail]
            if failures and gate.status in {"waiting", "tracking"}:
                return FamilyAdmission("deferred", "; ".join(failures), plan.plan_id)
            return gate
        except GitHubRequestDeferred:
            raise
        except FamilyBlocked as exc:
            return FamilyAdmission("blocked", redact_string(str(exc)))
        except _OwnerSubmissionRequired as exc:
            return FamilyAdmission("deferred", str(exc))
        except FamilyDeferred as exc:
            return FamilyAdmission("deferred", redact_string(str(exc)), retryable=isinstance(exc, DependencySyncPending) or exc.__cause__ is not None, failure=exc)
        except Exception as exc:
            return FamilyAdmission("deferred", redact_string(str(exc) or type(exc).__name__), retryable=True, failure=exc)
