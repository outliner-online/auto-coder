"""The single ordering authority for managed work, its specification, and terminal decisions."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from .issue_destination import implementation_branch
from .objective_evidence import submitted_native_issue_id
from .specification_artifact import canonical_specification_path
from .specification_candidate_state import CandidateIdentity, CandidateTicket
from .specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair, SpecificationPairStore, specification_pair_identity
from .workflow_pr_binding import WorkflowPrBinding, WorkflowPrBindingRepository, WorkflowPrPurpose

if TYPE_CHECKING:
    from .managed_family import OperatorAmendment


class WorkConflict(ValueError):
    """The supplied operation cannot take effect at the current work generation."""


def _encoded(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _commit(value: str) -> bool:
    return bool(re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", value))


def _key(repository: str, number: int) -> tuple[str, int]:
    if not repository.strip() or type(number) is not int or number < 1:
        raise ValueError("A qualified implementation Issue is required")
    return repository.casefold(), number


def _pair(raw: str) -> ResolvedSpecificationPair:
    data = json.loads(raw)
    return ResolvedSpecificationPair(ResolvedRepositoryIdentity(**data["implementation"]), ResolvedRepositoryIdentity(**data["specification"]), data["configured_specification_repository"])


def _binding(raw: str) -> WorkflowPrBinding:
    data = json.loads(raw)
    data["members"] = tuple(data["members"])
    data["member_family_issues"] = tuple(tuple(item) for item in data["member_family_issues"])
    return WorkflowPrBinding(**data)


def _ticket(raw: str) -> CandidateTicket:
    data = json.loads(raw)
    inputs = data["identity"]
    inputs["members"] = tuple(tuple(item) for item in inputs["members"])
    return CandidateTicket(CandidateIdentity(**inputs), data["generation"])


@dataclass(frozen=True)
class AdoptedRevision:
    adoption_id: str
    repository: str
    issue_number: int
    pair: ResolvedSpecificationPair
    specification_repository: str
    pr_number: int
    head_sha: str
    commit: str
    path: str


@dataclass(frozen=True)
class SpecificationMirrorReceipt:
    adoption: str
    section_digest: str
    body_digest: str


@dataclass(frozen=True)
class SpecOperation:
    binding: WorkflowPrBinding
    pair: ResolvedSpecificationPair
    state: str
    ticket: CandidateTicket | None
    member_digests: dict[int, str]
    reason: str
    result_sha: str


@dataclass(frozen=True)
class InitialWithdrawal:
    pr_number: int
    head_sha: str
    owner_evidence: str

    def __post_init__(self) -> None:
        if type(self.pr_number) is not int or self.pr_number < 1 or not _commit(self.head_sha) or not self.owner_evidence.strip():
            raise WorkConflict("Withdrawal requires the exact specification PR, full head SHA and owner approval reference")


@dataclass(frozen=True)
class SpecificationMergeAttempt:
    repository: str
    pr_number: int
    head_sha: str
    generation: int
    attempt_id: str


@dataclass(frozen=True)
class FinalTarget:
    kind: str
    repository: str
    branch: str
    sha: str
    pr_number: int | None = None
    binding_id: str = ""
    verification_id: str = ""


@dataclass(frozen=True)
class FinalReservation:
    request_id: str
    token: str
    repository: str
    issue_number: int
    adoption_id: str
    target: FinalTarget
    state: str
    reason: str
    effect_identity: str


@dataclass(frozen=True)
class TerminalDecision:
    repository: str
    issue_number: int
    kind: str
    request_id: str
    adoption_id: str | None
    target: FinalTarget | None
    result_sha: str
    reason: str


@dataclass(frozen=True)
class WorkSuccessor:
    request_id: str
    pair: ResolvedSpecificationPair
    prior: int
    issue: int
    prior_request: str
    prior_native_id: int
    native_id: int

    def url(self, number: int) -> str:
        return f"https://github.com/{self.pair.implementation.canonical_name}/issues/{number}"


def _successor(row: sqlite3.Row) -> WorkSuccessor:
    return WorkSuccessor(row["request"], _pair(row["pair_json"]), row["prior"], row["issue"], row["prior_request"], row["prior_native_id"], row["native_id"])


@dataclass(frozen=True)
class ProductMergeApproval:
    issue: int
    adoption: str
    generation: int
    target: FinalTarget
    base_sha: str
    gates: str


@dataclass(frozen=True)
class WorkState:
    repository: str
    issue_number: int
    generation: int
    adopted: AdoptedRevision | None
    hold: str | None
    reservation: str | None
    terminal: TerminalDecision | None


def _spec(row: sqlite3.Row) -> SpecOperation:
    digests = {int(n): value for n, value in json.loads(row["digests"]).items()}
    return SpecOperation(_binding(row["binding_json"]), _pair(row["pair_json"]), row["state"], _ticket(row["ticket"]) if row["ticket"] else None, digests, row["reason"], row["result_sha"])


def _final(row: sqlite3.Row) -> FinalReservation:
    return FinalReservation(row["request"], row["token"], row["repo"], row["issue"], row["adoption"], FinalTarget(**json.loads(row["target"])), row["state"], row["reason"], row["effect"])


def _terminal(row: sqlite3.Row) -> TerminalDecision:
    target = FinalTarget(**json.loads(row["target"])) if row["target"] else None
    return TerminalDecision(row["repo"], row["issue"], row["kind"], row["request"], row["adoption"], target, row["result_sha"], row["reason"])


def _revision(row: sqlite3.Row) -> AdoptedRevision:
    pair = _pair(row["pair_json"])
    return AdoptedRevision(row["adoption"], row["repo"], row["issue"], pair, pair.specification.canonical_name, row["pr"], row["head_sha"], row["result_sha"], row["path"])


class WorkStateStore:
    """Every conflicting decision commits against the same per-work rows. All I/O inside a transaction is local."""

    def __init__(self, path: Path | None = None, *, existing: bool = False) -> None:
        self.path = path or Path.home() / ".auto-coder" / "specification_work.sqlite3"
        if existing:
            if not self.path.is_file():
                raise WorkConflict("Existing work database is required")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS work (
                    repo TEXT NOT NULL, issue INTEGER NOT NULL, generation INTEGER NOT NULL DEFAULT 0,
                    pair_json TEXT, adoption TEXT, hold TEXT, reservation TEXT, terminal TEXT,
                    PRIMARY KEY(repo, issue)
                );
                CREATE TABLE IF NOT EXISTS specifications (
                    id TEXT PRIMARY KEY, binding_json TEXT NOT NULL, pair_json TEXT NOT NULL, state TEXT NOT NULL,
                    ticket TEXT, digests TEXT NOT NULL DEFAULT '{}', reason TEXT NOT NULL DEFAULT '', result_sha TEXT NOT NULL DEFAULT ''
                );
                CREATE UNIQUE INDEX IF NOT EXISTS specification_attempt ON specifications(
                    lower(json_extract(binding_json, '$.implementation_repository')), json_extract(binding_json, '$.publication_attempt')
                );
                CREATE TABLE IF NOT EXISTS specification_merge_attempts (
                    binding TEXT NOT NULL, generation INTEGER NOT NULL, attempt_id TEXT NOT NULL, repository TEXT NOT NULL,
                    pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY(repository, pr_number, generation, attempt_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS possible_specification_merge ON specification_merge_attempts(binding) WHERE state='possible';
                CREATE TABLE IF NOT EXISTS adoptions (
                    seq INTEGER PRIMARY KEY, adoption TEXT NOT NULL, repo TEXT NOT NULL, issue INTEGER NOT NULL,
                    pair_json TEXT NOT NULL, pr INTEGER NOT NULL, head_sha TEXT NOT NULL, result_sha TEXT NOT NULL, path TEXT NOT NULL,
                    UNIQUE(repo, issue, adoption)
                );
                CREATE TABLE IF NOT EXISTS adopted_specification_mirrors (
                    repo TEXT NOT NULL, issue INTEGER NOT NULL,
                    confirmed TEXT, sending TEXT, PRIMARY KEY(repo, issue)
                );
                CREATE TABLE IF NOT EXISTS unsent_product_attempts (request TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS product_merge_approvals (
                    repo TEXT NOT NULL, pr INTEGER NOT NULL, approval TEXT NOT NULL, PRIMARY KEY(repo,pr)
                );
                CREATE TABLE IF NOT EXISTS finalizations (
                    request TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE, repo TEXT NOT NULL, issue INTEGER NOT NULL,
                    adoption TEXT NOT NULL, target TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', effect TEXT NOT NULL DEFAULT ''
                );
                CREATE UNIQUE INDEX IF NOT EXISTS final_effect ON finalizations(effect) WHERE effect != '';
                CREATE TABLE IF NOT EXISTS retired_verifications (
                    repo TEXT NOT NULL, issue INTEGER NOT NULL, verification TEXT NOT NULL, request TEXT NOT NULL,
                    PRIMARY KEY(repo,issue,verification)
                );
                CREATE TABLE IF NOT EXISTS terminal (
                    repo TEXT NOT NULL, issue INTEGER NOT NULL, kind TEXT NOT NULL, request TEXT NOT NULL UNIQUE, adoption TEXT,
                    target TEXT, result_sha TEXT NOT NULL, reason TEXT NOT NULL,
                    PRIMARY KEY(repo, issue)
                );
                CREATE TABLE IF NOT EXISTS work_issue_identities (
                    repo TEXT NOT NULL, issue INTEGER NOT NULL, native_id INTEGER NOT NULL UNIQUE, PRIMARY KEY(repo,issue)
                );
                CREATE TABLE IF NOT EXISTS initial_specification_withdrawals (
                    request TEXT PRIMARY KEY, binding TEXT NOT NULL UNIQUE, pr_number INTEGER NOT NULL,
                    head_sha TEXT NOT NULL, owner_evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS work_successors (
                    request TEXT PRIMARY KEY, repo TEXT NOT NULL, prior INTEGER NOT NULL, issue INTEGER NOT NULL,
                    prior_request TEXT NOT NULL, prior_native_id INTEGER NOT NULL, native_id INTEGER NOT NULL,
                    pair_json TEXT NOT NULL, UNIQUE(repo,issue)
                );
                CREATE TABLE IF NOT EXISTS implementation_contract_attempts (
                    repo TEXT NOT NULL, issue INTEGER NOT NULL, attempt TEXT NOT NULL, incarnation TEXT NOT NULL,
                    adoption TEXT NOT NULL, PRIMARY KEY(repo, issue, attempt, incarnation)
                );
                CREATE TABLE IF NOT EXISTS implementation_contract_prs (
                    repo TEXT NOT NULL, pr INTEGER NOT NULL, binding TEXT NOT NULL, issue INTEGER NOT NULL,
                    PRIMARY KEY(repo, pr)
                );
                """)

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def _work(db: sqlite3.Connection, repo: str, number: int) -> WorkState:
        key = _key(repo, number)
        row = db.execute("SELECT * FROM work WHERE repo=? AND issue=?", key).fetchone()
        if row is None:
            return WorkState(*key, 0, None, None, None, None)
        adopted = _revision(db.execute("SELECT * FROM adoptions WHERE repo=? AND issue=? AND adoption=?", (*key, row["adoption"])).fetchone()) if row["adoption"] else None
        terminal = _terminal(db.execute("SELECT * FROM terminal WHERE repo=? AND issue=?", key).fetchone()) if row["terminal"] else None
        return WorkState(*key, row["generation"], adopted, row["hold"], row["reservation"], terminal)

    def work(self, repository: str, issue_number: int) -> WorkState:
        with self._transaction() as db:
            return self._work(db, repository, issue_number)

    def terminal_work(self, repository: str) -> tuple[WorkState, ...]:
        """Find terminal Issues even when their implementation PR and Issue have already closed."""
        with self._transaction() as db:
            return tuple(self._work(db, repository, row["issue"]) for row in db.execute("SELECT issue FROM work WHERE repo=? AND terminal IS NOT NULL ORDER BY issue", (repository.casefold(),)))

    def history(self, repository: str, issue_number: int) -> tuple[AdoptedRevision, ...]:
        with self._transaction() as db:
            return tuple(_revision(row) for row in db.execute("SELECT * FROM adoptions WHERE repo=? AND issue=? ORDER BY seq", _key(repository, issue_number)))

    def observe_issue_id(self, repository: str, issue_number: int, native_id: int) -> None:
        """Pin the first verified native destination for later operator and projection replays."""
        with self._transaction(write=True) as db:
            key = _key(repository, issue_number)
            if not db.execute("SELECT 1 FROM work WHERE repo=? AND issue=?", key).fetchone():
                raise WorkConflict("Cannot pin a native Issue identity for absent work")
            self._identify_issue(db, *key, native_id)

    @staticmethod
    def _native_issue_id(db: sqlite3.Connection, key: tuple[str, int]) -> int | None:
        row = db.execute("SELECT native_id FROM work_issue_identities WHERE repo=? AND issue=?", key).fetchone()
        return int(row["native_id"]) if row else None

    def native_issue_id(self, repository: str, issue_number: int) -> int | None:
        with self._transaction() as db:
            return self._native_issue_id(db, _key(repository, issue_number))

    @classmethod
    def _known_issue_id(cls, db: sqlite3.Connection, key: tuple[str, int]) -> int | None:
        known = {cls._native_issue_id(db, key)}
        rows = db.execute("SELECT s.ticket FROM adoptions a JOIN specifications s ON s.id=a.adoption WHERE a.repo=? AND a.issue=? AND s.ticket IS NOT NULL", key)
        for row in rows:
            known.update(submitted_native_issue_id(source) for number, _, source in _ticket(row["ticket"]).identity.members if number == key[1])
        known.discard(None)
        if len(known) > 1:
            raise WorkConflict("Historical submissions identify different native product Issues")
        return next(iter(known), None)

    def known_issue_id(self, repository: str, issue_number: int) -> int | None:
        """Recover the native ID from submitted adoption evidence and any earlier operator or projection pin."""
        with self._transaction() as db:
            return self._known_issue_id(db, _key(repository, issue_number))

    def ordered_pair(self, repository: str, issue_number: int) -> ResolvedSpecificationPair | None:
        with self._transaction() as db:
            row = db.execute("SELECT pair_json FROM work WHERE repo=? AND issue=?", _key(repository, issue_number)).fetchone()
            return _pair(row["pair_json"]) if row and row["pair_json"] else None

    def predecessor_url(self, repository: str, issue_number: int) -> str | None:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM work_successors WHERE repo=? AND issue=?", _key(repository, issue_number)).fetchone()
            if not row:
                return None
            edge = _successor(row)
            return edge.url(edge.prior)

    def successor_urls(self, repository: str, issue_number: int) -> tuple[str, ...]:
        with self._transaction() as db:
            edges = (_successor(row) for row in db.execute("SELECT * FROM work_successors WHERE repo=? AND prior=? ORDER BY issue", _key(repository, issue_number)))
            return tuple(edge.url(edge.issue) for edge in edges)

    def successor_request(self, request_id: str) -> WorkSuccessor | None:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM work_successors WHERE request=?", (request_id,)).fetchone()
            return _successor(row) if row else None

    @classmethod
    def _identify_issue(cls, db: sqlite3.Connection, repo: str, issue: int, native_id: int) -> None:
        if type(native_id) is not int or native_id <= 0:
            raise WorkConflict("The native Issue ID is unavailable")
        key = _key(repo, issue)
        if cls._known_issue_id(db, key) not in (None, native_id):
            raise WorkConflict("The native Issue identity conflicts with previously ordered work")
        db.execute("INSERT OR IGNORE INTO work_issue_identities VALUES(?,?,?)", (*key, native_id))
        row = db.execute("SELECT native_id FROM work_issue_identities WHERE repo=? AND issue=?", key).fetchone()
        if not row or row["native_id"] != native_id:
            raise WorkConflict("The native Issue identity conflicts with previously ordered work")

    def register_successor(self, edge: WorkSuccessor, pairs: SpecificationPairStore) -> WorkSuccessor:
        """Atomically pin the fresh Issue's pair, ordered generation and immutable prior-decision edge."""
        repo = edge.pair.implementation.canonical_name
        key = _key(repo, edge.issue)
        if not edge.request_id.strip() or edge.prior == edge.issue or edge.prior_native_id == edge.native_id:
            raise WorkConflict("The successor requires a distinct Issue and explicit request")
        # Both authorities are local SQLite databases. Ordinary admission and an operator
        # registering a successor must observe the same immutable repository assignment.
        with self._transaction(write=True) as db:
            db.execute("ATTACH DATABASE ? AS pair_authority", (str(pairs.path),))
            existing = db.execute("SELECT * FROM work_successors WHERE request=?", (edge.request_id,)).fetchone()
            if existing:
                if _successor(existing) != edge:
                    raise WorkConflict("The successor request already identifies different work")
                return edge
            if db.execute("SELECT 1 FROM terminal WHERE request=? UNION SELECT 1 FROM finalizations WHERE request=?", (edge.request_id, edge.request_id)).fetchone():
                raise WorkConflict("The successor request already identifies a disposition")
            prior = self._work(db, repo, edge.prior).terminal
            if not prior or prior.request_id != edge.prior_request:
                raise WorkConflict("The predecessor has no matching ordered terminal disposition")
            if db.execute("SELECT 1 FROM work WHERE repo=? AND issue=?", key).fetchone() or db.execute("SELECT 1 FROM implementation_contract_prs WHERE repo=? AND issue=?", key).fetchone():
                raise WorkConflict("The proposed successor already has independent work history")
            pair_json = _encoded(asdict(edge.pair))
            previous_pair = db.execute("SELECT pair_json FROM work WHERE repo=? AND issue=?", _key(repo, edge.prior)).fetchone()["pair_json"]
            if previous_pair and previous_pair != pair_json:
                raise WorkConflict("The predecessor's repository pair changed")
            self._identify_issue(db, repo, edge.prior, edge.prior_native_id)
            self._identify_issue(db, repo, edge.issue, edge.native_id)
            if pairs.bind_in_transaction(db, edge.issue, edge.request_id, edge.pair) != edge.pair:
                raise WorkConflict("The successor's immutable repository pair conflicts with the predecessor")
            db.execute("INSERT INTO work(repo,issue,generation,pair_json) VALUES(?,?,1,?)", (*key, pair_json))
            db.execute("INSERT INTO work_successors VALUES(?,?,?,?,?,?,?,?)", (edge.request_id, key[0], edge.prior, edge.issue, edge.prior_request, edge.prior_native_id, edge.native_id, pair_json))
            return edge

    def specification_publications(self, repository: str, issue_number: int) -> tuple[WorkflowPrBinding, ...]:
        """Retain published proposals and amendments even when they never became an adoption."""
        repo, issue = _key(repository, issue_number)
        with self._transaction() as db:
            rows = db.execute(
                """SELECT binding_json FROM specifications WHERE lower(json_extract(binding_json,'$.implementation_repository'))=?
                   AND json_extract(binding_json,'$.pr_number') IS NOT NULL
                   AND EXISTS (SELECT 1 FROM json_each(binding_json,'$.members') WHERE value=?) ORDER BY rowid""",
                (repo, issue),
            )
            return tuple(_binding(row["binding_json"]) for row in rows)

    def pin_implementation_attempt(self, revision: AdoptedRevision, attempt: str, incarnation: str, *, require_existing: bool = False) -> None:
        """Bind an attributable controller attempt exactly once against the active adoption."""
        if not attempt.strip() or not incarnation.strip():
            raise WorkConflict("The implementation attempt or execution incarnation is missing")
        with self._transaction(write=True) as db:
            state = self._work(db, revision.repository, revision.issue_number)
            if state.adopted != revision or state.terminal:
                raise WorkConflict("The active implementation specification changed")
            key = (*_key(revision.repository, revision.issue_number), attempt, incarnation)
            if not require_existing:
                db.execute("INSERT OR IGNORE INTO implementation_contract_attempts VALUES(?,?,?,?,?)", (*key, revision.adoption_id))
            row = db.execute("SELECT adoption FROM implementation_contract_attempts WHERE repo=? AND issue=? AND attempt=? AND incarnation=?", key).fetchone()
            if row is None:
                raise WorkConflict("The resumed implementation execution has no recorded specification")
            if row["adoption"] != revision.adoption_id:
                raise WorkConflict("A different specification is pinned to this implementation attempt")

    def implementation_attempt_adoption(self, repository: str, issue: int, attempt: str, incarnation: str) -> str | None:
        """Read the original immutable provider receipt after reservation or terminal delivery."""
        with self._transaction() as db:
            row = db.execute("SELECT adoption FROM implementation_contract_attempts WHERE repo=? AND issue=? AND attempt=? AND incarnation=?", (*_key(repository, issue), attempt, incarnation)).fetchone()
            return str(row["adoption"]) if row else None

    def retained_implementation_binding(self, repository: str, pr_number: int) -> str | None:
        with self._transaction() as db:
            row = db.execute("SELECT binding FROM implementation_contract_prs WHERE repo=? AND pr=?", _key(repository, pr_number)).fetchone()
            return row["binding"] if row else None

    def retained_product_prs(self, repository: str, issue_number: int) -> tuple[int, ...]:
        with self._transaction() as db:
            return tuple(row["pr"] for row in db.execute("SELECT pr FROM implementation_contract_prs WHERE repo=? AND issue=? ORDER BY pr", _key(repository, issue_number)))

    def retained_implementation_work(self, repository: str, issue_number: int) -> bool:
        """Only an implementation attempt or publication can predate branch selection.

        The engine pins the adoption for its slot *before* provider selection,
        including on an invalid field or a transient read failure. A slot alone
        has never entered a provider. Each real handoff pins a separate attempt.
        """
        key = _key(repository, issue_number)
        with self._transaction() as db:
            return db.execute("SELECT 1 FROM implementation_contract_attempts WHERE repo=? AND issue=? AND attempt<>'slot-execution' UNION ALL SELECT 1 FROM implementation_contract_prs WHERE repo=? AND issue=? LIMIT 1", (*key, *key)).fetchone() is not None

    def retain_implementation_binding(self, binding: WorkflowPrBinding) -> None:
        """Remember a verified P role, even if its mutable role ledger becomes incomplete."""
        if binding.state != "confirmed" or binding.purpose != WorkflowPrPurpose.IMPLEMENTATION.value or binding.pr_number is None or len(binding.members) != 1:
            raise WorkConflict("An attributable confirmed implementation PR is required")
        key = _key(binding.repository, binding.pr_number)
        with self._transaction(write=True) as db:
            db.execute("INSERT OR IGNORE INTO implementation_contract_prs VALUES(?,?,?,?)", (*key, binding.binding_id, binding.members[0]))
            row = db.execute("SELECT binding,issue FROM implementation_contract_prs WHERE repo=? AND pr=?", key).fetchone()
            if (row["binding"], row["issue"]) != (binding.binding_id, binding.members[0]):
                raise WorkConflict("The confirmed implementation PR conflicts with its retained authority")

    @staticmethod
    def _get_spec(db: sqlite3.Connection, binding_id: str) -> SpecOperation:
        row = db.execute("SELECT * FROM specifications WHERE id=?", (binding_id,)).fetchone()
        if row is None:
            raise WorkConflict("Specification intent is not registered")
        return _spec(row)

    def specification(self, binding_id: str) -> SpecOperation | None:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM specifications WHERE id=?", (binding_id,)).fetchone()
            return _spec(row) if row else None

    @staticmethod
    def _check_binding(b: WorkflowPrBinding, pair: ResolvedSpecificationPair) -> None:
        if not b.binding_id or not b.publication_attempt or b.purpose != WorkflowPrPurpose.SPECIFICATION.value or b.state not in {"reserved", "confirmed"}:
            raise WorkConflict("A registered specification publication or its creation intent is required")
        if b.state == "reserved" and b.pr_number is not None or b.state == "confirmed" and (type(b.pr_number) is not int or b.pr_number <= 0):
            raise WorkConflict("Invalid PR identity for the supplied binding state")
        product, spec = pair.implementation, pair.specification
        if not product.target_branch or not spec.target_branch or product.canonical_name.casefold() == spec.canonical_name.casefold() or (product.repository_id is not None and product.repository_id == spec.repository_id):
            raise WorkConflict("Distinct recorded repository pair and targets are required")
        if (b.implementation_repository, b.repository, b.target_branch, b.specification_repository, b.specification_branch) != (product.canonical_name, spec.canonical_name, spec.target_branch, spec.canonical_name, spec.target_branch):
            raise WorkConflict("Specification binding does not match the recorded repository pair")
        if not b.members or any(type(n) is not int or n < 1 for n in b.members) or tuple(sorted(set(b.members))) != b.members:
            raise WorkConflict("Invalid specification member set")
        if len(b.members) > 1 and (type(b.family_issue) is not int or b.family_issue <= 0 or b.member_family_issues != tuple((n, b.family_issue) for n in b.members)):
            raise WorkConflict("Grouped specification members lack a common recorded family")

    @staticmethod
    def _owned(db: sqlite3.Connection, op: SpecOperation) -> None:
        from .managed_family import ManagedFamilyStore

        ManagedFamilyStore.check_registration(db, op.pair, op.binding.members, op.binding.publication_attempt, op.binding)
        for n in op.binding.members:
            row = db.execute("SELECT hold,terminal,reservation FROM work WHERE repo=? AND issue=?", _key(op.binding.implementation_repository, n)).fetchone()
            if row is None or row["hold"] != op.binding.binding_id or row["terminal"] or row["reservation"]:
                raise WorkConflict("The entire specification group no longer owns its ordered transition")

    @staticmethod
    def _expected(numbers: tuple[int, ...], expected: dict[int, int]) -> None:
        if not numbers or any(type(n) is not int or n < 1 for n in numbers) or tuple(sorted(set(numbers))) != numbers:
            raise WorkConflict("Invalid specification member set")
        if set(expected) != set(numbers) or any(type(n) is not int or type(g) is not int or g < 0 for n, g in expected.items()):
            raise WorkConflict("Expected generations must name the whole declared group")

    @staticmethod
    def _prior_intent(db: sqlite3.Connection, pair: ResolvedSpecificationPair, attempt: str) -> SpecOperation | None:
        row = db.execute(
            """SELECT * FROM specifications WHERE lower(json_extract(binding_json, '$.implementation_repository'))=?
               AND json_extract(binding_json, '$.publication_attempt')=?""",
            (pair.implementation.canonical_name.casefold(), attempt),
        ).fetchone()
        return _spec(row) if row else None

    def amendment_request(self, repository: str, request_digest: str) -> SpecOperation | None:
        """Look up the immutable request prefix in the existing publication ledger."""
        with self._transaction() as db:
            row = db.execute(
                """SELECT * FROM specifications WHERE lower(json_extract(binding_json, '$.implementation_repository'))=?
                   AND json_extract(binding_json, '$.publication_attempt') GLOB ?""",
                (repository.casefold(), f"operator-amendment-{request_digest}-*"),
            ).fetchone()
            return _spec(row) if row else None

    def specification_for_attempt(self, pair: ResolvedSpecificationPair, attempt: str) -> SpecOperation | None:
        """Resume the immutable work registration, including pre-publication and retired roles."""
        with self._transaction() as db:
            operation = self._prior_intent(db, pair, attempt)
            if operation is not None and operation.pair != pair:
                raise WorkConflict("The retained specification attempt belongs to a different repository pair")
            return operation

    @staticmethod
    def _eligible(db: sqlite3.Connection, pair: ResolvedSpecificationPair, numbers: tuple[int, ...], expected: dict[int, int]) -> None:
        pair_json = _encoded(asdict(pair))
        for n in numbers:
            row = db.execute("SELECT generation,hold,reservation,terminal,pair_json FROM work WHERE repo=? AND issue=?", _key(pair.implementation.canonical_name, n)).fetchone()
            if row is None and expected[n] == 0:
                continue
            if row is None or row["generation"] != expected[n] or row["hold"] or row["reservation"] or row["terminal"] or row["pair_json"] not in (None, pair_json):
                raise WorkConflict(f"Specification registration conflicts with work #{n}")

    def _new_registration(self, db: sqlite3.Connection, binding: WorkflowPrBinding, pair: ResolvedSpecificationPair, *, preparing: bool = False) -> SpecOperation:
        pair_json = _encoded(asdict(pair))
        for number in binding.members:
            db.execute(
                """INSERT INTO work(repo,issue,generation,pair_json,hold) VALUES(?,?,1,?,?)
                   ON CONFLICT(repo,issue) DO UPDATE SET pair_json=excluded.pair_json, hold=excluded.hold, generation=work.generation+1""",
                (*_key(binding.implementation_repository, number), pair_json, binding.binding_id),
            )
        status = "preparing" if preparing else "registered"
        reason = "Awaiting local role reservation; resume this intent or explicitly withdraw it" if preparing else "Awaiting exact specification review and confirmed integration"
        db.execute("INSERT INTO specifications(id,binding_json,pair_json,state,reason) VALUES(?,?,?,?,?)", (binding.binding_id, _encoded(asdict(binding)), pair_json, status, reason))
        return self._get_spec(db, binding.binding_id)

    def register_intent(self, pair: ResolvedSpecificationPair, numbers: tuple[int, ...], attempt: str, expected: dict[int, int], prepare: Callable[[], WorkflowPrBinding], reserve: Callable[[str], WorkflowPrBinding], *, amendment: OperatorAmendment | None = None) -> SpecOperation:
        """Commit group holds and an exact role identity before creating any local publication claim."""
        self._expected(numbers, expected)
        if not attempt.strip():
            raise WorkConflict("A stable publication attempt is required")
        from .managed_family import ManagedFamilyStore

        with self._transaction(write=True) as db:
            ManagedFamilyStore.check_registration(db, pair, numbers, attempt, amendment=amendment)
            previous = self._prior_intent(db, pair, attempt)
            if previous:
                if previous.pair != pair or previous.binding.members != numbers:
                    raise WorkConflict("Publication attempt already owns different work")
                if previous.state != "preparing":
                    return previous
                prepared = previous
            else:
                self._eligible(db, pair, numbers, expected)
                binding = prepare()
                self._check_binding(binding, pair)
                ManagedFamilyStore.check_registration(db, pair, numbers, attempt, binding, amendment=amendment)
                if binding.publication_attempt != attempt or binding.members != numbers:
                    raise WorkConflict("Publication plan does not match the ordered request")
                prepared = self._new_registration(db, binding, pair, preparing=True)

        with self._transaction(write=True) as db:
            prepared = self._get_spec(db, prepared.binding.binding_id)
            if prepared.state != "preparing":
                return prepared
            self._owned(db, prepared)
            binding = reserve(prepared.binding.binding_id)
            self._check_binding(binding, pair)
            self._same_registration(prepared, binding, pair)
            db.execute("UPDATE specifications SET state='registered',binding_json=?,reason=? WHERE id=?", (_encoded(asdict(binding)), "Awaiting exact specification review and confirmed integration", binding.binding_id))
            return self._get_spec(db, binding.binding_id)

    @staticmethod
    def _same_registration(op: SpecOperation, binding: WorkflowPrBinding, pair: ResolvedSpecificationPair) -> None:
        old, new = asdict(op.binding), asdict(binding)
        for field in ("revision", "state", "pr_number"):
            old.pop(field)
            new.pop(field)
        if op.pair != pair or old != new or op.binding.pr_number is not None and binding.pr_number not in (None, op.binding.pr_number):
            raise WorkConflict("Conflicting immutable specification registration")

    def register(self, binding: WorkflowPrBinding, pair: ResolvedSpecificationPair, expected: dict[int, int]) -> SpecOperation:
        """Register a designated PR or attach its confirmed PR number to the durable creation intent."""
        self._check_binding(binding, pair)
        self._expected(binding.members, expected)
        from .managed_family import ManagedFamilyStore

        with self._transaction(write=True) as db:
            ManagedFamilyStore.check_registration(db, pair, binding.members, binding.publication_attempt, binding)
            op = self._prior_intent(db, pair, binding.publication_attempt)
            if op is None:
                self._eligible(db, pair, binding.members, expected)
                return self._new_registration(db, binding, pair)
            self._same_registration(op, binding, pair)
            if op.binding.state == "reserved" and binding.state == "confirmed":
                if op.state != "registered" or binding.revision < op.binding.revision:
                    raise WorkConflict("Late PR cannot revive a retired or superseded intent")
                self._owned(db, op)
                db.execute("UPDATE specifications SET binding_json=? WHERE id=?", (_encoded(asdict(binding)), binding.binding_id))
            return self._get_spec(db, binding.binding_id)

    def authorize(self, binding_id: str, ticket: CandidateTicket, member_digests: dict[int, str]) -> SpecOperation:
        """Freeze a not-yet-superseded, externally verified passing ticket and each exact artifact digest."""
        with self._transaction(write=True) as db:
            op = self._get_spec(db, binding_id)
            b, identity = op.binding, ticket.identity
            if b.state != "confirmed" or identity.binding_id != binding_id or (identity.repository, identity.pr_number, identity.pair_identity) != (b.repository, b.pr_number, specification_pair_identity(op.pair)):
                raise WorkConflict("Candidate review does not identify the confirmed PR and repository pair")
            if tuple(n for n, _, _ in identity.members) != b.members or set(member_digests) != set(b.members) or any(type(n) is not int or not re.fullmatch(r"[0-9a-f]{64}", digest) for n, digest in member_digests.items()) or ticket.generation <= 0:
                raise WorkConflict("Every bound member must have exact approved content")
            if op.state not in {"registered", "authorized"}:
                raise WorkConflict("Specification operation is no longer open")
            self._owned(db, op)
            if op.ticket == ticket and op.member_digests == member_digests:
                return op
            if self._spec_merge(db, binding_id):
                raise WorkConflict("A possibly delivered specification merge must be reconciled before replacing its ticket")
            if op.ticket and op.ticket.generation >= ticket.generation:
                raise WorkConflict("Candidate review is stale or contradicts its captured content")
            db.execute("UPDATE specifications SET state='authorized', ticket=?, digests=?, reason=? WHERE id=?", (_encoded(asdict(ticket)), _encoded(member_digests), "Awaiting attributable merged result", binding_id))
            return self._get_spec(db, binding_id)

    def defer_spec(self, binding_id: str, reason: str, *, ticket: CandidateTicket | None = None) -> None:
        with self._transaction(write=True) as db:
            op = self._get_spec(db, binding_id)
            if op.state == "registered" or op.state == "authorized" and op.ticket == ticket:
                db.execute("UPDATE specifications SET reason=? WHERE id=?", (reason, binding_id))

    @staticmethod
    def _spec_merge(db: sqlite3.Connection, binding_id: str) -> SpecificationMergeAttempt | None:
        row = db.execute("SELECT repository,pr_number,head_sha,generation,attempt_id FROM specification_merge_attempts WHERE binding=? AND state='possible'", (binding_id,)).fetchone()
        return SpecificationMergeAttempt(**dict(row)) if row else None

    def possible_spec_merge(self, binding_id: str) -> SpecificationMergeAttempt | None:
        with self._transaction() as db:
            return self._spec_merge(db, binding_id)

    @staticmethod
    def _require_idle_specification_target(db: sqlite3.Connection, target: ResolvedRepositoryIdentity) -> None:
        """Call within the writer transaction that claims the native send."""
        destination = {"repository": target.canonical_name.casefold(), "repository_id": target.repository_id, "branch": target.target_branch}
        peer = db.execute(
            """SELECT a.pr_number FROM specification_merge_attempts a JOIN specifications s ON s.id=a.binding
               WHERE a.state='possible' AND json_extract(s.pair_json, '$.specification.target_branch')=:branch
                 AND COALESCE(json_extract(s.pair_json, '$.specification.repository_id')=:repository_id,
                              a.repository=:repository COLLATE NOCASE) LIMIT 1""",
            destination,
        ).fetchone()
        if peer is None and db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='cleanup_progress'").fetchone():
            # A merged cleanup keeps its attempt for provenance. Only the matching
            # native disposition can clear that attempt, and a native possible row
            # must still protect the destination if its progress handoff is missing.
            peer = db.execute(
                """WITH destination_cleanup AS (
                       SELECT id, data FROM cleanup_progress
                       WHERE json_extract(data, '$.pair.specification.target_branch')=:branch
                         AND COALESCE(json_extract(data, '$.pair.specification.repository_id')=:repository_id,
                                      json_extract(data, '$.pair.specification.canonical_name')=:repository COLLATE NOCASE)
                   )
                   SELECT json_extract(c.data, '$.attempt.pr_number') FROM destination_cleanup c
                   WHERE json_extract(c.data, '$.attempt') IS NOT NULL
                     AND NOT EXISTS (
                         SELECT 1 FROM cleanup_native_attempts n
                         WHERE n.cleanup=c.id AND n.disposition='merged'
                           AND n.identity=json_array(lower(json_extract(c.data, '$.attempt.repository')),
                               json_extract(c.data, '$.attempt.pr_number'), json_extract(c.data, '$.attempt.generation'),
                               json_extract(c.data, '$.attempt.attempt_id'))
                           AND n.attempt=json_extract(c.data, '$.attempt')
                           AND json_extract(c.data, '$.status')='merged' AND json_extract(c.data, '$.result_sha')<>''
                     )
                   UNION ALL
                   SELECT json_extract(n.attempt, '$.pr_number') FROM cleanup_native_attempts n
                   WHERE n.disposition='possible'
                     AND (n.cleanup IN (SELECT id FROM destination_cleanup)
                          OR (NOT EXISTS (SELECT 1 FROM cleanup_progress c WHERE c.id=n.cleanup)
                              AND (json_extract(n.attempt, '$.repository')=:repository COLLATE NOCASE
                                   OR json_extract(n.identity, '$[0]')=:repository COLLATE NOCASE)))
                   LIMIT 1""",
                destination,
            ).fetchone()
        if peer is not None:
            raise WorkConflict(f"Specification PR #{peer[0]} has an unsettled merge on the destination branch")

    def fence_unclaimed_spec_merge(self, binding_id: str, attempt: SpecificationMergeAttempt) -> bool:
        """Serialize pre-send retirement against the late sender's claim in the same transaction."""
        with self._transaction(write=True) as db:
            op = self._get_spec(db, binding_id)
            if (op.binding.repository, op.binding.pr_number) != (attempt.repository, attempt.pr_number) or self._spec_merge(db, binding_id):
                return False
            key = (attempt.repository, attempt.pr_number, attempt.generation, attempt.attempt_id)
            previous = db.execute("SELECT binding,head_sha,state FROM specification_merge_attempts WHERE repository=? AND pr_number=? AND generation=? AND attempt_id=?", key).fetchone()
            if previous:
                return tuple(previous) == (binding_id, attempt.head_sha, "never_sent")
            # The late sender cannot insert its claim over the same primary key.
            db.execute("INSERT INTO specification_merge_attempts(binding,repository,pr_number,generation,attempt_id,head_sha,state) VALUES(?,?,?,?,?,?,'never_sent')", (binding_id, *key, attempt.head_sha))
            return True

    def claim_spec_merge(self, binding_id: str, ticket: CandidateTicket, attempt: SpecificationMergeAttempt) -> None:
        with self._transaction(write=True) as db:
            op = self._get_spec(db, binding_id)
            self._owned(db, op)
            if op.state != "authorized" or op.ticket != ticket or self._spec_merge(db, binding_id):
                raise WorkConflict("The group no longer owns an unsent authorized specification merge")
            if (attempt.repository, attempt.pr_number, attempt.head_sha) != (op.binding.repository, op.binding.pr_number, ticket.identity.head_sha) or attempt.generation < 1 or not attempt.attempt_id:
                raise WorkConflict("The adapter attempt does not identify this approved specification PR")
            self._require_idle_specification_target(db, op.pair.specification)
            db.execute("INSERT INTO specification_merge_attempts(binding,repository,pr_number,head_sha,generation,attempt_id,state) VALUES(?,?,?,?,?,?,'possible')", (binding_id, attempt.repository, attempt.pr_number, attempt.head_sha, attempt.generation, attempt.attempt_id))

    def release_spec_merge(self, binding_id: str, attempt: SpecificationMergeAttempt) -> None:
        with self._transaction(write=True) as db:
            if self._spec_merge(db, binding_id) != attempt:
                raise WorkConflict("The specification merge attempt was superseded")
            db.execute("UPDATE specification_merge_attempts SET state='retired' WHERE binding=? AND state='possible'", (binding_id,))

    def adopt(self, binding_id: str, ticket: CandidateTicket, result_sha: str, *, merge_attempt: SpecificationMergeAttempt | None = None, reason: str = "") -> tuple[AdoptedRevision, ...]:
        if not _commit(result_sha):
            raise WorkConflict("A full native integrated specification commit is required")
        with self._transaction(write=True) as db:
            op = self._get_spec(db, binding_id)
            if op.ticket != ticket or op.state not in {"authorized", "adopted"} or op.result_sha and op.result_sha != result_sha:
                raise WorkConflict("Merged specification does not match the authorized active decision")
            if op.state == "authorized":
                self._owned(db, op)
                if self._spec_merge(db, binding_id) != merge_attempt:
                    raise WorkConflict("The observed integration does not reconcile the active specification merge attempt")
                b = op.binding
                for n in b.members:
                    key = _key(b.implementation_repository, n)
                    db.execute("INSERT INTO adoptions(adoption,repo,issue,pair_json,pr,head_sha,result_sha,path) VALUES(?,?,?,?,?,?,?,?)", (binding_id, *key, _encoded(asdict(op.pair)), b.pr_number, ticket.identity.head_sha, result_sha, canonical_specification_path(n)))
                    db.execute("UPDATE work SET adoption=?, hold=NULL, generation=generation+1 WHERE repo=? AND issue=?", (binding_id, *key))
                    db.execute("INSERT OR IGNORE INTO adopted_specification_mirrors(repo,issue) VALUES(?,?)", key)
                db.execute("UPDATE specifications SET state='adopted',result_sha=?,reason=? WHERE id=?", (result_sha, reason, binding_id))
                db.execute("UPDATE specification_merge_attempts SET state='retired' WHERE binding=? AND state='possible'", (binding_id,))
            return tuple(_revision(row) for row in db.execute("SELECT * FROM adoptions WHERE adoption=? ORDER BY issue", (binding_id,)))

    def pending_specification_mirrors(self, repository: str) -> tuple[int, ...]:
        with self._transaction() as db:
            rows = db.execute(
                "SELECT m.issue, m.confirmed, m.sending, w.adoption FROM adopted_specification_mirrors m " "JOIN work w USING(repo, issue) WHERE m.repo=? ORDER BY m.issue",
                (repository.casefold(),),
            )
            return tuple(row["issue"] for row in rows if row["sending"] or not row["confirmed"] or json.loads(row["confirmed"])["adoption"] != row["adoption"])

    def specification_mirror_receipts(self, repository: str, issue: int) -> tuple[SpecificationMirrorReceipt | None, SpecificationMirrorReceipt | None]:
        with self._transaction() as db:
            row = db.execute("SELECT confirmed, sending FROM adopted_specification_mirrors WHERE repo=? AND issue=?", _key(repository, issue)).fetchone()
            if row is None:
                raise WorkConflict("No adopted specification display is scheduled")
            confirmed = SpecificationMirrorReceipt(**json.loads(row["confirmed"])) if row["confirmed"] else None
            sending = SpecificationMirrorReceipt(**json.loads(row["sending"])) if row["sending"] else None
            return confirmed, sending

    def prepare_specification_mirror(self, revision: AdoptedRevision, receipt: SpecificationMirrorReceipt) -> None:
        key = _key(revision.repository, revision.issue_number)
        with self._transaction(write=True) as db:
            if self._work(db, *key).adopted != revision:
                raise WorkConflict("A newer specification adoption won before display publication")
            if db.execute("UPDATE adopted_specification_mirrors SET sending=? WHERE repo=? AND issue=? AND sending IS NULL", (_encoded(asdict(receipt)), *key)).rowcount != 1:
                raise WorkConflict("The display already has an unresolved publication")

    def settle_specification_mirror(self, repository: str, issue: int, receipt: SpecificationMirrorReceipt, *, delivered: bool) -> None:
        with self._transaction(write=True) as db:
            if (
                db.execute(
                    "UPDATE adopted_specification_mirrors SET sending=NULL, confirmed=CASE WHEN ? THEN sending ELSE confirmed END " "WHERE repo=? AND issue=? AND sending=?",
                    (delivered, *_key(repository, issue), _encoded(asdict(receipt))),
                ).rowcount
                != 1
            ):
                raise WorkConflict("The display publication receipt changed during confirmation")

    def withdraw(self, binding_id: str, reason: str, *, rejected: bool = False) -> bool:
        if not reason.strip():
            raise WorkConflict("Withdrawal requires attributable evidence or an authorized reason")
        disposition = "rejected" if rejected else "withdrawn"
        with self._transaction(write=True) as db:
            op = self._get_spec(db, binding_id)
            if op.state == disposition:
                return op.reason == reason
            if op.state not in {"preparing", "registered", "authorized"}:
                return False
            if self._spec_merge(db, binding_id):
                raise WorkConflict("A possibly delivered specification merge must be reconciled before withdrawal")
            self._owned(db, op)
            self._release_specification(db, binding_id, disposition, reason)
            return True

    @staticmethod
    def _release_specification(db: sqlite3.Connection, binding_id: str, disposition: str, reason: str) -> None:
        db.execute("UPDATE work SET hold=NULL,generation=generation+1 WHERE hold=?", (binding_id,))
        db.execute("UPDATE specifications SET state=?,reason=? WHERE id=?", (disposition, reason, binding_id))

    def final(self, request_id: str) -> FinalReservation | None:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM finalizations WHERE request=?", (request_id,)).fetchone()
            return _final(row) if row else None

    def reserve_final(self, repository: str, issue_number: int, adoption_id: str, target: FinalTarget, request_id: str) -> FinalReservation:
        key = _key(repository, issue_number)
        if not adoption_id or not request_id.strip() or target.repository.casefold() != key[0] or not target.branch or not _commit(target.sha):
            raise WorkConflict("Finalization requires an adopted revision and an exact qualified product target")
        if target.kind == "pr":
            if type(target.pr_number) is not int or target.pr_number <= 0 or not target.binding_id.strip():
                raise WorkConflict("Finalization requires the registered implementation PR identity")
        elif target.kind != "no_change" or target.pr_number is not None or target.binding_id:
            raise WorkConflict("A no-change target cannot carry an implementation PR identity")
        with self._transaction(write=True) as db:
            if db.execute("SELECT 1 FROM unsent_product_attempts WHERE request=?", (request_id,)).fetchone():
                raise WorkConflict("This interrupted native attempt was fenced before wire authorization")
            existing = db.execute("SELECT * FROM finalizations WHERE request=?", (request_id,)).fetchone()
            if existing:
                old = _final(existing)
                if (old.repository, old.issue_number, old.adoption_id, old.target) != (*key, adoption_id, target):
                    raise WorkConflict("Finalization request already identifies a different operation")
                return old
            if db.execute("SELECT 1 FROM terminal WHERE request=? UNION SELECT 1 FROM work_successors WHERE request=?", (request_id, request_id)).fetchone():
                raise WorkConflict("Request already identifies a terminal operation or successor")
            if target.kind == "no_change" and target.verification_id and db.execute("SELECT 1 FROM retired_verifications WHERE repo=? AND issue=? AND verification=?", (*key, target.verification_id)).fetchone():
                raise WorkConflict("No-change verification was invalidated; fresh verification is required")
            work = self._work(db, *key)
            if work.terminal or work.hold or work.reservation or not work.adopted or work.adopted.adoption_id != adoption_id:
                raise WorkConflict("Finalization requires the current adopted baseline and no hold, reservation or terminal disposition")
            if target.branch != implementation_branch(work.adopted.pair.implementation, issue_number):
                raise WorkConflict("Finalization target branch differs from the admitted product branch")
            db.execute("INSERT INTO finalizations(request,token,repo,issue,adoption,target,state) VALUES(?,?,?,?,?,?,'reserved')", (request_id, uuid.uuid4().hex, *key, adoption_id, _encoded(asdict(target))))
            db.execute("UPDATE work SET reservation=?,generation=generation+1 WHERE repo=? AND issue=?", (request_id, *key))
            return _final(db.execute("SELECT * FROM finalizations WHERE request=?", (request_id,)).fetchone())

    @staticmethod
    def _by_token(db: sqlite3.Connection, request_id: str, token: str) -> FinalReservation:
        row = db.execute("SELECT * FROM finalizations WHERE request=? AND token=?", (request_id, token)).fetchone()
        if row is None:
            raise WorkConflict("Finalization attempt is stale or unavailable")
        return _final(row)

    @staticmethod
    def _owns_final(db: sqlite3.Connection, final: FinalReservation) -> None:
        row = db.execute("SELECT adoption,reservation,hold,terminal FROM work WHERE repo=? AND issue=?", (final.repository, final.issue_number)).fetchone()
        if row is None or (row["adoption"], row["reservation"], row["hold"], row["terminal"]) != (final.adoption_id, final.request_id, None, None):
            raise WorkConflict("Finalization no longer owns this Issue and adopted baseline")

    def mark_possible(self, request_id: str, token: str, *, effect_identity: str) -> FinalReservation:
        """Fence native send before wire entry, retaining its immutable operation/attempt correlation."""
        if not effect_identity.strip():
            raise WorkConflict("Native effect correlation is required")
        with self._transaction(write=True) as db:
            current = self._by_token(db, request_id, token)
            self._owns_final(db, current)
            if current.target.kind != "pr" or current.state != "reserved":
                raise WorkConflict("Native merge send is already claimed or unavailable")
            try:
                db.execute("UPDATE finalizations SET state='possible',effect=?,reason=? WHERE request=?", (effect_identity, "Awaiting authoritative native merge outcome", request_id))
            except sqlite3.IntegrityError as exc:
                raise WorkConflict("A native merge attempt is already attributed to a different finalization") from exc
            return self._by_token(db, request_id, token)

    def release_final(self, request_id: str, token: str, reason: str, *, definitive: bool = False, invalidate_verification: bool = False) -> FinalReservation:
        """Only definite non-delivery can free a PR whose merge might have been sent."""
        if not reason.strip():
            raise WorkConflict("Releasing a reservation requires a reason")
        with self._transaction(write=True) as db:
            current = self._by_token(db, request_id, token)
            if current.state == "released":
                return current
            self._owns_final(db, current)
            if current.state != "reserved" and not (current.state == "possible" and definitive):
                raise WorkConflict("Possibly delivered merge must be authoritatively reconciled before releasing work")
            if invalidate_verification:
                if current.target.kind != "no_change" or not current.target.verification_id:
                    raise WorkConflict("Only an identified no-change verification can be retired")
                db.execute("INSERT INTO retired_verifications VALUES(?,?,?,?)", (current.repository, current.issue_number, current.target.verification_id, request_id))
            db.execute("UPDATE finalizations SET state='released',reason=? WHERE request=?", (reason, request_id))
            db.execute("UPDATE work SET reservation=NULL,generation=generation+1 WHERE repo=? AND issue=?", (current.repository, current.issue_number))
            return self._by_token(db, request_id, token)

    def complete_final(self, request_id: str, token: str, result_sha: str) -> TerminalDecision:
        if not _commit(result_sha):
            raise WorkConflict("Delivery requires a full native result commit")
        with self._transaction(write=True) as db:
            current = self._by_token(db, request_id, token)
            key = (current.repository, current.issue_number)
            if current.state == "completed":
                prior = _terminal(db.execute("SELECT * FROM terminal WHERE repo=? AND issue=?", key).fetchone())
                if prior.request_id != request_id or prior.result_sha != result_sha:
                    raise WorkConflict("A different outcome already won finalization")
                return prior
            self._owns_final(db, current)
            if current.target.kind == "pr":
                if current.state != "possible" or not current.effect_identity:
                    raise WorkConflict("Native delivery must belong to the exact possible merge attempt")
            elif current.state != "reserved" or current.target.sha != result_sha:
                raise WorkConflict("Verified no-change delivery must match the reserved target commit")
            db.execute("INSERT INTO terminal VALUES(?,?,'delivered',?,?,?,?,'')", (*key, request_id, current.adoption_id, _encoded(asdict(current.target)), result_sha))
            db.execute("UPDATE work SET terminal=?,reservation=NULL,generation=generation+1 WHERE repo=? AND issue=?", (request_id, *key))
            db.execute("UPDATE finalizations SET state='completed',reason='' WHERE request=?", (request_id,))
            return _terminal(db.execute("SELECT * FROM terminal WHERE repo=? AND issue=?", key).fetchone())

    @staticmethod
    def _withdrawal(db: sqlite3.Connection, request_id: str) -> tuple[str, InitialWithdrawal] | None:
        row = db.execute("SELECT * FROM initial_specification_withdrawals WHERE request=?", (request_id,)).fetchone()
        return (row["binding"], InitialWithdrawal(row["pr_number"], row["head_sha"], row["owner_evidence"])) if row else None

    def initial_withdrawal(self, request_id: str) -> tuple[str, InitialWithdrawal] | None:
        with self._transaction() as db:
            return self._withdrawal(db, request_id)

    def _withdraw_initial(self, db: sqlite3.Connection, work: WorkState, pair: ResolvedSpecificationPair, expected: SpecOperation, withdrawal: InitialWithdrawal, request_id: str, reason: str) -> None:
        from .managed_family import ManagedFamilyStore

        key = (work.repository, work.issue_number)
        binding = expected.binding
        self._check_binding(binding, pair)
        if (
            work.hold != binding.binding_id
            or work.adopted
            or expected.pair != pair
            or binding.members != (work.issue_number,)
            or binding.pr_number != withdrawal.pr_number
            or binding.successor_of is not None
            or expected.state != "registered"
            or expected.ticket
            or expected.member_digests
            or expected.result_sha
            or self._get_spec(db, binding.binding_id) != expected
            or self._spec_merge(db, binding.binding_id)
        ):
            raise WorkConflict("Only the exact registered initial specification without a pending approval or merge can be withdrawn")
        self._owned(db, expected)
        role = ManagedFamilyStore._role(db, *key)
        plan = ManagedFamilyStore._get(db, role["plan"]) if role and role["active"] else None
        if not plan or plan.tracking or plan.root.issue != work.issue_number or plan.root.native_id != self._native_issue_id(db, key) or plan.group_attempt(binding.members) != binding.publication_attempt:
            raise WorkConflict("Cancellation requires the current standalone submission")
        if db.execute("SELECT 1 FROM adoptions WHERE repo=? AND issue=? UNION ALL SELECT 1 FROM implementation_contract_prs WHERE repo=? AND issue=?", (*key, *key)).fetchone():
            raise WorkConflict("Prior adoption or implementation history prevents initial withdrawal")
        if db.execute("SELECT count(*) FROM work WHERE hold=?", (work.hold,)).fetchone()[0] != 1:
            raise WorkConflict("Another Issue shares this specification hold")
        db.execute("INSERT INTO initial_specification_withdrawals VALUES(?,?,?,?,?)", (request_id, work.hold, withdrawal.pr_number, withdrawal.head_sha, withdrawal.owner_evidence))
        self._release_specification(db, binding.binding_id, "withdrawn", reason)

    def cancel(
        self,
        repository: str,
        issue_number: int,
        request_id: str,
        reason: str,
        *,
        pair: ResolvedSpecificationPair | None = None,
        native_id: int | None = None,
        expected_generation: int | None = None,
        initial: tuple[SpecOperation, InitialWithdrawal, WorkflowPrBindingRepository] | None = None,
    ) -> TerminalDecision:
        key = _key(repository, issue_number)
        if not request_id.strip() or not reason.strip():
            raise WorkConflict("Cancellation requires an explicit attributable request and reason")
        with ExitStack() as claims, self._transaction(write=True) as db:
            existing = db.execute("SELECT * FROM terminal WHERE request=?", (request_id,)).fetchone()
            if existing:
                decision = _terminal(existing)
                receipt = (initial[0].binding.binding_id, initial[1]) if initial else None
                if (decision.repository, decision.issue_number, decision.kind, decision.reason) != (*key, "cancelled", reason) or self._withdrawal(db, request_id) != receipt:
                    raise WorkConflict("Prior decision has a different disposition or subject")
                return decision
            if db.execute("SELECT 1 FROM finalizations WHERE request=? UNION SELECT 1 FROM work_successors WHERE request=?", (request_id, request_id)).fetchone():
                raise WorkConflict("Request already identifies a finalization or successor")
            work = self._work(db, *key)
            if work.hold and not initial:
                raise WorkConflict("Reconcile or explicitly withdraw the outstanding specification registration before cancellation")
            if work.terminal or work.reservation:
                raise WorkConflict("A terminal disposition or outstanding finalization prevents cancellation")
            if expected_generation is not None and work.generation != expected_generation:
                raise WorkConflict("The work changed during cancellation; reconcile again")
            if initial:
                if pair is None or native_id is None or expected_generation is None or self._native_issue_id(db, key) != native_id:
                    raise WorkConflict("Initial withdrawal requires the ordered pair, generation and submitted native Issue")
                operation, withdrawal, ledger = initial
                # Use the same work -> member claim lock order as registration.
                claims.enter_context(ledger.guard_published_claim(operation.binding))
                self._withdraw_initial(db, work, pair, operation, withdrawal, request_id, reason)
            db.execute("INSERT OR IGNORE INTO work(repo,issue) VALUES(?,?)", key)
            if pair is not None:
                if pair.implementation.canonical_name.casefold() != key[0] or native_id is None:
                    raise WorkConflict("The cancellation requires the fixed pair and native Issue identity")
                self._identify_issue(db, *key, native_id)
                pair_json = _encoded(asdict(pair))
                if db.execute("UPDATE work SET pair_json=? WHERE repo=? AND issue=? AND (pair_json IS NULL OR pair_json=?)", (pair_json, *key, pair_json)).rowcount != 1:
                    raise WorkConflict("The cancellation points to a different ordered repository pair")
            db.execute("INSERT INTO terminal VALUES(?,?,'cancelled',?,?,NULL,'',?)", (*key, request_id, work.adopted.adoption_id if work.adopted else None, reason))
            db.execute("UPDATE work SET terminal=?,generation=generation+1 WHERE repo=? AND issue=?", (request_id, *key))
            return _terminal(db.execute("SELECT * FROM terminal WHERE repo=? AND issue=?", key).fetchone())

    @staticmethod
    def _check_merge_approval(work: WorkState, approval: ProductMergeApproval) -> None:
        if not work.adopted or work.adopted.adoption_id != approval.adoption or work.generation != approval.generation or work.hold or work.reservation or work.terminal:
            raise WorkConflict("The approved work generation no longer owns product finalization")

    def retain_merge_approval(self, approval: ProductMergeApproval) -> None:
        """Record verified open-PR evidence without blocking a later amendment or cancellation."""
        target = approval.target
        if target.kind != "pr" or not target.binding_id or not target.verification_id or not _commit(target.sha) or not _commit(approval.base_sha) or not approval.gates or target.pr_number is None:
            raise WorkConflict("Incomplete open product approval")
        with self._transaction(write=True) as db:
            self._check_merge_approval(self._work(db, target.repository, approval.issue), approval)
            db.execute("INSERT OR REPLACE INTO product_merge_approvals VALUES(?,?,?)", (*_key(target.repository, target.pr_number), _encoded(asdict(approval))))

    def merge_approval(self, repository: str, pr_number: int) -> ProductMergeApproval | None:
        with self._transaction() as db:
            row = db.execute("SELECT approval FROM product_merge_approvals WHERE repo=? AND pr=?", _key(repository, pr_number)).fetchone()
            if row is None:
                return None
            data = json.loads(row["approval"])
            data["target"] = FinalTarget(**data["target"])
            return ProductMergeApproval(**data)

    def record_external_delivery(self, expected: WorkState, target: FinalTarget, result: str, *, apply: bool, approval: ProductMergeApproval | None = None) -> TerminalDecision:
        """Compare-and-set an observed integration, without a finalization or approval."""
        adopted = expected.adopted
        key = _key(expected.repository, expected.issue_number)
        if not adopted or expected.hold or expected.reservation or expected.terminal or target.kind != "pr" or target.repository != expected.repository or not target.pr_number or not target.binding_id or not _commit(target.sha) or not _commit(result):
            raise WorkConflict("External delivery requires an available adopted work and exact PR")
        request = f"external-delivery:{target.binding_id}:{expected.generation}:{result}"
        if target.verification_id != request:
            raise WorkConflict("Incorrect external evidence reference")
        decision = TerminalDecision(*key, "delivered", request, adopted.adoption_id, target, result, "Confirmed external integration on the managed product target")
        with self._transaction(write=apply) as db:
            work = self._work(db, *key)
            if work.terminal == decision:
                return decision
            spec = self._get_spec(db, adopted.adoption_id)
            if work != expected or spec.state != "adopted" or spec.pair != adopted.pair or spec.result_sha != adopted.commit or spec.binding.pr_number != adopted.pr_number or expected.issue_number not in spec.member_digests or not spec.ticket or spec.ticket.identity.head_sha != adopted.head_sha:
                raise WorkConflict("Work changed before external delivery")
            pr_key = _key(target.repository, target.pr_number)
            if not db.execute("SELECT 1 FROM implementation_contract_prs WHERE repo=? AND pr=? AND binding=? AND issue=?", (*pr_key, target.binding_id, expected.issue_number)).fetchone():
                raise WorkConflict("Missing retained implementation association")
            row = db.execute("SELECT approval FROM product_merge_approvals WHERE repo=? AND pr=?", pr_key).fetchone()
            if (row["approval"] if row else None) != (_encoded(asdict(approval)) if approval else None):
                raise WorkConflict("Retained approval changed during external reconciliation")
            if approval and approval.generation != work.generation:
                released = db.execute("SELECT 1 FROM finalizations WHERE repo=? AND issue=? AND adoption=? AND target=? AND state='released'", (*key, approval.adoption, _encoded(asdict(approval.target)))).fetchone()
                if not released:
                    raise WorkConflict("No released reservation for the earlier approval")
            if apply:
                self._insert_delivery(db, decision)
            return decision

    @staticmethod
    def _insert_delivery(db: sqlite3.Connection, decision: TerminalDecision) -> None:
        assert decision.target
        key = decision.repository, decision.issue_number
        db.execute("INSERT INTO terminal VALUES(?,?,'delivered',?,?,?,?,?)", (*key, decision.request_id, decision.adoption_id, _encoded(asdict(decision.target)), decision.result_sha, decision.reason))
        db.execute("UPDATE work SET terminal=?,generation=generation+1 WHERE repo=? AND issue=?", (decision.request_id, *key))

    def complete_external_merge(self, approval: ProductMergeApproval, result_sha: str) -> TerminalDecision:
        """Order independently observed native delivery without claiming a controller send."""
        target = approval.target
        if target.pr_number is None or not _commit(result_sha):
            raise WorkConflict("An external integration requires its exact product PR and result")
        key = _key(target.repository, approval.issue)
        request = f"external-merge:{target.binding_id}:{result_sha}"
        with self._transaction(write=True) as db:
            work = self._work(db, *key)
            if work.terminal and work.terminal.request_id == request and work.terminal.target == target:
                return work.terminal
            self._check_merge_approval(work, approval)
            row = db.execute("SELECT approval FROM product_merge_approvals WHERE repo=? AND pr=?", _key(target.repository, target.pr_number)).fetchone()
            if not row or row["approval"] != _encoded(asdict(approval)):
                raise WorkConflict("The open approval changed before external delivery was recorded")
            decision = TerminalDecision(*key, "delivered", request, approval.adoption, target, result_sha, "Confirmed independent native merge of the approved product revision")
            self._insert_delivery(db, decision)
            return decision

    def fence_unsent_product_attempt(self, request: str, binding: WorkflowPrBinding, expected_head: str) -> bool:
        """Choose pre-wire retirement or a competing final claim under the same work transaction."""
        key = _key(binding.repository, binding.members[0])
        with self._transaction(write=True) as db:
            row = db.execute("SELECT * FROM finalizations WHERE request=?", (request,)).fetchone()
            if row:
                final = _final(row)
                if (final.repository, final.issue_number, final.target.kind, final.target.binding_id, final.target.sha) != (*key, "pr", binding.binding_id, expected_head) or final.state not in {"reserved", "released"}:
                    return False
                if final.state == "reserved":
                    self._owns_final(db, final)
                    db.execute("UPDATE finalizations SET state='released',reason='Interrupted before native work authorization' WHERE request=?", (request,))
                    db.execute("UPDATE work SET reservation=NULL,generation=generation+1 WHERE repo=? AND issue=?", key)
            db.execute("INSERT OR IGNORE INTO unsent_product_attempts VALUES(?)", (request,))
            return True
