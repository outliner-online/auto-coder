"""Issue-scoped target selection before local and remote implementation diverge."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from .markdown_regions import authored_markdown_lines

if TYPE_CHECKING:
    from .util.gh_cache import GitHubClient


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
