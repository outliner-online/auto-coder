"""Inspect and explicitly acknowledge persistent PR automation stops."""

from __future__ import annotations

import json
from dataclasses import asdict

import click

from .cli_commands_utils import get_github_token_or_fail
from .pr_automation_guard import PRGuardStore
from .util.gh_cache import GitHubClient


@click.group(name="pr-safety")
def pr_safety_group() -> None:
    """Inspect PR automation stops and grant an operator-reviewed continuation."""


@pr_safety_group.command(name="status")
@click.option("--repo", required=True)
@click.option("--pr", required=True, type=click.IntRange(min=1))
def pr_safety_status(repo: str, pr: int) -> None:
    """Print retained stop evidence and its acknowledgement history."""
    try:
        store = PRGuardStore()
        click.echo(json.dumps({"repository": repo, "pr_number": pr, "decision": asdict(store.status(repo, pr)), "events": store.events(repo, pr)}, indent=2, sort_keys=True))
    except Exception as exc:
        raise click.ClickException(f"PR safety state is unavailable: {exc}") from exc


@pr_safety_group.command(name="resume")
@click.option("--repo", required=True)
@click.option("--pr", required=True, type=click.IntRange(min=1))
@click.option("--expected-head", required=True)
@click.option("--reason", required=True)
@click.option("--github-token", envvar="GITHUB_TOKEN", hidden=True)
def pr_safety_resume(repo: str, pr: int, expected_head: str, reason: str, github_token: str | None) -> None:
    """Acknowledge this stop and allow thirty additional observed commits.

    This does not start a stopped worker, bypass other PR gates, or invoke a
    coding agent. Ordinary polling or explicit processing may evaluate it next.
    """
    if not reason.strip():
        raise click.UsageError("--reason must explain the external intervention")
    try:
        repository = PRGuardStore._identity(repo, pr)
        store = PRGuardStore()
        stop_generation = store.stop_generation(repository, pr)
        token = get_github_token_or_fail(github_token)
        github = GitHubClient(token=token)
        history = github.get_pr_automation_history_strict(repository, pr)
        decision = store.resume(repository, pr, history, expected_head=expected_head, reason=reason, expected_stop_generation=stop_generation)
        click.echo(json.dumps({"repository": repository, "pr_number": pr, "decision": asdict(decision)}, indent=2, sort_keys=True))
    except Exception as exc:
        raise click.ClickException(f"PR automation was not resumed: {exc}") from exc


@pr_safety_group.command(name="recover-issue-publication")
@click.option("--repo", required=True)
@click.option("--job", required=True)
@click.option("--pr", required=True, type=click.IntRange(min=1))
@click.option("--expected-head", required=True)
@click.option("--expected-parent", required=True)
@click.option("--expected-result", required=True)
@click.option("--expected-owner", required=True)
@click.option("--expected-execution", required=True)
@click.option("--expected-adoption", required=True)
@click.option("--reason", required=True)
@click.option("--github-token", envvar="GITHUB_TOKEN", hidden=True)
def recover_issue_publication(repo: str, job: str, pr: int, expected_head: str, expected_parent: str, expected_result: str, expected_owner: str, expected_execution: str, expected_adoption: str, reason: str, github_token: str | None) -> None:
    """Authorize one exact manual recovery; ordinary polling retains all PR gates."""
    from .deployment_channel import validate_repository_ownership
    from .execution_trace import EventKind, Outcome, get_trace_collector
    from .implementation_slots import ImplementationSlotRepository
    from .issue_job_finalizer import IssueJobFinalizer
    from .issue_publication_recovery import IssuePublicationRecovery
    from .local_job_handoff import LocalJobStore
    from .security_utils import redact_string

    try:
        validate_repository_ownership(repo)
        github = GitHubClient(token=get_github_token_or_fail(github_token))
        store = LocalJobStore()
        record = store.get(job)
        if record is None or record.repository != repo:
            raise ValueError("Exact retained job is unavailable in this repository")

        def forbidden_create(*_args):
            raise RuntimeError("Manual recovery cannot create a PR")

        finalizer = IssueJobFinalizer(store, ImplementationSlotRepository(repo, 1), github.find_pr_by_head_branch_strict, forbidden_create, github=github)
        request = IssuePublicationRecovery(repo, job, pr, expected_head, expected_parent, expected_result, expected_owner, expected_execution, expected_adoption, reason)
        collector = get_trace_collector()
        with collector.start_execution(repository=repo, item_type="issue", item_number=record.target_number, origin="explicit-single-target", stage_id="issue.local-publication-finalization", label="Manual Issue publication recovery") as handle:
            result = finalizer.recover_manual_publication(request)
            outcome = Outcome.COMPLETED if result.disposition == "published" else Outcome.DEFERRED
            collector.record_event(
                EventKind.STAGE_RESULT,
                stage_id="issue.local-publication-finalization",
                origin="explicit-single-target",
                label="Manual Issue publication recovery",
                outcome=outcome,
                facts={"job_id": job, "disposition": result.disposition, "pr_number": result.pr_number, "diagnostic": redact_string(result.diagnostic), "pending_reason": result.pending_reason.value if result.pending_reason else "", "manual_recovery": True},
            )
            handle.set_outcome(outcome)
        if result.disposition != "published":
            raise ValueError(result.diagnostic)
        click.echo(json.dumps(asdict(result), sort_keys=True))
    except Exception as exc:
        raise click.ClickException(redact_string(f"Manual publication recovery unavailable: {exc}")) from exc


