"""Exact pre-submission attestations from the ordinary Issue effect owner."""

from dataclasses import dataclass
from math import isfinite

from .github_request_governor import GitHubRequestDeferred
from .util.github_request_outcome import DeliveryCertainty


@dataclass(frozen=True)
class IssueProviderReadDeferral:
    repository: str
    issue_number: int
    adoption_id: str
    attempt: str
    incarnation: str
    phase: str
    reason: str
    retry_at: float

    def __post_init__(self) -> None:
        if not all((self.repository, self.adoption_id, self.attempt, self.incarnation, self.reason)) or self.issue_number <= 0 or self.phase not in {"provider-entry", "fenced-revalidation"} or not isfinite(self.retry_at) or self.retry_at <= 0:
            raise ValueError("Incomplete ordinary Issue pre-submission read deferral")


class IssueAccountingDeferred(Exception):
    """Fenced entry did not occur, but accounting cannot authorize release."""


class IssuePublicationBlocked(Exception):
    """Exact pre-send publication refusal with no remaining launch claim."""

    def __init__(self, incarnation: str, reason: str, *, accounting_refused: bool = False) -> None:
        self.incarnation = incarnation
        self.accounting_refused = accounting_refused
        super().__init__(reason)


class IssueProviderNotStarted(Exception):
    """The effect owner proved non-entry and completed exact local settlement."""

    def __init__(self, evidence: IssueProviderReadDeferral) -> None:
        self.evidence = evidence
        super().__init__(f"{evidence.phase}: {evidence.reason}; retry_at={evidence.retry_at}")


def retryable_read_deferral(exc: Exception) -> GitHubRequestDeferred | None:
    """Follow explicit authority wrapping, never presentation text or missing rows."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, GitHubRequestDeferred):
            outcome = current.outcome
            if outcome.context.kind == "read" and outcome.context.method.upper() in {"GET", "HEAD"} and outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT and isfinite(current.retry_at) and current.retry_at > 0:
                return current
            return None
        current = current.__cause__
    return None
