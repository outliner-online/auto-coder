"""Transport-specific predecessor checks for the shared operator PR command."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING

from .local_job_handoff import LocalJobKind, LocalJobOffer, LocalJobRecord, LocalJobState, LocalJobStore, RetainedPRRepairClaim
from .opensandbox_issue import OPENSANDBOX_PROVIDER, opensandbox_session_pr

if TYPE_CHECKING:
    from .llm_backend_config import LLMBackendConfiguration
    from .pr_processor import ReviewRepairRouteDecision


def validate_pr_followup_backend(config: LLMBackendConfiguration, job: LocalJobRecord) -> bool:
    """Validate the recorded backend and report whether its startup is broker-only."""
    backend = config.get_backend_config(job.backend_name)
    if job.backend_name == OPENSANDBOX_PROVIDER:
        # The retained identity and session selector predate a backend table for OpenSandbox.
        if backend is not None and (not backend.enabled or backend.backend_type not in (None, "", OPENSANDBOX_PROVIDER)):
            raise ValueError("Stopped PR repair backend is no longer enabled as OpenSandbox")
        return True
    if not backend or not backend.enabled or config.resolve_backend_type(job.backend_name) != "codex-exec-cloud":
        raise ValueError("Stopped PR CI repair backend is no longer enabled as Codex Cloud")
    return False


def ci_followup_attempt(job_id: str) -> str:
    # Keep the durable attempt key used by existing Cloud jobs.
    return hashlib.sha256(f"cloud-pr-ci-followup:{job_id}".encode()).hexdigest()


def ci_followup_input(job: LocalJobOffer | LocalJobRecord) -> tuple[str, str] | None:
    if job.kind is not LocalJobKind.PR_CI_FAILURE or not job.invocation_input.lstrip().startswith("{"):
        return None
    payload = json.loads(job.invocation_input).get("invocation_input")
    if not isinstance(payload, str) or not payload.lstrip().startswith("{"):
        return None
    captured = json.loads(payload)
    if "ci_followup_job" not in captured:
        return None
    predecessor, instruction = captured["ci_followup_job"], captured.get("ci_followup_instruction")
    if (
        not isinstance(predecessor, str)
        or not re.fullmatch("[0-9a-f]{64}", predecessor)
        or not isinstance(instruction, str)
        or not instruction.strip()
        or "\0" in instruction
        or job.upstream_attempt != ci_followup_attempt(predecessor)
        or hashlib.sha256(job.invocation_input.encode()).hexdigest() != job.input_identity
    ):
        raise ValueError("PR CI follow-up input changed")
    return predecessor, instruction


def verify_empty_ci_result(store: LocalJobStore, job: LocalJobRecord, claim: RetainedPRRepairClaim) -> None:
    job_id = job.job_id
    artifact = store.get_execution_result_artifact(job_id, job.execution_incarnation)
    if not artifact or artifact.artifact_id != job.result_reference or artifact.outcome is not job.invocation_outcome:
        raise ValueError("Selected PR CI repair lacks its execution result")
    manifest = json.loads(artifact.output)
    expected = {
        "schema_version": 1,
        "job_id": job_id,
        "execution_incarnation": job.execution_incarnation,
        "outcome": artifact.outcome.value,
        "repository": job.repository,
        "pr_number": job.target_number,
        "kind": job.kind.value,
        "head_repository": claim.head_repository,
        "head_ref": claim.head_ref,
        "head_sha": claim.head_sha,
        "actual_head": claim.head_sha,
        "base_repository": claim.base_repository,
        "base_ref": claim.base_ref,
        "base_sha": claim.base_identity,
        "changed_files": [],
    }
    seal = hashlib.sha256(json.dumps([job_id, job.execution_incarnation, artifact.outcome.value, artifact.output], separators=(",", ":")).encode()).hexdigest()
    if not isinstance(manifest, dict) or seal != artifact.artifact_id or any(manifest.get(k) != v for k, v in expected.items()):
        raise ValueError("Selected PR CI repair lacks a verified no-edit result")


def select_pr_followup(store: LocalJobStore, repository: str, number: int, job_id: str) -> LocalJobRecord:
    job = store.get(job_id)
    if job is None or job.backend_name != OPENSANDBOX_PROVIDER:
        from .cloud_pr_followup import stopped_ci_repair

        return stopped_ci_repair(store, repository, number, job_id)[0]
    if (job.repository, job.target_number) != (repository, number) or job.kind not in {LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_REVIEW_CORRECTION}:
        raise ValueError("Selected OpenSandbox job does not identify a repair of this PR")
    if not opensandbox_session_pr(repository, number):
        raise ValueError("OpenSandbox follow-up PR is not selected")
    if job.state is not LocalJobState.SETTLED or not job.provider_entered or not job.execution_incarnation:
        raise ValueError("OpenSandbox repair has no settled execution")
    return job


def followup_coordinates(store: LocalJobStore, stopped: LocalJobRecord) -> tuple[str, str, str, str, str, str]:
    if stopped.backend_name == OPENSANDBOX_PROVIDER:
        from .opensandbox_ci_repair import followup_coordinates as session_coordinates

        return session_coordinates(store, stopped)
    claim = store.get_pr_repair_claim(stopped.job_id)
    if claim is None:
        raise ValueError("Stopped Cloud PR CI repair lacks exact admitted source authority")
    return claim.head_repository, claim.head_ref, claim.head_sha, claim.base_repository, claim.base_ref, claim.base_identity


def verify_followup_route(store: LocalJobStore, stopped: LocalJobRecord, route: ReviewRepairRouteDecision) -> None:
    if stopped.backend_name == OPENSANDBOX_PROVIDER:
        role = route.source_role
        if route.backend_name != stopped.backend_name or route.recovered_origin or role is None or role.implementation_adoption != stopped.adopted_specification_id:
            raise ValueError(f"OpenSandbox PR follow-up authority changed: {route.reason}")
        return
    from .cloud_pr_followup import correction_origin, verify_ci_followup_turn, verify_correction_history
    from .pr_processor import ReviewRepairRouteDisposition

    origin = correction_origin(stopped)
    if route.disposition is not ReviewRepairRouteDisposition.RECOVERED_SYNCHRONOUS or route.recovered_origin != origin or route.backend_name != stopped.backend_name:
        raise ValueError(f"Stopped Cloud PR CI repair authority changed: {route.reason}")
    _, thread, source_id = origin.split(":", 2)
    source = store.get(source_id)
    if not source or source.adopted_specification_id != stopped.adopted_specification_id:
        raise ValueError("Stopped Cloud PR CI repair lacks its original publication or adoption")
    _, ids, _ = verify_correction_history(store, source, thread)
    verify_ci_followup_turn(store, stopped, origin, ids)
