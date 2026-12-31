"""CLI for the independent management resource server."""

import sqlite3
import sys
from pathlib import Path

import click


@click.group("management")
def management_group() -> None:
    """Run authenticated remote management services."""


@management_group.command("serve")
@click.option("--config", "config_path", required=True, type=click.Path(path_type=Path, exists=True, dir_okay=False))
def management_serve(config_path: Path) -> None:
    """Serve the management API from a validated configuration."""

    import uvicorn

    from .logger_config import setup_logger
    from .management.app import create_management_app
    from .management.oauth_config import load_management_settings

    try:
        settings = load_management_settings(config_path)
        if settings.bind_host == "0.0.0.0" and settings.local_development:
            from .management.fresh_new_management_binding import assert_admitted_new_docker_http_binding

            assert_admitted_new_docker_http_binding(settings)
        settings.state_root.mkdir(parents=True, exist_ok=True)
        app = create_management_app(settings)
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
        raise click.ClickException(f"invalid management configuration: {exc}") from exc
    setup_logger(stream=sys.stdout, log_file=str(settings.state_root / "logs" / "management.log"))
    uvicorn.run(app, host=settings.bind_host, port=settings.port, access_log=False)


@management_group.command("recover")
@click.option("--config", "config_path", required=True, type=click.Path(path_type=Path, exists=True, dir_okay=False))
@click.option("--request-id", required=True)
@click.option("--expected-supervisor", required=True)
@click.option("--expected-generation", type=int, required=True)
@click.option("--expected-runtime", required=True)
@click.option("--expected-receipt", required=True)
@click.option("--expected-source-receipt", default="", show_default=True)
def management_recover(config_path: Path, request_id: str, expected_supervisor: str, expected_generation: int, expected_runtime: str, expected_receipt: str, expected_source_receipt: str) -> None:
    """Request one local recovery of the already selected management child."""
    import hashlib
    import json
    import sqlite3
    from dataclasses import asdict

    from .management.bootstrap_supervisor import BootstrapConfig
    from .management.oauth_config import load_management_settings
    from .management.recovery_mailbox import RecoveryIntent, RecoveryMailbox

    try:
        settings = load_management_settings(config_path)
        if settings.bootstrap_config_path is None or settings.config_path is None:
            raise ValueError("management bootstrap is not configured")
        bootstrap = BootstrapConfig.read(settings.bootstrap_config_path)
        if bootstrap.oauth_root != settings.state_root or bootstrap.journal_root != settings.operation_state_root or (bootstrap.management_config is not None and bootstrap.management_config != settings.config_path):
            raise ValueError("management and bootstrap configuration differ")
        intent = RecoveryIntent(request_id, bootstrap.instance_id, expected_supervisor, expected_generation, expected_runtime, expected_receipt, expected_source_receipt, str(settings.config_path), hashlib.sha256(settings.config_path.read_bytes()).hexdigest())
        record = RecoveryMailbox(bootstrap.state_root, bootstrap.instance_id).submit(intent)
        click.echo(json.dumps(asdict(record), sort_keys=True))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        raise click.ClickException(f"recovery request unavailable: {exc}") from exc


@management_group.command("recovery-status")
@click.option("--config", "config_path", required=True, type=click.Path(path_type=Path, exists=True, dir_okay=False))
@click.option("--request-id", required=True)
def management_recovery_status(config_path: Path, request_id: str) -> None:
    """Read one locally submitted recovery request."""
    import json
    import sqlite3
    from dataclasses import asdict

    from .management.bootstrap_supervisor import BootstrapConfig
    from .management.oauth_config import load_management_settings
    from .management.recovery_mailbox import RecoveryMailbox

    try:
        settings = load_management_settings(config_path)
        if settings.bootstrap_config_path is None:
            raise ValueError("management bootstrap is not configured")
        bootstrap = BootstrapConfig.read(settings.bootstrap_config_path)
        if bootstrap.oauth_root != settings.state_root or bootstrap.journal_root != settings.operation_state_root or (bootstrap.management_config is not None and bootstrap.management_config != settings.config_path):
            raise ValueError("management and bootstrap configuration differ")
        record = RecoveryMailbox(bootstrap.state_root, bootstrap.instance_id).get(request_id)
        if record is None:
            raise ValueError("recovery request not found")
        click.echo(json.dumps(asdict(record), sort_keys=True))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        raise click.ClickException(f"recovery status unavailable: {exc}") from exc


