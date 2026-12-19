"""Resume an authenticated no-change result through the existing verification and delivery authorities."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .security_utils import redact_string
from .specification_finalization import ProductFinalizationService
from .specification_product_verification import ProductVerificationService, product_verifier
from .specification_repository import specification_pair_identity
from .specification_work_state import TerminalDecision, WorkConflict
from .util.gh_cache import GitHubClient


@dataclass(frozen=True)
class NoChangeResult:
    status: str
    reason: str = ""
    verification_id: str = ""
    result_sha: str = ""


@dataclass(frozen=True)
class NoChangeIntent:
    id: str
    repo: str
    issue: int
    adoption: str
    pair: str
    source: str
    verification: str
    status: str
    reason: str

    @property
    def request(self) -> str:
        return self.id + "/" + self.verification


def no_change_identity(repository: str, issue: int, adoption: str, occurrence: tuple[str, ...]) -> str:
    if not adoption or not occurrence or any(not item for item in occurrence):
        raise WorkConflict("A no-change handoff needs an adopted specification and an exact implementation occurrence")
    return "no-change:" + hashlib.sha256(json.dumps([repository.casefold(), issue, adoption, *occurrence], separators=(",", ":")).encode()).hexdigest()


class ManagedNoChangeService:
    def __init__(self, verifier: ProductVerificationService) -> None:
        self.verifier = verifier
        self.work = verifier.contracts.work
        self.final = ProductFinalizationService(self.work, verifier.github, verifier)
        with self.work._transaction(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS no_change_handoffs (
                id TEXT PRIMARY KEY, repo TEXT NOT NULL, issue INTEGER NOT NULL, adoption TEXT NOT NULL,
                pair TEXT NOT NULL, source TEXT NOT NULL, verification TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS no_change_pending ON no_change_handoffs(repo,status)")

    def get(self, key: str) -> NoChangeIntent | None:
        with self.work._transaction() as db:
            row = db.execute("SELECT * FROM no_change_handoffs WHERE id=?", (key,)).fetchone()
            return NoChangeIntent(**dict(row)) if row else None

    def begin(self, repository: str, issue: int, adoption: str, pair: str, source: str, occurrence: tuple[str, ...], *, historical_verification: str = "") -> NoChangeIntent:
        """Called after authenticating that this exact implementation execution produced no changes."""
        key = no_change_identity(repository, issue, adoption, occurrence)
        existing = self.get(key)
        if existing is not None:
            if (existing.repo, existing.issue, existing.adoption, existing.pair, existing.source) != (repository.casefold(), issue, adoption, pair, source):
                raise WorkConflict("This implementation occurrence already identifies a different no-change result")
            return existing
        prior = next((entry for entry in self.work.history(repository, issue) if entry.adoption_id == adoption), None)
        if prior is None or specification_pair_identity(prior.pair) != pair or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", source):
            raise WorkConflict("The no-change result does not identify its adopted repository pair and source")
        with self.work._transaction(write=True) as db:
            state = self.work._work(db, repository, issue)
            status = "pending" if state.adopted == prior else "superseded"
            reason = "" if status == "pending" else "A different adopted revision owns the work"
            db.execute("INSERT OR IGNORE INTO no_change_handoffs VALUES(?,?,?,?,?,?,?,?,?)", (key, repository.casefold(), issue, adoption, pair, source, historical_verification, status, reason))
        retained = self.get(key)
        if retained is None or (retained.pair, retained.source) != (pair, source):
            raise WorkConflict("Cannot verify the recorded no-change handoff")
        return retained

    def _record(self, row: NoChangeIntent, status: str, reason: str, verification: str, result_sha: str = "") -> NoChangeResult:
        with self.work._transaction(write=True) as db:
            db.execute("UPDATE no_change_handoffs SET status=?,reason=?,verification=? WHERE id=?", (status, reason, verification, row.id))
        return NoChangeResult(status, reason, verification, result_sha)

    def pending(self, repository: str) -> tuple[str, ...]:
        with self.work._transaction() as db:
            rows = db.execute("SELECT id FROM no_change_handoffs WHERE repo=? AND status='pending' ORDER BY rowid", (repository.casefold(),))
            return tuple(row["id"] for row in rows)

    def _terminal(self, row: NoChangeIntent, decision: TerminalDecision) -> NoChangeResult:
        target = decision.target
        if (
            row.verification
            and decision.kind == "delivered"
            and decision.request_id == row.request
            and decision.adoption_id == row.adoption
            and target
            and (target.kind, target.repository.casefold(), target.verification_id, target.sha) == ("no_change", row.repo, row.verification, decision.result_sha)
        ):
            return self._record(row, "delivered", "Ordered verified no-change delivery", row.verification, decision.result_sha)
        return self._record(row, "superseded", "A different ordered terminal decision owns this work", row.verification)

    def advance(self, key: str) -> NoChangeResult:
        row = self.get(key)
        if row is None:
            return NoChangeResult("pending", "Authenticated no-change handoff is missing")
        lock = lock_path(row.repo, self.work.path, "no-change-verification", str(row.issue))
        ensure_lock_directory(lock)
        try:
            with file_lock(lock):
                current = self.get(key)
                assert current is not None
                try:
                    return self._advance(current)
                except Exception as exc:
                    latest = self.get(key)
                    assert latest is not None
                    return self._record(latest, "pending", redact_string(str(exc)) or type(exc).__name__, latest.verification)
        except Exception as exc:
            return NoChangeResult("pending", redact_string(str(exc)) or type(exc).__name__)

    def _advance(self, row: NoChangeIntent) -> NoChangeResult:
        work = self.work.work(row.repo, row.issue)
        if work.terminal:
            return self._terminal(row, work.terminal)
        if row.status == "superseded" or not work.adopted or work.adopted.adoption_id != row.adoption or specification_pair_identity(work.adopted.pair) != row.pair:
            return self._record(row, "superseded", "A different adopted revision owns the work", row.verification)
        if work.hold or (work.reservation and work.reservation != row.request):
            return self._record(row, "pending", "A competing specification or product reservation owns the work", row.verification)

        reservation = self.work.final(row.request) if row.verification else None
        if reservation is None:
            if not row.verification:
                contract = self.verifier.contracts.current(row.repo, row.issue, expected_adoption_id=row.adoption)
                # The worker's unchanged source establishes that it produced no patch.
                # Only a full review of the current native product branch can prove delivery.
                result = self.verifier.verify_no_change(contract)
                if result.status != "pass" or not result.verification_id:
                    return self._record(row, "pending", result.reason or "No complete current requirement verification", "")
                self._record(row, "pending", "Awaiting ordered no-change delivery", result.verification_id)
                refreshed = self.get(row.id)
                assert refreshed is not None
                row = refreshed
            proof = self.verifier.current_pass(row.verification)
            if not proof or (proof.issue_number, proof.adoption_id, proof.target.kind, proof.target.repository.casefold()) != (row.issue, row.adoption, "no_change", row.repo):
                return self._record(row, "pending", "No-change verification is unavailable or superseded; fresh verification is required", "")
            try:
                reservation = self.final.reserve(row.request, row.verification)
            except WorkConflict:
                # A target read may have failed between the two current-pass reads.
                # Discard the old pass even if the same branch SHA later returns.
                self._record(row, "pending", "No-change reservation requires fresh verification", "")
                raise
        if (reservation.repository, reservation.issue_number, reservation.adoption_id, reservation.target.kind, reservation.target.verification_id) != (row.repo, row.issue, row.adoption, "no_change", row.verification):
            raise WorkConflict("The retained finalization reservation belongs to a different no-change handoff")
        decision = self.final.reconcile(reservation.request_id, reservation.token)
        if isinstance(decision, TerminalDecision):
            return self._terminal(row, decision)
        return self._record(row, "pending", decision.reason or "No-change finalization needs fresh verification", "")


def managed_no_change(github: GitHubClient, checkout: Path | None = None) -> ManagedNoChangeService:
    return ManagedNoChangeService(product_verifier(github, checkout))


def recover_managed_no_change(github: GitHubClient, repository: str) -> tuple[NoChangeResult, ...]:
    service = managed_no_change(github)
    return tuple(service.advance(key) for key in service.pending(repository))
