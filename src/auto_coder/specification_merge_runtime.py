"""Compose registered specification PR work with repository-qualified Git object checkouts."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path

from .git_info import get_current_repo_name
from .runtime_locks import LockAcquisitionTimeout, ensure_lock_directory, file_lock, lock_path, runtime_root
from .specification_candidate_publication import _git
from .specification_candidates import SpecificationCandidateService
from .specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair, workflow_repository_client
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowPrBinding


@contextmanager
def _claim_progression(repository: str, kind: str, number: int | None) -> Iterator[bool]:
    # The workflow authority lives under the controller state directory, even
    # when its callers use different checkouts or runtime cache roots.
    key = hashlib.sha256(f"{kind}:{repository.casefold()}:{number}".encode()).hexdigest()
    guard = Path.home() / ".auto-coder" / "specification-progression-locks" / (key + ".lock")
    ensure_lock_directory(guard)
    with ExitStack() as stack:
        try:
            stack.enter_context(file_lock(guard, timeout=0, reentrant=False))
        except LockAcquisitionTimeout:
            yield False
        else:
            yield True


def claim_specification_progression(binding: WorkflowPrBinding) -> AbstractContextManager[bool]:
    return _claim_progression(binding.repository, "pr", binding.pr_number)


def claim_specification_family(repository: str, root_issue: int) -> AbstractContextManager[bool]:
    return _claim_progression(repository, "family", root_issue)


def _object_checkout(repository: ResolvedRepositoryIdentity) -> Path:
    """Keep each remote's object database separate from the controller's working tree."""
    name = repository.canonical_name
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name) or any(part in {".", ".."} for part in name.split("/")):
        raise ValueError("Invalid registered repository name")
    key = hashlib.sha256(f"{repository.repository_id}:{name.casefold()}".encode()).hexdigest()
    checkout = runtime_root() / "specification-workflow" / key
    guard = lock_path(name, checkout, "initialize-git")
    ensure_lock_directory(guard)
    with file_lock(guard):
        checkout.mkdir(parents=True, exist_ok=True)
        if not (checkout / ".git").is_dir():
            _git(checkout, "init", "--quiet")
        # An interrupted init may have created .git before registering origin.
        if "origin" not in _git(checkout, "remote").decode().splitlines():
            _git(checkout, "remote", "add", "origin", f"https://github.com/{name}.git")
        if (get_current_repo_name(str(checkout)) or "").casefold() != name.casefold():
            raise ValueError("Git object checkout differs from its recorded repository")
    return checkout


def specification_candidates_for_pair(github: GitHubClient, pair: ResolvedSpecificationPair) -> SpecificationCandidateService:
    """Use the fixed pair. The scoped GitHub client selects credentials separately for every remote."""
    if pair.implementation.canonical_name.casefold() == pair.specification.canonical_name.casefold() or pair.implementation.repository_id is not None and pair.implementation.repository_id == pair.specification.repository_id:
        raise ValueError("A distinct recorded specification repository is required")
    product = Path.cwd()
    if (get_current_repo_name(str(product)) or "").casefold() != pair.implementation.canonical_name.casefold():
        product = _object_checkout(pair.implementation)
    planning = workflow_repository_client(github, pair.specification.canonical_name)
    return SpecificationCandidateService(pair.implementation.canonical_name, github, planning, product, _object_checkout(pair.specification))
