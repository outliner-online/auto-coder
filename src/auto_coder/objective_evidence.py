"""Durable, non-normative Objective evidence for Issue reviews."""

from __future__ import annotations

import json
import os
import re
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterator, Optional

from .runtime_locks import ensure_lock_directory, lock_path

OBJECTIVE_EVIDENCE_POLICY = "objective-anchor-v1"


@dataclass(frozen=True)
class ObjectiveExtraction:
    status: str
    text: Optional[str] = None


@dataclass(frozen=True)
class ObjectiveAnchor:
    issue_number: int
    state: str
    original_text: Optional[str]
    source_identity: str
    current: ObjectiveExtraction


class ObjectiveEvidenceConflict(ValueError):
    """Two attributable submissions disagree about one work identity."""


def submission_source_identity(snapshot: dict[str, object], submission_identity: str) -> str:
    """Bind an attributable submission to the identified GitHub revision."""
    issue_id = snapshot.get("id")
    updated_at = snapshot.get("updated_at")
    if not submission_identity.strip() or issue_id is None or not isinstance(updated_at, str) or not updated_at:
        raise ValueError("Attributable Objective submission requires an identity, Issue id, and updated_at revision")
    return f"{submission_identity}:issue-id={issue_id}:updated-at={updated_at}"


def extract_objective(body: str) -> ObjectiveExtraction:
    """Structurally extract an Objective without interpreting its prose."""
    lines = body.replace("\r\n", "\n").split("\n")
    sections: list[str] = []
    current: Optional[list[str]] = None
    fence: Optional[str] = None
    for line in lines:
        fence_match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence_match:
            marker = fence_match.group(1)
            if fence is None:
                fence = marker[0]
            elif marker[0] == fence:
                fence = None
            if current is not None:
                current.append(line)
            continue
        if fence is not None:
            if current is not None:
                current.append(line)
            continue
        if re.fullmatch(r"## Objective[ \t]*", line):
            if current is not None:
                sections.append("\n".join(current).strip())
            current = []
            continue
        if current is not None and re.match(r"^#{1,2}(?:[ \t]+|$)", line):
            sections.append("\n".join(current).strip())
            current = None
            continue
        if current is not None:
            current.append(line)
    if current is not None:
        sections.append("\n".join(current).strip())
    if not sections:
        return ObjectiveExtraction("ABSENT")
    if len(sections) != 1 or not sections[0]:
        return ObjectiveExtraction("INVALID")
    return ObjectiveExtraction("PRESENT", sections[0])


