"""Recoverable cleanup progress and ownership of one terminal work's adopted Git artifact."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal, Protocol

from .issue_destination import implementation_branch
from .specification_artifact import canonical_specification_path
from .specification_candidate_publication import _checkout_objects, _git
from .specification_repository import ResolvedSpecificationPair, SpecificationPairStore
from .specification_work_state import AdoptedRevision, FinalTarget, SpecificationMergeAttempt, TerminalDecision, WorkConflict, WorkStateStore, _commit, _encoded, _pair
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrBindingRepository, WorkflowPrPurpose

CleanupStatus = Literal["pending", "unknown", "conflict", "rejected", "no_artifact", "already_clean", "merged"]
_POSITIVE = {"no_artifact", "already_clean", "merged"}


class CleanupConflict(WorkConflict):
    """Positive evidence contradicts the cleanup identity or its ownership."""


class _CompetingOwner(CleanupConflict):
    """Another locally recorded work still owns the same path."""


class CleanupStale(WorkConflict):
    """Another worker has already advanced the exact cleanup record."""


@dataclass(frozen=True)
class CleanupRecord:
    cleanup_id: str
    terminal: TerminalDecision
    pair: ResolvedSpecificationPair
    adoption: AdoptedRevision | None
    status: CleanupStatus = "pending"
    reason: str = ""
    parent_sha: str = ""
    binding_id: str = ""
    pr_number: int | None = None
    reviewed_head: str = ""
    attempt: SpecificationMergeAttempt | None = None
    result_sha: str = ""
    version: int = 1
    discrepancy: str = ""

    @property
    def settled(self) -> bool:
        return self.status in _POSITIVE and not self.discrepancy


CleanupOutcome = CleanupRecord


def _decode(row: sqlite3.Row) -> CleanupRecord:
    data = json.loads(row["data"])
    data["pair"] = _pair(_encoded(data["pair"]))
    terminal = data["terminal"]
    if terminal["target"] is not None:
        terminal["target"] = FinalTarget(**terminal["target"])
    data["terminal"] = TerminalDecision(**terminal)
    if data["adoption"] is not None:
        revision = data["adoption"]
        revision["pair"] = _pair(_encoded(revision["pair"]))
        data["adoption"] = AdoptedRevision(**revision)
    if data["attempt"] is not None:
        data["attempt"] = SpecificationMergeAttempt(**data["attempt"])
    return CleanupRecord(**data)


class CleanupStore:
    """Commit cleanup state under the work authority's SQLite writer lock."""

    def __init__(self, work: WorkStateStore, pairs: SpecificationPairStore | None = None) -> None:
        self.work = work
        self.pairs = pairs or SpecificationPairStore()
        with work._transaction(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS cleanup_progress (id TEXT PRIMARY KEY, repo TEXT NOT NULL, issue INTEGER NOT NULL, terminal TEXT NOT NULL, data TEXT NOT NULL, UNIQUE(repo,issue,terminal))")
            db.execute("CREATE TABLE IF NOT EXISTS cleanup_native_attempts (identity TEXT PRIMARY KEY, cleanup TEXT NOT NULL, attempt TEXT NOT NULL, disposition TEXT NOT NULL)")

    @staticmethod
    def _get(db: sqlite3.Connection, cleanup_id: str) -> CleanupRecord | None:
        row = db.execute("SELECT data FROM cleanup_progress WHERE id=?", (cleanup_id,)).fetchone()
        return _decode(row) if row else None

    def get(self, cleanup_id: str) -> CleanupRecord | None:
        with self.work._transaction() as db:
            return self._get(db, cleanup_id)

    def by_work(self, repository: str, issue: int) -> CleanupRecord | None:
        with self.work._transaction() as db:
            row = db.execute("SELECT data FROM cleanup_progress WHERE repo=? AND issue=? ORDER BY rowid DESC LIMIT 1", (repository.casefold(), issue)).fetchone()
            return _decode(row) if row else None

    def _ownership(self, db: sqlite3.Connection, record: CleanupRecord) -> tuple[str, ...]:
        decision, adopted = record.terminal, record.adoption
        work = self.work._work(db, decision.repository, decision.issue_number)
        if work.terminal != decision or work.adopted != adopted or work.hold or work.reservation:
            raise CleanupConflict("The recorded terminal work or its adopted specification is no longer the cleanup owner")
        latest = db.execute("SELECT seq,adoption FROM adoptions WHERE repo=? AND issue=? ORDER BY seq DESC LIMIT 1", (decision.repository.casefold(), decision.issue_number)).fetchone()
        if (latest["adoption"] if latest else None) != decision.adoption_id:
            raise CleanupConflict("The last adopted artifact differs from the terminal decision")
        if not adopted:
            return ()
        target = record.pair.specification
        prior_results: list[str] = []
        for row in db.execute("SELECT repo,issue,pair_json,hold,adoption,terminal FROM work WHERE repo<>? AND issue=? AND pair_json IS NOT NULL AND (hold IS NOT NULL OR adoption IS NOT NULL)", (decision.repository.casefold(), decision.issue_number)):
            other = _pair(row["pair_json"]).specification
            same_repository = other.canonical_name.casefold() == target.canonical_name.casefold() or (target.repository_id is not None and other.repository_id == target.repository_id)
            if not same_repository or target.target_branch != other.target_branch:
                continue
            retired = db.execute("SELECT c.data,a.seq FROM cleanup_progress c JOIN adoptions a ON c.repo=a.repo AND c.issue=a.issue WHERE c.repo=? AND c.issue=? AND c.terminal=? AND a.adoption=?", (row["repo"], row["issue"], row["terminal"], row["adoption"])).fetchone()
            if row["hold"] or not retired or retired["seq"] >= latest["seq"]:
                raise _CompetingOwner("The canonical path also belongs to another registered work")
            prior = _decode(retired)
            if prior.status not in {"already_clean", "merged"} or prior.terminal.adoption_id != row["adoption"] or not _commit(prior.result_sha):
                raise _CompetingOwner("Another terminal work has no confirmed cleanup of its adoption")
            prior_results.append(prior.result_sha)
        return tuple(prior_results)

    def preceding_results(self, record: CleanupRecord) -> tuple[str, ...]:
        """Native deletion commits which must precede this work's newer adoption of the same path."""
        with self.work._transaction() as db:
            return self._ownership(db, self._current(db, record))

    def prepare(self, repository: str, issue: int) -> CleanupRecord:
        if type(issue) is not int or issue < 1:
            raise ValueError("Cleanup requires a positive work Issue number")
        repo = repository.casefold()
        work = self.work.work(repo, issue)
        decision = work.terminal
        if not decision or decision.kind not in {"delivered", "cancelled"}:
            raise CleanupConflict("Cleanup requires an ordered delivery or explicit accepted cancellation")
        adopted = work.adopted
        with self.work._transaction() as db:
            existing = db.execute("SELECT data FROM cleanup_progress WHERE repo=? AND issue=? AND terminal=?", (repo, issue, decision.request_id)).fetchone()
            if existing:
                current = _decode(existing)
                if current.terminal != decision or current.adoption != adopted:
                    raise CleanupConflict("The persisted terminal evidence changed for this cleanup")
                return current
            row = db.execute("SELECT pair_json FROM work WHERE repo=? AND issue=?", (repo, issue)).fetchone()
            recorded = _pair(row["pair_json"]) if row and row["pair_json"] else None
        retained = self.pairs.read(repository, issue, decision.request_id)
        if retained and recorded and retained != recorded:
            raise CleanupConflict("The work and admission authorities disagree about the fixed repository pair")
        pair = retained or recorded or (adopted.pair if adopted else None)
        if pair is None:
            raise ValueError("The terminal work's recorded repository pair is unavailable")
        if (
            not decision.request_id
            or pair.implementation.canonical_name.casefold() != repo
            or pair.implementation.canonical_name.casefold() == pair.specification.canonical_name.casefold()
            or pair.implementation.repository_id is not None
            and pair.implementation.repository_id == pair.specification.repository_id
            or not pair.specification.target_branch
        ):
            raise CleanupConflict("The terminal repository pair does not identify distinct product and specification targets")
        if (adopted.adoption_id if adopted else None) != decision.adoption_id or (adopted and (adopted.pair != pair or adopted.path != canonical_specification_path(issue) or adopted.specification_repository != pair.specification.canonical_name or not _commit(adopted.commit))):
            raise CleanupConflict("The recorded last adoption does not identify this terminal work and canonical path")
        if decision.kind == "delivered":
            target = decision.target
            if (
                not adopted
                or not target
                or target.kind not in {"pr", "no_change"}
                or not _commit(decision.result_sha)
                or not target.verification_id
                or target.repository != pair.implementation.canonical_name
                or target.branch != implementation_branch(pair.implementation, issue)
                or not _commit(target.sha)
            ):
                raise CleanupConflict("The terminal product delivery lacks its attributable revision")
            if target.kind == "no_change" and (target.sha != decision.result_sha or target.pr_number is not None or target.binding_id) or target.kind == "pr" and (type(target.pr_number) is not int or not target.binding_id):
                raise CleanupConflict("The terminal implementation disposition is inconsistent")
        elif not decision.reason.strip() or decision.target is not None or decision.result_sha:
            raise CleanupConflict("The recorded cancellation lacks its explicit disposition")
        key = _encoded([asdict(decision), asdict(pair), asdict(adopted) if adopted else None])
        record = CleanupRecord("cleanup-" + hashlib.sha256(key.encode()).hexdigest(), decision, pair, adopted)
        if not adopted:
            record = replace(record, status="no_artifact", reason="Cancelled before any specification was adopted")
        with self.work._transaction(write=True) as db:
            existing = db.execute("SELECT data FROM cleanup_progress WHERE repo=? AND issue=? AND terminal=?", (repo, issue, decision.request_id)).fetchone()
            if existing:
                current = _decode(existing)
                if current.cleanup_id != record.cleanup_id:
                    raise CleanupConflict("The retained cleanup refers to different immutable terminal evidence")
                return current
            try:
                self._ownership(db, record)
            except _CompetingOwner as exc:
                record = replace(record, status="conflict", reason=str(exc))
            db.execute("INSERT INTO cleanup_progress VALUES(?,?,?,?,?)", (record.cleanup_id, repo, issue, decision.request_id, _encoded(asdict(record))))
            return record

    def _current(self, db: sqlite3.Connection, record: CleanupRecord) -> CleanupRecord:
        current = self._get(db, record.cleanup_id)
        if current is None or (current.terminal, current.pair, current.adoption) != (record.terminal, record.pair, record.adoption):
            raise CleanupConflict("The cleanup has no matching durable terminal identity")
        return current

    def check_owner(self, record: CleanupRecord) -> CleanupRecord:
        with self.work._transaction() as db:
            current = self._current(db, record)
            self._ownership(db, current)
            return current

    def authorize(self, record: CleanupRecord) -> CleanupRecord:
        current = self.check_owner(record)
        if current.status in _POSITIVE:
            raise CleanupConflict("This terminal work has an already recorded cleanup outcome")
        return current

    def _active(self, db: sqlite3.Connection, record: CleanupRecord) -> CleanupRecord:
        current = self._current(db, record)
        if current.version != record.version:
            raise CleanupStale("The cleanup observation was superseded")
        self._ownership(db, current)
        if current.status in _POSITIVE or current.adoption is None:
            raise CleanupConflict("This terminal work has no outstanding adopted artifact cleanup")
        return current

    @staticmethod
    def _write(db: sqlite3.Connection, current: CleanupRecord, **changes) -> CleanupRecord:
        updated = replace(current, **changes)
        if updated == current:
            return current
        updated = replace(updated, version=current.version + 1)
        db.execute("UPDATE cleanup_progress SET data=? WHERE id=?", (_encoded(asdict(updated)), current.cleanup_id))
        return updated

    def pin_parent(self, record: CleanupRecord, sha: str) -> CleanupRecord:
        with self.work._transaction(write=True) as db:
            current = self._active(db, record)
            if not _commit(sha) or (current.parent_sha and current.parent_sha != sha):
                raise CleanupConflict("The cleanup publication already owns a different specification parent")
            if current.parent_sha:
                return current
            return self._write(db, current, parent_sha=sha, status="pending", reason="Cleanup publication reserved")

    def bind(self, record: CleanupRecord, binding: WorkflowPrBinding) -> CleanupRecord:
        with self.work._transaction(write=True) as db:
            current = self._active(db, record)
            spec, product = current.pair.specification, current.pair.implementation
            if (
                not current.parent_sha
                or binding.state != "confirmed"
                or not binding.binding_id
                or type(binding.pr_number) is not int
                or binding.pr_number < 1
                or binding.publication_attempt != current.cleanup_id
                or binding.members != (current.terminal.issue_number,)
                or binding.purpose != WorkflowPrPurpose.CANCELLATION_CLEANUP.value
            ):
                raise CleanupConflict("A positively registered cleanup PR for this terminal work is required")
            if (binding.repository, binding.head_repository, binding.target_branch, binding.implementation_repository, binding.specification_repository, binding.specification_branch) != (
                spec.canonical_name,
                spec.canonical_name,
                spec.target_branch,
                product.canonical_name,
                spec.canonical_name,
                spec.target_branch,
            ):
                raise CleanupConflict("The cleanup role does not match its recorded repository pair")
            if current.binding_id and (current.binding_id, current.pr_number) != (binding.binding_id, binding.pr_number):
                raise CleanupConflict("The immutable cleanup publication already identifies a different PR")
            if current.binding_id:
                return current
            return self._write(db, current, binding_id=binding.binding_id, pr_number=binding.pr_number, status="pending", reason="Awaiting reviewed cleanup integration")

    def note(self, record: CleanupRecord, status: str, reason: str) -> CleanupRecord:
        if status not in {"pending", "unknown", "conflict", "rejected"} or not reason:
            raise ValueError("An unsettled cleanup disposition and diagnostic are required")
        with self.work._transaction(write=True) as db:
            current = self._current(db, record)
            if current.version != record.version or current.status in _POSITIVE:
                return current
            return self._write(db, current, status=status, reason=reason)

    def already_clean(self, record: CleanupRecord, target_sha: str, *, publication_absent: bool = False, publication_reconciled: bool = False) -> CleanupRecord:
        with self.work._transaction(write=True) as db:
            current = self._active(db, record)
            if not _commit(target_sha) or (current.parent_sha and not (publication_absent or publication_reconciled)) or (current.binding_id and not publication_reconciled) or current.attempt:
                raise CleanupConflict("An outstanding cleanup publication must be reconciled before classifying native absence")
            return self._write(db, current, status="already_clean", result_sha=target_sha, reason="The recorded target independently removed the adopted artifact")

    def discrepancy(self, record: CleanupRecord, reason: str) -> CleanupRecord:
        if not reason.strip():
            raise ValueError("State the terminal artifact discrepancy")
        with self.work._transaction(write=True) as db:
            current = self._current(db, record)
            if current.version != record.version:
                return current
            if current.status not in _POSITIVE:
                raise CleanupConflict("A discrepancy requires a previously settled cleanup")
            return self._write(db, current, discrepancy=reason)

    def review_head(self, record: CleanupRecord, head: str) -> CleanupRecord:
        with self.work._transaction(write=True) as db:
            current = self._active(db, record)
            if not current.binding_id or not current.pr_number or not _commit(head) or current.attempt:
                raise CleanupConflict("Only the current bound cleanup without an outstanding native send can be reviewed")
            if current.reviewed_head == head:
                return current
            return self._write(db, current, reviewed_head=head, status="pending", reason="Reviewed scoped cleanup head")

    @staticmethod
    def _attempt_key(record: CleanupRecord, attempt: SpecificationMergeAttempt) -> str:
        if not record.binding_id or (attempt.repository, attempt.pr_number) != (record.pair.specification.canonical_name, record.pr_number) or not _commit(attempt.head_sha) or type(attempt.generation) is not int or attempt.generation < 1 or not attempt.attempt_id.strip():
            raise CleanupConflict("The native attempt does not identify this repository-qualified cleanup")
        return _encoded([attempt.repository.casefold(), attempt.pr_number, attempt.generation, attempt.attempt_id])

    def claim(self, record: CleanupRecord, attempt: SpecificationMergeAttempt) -> CleanupRecord:
        key = self._attempt_key(record, attempt)
        with self.work._transaction(write=True) as db:
            current = self._active(db, record)
            if current.attempt or current.reviewed_head != attempt.head_sha:
                raise CleanupConflict("The native cleanup attempt does not own the reviewed head or is already claimed")
            self.work._require_idle_specification_target(db, current.pair.specification)
            try:
                db.execute("INSERT INTO cleanup_native_attempts VALUES(?,?,?,'possible')", (key, current.cleanup_id, _encoded(asdict(attempt))))
            except sqlite3.IntegrityError as exc:
                raise CleanupConflict("This native cleanup attempt was already claimed or fenced") from exc
            return self._write(db, current, attempt=attempt, status="unknown", reason="Awaiting authoritative cleanup merge readback")

    def fence_unclaimed(self, record: CleanupRecord, attempt: SpecificationMergeAttempt) -> bool:
        key = self._attempt_key(record, attempt)
        with self.work._transaction(write=True) as db:
            current = self._current(db, record)
            if current.attempt or current.status in _POSITIVE:
                return False
            row = db.execute("SELECT cleanup,attempt,disposition FROM cleanup_native_attempts WHERE identity=?", (key,)).fetchone()
            serialized = _encoded(asdict(attempt))
            if row:
                return tuple(row) == (current.cleanup_id, serialized, "never_sent")
            db.execute("INSERT INTO cleanup_native_attempts VALUES(?,?,?,'never_sent')", (key, current.cleanup_id, serialized))
            return True

    def _resolve_attempt(self, record: CleanupRecord, attempt: SpecificationMergeAttempt, *, result_sha: str = "", rejection: str = "") -> CleanupRecord:
        key = self._attempt_key(record, attempt)
        with self.work._transaction(write=True) as db:
            current = self._current(db, record)
            if current.status == "merged" and current.attempt == attempt and result_sha == current.result_sha:
                return current
            current = self._active(db, record)
            if current.attempt != attempt:
                raise CleanupConflict("The cleanup observation does not identify the outstanding native send")
            changed = db.execute("UPDATE cleanup_native_attempts SET disposition=? WHERE identity=? AND cleanup=? AND attempt=? AND disposition='possible'", ("merged" if result_sha else "rejected", key, record.cleanup_id, _encoded(asdict(attempt))))
            if changed.rowcount != 1:
                raise CleanupConflict("Native cleanup attempt evidence is missing or superseded")
            if result_sha:
                return self._write(db, current, status="merged", result_sha=result_sha, reason="Verified the bound cleanup integration and absence at its result")
            return self._write(db, current, status="rejected", reason=rejection, attempt=None)

    def release_attempt(self, record: CleanupRecord, attempt: SpecificationMergeAttempt, reason: str) -> CleanupRecord:
        if not reason.strip():
            raise ValueError("Definitive non-delivery requires a reason")
        return self._resolve_attempt(record, attempt, rejection=reason)

    def confirm(self, record: CleanupRecord, attempt: SpecificationMergeAttempt, result_sha: str) -> CleanupRecord:
        if not _commit(result_sha):
            raise CleanupConflict("A confirmed cleanup requires a full native integration commit")
        return self._resolve_attempt(record, attempt, result_sha=result_sha)


class _BlobOwner(Protocol):
    ledger_for: Callable[[str], WorkflowPrBindingRepository]

    def owned_blob(self, adoption: AdoptedRevision, target_sha: str) -> tuple[str, str]: ...


@dataclass(frozen=True)
class CleanupInspection:
    target_sha: str
    present: bool


class CleanupOwnership:
    def __init__(self, store: CleanupStore, github: GitHubClient, checkout: Path, publisher: _BlobOwner, *, ledger_for: Callable[[str], WorkflowPrBindingRepository] | None = None) -> None:
        self.store = store
        self.github = github
        self.checkout = checkout
        self.publisher = publisher
        self.ledger_for = ledger_for or publisher.ledger_for

    def _roles(self, record: CleanupRecord) -> None:
        assert record.adoption is not None
        ledger = self.ledger_for(record.pair.specification.canonical_name)
        for purpose in (WorkflowPrPurpose.SPECIFICATION, WorkflowPrPurpose.CANCELLATION_CLEANUP):
            # The bytes are addressed by S branch/path, including collisions from another P.
            result = ledger.get_active(record.terminal.issue_number, purpose)
            if result.disposition is WorkflowBindingDisposition.NOT_FOUND:
                continue
            if result.disposition is WorkflowBindingDisposition.UNAVAILABLE:
                raise RuntimeError(result.diagnostic or "Cannot read current specification path ownership")
            binding = result.binding
            if result.disposition not in {WorkflowBindingDisposition.RESERVED, WorkflowBindingDisposition.CONFIRMED} or not binding:
                raise CleanupConflict("Conflicting publications claim the terminal artifact")
            if binding.repository != record.pair.specification.canonical_name or binding.target_branch != record.pair.specification.target_branch:
                raise CleanupConflict("The active publication identifies a different specification target")
            if purpose is WorkflowPrPurpose.SPECIFICATION:
                if binding.binding_id != record.adoption.adoption_id:
                    raise CleanupConflict("An active specification or amendment owns this path")
            elif binding.implementation_repository.casefold() != record.terminal.repository.casefold() or binding.publication_attempt != record.cleanup_id or (record.binding_id and record.binding_id != binding.binding_id):
                raise CleanupConflict("A different cleanup or successor owns the specification path")

    def target_sha(self, pair: ResolvedSpecificationPair) -> str:
        spec = pair.specification
        api = self.github.api_for(spec.canonical_name, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
        owner, name = spec.canonical_name.split("/")
        metadata = api.repos.get(owner, name)
        if not isinstance(metadata.get("full_name"), str) or (spec.repository_id is not None and type(metadata.get("id")) is not int):
            raise ValueError("Cannot identify the native specification repository")
        if metadata["full_name"].casefold() != spec.canonical_name.casefold() or (spec.repository_id is not None and metadata["id"] != spec.repository_id):
            raise CleanupConflict("The specification repository identity differs from the fixed pair")
        branch = "heads/" + spec.target_branch
        ref = api.git.get_ref(owner, name, branch)
        obj = ref.get("object") or {}
        if not isinstance(ref.get("ref"), str) or not isinstance(obj.get("sha"), str) or not _commit(obj["sha"]) or obj.get("type") != "commit":
            raise ValueError("The exact specification target branch is unavailable")
        if ref["ref"] != "refs/" + branch:
            raise CleanupConflict("The native specification ref differs from the recorded target")
        return str(obj["sha"])

    def require_first_parent(self, start: str, target: str) -> None:
        # If an old tree only survives through a merged side branch, its path history
        # does not establish ownership on the target branch's first-parent sequence.
        count = int(_git(self.checkout, "rev-list", "--first-parent", "--count", start + ".." + target))
        try:
            found = _git(self.checkout, "rev-parse", "--verify", f"{target}~{count}^{{commit}}").decode().strip()
        except subprocess.CalledProcessError as exc:
            if _git(self.checkout, "rev-parse", "--is-shallow-repository").strip() == b"true":
                raise ValueError("The complete specification branch history is unavailable") from exc
            raise CleanupConflict("The adopted revision is not on the recorded target's first-parent history") from exc
        if found != start:
            raise CleanupConflict("The target does not descend from the last adoption through its recorded branch history")

    def inspect(self, record: CleanupRecord) -> CleanupInspection:
        adopted, spec = record.adoption, record.pair.specification
        if adopted is None:
            raise CleanupConflict("This work has no adopted artifact to inspect")
        record = self.store.check_owner(record)
        self._roles(record)
        target = self.target_sha(record.pair)
        _checkout_objects(self.checkout, spec.canonical_name, adopted.commit, target, github=self.github)
        self.require_first_parent(adopted.commit, target)
        for prior_result in self.store.preceding_results(record):
            if prior_result == adopted.commit:
                raise CleanupConflict("The newer adoption does not follow its predecessor's deletion")
            _checkout_objects(self.checkout, spec.canonical_name, prior_result, github=self.github)
            self.require_first_parent(prior_result, adopted.commit)
        if record.parent_sha:
            _checkout_objects(self.checkout, spec.canonical_name, record.parent_sha, github=self.github)
            self.require_first_parent(record.parent_sha, target)
        if record.status in {"already_clean", "merged"}:
            _checkout_objects(self.checkout, spec.canonical_name, record.result_sha, github=self.github)
            self.require_first_parent(record.result_sha, target)
        present = bool(_git(self.checkout, "ls-tree", "-z", "--full-tree", target, "--", adopted.path))
        if record.status in _POSITIVE and present:
            return CleanupInspection(target, True)
        from .specification_cleanup_publication import CleanupPublicationConflict

        try:
            if present:
                self.publisher.owned_blob(adopted, target)
            else:
                # A missing target must be explained by exactly one deletion of the
                # actual adopted file. A replace / delete / recreate cycle is ambiguous.
                self.publisher.owned_blob(adopted, adopted.commit)
                root = _git(self.checkout, "ls-tree", "-z", "--full-tree", target, "--", "changes")
                if root and not root.startswith(b"040000 tree "):
                    raise CleanupConflict("The specification directory was replaced by a different Git entry")
                changes = _git(self.checkout, "log", "--first-parent", "--full-history", "--diff-merges=first-parent", "--no-renames", "--format=", "--name-status", "-z", adopted.commit + ".." + target, "--", adopted.path)
                if changes.split(b"\0") != [b"D", adopted.path.encode(), b""]:
                    raise CleanupConflict("The recorded absence is not a single deletion of the last adopted file")
        except CleanupPublicationConflict as exc:
            raise CleanupConflict(str(exc)) from exc
        if self.target_sha(record.pair) != target:
            raise CleanupStale("The specification branch moved while checking the terminal artifact")
        self._roles(record)
        if record.status not in _POSITIVE:
            self.store.authorize(record)
        return CleanupInspection(target, present)
