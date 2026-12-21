"""Operator evidence for a separately published child of a failed correction."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from .accepted_finding_bridge import FINDING_ROOT_MARKER, ROOT_ALIAS_TYPE, SOURCE_ALIAS_TYPE
from .automation_config import AutomationConfig
from .canonical_pr_blocker_ledger import CanonicalPRBlockerLedger, default_canonical_pr_blocker_db_path
from .ci_observation import CIConclusion, ObservationSubject, WorkflowObservation
from .durable_repair_allowance import GenerationLifecycleState, GenerationSnapshot, RepairAllowanceLedger, _make_namespace_key
from .git_info import parse_github_repo_from_url
from .github_ci_observer import end_ci_read_phase
from .local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobRecord, LocalJobState, LocalJobStore, default_local_job_db_path
from .local_review_repair import LocalReviewRepairRequest, _remote_head, get_origin_push_url, local_review_repair_db_path
from .pr_correction_job import PRCorrectionJobAdapter
from .util.gh_cache import GitHubClient
from .util.github_action import _check_github_actions_status

ORIGIN = "https://api.github.com"


@dataclass(frozen=True)
class ExternalCorrection:
    repository: str
    pr: int
    generation: str
    blocker: str
    expected_head: str
    request_id: str
    run_id: int


@dataclass(frozen=True)
class Binding:
    request: ExternalCorrection
    baseline: str
    branch: str
    attempt: str
    incarnation: int
    job_id: str
    execution: str
    recovered_origin: str
    verification_source_job: str
    base_ref: str
    base_sha: str
    canonical_blocker: str
    thread: str
    root: int
    body_digest: str
    workflow: str
    run_attempt: int

    def payload(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


def _owner(db: sqlite3.Connection, spec: ExternalCorrection, generation: GenerationSnapshot) -> tuple[LocalJobRecord, LocalReviewRepairRequest, int]:
    repo, pr = spec.repository, spec.pr
    if (
        db.execute("SELECT 1 FROM local_review_repair_attempts WHERE repository=? AND pr_number=? AND phase IN ('executing','indeterminate','publication_pending')", (repo, pr)).fetchone()
        or db.execute("SELECT 1 FROM jobs.local_jobs WHERE repository=? AND target_number=? AND kind<>? AND state<>?", (repo, pr, LocalJobKind.ISSUE_IMPLEMENTATION.value, LocalJobState.SETTLED.value)).fetchone()
    ):
        raise ValueError("Another correction is active or indeterminate")
    row = db.execute(
        "SELECT j.*, r.incarnation AS repair_incarnation, a.output AS artifact_output FROM jobs.local_jobs j JOIN local_review_repair_attempts r ON j.job_id=r.local_job_id "
        "JOIN jobs.local_job_results a ON a.artifact_id=j.result_reference AND a.job_id=j.job_id AND a.execution_incarnation=j.execution_incarnation AND a.outcome=j.invocation_outcome "
        "WHERE r.repository=? AND r.pr_number=? AND r.attempt_id=? AND r.phase='terminal_failure' AND r.reason='local backend returned CANNOT_FIX' "
        "AND r.result_sha='' AND r.invocation_entered=1 AND r.publication_started=0 AND r.head_sha=? AND r.head_ref<>'' "
        "AND j.owner_generation=? AND j.provider_entered=1 "
        "AND r.expected_push_url=json_extract(j.invocation_input,'$.expected_push_url') AND r.head_ref=json_extract(j.invocation_input,'$.head_ref') AND json(r.feedback_json)=json_extract(j.invocation_input,'$.feedback_identities')",
        (repo, pr, generation.bundle_reference, generation.observed_baseline, spec.generation),
    ).fetchone()
    if not row:
        raise ValueError("Missing retained correction and owner evidence")
    job = LocalJobStore._record(row)
    request = PRCorrectionJobAdapter._request(job)
    # offer_pr_correction creates this token. invoke_at_provider_entry binds
    # the complete upstream token to the workspace before observed execution.
    incarnation = row["repair_incarnation"]
    token = f"{incarnation}:{spec.generation}"
    offer = LocalJobOffer(job.kind, repo, pr, request.attempt_id, job.backend_name, job.invocation_input, adopted_specification_id=request.adopted_specification_id)
    if (
        (offer.job_id, offer.input_identity) != (job.job_id, job.input_identity)
        or not job.execution_incarnation
        or type(incarnation) is not int
        or incarnation <= 0
        or (job.owner_incarnation, job.upstream_incarnation) != (token, token)
        or (job.source_commit, job.source_ref, job.work_branch, job.publication_remote) != (request.head_sha, request.head_ref, request.head_ref, "origin")
        or json.loads(row["artifact_output"]).get("phase") != "terminal_failure"
        or (job.repository, job.target_number, job.kind, job.state, job.invocation_outcome) != (repo, pr, LocalJobKind.PR_REVIEW_CORRECTION, LocalJobState.SETTLED, InvocationOutcome.CANNOT_FIX)
        or (request.repository, request.pr_number, request.head_repository, request.head_sha, request.feedback_identities) != (repo, pr, repo, generation.observed_baseline, generation.covered_blocker_ids)
        or request.attempt_id != job.upstream_attempt
        or job.upstream_attempt != generation.bundle_reference
        or request.adopted_specification_id != job.adopted_specification_id
    ):
        raise ValueError("Correction owner or settled result mismatch")
    return job, request, incarnation


def _live(client: GitHubClient, spec: ExternalCorrection, branch: str):
    pr = client.get_pull_request_metadata_strict(spec.repository, spec.pr)
    head = pr["head"]
    if (pr["number"], pr["state"], pr["base"]["repo"]["full_name"], head["repo"]["full_name"], head["ref"], head["sha"]) != (spec.pr, "open", spec.repository, spec.repository, branch, spec.expected_head) or pr["merged"] is not False:
        raise ValueError("Expected open same-repository PR and exact branch head")
    return pr


def bind_external(client: GitHubClient, spec: ExternalCorrection, apply: bool = False, *, source: Path | None = None) -> tuple[str, Binding]:
    """Preview or atomically bind exact evidence without modifying the failed attempt."""
    from .pr_processor import ReviewRepairRouteDisposition, _review_feedback_identity, _select_review_repair_route, resolve_reviewer_app_identity

    repo, pr, head = spec.repository, spec.pr, spec.expected_head
    if not re.fullmatch(r"[\w-]+/[\w.-]+", repo, re.ASCII) or repo.split("/")[1] in (".", "..") or not re.fullmatch("[a-f0-9]{40}", head) or not re.fullmatch("[a-f0-9]{64}", spec.blocker) or not re.fullmatch(r"[\w.-]{1,128}", spec.request_id, re.ASCII):
        raise ValueError("Invalid repository, expected head, blocker digest or request ID")
    source_root = source if source is not None else Path.cwd()
    path = local_review_repair_db_path(repo)
    ledger = RepairAllowanceLedger()
    jobs = default_local_job_db_path()
    canonical = default_canonical_pr_blocker_db_path()
    if not all(p.is_file() for p in (path, ledger.database_path, jobs, canonical)):
        raise ValueError("Required retained state is missing")
    snapshot = ledger.get_snapshot(ORIGIN, repo, pr, read_only=True)
    generation = snapshot.get_outstanding_generation()
    identity = f"{repo}#{pr}:local:{spec.blocker}"
    if (
        not generation
        or generation.generation_id != spec.generation
        or generation.owning_identity != "local-review-repair"
        or generation.lifecycle_state != GenerationLifecycleState.PENDING_REVALIDATION
        or generation.completion_code_changed is not False
        or generation.covered_blocker_ids != (identity,)
        or generation.settlements
        or generation.pending_validations
    ):
        raise ValueError("Expected one exact unsettled local finding after a failed correction")
    blockers = CanonicalPRBlockerLedger().get_snapshot(ORIGIN, repo, pr, read_only=True)
    mode = "rw" if apply else "ro"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        for schema, database in (("jobs", jobs), ("allowance", ledger.database_path), ("canonical", canonical)):
            db.execute(f"ATTACH DATABASE ? AS {schema}", (f"{database.as_uri()}?mode={mode}",))
        job, request, incarnation = _owner(db, spec, generation)
        url = get_origin_push_url(source_root)
        if parse_github_repo_from_url(url) != repo or (request.expected_push_url and request.expected_push_url != url):
            raise ValueError("Unexpected origin")
        branch = request.head_ref
        data = _live(client, spec, branch)
        route = _select_review_repair_route(repo, data, client, verification_request=request)
        expected = ReviewRepairRouteDisposition.RECOVERED_SYNCHRONOUS if request.recovered_origin else ReviewRepairRouteDisposition.LOCAL_REQUIRED
        if route.verification_source_job:
            # This remains a refused repair route. Only the exact nonempty
            # direct child checked below can be offered to the scoped reviewer.
            if request.recovered_origin or (route.base_ref, route.base_sha) != (data["base"].get("ref"), data["base"].get("sha")):
                raise ValueError("External controller publication assignment changed")
            expected = ReviewRepairRouteDisposition.UNAVAILABLE
        # The canonical resolver authenticates the source job and native
        # descendant. Its operator label changes on the first continuation.
        origins = {request.recovered_origin}
        if request.recovered_origin.startswith("operator-recovery:"):
            origins.add(request.recovered_origin.replace("operator-recovery:", "operator-recovery-continuation:", 1))
        if (
            route.disposition != expected
            or route.recovered_origin not in origins
            or not route.evidence
            or route.evidence.body != (data.get("body") or "")
            or (route.evidence.api_origin, route.evidence.repository, route.evidence.number, route.evidence.state, route.evidence.head_sha, route.evidence.head_ref, route.evidence.head_repository) != (ORIGIN, repo, pr, "open", head, branch, repo)
        ):
            raise ValueError("PR correction origin changed")
        if request.recovered_origin:
            if (route.backend_name, route.base_ref) != (job.backend_name, request.base_ref) or (route.base_ref, route.base_sha) != (data["base"].get("ref"), data["base"].get("sha")) or not re.fullmatch("[0-9a-f]{40}", request.base_sha):
                raise ValueError("Recovered correction owner or base changed")
            if route.base_sha != request.base_sha:
                client.require_pr_publication_descendant_strict(repo, request.base_sha, route.base_sha)
        parents = subprocess.run(["git", "--no-replace-objects", "rev-list", "--parents", "-1", head], cwd=source_root, capture_output=True, text=True, check=True).stdout.split()
        if parents != [head, request.head_sha] or _remote_head(source_root, branch) != (True, head):
            raise ValueError("Expected origin branch tip to be a direct single-parent correction")
        if subprocess.run(["git", "--no-replace-objects", "diff-tree", "--quiet", request.head_sha, head], cwd=source_root, capture_output=True).returncode != 1:
            raise ValueError("Expected a nonempty correction diff")
        roots = [t for t in client.get_pr_review_threads_strict(repo, pr) if t.comments and _review_feedback_identity(f"{repo}#{pr}:local:", t, 0) == identity]
        if len(roots) != 1 or roots[0].comments_truncated or roots[0].is_resolved:
            raise ValueError("Original unresolved thread is missing or incomplete")
        root = roots[0].comments[0]
        owners = blockers.get_blockers_for_alias(ROOT_ALIAS_TYPE, str(root.database_id))
        if (
            not root.database_id
            or not roots[0].id
            or not resolve_reviewer_app_identity(repo).matches_login(root.author_login)
            or not FINDING_ROOT_MARKER.match(root.body)
            or len(owners) != 1
            or owners[0] not in blockers.get_open_blockers()
            or owners[0].reconciliation_needs
            or len([a for a in owners[0].aliases if a.alias_type == SOURCE_ALIAS_TYPE and a.alias_value]) != 1
        ):
            raise ValueError("Missing authenticated open Strong finding")
        # A worker observation from before the reviewer or publisher is stale.
        end_ci_read_phase("external correction authority check")
        ci = _check_github_actions_status(repo, data, AutomationConfig(), client)
        observation = ci.observation
        if not ci.success or ci.error or ci.in_progress or not observation or not observation.complete or observation.subject != ObservationSubject(ORIGIN, repo, pr, head):
            raise ValueError("Current exact-head CI is unavailable or unsuccessful")
        runs = [f for f in observation.facts if isinstance(f, WorkflowObservation) and f.execution.run_id == str(spec.run_id)]
        if len(runs) != 1 or runs[0].conclusion != CIConclusion.SUCCESS or not runs[0].execution.attempt:
            raise ValueError("Missing successful workflow run and attempt")
        binding = Binding(
            request=spec,
            baseline=request.head_sha,
            branch=branch,
            attempt=request.attempt_id,
            incarnation=incarnation,
            job_id=job.job_id,
            execution=job.execution_incarnation,
            recovered_origin=route.recovered_origin,
            verification_source_job=route.verification_source_job,
            base_ref=route.base_ref or data["base"]["ref"],
            base_sha=route.base_sha or data["base"].get("sha", ""),
            canonical_blocker=owners[0].blocker_id,
            thread=roots[0].id,
            root=root.database_id,
            body_digest=hashlib.sha256(root.body.encode()).hexdigest(),
            workflow=runs[0].execution.workflow_id,
            run_attempt=runs[0].execution.attempt,
        )
        fresh = _live(client, spec, branch)
        if (fresh.get("body"), fresh["base"].get("ref"), fresh["base"].get("sha")) != (data.get("body"), data["base"].get("ref"), data["base"].get("sha")):
            raise ValueError("PR routing evidence changed during recovery")
        checks = path.with_name("local_review_verifications.sqlite3")
        has_checks = checks.is_file()
        if has_checks:
            db.execute("ATTACH DATABASE ? AS checks", (f"{checks.as_uri()}?mode={mode}",))
        # Fence all local authorities together after network I/O. Only the repair database is written.
        with db:
            db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
            key = _make_namespace_key(ORIGIN, repo, pr)
            versions = db.execute("SELECT epoch, ledger_revision FROM allowance.namespaces JOIN canonical.namespaces USING(namespace_key) WHERE namespace_key=?", (key,)).fetchone()
            if not versions or tuple(versions) != (snapshot.epoch, blockers.ledger_revision) or _owner(db, spec, generation) != (job, request, incarnation):
                raise ValueError("Retained authority changed during recovery")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='external_corrections'").fetchone():
                prior = db.execute("SELECT payload FROM external_corrections WHERE generation=? OR request_id=?", (spec.generation, spec.request_id)).fetchall()
                if prior:
                    if len(prior) == 1 and prior[0][0] == binding.payload():
                        return "already-bound", binding
                    raise ValueError("Conflicting request or generation binding")
            if has_checks:
                from .local_review_validation import missing_result_report

                checkpoint = db.execute("SELECT phase,published,response FROM checks.verifications WHERE generation_id=? AND head_sha=?", (spec.generation, head)).fetchone()
                if checkpoint and (checkpoint["phase"] != "completed" or not checkpoint["published"] or not missing_result_report(checkpoint["response"], identity)):
                    raise ValueError("Existing verification is not a confirmed missing-result report")
            if not apply:
                return "preview", binding
            db.execute("CREATE TABLE IF NOT EXISTS external_corrections (generation TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL, bound_at REAL NOT NULL)")
            db.execute("INSERT INTO external_corrections VALUES (?,?,?,?)", (spec.generation, spec.request_id, binding.payload(), time.time()))
            return "bound", binding
