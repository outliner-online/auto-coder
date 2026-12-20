"""Issue-scoped target selection before local and remote implementation diverge."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from .markdown_regions import authored_markdown_lines

if TYPE_CHECKING:
    from .issue_dispatch import IssueDispatchGuard
    from .local_job_handoff import LocalJobStore
    from .specification_repository import ResolvedRepositoryIdentity
    from .util.gh_cache import GitHubClient
    from .workflow_pr_binding import WorkflowPrBinding


class Selection(StrEnum):
    SELECTED = "selected"
    INVALID = "invalid"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class IssueDestination:
    state: Selection
    branch: str = ""
    explicit: bool = False
    diagnostic: str = ""


def select_destination(body: str, default: str) -> IssueDestination:
    fields = [line.removeprefix("Target-Branch:").strip() for _, line in authored_markdown_lines(body) if line.startswith("Target-Branch:")]
    if not fields:
        return IssueDestination(Selection.SELECTED, default)
    branch = fields[0]
    if len(fields) != 1 or not branch or branch.startswith(("-", "refs/")) or branch in ("HEAD", "@") or "\0" in branch or subprocess.run(["git", "check-ref-format", f"refs/heads/{branch}"], capture_output=True, timeout=5).returncode:
        return IssueDestination(Selection.INVALID, diagnostic="Expected exactly one Target-Branch field with a valid short Git branch name")
    return IssueDestination(Selection.SELECTED, branch, True)


def verify_destination(client: GitHubClient, repository: str, selected: IssueDestination) -> IssueDestination:
    """The branches resource resolves only heads. Refuse redirects to a renamed branch."""
    branch = selected.branch
    try:
        observed = client.get_repository_branch(repository, branch)
    except Exception as exc:
        if getattr(exc, "code", None) == 404 or getattr(getattr(exc, "response", None), "status_code", None) == 404:
            return IssueDestination(Selection.MISSING, branch, True, f"Missing remote refs/heads/{branch}")
        return IssueDestination(Selection.UNAVAILABLE, branch, True, f"Cannot verify remote refs/heads/{branch}")
    if isinstance(observed, Mapping) and observed.get("name") == branch:
        commit = observed.get("commit")
        sha = commit.get("sha") if isinstance(commit, Mapping) else None
        if isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha) and sha != "0" * 40:
            return selected
    return IssueDestination(Selection.UNAVAILABLE, branch, True, f"Expected an exact remote refs/heads/{branch} with a commit")


def retained_destination(repository: str, issue: int, *, guard: IssueDispatchGuard | None = None, role: WorkflowPrBinding | None = None, known_explicit: bool = False) -> IssueDestination | None:
    """Only a successful empty lookup denotes pre-binding work."""
    from .issue_dispatch import IssueDispatchGuard
    from .specification_work_state import WorkConflict

    try:
        destination = (guard or IssueDispatchGuard()).issue_destination(repository, issue)
    except Exception as exc:
        raise WorkConflict(f"Cannot read Issue destination for {repository}#{issue} ({type(exc).__name__})") from exc
    if destination is not None and (destination.state is not Selection.SELECTED or not destination.branch):
        raise WorkConflict(f"Unresolved Issue destination for {repository}#{issue}")
    if (known_explicit or (role and role.explicit_destination)) and (not destination or not destination.explicit or (role and destination.branch != role.target_branch)):
        raise WorkConflict(f"Missing or contradictory retained Issue destination for {repository}#{issue}")
    return destination


def implementation_branch(product: ResolvedRepositoryIdentity, issue: int, *, guard: IssueDispatchGuard | None = None, role: WorkflowPrBinding | None = None, known_explicit: bool | None = None) -> str:
    """Resolve the effective product branch without rewriting the adopted repository pair."""
    from .specification_work_state import WorkConflict

    destination = retained_destination(product.canonical_name, issue, guard=guard, role=role, known_explicit=bool(known_explicit))
    if destination is None:
        return product.target_branch
    if known_explicit is False and destination.explicit:
        raise WorkConflict("An explicit Issue destination contradicts the job's default-branch provenance")
    if not destination.explicit and destination.branch != product.target_branch:
        raise WorkConflict("Recorded default Issue destination differs from the adopted product branch")
    return destination.branch


def synchronous_target_refusal(repository: str, issue: int, body: str, default: str, *, jobs: LocalJobStore | None = None, replay: bool = False) -> str:
    """Legacy synchronous replacement has no job-owned fetch or publication guards."""
    from .cloud_issue_destination import require_cloud_history
    from .local_job_handoff import LocalJobStore

    try:
        prior = retained_destination(repository, issue)
        require_cloud_history(repository, issue, prior)
        (jobs or LocalJobStore()).check_issue_destination(repository, issue, prior)
        # A verified retained receipt needs neither a new provider nor a
        # fresh branch read. Body edits cannot change that handoff.
        if replay:
            return ""
        selected = prior or select_destination(body, default)
        if selected.state != Selection.SELECTED:
            return selected.diagnostic
        if selected.explicit:
            return "Target-Branch requires a destination-aware provider"
    except Exception as exc:
        return f"Cannot verify the retained Issue destination ({exc})"
    return ""


def require_pr_destination(
    client: GitHubClient | None,
    repository: str,
    issue: int,
    number: int,
    branch: str,
    *,
    head_ref: str,
    head_repository: str,
    open_head: str = "",
    observed: Mapping | None = None,
    read: Callable[[], Mapping] | None = None,
    guard: IssueDispatchGuard | None = None,
    role: WorkflowPrBinding | None = None,
    expected_state: str = "",
) -> None:
    """Validate an owned handoff or fresh send. Never infer ownership from PR prose."""
    from .specification_work_state import WorkConflict

    destination = retained_destination(repository, issue, guard=guard, role=role)
    if not destination or not destination.explicit:
        return
    expected = f"{repository}#{issue} on {destination.branch}"
    if destination.branch != branch or type(number) is not int or number <= 0 or not head_ref or not head_repository:
        raise WorkConflict(f"Publication identity conflicts with bound destination for {expected}")
    try:
        if observed is not None:
            pr = observed
        elif read is not None:
            pr = read()
        elif client is not None:
            pr = client.get_pull_request_metadata_strict(repository, number)
        else:
            raise ValueError("Missing live PR reader")
        base, head = pr["base"], pr["head"]
        actual = (pr["number"], base["repo"]["full_name"], base["ref"], head["repo"]["full_name"], head["ref"])
    except Exception as exc:
        raise WorkConflict(f"Cannot verify PR #{number} destination for {expected} ({type(exc).__name__})") from exc
    if type(actual[0]) is not int or actual != (number, repository, destination.branch, head_repository, head_ref):
        raise WorkConflict(f"PR #{number} repository, base or work head differs from the bound destination for {expected}")
    if expected_state and pr.get("state") != expected_state:
        raise WorkConflict(f"PR #{number} state changed while verifying its destination for {expected}")
    if open_head and (pr.get("state") != "open" or pr.get("merged") is not False or head.get("sha") != open_head):
        raise WorkConflict(f"PR #{number} no longer has the reviewed open head for {expected}")


def require_review_destination(repository: str, number: int, head: str, read: Callable[[], Mapping]) -> None:
    """The independent reviewer uses its own credential for the final native observation."""
    from .specification_work_state import WorkConflict, WorkStateStore
    from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository

    result = WorkflowPrBindingRepository(repository).get_by_pr(number)
    if result.disposition is WorkflowBindingDisposition.NOT_FOUND and not WorkStateStore().retained_implementation_binding(repository, number):
        return
    role = result.binding
    if result.disposition is not WorkflowBindingDisposition.CONFIRMED or not role:
        raise WorkConflict("Approval cannot verify the retained PR role")
    for issue in role.closing_members:
        require_pr_destination(None, repository, issue, number, role.target_branch, head_ref=role.head_ref, head_repository=role.head_repository, open_head=head, read=read, role=role)