@pr_safety_group.command(name="retry-issue-pr-creation")
@click.option("--repo", required=True)
@click.option("--job", help="Original retained Issue job ID.")
@click.option("--issue", type=click.IntRange(min=1), help="Select the unique retained job with this Issue and pushed SHA.")
@click.option("--expected-head", required=True, help="Full SHA of the original pushed result.")
@click.option("--github-token", envvar="GITHUB_TOKEN", hidden=True)
def retry_issue_pr_creation(repo: str, job: str | None, issue: int | None, expected_head: str, github_token: str | None) -> None:
    """Reconcile or retry only an unresolved Issue PR create for this pushed job."""
    from functools import partial

    from .automation_config import AutomationConfig
    from .deployment_channel import validate_repository_ownership
    from .execution_trace import EventKind, Outcome, get_trace_collector
    from .implementation_slots import ImplementationSlotRepository
    from .issue_job_finalizer import IssueJobFinalizer
    from .issue_processor import publish_issue_job_pr
    from .local_job_handoff import LocalJobStore
    from .security_utils import redact_string
    from .util.gh_cache import create_controller_client

    if (job is None) == (issue is None):
        raise click.UsageError("Specify exactly one of --job or --issue")
    try:
        validate_repository_ownership(repo)
        store = LocalJobStore()
        if issue is not None:
            matches = [entry.job for entry in store.issue_job_evidence(repo, issue) if any(effect.name == "push" and effect.state == "completed" and effect.evidence == expected_head for effect in entry.effects)]
            if len(matches) != 1:
                raise ValueError("Expected a unique retained Issue job for this pushed head")
            job = matches[0].job_id
        assert job is not None
        record = store.get(job)
        if record is None or record.repository != repo:
            raise ValueError("Exact retained job is unavailable in this repository")
        token = get_github_token_or_fail(github_token)
        operator = GitHubClient(token=token)
        github = create_controller_client(repo, provided_token=token)
        publisher = partial(publish_issue_job_pr, github=github, config=AutomationConfig(repo_name=repo), store=store)
        finalizer = IssueJobFinalizer(store, ImplementationSlotRepository(repo, 1), github.find_pr_by_head_branch_strict, publisher, github=github)
        collector = get_trace_collector()
        stage = "issue.local-publication-finalization"
        label = "Operator Issue PR creation retry"
        with collector.start_execution(repository=repo, item_type="issue", item_number=record.target_number, origin="explicit-single-target", stage_id=stage, label=label) as handle:
            result = finalizer.retry_pr_creation(record, expected_head, operator)
            outcome = Outcome.COMPLETED if result.disposition == "published" else Outcome.DEFERRED
            collector.record_event(
                EventKind.STAGE_RESULT,
                stage_id=stage,
                origin="explicit-single-target",
                label=label,
                outcome=outcome,
                facts={"job_id": job, "disposition": result.disposition, "pr_number": result.pr_number, "diagnostic": redact_string(result.diagnostic), "pr_creation_retry": True},
            )
            handle.set_outcome(outcome)
        if result.disposition != "published":
            raise ValueError(result.diagnostic)
        click.echo(json.dumps(asdict(result), sort_keys=True))
    except Exception as exc:
        raise click.ClickException(redact_string(f"PR creation retry unavailable: {exc}")) from exc
