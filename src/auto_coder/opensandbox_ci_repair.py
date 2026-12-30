"""Worker authority for one exact development OpenSandbox PR continuation."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

from .local_job_handoff import InvocationOutcome, LocalJobState
from .opensandbox_issue import OPENSANDBOX_PROVIDER, OpenSandboxIssueError, opensandbox_session_issue, opensandbox_session_pr
from .opensandbox_session_binding import RepairSource, SessionPublication

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobRecord, LocalJobStore


def resolve_session_publication(store: LocalJobStore, job: LocalJobRecord, *, github: object, head_repository: str, head_ref: str, head_sha: str, base_sha: str) -> RepairSource:
    publication = original_publication(store, job, head_repository, head_ref)
    original = publication.head
    if not re.fullmatch("[0-9a-f]{40}", head_sha):
        raise OpenSandboxIssueError("Missing repair revision")
    tree = "" if original == head_sha else github.get_direct_successor_tree_strict(job.repository, original, head_sha)  # type: ignore[attr-defined]
    source = RepairSource(publication, head_sha, tree)
    require_session_target(github, job, publication, head_sha, base_sha)
    return source


def original_publication(store: LocalJobStore, job: LocalJobRecord, head_repository: str, head_ref: str) -> SessionPublication:
    if job.backend_name != OPENSANDBOX_PROVIDER or not opensandbox_session_pr(job.repository, job.target_number) or head_repository != job.repository:
        raise OpenSandboxIssueError("OpenSandbox repair target is not selected")
    issue_selector = os.environ.get("AUTO_CODER_OPENSANDBOX_SESSION_ISSUE", "")
    match = re.fullmatch(re.escape(job.repository) + r"#([1-9][0-9]{0,8})", issue_selector)
    if not match or not opensandbox_session_issue(job.repository, int(match[1])):
        raise OpenSandboxIssueError("OpenSandbox source Issue is not selected")
    expected_pr = str(job.target_number)
    if not job.adopted_specification_id:
        raise OpenSandboxIssueError("Missing adopted specification")
    matches = []
    for evidence in store.issue_job_evidence(job.repository, int(match[1])):
        record = evidence.job
        effects = {effect.name: effect.evidence for effect in evidence.effects if effect.state == "completed"}
        original = effects.get("commit")
        if (
            original
            and record.backend_name == OPENSANDBOX_PROVIDER
            and record.provider_entered
            and record.state is LocalJobState.SETTLED
            and record.invocation_outcome is InvocationOutcome.COMPLETED
            and record.diagnostic == f"pr:{expected_pr}"
            and record.adopted_specification_id == job.adopted_specification_id
            and record.work_branch == head_ref
            and (effects.get("pr"), effects.get("association"), effects.get("push"), effects.get("opensandbox_session")) == (expected_pr, expected_pr, original, f"{expected_pr}:{original}")
        ):
            matches.append((record, original))
    if len(matches) != 1:
        raise OpenSandboxIssueError("Exact initial OpenSandbox PR publication is missing, stale or conflicting")
    record, original = matches[0]
    return SessionPublication.parse(dict(repository=record.repository, issue=record.target_number, job=record.job_id, incarnation=record.execution_incarnation, source=record.source_commit, pr=job.target_number, ref=record.work_branch, head=original))


def require_session_target(github: object, job: LocalJobRecord, publication: SessionPublication, head_sha: str, base_sha: str) -> dict:
    """Rejoin the selected Issue effects to the current product role and live PR."""
    from .pr_processor import ReviewRepairRouteDisposition, _is_codex_or_claude_pr, _select_recovered_review_repair_route

    live = github.get_pull_request_metadata_strict(job.repository, job.target_number)  # type: ignore[attr-defined]
    head, base = live["head"], live["base"]
    if (
        (live["number"], live["state"], head["repo"]["full_name"], head["ref"], head["sha"]) != (publication.pr, "open", publication.repository, publication.ref, head_sha)
        or live.get("merged")
        or live.get("merged_at")
        or live.get("draft")
        or _is_codex_or_claude_pr(live)
        or (base["repo"]["full_name"], base["sha"]) != (publication.repository, base_sha)
    ):
        raise OpenSandboxIssueError("OpenSandbox repair PR changed")
    route = _select_recovered_review_repair_route(job.repository, live, github, None, ci=True)
    role = route.source_role
    if (
        route.disposition in (ReviewRepairRouteDisposition.CONFLICT, ReviewRepairRouteDisposition.UNAVAILABLE)
        or route.backend_name != OPENSANDBOX_PROVIDER
        or route.recovered_origin
        or role is None
        or (role.publication_attempt, role.members, role.implementation_adoption, role.target_branch) != (publication.job, (publication.issue,), job.adopted_specification_id, base["ref"])
    ):
        raise OpenSandboxIssueError("OpenSandbox repair ownership changed")
    return live
