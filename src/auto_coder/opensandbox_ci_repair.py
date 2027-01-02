"""Worker authority for one exact development OpenSandbox PR continuation."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

from .local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobState
from .opensandbox_issue import OPENSANDBOX_PROVIDER, OpenSandboxIssueError, opensandbox_issue_owner, require_job_route
from .opensandbox_session_binding import RepairPublication, RepairSource, SessionPublication

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobRecord, LocalJobStore


def resolve_session_publication(store: LocalJobStore, job: LocalJobRecord, *, github: object, head_repository: str, head_ref: str, head_sha: str, base_sha: str, conflict: bool = False) -> RepairSource:
    from .operator_followup import ci_followup_input

    publication = original_publication(store, job, head_repository, head_ref)
    history = repair_history(store, job, publication)
    RepairSource.validate_head(publication, head_sha, history)
    parent = history[-1].resulting_head if history else publication.head
    tree = "" if parent == head_sha else github.get_direct_successor_tree_strict(job.repository, parent, head_sha)  # type: ignore[attr-defined]
    followup = ci_followup_input(job)
    source = RepairSource(publication, head_sha, tree, history, followup[0] if followup else "")
    require_session_target(github, job, publication, head_sha, base_sha, conflict_store=store if conflict else None)
    return source


def repair_history(store: LocalJobStore, job: LocalJobRecord, publication: SessionPublication, *, include_current: bool = False, followup_failures: tuple[str, ...] = ()) -> tuple[RepairPublication, ...]:
    """Reconstruct verified repair publications and settled same-head turns in order."""
    from .local_job_workspace_cleanup import authenticated_successful_disposition
    from .operator_followup import ci_followup_input, verify_empty_ci_result

    history: list[RepairPublication] = []
    current = store.get_pr_repair_claim(job.job_id) if job.kind is LocalJobKind.PR_CI_FAILURE and not include_current else None
    selected_failures = set(current.failed_check_identities if current else followup_failures)
    followup = ci_followup_input(job) if current else bool(followup_failures)
    for prior in store.retained_correction_candidates(job, include_current=include_current):
        require_job_route(prior)
        offer = LocalJobOffer(prior.kind, prior.repository, prior.target_number, prior.upstream_attempt, prior.backend_name, prior.invocation_input, adopted_specification_id=prior.adopted_specification_id)
        if not prior.provider_entered or prior.adopted_specification_id != job.adopted_specification_id or prior.state is not LocalJobState.SETTLED or (prior.job_id, prior.input_identity) != (offer.job_id, offer.input_identity):
            raise OpenSandboxIssueError("Unsettled or conflicting previous repair")
        empty_ci = prior.kind is LocalJobKind.PR_CI_FAILURE and prior.invocation_outcome in {InvocationOutcome.CANNOT_FIX, InvocationOutcome.NO_CHANGE}
        if prior.kind in {LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_MERGE_CONFLICT}:
            claim = store.get_pr_repair_claim(prior.job_id)
            if (
                not claim
                or (claim.repository, claim.pr_number, claim.head_repository, claim.head_ref, claim.head_sha) != (publication.repository, publication.pr, publication.repository, publication.ref, prior.source_commit)
                or claim.upstream_incarnation != prior.upstream_incarnation
                or claim.workspace_source_ref != prior.source_ref
            ):
                raise OpenSandboxIssueError("Unverified previous PR repair")
            captured = json.loads(prior.invocation_input)
            if captured["head_sha"] != claim.head_sha:
                raise OpenSandboxIssueError("Prior repair head changed")
            if prior.kind is LocalJobKind.PR_CI_FAILURE:
                if not claim.failed_check_identities or json.loads(captured["invocation_input"])["failed_check_identities"] != list(claim.failed_check_identities):
                    raise OpenSandboxIssueError("Prior CI evidence changed")
                if selected_failures.intersection(claim.failed_check_identities) and not (prior.invocation_outcome is InvocationOutcome.CANNOT_FIX and followup):
                    raise OpenSandboxIssueError("Previously consumed CI evidence")
            elif captured["base_identity"] != claim.base_identity:
                raise OpenSandboxIssueError("Prior conflict base changed")
            if empty_ci:
                verify_empty_ci_result(store, prior, claim)
                candidate = prior.source_commit
            else:
                result = authenticated_successful_disposition(store, prior)
                if not result or not result[1].startswith("published:"):
                    raise OpenSandboxIssueError("Unverified previous PR repair")
                candidate = result[1].split(":", 1)[1]
        else:
            candidate = _review_result_head(store, prior, publication)
        history.append(
            RepairPublication.parse(
                dict(repository=publication.repository, pr=publication.pr, ref=publication.ref, job=prior.job_id, incarnation=prior.execution_incarnation, admitted_head=prior.source_commit, resulting_head=candidate),
                allow_no_change=prior.kind is LocalJobKind.PR_REVIEW_CORRECTION or empty_ci,
            )
        )
    return tuple(history)


def followup_coordinates(store: LocalJobStore, stopped: LocalJobRecord, *, ci_failures: tuple[str, ...] = ()) -> tuple[str, str, str, str, str, str]:
    """Bind the latest settled OpenSandbox turn to the exact current PR revision."""
    if stopped.kind is LocalJobKind.PR_CI_FAILURE:
        claim = store.get_pr_repair_claim(stopped.job_id)
        if claim is None:
            raise OpenSandboxIssueError("Missing OpenSandbox CI repair claim")
        head_repository, head_ref = claim.head_repository, claim.head_ref
        base_repository, base_ref, base_sha = claim.base_repository, claim.base_ref, claim.base_identity
    else:
        from .pr_correction_job import PRCorrectionJobAdapter

        request = PRCorrectionJobAdapter._request(stopped)
        head_repository, head_ref = request.head_repository, request.head_ref
        base_repository, base_sha = request.repository, request.scoped_base_sha
    publication = original_publication(store, stopped, head_repository, head_ref)
    if stopped.kind is LocalJobKind.PR_REVIEW_CORRECTION:
        # Native reviews pin the base SHA in their scope. The Issue owner pins the destination branch.
        owner = store.get(publication.job)
        if owner is None or not owner.implementation_target_branch:
            raise OpenSandboxIssueError("Missing OpenSandbox publication destination")
        base_ref = owner.implementation_target_branch
    history = repair_history(store, stopped, publication, include_current=True, followup_failures=ci_failures)
    if not history or history[-1].job != stopped.job_id:
        raise OpenSandboxIssueError("Selected OpenSandbox repair is not the latest verified settled turn")
    return head_repository, head_ref, history[-1].resulting_head, base_repository, base_ref, base_sha


def _review_result_head(store: LocalJobStore, prior: LocalJobRecord, publication: SessionPublication) -> str:
    from .local_review_repair import LocalReviewRepairStore, local_review_repair_db_path
    from .pr_correction_job import PRCorrectionJobAdapter, verified_correction_artifact

    request = PRCorrectionJobAdapter._request(prior)
    retained = LocalReviewRepairStore(local_review_repair_db_path(publication.repository)).get(request)
    artifact = verified_correction_artifact(store, prior, prior.invocation_outcome)
    if not artifact:
        raise OpenSandboxIssueError("Missing previous review result")
    outcome = json.loads(artifact.output)
    if (
        not retained
        or not retained.invocation_entered
        or (retained.local_job_id, retained.head_sha, retained.head_ref) != (prior.job_id, prior.source_commit, publication.ref)
        or (request.repository, request.pr_number, request.head_repository, request.head_ref, request.head_sha, request.adopted_specification_id) != (publication.repository, publication.pr, publication.repository, publication.ref, prior.source_commit, prior.adopted_specification_id)
        or request.attempt_id != prior.upstream_attempt
        or not request.scoped_input
        or not request.scoped_discussions
        or prior.upstream_incarnation != f"{retained.incarnation}:{prior.owner_generation}"
        or not isinstance(outcome, dict)
    ):
        raise OpenSandboxIssueError("Unverified previous review repair")
    if retained.phase == "completed_no_change":
        if artifact.outcome is InvocationOutcome.COMPLETED and outcome.get("phase") == retained.phase and outcome.get("executed") is True and outcome.get("published") is False and retained.result_sha == prior.source_commit and retained.publication_send_state == "not_entered":
            return retained.result_sha
        raise OpenSandboxIssueError("Unverified previous no-change review repair")
    recovered = store.get_effect_strict(prior.job_id, prior.execution_incarnation, "opensandbox_review_recovery")
    if (
        retained.phase != "awaiting_validation"
        or retained.publication_send_state != "entered"
        or retained.result_sha == prior.source_commit
        or not (
            (artifact.outcome is InvocationOutcome.COMPLETED and outcome.get("published") is True and outcome.get("phase") == "awaiting_validation")
            or (artifact.outcome is InvocationOutcome.FAILED and outcome.get("phase") in ("publication_pending", "awaiting_validation") and recovered and recovered.state == "completed" and recovered.evidence == f"{artifact.artifact_id}:{retained.result_sha}")
        )
    ):
        raise OpenSandboxIssueError("Unverified previous review repair")
    return retained.result_sha


def original_publication(store: LocalJobStore, job: LocalJobRecord, head_repository: str, head_ref: str) -> SessionPublication:
    if job.backend_name != OPENSANDBOX_PROVIDER:
        raise OpenSandboxIssueError("OpenSandbox repair target is not selected")
    require_job_route(job)
    return find_session_publication(store, job.repository, job.target_number, head_repository, head_ref, job.adopted_specification_id, route=job.opensandbox_route)


def find_session_publication(store: LocalJobStore, repository: str, number: int, head_repository: str, head_ref: str, adoption_id: str, *, route: str | None = None) -> SessionPublication:
    from .local_job_workspace_cleanup import authenticated_successful_disposition

    if head_repository != repository:
        raise OpenSandboxIssueError("OpenSandbox repair target is not selected")
    owners = store.issue_publications(repository, number)
    if len(owners) != 1 or not opensandbox_issue_owner(owners[0]):
        raise OpenSandboxIssueError("OpenSandbox source Issue is not selected")
    owner = owners[0]
    require_job_route(owner)
    if route is not None and owner.opensandbox_route != route:
        raise OpenSandboxIssueError("OpenSandbox repair broker route changed")
    publication = verified_publication(store, owner, number, adoption_id, head_ref)
    if authenticated_successful_disposition(store, owner) != (owner.result_reference, f"published:{number}:{publication.head}"):
        raise OpenSandboxIssueError("Original OpenSandbox result is unverified")
    return publication


def verified_publication(store: LocalJobStore, record: LocalJobRecord, pr: int, adoption: str, head_ref: str) -> SessionPublication:
    """Require the settled owner and all effects for its exact incarnation."""
    if not adoption or record.adopted_specification_id != adoption or record.work_branch != head_ref or not record.provider_entered or record.state is not LocalJobState.SETTLED or record.invocation_outcome is not InvocationOutcome.COMPLETED or record.diagnostic != f"pr:{pr}":
        raise OpenSandboxIssueError("Missing or stale initial OpenSandbox publication")
    effects = {}
    for name in ("commit", "push", "pr", "association", "opensandbox_session"):
        effect = store.get_effect_strict(record.job_id, record.execution_incarnation, name)
        if effect is None or effect.state != "completed":
            raise OpenSandboxIssueError("Missing OpenSandbox publication evidence")
        effects[name] = effect.evidence
    original = effects["commit"]
    if (effects["pr"], effects["association"], effects["push"], effects["opensandbox_session"]) != (str(pr), str(pr), original, f"{pr}:{original}"):
        raise OpenSandboxIssueError("Conflicting OpenSandbox publication evidence")
    return SessionPublication.parse(dict(repository=record.repository, issue=record.target_number, job=record.job_id, incarnation=record.execution_incarnation, source=record.source_commit, pr=pr, ref=record.work_branch, head=original))


def require_session_target(github: object, job: LocalJobRecord, publication: SessionPublication, head_sha: str, base_sha: str | None, *, conflict_store: LocalJobStore | None = None) -> dict:
    """Rejoin the selected Issue effects to the current product role and live PR.

    Conflict publication passes None so the finalizer compares the live revisions.
    """
    if conflict_store is not None:
        from .pr_local_job_runtime import read_conflict_repair_metadata

        live = read_conflict_repair_metadata(github, job.repository, job.target_number)
    else:
        live = github.get_pull_request_metadata_strict(job.repository, job.target_number)  # type: ignore[attr-defined]
    head, base = live["head"], live["base"]
    if base_sha is None and conflict_store is not None:
        observed_head = head["sha"]
        # The shared publisher compares both revisions and reconciles any push intent.
        valid_revisions = isinstance(observed_head, str) and re.fullmatch(r"[0-9a-f]{40}", observed_head) is not None and observed_head != "0" * 40
    else:
        valid_revisions = (head["sha"], base["sha"]) == (head_sha, base_sha)
    if (live["number"], live["state"], head["repo"]["full_name"], head["ref"]) != (publication.pr, "open", publication.repository, publication.ref) or not valid_revisions or live.get("merged") or live.get("merged_at") or base["repo"]["full_name"] != publication.repository:
        raise OpenSandboxIssueError("OpenSandbox repair PR changed")
    require_session_ownership(github, publication, job.adopted_specification_id, live, conflict_store=conflict_store)
    return live


def require_session_ownership(github: object, publication: SessionPublication, adoption_id: str, live: dict, *, conflict_store: LocalJobStore | None = None) -> None:
    from .pr_processor import ReviewRepairRouteDisposition, _is_codex_or_claude_pr, _select_recovered_review_repair_route

    if live.get("draft") or _is_codex_or_claude_pr(live):
        raise OpenSandboxIssueError("OpenSandbox repair PR changed")
    route = _select_recovered_review_repair_route(publication.repository, live, github, None, ci=conflict_store is None, conflict_store=conflict_store)
    role = route.source_role
    if (
        route.disposition in (ReviewRepairRouteDisposition.CONFLICT, ReviewRepairRouteDisposition.UNAVAILABLE)
        or route.backend_name != OPENSANDBOX_PROVIDER
        or route.recovered_origin
        or role is None
        or (role.publication_attempt, role.members, role.implementation_adoption, role.target_branch) != (publication.job, (publication.issue,), adoption_id, live["base"]["ref"])
    ):
        raise OpenSandboxIssueError("OpenSandbox repair ownership changed")
