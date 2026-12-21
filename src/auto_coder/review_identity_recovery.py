"""Recover only authenticated, unsent same-thread review corrections."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable

from . import codex_exec_cloud_push
from .codex_exec_cloud_push import CloudDelivery, _git, staging_ref
from .durable_repair_allowance import GenerationLifecycleState
from .local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobRecord, LocalJobState, LocalJobStore
from .local_review_repair import IDENTITY_FAILURE, LocalRepairAllowanceAuthority, LocalReviewRepairOutcome, LocalReviewRepairRecord, LocalReviewRepairStore, _send_pending_publication, commit_review_edits, is_reviewer_output
from .pr_automation_guard import assess_local_pr_automation
from .pr_repair_finalizer import PRRepairJobFinalizer


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _failed_before_commit(jobs: LocalJobStore, job: LocalJobRecord, row: LocalReviewRepairRecord) -> bool:
    reason = row.reason
    legacy = reason.startswith(("Author identity unknown\n", "Committer identity unknown\n")) and ("fatal: unable to auto-detect email address" in reason or reason.rstrip().endswith("fatal: no email was given and auto-detection is disabled"))
    if not (reason.startswith(IDENTITY_FAILURE) or legacy):
        return False
    expected = LocalReviewRepairOutcome("indeterminate", f"corrective commit failed after execution: {reason}", executed=True)
    output = json.dumps(asdict(expected), sort_keys=True)
    artifact = jobs.get_execution_result_artifact(job.job_id, job.execution_incarnation)
    digest = _digest(json.dumps([job.job_id, job.execution_incarnation, InvocationOutcome.FAILED.value, output], separators=(",", ":")))
    return bool(artifact and artifact.artifact_id == job.result_reference == digest and artifact.output == output and artifact.outcome == job.invocation_outcome == InvocationOutcome.FAILED)


def _receipt(db: sqlite3.Connection, job: LocalJobRecord, origin: str) -> tuple[str, str, str, str]:
    from .cloud_pr_followup import _start

    _, thread, source = origin.split(":", 2)
    execution, _ = _start(db, job, thread)
    receipt = db.execute(
        "SELECT prior_turns, native_turn, request_sha256 FROM cloud_pr_sends WHERE job_id=? AND execution_id=? AND thread_id=? AND origin=?",
        (job.job_id, execution, thread, source),
    ).fetchone()
    if not receipt or not receipt[1]:
        raise ValueError("Missing confirmed review correction")
    return execution, receipt[0], receipt[1], receipt[2]


def _delivery(job: LocalJobRecord, origin: str, receipt: tuple[str, str, str, str]) -> tuple[str, str]:
    from .cloud_followup_history import read_history

    _, thread, _ = origin.split(":", 2)
    execution, prior, turn, digest = receipt
    ids, key, result = read_history(thread, retained_turn=turn)
    ref = staging_ref(job, execution)
    if key != turn or ids != (turn, *json.loads(prior)) or result.refused or _digest(result.request) != digest or ref not in result.request:
        raise ValueError("Native correction evidence changed")
    sha, _ = CloudDelivery.parse_receipt(result.answer)
    return ref, sha


def recover_identity_failure(jobs: LocalJobStore, job: LocalJobRecord, repairs: LocalReviewRepairStore, row: LocalReviewRepairRecord, authority: LocalRepairAllowanceAuthority, authorize: Callable[[], bool]) -> LocalReviewRepairOutcome | None:
    request = authority.request
    offer = LocalJobOffer(LocalJobKind.PR_REVIEW_CORRECTION, request.repository, request.pr_number, request.attempt_id, job.backend_name, job.invocation_input, adopted_specification_id=request.adopted_specification_id)
    root = Path(job.workspace_path)
    if (
        job.state not in (LocalJobState.RESULT_RECORDED, LocalJobState.DOWNSTREAM_EFFECTS_PENDING, LocalJobState.SETTLED)
        or not request.recovered_origin.startswith("cloud-publication:")
        or not request.base_sha
        or not request.base_ref
        or is_reviewer_output(request)
        or not job.provider_entered
        or not row.invocation_entered
        or not job.runner_owner
        or not job.execution_incarnation
        or row.phase != "indeterminate"
        or row.result_sha
        or row.publication_started
        or row.publication_send_state != "not_entered"
        or row.review_correction_basis_json != request.review_correction_basis_json
        or row.expected_push_url != request.expected_push_url
        or row.pre_push_evidence_json
        or row.local_job_id != job.job_id
        or job.job_id != offer.job_id
        or (row.head_sha, row.head_ref, row.feedback_identities) != (request.head_sha, request.head_ref, request.feedback_identities)
        or (job.repository, job.target_number, job.source_commit, job.source_ref, job.work_branch, job.publication_remote) != (request.repository, request.pr_number, request.head_sha, request.head_ref, request.head_ref, "origin")
        or job.owner_incarnation != job.upstream_incarnation
        or job.owner_incarnation != f"{row.incarnation}:{authority.generation_id}"
        or request.repository != request.head_repository
        or job.workspace_path != row.workspace_path
        or not root.is_absolute()
        or root.resolve() != root
        or not _failed_before_commit(jobs, job, row)
    ):
        return None

    def owns_output() -> bool:
        parent = root.parent.stat(follow_symlinks=False)
        generation = authority.ledger.get_snapshot("https://api.github.com", job.repository, job.target_number).get_outstanding_generation()
        return bool(
            generation
            and generation.lifecycle_state == GenerationLifecycleState.CONFIRMED_DELIVERED
            and generation.owning_identity == "local-review-repair"
            and generation.bundle_reference == request.attempt_id
            and generation.generation_id == job.owner_generation == authority.generation_id
            and generation.observed_baseline == request.head_sha
            and sorted(generation.covered_blocker_ids) == sorted(request.feedback_identities)
            and (parent.st_dev, parent.st_ino) == (job.workspace_device, job.workspace_inode)
            and jobs.get(job.job_id) == job
            and jobs.get_effect_strict(job.job_id, job.execution_incarnation, "push") is None
        )

    def checkpoint(expected: LocalReviewRepairRecord, candidate: str = "") -> LocalReviewRepairRecord | None:
        """Reserve before commit and bind its result under the same three owners."""
        with jobs._operation_connection() as db:
            jobs._attach(db, repairs.path, "repair")
            jobs._attach(db, authority.ledger.database_path, "allowance")
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM local_jobs WHERE job_id=?", (job.job_id,)).fetchone()
            if not current or jobs._record(current) != job or repairs._get_record(db, request, request.attempt_id) != expected:
                return None
            if _receipt(db, job, request.recovered_origin) != receipt:
                return None
            if not db.execute(
                "SELECT 1 FROM allowance.generations JOIN allowance.namespaces USING(namespace_key) "
                "WHERE api_origin='https://api.github.com' AND repository=? AND pr_number=? AND epoch=? AND generation_id=? "
                "AND owning_identity='local-review-repair' AND bundle_reference=? AND observed_baseline=? AND lifecycle_state='CONFIRMED_DELIVERED'",
                (request.repository, request.pr_number, authority.epoch, authority.generation_id, request.attempt_id, request.head_sha),
            ).fetchone():
                return None
            if db.execute("SELECT 1 FROM local_job_effects WHERE job_id=? AND name IN ('commit','push')", (job.job_id,)).fetchone():
                return None
            db.execute(
                "UPDATE repair.local_review_repair_attempts SET phase=?, reason=?, result_sha=?, publication_started=?, updated_at=? " "WHERE repository=? AND pr_number=? AND attempt_id=?",
                ("publication_pending" if candidate else "indeterminate", "" if candidate else "Identity retry reserved", candidate, bool(candidate), time.time(), job.repository, job.target_number, request.attempt_id),
            )
            return repairs._get_record(db, request, request.attempt_id)

    if not owns_output() or not authorize():
        return None
    remote = codex_exec_cloud_push._origin(root, job.repository)
    with jobs._operation_connection() as db:
        db.execute("BEGIN")
        receipt = _receipt(db, job, request.recovered_origin)
    ref, sha = _delivery(job, request.recovered_origin, receipt)
    branch = "refs/heads/" + request.head_ref

    def refs_match() -> bool:
        return codex_exec_cloud_push._origin(root, job.repository) == remote and sorted(_git(root, "ls-remote", "--refs", remote, branch, ref).splitlines()) == sorted([f"{request.head_sha}\t{branch}", f"{sha}\t{ref}"])

    if not refs_match():
        return None
    # The original delivery clone is disposable. Read the authenticated object
    # into a private repository without touching the retained index or refs.
    with tempfile.TemporaryDirectory() as directory:
        scratch = Path(directory)
        _git(scratch, "init", "--bare")
        _git(scratch, "fetch", "--depth=2", "--no-tags", "--no-recurse-submodules", remote, ref)
        if _git(scratch, "rev-list", "--parents", "-1", "FETCH_HEAD") != f"{sha} {request.head_sha}":
            return None
        tree = _git(scratch, "rev-parse", sha + "^{tree}")
    env, _ = PRRepairJobFinalizer.commit_environment(job.repository, root)
    if not authorize() or not owns_output() or not refs_match() or assess_local_pr_automation(job.repository, job.target_number, root, request.head_sha) is not None:
        return None
    if (
        _git(root, "rev-parse", "--show-toplevel") != str(root)
        or _git(root, "rev-parse", "--abbrev-ref", "HEAD") != "HEAD"
        or _git(root, "rev-parse", "HEAD") != request.head_sha
        or _git(root, "rev-parse", "HEAD^{tree}") == tree
        or _git(root, "diff", "--name-only")
        or _git(root, "ls-files", "--others", "--exclude-standard")
        or _git(root, "write-tree") != tree
    ):
        return None
    reserved = checkpoint(row)
    if not reserved or commit_review_edits(request, root, durable=True, environment=env):
        return None
    candidate = _git(root, "rev-parse", "HEAD")
    identity = f"{env['GIT_AUTHOR_NAME']} <{env['GIT_AUTHOR_EMAIL']}>"
    if _git(root, "show", "-s", "--format=%P %T %an <%ae> %cn <%ce>", candidate) != f"{request.head_sha} {tree} {identity} {identity}" or not authorize() or not owns_output():
        return None
    pending = checkpoint(reserved, candidate)
    if not pending:
        return None
    outcome = _send_pending_publication(request, repairs, pending, root, publication_authorizer=lambda: owns_output() and refs_match())
    if outcome.published:
        authority.mark_completion(code_changed=True, evidence=f"local correction published as {candidate}")
    return outcome
