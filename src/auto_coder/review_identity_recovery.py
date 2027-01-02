"""Recover only authenticated, unsent same-thread review corrections."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Iterator

from . import codex_exec_cloud_push
from .cli_event_stream import is_action_summary
from .codex_exec_cloud_push import CloudDelivery, _git, staging_ref
from .durable_repair_allowance import GenerationLifecycleState, GenerationSnapshot
from .local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobRecord, LocalJobState, LocalJobStore
from .local_review_repair import IDENTITY_FAILURE, LocalRepairAllowanceAuthority, LocalReviewRepairOutcome, LocalReviewRepairRecord, LocalReviewRepairStore, _send_pending_publication, commit_review_edits, is_reviewer_output
from .pr_automation_guard import assess_local_pr_automation
from .pr_repair_finalizer import PRRepairJobFinalizer


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _failed_commit_response(jobs: LocalJobStore, job: LocalJobRecord, row: LocalReviewRepairRecord) -> str | None:
    """Return the sealed response, or an empty string for a valid older artifact."""
    from .pr_correction_job import verified_correction_artifact

    artifact = verified_correction_artifact(jobs, job, InvocationOutcome.FAILED)
    if artifact is None:
        return None
    try:
        result = json.loads(artifact.output)
    except json.JSONDecodeError:
        return None
    if not isinstance(result, dict):
        return None
    prefix = "corrective commit failed after execution: "
    reason = row.reason
    if row.phase == "publication_pending":
        # The checkpoint clears the mutable diagnostic. The immutable failed
        # execution is still the source of the original commit failure.
        diagnostic = result.get("reason")
        if not isinstance(diagnostic, str) or not diagnostic.startswith(prefix):
            return None
        reason = diagnostic.removeprefix(prefix)
    legacy = reason.startswith(("Author identity unknown\n", "Committer identity unknown\n")) and ("fatal: unable to auto-detect email address" in reason or reason.rstrip().endswith("fatal: no email was given and auto-detection is disabled"))
    if not (reason.startswith(IDENTITY_FAILURE) or legacy):
        return None
    expected = asdict(LocalReviewRepairOutcome("indeterminate", prefix + reason, executed=True))
    response = ""
    if "terminal_response" in result:
        response = result["terminal_response"]
        if not isinstance(response, str) or not is_action_summary(response):
            return None
        expected["terminal_response"] = response
    return response if artifact.output == json.dumps(expected, sort_keys=True) else None


def _has_unsent_checkpoint(row: LocalReviewRepairRecord) -> bool:
    return row.phase == "publication_pending" and bool(row.result_sha) and row.publication_started and not row.reason and row.publication_send_state == "not_entered" and row.invocation_entered and not row.pre_push_evidence_json and not is_reviewer_output(row)


def is_unsent_identity_checkpoint(jobs: LocalJobStore, job: LocalJobRecord, row: LocalReviewRepairRecord) -> bool:
    """Identify a saved candidate for reconciliation at the unchanged PR head."""
    return _has_unsent_checkpoint(row) and _failed_commit_response(jobs, job, row) is not None


def owns_identity_recovery_generation(job: LocalJobRecord, row: LocalReviewRepairRecord, generation: GenerationSnapshot | None) -> bool:
    return bool(
        generation
        and generation.lifecycle_state == GenerationLifecycleState.CONFIRMED_DELIVERED
        and generation.owning_identity == "local-review-repair"
        and generation.bundle_reference == row.attempt_id == job.upstream_attempt
        and generation.generation_id == job.owner_generation
        and job.owner_incarnation == job.upstream_incarnation == f"{row.incarnation}:{generation.generation_id}"
        and generation.observed_baseline == row.head_sha
        and sorted(generation.covered_blocker_ids) == sorted(row.feedback_identities)
    )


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


def _delivery(job: LocalJobRecord, origin: str, receipt: tuple[str, str, str, str], response: str) -> tuple[str, str]:
    from .cloud_followup_history import read_history

    _, thread, _ = origin.split(":", 2)
    execution, prior, turn, digest = receipt
    ids, key, result = read_history(thread, retained_turn=turn)
    ref = staging_ref(job, execution)
    if key != turn or ids != (turn, *json.loads(prior)) or result.refused or _digest(result.request) != digest or ref not in result.request:
        raise ValueError("Native correction evidence changed")
    sha, summary = CloudDelivery.parse_receipt(result.answer)
    if response and response != summary:
        raise ValueError("Native correction response differs from the saved result")
    return ref, sha


def recover_identity_failure(jobs: LocalJobStore, job: LocalJobRecord, repairs: LocalReviewRepairStore, row: LocalReviewRepairRecord, authority: LocalRepairAllowanceAuthority, authorize: Callable[[], bool]) -> LocalReviewRepairOutcome | None:
    request = authority.request
    offer = LocalJobOffer(LocalJobKind.PR_REVIEW_CORRECTION, request.repository, request.pr_number, request.attempt_id, job.backend_name, job.invocation_input, adopted_specification_id=request.adopted_specification_id)
    root = Path(job.workspace_path)
    resuming = row.phase == "publication_pending"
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
        or row.publication_send_state != "not_entered"
        or row.review_correction_basis_json != request.review_correction_basis_json
        or row.expected_push_url != request.expected_push_url
        or row.pre_push_evidence_json
        or row.local_job_id != job.job_id
        or (job.job_id, job.input_identity) != (offer.job_id, offer.input_identity)
        or (row.head_sha, row.head_ref, row.feedback_identities) != (request.head_sha, request.head_ref, request.feedback_identities)
        or (job.repository, job.target_number, job.source_commit, job.source_ref, job.work_branch, job.publication_remote) != (request.repository, request.pr_number, request.head_sha, request.head_ref, request.head_ref, "origin")
        or job.owner_incarnation != job.upstream_incarnation
        or job.owner_incarnation != f"{row.incarnation}:{authority.generation_id}"
        or request.repository != request.head_repository
        or job.workspace_path != row.workspace_path
        or not root.is_absolute()
        or root.resolve() != root
    ):
        return None
    if resuming:
        if not _has_unsent_checkpoint(row):
            return None
    elif row.phase != "indeterminate" or row.result_sha or row.publication_started:
        return None
    response = _failed_commit_response(jobs, job, row)
    if response is None:
        return None

    def owns_output() -> bool:
        parent = root.parent.stat(follow_symlinks=False)
        snapshot = authority.ledger.get_snapshot("https://api.github.com", job.repository, job.target_number)
        generation = snapshot.get_outstanding_generation()
        return bool(
            snapshot.epoch == authority.epoch
            and job.owner_generation == authority.generation_id
            and owns_identity_recovery_generation(job, row, generation)
            and (parent.st_dev, parent.st_ino) == (job.workspace_device, job.workspace_inode)
            and jobs.get(job.job_id) == job
            and jobs.get_effect_strict(job.job_id, job.execution_incarnation, "push") is None
        )

    @contextmanager
    def lock_owners() -> Iterator[sqlite3.Connection]:
        with jobs._operation_connection() as db:
            jobs._attach(db, repairs.path, "repair")
            jobs._attach(db, authority.ledger.database_path, "allowance")
            # Lock out writers in all three stores before reading authority.
            # The send transaction writes only the repair latch.
            db.execute("BEGIN IMMEDIATE")
            yield db

    def retains_authority(db: sqlite3.Connection) -> bool:
        current = db.execute("SELECT * FROM local_jobs WHERE job_id=?", (job.job_id,)).fetchone()
        if not current or jobs._record(current) != job or _receipt(db, job, request.recovered_origin) != receipt:
            return False
        generation = db.execute(
            "SELECT covered_blocker_ids_json FROM allowance.generations JOIN allowance.namespaces USING(namespace_key) "
            "WHERE api_origin='https://api.github.com' AND repository=? AND pr_number=? AND epoch=? AND generation_id=? "
            "AND owning_identity='local-review-repair' AND bundle_reference=? AND observed_baseline=? AND lifecycle_state='CONFIRMED_DELIVERED'",
            (request.repository, request.pr_number, authority.epoch, authority.generation_id, request.attempt_id, request.head_sha),
        ).fetchone()
        return bool(generation and sorted(json.loads(generation[0])) == sorted(row.feedback_identities) and not db.execute("SELECT 1 FROM local_job_effects WHERE job_id=? AND name IN ('commit','push')", (job.job_id,)).fetchone())

    def checkpoint(expected: LocalReviewRepairRecord, candidate: str = "") -> LocalReviewRepairRecord | None:
        """Reserve before commit and bind its result under the same three owners."""
        with lock_owners() as db:
            if repairs._get_record(db, request, request.attempt_id) != expected or not retains_authority(db):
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
    ref, sha = _delivery(job, request.recovered_origin, receipt, response)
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

    def workspace_at(head: str) -> bool:
        return root.resolve() == root and _git(root, "rev-parse", "--show-toplevel") == str(root) and _git(root, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD" and _git(root, "rev-parse", "HEAD") == head

    def resume_authorized() -> bool:
        if not refs_match() or not authorize() or not owns_output() or not workspace_at(row.result_sha):
            return False
        if _git(root, "show", "-s", "--format=%P %T", row.result_sha) != f"{request.head_sha} {tree}":
            return False
        with jobs._operation_connection() as db:
            db.execute("BEGIN")
            if _receipt(db, job, request.recovered_origin) != receipt:
                return False
        return _failed_commit_response(jobs, job, row) == response and jobs.get_effect_strict(job.job_id, job.execution_incarnation, "commit") is None

    def enter_resumed_send() -> bool:
        with lock_owners() as db:
            return retains_authority(db) and repairs._enter_publication_send(db, request, row)

    if resuming:
        pending = row
        outcome = _send_pending_publication(request, repairs, pending, root, publication_authorizer=resume_authorized, enter_send=enter_resumed_send)
    else:
        env, _ = PRRepairJobFinalizer.commit_environment(job.repository, root)
        if not authorize() or not owns_output() or not refs_match() or assess_local_pr_automation(job.repository, job.target_number, root, request.head_sha) is not None:
            return None
        if not workspace_at(request.head_sha) or _git(root, "rev-parse", "HEAD^{tree}") == tree or _git(root, "diff", "--name-only") or _git(root, "ls-files", "--others", "--exclude-standard") or _git(root, "write-tree") != tree:
            return None
        reserved = checkpoint(row)
        if not reserved or commit_review_edits(request, root, durable=True, environment=env):
            return None
        candidate = _git(root, "rev-parse", "HEAD")
        identity = f"{env['GIT_AUTHOR_NAME']} <{env['GIT_AUTHOR_EMAIL']}>"
        if _git(root, "show", "-s", "--format=%P %T %an <%ae> %cn <%ce>", candidate) != f"{request.head_sha} {tree} {identity} {identity}" or not authorize() or not owns_output():
            return None
        checkpointed = checkpoint(reserved, candidate)
        if not checkpointed:
            return None
        pending = checkpointed
        outcome = _send_pending_publication(request, repairs, pending, root, publication_authorizer=lambda: owns_output() and refs_match())
    if outcome.published:
        authority.mark_completion(code_changed=True, evidence=f"local correction published as {pending.result_sha}")
    return outcome
