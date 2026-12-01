"""Stable CI correction identity and bounded diagnostics from final admission."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass

from .ci_observation import CheckObservation, CIConclusion, WorkflowObservation
from .ci_repair_authority import CIRepairAuthority, ci_fact_identity

_MAX_DIAGNOSTIC_FACTS = 64
_MAX_DISPLAY_LENGTH = 256


@dataclass(frozen=True)
class CIRepairFeedback:
    logical_identity: str
    evidence_json: str


@dataclass(frozen=True)
class _DiagnosticFact:
    identity: str
    conclusion: str
    repair_trigger: bool
    display_name: str
    workflow_path: str
    repair_reason: str
    run_id: str | None
    attempt: int | None
    job_id: int | None


def build_ci_repair_feedback(authority: CIRepairAuthority) -> CIRepairFeedback:
    """Keep retry identity independent of read cycles and presentation changes."""
    snapshot = authority.snapshot
    failure_identities = sorted(set(authority.failure_identities))
    if not authority.allowed or snapshot is None or not failure_identities:
        raise ValueError("CI feedback requires admitted current failure evidence")
    subject = snapshot.subject
    if authority.head_sha != subject.head_sha:
        raise ValueError("CI feedback does not match the admitted head")
    identity_material = {
        "api_origin": subject.api_origin,
        "repository": subject.repository,
        "pr_number": subject.pr_number,
        "head_sha": subject.head_sha,
        "failure_identities": failure_identities,
    }
    fingerprint = hashlib.sha256(json.dumps(identity_material, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    failures = frozenset(failure_identities)
    diagnostic_facts = sorted(
        (
            _DiagnosticFact(
                identity=ci_fact_identity(fact),
                conclusion=fact.conclusion.value,
                repair_trigger=ci_fact_identity(fact) in failures,
                display_name=fact.display_name[:_MAX_DISPLAY_LENGTH],
                workflow_path=fact.workflow_path[:_MAX_DISPLAY_LENGTH] if isinstance(fact, WorkflowObservation) else "",
                repair_reason=f"GitHub job exceeded maximum execution time ({fact.job_timeout_seconds} seconds)" if isinstance(fact, CheckObservation) and fact.job_timeout_seconds is not None else "",
                run_id=fact.execution.run_id,
                attempt=fact.execution.attempt,
                job_id=fact.timeout_job_id if isinstance(fact, CheckObservation) else None,
            )
            for fact in authority.current_facts
            if fact.conclusion in {CIConclusion.FAILURE, CIConclusion.TIMED_OUT, CIConclusion.CANCELLED}
        ),
        key=lambda fact: (not fact.repair_trigger, fact.identity),
    )
    evidence = {
        **identity_material,
        "facts": [asdict(fact) for fact in diagnostic_facts[:_MAX_DIAGNOSTIC_FACTS]],
        "omitted_diagnostic_fact_count": max(0, len(diagnostic_facts) - _MAX_DIAGNOSTIC_FACTS),
    }
    return CIRepairFeedback(logical_identity=f"ci-repair:{fingerprint}", evidence_json=json.dumps(evidence, sort_keys=True, indent=2))