@management_group.command("fresh-status")
@click.option("--config", "config_path", required=True, type=click.Path(path_type=Path, exists=True, dir_okay=False))
def management_fresh_status(config_path: Path) -> None:
    """Read local fresh-initialization launch and authenticated readiness."""
    import json
    import sqlite3

    from .management.bootstrap_supervisor import BootstrapConfig
    from .management.fresh_initialization import read_fresh_status
    from .management.oauth_config import load_management_settings

    try:
        settings = load_management_settings(config_path)
        if settings.bootstrap_config_path is None or settings.config_path is None:
            raise ValueError("management bootstrap is not configured")
        bootstrap = BootstrapConfig.read(settings.bootstrap_config_path)
        if bootstrap.oauth_root != settings.state_root or bootstrap.journal_root != settings.operation_state_root or (bootstrap.management_config is not None and bootstrap.management_config != settings.config_path):
            raise ValueError("management and bootstrap configuration differ")
        if bootstrap.new_instance_initialization:
            if bootstrap.fresh_guard_path is None:
                raise ValueError("NEW status guard is not configured")
            from .management.fresh_new_first_launch import read_new_first_status

            result = read_new_first_status(bootstrap.state_root, bootstrap.fresh_guard_path.parent, bootstrap.instance_id)
        else:
            result = read_fresh_status(bootstrap.state_root)
        click.echo(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        raise click.ClickException(f"fresh status unavailable: {exc}") from exc


def _operator_disposition(repo: str, issue: int, request_id: str, *, reason: str = "", prior: int | None = None, withdraw_spec_pr: int | None = None, expected_head: str | None = None, owner_evidence: str | None = None) -> None:
    import json
    from dataclasses import asdict

    from .managed_work_disposition import ManagedWorkDisposition
    from .security_utils import redact_string
    from .specification_work_state import InitialWithdrawal
    from .util.gh_cache import create_controller_client

    try:
        withdrawal = None
        if any(value is not None for value in (withdraw_spec_pr, expected_head, owner_evidence)):
            if withdraw_spec_pr is None or expected_head is None or owner_evidence is None:
                raise ValueError("Supply --withdraw-spec-pr, --expected-head and --owner-evidence together")
            withdrawal = InitialWithdrawal(withdraw_spec_pr, expected_head, owner_evidence)
        github = create_controller_client(repo)
        service = ManagedWorkDisposition(github)
        result = service.cancel(repo, issue, request_id, reason, withdrawal=withdrawal) if prior is None else service.register_successor(repo, prior, issue, request_id)
    except Exception as exc:
        raise click.ClickException(redact_string(str(exc))) from exc
    report = asdict(result)
    if withdrawal and result.status == "cancelled":
        report.update(withdrawn_spec_pr=withdrawal.pr_number, withdrawn_head=withdrawal.head_sha)
    try:
        from .managed_work_settlement import ManagedWorkSettlementService

        settled = ManagedWorkSettlementService(github).advance(result.repository, prior if prior is not None else issue)
        report.update(verified_product_delivery=settled.verified_product_delivery, cleanup_settled=settled.cleanup_settled, workflow_settled=settled.workflow_settled, settlement_reason=settled.reason)
    except Exception as exc:
        report.update(settlement_reason=redact_string(f"Settlement readback pending: {exc}"))
    click.echo(json.dumps(report, sort_keys=True))


@management_group.command("cancel-work")
@click.option("--repo", required=True, metavar="OWNER/REPO")
@click.option("--issue", type=click.IntRange(min=1), required=True)
@click.option("--request-id", required=True)
@click.option("--reason", required=True)
@click.option("--withdraw-spec-pr", type=click.IntRange(min=1), help="Also withdraw this registered initial specification PR for standalone work.")
@click.option("--expected-head", help="Full specification PR head SHA approved for withdrawal.")
@click.option("--owner-evidence", help="Stable reference to independent owner approval of this cancellation.")
def management_cancel_work(repo: str, issue: int, request_id: str, reason: str, withdraw_spec_pr: int | None, expected_head: str | None, owner_evidence: str | None) -> None:
    """Cancel one qualified managed Issue, preserving any prior delivery winner."""
    _operator_disposition(repo, issue, request_id, reason=reason, withdraw_spec_pr=withdraw_spec_pr, expected_head=expected_head, owner_evidence=owner_evidence)


@management_group.command("register-successor")
@click.option("--repo", required=True, metavar="OWNER/REPO")
@click.option("--prior", type=click.IntRange(min=1), required=True)
@click.option("--issue", type=click.IntRange(min=1), required=True)
@click.option("--request-id", required=True)
def management_register_successor(repo: str, prior: int, issue: int, request_id: str) -> None:
    """Link an explicitly selected new Issue to its terminal predecessor."""
    _operator_disposition(repo, issue, request_id, prior=prior)


@management_group.command("submit-work")
@click.option("--repo", required=True, metavar="OWNER/REPO")
@click.option("--issue", type=click.IntRange(min=1), required=True)
@click.option("--request-id", required=True)
@click.option("--group", "group_values", multiple=True, metavar="N[,N...]", help="Specify the exact children for each specification PR. Repeat to partition the entire family.")
@click.option("--expected-plan", help="Current plan ID for an explicit change of the submitted family.")
@click.option("--recover-tracking-parent", is_flag=True, help="Recover an unstarted root-only submission with --expected-plan.")
def management_submit_work(repo: str, issue: int, request_id: str, group_values: tuple[str, ...], expected_plan: str | None, recover_tracking_parent: bool) -> None:
    """Submit a standalone Issue or the direct children of a tracking Issue."""
    import json
    from dataclasses import asdict

    from .automation_config import AutomationConfig
    from .managed_family import FamilyBlocked, FamilyDeferred
    from .managed_specification_workflow import ManagedSpecificationWorkflow
    from .security_utils import redact_string
    from .util.gh_cache import create_controller_client

    groups = []
    for value in group_values:
        numbers = value.split(",")
        if any(not n.strip().isascii() or not n.strip().isdecimal() or int(n) < 1 for n in numbers):
            raise click.BadParameter("each group must contain comma-separated positive Issue numbers", param_hint="--group")
        groups.append(tuple(sorted(int(n) for n in numbers)))
    try:
        workflow = ManagedSpecificationWorkflow(create_controller_client(repo), AutomationConfig(repo_name=repo))
        submission = workflow.submit(repo, issue, request_id, groups=tuple(groups) if groups else None, expected_plan_id=expected_plan, capture_submission=True, recover_tracking_parent=recover_tracking_parent)
    except FamilyBlocked as exc:
        raise click.ClickException("Submission blocked: " + redact_string(str(exc))) from exc
    except FamilyDeferred as exc:
        raise click.ClickException("Submission deferred: " + redact_string(str(exc))) from exc
    except Exception as exc:
        raise click.ClickException("Submission unavailable: " + redact_string(str(exc))) from exc
    click.echo(json.dumps(asdict(submission), sort_keys=True))


@management_group.command("amend-specification")
@click.option("--repo", required=True, metavar="OWNER/REPO")
@click.option("--issue", required=True, type=click.IntRange(min=1))
@click.option("--request-id", required=True)
@click.option("--expected-commit", required=True, help="Full adopted specification integration SHA.")
@click.option("--expected-generation", required=True, type=click.IntRange(min=1))
@click.option("--owner-evidence", required=True, help="Stable reference to owner approval of this amendment.")
@click.option("--document", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path), help="Complete amended UTF-8 Markdown specification.")
def management_amend_specification(repo: str, issue: int, request_id: str, expected_commit: str, expected_generation: int, owner_evidence: str, document: Path) -> None:
    """Submit one owner-authorized amendment for normal specification review."""
    import json
    from dataclasses import asdict

    from .automation_config import AutomationConfig
    from .managed_specification_workflow import ManagedSpecificationWorkflow
    from .security_utils import redact_string
    from .specification_candidate_publication import AMENDMENT_MAX_BYTES
    from .util.gh_cache import create_controller_client

    try:
        workflow = ManagedSpecificationWorkflow(create_controller_client(repo), AutomationConfig(repo_name=repo))
        with document.open("rb") as stream:
            content = stream.read(AMENDMENT_MAX_BYTES + 1)
        if len(content) > AMENDMENT_MAX_BYTES:
            raise ValueError("Amendment document exceeds 96 KiB")
        result = workflow.amend(repo, issue, request_id, expected_commit, expected_generation, owner_evidence, content.decode("utf-8"))
    except Exception as exc:
        raise click.ClickException("Amendment unavailable: " + redact_string(str(exc))) from exc
    click.echo(json.dumps(asdict(result), sort_keys=True))


