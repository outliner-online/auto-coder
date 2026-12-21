"""Persistent, PR-scoped adversarial reviewer session associations."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import ClassVar, List, Optional

COVERAGE_QUESTION_SOURCE = "ordinary requirement coverage"
COVERAGE_QUESTION_LIMIT = "The ordinary review left this question unanswered."
INCOMPLETE_OBSERVATION_OUTCOMES = frozenset({"PARTIAL", "UNINSPECTED", "UNDECIDED"})


@dataclass
class RequirementObservation:
    """Accepted, observation-sized review evidence owned by the controller."""

    observation_id: str = ""
    owner_concern_id: str = ""
    requirement_id: str = ""
    requirement_text: str = ""
    scope: str = ""
    scope_anchor: str = ""
    scope_description: str = ""
    expected_correction_outcome: str = ""
    outcome: str = "UNINSPECTED"
    evidence: str = ""
    evidence_source: str = ""
    evidence_outcome: str = ""
    evidence_origin_id: str = ""
    remaining_question: str = ""
    limiting_condition: str = ""
    observed_head_sha: str = ""
    observed_base_sha: str = ""
    validation_snapshot: str = ""
    requirement_manifest_identity: str = ""
    provenance: str = ""
    reuses_prior_evidence: bool = False
    carry_forward_basis: str = ""
    assessment_head_sha: str = ""
    assessment_base_sha: str = ""
    assessment_validation_snapshot: str = ""
    assessment_requirement_manifest_identity: str = ""
    assessment_evidence: str = ""
    assessment_evidence_source: str = ""
    targeted_verification_status: str = ""
    targeted_verification_detail: str = ""
    targeted_verification_next_step: str = ""
    targeted_verification_dispatched: bool = False
    source_finding_digest: str = ""  # Controller-only provenance for a finding reference.

    @property
    def is_coverage_question(self) -> bool:
        return not self.owner_concern_id and self.evidence_source == COVERAGE_QUESTION_SOURCE and self.limiting_condition == COVERAGE_QUESTION_LIMIT


@dataclass
class TestOracleGap:
    """Persisted material gap in regression protection for an Issue requirement."""

    __test__: ClassVar[bool] = False

    gap_id: str = ""
    correction_identity: str = ""
    correction_scope_fingerprint: str = ""
    correction_context_fingerprint: str = ""
    requirement_id: str = ""
    requirement_text: str = ""
    authoritative_boundary: str = ""
    invariant: str = ""
    plausible_incorrect_implementation: str = ""
    why_tests_still_pass: str = ""
    material_consequence: str = ""
    focused_regression_scenario: str = ""
    anchor_path: str = ""
    anchor_line: Optional[int] = None
    anchor_side: str = "RIGHT"
    anchor_start_line: Optional[int] = None
    discovery_phase: str = "INITIAL"
    rereview_exception_reason: str = "NONE"
    rereview_exception_evidence: str = ""
    status: str = "OPEN"
    resolution_evidence: str = ""
    resolution_head_sha: str = ""
    historical_resolution_head_sha: str = ""
    historical_resolution_evidence: str = ""
    original_native_finding_id: Optional[int] = None


@dataclass
class RecoveredFileEvidence:
    """Versioned provenance for an independently resolved changed file."""

    path: str = ""
    source: str = ""
    status: str = "RECOVERED"
    evidence: str = ""
    requirement_ids: List[str] = field(default_factory=list)
    identity_version: int = 0
    change_identity: str = ""
    requirement_manifest_identity: str = ""
    origin_head_sha: str = ""
    origin_validation_snapshot: str = ""
    scope_basis_identity: str = ""
    last_consumed_head_sha: str = ""
    disposition: str = "FRESH"
    previous_origin_head_sha: str = ""
    previous_origin_validation_snapshot: str = ""
    transition_reason: str = ""


@dataclass
class ReviewerSession:
    repository: str = ""
    pr_number: int = 0
    backend_name: str = ""
    backend_type: str = ""
    model_name: str = ""
    session_id: str = ""
    last_head_sha: str = ""
    test_oracle_gaps: List[TestOracleGap] = field(default_factory=list)
    evidence_head_sha: str = ""
    recovered_file_evidence: List[RecoveredFileEvidence] = field(default_factory=list)
    evidence_validation_snapshot: str = ""
    requirement_observations: List[RequirementObservation] = field(default_factory=list)
    adopted_specification_id: str = ""


class ReviewerSessionRegistry:
    """Store reviewer sessions independently from global implementation sessions."""

    _lock = threading.RLock()

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or Path.home() / ".auto-coder" / "reviewer_sessions.json"

    @staticmethod
    def _key(repository: str, pr_number: int, backend_name: str, backend_type: str, model_name: str) -> str:
        return json.dumps([repository, pr_number, backend_name, backend_type, model_name], separators=(",", ":"))

    def _load(self) -> dict[str, dict[str, object]]:
        if not self.path.exists():
            return {}
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def get(self, repository: str, pr_number: int, backend_name: str, backend_type: str, model_name: str) -> Optional[ReviewerSession]:
        with self._lock:
            raw = self._load().get(self._key(repository, pr_number, backend_name, backend_type, model_name))
            if not isinstance(raw, dict):
                return None
            try:
                stored_pr_number = raw["pr_number"]
                if not isinstance(stored_pr_number, int):
                    return None
                raw_gaps = raw.get("test_oracle_gaps", [])
                if not isinstance(raw_gaps, list):
                    return None
                gaps: List[TestOracleGap] = []
                for raw_gap in raw_gaps:
                    if not isinstance(raw_gap, dict):
                        return None
                    gaps.append(TestOracleGap(**raw_gap))
                raw_evidence = raw.get("recovered_file_evidence", [])
                if not isinstance(raw_evidence, list):
                    return None
                recovered_evidence: List[RecoveredFileEvidence] = []
                for raw_entry in raw_evidence:
                    if not isinstance(raw_entry, dict):
                        return None
                    recovered_evidence.append(RecoveredFileEvidence(**raw_entry))
                raw_observations = raw.get("requirement_observations", [])
                if not isinstance(raw_observations, list):
                    return None
                observations: List[RequirementObservation] = []
                for raw_observation in raw_observations:
                    if not isinstance(raw_observation, dict):
                        return None
                    observations.append(RequirementObservation(**raw_observation))
                return ReviewerSession(
                    repository=str(raw["repository"]),
                    pr_number=stored_pr_number,
                    backend_name=str(raw["backend_name"]),
                    backend_type=str(raw["backend_type"]),
                    model_name=str(raw["model_name"]),
                    session_id=str(raw["session_id"]),
                    last_head_sha=str(raw["last_head_sha"]),
                    test_oracle_gaps=gaps,
                    evidence_head_sha=str(raw.get("evidence_head_sha", "")),
                    evidence_validation_snapshot=str(raw.get("evidence_validation_snapshot", "")),
                    recovered_file_evidence=recovered_evidence,
                    requirement_observations=observations,
                    adopted_specification_id=str(raw.get("adopted_specification_id", "")),
                )
            except (KeyError, TypeError, ValueError):
                return None

    def sessions_for_pr(self, repository: str, pr_number: int) -> List[ReviewerSession]:
        """Return every persisted reviewer session for a PR, across backends."""
        with self._lock:
            sessions: List[ReviewerSession] = []
            for key in self._load():
                try:
                    stored_repository, stored_pr_number, backend_name, backend_type, model_name = json.loads(key)
                except (ValueError, json.JSONDecodeError):
                    continue
                if stored_repository != repository or stored_pr_number != pr_number:
                    continue
                session = self.get(repository, pr_number, backend_name, backend_type, model_name)
                if session is not None:
                    sessions.append(session)
            return sessions

    def save(self, session: ReviewerSession) -> None:
        if not session.session_id and not session.requirement_observations and not session.test_oracle_gaps and not session.recovered_file_evidence:
            return
        with self._lock:
            data = self._load()
            key = self._key(session.repository, session.pr_number, session.backend_name, session.backend_type, session.model_name)
            previous = self.get(session.repository, session.pr_number, session.backend_name, session.backend_type, session.model_name)
            record = asdict(session)
            observations = []
            seen = set()
            for observation in (previous.requirement_observations if previous else []) + session.requirement_observations:
                item = asdict(observation)
                identity = tuple((name, value) for name, value in item.items() if name != "provenance")
                if identity not in seen:
                    seen.add(identity)
                    observations.append(item)
            record["requirement_observations"] = observations
            data[key] = record
            self._write(data)

    def _write(self, data: dict[str, dict[str, object]]) -> None:
        """Atomically replace retained state while the registry lock is held."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f"{self.path.suffix}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(temporary, self.path)

    def invalidate_transport_for_pr(self, repository: str, pr_number: int) -> None:
        """Require fresh reviewer conversations without discarding accepted evidence.

        Clear saved transport identities for this PR after discarding an edited
        workspace. Each new conversation must start from the admitted revision.
        Retained lifecycle facts and accepted findings remain available.
        """
        with self._lock:
            data = self._load()
            changed = False
            for raw in data.values():
                if isinstance(raw, dict) and raw.get("repository") == repository and raw.get("pr_number") == pr_number and raw.get("session_id"):
                    raw["session_id"] = ""
                    changed = True
            if changed:
                self._write(data)

    def remove_pr(self, repository: str, pr_number: int) -> None:
        with self._lock:
            data = self._load()
            retained = {key: value for key, value in data.items() if not (isinstance(value, dict) and value.get("repository") == repository and value.get("pr_number") == pr_number)}
            if retained == data:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(retained, indent=2, sort_keys=True), encoding="utf-8")
