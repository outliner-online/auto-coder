"""Worker authority for one exact development OpenSandbox PR continuation."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

from .local_job_handoff import InvocationOutcome, LocalJobState
from .opensandbox_issue import OPENSANDBOX_PROVIDER, OpenSandboxIssueError, opensandbox_session_issue, opensandbox_session_pr
from .opensandbox_session_binding import SessionPublication

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobRecord, LocalJobStore


def resolve_session_publication(store: LocalJobStore, job: LocalJobRecord, *, head_repository: str, head_ref: str, head_sha: str) -> SessionPublication:
    if not opensandbox_session_pr(job.repository, job.target_number) or head_repository != job.repository:
        raise OpenSandboxIssueError("OpenSandbox repair target is not selected")
    issue_selector = os.environ.get("AUTO_CODER_OPENSANDBOX_SESSION_ISSUE", "")
    match = re.fullmatch(re.escape(job.repository) + r"#([1-9][0-9]{0,8})", issue_selector)
    if not match or not opensandbox_session_issue(job.repository, int(match[1])):
        raise OpenSandboxIssueError("OpenSandbox source Issue is not selected")
    expected_pr = str(job.target_number)
    expected_binding = f"{expected_pr}:{head_sha}"
    matches = []
    for evidence in store.issue_job_evidence(job.repository, int(match[1])):
        record = evidence.job
        effects = {effect.name: effect.evidence for effect in evidence.effects if effect.state == "completed"}
        if (
            record.backend_name == OPENSANDBOX_PROVIDER
            and record.state is LocalJobState.SETTLED
            and record.invocation_outcome is InvocationOutcome.COMPLETED
            and record.diagnostic == f"pr:{expected_pr}"
            and record.adopted_specification_id == job.adopted_specification_id
            and record.work_branch == head_ref
            and (effects.get("pr"), effects.get("association"), effects.get("commit"), effects.get("push"), effects.get("opensandbox_session")) == (expected_pr, expected_pr, head_sha, head_sha, expected_binding)
        ):
            matches.append(record)
    if len(matches) != 1:
        raise OpenSandboxIssueError("Exact initial OpenSandbox PR publication is missing, stale or conflicting")
    record = matches[0]
    return SessionPublication.parse(dict(repository=record.repository, issue=record.target_number, job=record.job_id, incarnation=record.execution_incarnation, source=record.source_commit, pr=job.target_number, ref=record.work_branch, head=head_sha))
