"""Durable, non-normative Objective evidence for Issue reviews."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

from .adopted_specification_section import issue_author_text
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


class ObjectiveSubmissionUnavailable(ValueError):
    """Review must wait for attributable member evidence."""


@dataclass(frozen=True)
class SubmittedIssueText:
    repository: str
    issue_number: int
    native_issue_id: int
    source_identity: str
    title: str
    body: str

    def matches(self, repository: str, issue_number: int, native_issue_id: int, source_identity: str, objective: str) -> bool:
        return (
            (self.repository, self.issue_number, self.native_issue_id, self.source_identity) == (repository, issue_number, native_issue_id, source_identity)
            and isinstance(self.title, str)
            and bool(self.title.strip())
            and isinstance(self.body, str)
            and extract_objective(self.body) == ObjectiveExtraction("PRESENT", objective)
        )


def submission_source_identity(snapshot: dict[str, object], submission_identity: str) -> str:
    """Bind an attributable submission to the identified GitHub revision."""
    issue_id = snapshot.get("id")
    updated_at = snapshot.get("updated_at")
    if not submission_identity.strip() or issue_id is None or not isinstance(updated_at, str) or not updated_at:
        raise ValueError("Attributable Objective submission requires an identity, Issue id, and updated_at revision")
    return f"{submission_identity}:issue-id={issue_id}:updated-at={updated_at}"


def submitted_native_issue_id(source_identity: str) -> int | None:
    """Read the GitHub issue ID from an attributable submission with a native revision."""
    _, marker, revision = source_identity.rpartition(":issue-id=")
    if not marker:
        return None
    match = re.fullmatch(r"([1-9][0-9]*):(?:updated-at|revision)=.+", revision)
    if not match:
        raise ValueError("Malformed native Issue identity in the confirmed Objective submission")
    return int(match[1])


def extract_objective(body: str) -> ObjectiveExtraction:
    """Structurally extract an Objective without interpreting its prose."""
    lines = issue_author_text(body).replace("\r\n", "\n").split("\n")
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


@dataclass(frozen=True)
class ObjectiveScopeSelection:
    """Explicit owner-selected text and revision from authenticated intake."""

    issue_number: int = 0
    issue_id: int = 0
    request_id: str = ""
    revision: str = ""
    objective: str = ""
    owner_identity: str = ""
    comment_id: int = 0
    comment_created_at: str = ""
    preflight_identity: str = ""
    title: str | None = None
    body: str | None = None


@dataclass(frozen=True)
class ObjectiveScopeReceipt:
    request_id: str = ""
    preflight_identity: str = ""
    status: str = "pending"
    previous_text: Optional[str] = None
    selected_text: str = ""
    selected_revision: str = ""
    scope_identity: str = ""
    assessment: str = ""
    expires_at: float = 0.0


def _scope_fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _scope_receipt(record: dict) -> ObjectiveScopeReceipt:
    return ObjectiveScopeReceipt(
        request_id=record["request_id"],
        preflight_identity=record["preflight_identity"],
        status=record["status"],
        previous_text=record["previous_text"],
        selected_text=record["objective"],
        selected_revision=record["revision"],
        scope_identity=record["scope_identity"],
        assessment=record["assessment"],
        expires_at=record["expires_at"],
    )


def _superseded_submission(saved: dict, source_identity: str, text: str) -> bool:
    previous = saved.get("predecessor")
    while isinstance(previous, dict):
        if source_identity in previous.get("submission_sources", []):
            if previous.get("original_text") != text:
                raise ObjectiveEvidenceConflict("A prior submission identity cannot select different text")
            return True
        previous = previous.get("predecessor")
    return False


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
                source_body = issue_author_text(current_body)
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

    def capture_submission(self, issue_number: int, submitted_body: str, source_identity: str, *, title: str | None = None) -> ObjectiveAnchor:
        """Persist an explicit, attributable submission before drafting starts.

        Replaying the same submission is idempotent.  A different attributable
        source may corroborate the exact text, but conflicting text is retained
        as pending owner input rather than silently replacing the anchor.
        """
        if not source_identity.strip():
            raise ValueError("Objective submission source identity is required")
        submitted_body = issue_author_text(submitted_body)
        submitted = extract_objective(submitted_body)
        if submitted.status != "PRESENT" or submitted.text is None:
            raise ValueError("A submitted Issue requires exactly one non-empty Objective")
        native_id = submitted_native_issue_id(source_identity) if title is not None else None
        key = str(issue_number)
        with self._locked():
            state = self._read()
            raw = state.get(key)
            if raw is not None and not isinstance(raw, dict):
                raise ValueError(f"Invalid individual-review history for Issue #{issue_number}")
            record = raw if isinstance(raw, dict) else {}
            sources_text = record.get("submitted_issue_text", {})
            if not isinstance(sources_text, dict):
                raise ValueError(f"Invalid original Issue text history for Issue #{issue_number}")
            if title is not None and source_identity in sources_text:
                existing = sources_text[source_identity]
                if (existing["title"], existing["body"]) != (title, submitted_body):
                    raise ObjectiveEvidenceConflict(f"Submission text changed for Issue #{issue_number}")
            saved = record.get("objective_anchor")
            new_source = saved is None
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
            elif not isinstance(saved, dict):
                raise ValueError(f"Invalid Objective anchor for Issue #{issue_number}")
            else:
                original = saved.get("original_text")
                if original != submitted.text and not _superseded_submission(saved, source_identity, submitted.text):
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
                if original == submitted.text:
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
                        new_source = True
            if new_source and title is not None and native_id is not None:
                sources_text[source_identity] = asdict(SubmittedIssueText(self.repository, issue_number, native_id, source_identity, title, submitted_body))
                record["submitted_issue_text"] = sources_text
            if new_source:
                record["objective_anchor"] = saved
                state[key] = record
                self._write(state)
        return self.capture(issue_number, submitted_body, source_identity)

    def submitted_text(self, issue_number: int, source_identity: str) -> SubmittedIssueText | None:
        with self._locked():
            record = self._read().get(str(issue_number), {})
            if isinstance(record, dict):
                sources = record.get("submitted_issue_text", {})
                raw = sources.get(source_identity) if isinstance(sources, dict) else None
                if isinstance(raw, dict):
                    try:
                        return SubmittedIssueText(**raw)
                    except TypeError:
                        return None
        return None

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
            pending = raw.get("objective_submission_pending", [])
            if not isinstance(pending, list):
                raise ValueError("Invalid pending Objective scope decisions")
            if any(isinstance(item, str) and item.startswith("scope-request:") for item in pending):
                raise ObjectiveEvidenceConflict("An explicitly requested Objective scope decision is pending")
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

    def prepare_scope_decision(self, selected: ObjectiveScopeSelection, now: float) -> ObjectiveScopeReceipt:
        """Assess an explicitly requested scope decision; never approve text here.

        This is a fresh comparison with the durable anchor/conflicting sources,
        not a timestamp-derived claim that an Issue edit passed preflight.
        """
        key = str(selected.issue_number)
        with self._locked():
            state = self._read()
            raw = state.get(key, {})
            if not isinstance(raw, dict):
                raise ValueError("Invalid Objective history")
            requests = raw.setdefault("objective_scope_preflights", {})
            if not isinstance(requests, dict):
                raise ValueError("Invalid Objective preflight history")
            selection = asdict(selected)
            existing = requests.get(selected.request_id)
            if existing is not None:
                fields = ("issue_number", "issue_id", "request_id", "revision", "objective", "owner_identity")
                if not isinstance(existing, dict) or any(existing.get(field) != selection[field] for field in fields):
                    raise ObjectiveEvidenceConflict("A scope request identity cannot select another revision or owner")
                current = raw.get("objective_anchor")
                if existing.get("status") == "accepted":
                    if not isinstance(current, dict) or current.get("decision_identity") != existing.get("decision_identity"):
                        raise ObjectiveEvidenceConflict("This scope request was superseded; use a new request identity")
                elif _scope_fingerprint(current) != existing.get("predecessor_fingerprint"):
                    raise ObjectiveEvidenceConflict("Objective predecessor changed; request a fresh preflight")
                return _scope_receipt(existing)
            requested_at = datetime.fromisoformat(selected.comment_created_at).timestamp()
            if abs(now - requested_at) > 1800:
                raise ObjectiveEvidenceConflict("Request a fresh Objective scope preflight")
            previous = raw.get("objective_anchor")
            if previous is not None:
                if not isinstance(previous, dict) or previous.get("policy") != OBJECTIVE_EVIDENCE_POLICY or previous.get("repository") != self.repository or previous.get("issue_number") != selected.issue_number:
                    raise ValueError("Invalid Objective predecessor")
            previous_text = previous.get("original_text") if isinstance(previous, dict) else None
            if previous_text is not None and not isinstance(previous_text, str):
                raise ValueError("Invalid Objective predecessor text")
            assessment = "confirm_original" if previous_text == selected.objective else "replace_scope" if previous_text is not None else "confirm_missing_original"
            preflight = {
                **selection,
                "selection": selection,
                "repository": self.repository,
                "previous_text": previous_text,
                "predecessor_fingerprint": _scope_fingerprint(previous),
                "preflight_identity": "objective-preflight:" + uuid.uuid4().hex,
                "scope_identity": "objective-scope:" + uuid.uuid4().hex,
                "assessment": assessment,
                "assessed_at": now,
                "status": "pending",
                "expires_at": requested_at + 1800,
            }
            requests[selected.request_id] = preflight
            raw["objective_submission_pending"] = list(dict.fromkeys([*raw.get("objective_submission_pending", []), f"scope-request:{selected.request_id}"]))
            state[key] = raw
            self._write(state)
            return _scope_receipt(preflight)

    def confirm_scope_decision(self, selected: ObjectiveScopeSelection, now: float) -> ObjectiveScopeReceipt:
        """Consume the matching preflight and a separate, later owner decision atomically."""
        key = str(selected.issue_number)
        with self._locked():
            state = self._read()
            raw = state.get(key)
            if not isinstance(raw, dict):
                raise ObjectiveEvidenceConflict("An Objective scope preflight must be requested first")
            requests = raw.get("objective_scope_preflights")
            preflight = requests.get(selected.request_id) if isinstance(requests, dict) else None
            if not isinstance(preflight, dict):
                raise ObjectiveEvidenceConflict("An Objective scope preflight must be requested first")
            for field in ("issue_number", "issue_id", "revision", "objective", "owner_identity"):
                if preflight.get(field) != getattr(selected, field):
                    raise ObjectiveEvidenceConflict("Owner decision does not match the preflight's exact selected revision")
            if selected.preflight_identity != preflight["preflight_identity"]:
                raise ObjectiveEvidenceConflict("Owner confirmation must identify the actual completed scope preflight")
            decision_identity = f"github-issue-comment:{selected.comment_id}:{selected.owner_identity}"
            previous = raw.get("objective_anchor")
            if preflight.get("status") == "accepted":
                if preflight.get("decision_identity") != decision_identity or not isinstance(previous, dict) or previous.get("decision_identity") != decision_identity:
                    raise ObjectiveEvidenceConflict("A consumed or stale scope decision cannot rewrite the current anchor")
                return _scope_receipt(preflight)
            if now > preflight["expires_at"]:
                raise ObjectiveEvidenceConflict("Objective scope preflight expired; request a fresh preflight")
            if selected.comment_id == preflight["comment_id"] or selected.comment_created_at < preflight["comment_created_at"]:
                raise ObjectiveEvidenceConflict("Owner confirmation must follow the fresh scope preflight request")
            if _scope_fingerprint(previous) != preflight["predecessor_fingerprint"]:
                raise ObjectiveEvidenceConflict("Objective predecessor changed; request a fresh preflight")
            source = f"{decision_identity}:issue-id={selected.issue_id}:revision={selected.revision}"
            confirmed = {
                "repository": self.repository,
                "issue_number": selected.issue_number,
                "state": "ANCHORED",
                "original_text": selected.objective,
                "source_identity": source,
                "policy": OBJECTIVE_EVIDENCE_POLICY,
                "submission_sources": [source],
                "scope_identity": preflight["scope_identity"],
                "decision_identity": decision_identity,
                "preflight_identity": preflight["preflight_identity"],
                "predecessor": previous,
                "selected_revision": selected.revision,
            }
            original = preflight["selection"]
            if isinstance(original.get("title"), str) and isinstance(original.get("body"), str):
                raw.setdefault("submitted_issue_text", {})[source] = asdict(SubmittedIssueText(self.repository, selected.issue_number, selected.issue_id, source, original["title"], original["body"]))
            raw["objective_anchor"] = confirmed
            raw["objective_submission_pending"] = []
            preflight["status"] = "accepted"
            preflight["decision_identity"] = decision_identity
            state[key] = raw
            self._write(state)
            return _scope_receipt(preflight)


def objective_evidence_json(anchor: ObjectiveAnchor) -> str:
    return json.dumps(asdict(anchor), ensure_ascii=False, sort_keys=True, indent=2)
