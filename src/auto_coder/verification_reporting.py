"""Bounded, non-authorizing views of controller-owned verification evidence."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from typing import TYPE_CHECKING

from .security_utils import redact_string

if TYPE_CHECKING:
    from .adversarial_validator import AdversarialValidationResult
    from .ci_review_evidence import CIReviewEvidenceMetadata

_TEXT_LIMIT = 1000


def _text(value: object, limit: int = _TEXT_LIMIT) -> str:
    """Redact complete values before bounding any public diagnostic text."""
    text = redact_string(str(value)) if value is not None else "unknown"
    return text if len(text) <= limit else text[:limit] + " [truncated]"


def _markdown(value: object) -> str:
    return _text(value).replace("\r", " ").replace("\n", " ").replace("`", "'").replace("<", "&lt;").replace(">", "&gt;")


def _state(value: bool | None) -> str:
    return "unknown" if value is None else str(value).lower()


def _job_dispositions(summary: CIReviewEvidenceMetadata) -> str:
    counts = Counter(job.disposition for run in summary.runs for job in run.jobs)
    return ", ".join(f"{_text(disposition, 100)}={count}" for disposition, count in sorted(counts.items())) or "none observed"


def verification_report_lines(result: AdversarialValidationResult) -> list[str]:
    """Render process facts independently of the semantic review verdict."""
    lines: list[str] = []
    receipt = result.verification_execution
    if receipt is not None:
        preparation = receipt.preparation
        if preparation is not None:
            lines.extend(
                [
                    "### Native test environment preparation",
                    "",
                    f"- Preparation: status={_markdown(preparation.status)}; stage={_markdown(preparation.stage)}; runner={_markdown(preparation.profile_name)}; reused={_state(preparation.reused)}.",
                    f"- Selection: requested={_markdown(preparation.requested_target)}; translated={_markdown(preparation.translated_target)}; revision={_markdown(preparation.expected_sha)}.",
                    f"- Identity SHA-256: profile={_markdown(preparation.profile_digest)}; configuration={_markdown(preparation.configuration_digest)}; request={_markdown(preparation.request_digest)}.",
                ]
            )
            for operation in preparation.observations:
                lines.append(
                    f"- {_markdown(operation.stage)} process: started={_state(operation.started)}; completed={_state(operation.completed)}; exit={_markdown(operation.returncode)}; "
                    f"outcome={_markdown(operation.outcome)}; fences intact={_state(operation.fences_intact)}; revision before={_markdown(operation.head_before)}, after={_markdown(operation.head_after)}."
                )
            if preparation.diagnostic:
                lines.append(f"- Preparation diagnostic: {_markdown(preparation.diagnostic)}.")
            if preparation.metadata_truncated or preparation.command_omitted_count:
                lines.append(f"- Preparation metadata is bounded; truncated={_state(preparation.metadata_truncated)}; omitted command arguments={preparation.command_omitted_count}.")
            lines.extend(["", "Preparation observations describe this workspace only. Test launch and completion are recorded separately below.", ""])
        identity = receipt.invocation_id if receipt.execution_kind == "probe" else receipt.requested_target
        lines.extend(
            [
                "### Verification evidence",
                "",
                f"- Kind: {_markdown(receipt.execution_kind)}; runner: {_markdown(receipt.profile_name)}; identity: {_markdown(identity)}.",
                f"- Process: started={_state(receipt.started)}; completed={_state(receipt.completed)}; exit={_markdown(receipt.returncode)}; outcome={_markdown(receipt.execution_outcome)}.",
                f"- Final verification phase: {_markdown(receipt.verification_phase or 'unknown')}; adjudication={_markdown(receipt.adjudication_status or 'unknown')}; process/evidence error stage={_markdown(receipt.error_stage or 'none recorded')}.",
                f"- Revision: executed={_markdown(receipt.executed_sha)}; after execution={_markdown(receipt.final_sha)}.",
            ]
        )
        if receipt.source_digest:
            lines.append(f"- Program source SHA-256: {_markdown(receipt.source_digest)}; request SHA-256: {_markdown(receipt.request_digest)}.")
        if receipt.episode is not None:
            episode = receipt.episode
            lines.append(f"- Verification episode {_markdown(episode.episode_id or 'unknown')} has {len(episode.candidates)} recorded candidates. " f"Recovery turn used={_state(episode.recovery_consumed)}, execution budget consumed={_state(episode.execution_consumed)}.")
            if episode.recovery_consumed:
                lines.append(
                    f"- First non-start reason={_markdown(episode.first_non_start_reason or 'unknown')}, alternative={_markdown(episode.alternative_method or 'none')}, "
                    f"outcome={_markdown(episode.alternative_outcome or 'unknown')}, disposition={_markdown(episode.disposition)}, evidence accepted={_state(episode.evidence_accepted)}."
                )
        if receipt.execution_kind == "probe":
            candidate = receipt.probe
            if candidate is not None:
                lines.append(
                    f"- Independent classification {_markdown(candidate.classification)} ({_markdown(candidate.classification_reason)}). "
                    f"Preparation started={_state(candidate.preparation_started)}, release attempted={_state(candidate.release_attempted)}, "
                    f"resource denial={_state(candidate.limit_denied)}, descendants settled={_state(candidate.settled)}, evidence usable={_state(candidate.usable)}."
                )
                if candidate.non_execution_reason:
                    lines.append(f"- No confirmed program start ({_markdown(candidate.non_execution_reason)}).")
            lines.append(f"- Output capture: stdout EOF={_state(receipt.stdout_complete)}, truncated={_state(receipt.stdout_truncated)}; stderr EOF={_state(receipt.stderr_complete)}, truncated={_state(receipt.stderr_truncated)}; policy violation={_state(receipt.policy_violation)}.")
        if receipt.metadata_truncated or receipt.command_omitted_count:
            lines.append(f"- Metadata is bounded; truncated={_state(receipt.metadata_truncated)}; omitted command arguments={receipt.command_omitted_count}.")
        lines.extend(["", "Process completion and exit status are execution evidence. The review verdict determines the semantic conclusion.", ""])
    history = result.ci_review_evidence_history
    if history:
        lines.extend(["### CI evidence availability", ""])
        for summary in history:
            run_ids = ", ".join(f"{run.run_id}/{run.run_attempt if run.run_attempt is not None else 'unknown'}" for run in summary.runs) or "none observed"
            lines.append(
                f"- {_markdown(summary.phase)}: observation={_markdown(summary.observation_availability)}; collection={_markdown(summary.collection_disposition)}; "
                f"run/attempt={_markdown(run_ids)}; omitted runs={summary.omitted_run_count}; job log dispositions: {_markdown(_job_dispositions(summary))}."
            )
            if summary.diagnostic:
                lines.append(f"  Diagnostic: {_markdown(summary.diagnostic)}")
            for run in summary.runs:
                lines.append(f"  Run {_markdown(run.run_id)}/{_markdown(run.run_attempt)}: collection={_markdown(run.disposition)}; omitted jobs={_markdown(run.omitted_job_count)}; diagnostic={_markdown(run.diagnostic or 'none recorded')}.")
        lines.extend(["", "Log availability is distinct from CI gate status and from proof of an implementation defect.", ""])
    return lines


def verification_trace_facts(result: AdversarialValidationResult) -> dict[str, object]:
    """Project compact primitives for the existing production evidence rows."""
    facts: dict[str, object] = {}
    receipt = result.verification_execution
    if receipt is not None:
        facts.update(
            {
                "verification_kind": _text(receipt.execution_kind),
                "verification_profile": _text(receipt.profile_name),
                "verification_target": _text(receipt.requested_target if receipt.execution_kind == "test" else receipt.invocation_id),
                "verification_started": receipt.started if receipt.started is not None else "unknown",
                "verification_completed": receipt.completed if receipt.completed is not None else "unknown",
                "verification_exit_code": receipt.returncode if receipt.returncode is not None else "unknown",
                "verification_execution_outcome": _text(receipt.execution_outcome),
                "verification_phase": _text(receipt.verification_phase or "unknown"),
                "verification_adjudication_status": _text(receipt.adjudication_status or "unknown"),
                "verification_error_stage": _text(receipt.error_stage or "none recorded"),
                "verification_executed_sha": _text(receipt.executed_sha),
                "verification_final_sha": _text(receipt.final_sha),
                "verification_metadata_truncated": receipt.metadata_truncated,
            }
        )
        episode = receipt.episode
        if episode is not None:
            facts.update(
                {
                    "probe_episode": _text(episode.episode_id or "unknown"),
                    "probe_disposition": _text(episode.disposition),
                    "probe_first_non_start_reason": _text(episode.first_non_start_reason or "none recorded"),
                    "probe_alternative": _text(episode.alternative_method or "none recorded"),
                    "probe_candidates": len(episode.candidates),
                    "probe_recovery_consumed": episode.recovery_consumed if episode.recovery_consumed is not None else "unknown",
                    "probe_execution_consumed": episode.execution_consumed if episode.execution_consumed is not None else "unknown",
                    "probe_evidence_accepted": episode.evidence_accepted if episode.evidence_accepted is not None else "unknown",
                }
            )
        candidate = receipt.probe
        if candidate is not None:
            facts.update(
                {
                    "probe_classification": _text(candidate.classification),
                    "probe_classification_reason": _text(candidate.classification_reason),
                    "probe_non_execution_reason": _text(candidate.non_execution_reason),
                    "probe_preparation_started": candidate.preparation_started if candidate.preparation_started is not None else "unknown",
                    "probe_release_attempted": candidate.release_attempted if candidate.release_attempted is not None else "unknown",
                    "probe_limit_denied": candidate.limit_denied if candidate.limit_denied is not None else "unknown",
                    "probe_settled": candidate.settled if candidate.settled is not None else "unknown",
                    "probe_usable": candidate.usable if candidate.usable is not None else "unknown",
                }
            )
        preparation = receipt.preparation
        if preparation is not None:
            facts.update(
                {
                    "preparation_status": _text(preparation.status),
                    "preparation_stage": _text(preparation.stage),
                    "preparation_profile": _text(preparation.profile_name),
                    "preparation_profile_digest": _text(preparation.profile_digest),
                    "preparation_configuration_digest": _text(preparation.configuration_digest),
                    "preparation_request_digest": _text(preparation.request_digest),
                    "preparation_target": _text(preparation.requested_target),
                    "preparation_translated_target": _text(preparation.translated_target),
                    "preparation_expected_sha": _text(preparation.expected_sha),
                    "preparation_reused": preparation.reused,
                    "preparation_diagnostic": _text(preparation.diagnostic or "none recorded"),
                    "preparation_metadata_truncated": preparation.metadata_truncated,
                }
            )
            for operation in preparation.observations:
                if operation.stage not in {"prepare", "readiness"}:
                    continue
                prefix = f"preparation_{operation.stage}"
                facts.update(
                    {
                        f"{prefix}_started": operation.started if operation.started is not None else "unknown",
                        f"{prefix}_completed": operation.completed if operation.completed is not None else "unknown",
                        f"{prefix}_exit_code": operation.returncode if operation.returncode is not None else "unknown",
                        f"{prefix}_outcome": _text(operation.outcome),
                        f"{prefix}_fences_intact": operation.fences_intact if operation.fences_intact is not None else "unknown",
                    }
                )
        if receipt.execution_kind == "probe":
            facts.update(
                {
                    "verification_source_digest": _text(receipt.source_digest),
                    "verification_stdout_complete": receipt.stdout_complete if receipt.stdout_complete is not None else "unknown",
                    "verification_stderr_complete": receipt.stderr_complete if receipt.stderr_complete is not None else "unknown",
                    "verification_stdout_truncated": receipt.stdout_truncated,
                    "verification_stderr_truncated": receipt.stderr_truncated,
                    "verification_policy_violation": receipt.policy_violation,
                }
            )
    history = result.ci_review_evidence_history
    if history:
        summary = history[-1]
        facts.update(
            {
                "ci_evidence_collections": len(history),
                "ci_evidence_phase": _text(summary.phase),
                "ci_observation_availability": _text(summary.observation_availability),
                "ci_collection_disposition": _text(summary.collection_disposition),
                "ci_evidence_run_count": len(summary.runs),
                "ci_evidence_omitted_run_count": summary.omitted_run_count,
                "ci_job_log_dispositions": _text(_job_dispositions(summary)),
                "ci_run_dispositions": _text(", ".join(f"{disposition}={count}" for disposition, count in sorted(Counter(run.disposition for run in summary.runs).items())) or "none observed"),
                "ci_omitted_jobs_known_count": sum(run.omitted_job_count for run in summary.runs if run.omitted_job_count is not None),
                "ci_omitted_job_count_unknown": any(run.omitted_job_count is None for run in summary.runs),
                "ci_run_diagnostics": _text("; ".join(f"{run.run_id}: {run.diagnostic}" for run in summary.runs if run.diagnostic) or "none recorded"),
            }
        )
    return facts


def verification_audit_fields(result: AdversarialValidationResult) -> dict[str, object]:
    """Retain the already-sanitized typed metadata, never source or output."""
    fields: dict[str, object] = {}
    if result.verification_execution is not None:
        fields["verification_execution"] = asdict(result.verification_execution)
    if result.ci_review_evidence_history:
        fields["ci_review_evidence_history"] = [asdict(summary) for summary in result.ci_review_evidence_history]
    return fields
