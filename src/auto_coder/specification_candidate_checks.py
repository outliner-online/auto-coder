"""Read applicable native checks and outstanding feedback on the specification PR."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .planning_pr_observer import PlanningPrObservation
from .util.gh_cache import GitHubClient


@dataclass(frozen=True)
class CandidateFeedback:
    checks: tuple[str, ...]
    blockers: tuple[str, ...]
    comments: tuple[str, ...]


@dataclass
class RequiredCheckEvidence:
    """Optional current-decision output, separate from specification digests."""

    requirements: frozenset[tuple[str, int | None]] = frozenset()
    successful_statuses: tuple[tuple[str, int], ...] = ()
    combined_passing: bool = False
    final_pr: Mapping | None = None


def _array(value: object, label: str) -> Sequence:
    # GhApi represents JSON arrays as fastcore L, including nested arrays.
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError(f"Invalid {label} in specification branch evidence")
    return value


def _required(checks: object, publisher_field: str) -> set[tuple[str, int | None]]:
    required = set()
    for item in _array(checks, "required status checks"):
        if not isinstance(item, Mapping) or not isinstance(item.get("context"), str) or not item["context"].strip():
            raise ValueError("Invalid required status check on the specification branch")
        publisher = item.get(publisher_field)
        if publisher is not None and (type(publisher) is not int or publisher < -1):
            raise ValueError("Invalid required status check publisher")
        required.add((item["context"], publisher if publisher and publisher > 0 else None))
    return required


def pending_required_checks(github: GitHubClient, repo: str, branch: str, sha: str, runs_at_head: Sequence[Mapping], pr_number: int | None = None, *, evidence: list[object] | None = None, decision: RequiredCheckEvidence | None = None) -> tuple[str, ...]:
    """Evaluate the effective target-branch checks against this commit and publisher identity."""
    owner, name = repo.split("/")
    api = github.api_for(repo, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
    metadata = api.repos.get_branch(owner, name, branch)
    if metadata.get("name") != branch or not isinstance(metadata.get("protected"), bool):
        raise ValueError("Cannot identify the specification branch protection")
    # GitHub's branch protected flag includes both classic protection and rulesets.
    if evidence is not None:
        evidence.append((metadata["protected"], metadata.get("protection")))
    if not metadata["protected"]:
        return ()
    protection = metadata.get("protection")
    if not isinstance(protection, Mapping) or "required_status_checks" not in protection:
        raise ValueError("Cannot read classic specification branch check configuration")
    required: set[tuple[str, int | None]] = set()
    checks = protection["required_status_checks"]
    if checks is not None:
        if not isinstance(checks, Mapping) or not ({"contexts", "checks"} & checks.keys()):
            raise ValueError("Invalid classic specification branch protection")
        required.update(_required(checks.get("checks", []), "app_id"))
        qualified = {context for context, _ in required}
        for context in _array(checks.get("contexts", []), "classic check contexts"):
            if not isinstance(context, str) or not context.strip():
                raise ValueError("Invalid classic status check context")
            if context not in qualified:
                required.add((context, None))

    additional_rules: set[str] = set()
    rules_api = github.api_for(repo, required_permissions={"metadata": "read"}, extra_headers={"Cache-Control": "no-cache"})
    page = 1
    while True:
        rules = _array(rules_api.repos.get_branch_rules(owner, name, branch, per_page=100, page=page), "active branch rules")
        if evidence is not None:
            evidence.extend(rules)
        for rule in rules:
            if not isinstance(rule, Mapping) or not isinstance(rule.get("type"), str):
                raise ValueError("Invalid specification branch rule")
            if rule["type"] == "required_status_checks":
                params = rule.get("parameters")
                if not isinstance(params, Mapping):
                    raise ValueError("Required status check parameters are unavailable")
                required.update(_required(params.get("required_status_checks"), "integration_id"))
            elif rule["type"] in {"workflows", "code_scanning", "code_quality", "required_deployments"}:
                # These gates are not equivalent to identically named check runs.
                additional_rules.add(rule["type"])
        if len(rules) < 100:
            break
        page += 1
    pending: set[str] = set()

    def applied_rules() -> None:
        # GitHub evaluates organization workflow, scanning and deployment rules.
        # A positive native merge state can prove those rules settled without
        # guessing workflow identity from a job display name. Scope the read
        # to the candidate before considering the result.
        if pr_number is None:
            pending.update(f"Unverified target branch rule: {kind}" for kind in additional_rules)
            return
        pr = github.get_pull_request_metadata_strict(repo, pr_number)
        if decision is not None:
            decision.final_pr = pr
        head, base = pr.get("head", {}), pr.get("base", {})
        if head.get("sha") != sha or base.get("ref") != branch or base.get("repo", {}).get("full_name") != repo:
            raise ValueError("Specification PR changed while checking applied rules")
        if pr.get("mergeable") is not True or pr.get("mergeable_state") != "clean":
            pending.update(f"Unverified specification branch rule: {kind}" for kind in additional_rules)

    # Keep specification reads in their original order. A readiness caller
    # needs an identified context and can share the final strict identity read.
    if additional_rules and decision is None:
        applied_rules()
        if pr_number is None:
            return tuple(sorted(pending))
    if not required:
        return tuple(sorted(pending))

    statuses: dict[str, Mapping] = {}
    combined_passing = True
    status_api = github.api_for(repo, required_permissions={"statuses": "read"}, extra_headers={"Cache-Control": "no-cache"})
    page = 1
    total = None
    while True:
        combined = status_api.repos.get_combined_status_for_ref(owner, name, sha, per_page=100, page=page)
        count = combined.get("total_count")
        if combined.get("sha") != sha or type(count) is not int or count < 0 or (total is not None and count != total):
            raise ValueError("Commit status evidence changed or is incomplete for the specification candidate")
        total = count
        if decision is not None:
            combined_passing &= combined.get("state") == "success" or (count == 0 and combined.get("state") == "pending")
        entries = _array(combined.get("statuses"), "combined commit statuses")
        for item in entries:
            if not isinstance(item, Mapping) or not isinstance(item.get("context"), str) or not isinstance(item.get("state"), str):
                raise ValueError("Malformed specification commit status")
            key = item["context"].casefold()
            if key in statuses:
                raise ValueError("Ambiguous specification commit status listing")
            statuses[key] = item
        if len(statuses) == total:
            break
        if len(entries) < 100 or len(statuses) > total:
            raise ValueError("Commit status evidence is incomplete for the specification candidate")
        page += 1

    if evidence is not None:
        evidence.append(statuses)
    for context, publisher in required:
        runs = [run for run in runs_at_head if run.get("name") == context and (publisher is None or isinstance(app := run.get("app"), Mapping) and type(app.get("id")) is int and app["id"] == publisher)]
        status = statuses.get(context.casefold())
        # Combined statuses do not establish a GitHub App installation identity.
        # A legacy status alone cannot satisfy a publisher-qualified requirement.
        if (not runs and (status is None or publisher is not None)) or (status is not None and status["state"] != "success"):
            pending.add(context)
        if any(run.get("head_sha") != sha or run.get("status") != "completed" or run.get("conclusion") not in {"success", "neutral", "skipped"} for run in runs):
            pending.add(context)
    if decision is not None:
        decision.requirements = frozenset(required)
        decision.successful_statuses = tuple((key, status["id"]) for key, status in statuses.items() if status["state"] == "success" and type(status.get("id")) is int and status["id"] > 0)
        decision.combined_passing = combined_passing and all(status["state"] == "success" for status in statuses.values())
        if additional_rules and not pending and decision.combined_passing:
            applied_rules()
    return tuple(sorted(pending))


def require_passing_head_checks(sha: str, checks: Sequence[Mapping]) -> None:
    if any(run.get("head_sha") != sha or run.get("status") != "completed" or run.get("conclusion") not in {"success", "neutral", "skipped"} for run in checks):
        raise ValueError("Reviewed specification head has incomplete or unsuccessful CI evidence")


def candidate_feedback(github: GitHubClient, observation: PlanningPrObservation) -> CandidateFeedback:
    checks = pending_required_checks(github, observation.repository, observation.base_branch, observation.head_sha, observation.checks, observation.pr_number)
    blockers, comments = [], []
    latest = {}
    for review in observation.reviews:
        state = review.get("state")
        user = review.get("user")
        if state not in {"CHANGES_REQUESTED", "APPROVED", "DISMISSED", "COMMENTED", "PENDING"}:
            raise ValueError("Specification PR review state is unavailable")
        if state in {"CHANGES_REQUESTED", "APPROVED", "DISMISSED"}:
            if not isinstance(user, Mapping) or not isinstance(user.get("login"), str) or not user["login"].strip():
                raise ValueError("Review has no attributable reviewer")
            latest[user["login"].casefold()] = review
        body = review.get("body")
        if review.get("commit_id") == observation.head_sha and isinstance(body, str) and body and state != "DISMISSED":
            comments.append(body)
    # Conversation comments can explain a material alternative but cannot select
    # it on the owner's behalf. They are part of the current observation digest.
    for entry in observation.conversation:
        body = entry.get("body")
        if not isinstance(body, str) or type(entry.get("id")) is not int:
            raise ValueError("Invalid specification PR conversation evidence")
        if body.strip():
            comments.append(f"PR discussion #{entry['id']}: {body}")
    for reviewer, review in latest.items():
        if review.get("state") == "CHANGES_REQUESTED":
            blockers.append(f"{reviewer} requested changes: {review.get('body', '')}")
    for thread in github.get_pr_review_threads_strict(observation.repository, observation.pr_number):
        if thread.comments_truncated:
            raise ValueError("Review thread is incomplete")
        if not thread.is_resolved:
            # An outdated line anchor alone does not settle its finding.
            blockers.append("Open review thread " + thread.id + ": " + "\n".join(comment.body for comment in thread.comments))
    return CandidateFeedback(checks, tuple(blockers), tuple(comments))