@management_group.command("advance-specification")
@click.option("--repo", required=True, metavar="OWNER/REPO", help="Canonical product repository.")
@click.option("--spec-repo", required=True, metavar="OWNER/REPO", help="Canonical registered specification repository.")
@click.option("--pr", required=True, type=click.IntRange(min=1))
@click.option("--expected-head", required=True, help="Full specification PR head SHA.")
@click.option("--expected-generation", required=True, multiple=True, metavar="ISSUE=GENERATION", help="Exact work generation of each registered product Issue. Repeat for grouped work.")
def management_advance_specification(repo: str, spec_repo: str, pr: int, expected_head: str, expected_generation: tuple[str, ...]) -> None:
    """Run one review and adoption pass for an already registered specification PR."""
    import json
    import re
    from dataclasses import asdict, replace

    from .security_utils import redact_string
    from .specification_operator_progression import advance_registered_specification

    if click.get_current_context().find_root().params.get("force"):
        raise click.UsageError("advance-specification cannot be combined with --force")
    pattern = r"[A-Za-z0-9_-]+/[A-Za-z0-9_][A-Za-z0-9_.-]*"
    for option, repository in (("--repo", repo), ("--spec-repo", spec_repo)):
        if not re.fullmatch(pattern, repository):
            raise click.BadParameter("expected a canonical OWNER/REPO", param_hint=option)
    if repo.casefold() == spec_repo.casefold():
        raise click.BadParameter("expected a distinct specification repository", param_hint="--spec-repo")
    if not re.fullmatch(r"[0-9a-fA-F]{40}", expected_head):
        raise click.BadParameter("expected a full 40-character Git commit SHA", param_hint="--expected-head")
    generations: dict[int, int] = {}
    for value in expected_generation:
        if not re.fullmatch(r"[1-9][0-9]{0,18}=[1-9][0-9]{0,18}", value):
            raise click.BadParameter("expected positive ISSUE=GENERATION", param_hint="--expected-generation")
        issue, generation = map(int, value.split("="))
        if issue in generations:
            raise click.BadParameter("each Issue must be supplied once", param_hint="--expected-generation")
        generations[issue] = generation
    try:
        report = advance_registered_specification(repo, spec_repo, pr, expected_head.lower(), tuple(sorted(generations.items())))
    except Exception as exc:
        raise click.ClickException("Specification progression unavailable: " + redact_string(str(exc))) from exc
    click.echo(json.dumps(asdict(replace(report, reason=redact_string(report.reason))), sort_keys=True))
    if report.status not in {"adopted", "already-adopted"}:
        raise click.exceptions.Exit(3)


