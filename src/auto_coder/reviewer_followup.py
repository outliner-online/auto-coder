"""One-shot instructions for a retained ordinary reviewer."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from .adversarial_validation_attempts import AdversarialValidationAttemptRepository

if TYPE_CHECKING:
    from .adversarial_validator import AdversarialValidationResult


@dataclass(frozen=True)
class ReviewTarget:
    repository: str
    pr_number: int
    head_sha: str
    attempt_id: str


class FollowupRefused(RuntimeError):
    pass


class ReviewerFollowup:
    """Controller-owned handle. Authorization comes from the hosting operator service."""

    def __init__(self, attempts: AdversarialValidationAttemptRepository, attempt_id: str, authorize: Callable[[str, ReviewTarget], bool] | None = None):
        self.attempts = attempts
        self.attempt_id = attempt_id
        self._authorize = authorize
        self._resume: Callable[[str, str], AdversarialValidationResult] | None = None
        self.database = attempts.storage_path.with_suffix(".followups.sqlite3")

    def spent(self) -> bool:
        """Duplicate wake after delivery must not restart the original review."""
        if not self.database.exists():
            return False
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT 1 FROM turns WHERE attempt=?", (self.attempt_id,)).fetchone() is not None

    def _check(self, target: ReviewTarget) -> None:
        if target.repository != self.attempts.repo_name or target.attempt_id != self.attempt_id or type(target.pr_number) is not int or not target.head_sha:
            raise FollowupRefused("Wrong repository or attempt")
        attempt = self.attempts.get(target.attempt_id)
        if not attempt or (attempt.pr_number, attempt.head_sha) != (target.pr_number, target.head_sha) or attempt.sequence != self.attempts.latest_sequence(target.pr_number, target.head_sha):
            raise FollowupRefused("Missing or stale PR review attempt")

    def follow_up(self, principal: str, target: ReviewTarget, instruction: str) -> AdversarialValidationResult:
        """Use an authenticated principal supplied by the host, never reviewer text."""
        if not principal or self._authorize is None or self._authorize(principal, target) is not True:
            raise PermissionError("Reviewer follow-up requires operator authorization")
        self._check(target)
        if not instruction.strip() or len(instruction.encode()) > 4096 or "\x00" in instruction:
            raise ValueError("Expected one nonempty instruction of at most 4096 bytes")
        if self._resume is None:
            raise FollowupRefused("No live reviewer context retained")
        return self._resume(principal, instruction)

    def _deliver(self, target: ReviewTarget, principal: str, instruction: str, binding: str, original: AdversarialValidationResult, current: Callable[[], bool], send: Callable[[], str], validate: Callable[[str], AdversarialValidationResult]) -> AdversarialValidationResult:
        self._check(target)
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS turns (
                attempt TEXT PRIMARY KEY, repository TEXT, pr INTEGER, head TEXT, binding TEXT,
                principal TEXT, instruction TEXT, original TEXT, verdict TEXT, category TEXT,
                reason TEXT, reply TEXT, outcome TEXT DEFAULT 'delivery uncertain',
                created TEXT DEFAULT CURRENT_TIMESTAMP)""")
            if db.execute("SELECT 1 FROM turns WHERE attempt=?", (target.attempt_id,)).fetchone():
                raise FollowupRefused("Follow-up already reserved or delivered")
            if not current():
                raise FollowupRefused("Stale reviewer context before delivery")
            self._check(target)
            with db:
                reserved = db.execute(
                    """INSERT INTO turns(attempt,repository,pr,head,binding,principal,instruction,original,verdict,category,reason)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(attempt) DO NOTHING""",
                    (target.attempt_id, target.repository, target.pr_number, target.head_sha, binding, principal, instruction, original.raw_response, original.result, original.diagnostic_category, original.diagnostic_reason),
                )
                if not reserved.rowcount:
                    raise FollowupRefused("Follow-up already reserved or delivered")
            reply = send()
            with db:
                db.execute("UPDATE turns SET reply=?, outcome='unvalidated' WHERE attempt=?", (None if "verification_probe" in reply else reply, target.attempt_id))
            self._check(target)
            if not current():
                raise FollowupRefused("Stale reviewer context after delivery")
            try:
                result = validate(reply)
            except Exception:
                with db:
                    db.execute("UPDATE turns SET outcome='rejected' WHERE attempt=?", (target.attempt_id,))
                raise
            with db:
                db.execute("UPDATE turns SET outcome=? WHERE attempt=?", (result.result, target.attempt_id))
            return result


GAP_INSTRUCTION = "For new gaps, omit `gap_id`. For existing gaps, return the exact recorded ID as a string. Do not change the findings, evidence, verdict, or other fields."


def is_gap_type_error(result: AdversarialValidationResult) -> bool:
    return (result.result, result.diagnostic_category, result.summary, result.diagnostic_reason) == ("ERROR", "schema_error", "Malformed test-oracle gap identity", "gap_id must be a string")
