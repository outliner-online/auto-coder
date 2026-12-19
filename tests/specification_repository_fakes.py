"""Test support for recording an already-admitted specification pair."""

from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair, SpecificationPairStore


def bind_specification_pair(repository: str, issue_number: int, attempt_id: str, *, implementation_branch: str = "main") -> None:
    """Persist the prerequisite pair for tests that begin after admission."""
    SpecificationPairStore().bind(
        issue_number,
        attempt_id,
        ResolvedSpecificationPair(
            ResolvedRepositoryIdentity(repository, 1, implementation_branch),
            ResolvedRepositoryIdentity("owner/specifications", 2, "main"),
            "owner/specifications",
        ),
    )
