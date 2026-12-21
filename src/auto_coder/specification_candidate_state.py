"""Durable, revision-specific review evidence for specification PR candidates."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Iterator, Optional

_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _valid_members(members: tuple[int, ...]) -> bool:
    return bool(members) and all(type(number) is int and number > 0 for number in members) and tuple(sorted(set(members))) == members


@dataclass(frozen=True)
class CandidateIdentity:
    binding_id: str
    pair_identity: str
    repository: str
    pr_number: int
    head_sha: str
    product_sha: str
    observation_revision: str
    delivery_id: str
    members: tuple[tuple[int, str, str], ...]
    inputs_digest: str
    family_digest: str = ""
    submitted_issues_digest: str = ""

    def __post_init__(self) -> None:
        if not all(value.strip() for value in (self.binding_id, self.pair_identity, self.repository, self.observation_revision, self.delivery_id, self.inputs_digest)):
            raise ValueError("Incomplete specification candidate observation")
        if not _COMMIT.fullmatch(self.head_sha) or not _COMMIT.fullmatch(self.product_sha):
            raise ValueError("The product and specification source must be exact commits")
        if type(self.pr_number) is not int or self.pr_number <= 0 or not _valid_members(tuple(number for number, _, _ in self.members)) or not all(text.strip() and source.strip() for _, text, source in self.members):
            raise ValueError("Candidate requires a positive PR and sorted unique members with attributable Objectives")

    def encode(self) -> str:
        fields = asdict(self)
        if not self.family_digest:
            fields.pop("family_digest")  # Preserve pre-family occurrence and approval identities.
        if not self.submitted_issues_digest:
            fields.pop("submitted_issues_digest")
        return json.dumps(fields, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class CandidateTicket:
    identity: CandidateIdentity
    generation: int


@dataclass(frozen=True)
class CandidateChoice:
    option: str
    source_identity: str


@dataclass(frozen=True)
class CandidateFamilyReceipt:
    scope: dict
    checks: dict[str, str]

    def scope_digest(self) -> str:
        return hashlib.sha256(json.dumps(self.scope, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class CandidateReview:
    ticket: CandidateTicket
    status: str
    findings: str
    options: tuple[str, ...]
    choice: Optional[CandidateChoice]


class CandidateStore:
    """Serialize observation, assessment and owner replies across worker restarts."""

    @staticmethod
    def default_path() -> Path:
        return Path.home() / ".auto-coder" / "specification-candidates.sqlite3"

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or self.default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS source_pins (
                    pair TEXT NOT NULL, attempt TEXT NOT NULL, members TEXT NOT NULL, product_sha TEXT NOT NULL,
                    PRIMARY KEY (pair, attempt)
                );
                CREATE TABLE IF NOT EXISTS amendment_publications (
                    binding TEXT PRIMARY KEY, initial_commit TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS occurrences (
                    generation INTEGER PRIMARY KEY, binding TEXT NOT NULL, identity TEXT, delivery TEXT,
                    status TEXT, findings TEXT NOT NULL DEFAULT '', options TEXT NOT NULL DEFAULT '[]',
                    selected TEXT, source TEXT UNIQUE, predecessor INTEGER
                );
                CREATE TABLE IF NOT EXISTS candidate_family_reviews (
                    generation INTEGER NOT NULL REFERENCES occurrences(generation), status TEXT NOT NULL, receipt TEXT NOT NULL, PRIMARY KEY(generation,status)
                );
                CREATE TABLE IF NOT EXISTS candidate_repairs (
                    generation INTEGER PRIMARY KEY REFERENCES occurrences(generation), documents TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS amendment_repair_reviews (
                    generation INTEGER PRIMARY KEY REFERENCES candidate_repairs(generation), digest TEXT NOT NULL, evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS draft_choices (
                    generation INTEGER PRIMARY KEY, pair TEXT NOT NULL, attempt TEXT NOT NULL, context TEXT NOT NULL,
                    request TEXT UNIQUE, findings TEXT, options TEXT, selected TEXT, source TEXT UNIQUE
                );
                CREATE INDEX IF NOT EXISTS draft_current ON draft_choices(pair, attempt, generation DESC);
                CREATE INDEX IF NOT EXISTS candidate_current ON occurrences(binding, generation DESC);
                CREATE INDEX IF NOT EXISTS candidate_delivery ON occurrences(binding, delivery);
                """)

    @contextmanager
    def _transaction(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def bind_amendment(self, binding_id: str, initial_commit: str) -> None:
        """Retain the initial revision across repairs, concurrent readers and restarts."""
        if not binding_id or not _COMMIT.fullmatch(initial_commit):
            raise ValueError("Incomplete amendment publication identity")
        with self._transaction(write=True) as db:
            db.execute("INSERT OR IGNORE INTO amendment_publications VALUES (?, ?)", (binding_id, initial_commit))
            row = db.execute("SELECT initial_commit FROM amendment_publications WHERE binding = ?", (binding_id,)).fetchone()
            if row["initial_commit"] != initial_commit:
                raise ValueError("Initial amendment publication changed")

    def bind_source(self, pair_identity: str, attempt: str, members: tuple[int, ...], product_sha: str) -> None:
        """Pin the implementation source before the first external publication effect."""
        if not pair_identity.strip() or not attempt.strip() or not _valid_members(members) or not _COMMIT.fullmatch(product_sha):
            raise ValueError("Incomplete publication source pin")
        encoded = json.dumps(members)
        with self._transaction(write=True) as db:
            db.execute("INSERT OR IGNORE INTO source_pins VALUES (?, ?, ?, ?)", (pair_identity, attempt, encoded, product_sha))
            actual = db.execute("SELECT members, product_sha FROM source_pins WHERE pair = ? AND attempt = ?", (pair_identity, attempt)).fetchone()
            if tuple(actual) != (encoded, product_sha):
                raise ValueError("Publication attempt already binds a different member set or product source")

    def source(self, pair_identity: str, attempt: str) -> Optional[tuple[tuple[int, ...], str]]:
        with self._transaction() as db:
            row = db.execute("SELECT members, product_sha FROM source_pins WHERE pair = ? AND attempt = ?", (pair_identity, attempt)).fetchone()
            return (tuple(json.loads(row["members"])), row["product_sha"]) if row else None

    @staticmethod
    def _current(db: sqlite3.Connection, binding_id: str) -> Optional[sqlite3.Row]:
        return db.execute("SELECT * FROM occurrences WHERE binding = ? ORDER BY generation DESC LIMIT 1", (binding_id,)).fetchone()

    @staticmethod
    def _matches(row: Optional[sqlite3.Row], ticket: CandidateTicket) -> bool:
        return row is not None and row["generation"] == ticket.generation and row["identity"] == ticket.identity.encode()

    def observe(self, identity: CandidateIdentity, *, predecessor: CandidateTicket | None = None) -> CandidateTicket:
        """Obtain a ticket for freshly checked inputs; repeated uninterrupted reads are idempotent."""
        encoded = identity.encode()
        with self._transaction(write=True) as db:
            row = self._current(db, identity.binding_id)
            if predecessor is not None and not self._matches(row, predecessor):
                raise ValueError("Candidate was superseded during review publication")
            if row is not None and row["identity"] == encoded:
                return CandidateTicket(identity, row["generation"])
            # The planning inbox issues a new delivery ID for an observed A-B-A
            # transition. Reject an out-of-order caller that brings back the old
            # A after B. An unavailable observation inserts a fence, not a new
            # delivery, so a newly confirmed uninterrupted A can be retried.
            last_observation = db.execute("SELECT delivery FROM occurrences WHERE binding = ? AND delivery IS NOT NULL ORDER BY generation DESC LIMIT 1", (identity.binding_id,)).fetchone()
            if last_observation and last_observation["delivery"] != identity.delivery_id and db.execute("SELECT 1 FROM occurrences WHERE binding = ? AND delivery = ?", (identity.binding_id, identity.delivery_id)).fetchone():
                raise ValueError("Superseded specification PR observation")
            cursor = db.execute("INSERT INTO occurrences(binding, identity, delivery) VALUES (?, ?, ?)", (identity.binding_id, encoded, identity.delivery_id))
            assert cursor.lastrowid is not None
            return CandidateTicket(identity, cursor.lastrowid)

    def invalidate(self, binding_id: str, *, family_conflict: bool = False) -> None:
        """Fence pending replies and reviews when authoritative evidence becomes unavailable."""
        with self._transaction(write=True) as db:
            row = self._current(db, binding_id)
            if row is not None and (row["identity"] is not None or family_conflict and row["findings"] != "conflicting-family"):
                db.execute("INSERT INTO occurrences(binding,findings) VALUES (?,?)", (binding_id, "conflicting-family" if family_conflict else ""))

    def family_pass_survives(self, ticket: CandidateTicket) -> bool:
        """A merged PR is no longer in the open inbox. Distinguish that absence from a superseding family observation."""
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM occurrences WHERE binding=? AND (identity IS NOT NULL OR findings='conflicting-family') ORDER BY generation DESC LIMIT 1",
                (ticket.identity.binding_id,),
            ).fetchone()
            return self._matches(row, ticket) and row["status"] == "ready"

    @staticmethod
    def _retain_family(db: sqlite3.Connection, ticket: CandidateTicket, status: str, family: CandidateFamilyReceipt | None) -> None:
        if not ticket.identity.family_digest and family is None:
            return
        if family is None or family.scope_digest() != ticket.identity.family_digest:
            raise ValueError("The family review receipt must match the exact occurrence")
        if family.scope.get("children"):
            if set(family.checks) != {"ownership", "contradictions", "dependencies"} or any(v not in {"validated", "blocked", "unresolved"} for v in family.checks.values()):
                raise ValueError("Incomplete family review receipt")
            if status == "ready" and any(v != "validated" for v in family.checks.values()):
                raise ValueError("A candidate cannot pass an incomplete family review")
        db.execute("INSERT OR REPLACE INTO candidate_family_reviews VALUES(?,?,?)", (ticket.generation, status, json.dumps(asdict(family), ensure_ascii=False, sort_keys=True)))

    def family_receipt(self, ticket: CandidateTicket) -> CandidateFamilyReceipt | None:
        """Read the recorded family checks and attributable sibling revisions even after supersession."""
        with self._transaction() as db:
            row = db.execute(
                "SELECT receipt FROM candidate_family_reviews r JOIN occurrences o ON r.generation=o.generation WHERE o.generation=? AND o.identity=? ORDER BY r.rowid DESC LIMIT 1",
                (ticket.generation, ticket.identity.encode()),
            ).fetchone()
            return CandidateFamilyReceipt(**json.loads(row["receipt"])) if row else None

    def record(self, ticket: CandidateTicket, status: str, findings: str, *, options: tuple[str, ...] = (), family: CandidateFamilyReceipt | None = None) -> bool:
        if status not in {"ready", "choice", "blocked"}:
            raise ValueError("Unsupported specification review outcome")
        if not isinstance(findings, str) or (status != "ready" and not findings.strip()):
            raise ValueError("A blocking assessment must identify its findings")
        if status == "choice":
            if len(options) < 2 or len(set(options)) != len(options) or not all(option.strip() for option in options):
                raise ValueError("A material decision requires distinct concrete alternatives")
        elif options:
            raise ValueError("Only an explicit decision can offer alternatives")
        encoded = json.dumps(options)
        with self._transaction(write=True) as db:
            row = self._current(db, ticket.identity.binding_id)
            if not self._matches(row, ticket):
                return False
            assert row is not None
            if row["status"] not in (None, "chosen"):
                return (row["status"], row["findings"], row["options"]) == (status, findings, encoded)
            self._retain_family(db, ticket, status, family)
            db.execute("UPDATE occurrences SET status = ?, findings = ?, options = ? WHERE generation = ?", (status, findings, encoded, ticket.generation))
            return True

    def record_repair(self, ticket: CandidateTicket, findings: str, docs: dict[int, str], *, scope_review: tuple[str, str] | None = None, decision: CandidateTicket | None = None, family: CandidateFamilyReceipt | None = None) -> bool:
        """Commit the repair verdict with the exact bytes to be sent for every member."""
        expected = {number for number, _, _ in ticket.identity.members}
        if not findings.strip() or set(docs) != expected or not all(type(number) is int and isinstance(document, str) and document.strip() for number, document in docs.items()):
            raise ValueError("A repair requires findings and the complete bound member documents")
        encoded = json.dumps(docs, sort_keys=True, separators=(",", ":"))
        with self._transaction(write=True) as db:
            row = self._current(db, ticket.identity.binding_id)
            if not self._matches(row, ticket):
                return False
            assert row is not None
            if row["status"] == "repair":
                payload = db.execute("SELECT documents FROM candidate_repairs WHERE generation = ?", (ticket.generation,)).fetchone()
                return bool(payload and payload["documents"] == encoded and row["findings"] == findings)
            if row["status"] not in (None, "chosen"):
                return False
            if decision and decision != ticket:
                # The controller's own finding can advance the delivery after an
                # authenticated choice. Link only that immediately preceding occurrence.
                prior = db.execute("SELECT * FROM occurrences WHERE binding = ? AND generation < ? ORDER BY generation DESC LIMIT 1", (ticket.identity.binding_id, ticket.generation)).fetchone()
                expected_identity = replace(decision.identity, delivery_id=ticket.identity.delivery_id, observation_revision=ticket.identity.observation_revision)
                if expected_identity != ticket.identity or not self._matches(prior, decision) or prior["status"] != "chosen":
                    return False
                db.execute("UPDATE occurrences SET predecessor = ? WHERE generation = ?", (decision.generation, ticket.generation))
            self._retain_family(db, ticket, "repair", family)
            db.execute("UPDATE occurrences SET status = 'repair', findings = ? WHERE generation = ?", (findings, ticket.generation))
            db.execute("INSERT INTO candidate_repairs(generation, documents) VALUES (?, ?)", (ticket.generation, encoded))
            if scope_review:
                db.execute("INSERT INTO amendment_repair_reviews VALUES (?,?,?)", (ticket.generation, *scope_review))
            return True

    def reviewed_repair(self, ticket: CandidateTicket, digest: str) -> bool:
        with self._transaction() as db:
            row = db.execute("SELECT evidence FROM amendment_repair_reviews WHERE generation = ? AND digest = ?", (ticket.generation, digest)).fetchone()
            return bool(row and row["evidence"] and self._matches(self._current(db, ticket.identity.binding_id), ticket))

    def repair_choice(self, ticket: CandidateTicket) -> Optional[CandidateChoice]:
        """Read only the authenticated decision linked when this repair was recorded."""
        with self._transaction() as db:
            row = self._current(db, ticket.identity.binding_id)
            if row is None or not self._matches(row, ticket) or row["status"] != "repair":
                return None
            if not row["source"]:
                row = db.execute("SELECT * FROM occurrences WHERE generation = ? AND binding = ? AND status = 'chosen'", (row["predecessor"], ticket.identity.binding_id)).fetchone()
            return CandidateChoice(row["selected"], row["source"]) if row and row["source"] else None

    def pending_repair(self, ticket: CandidateTicket) -> Optional[tuple[str, dict[int, str]]]:
        """Recover the original repair only while its exact reviewed occurrence is current."""
        with self._transaction() as db:
            row = db.execute(
                """SELECT current.*, payload.documents
                   FROM (SELECT * FROM occurrences WHERE binding = ? ORDER BY generation DESC LIMIT 1) AS current
                   JOIN candidate_repairs AS payload ON payload.generation = current.generation
                   WHERE current.status = 'repair'""",
                (ticket.identity.binding_id,),
            ).fetchone()
            if row is None or not self._matches(row, ticket):
                return None
            return row["findings"], {int(number): document for number, document in json.loads(row["documents"]).items()}

    @staticmethod
    def _used_source(db: sqlite3.Connection, source: str) -> bool:
        return db.execute("SELECT 1 FROM occurrences WHERE source = ? UNION ALL SELECT 1 FROM draft_choices WHERE source = ? LIMIT 1", (source, source)).fetchone() is not None

    def choose(self, ticket: CandidateTicket, option: str, source_identity: str) -> bool:
        """Accept only an offered option from authenticated owner intake for this occurrence."""
        if not source_identity.strip():
            raise ValueError("An explicit choice requires its attributable owner source")
        with self._transaction(write=True) as db:
            row = self._current(db, ticket.identity.binding_id)
            if not self._matches(row, ticket):
                return bool(row is not None and row["predecessor"] == ticket.generation and row["identity"] == ticket.identity.encode() and (row["selected"], row["source"]) == (option, source_identity))
            assert row is not None
            if row["status"] != "choice" or option not in json.loads(row["options"]):
                return False
            if self._used_source(db, source_identity):
                return False
            # Separate the post-choice generation from reviews started before
            # the owner replied, even when both evaluate the same Git commit.
            db.execute(
                "INSERT INTO occurrences(binding, identity, delivery, status, selected, source, predecessor) VALUES (?, ?, ?, 'chosen', ?, ?, ?)",
                (ticket.identity.binding_id, row["identity"], row["delivery"], option, source_identity, ticket.generation),
            )
            return True

    def status(self, ticket: CandidateTicket) -> Optional[str]:
        with self._transaction() as db:
            row = self._current(db, ticket.identity.binding_id)
            return row["status"] if row is not None and self._matches(row, ticket) else None

    def ready(self, ticket: CandidateTicket) -> bool:
        return self.status(ticket) == "ready"

    def choice(self, ticket: CandidateTicket) -> Optional[CandidateChoice]:
        with self._transaction() as db:
            row = self._current(db, ticket.identity.binding_id)
            if row is None or not self._matches(row, ticket) or row["source"] is None:
                return None
            return CandidateChoice(row["selected"], row["source"])

    def history(self, binding_id: str) -> tuple[CandidateReview, ...]:
        with self._transaction() as db:
            rows = db.execute("SELECT * FROM occurrences WHERE binding = ? AND status IS NOT NULL ORDER BY generation", (binding_id,))
            reviews = []
            for row in rows:
                fields = json.loads(row["identity"])
                fields["members"] = tuple(tuple(member) for member in fields["members"])
                ticket = CandidateTicket(CandidateIdentity(**fields), row["generation"])
                choice = CandidateChoice(row["selected"], row["source"]) if row["source"] else None
                reviews.append(CandidateReview(ticket, row["status"], row["findings"], tuple(json.loads(row["options"])), choice))
            return tuple(reviews)

    @staticmethod
    def _latest_draft(db: sqlite3.Connection, pair: str, attempt: str) -> Optional[sqlite3.Row]:
        return db.execute("SELECT * FROM draft_choices WHERE pair = ? AND attempt = ? ORDER BY generation DESC LIMIT 1", (pair, attempt)).fetchone()

    def offer_draft_choice(self, pair_identity: str, attempt: str, context_digest: str, findings: str, options: tuple[str, ...]) -> str:
        """Retain concrete alternatives before a draft exists; only the current offer accepts replies."""
        if not all(value.strip() for value in (pair_identity, attempt, context_digest, findings)) or len(options) < 2 or len(set(options)) != len(options) or not all(option.strip() for option in options):
            raise ValueError("A draft choice requires an identified draft, decision and distinct alternatives")
        encoded = json.dumps(options)
        with self._transaction(write=True) as db:
            row = self._latest_draft(db, pair_identity, attempt)
            if row and (row["context"], row["findings"], row["options"]) == (context_digest, findings, encoded):
                return row["request"]
            request = uuid.uuid4().hex
            db.execute("INSERT INTO draft_choices(pair, attempt, context, request, findings, options) VALUES (?, ?, ?, ?, ?, ?)", (pair_identity, attempt, context_digest, request, findings, encoded))
            return request

    def choose_draft(self, request_id: str, context_digest: str, option: str, source_identity: str) -> bool:
        """Record one attributable owner reply against the outstanding exact-context offer."""
        if not source_identity.strip():
            raise ValueError("An explicit choice requires its attributable owner source")
        with self._transaction(write=True) as db:
            request = db.execute("SELECT pair, attempt FROM draft_choices WHERE request = ?", (request_id,)).fetchone()
            if request is None:
                return False
            current = self._latest_draft(db, request["pair"], request["attempt"])
            if current is None or (current["request"], current["context"]) != (request_id, context_digest) or option not in json.loads(current["options"]):
                return False
            if current["source"] is not None:
                return (option, source_identity) == (current["selected"], current["source"])
            if self._used_source(db, source_identity):
                return False
            db.execute("UPDATE draft_choices SET selected = ?, source = ? WHERE request = ?", (option, source_identity, request_id))
            return True

    def draft_choice(self, pair_identity: str, attempt: str, context_digest: str) -> Optional[CandidateChoice]:
        """Observe fresh drafting inputs; a superseded choice stays in history even on A-B-A."""
        if not all(value.strip() for value in (pair_identity, attempt, context_digest)):
            raise ValueError("Incomplete drafting context")
        with self._transaction(write=True) as db:
            current = self._latest_draft(db, pair_identity, attempt)
            if current is None or current["context"] != context_digest:
                db.execute("INSERT INTO draft_choices(pair, attempt, context) VALUES (?, ?, ?)", (pair_identity, attempt, context_digest))
                return None
            return CandidateChoice(current["selected"], current["source"]) if current["source"] else None

    def pending_draft(self, pair_identity: str, attempt: str, context_digest: str) -> Optional[tuple[str, str, tuple[str, ...]]]:
        """Return the unanswered offer for the current draft inputs, including its reply address."""
        with self._transaction() as db:
            current = self._latest_draft(db, pair_identity, attempt)
            if current is None or current["context"] != context_digest or not current["request"] or current["source"] is not None:
                return None
            return current["request"], current["findings"], tuple(json.loads(current["options"]))