class ObjectiveAnchorStore:
    """Atomic repository-scoped anchors shared by every review path."""

    def __init__(self, repository: str, path: Optional[Path] = None) -> None:
        root = Path(os.environ.get("AUTO_CODER_SPECIFICATION_VALIDATION_ROOT", Path.home() / ".auto-coder"))
        self.path = path or root / repository / "individual_review_history.json"
        self.repository = repository

    @contextmanager
    def _locked(self) -> Iterator[None]:
        import fcntl

        runtime_path = lock_path(self.repository, self.path, "individual-review-history")
        ensure_lock_directory(runtime_path)
        with runtime_path.open("a", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def _read(self) -> dict[str, object]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(value, dict):
            raise ValueError("Invalid individual-review history root")
        return value

    def _write(self, state: dict[str, object]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f".tmp-{os.getpid()}-{threading.get_ident()}")
        temporary.write_text(json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.path)

    def capture(self, issue_number: int, current_body: str, source_identity: str) -> ObjectiveAnchor:
        """Capture once, migrating an existing first-valid baseline when present."""
        current = extract_objective(current_body)
        key = str(issue_number)
        with self._locked():
            state = self._read()
            raw = state.get(key)
            if raw is not None and not isinstance(raw, dict):
                raise ValueError(f"Invalid individual-review history for Issue #{issue_number}")
            record = raw if isinstance(raw, dict) else {}
            saved = record.get("objective_anchor")
            if saved is None:
                baseline = record.get("baseline")
                source_body = current_body
                effective_source = source_identity
                if baseline is not None:
                    if not isinstance(baseline, str):
                        raise ValueError(f"Invalid individual-review baseline for Issue #{issue_number}")
                    try:
                        baseline_payload = json.loads(baseline)
                    except (json.JSONDecodeError, TypeError) as exc:
                        raise ValueError(f"Unreadable individual-review baseline for Issue #{issue_number}") from exc
                    if not isinstance(baseline_payload, dict) or not isinstance(baseline_payload.get("body"), str):
                        raise ValueError(f"Unreadable individual-review baseline for Issue #{issue_number}")
                    source_body = baseline_payload["body"]
                    effective_source = "individual-first-valid-baseline:v1"
                extracted = extract_objective(source_body)
                if extracted.status == "INVALID":
                    raise ValueError(f"Invalid Objective evidence for Issue #{issue_number}")
                saved = {
                    "repository": self.repository,
                    "issue_number": issue_number,
                    "state": "ANCHORED" if extracted.status == "PRESENT" else "UNANCHORED",
                    "original_text": extracted.text,
                    "source_identity": effective_source,
                    "policy": OBJECTIVE_EVIDENCE_POLICY,
                }
                record["objective_anchor"] = saved
                state[key] = record
                self._write(state)
            if not isinstance(saved, dict) or saved.get("state") not in {"ANCHORED", "UNANCHORED"} or saved.get("policy") != OBJECTIVE_EVIDENCE_POLICY:
                raise ValueError(f"Invalid Objective anchor for Issue #{issue_number}")
            conflicts = saved.get("conflicting_submissions", [])
            if not isinstance(conflicts, list):
                raise ValueError(f"Invalid Objective submission conflicts for Issue #{issue_number}")
            if conflicts:
                raise ObjectiveEvidenceConflict(f"Objective sources conflict for Issue #{issue_number}; owner confirmation of the exact text is required")
            original = saved.get("original_text")
            if (saved["state"] == "ANCHORED" and not isinstance(original, str)) or (saved["state"] == "UNANCHORED" and original is not None):
                raise ValueError(f"Invalid Objective anchor for Issue #{issue_number}")
            source = saved.get("source_identity")
            if not isinstance(source, str) or not source:
                raise ValueError(f"Invalid Objective anchor source for Issue #{issue_number}")
            return ObjectiveAnchor(issue_number, str(saved["state"]), original, source, current)

    def capture_submission(self, issue_number: int, submitted_body: str, source_identity: str) -> ObjectiveAnchor:
        """Persist an explicit, attributable submission before drafting starts.

        Replaying the same submission is idempotent.  A different attributable
        source may corroborate the exact text, but conflicting text is retained
        as pending owner input rather than silently replacing the anchor.
        """
        if not source_identity.strip():
            raise ValueError("Objective submission source identity is required")
        submitted = extract_objective(submitted_body)
        if submitted.status != "PRESENT" or submitted.text is None:
            raise ValueError("A submitted Issue requires exactly one non-empty Objective")
        key = str(issue_number)
        with self._locked():
            state = self._read()
            raw = state.get(key)
            if raw is not None and not isinstance(raw, dict):
                raise ValueError(f"Invalid individual-review history for Issue #{issue_number}")
            record = raw if isinstance(raw, dict) else {}
            saved = record.get("objective_anchor")
            if saved is None:
                saved = {
                    "repository": self.repository,
                    "issue_number": issue_number,
                    "state": "ANCHORED",
                    "original_text": submitted.text,
                    "source_identity": source_identity,
                    "policy": OBJECTIVE_EVIDENCE_POLICY,
                    "submission_sources": [source_identity],
                }
                record["objective_anchor"] = saved
                state[key] = record
                self._write(state)
            elif not isinstance(saved, dict):
                raise ValueError(f"Invalid Objective anchor for Issue #{issue_number}")
            else:
                original = saved.get("original_text")
                if original != submitted.text:
                    conflicts = saved.setdefault("conflicting_submissions", [])
                    if not isinstance(conflicts, list):
                        raise ValueError(f"Invalid Objective submission conflicts for Issue #{issue_number}")
                    conflict = {"text": submitted.text, "source_identity": source_identity}
                    if conflict not in conflicts:
                        conflicts.append(conflict)
                        record["objective_anchor"] = saved
                        state[key] = record
                        self._write(state)
                    raise ObjectiveEvidenceConflict(f"Objective sources conflict for Issue #{issue_number}; owner confirmation of the exact text is required")
                sources = saved.get("submission_sources")
                if sources is None:
                    prior_source = saved.get("source_identity")
                    observations = saved.setdefault("observation_sources", [])
                    if not isinstance(observations, list):
                        raise ValueError(f"Invalid Objective observation sources for Issue #{issue_number}")
                    if isinstance(prior_source, str) and prior_source not in observations:
                        observations.append(prior_source)
                    sources = []
                    saved["submission_sources"] = sources
                    saved["source_identity"] = source_identity
                elif not isinstance(sources, list):
                    raise ValueError(f"Invalid Objective submission sources for Issue #{issue_number}")
                if source_identity not in sources:
                    sources.append(source_identity)
                    record["objective_anchor"] = saved
                    state[key] = record
                    self._write(state)
        return self.capture(issue_number, submitted_body, source_identity)

    def mark_submission_pending(self, issue_number: int, source_identity: str) -> None:
        """Record that readiness intake occurred without asserting owner approval."""
        if not source_identity.strip():
            raise ValueError("Objective pending source identity is required")
        key = str(issue_number)
        with self._locked():
            state = self._read()
            raw = state.get(key)
            if raw is not None and not isinstance(raw, dict):
                raise ValueError(f"Invalid individual-review history for Issue #{issue_number}")
            record = raw if isinstance(raw, dict) else {}
            pending = record.setdefault("objective_submission_pending", [])
            if not isinstance(pending, list):
                raise ValueError(f"Invalid pending Objective submissions for Issue #{issue_number}")
            if source_identity not in pending:
                pending.append(source_identity)
                state[key] = record
                self._write(state)

    def has_pending_submission(self, issue_number: int) -> bool:
        """Return whether readiness intake requires attributable confirmation."""
        with self._locked():
            raw = self._read().get(str(issue_number))
            if not isinstance(raw, dict):
                return False
            pending = raw.get("objective_submission_pending")
            if pending is None:
                return False
            if not isinstance(pending, list):
                raise ValueError(f"Invalid pending Objective submissions for Issue #{issue_number}")
            return bool(pending)

    def require_confirmed_submission(self, issue_number: int, current_body: str) -> ObjectiveAnchor:
        """Return submission evidence without adopting the mutable current body."""
        current = extract_objective(current_body)
        with self._locked():
            raw = self._read().get(str(issue_number))
            if not isinstance(raw, dict):
                raise ValueError(f"Confirmed Objective submission is unavailable for Issue #{issue_number}")
            saved = raw.get("objective_anchor")
            if not isinstance(saved, dict) or not saved.get("submission_sources"):
                raise ValueError(f"Confirmed Objective submission is unavailable for Issue #{issue_number}")
            conflicts = saved.get("conflicting_submissions", [])
            if not isinstance(conflicts, list):
                raise ValueError(f"Invalid Objective submission conflicts for Issue #{issue_number}")
            if conflicts:
                raise ObjectiveEvidenceConflict(f"Objective sources conflict for Issue #{issue_number}; owner confirmation of the exact text is required")
            original = saved.get("original_text")
            source = saved.get("source_identity")
            if saved.get("state") != "ANCHORED" or not isinstance(original, str) or not isinstance(source, str) or not source:
                raise ValueError(f"Invalid confirmed Objective submission for Issue #{issue_number}")
            return ObjectiveAnchor(issue_number, "ANCHORED", original, source, current)

    def has_confirmed_submission(self, issue_number: int) -> bool:
        """Report whether intake recorded attributable submission evidence."""
        with self._locked():
            raw = self._read().get(str(issue_number))
            if raw is None:
                return False
            if not isinstance(raw, dict):
                raise ValueError(f"Invalid individual-review history for Issue #{issue_number}")
            saved = raw.get("objective_anchor")
            if saved is None:
                return False
            if not isinstance(saved, dict):
                raise ValueError(f"Invalid Objective anchor for Issue #{issue_number}")
            sources = saved.get("submission_sources")
            if sources is None:
                return False
            if not isinstance(sources, list):
                raise ValueError(f"Invalid Objective submission sources for Issue #{issue_number}")
            return bool(sources)

    def confirmed_original_text(self, issue_number: int) -> Optional[str]:
        """Return confirmed text without treating pending conflicts as decisions."""
        with self._locked():
            raw = self._read().get(str(issue_number))
            if not isinstance(raw, dict):
                return None
            saved = raw.get("objective_anchor")
            if not isinstance(saved, dict) or not saved.get("submission_sources"):
                return None
            original = saved.get("original_text")
            if not isinstance(original, str):
                raise ValueError(f"Invalid confirmed Objective submission for Issue #{issue_number}")
            return original

    def is_legacy_migration_eligible(self, issue_number: int) -> bool:
        """Return whether durable pre-intake evidence permits legacy migration."""
        with self._locked():
            raw = self._read().get(str(issue_number))
            if raw is None:
                return False
            if not isinstance(raw, dict):
                raise ValueError(f"Invalid individual-review history for Issue #{issue_number}")
            if "baseline" in raw:
                return True
            saved = raw.get("objective_anchor")
            if saved is None:
                return False
            if not isinstance(saved, dict):
                raise ValueError(f"Invalid Objective anchor for Issue #{issue_number}")
            sources = saved.get("submission_sources")
            if sources is not None and not isinstance(sources, list):
                raise ValueError(f"Invalid Objective submission sources for Issue #{issue_number}")
            return not sources

    def confirm_replacement(
        self,
        issue_number: int,
        submitted_body: str,
        source_identity: str,
        *,
        decision_identity: str,
        preflight_identity: str,
    ) -> ObjectiveAnchor:
        """Record a user-confirmed replacement after a fresh scope preflight."""
        if not decision_identity.strip() or not preflight_identity.strip():
            raise ValueError("Objective replacement requires user decision and fresh preflight identities")
        submitted = extract_objective(submitted_body)
        if submitted.status != "PRESENT" or submitted.text is None:
            raise ValueError("A replacement requires exactly one non-empty Objective")
        key = str(issue_number)
        with self._locked():
            state = self._read()
            raw = state.get(key)
            if not isinstance(raw, dict) or not isinstance(raw.get("objective_anchor"), dict):
                raise ValueError(f"Objective replacement requires an existing confirmed anchor for Issue #{issue_number}")
            replacements = raw.setdefault("objective_replacements", [])
            if not isinstance(replacements, list):
                raise ValueError(f"Invalid Objective replacement history for Issue #{issue_number}")
            for existing in replacements:
                if isinstance(existing, dict) and existing.get("decision_identity") == decision_identity:
                    if existing.get("original_text") != submitted.text or existing.get("source_identity") != source_identity or existing.get("preflight_identity") != preflight_identity:
                        raise ObjectiveEvidenceConflict("A user decision identity cannot authorize two Objective replacements")
                    current = raw["objective_anchor"]
                    if not isinstance(current, dict) or current.get("decision_identity") != decision_identity:
                        raise ObjectiveEvidenceConflict("A stale Objective decision cannot replace the current purpose")
                    raw["objective_anchor"] = existing
                    state[key] = raw
                    self._write(state)
                    break
            else:
                previous = raw["objective_anchor"]
                ancestor = previous
                while isinstance(ancestor, dict):
                    if source_identity in ancestor.get("submission_sources", []):
                        raise ObjectiveEvidenceConflict("A stale Objective submission cannot replace the current purpose")
                    ancestor = ancestor.get("predecessor")
                replacement = {
                    "repository": self.repository,
                    "issue_number": issue_number,
                    "state": "ANCHORED",
                    "original_text": submitted.text,
                    "source_identity": source_identity,
                    "policy": OBJECTIVE_EVIDENCE_POLICY,
                    "decision_identity": decision_identity,
                    "preflight_identity": preflight_identity,
                    "predecessor": previous,
                    "submission_sources": [source_identity],
                }
                replacements.append(replacement)
                raw["objective_anchor"] = replacement
                state[key] = raw
                self._write(state)
        return self.capture(issue_number, submitted_body, source_identity)


def objective_evidence_json(anchor: ObjectiveAnchor) -> str:
    return json.dumps(asdict(anchor), ensure_ascii=False, sort_keys=True, indent=2)
