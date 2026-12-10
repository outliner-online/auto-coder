"""Admit post-activation native Issue submissions into the specification PR lifecycle."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from .github_request_governor import GitHubRequestDeferred
from .managed_family import FamilyBlocked, FamilyDeferred, _Issue, _link, _submission_scope
from .managed_family_admission import FamilyAdmission, managed_family_gate
from .managed_specification_workflow import ManagedSpecificationWorkflow
from .objective_evidence import extract_objective
from .security_utils import redact_string
from .specification_work_state import WorkStateStore

LIFECYCLE_EVENTS = frozenset({"closed", "reopened"})
SUBMISSION_LABELS = frozenset({"implementation-ready", "review-ready"})
SUBMIT_AGAIN = "Submit the fixed Objective with management submit-work or apply a submission label as the Issue owner"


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

    def changed(self, github: Any, repository: str, after: datetime, through: datetime) -> tuple[tuple[int, int, str], ...]:
        """Enumerate changed Issues in the observation window; incomplete pages never advance the cursor."""
        owner, repo = repository.split("/")
        api = github.api_for(repository, required_permissions={"issues": "read"}, extra_headers={"Cache-Control": "no-cache"})
        since = after.replace(microsecond=0).isoformat()
        result: dict[int, tuple[int, int, str]] = {}
        for page in range(1, 101):
            rows = api.issues.list_for_repo(owner, repo, state="open", sort="updated", direction="asc", since=since, per_page=100, page=page)
            if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)) or len(rows) > 100:
                raise FamilyDeferred("The changed Issue collection is incomplete")
            for raw in rows:
                if not isinstance(raw, Mapping) or raw.get("state") != "open":
                    raise FamilyDeferred("The changed Issue collection contains an unidentified item")
                if "pull_request" in raw:
                    continue
                number, native_id = _link(repository, raw)
                stamp = _time(raw.get("updated_at"))
                if after <= stamp <= through:
                    result[number] = number, native_id, stamp.isoformat()
            if len(rows) < 100:
                return tuple(result.values())
        raise FamilyDeferred("The changed Issue collection exceeded the complete observation bound")

    def _event(self, workflow: ManagedSpecificationWorkflow, repo: str, snapshot: dict[str, Any], since: datetime, allowed: Callable[[dict[str, Any]], bool]) -> tuple[str, datetime]:
        number, native_id = _link(repo, snapshot)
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
        readiness_transition = False
        for event in events:
            kind = event.get("event")
            if not isinstance(kind, str) or not kind:
                raise FamilyDeferred("The native submission timeline contains an unidentified event")
            # Closing or reopening ends the authority of earlier submissions.
            if kind in LIFECYCLE_EVENTS or kind in {"sub_issue_added", "sub_issue_removed", "blocked_by_added", "blocked_by_removed", "parent_issue_added", "parent_issue_removed"}:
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
        for stamp, event_id, event in sorted(latest.values(), key=lambda item: item[:2], reverse=True):
            if submission_barrier is not None and submission_barrier >= stamp:
                continue
            if stamp > since and event["event"] == "labeled" and _user(event.get("actor")) == actor:
                return f"{native_id}:event:{event_id}:{actor}", stamp
        if since < created and not current_labels and not readiness_transition and submission_barrier is None:
            return f"{native_id}:opened:{actor}", created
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
        # The caller has matched the ordered member identities and graph.
        for original, live in zip(retained[1:], current[1:]):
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

    def observe(self, workflow: ManagedSpecificationWorkflow, repository: str, issue: int, allowed: Callable[[dict[str, Any]], bool]) -> FamilyAdmission:
        try:
            since = self.activate(repository)
            existing = managed_family_gate(workflow.github, repository, issue, work=self.work)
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
            event, stamp = self._event(workflow, repository, raw, since, allowed)
            digest = hashlib.sha256(f"{repository.casefold()}:{event}".encode()).hexdigest()
            request = f"native-issue-submission:{digest}"
            # Preserve the exact accepted intent even if the specification pair
            # is temporarily unavailable and a later observation must retry.
            graph = workflow.authority._stable_issues(repository, issue)
            retained = self._retained(request, stamp)
            if retained is None:
                self._pin(request, graph, raw, stamp)
                retained = graph
            if _submission_scope(graph) != _submission_scope(retained):
                raise _OwnerSubmissionRequired("The retained owner submission no longer matches the live family or fixed Objective")
            pair = workflow._pair(repository, issue)

            def verify_submission(current: tuple[_Issue, ...]) -> None:
                self._verify_changed_children(workflow, repository, retained, current, stamp)
                if self._event(workflow, repository, fetch(repository, issue, fresh=True), since, allowed) != (event, stamp):
                    raise _OwnerSubmissionRequired("The owner submission changed before admission; retry the current event")

            plan = workflow.authority.submit(repository, issue, request, pair=pair, capture_submission=True, submission_graph=retained, verify_submission=verify_submission)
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
            return FamilyAdmission("deferred", redact_string(str(exc)), retryable=exc.__cause__ is not None, failure=exc)
        except Exception as exc:
            return FamilyAdmission("deferred", redact_string(str(exc) or type(exc).__name__), retryable=True, failure=exc)
