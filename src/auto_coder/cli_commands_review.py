"""Repository-scoped management commands for Issue review."""

from __future__ import annotations

from typing import Optional

import click


@click.group(name="review")
def review_group() -> None:
    """Review migration information for historical Issue workflows."""


def _positive_number(_ctx: click.Context, param: click.Parameter, value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    if not value.isdecimal() or value.startswith("0") or int(value) <= 0:
        raise click.BadParameter("must be a positive decimal Issue number", param=param)
    return int(value)


@review_group.command(name="rerun")
@click.option("--repo", required=True, help="Repository in OWNER/REPO form.")
@click.option("--issue", callback=_positive_number, help="Open standalone Issue number.")
@click.option("--family", callback=_positive_number, help="Open parent Issue number; includes all retained direct children.")
@click.option("all_", "--all", is_flag=True, help="Select all open standalone Issues and open native families in this repository.")
@click.option("--dry-run", is_flag=True, help="Show the specification review migration guidance.")
@click.option("--github-token", envvar="GITHUB_TOKEN", help="GitHub API token.")
def review_rerun(repo: str, issue: Optional[int], family: Optional[int], all_: bool, dry_run: bool, github_token: Optional[str]) -> None:
    """Explain how to review the specification for a tracked Issue."""
    if sum((issue is not None, family is not None, all_)) != 1:
        raise click.UsageError("exactly one of --issue, --family, or --all is required")
    raise click.ClickException("Issue-body review is retired. Review the registered specification pull request. For new work use auto-coder management submit-work.")
