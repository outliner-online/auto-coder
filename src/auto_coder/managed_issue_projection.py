"""Project an ordered work decision and its independent cleanup onto the original product Issue."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from .github_controller_auth import ControllerIdentity, verified_controller_bot_identity
from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .security_utils import redact_string
from .specification_artifact import canonical_specification_path
from .specification_cleanup import CleanupResult
from .specification_work_state import AdoptedRevision, TerminalDecision, WorkConflict
from .util.gh_cache import GitHubClient
from .util.github_request_outcome import DeliveryCertainty, GitHubRequestError
from .workflow_pr_binding import WorkflowPrBinding, WorkflowPrPurpose


@dataclass(frozen=True)
class DesiredIssueProjection:
    repository_id: int | None
    terminal: TerminalDecision
    adoptions: tuple[AdoptedRevision, ...]
    cleanup: CleanupResult
    implementations: tuple[WorkflowPrBinding, ...]
    predecessor: str | None = None
    successors: tuple[str, ...] = ()
    specifications: tuple[WorkflowPrBinding, ...] = ()
    issue_id: int | None = None


ProjectionStatus = Literal["pending", "confirmed", "reopened", "conflict"]


@dataclass(frozen=True)
class IssueProjectionResult:
    status: ProjectionStatus
    reason: str = ""
    comment_id: int | None = None
    closure_confirmed: bool = False
    settlement_confirmed: bool = False


class _Pending(RuntimeError):
    pass


class _Conflict(ValueError):
    pass


@dataclass
class _Progress:
    terminal_key: str
    repository_id: int = 0
    issue_id: int = 0
    actor: int = 0
    comment_id: int | None = None
    body: str = ""
    sending_body: str = ""
    closure: str = "open"
    close_anchor: str = ""
    native_reason: str = ""
    settlement_confirmed: bool = False
    status: ProjectionStatus = "pending"
    reason: str = ""

    def result(self) -> IssueProjectionResult:
        return IssueProjectionResult(self.status, self.reason, self.comment_id, self.closure in {"closed", "reopened"}, self.settlement_confirmed and self.status in {"confirmed", "reopened"})


def _terminal_key(decision: TerminalDecision) -> str:
    return hashlib.sha256(json.dumps(asdict(decision), sort_keys=True).encode()).hexdigest()


def _repo(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value) or any(part in {".", ".."} for part in value.split("/")):
        raise _Conflict("Invalid repository in the managed work record")
    return value


def _number(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise _Conflict("Missing positive native identity")
    return value


def _commit(value: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", value):
        raise _Conflict("An exact Git commit is required for the managed work history")
    return value


def _related_issue(value: str) -> str:
    match = re.fullmatch(r"(?:https://github\.com/([^/]+/[^/]+)/issues/|([^#]+)#)([1-9][0-9]*)", value)
    if not match:
        raise _Conflict("A successor relationship lacks a repository-qualified Issue")
    repo, n = _repo(match[1] or match[2]), match[3]
    return f"[{repo}#{n}](https://github.com/{repo}/issues/{n})"


def _quote(text: str) -> str:
    # Render human-authored descriptions as literal text, including marker-like
    # lines and GitHub mentions. They never become control fields in the comment.
    return "<pre>" + redact_string(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") + "</pre>"


def _pr(repo: str, number: int) -> str:
    return f"[{_repo(repo)}#{_number(number)}](https://github.com/{repo}/pull/{number})"


def _revision(repo: str, sha: str) -> str:
    return f"[{_commit(sha)[:12]}](https://github.com/{_repo(repo)}/commit/{sha})"


def _body(desired: DesiredIssueProjection, closure: str, native_reason: str = "") -> str:
    decision, cleanup = desired.terminal, desired.cleanup
    repo, issue = _repo(decision.repository), _number(decision.issue_number)
    if not decision.request_id or (cleanup.repository.casefold(), cleanup.issue_number) != (repo.casefold(), issue):
        raise _Conflict("Cleanup and terminal work identify different product Issues")
    record = cleanup.record
    if record and (record.terminal != decision or record.pair.implementation.canonical_name.casefold() != repo.casefold() or record.adoption != (desired.adoptions[-1] if desired.adoptions else None)):
        raise _Conflict("Cleanup has no matching ordered work and adopted artifact")
    if cleanup.status in {"no_artifact", "already_clean", "merged"}:
        if not record or cleanup.status != record.status or not record.settled:
            raise _Pending("Positive cleanup awaits its matching durable record")
        if cleanup.status == "merged" and (not record.pr_number or not record.binding_id or not record.result_sha) or cleanup.status == "already_clean" and not record.result_sha or cleanup.status == "no_artifact" and record.adoption is not None:
            raise _Conflict("The positive cleanup record lacks its attributable result")
    if (desired.adoptions[-1].adoption_id if desired.adoptions else None) != decision.adoption_id:
        raise _Conflict("Historical specification does not include the terminal adopted revision")

    lines = [f"<!-- auto-coder:managed-terminal:{_terminal_key(decision)} -->", "### Managed work status", ""]
    target = decision.target
    implementation_prs = set()
    if decision.kind == "delivered":
        if not target or not decision.adoption_id or not target.verification_id or target.repository.casefold() != repo.casefold():
            raise _Conflict("The product delivery has no matching verified target")
        result = _revision(repo, decision.result_sha)
        if target.kind == "pr" and target.pr_number and target.binding_id:
            implementation_prs.add((repo, target.pr_number))
            lines.append(f"**Product delivery** · Verified implementation merge at {result} from reviewed head {_revision(repo, target.sha)}.")
        elif target.kind == "no_change" and target.pr_number is None and not target.binding_id and target.sha == decision.result_sha:
            lines.append(f"**Product delivery** · Verified at {result}. No product change was required.")
        else:
            raise _Conflict("The terminal decision lacks an attributable implementation result")
    elif decision.kind == "cancelled" and decision.reason.strip() and target is None and not decision.result_sha:
        lines.extend(["**Disposition** · Cancelled.", "", _quote(decision.reason)])
    else:
        raise _Conflict("The work has no accepted delivery or cancellation")

    for binding in desired.implementations:
        if not binding.pr_number or binding.purpose != WorkflowPrPurpose.IMPLEMENTATION.value or binding.members != (issue,) or binding.repository.casefold() != repo.casefold() or binding.implementation_repository.casefold() != repo.casefold():
            raise _Conflict("An implementation PR link belongs to a different work or role")
        implementation_prs.add((repo, binding.pr_number))
    if implementation_prs:
        lines.extend(["", "**Implementation PRs** · " + ", ".join(_pr(r, n) for r, n in sorted(implementation_prs)) + "."])
    adopted_prs = set()
    if desired.adoptions:
        lines.extend(["", "**Adopted specification history**", ""])
    for adoption in desired.adoptions:
        s = _repo(adoption.specification_repository)
        if (adoption.repository.casefold(), adoption.issue_number, adoption.path) != (repo.casefold(), issue, canonical_specification_path(issue)) or adoption.pair.specification.canonical_name != s or s.casefold() == repo.casefold():
            raise _Conflict("A historical specification link is outside the terminal work")
        path = f"[{s}/{adoption.path} at {adoption.commit[:12]}](https://github.com/{s}/blob/{_commit(adoption.commit)}/{adoption.path})"
        lines.append(f"- {_pr(s, adoption.pr_number)} · {path}")
        adopted_prs.add((s, adoption.pr_number))
    planning_prs = set()
    for binding in desired.specifications:
        s = binding.specification_repository
        if (
            not binding.pr_number
            or binding.purpose != WorkflowPrPurpose.SPECIFICATION.value
            or issue not in binding.members
            or binding.implementation_repository.casefold() != repo.casefold()
            or binding.repository != s
            or s.casefold() == repo.casefold()
            or binding.target_branch != binding.specification_branch
            or (record and s != record.pair.specification.canonical_name)
            or (desired.adoptions and s != desired.adoptions[-1].specification_repository)
        ):
            raise _Conflict("A specification PR link belongs to a different work or repository pair")
        planning_prs.add((s, binding.pr_number))
    if planning_prs - adopted_prs:
        lines.extend(["", "**Other specification and amendment PRs** · " + ", ".join(_pr(r, n) for r, n in sorted(planning_prs - adopted_prs)) + "."])

    labels = {"no_artifact": "No artifact was adopted", "already_clean": "Already clean", "merged": "Confirmed cleanup merge", "pending": "Pending", "unknown": "Awaiting evidence", "conflict": "Conflict", "rejected": "Rejected", "registered": "Registered"}
    lines.extend(["", "**Specification cleanup** · " + labels.get(cleanup.status, "Pending") + "."])
    if record:
        s = record.pair.specification.canonical_name
        refs = []
        if record.pr_number:
            refs.append(_pr(s, record.pr_number))
        if record.result_sha:
            refs.append(_revision(s, record.result_sha))
        if refs:
            lines.append(" · ".join(refs))
    if not cleanup.settled and cleanup.reason:
        lines.extend(["", _quote(cleanup.reason)])
    if closure in {"closed_mismatch", "reopened_mismatch"}:
        reason = native_reason or "unreported"
        lines.extend(["", f"**Native Issue closure** · GitHub recorded `{reason}`. The recorded reason differs from the ordered work disposition."])
    if cleanup.settled and closure in {"closed_mismatch", "reopened_mismatch"}:
        settlement = "Awaiting reconciliation of the native closure reason."
    elif cleanup.settled and closure in {"closed", "reopened"}:
        settlement = "Settled. The Issue was subsequently reopened." if closure == "reopened" else "Settled."
    elif cleanup.settled:
        settlement = "Awaiting Issue closure."
    else:
        settlement = "Awaiting confirmed specification cleanup."
    lines.extend(["", "**Workflow settlement** · " + settlement])
    if desired.predecessor:
        lines.extend(["", "**Predecessor** · " + _related_issue(desired.predecessor)])
    if desired.successors:
        lines.extend(["", "**Successors** · " + ", ".join(sorted({_related_issue(ref) for ref in desired.successors}))])
    return "\n".join(lines)


def _definitely_refused(exc: Exception) -> bool:
    return isinstance(exc, GitHubRequestError) and (exc.outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT or exc.status_code in (400, 401, 403, 404, 410, 422, 429))


class ManagedIssueProjector:
    def __init__(self, github: GitHubClient, state_path: Path | None = None, *, observe_issue_id: Callable[[str, int, int], None] | None = None) -> None:
        self.github = github
        self.observe_issue_id = observe_issue_id
        self.path = state_path or Path.home() / ".auto-coder" / "specification_work.sqlite3"

    def _read(self, decision: TerminalDecision) -> _Progress:
        key = _terminal_key(decision)
        try:
            self.path.stat()
        except FileNotFoundError:
            return _Progress(key)
        with closing(sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_issue_projections'").fetchone():
                return _Progress(key)
            row = db.execute("SELECT progress FROM managed_issue_projections WHERE repo=? AND issue=?", (decision.repository.casefold(), decision.issue_number)).fetchone()
        state = _Progress(**json.loads(row[0])) if row else _Progress(key)
        if state.terminal_key != key:
            raise _Conflict("A different terminal identity already owns this Issue projection")
        return state

    def _save(self, decision: TerminalDecision, state: _Progress) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS managed_issue_projections (repo TEXT NOT NULL, issue INTEGER NOT NULL, progress TEXT NOT NULL, PRIMARY KEY(repo,issue))")
            db.execute("INSERT OR REPLACE INTO managed_issue_projections VALUES(?,?,?)", (decision.repository.casefold(), decision.issue_number, json.dumps(asdict(state), sort_keys=True)))

    def status(self, terminal: TerminalDecision) -> IssueProjectionResult:
        """Read the last retained remote result without contacting GitHub or creating a journal."""
        try:
            return self._read(terminal).result()
        except _Conflict as exc:
            return IssueProjectionResult("conflict", str(exc))
        except Exception as exc:
            return IssueProjectionResult("pending", redact_string(str(exc)))

    def _issue(self, desired: DesiredIssueProjection, state: _Progress):
        d = desired.terminal
        owner, name = d.repository.split("/")
        api = self.github.api_for(d.repository, required_permissions={"issues": "read"}, extra_headers={"Cache-Control": "no-cache"})
        native_repo = api.repos.get(owner, name)
        issue = api.issues.get(owner, name, d.issue_number)
        rid, iid = _number(native_repo.get("id")), _number(issue.get("id"))
        resource = f"https://api.github.com/repos/{d.repository}/issues/{d.issue_number}"
        if (
            native_repo.get("full_name", "").casefold() != d.repository.casefold()
            or desired.repository_id is not None
            and rid != desired.repository_id
            or desired.issue_id is not None
            and iid != desired.issue_id
            or state.repository_id not in (0, rid)
            or state.issue_id not in (0, iid)
            or issue.get("number") != d.issue_number
            or "pull_request" in issue
            or (issue.get("url") or "").casefold() != resource.casefold()
            or issue.get("state") not in {"open", "closed"}
        ):
            raise _Conflict("The native product repository or Issue differs from the projection destination")
        state.repository_id, state.issue_id = rid, iid
        return issue

    def _actor_id(self, repository: str) -> int:
        actor = self.github.get_authenticated_controller_identity(repository)
        if actor.account_id is None and actor.app_id is not None:
            api = self.github.api_for(repository, required_permissions={"metadata": "read"}, extra_headers={"Cache-Control": "no-cache"})
            account = api.users.get_by_username(username=actor.login)
            actor = verified_controller_bot_identity(actor, ControllerIdentity(account["login"], account["id"]))
        return _number(actor.account_id)

    def _observe_comment(self, desired: DesiredIssueProjection, state: _Progress, marker: str) -> tuple[int, str] | None:
        d = desired.terminal
        comments = self.github.get_issue_comments_strict(d.repository, d.issue_number)
        matches = []
        for comment in comments:
            body, user = comment.get("body"), comment.get("user")
            if not isinstance(user, Mapping) or user.get("id") != state.actor or not isinstance(body, str):
                continue
            if body.splitlines()[:1] == [marker]:
                matches.append((_number(comment.get("id")), body))
        if len(matches) > 1 or matches and state.comment_id not in (None, matches[0][0]):
            raise _Conflict("More than one comment identity could own this managed status")
        if not matches and state.comment_id:
            raise _Pending("The recorded controller comment is missing or no longer has its identity marker")
        return matches[0] if matches else None

    def _comment(self, desired: DesiredIssueProjection, state: _Progress, body: str, authorize: Callable[[], None]) -> None:
        d = desired.terminal
        marker = body.splitlines()[0]
        observed = self._observe_comment(desired, state, marker)
        if state.sending_body:
            if not observed or observed[1] != state.sending_body:
                raise _Pending("The last managed comment write awaits attributable readback")
            state.comment_id, state.body, state.sending_body = *observed, ""
            self._save(d, state)
        if observed and observed[1] == body:
            state.comment_id, state.body = observed
            self._save(d, state)
            return
        if observed and observed[1] != state.body:
            raise _Conflict("The managed status comment was edited outside its retained publication")
        authorize()
        state.sending_body = body
        state.status, state.reason = "pending", "Awaiting confirmed managed comment publication"
        self._save(d, state)
        try:
            if state.comment_id is None:
                self.github.add_comment_to_issue(d.repository, d.issue_number, body)
            else:
                self.github.update_comment_for_issue(d.repository, state.comment_id, body)
        except Exception as exc:
            if _definitely_refused(exc):
                state.sending_body = ""
                self._save(d, state)
            raise
        observed = self._observe_comment(desired, state, marker)
        if not observed or observed[1] != body:
            raise _Pending("The new managed comment body has not been confirmed")
        state.comment_id, state.body, state.sending_body = *observed, ""
        self._save(d, state)

    def _lifecycle(self, decision: TerminalDecision) -> list[tuple[str, str, int | None, bool]]:
        timeline = self.github.get_issue_timeline_strict(decision.repository, decision.issue_number)
        relevant = []
        seen = set()
        for event in timeline:
            kind = event.get("event")
            if kind not in {"closed", "reopened"}:
                continue
            key = str(_number(event.get("id")))
            if key in seen:
                raise _Pending("Issue closure chronology has overlapping native events")
            seen.add(key)
            actor = event.get("actor")
            delivery_close = (
                decision.kind == "delivered"
                and decision.target is not None
                and decision.target.kind == "pr"
                and kind == "closed"
                and event.get("commit_id") == decision.result_sha
                and str(event.get("commit_url", "")).casefold() == f"https://api.github.com/repos/{decision.repository}/commits/{decision.result_sha}".casefold()
            )
            relevant.append((key, kind, actor.get("id") if isinstance(actor, Mapping) else None, delivery_close))
        return relevant

    def _closure(self, desired: DesiredIssueProjection, state: _Progress, *, send: bool, authorize: Callable[[], None]) -> None:
        d = desired.terminal

        def note_closed(issue: Mapping) -> None:
            expected = "completed" if d.kind == "delivered" else "not_planned"
            reason = issue.get("state_reason")
            state.native_reason = reason if reason in {"completed", "not_planned", "duplicate"} else "unreported"
            if reason != expected:
                state.closure = "closed_mismatch"
            elif state.closure != "reopened":
                state.closure = "closed"
            self._save(d, state)

        issue = self._issue(desired, state)
        if issue["state"] == "closed":
            note_closed(issue)
            return
        if state.closure in {"reopened", "reopened_mismatch"}:
            return
        if state.closure == "open" and not send:
            return
        events = self._lifecycle(d)
        if state.closure in {"closed", "closed_mismatch"}:
            if not events or events[-1][1] != "reopened":
                raise _Pending("The observed Issue reopen awaits matching native history")
            state.closure = "reopened" if state.closure == "closed" else "reopened_mismatch"
            self._save(d, state)
            return
        if state.closure == "possible":
            suffix = events
            if state.close_anchor:
                positions = [i for i, item in enumerate(events) if item[0] == state.close_anchor]
                if not positions:
                    raise _Pending("Cannot correlate the Issue lifecycle with the prior close attempt")
                suffix = events[positions[0] + 1 :]
            if suffix and suffix[-1][1] == "reopened" and any(kind == "closed" and (actor == state.actor or delivery_close) for _, kind, actor, delivery_close in suffix[:-1]):
                state.closure = "reopened"
                self._save(d, state)
                return
            raise _Pending("The prior Issue close has no definitive native result")
        if not send:
            return
        authorize()
        events = self._lifecycle(d)
        issue = self._issue(desired, state)
        if issue["state"] == "closed":
            note_closed(issue)
            return
        # Native closing keywords may have closed this work, and a human may have
        # reopened it, before the new controller made its first observation.
        if events and events[-1][1] == "reopened":
            if any(item[3] for item in events[:-1]):
                state.closure = "reopened"
                self._save(d, state)
                return
            raise _Pending("A prior manual reopen cannot be ordered against this terminal outcome")
        if events and events[-1][1] == "closed":
            raise _Pending("The native Issue snapshot and lifecycle chronology disagree")
        api = self.github.api_for(d.repository, required_permissions={"issues": "write"})
        state.closure, state.close_anchor = "possible", events[-1][0] if events else ""
        state.status, state.reason = "pending", "Awaiting native Issue closure"
        self._save(d, state)
        try:
            api.issues.update(*d.repository.split("/"), d.issue_number, state="closed", state_reason="completed" if d.kind == "delivered" else "not_planned")
        except Exception as exc:
            if _definitely_refused(exc):
                state.closure = "open"
                self._save(d, state)
            raise
        self._closure(desired, state, send=False, authorize=authorize)

    def project(self, desired: DesiredIssueProjection, *, refresh: Callable[[], DesiredIssueProjection]) -> IssueProjectionResult:
        d = desired.terminal
        try:
            lock = lock_path(_repo(d.repository), self.path, "managed-issue-projection", str(_number(d.issue_number)))
            ensure_lock_directory(lock)
            with file_lock(lock, reentrant=False):
                state = self._read(d)
                try:
                    desired = refresh()
                    if desired.terminal != d:
                        raise _Conflict("A different terminal decision superseded this projection")
                    _body(desired, state.closure, state.native_reason)
                    self._issue(desired, state)
                    if self.observe_issue_id is not None:
                        try:
                            self.observe_issue_id(d.repository, d.issue_number, state.issue_id)
                        except WorkConflict as exc:
                            raise _Conflict(str(exc)) from exc
                        # Observing an initially unpinned id can legitimately update
                        # the facts returned by the local coordinator.
                        desired = refresh()
                        if desired.terminal != d or desired.issue_id not in (None, state.issue_id):
                            raise _Conflict("The freshly retained Issue identity contradicts the terminal work")
                        _body(desired, state.closure, state.native_reason)
                        self._issue(desired, state)
                    actor_id = self._actor_id(d.repository)
                    if state.actor not in (0, actor_id):
                        raise _Conflict("The authenticated controller differs from the recorded comment owner")
                    state.actor = actor_id

                    def authorize() -> None:
                        if refresh() != desired:
                            raise _Pending("Terminal projection evidence changed before publication")
                        self._issue(desired, state)

                    self._closure(desired, state, send=False, authorize=authorize)
                    self._comment(desired, state, _body(desired, state.closure, state.native_reason), authorize)
                    if desired.cleanup.settled:
                        self._closure(desired, state, send=True, authorize=authorize)
                        self._comment(desired, state, _body(desired, state.closure, state.native_reason), authorize)
                    if refresh() != desired:
                        raise _Pending("Terminal evidence changed while confirming its Issue projection")
                    if state.closure in {"closed_mismatch", "reopened_mismatch"}:
                        state.status, state.reason = "conflict", "The native Issue closure reason differs from its ordered terminal outcome"
                    else:
                        state.status, state.reason = ("reopened" if state.closure == "reopened" else "confirmed"), ""
                    # Closure may predate cleanup. Only a readback of the actual
                    # final comment can certify the public settlement projection.
                    state.settlement_confirmed = desired.cleanup.settled and state.closure in {"closed", "reopened"} and not state.sending_body and state.body == _body(desired, state.closure, state.native_reason)
                except _Conflict as exc:
                    state.status, state.reason, state.settlement_confirmed = "conflict", str(exc), False
                except Exception as exc:
                    state.status, state.reason, state.settlement_confirmed = "pending", redact_string(str(exc) or type(exc).__name__), False
                self._save(d, state)
                return state.result()
        except _Conflict as exc:
            return IssueProjectionResult("conflict", str(exc))
        except Exception as exc:
            return IssueProjectionResult("pending", redact_string(str(exc) or type(exc).__name__))
