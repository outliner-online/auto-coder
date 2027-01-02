"""Transport-specific predecessor checks for the shared operator PR command."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobRecord, LocalJobState, LocalJobStore, RetainedPRRepairClaim
from .opensandbox_issue import OPENSANDBOX_PROVIDER, START_REFUSAL

if TYPE_CHECKING:
    from .llm_backend_config import LLMBackendConfiguration
    from .pr_processor import ReviewRepairRouteDecision


def pr_repair_backend_type(config: LLMBackendConfiguration, name: str) -> str:
    """Resolve a one-shot selection from the supported PR editors."""
    backend = config.get_backend_config(name)
    if backend is None or not backend.enabled:
        raise ValueError(f"PR repair backend {name!r} is unavailable or disabled")
    backend_type = config.resolve_backend_type(name)
    if backend_type != OPENSANDBOX_PROVIDER and not config.is_synchronous_backend(name):
        raise ValueError(f"Backend {name!r} does not support PR CI repair")
    return backend_type


@dataclass(frozen=True)
class PRRepairResubmission:
    backend_type: str
    publication_owner: str


def _captured_ci_input(job: LocalJobOffer | LocalJobRecord) -> dict[str, object]:
    if job.kind is LocalJobKind.PR_CI_FAILURE and job.invocation_input.lstrip().startswith("{"):
        payload = json.loads(job.invocation_input).get("invocation_input")
        if isinstance(payload, str) and payload.lstrip().startswith("{"):
            return json.loads(payload)
    return {}


def pr_resubmission_input(job: LocalJobOffer | LocalJobRecord) -> PRRepairResubmission | None:
    """Return the pinned backend type and publication owner for an explicit retry."""
    captured = _captured_ci_input(job)
    if "operator_resubmission" not in captured:
        return None
    retry = captured["operator_resubmission"]
    if not isinstance(retry, dict) or set(retry) != {"backend_type", "publication_owner"} or not all(isinstance(item, str) for item in retry.values()) or not retry["backend_type"] or hashlib.sha256(job.invocation_input.encode()).hexdigest() != job.input_identity:
        raise ValueError("PR repair resubmission input changed")
    return PRRepairResubmission(retry["backend_type"], retry["publication_owner"])


def pr_resubmission_owner(store: LocalJobStore, github: Any, repository: str, number: int, metadata: dict) -> str:
    """Verify the existing publication independently of its original editor."""
    from .cloud_manager import CloudManager
    from .codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository
    from .issue_job_finalizer import IssueJobFinalizer
    from .issue_publication_recovery import is_local_job_publication_key, validate_publication_receipts
    from .pr_processor import _is_local_llm_pr, _is_unsafe_codex_cloud_branch, _matches_native_controller_author, _native_cloud_ci_actor_type
    from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrPurpose

    head, base = metadata["head"], metadata["base"]
    actor = _native_cloud_ci_actor_type(metadata)
    controller = github.get_authenticated_controller_identity(repository) if actor == "Bot" else None
    if (
        (metadata["number"], metadata["state"], head["repo"]["full_name"], base["repo"]["full_name"]) != (number, "open", repository, repository)
        or metadata.get("merged")
        or metadata.get("merged_at")
        or head["ref"] == base["ref"]
        or actor is None
        or (actor == "Bot" and not _matches_native_controller_author(metadata, controller))
        or _is_unsafe_codex_cloud_branch(metadata)
    ):
        raise ValueError("PR repair resubmission requires the existing open, controller-repairable branch")
    if CloudManager(repository).read_bindings_strict().get(str(number)) is not None or CodexPrAttributionRepository(repository).get(number).disposition is not AttributionDisposition.UNRESOLVED:
        raise ValueError("PR repair resubmission has competing provider ownership")
    located = IssueJobFinalizer.publication_ledger(repository, store).get_by_pr(number)
    if located.disposition is WorkflowBindingDisposition.NOT_FOUND:
        if store.issue_publications(repository, number):
            raise ValueError("PR repair resubmission is missing its publication role")
        if not _is_local_llm_pr(metadata, controller):
            raise ValueError("PR repair resubmission requires existing controller repair authority")
        return ""
    role = located.binding
    if located.disposition is not WorkflowBindingDisposition.CONFIRMED or role is None or (role.purpose, role.repository, role.pr_number, role.head_repository, role.head_ref, role.target_branch) != (WorkflowPrPurpose.IMPLEMENTATION.value, repository, number, repository, head["ref"], base["ref"]):
        raise ValueError("PR repair resubmission has an unavailable or contradictory publication role")
    if is_local_job_publication_key(role.publication_attempt):
        owner = store.get(role.publication_attempt)
        if (
            owner is None
            or owner.kind is not LocalJobKind.ISSUE_IMPLEMENTATION
            or (owner.repository, (owner.target_number,), owner.diagnostic, owner.work_branch, owner.adopted_specification_id) != (repository, role.members, f"pr:{number}", head["ref"], role.implementation_adoption)
            or (owner.state, owner.invocation_outcome, owner.provider_entered) != (LocalJobState.SETTLED, InvocationOutcome.COMPLETED, True)
        ):
            raise ValueError("PR repair resubmission is missing its settled publication owner")
        for name in ("pr", "association"):
            effect = store.get_effect_strict(owner.job_id, owner.execution_incarnation, name)
            if effect is None or effect.state != "completed" or effect.evidence != str(number):
                raise ValueError("PR repair resubmission is missing its publication association")
        validate_publication_receipts(store, owner, number)
    elif not _is_local_llm_pr(metadata, controller):
        raise ValueError("PR repair resubmission requires existing controller repair authority")
    return role.publication_attempt


def validate_pr_followup_backend(config: LLMBackendConfiguration, job: LocalJobRecord) -> bool:
    """Validate the recorded backend and report whether its startup is broker-only."""
    backend = config.get_backend_config(job.backend_name)
    if job.backend_name == OPENSANDBOX_PROVIDER:
        # A retained OpenSandbox repair can outlast its ordinary backend declaration.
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
    captured = _captured_ci_input(job)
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


def verify_empty_ci_result(store: LocalJobStore, job: LocalJobRecord, claim: RetainedPRRepairClaim, *, native_pr: bool = False) -> tuple[str, str]:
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
    }
    if not native_pr or job.invocation_outcome is InvocationOutcome.NO_CHANGE:
        expected["changed_files"] = []
    seal = hashlib.sha256(json.dumps([job_id, job.execution_incarnation, artifact.outcome.value, artifact.output], separators=(",", ":")).encode()).hexdigest()
    if not isinstance(manifest, dict) or seal != artifact.artifact_id or any(manifest.get(k) != v for k, v in expected.items()):
        raise ValueError("Selected PR CI repair lacks a verified no-edit result")
    if native_pr:
        refused = job.invocation_outcome is InvocationOutcome.FAILED and job_id == manifest.get("native_pr_origin") and manifest.get("observed_output") == START_REFUSAL and manifest.get("changed_files") == []
        if job.invocation_outcome is InvocationOutcome.FAILED and not (refused or (manifest.get("observed_output") == "NO_CHANGE" and manifest.get("changed_files"))):
            raise ValueError("Selected PR CI failure lacks a verified nonpublishing outcome")
        origin = manifest.get("native_pr_origin")
        if not isinstance(origin, str) or not re.fullmatch("[0-9a-f]{64}", origin):
            raise ValueError("Selected PR CI repair lacks verified native retention")
        digest = manifest.get("pending_pause_digest", "")
        if not isinstance(digest, str) or (digest and (not refused or not re.fullmatch("[0-9a-f]{64}", digest))):
            raise ValueError("Selected PR CI repair has invalid pending pause evidence")
        return origin, digest
    return "", ""


def select_pr_followup(store: LocalJobStore, repository: str, number: int, job_id: str) -> LocalJobRecord:
    job = store.get(job_id)
    if job is None or job.backend_name != OPENSANDBOX_PROVIDER:
        from .cloud_pr_followup import stopped_ci_repair

        return stopped_ci_repair(store, repository, number, job_id)[0]
    if (job.repository, job.target_number) != (repository, number) or job.kind not in {LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_REVIEW_CORRECTION}:
        raise ValueError("Selected OpenSandbox job does not identify a repair of this PR")
    if job.state is not LocalJobState.SETTLED or not job.provider_entered or not job.execution_incarnation or pr_resubmission_input(job) is not None:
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
