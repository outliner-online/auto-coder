"""Durable, revision-specific review evidence for specification PR candidates."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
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

    @property
    def is_repair_approval(self) -> bool:
        return self.option.startswith(_APPROVE_REPAIR)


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


_APPROVE_REPAIR = "Approve amendment repair SHA-256 "


def repair_option(document: str) -> str:
    return _APPROVE_REPAIR + hashlib.sha256(document.encode()).hexdigest()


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
                CREATE TABLE IF NOT EXISTS amendment_decision_intents (
                    generation INTEGER PRIMARY KEY REFERENCES candidate_repairs(generation),
                    scope TEXT NOT NULL, tree_sha TEXT NOT NULL, source_digest TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS amendment_decision_publications (
                    generation INTEGER PRIMARY KEY REFERENCES candidate_repairs(generation),
                    scope TEXT NOT NULL, successor TEXT NOT NULL, source_digest TEXT NOT NULL,
                    UNIQUE(scope, successor)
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

    @classmethod
    @contextmanager
    def inspect_initial_review(cls, pair_identity: str, attempt: str, issue: int, binding_id: str) -> Iterator[bool]:
        """Keep the publication evidence and latest review stable through an ordered withdrawal."""
        # A missing database cannot prove the absence of a passing review.
        with closing(sqlite3.connect(cls.default_path().as_uri() + "?mode=rw", uri=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            pins = db.execute("SELECT pair,members,product_sha FROM source_pins WHERE attempt=?", (attempt,)).fetchall()
            if len(pins) != 1 or pins[0][0] != pair_identity or json.loads(pins[0][1]) != [issue] or not _COMMIT.fullmatch(pins[0][2]):
                raise ValueError("Initial publication source evidence is missing or conflicting")
            if db.execute("SELECT 1 FROM amendment_publications WHERE binding=?", (binding_id,)).fetchone():
                raise ValueError("An amendment cannot be withdrawn by initial cancellation")
            review = db.execute("SELECT status FROM occurrences WHERE binding=? AND status IS NOT NULL ORDER BY generation DESC LIMIT 1", (binding_id,)).fetchone()
            if review and review[0] not in {"ready", "blocked", "repair", "choice", "chosen"}:
                raise ValueError("Unrecognized candidate review disposition")
            yield bool(review and review[0] == "ready")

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

    @staticmethod
    def _proposal(db: sqlite3.Connection, ticket: CandidateTicket) -> Optional[str]:
        row = db.execute(
            """SELECT o.options, r.documents FROM occurrences o JOIN candidate_repairs r USING(generation)
               WHERE o.generation = ? AND o.identity = ? AND o.status = 'choice'""",
            (ticket.generation, ticket.identity.encode()),
        ).fetchone()
        if not row or len(ticket.identity.members) != 1:
            return None
        try:
            docs = json.loads(row["documents"])
        except (TypeError, ValueError):
            return None
        key = str(ticket.identity.members[0][0])
        if not isinstance(docs, dict) or set(docs) != {key} or not isinstance(docs[key], str):
            return None
        return docs[key] if repair_option(docs[key]) in json.loads(row["options"]) else None

    def repair_proposal(self, ticket: CandidateTicket) -> Optional[str]:
        """Retrieve the exact document offered to authenticated intake for this ticket."""
        with self._transaction() as db:
            return self._proposal(db, ticket)

    def record(self, ticket: CandidateTicket, status: str, findings: str, *, options: tuple[str, ...] = (), proposal: str | None = None, family: CandidateFamilyReceipt | None = None) -> bool:
        if status not in {"ready", "choice", "blocked"}:
            raise ValueError("Unsupported specification review outcome")
        if not isinstance(findings, str) or (status != "ready" and not findings.strip()):
            raise ValueError("A blocking assessment must identify its findings")
        if status == "choice":
            if len(options) < 2 or len(set(options)) != len(options) or not all(option.strip() for option in options):
                raise ValueError("A material decision requires distinct concrete alternatives")
        elif options:
            raise ValueError("Only an explicit decision can offer alternatives")
        if proposal is not None and (len(ticket.identity.members) != 1 or repair_option(proposal) not in options):
            raise ValueError("Repair proposal must match a single member and its offered digest")
        encoded = json.dumps(options)
        with self._transaction(write=True) as db:
            row = self._current(db, ticket.identity.binding_id)
            if not self._matches(row, ticket):
                return False
            assert row is not None
            if row["status"] not in (None, "chosen"):
                return (row["status"], row["findings"], row["options"]) == (status, findings, encoded)
            if proposal is not None:
                payload = json.dumps({ticket.identity.members[0][0]: proposal})
                db.execute("INSERT INTO candidate_repairs VALUES (?, ?)", (ticket.generation, payload))
            self._retain_family(db, ticket, status, family)
            db.execute("UPDATE occurrences SET status = ?, findings = ?, options = ? WHERE generation = ?", (status, findings, encoded, ticket.generation))
            return True

    def record_repair(self, ticket: CandidateTicket, findings: str, docs: dict[int, str], *, scope_review: tuple[str, str] | None = None, family: CandidateFamilyReceipt | None = None) -> bool:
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

    def _approved(self, db: sqlite3.Connection, row: sqlite3.Row, ticket: CandidateTicket, document: str) -> bool:
        if row["status"] != "repair" or not row["source"] or not row["predecessor"]:
            return False
        if row["selected"] != repair_option(document) or self._proposal(db, CandidateTicket(ticket.identity, row["predecessor"])) != document:
            return False
        saved = db.execute("SELECT documents FROM candidate_repairs WHERE generation = ?", (ticket.generation,)).fetchone()
        return saved is not None and json.loads(saved["documents"]) == {str(ticket.identity.members[0][0]): document}

    def approved_repair(self, ticket: CandidateTicket, document: str) -> bool:
        """Only the authenticated successor of the exact offer may send the saved bytes."""
        with self._transaction() as db:
            row = self._current(db, ticket.identity.binding_id)
            return row is not None and self._matches(row, ticket) and self._approved(db, row, ticket, document)

    def prepare_decision_publication(self, ticket: CandidateTicket, document: str, scope: str, tree: str, sending: bool) -> str:
        """Persist the exact planned tree and a retry-stable request marker before CAS."""
        with self._transaction(write=True) as db:
            row = self._current(db, ticket.identity.binding_id)
            if row is None or not self._matches(row, ticket) or not self._approved(db, row, ticket, document) or not _COMMIT.fullmatch(tree):
                raise ValueError("Cannot prepare a superseded or unapproved amendment repair")
            values = (ticket.generation, scope, tree, hashlib.sha256(row["source"].encode()).hexdigest())
            if sending:
                db.execute("INSERT OR IGNORE INTO amendment_decision_intents VALUES (?, ?, ?, ?, ?)", (*values, uuid.uuid4().hex))
            intent = db.execute("SELECT request_id FROM amendment_decision_intents WHERE generation=? AND scope=? AND tree_sha=? AND source_digest=?", values).fetchone()
            if not intent:
                raise ValueError("Missing or conflicting amendment publication intent")
            return intent["request_id"]

    def pending_decision_publication(self, binding: str, scope: str) -> tuple[CandidateTicket, str, str] | None:
        """Only an uninterrupted selected occurrence may recover an unacknowledged write."""
        with self._transaction() as db:
            row = db.execute(
                """SELECT o.*, i.tree_sha, i.request_id FROM occurrences o
                   JOIN amendment_decision_intents i USING(generation)
                   LEFT JOIN amendment_decision_publications p USING(generation)
                   WHERE o.generation=(SELECT MAX(generation) FROM occurrences WHERE binding=?)
                     AND i.scope=? AND p.generation IS NULL""",
                (binding, scope),
            ).fetchone()
            return (self._ticket(row), row["tree_sha"], row["request_id"]) if row else None

    def confirm_decision_publication(self, ticket: CandidateTicket, document: str, scope: str, successor: str) -> None:
        """Link a confirmed native write to the existing selection without copying its payload."""
        with self._transaction(write=True) as db:
            row = self._current(db, ticket.identity.binding_id)
            if row is None or not self._matches(row, ticket) or not self._approved(db, row, ticket, document) or not _COMMIT.fullmatch(successor) or successor == ticket.identity.head_sha:
                raise ValueError("Cannot confirm a superseded or unapproved amendment repair")
            values = (ticket.generation, scope, successor, hashlib.sha256(row["source"].encode()).hexdigest())
            if not db.execute("SELECT 1 FROM amendment_decision_intents WHERE generation=? AND scope=? AND source_digest=?", (ticket.generation, scope, values[3])).fetchone():
                raise ValueError("Unverified amendment publication intent")
            db.execute("INSERT OR IGNORE INTO amendment_decision_publications VALUES (?, ?, ?, ?)", values)
            if not db.execute("SELECT 1 FROM amendment_decision_publications WHERE generation=? AND scope=? AND successor=? AND source_digest=?", values).fetchone():
                raise ValueError("Conflicting amendment decision publication")

    def published_decision(self, scope: str, successor: str, document: str) -> dict[str, str | int] | None:
        """Revalidate the historical offer and authenticated selection for this exact head."""
        with self._transaction() as db:
            row = db.execute(
                """SELECT o.*, p.source_digest FROM amendment_decision_publications p
                   JOIN occurrences o USING(generation) WHERE p.scope=? AND p.successor=?""",
                (scope, successor),
            ).fetchone()
            if row is None:
                return None
            ticket = self._ticket(row)
            if not self._approved(db, row, ticket, document) or hashlib.sha256(row["source"].encode()).hexdigest() != row["source_digest"]:
                raise ValueError("Published amendment decision no longer matches its source or document")
            return {
                "binding_id": ticket.identity.binding_id,
                "issue": ticket.identity.members[0][0],
                "selection_generation": ticket.generation,
                "source_sha256": row["source_digest"],
                "parent_head": ticket.identity.head_sha,
                "candidate_head": successor,
                "document_sha256": hashlib.sha256(document.encode()).hexdigest(),
            }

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
            offered = json.loads(row["options"])
            if row["status"] != "choice" or option not in offered:
                return False
            if self._used_source(db, source_identity):
                return False
            # Promote the offered payload atomically with the authenticated
            # reply. A selected digest alone cannot manufacture a repair.
            status, findings = "chosen", ""
            if any(item.startswith(_APPROVE_REPAIR) for item in offered):
                proposal = self._proposal(db, ticket)
                if proposal is None:
                    return False
                if option == repair_option(proposal):
                    status, findings = "repair", row["findings"]
                else:
                    status, findings = "blocked", "Owner declined the proposed amendment repair."
            cursor = db.execute(
                "INSERT INTO occurrences(binding, identity, delivery, status, findings, selected, source, predecessor) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ticket.identity.binding_id, row["identity"], row["delivery"], status, findings, option, source_identity, ticket.generation),
            )
            if status == "repair":
                db.execute("INSERT INTO candidate_repairs SELECT ?, documents FROM candidate_repairs WHERE generation = ?", (cursor.lastrowid, ticket.generation))
                db.execute("INSERT INTO candidate_family_reviews SELECT ?, 'repair', receipt FROM candidate_family_reviews WHERE generation = ? AND status = 'choice'", (cursor.lastrowid, ticket.generation))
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

    @staticmethod
    def _ticket(row: sqlite3.Row) -> CandidateTicket:
        fields = json.loads(row["identity"])
        fields["members"] = tuple(tuple(member) for member in fields["members"])
        return CandidateTicket(CandidateIdentity(**fields), row["generation"])

    def history(self, binding_id: str) -> tuple[CandidateReview, ...]:
        with self._transaction() as db:
            rows = db.execute("SELECT * FROM occurrences WHERE binding = ? AND status IS NOT NULL ORDER BY generation", (binding_id,))
            reviews = []
            for row in rows:
                ticket = self._ticket(row)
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
