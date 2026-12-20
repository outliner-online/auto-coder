"""Join retained Issue targets with cloud launch evidence without performing provider work."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .cloud_run import CloudRun, CloudRunRepository
from .issue_destination import IssueDestination, Selection, retained_destination, select_destination, verify_destination
from .retry_dispatch import RetryDispatchRepository, RetryHandoff

if TYPE_CHECKING:
    from .util.gh_cache import GitHubClient


class CloudDestinationConflict(ValueError):
    """Missing or contradictory authority to use a cloud destination."""


def provider_destination(repository: str, issue: int, default: str, body: str, selected: IssueDestination | None) -> IssueDestination:
    """Reopen the durable selection. Never reinterpret body edits as provider authority."""
    try:
        retained = retained_destination(repository, issue)
    except ValueError as exc:
        raise CloudDestinationConflict(str(exc)) from exc
    if selected is not None and selected != retained:
        raise CloudDestinationConflict(f"Missing or changed Issue destination for {repository}#{issue}")
    if retained is None:
        # Compatibility with a directly invoked pre-binding provider. An
        # explicit target always requires the ordinary admission transaction.
        requested = select_destination(body, default)
        if requested.explicit or requested.state != Selection.SELECTED:
            raise CloudDestinationConflict(f"Target-Branch for {repository}#{issue} has no admitted destination")
        return requested
    if not retained.explicit and retained.branch != default:
        raise CloudDestinationConflict(f"Recorded default destination differs from the adopted branch for {repository}#{issue}")
    return retained


def require_live_destination(github: GitHubClient, repository: str, issue: int, selected: IssueDestination) -> None:
    """Fresh sends require a live head. Accepted receipt reconciliation never calls this."""
    if selected.explicit:
        current = provider_destination(repository, issue, selected.branch, "", selected)
        checked = verify_destination(github, repository, current)
        if checked.state != Selection.SELECTED:
            raise CloudDestinationConflict(f"{repository}#{issue}: {checked.diagnostic}")


def require_cloud_evidence(repository: str, issue: int, destination: IssueDestination | None, *, run: CloudRun | None = None, handoff: RetryHandoff | None = None) -> None:
    """Check independent journal evidence before accepting or repairing an existing projection."""
    try:
        config = handoff.launch_config if handoff else {}
    except ValueError as exc:
        raise CloudDestinationConflict(f"Unreadable retry destination for {repository}#{issue}") from exc
    if not destination or not destination.explicit:
        if (run and run.explicit_destination) or config.get("explicit_destination"):
            raise CloudDestinationConflict(f"Missing targeted Issue destination for {repository}#{issue}")
        return

    target = f"{repository}#{issue} on {destination.branch}"
    if run and ((run.repo_name, run.issue_number, run.provider, run.base_branch) != (repository, issue, "codex-cloud", destination.branch) or run.publication_head_repository != repository or not run.publication_head_ref or run.publication_head_ref == destination.branch):
        raise CloudDestinationConflict(f"CloudRun destination contradicts the bound target for {target}")
    if handoff:
        if (handoff.repository, handoff.issue_number, handoff.route, config.get("base_branch")) != (repository, issue, "codex-cloud", destination.branch) or config.get("publication_head_repository", repository) != repository:
            raise CloudDestinationConflict(f"Retained retry route contradicts the bound destination for {target}")
        if run:
            if (run.launch_identity, run.attempt, run.backend_name, run.implementation_attempt) != (handoff.request_id, handoff.numeric_attempt, handoff.backend_name, handoff.attempt_id):
                raise CloudDestinationConflict(f"CloudRun does not identify the original retry delivery for {target}")
            if (handoff.external_id and run.task_id and run.task_id != handoff.external_id) or (handoff.environment_id and run.environment_id != handoff.environment_id):
                raise CloudDestinationConflict(f"CloudRun provider identity contradicts the original retry destination for {target}")
            for field in ("adoption_id", "implementation_attempt", "implementation_incarnation", "publication_head_ref", "publication_attempt", "specification_repository", "specification_branch"):
                if field in config and config[field] != getattr(run, field):
                    raise CloudDestinationConflict(f"CloudRun {field} contradicts the retained retry route for {target}")


def require_cloud_history(repository: str, issue: int, destination: IssueDestination | None) -> None:
    """A fresh backend or an edited Issue cannot discard a known cloud target."""
    runs = CloudRunRepository(repository).list_for_issue(issue)
    for run in runs:
        if run.provider == "codex-cloud" or run.explicit_destination:
            require_cloud_evidence(repository, issue, destination, run=run)
    for handoff in RetryDispatchRepository.read_for_issue(repository, issue):
        if handoff.route == "codex-cloud":
            matching = next((run for run in runs if run.attempt == handoff.numeric_attempt or run.launch_identity == handoff.request_id), None)
            require_cloud_evidence(repository, issue, destination, run=matching, handoff=handoff)