@management_group.command("recover-external-delivery")
@click.option("--repo", required=True, metavar="OWNER/REPO")
@click.option("--issue", required=True, type=click.IntRange(min=1))
@click.option("--pr", required=True, type=click.IntRange(min=1))
@click.option("--head", required=True)
@click.option("--result", required=True)
@click.option("--target", required=True)
@click.option("--expected-generation", required=True, type=click.IntRange(min=1))
@click.option("--expected-specification", required=True, help="Exact adopted specification integration SHA.")
@click.option("--apply", is_flag=True, help="Commit only the proven delivery to the local work store.")
@click.option("--dependent", multiple=True, type=click.IntRange(min=1), help="Read a direct dependent's admission after settlement.")
def recover_external_delivery(repo: str, issue: int, pr: int, head: str, result: str, target: str, expected_generation: int, expected_specification: str, apply: bool, dependent: tuple[int, ...]) -> None:
    """Prove one already merged product PR. Defaults to dry-run."""
    import json
    import re
    from dataclasses import asdict

    from .external_product_delivery import ExternalDelivery, settle_external
    from .managed_family import ManagedFamilyStore
    from .managed_family_admission import _FamilyReceipts
    from .managed_implementation_contract import ManagedImplementationContracts
    from .security_utils import redact_string
    from .specification_product_merge import ProductMergePolicy
    from .specification_product_verification import ProductVerificationService
    from .specification_work_state import WorkStateStore
    from .util.gh_cache import create_controller_client

    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_][A-Za-z0-9_.-]*", repo):
            raise ValueError("Expected OWNER/REPO")
        expected = ExternalDelivery(repo, issue, pr, head, result, target, expected_generation, expected_specification)
        work = WorkStateStore(existing=True)
        github = create_controller_client(repo)
        policy = ProductMergePolicy(ProductVerificationService(github, ManagedImplementationContracts(github, work=work)))
        before = work.work(repo, issue)
        plan = ManagedFamilyStore(work, existing=True).for_issue(repo, issue) if dependent else None
        if dependent and (not plan or any(issue not in plan.member(n).dependencies for n in dependent)):
            raise ValueError("Expected direct dependents of the selected work")
        decision = settle_external(policy, expected, apply=apply)
        status = "already-delivered" if before.terminal else "applied" if apply else "dry-run"
        click.echo(json.dumps({"status": status, "expected": asdict(expected), "receipt": asdict(decision), "recorded": work.work(repo, issue).terminal == decision}, sort_keys=True))
        if plan:
            receipts = _FamilyReceipts(work, plan)
            for n in dependent:
                gate = receipts.gate(github, n)
                click.echo(json.dumps({"dependent": n, "admission": gate.status, "reason": gate.reason}, sort_keys=True))
    except Exception as exc:
        raise click.ClickException("External delivery evidence unavailable: " + redact_string(str(exc))) from exc
