"""Durable, provider-independent two-tier PR review-cycle model.

Persists the ordinary-review -> independent strong-audit -> ordinary-closure
lifecycle for a repository/PR so audit coverage and finding closure remain
correct across repair commits, retries, restarts, and overlapping
controllers. This module owns no model calls, no GitHub review publication,
no repair dispatch, and no merge mutation: it is a pure transition/authority
boundary that production orchestration and a reviewer-execution adapter
consume through the public API below.

A "round" is identified by repository/PR plus the audited head H, the
reviewed base/provenance commit B, a contract snapshot identity M (the
resolved authoritative Issue Requirements text) and, for the strong tier
only, a strong-policy identity P (route/model/options/protocol version).
Timestamps, quota observations, duplicate wakes, and provider conversation
identifiers never participate in these identities.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

from .runtime_locks import ensure_lock_directory, lock_path

OPEN = "OPEN"
FIXED = "FIXED"
INVALID = "INVALID"
RETIRED = "RETIRED"

DELIVERY_NONE = "NONE"
DELIVERY_PENDING = "PENDING"
DELIVERY_UNKNOWN = "UNKNOWN"
DELIVERY_RETIRED = "RETIRED"

PUBLICATION_PENDING = "PENDING"
PUBLICATION_ACKNOWLEDGED = "ACKNOWLEDGED"

CHECKOUT_CONFIG_READ_FAILURE = "Cannot read checkout-owned PR validation Git configuration"
VERDICT_PASS = "PASS"
VERDICT_FINDINGS = "FINDINGS"

PHASE_ORDINARY_REVIEW = "ORDINARY_REVIEW"
PHASE_STRONG_PENDING = "STRONG_PENDING"
PHASE_STRONG_RUNNING = "STRONG_RUNNING"
PHASE_ORDINARY_CLOSURE = "ORDINARY_CLOSURE"
PHASE_COMPLETE = "COMPLETE"
PHASE_CLOSED = "CLOSED"

EFFECT_STRONG_PUBLICATION = "STRONG_PUBLICATION"
EFFECT_CLOSURE_PUBLICATION = "CLOSURE_PUBLICATION"

CLAIM_STRONG_AUDIT = "STRONG_AUDIT"


def _stable_identity(*parts: str) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


class ReviewCycleError(RuntimeError):
    """Base error for public transition-API rejections."""


class StaleTransitionError(ReviewCycleError):
    """Raised when a caller's expected transition version is no longer current."""


class NotApplicableError(ReviewCycleError):
    """Raised when a transition is attempted outside its authorized precondition."""


class UnknownClaimError(ReviewCycleError):
    """Raised when a result references a claim that is not the active one."""


class ClaimContendedError(ReviewCycleError):
    """Raised when another controller owns the active execution claim."""


@dataclass(frozen=True)
class ContractSnapshot:
    """M: the resolved authoritative Issue identities and their Requirements text."""

    issue_ids: Tuple[str, ...] = field(default_factory=tuple)
    requirements_text: str = ""
    adopted_identity: str = ""
    adopted_context: str = ""

    @property
    def identity(self) -> str:
        parts = ["contract", *sorted(self.issue_ids), self.requirements_text]
        if self.adopted_identity:
            parts.append(self.adopted_identity)
        return _stable_identity(*parts)


@dataclass(frozen=True)
class StrongPolicyIdentity:
    """P: the configured strong route, review-affecting model/options, and protocol version."""

    strong_route: str = ""
    model_options: str = ""
    protocol_version: str = ""

    @property
    def identity(self) -> str:
        return _stable_identity("policy", self.strong_route, self.model_options, self.protocol_version)


@dataclass(frozen=True)
class RoundProvenance:
    """The audited head H and reviewed base/provenance commit B for a round."""

    head_sha: str
    base_sha: str


@dataclass(frozen=True)
class Finding:
    """A durable, model-independent strong-audit finding."""

    finding_id: str
    origin_round_id: str
    requirement_ids: Tuple[str, ...]
    requirement_texts: Tuple[str, ...]
    counterexample: str
    expected_behavior: str
    actual_behavior: str
    evidence: str
    affected_boundary: str
    is_regression_gap: bool = False
    plausible_incorrect_implementation: str = ""
    why_tests_admit_it: str = ""
    material_consequence: str = ""
    focused_regression_scenario: str = ""
    status: str = OPEN
    disposition_evidence: str = ""
    disposition_head_sha: str = ""
    delivery_status: str = DELIVERY_NONE
    correction_scope: Optional[str] = None


@dataclass(frozen=True)
class StrongAuditRound:
    """An accepted strong-audit result bound to its exact H/B/M/P identity."""

    round_id: str
    sequence: int
    head_sha: str
    base_sha: str
    contract_identity: str
    policy_identity: str
    contract_snapshot: ContractSnapshot
    policy: StrongPolicyIdentity
    claim_id: str
    open_epoch: int
    reviewer_provenance: str
    verdict: str
    finding_ids: Tuple[str, ...] = field(default_factory=tuple)
    finding_set_revision: int = 0
    accepted_at: float = 0.0
    publication_status: str = PUBLICATION_PENDING


@dataclass(frozen=True)
class ClosureCertification:
    """An accepted ordinary-closure result for a repair head H2."""

    head_sha: str
    base_sha: str
    contract_identity: str
    policy_identity: str
    references_round_id: str
    finding_set_revision: int
    bounded: bool
    bounded_evidence: str
    accepted_at: float = 0.0
    publication_status: str = PUBLICATION_PENDING
    closure_id: str = ""
    source_identity: str = ""


@dataclass(frozen=True)
class CompletionRecord:
    """The authorized completion of a review cycle for one exact head."""

    head_sha: str
    base_sha: str
    contract_identity: str
    policy_identity: str
    basis: str  # "STRONG_PASS" or "ORDINARY_CLOSURE"
    accepted_at: float = 0.0
    open_epoch: int = 0


@dataclass(frozen=True)
class PendingStrongResult:
    """A complete producer response without acceptance or publication authority."""

    verdict: str
    reviewer_provenance: str
    findings: Tuple[Finding, ...]
    inconclusive_reason: str = ""


@dataclass(frozen=True)
class ActiveClaim:
    """A fenced, in-progress phase claim (currently only the strong audit)."""

    claim_id: str
    phase: str
    head_sha: str
    base_sha: str
    contract_identity: str
    policy_identity: str
    based_on_version: int
    owner_id: str
    open_epoch: int
    claimed_at: float = 0.0
    candidate: Optional[PendingStrongResult] = None


@dataclass(frozen=True)
class SupersededWait:
    """Redacted-safe audit evidence for a consumed strong-audit wait."""

    reason: str
    retry_not_before: float
    superseded_at: float
    superseded_by: str
    superseding_observation: str


@dataclass(frozen=True)
class FindingDisposition:
    """Caller-supplied disposition for one outstanding finding."""

    finding_id: str
    status: str
    evidence: str
    head_sha: str


@dataclass(frozen=True)
class PrReviewCycleSnapshot:
    """A read-only view for production orchestration to decide its next action."""

    repository: str
    pr_number: int
    phase: str
    transition_version: int
    waiting_reason: str
    open_epoch: int
    closed: bool
    ordinary_pass_head_sha: str
    ordinary_pass_base_sha: str
    ordinary_pass_contract_identity: str
    ordinary_pass_opening_token: str
    accepted_strong_round: Optional[StrongAuditRound]
    active_claim: Optional[ActiveClaim]
    findings: Tuple[Finding, ...]
    open_findings: Tuple[Finding, ...]
    finding_set_revision: int
    completion: Optional[CompletionRecord]
    accepted_closure: Optional[ClosureCertification]
    retry_not_before: float
    attempt_error_reason: str
    wait_policy_identity: str
    pending_effect: str
    requires_new_strong_round: bool
    strong_inconclusive: bool = False
    strong_rounds: Tuple[StrongAuditRound, ...] = field(default_factory=tuple)
    closures: Tuple[ClosureCertification, ...] = field(default_factory=tuple)
    wait_history: Tuple[SupersededWait, ...] = field(default_factory=tuple)


def _inconclusive_wait(raw: dict) -> bool:
    if "strong_inconclusive" in raw:
        return raw["strong_inconclusive"] is True
    # Existing #3413 records have only the controller's bounded wait code.
    reason = raw.get("attempt_error_reason")
    if reason in {f"strong reviewer returned INCONCLUSIVE ({code})" for code in ("READ_EVIDENCE", "RUNTIME", "CONTRACT", "OTHER", "UNSPECIFIED")}:
        return True

    # A legacy automatic recheck could replace the wait before even opening
    # the checkout. Only recognize an uninterrupted initial RUNTIME loop
    # ending at that exact pre-dispatch failure. History has no per-entry
    # policy, so only the current wait's policy can fence this deferral.
    if reason != CHECKOUT_CONFIG_READ_FAILURE or raw.get("retry_not_before") != 0 or not raw.get("wait_policy_identity"):
        return False
    if raw.get("open_epoch") != 0 or raw.get("strong_round_sequence") != 0 or any(raw.get(key) for key in ("closed", "active_claim", "pending_strong_result", "completion", "strong_rounds", "findings", "closures", "requires_new_strong_round")):
        return False
    ordinary = raw.get("ordinary_pass")
    if not isinstance(ordinary, dict) or ordinary.get("open_epoch") != 0 or not str(ordinary.get("opening_token", "")).startswith("created:"):
        return False
    history = raw.get("wait_history")
    if not isinstance(history, list) or len(history) < 2:
        return False
    runtime = "strong reviewer returned INCONCLUSIVE (RUNTIME)"
    return all(
        isinstance(item, dict)
        and item.keys() == {"reason", "retry_not_before", "superseded_at", "superseded_by", "superseding_observation"}
        and item.get("superseded_by") == "automatic-due-recheck"
        and item.get("retry_not_before") == 0
        and item.get("reason") == runtime
        and item.get("superseding_observation") == (reason if index == len(history) - 1 else runtime)
        for index, item in enumerate(history)
    )


class PrReviewCycleRepository:
    """Durably persist and fence the two-tier review-cycle lifecycle for one repo."""

    def __init__(self, repo_name: str, storage_path: Optional[Path] = None):
        self.repo_name = repo_name
        self.storage_path = storage_path or Path.home() / ".auto-coder" / repo_name / "pr_review_cycle.json"
        self.lock_path = lock_path(repo_name, self.storage_path, "pr-review-cycle-store")
        self.transition_lock_path = lock_path(repo_name, self.storage_path, "pr-review-cycle-transition")
        self.controller_id = uuid.uuid4().hex

    # -- storage plumbing -------------------------------------------------

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        ensure_lock_directory(self.lock_path)
        with self.lock_path.open("a+", encoding="utf-8") as lock:
            os.chmod(self.lock_path, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def serialized_transition(self) -> Iterator[None]:
        """Fence every accepted transition across overlapping controllers.

        Held for the whole read-validate-write span of a public transition
        call so a duplicate claim, a stale result, or a completion check
        cannot interleave with another controller's accepted transition.
        """
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        ensure_lock_directory(self.transition_lock_path)
        with self.transition_lock_path.open("a+", encoding="utf-8") as lock:
            os.chmod(self.transition_lock_path, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _read(self) -> dict:
        if not self.storage_path.exists():
            return {"prs": {}}
        with self.storage_path.open(encoding="utf-8") as stream:
            state = json.load(stream)
        if not isinstance(state, dict) or not isinstance(state.get("prs"), dict):
            raise RuntimeError("PR review-cycle state is invalid")
        return state

    def _write(self, state: dict) -> None:
        temporary = self.storage_path.with_suffix(f".tmp.{os.getpid()}.{uuid.uuid4().hex}")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(state, stream, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.storage_path)

    @staticmethod
    def _pr_key(pr_number: int) -> str:
        return str(pr_number)

    def _default_pr_state(self, pr_number: int) -> dict:
        return {
            "pr_number": pr_number,
            "open_epoch": 0,
            "closed": False,
            "transition_version": 0,
            "ordinary_pass": None,
            "strong_round_sequence": 0,
            "strong_rounds": [],
            "accepted_strong_round_id": "",
            "findings": {},
            "finding_set_revision": 0,
            "closures": [],
            "active_claim": None,
            "completion": None,
            "requires_new_strong_round": False,
            "accepted_closure_id": "",
            "retry_not_before": 0.0,
            "attempt_error_reason": "",
            "wait_policy_identity": "",
            "wait_history": [],
        }

    # -- (de)serialization --------------------------------------------------

    def _finding_from_raw(self, raw: dict) -> Finding:
        return Finding(
            finding_id=str(raw["finding_id"]),
            origin_round_id=str(raw.get("origin_round_id", "")),
            requirement_ids=tuple(raw.get("requirement_ids", []) or []),
            requirement_texts=tuple(raw.get("requirement_texts", []) or []),
            counterexample=str(raw.get("counterexample", "")),
            expected_behavior=str(raw.get("expected_behavior", "")),
            actual_behavior=str(raw.get("actual_behavior", "")),
            evidence=str(raw.get("evidence", "")),
            affected_boundary=str(raw.get("affected_boundary", "")),
            is_regression_gap=bool(raw.get("is_regression_gap", False)),
            plausible_incorrect_implementation=str(raw.get("plausible_incorrect_implementation", "")),
            why_tests_admit_it=str(raw.get("why_tests_admit_it", "")),
            material_consequence=str(raw.get("material_consequence", "")),
            focused_regression_scenario=str(raw.get("focused_regression_scenario", "")),
            status=str(raw.get("status", OPEN)),
            disposition_evidence=str(raw.get("disposition_evidence", "")),
            disposition_head_sha=str(raw.get("disposition_head_sha", "")),
            delivery_status=str(raw.get("delivery_status", DELIVERY_NONE)),
            correction_scope=raw.get("correction_scope"),
        )

    def _strong_round_from_raw(self, raw: dict) -> StrongAuditRound:
        contract_raw = raw.get("contract_snapshot", {})
        policy_raw = raw.get("policy", {})
        return StrongAuditRound(
            round_id=str(raw["round_id"]),
            sequence=int(raw["sequence"]),
            head_sha=str(raw["head_sha"]),
            base_sha=str(raw["base_sha"]),
            contract_identity=str(raw["contract_identity"]),
            policy_identity=str(raw["policy_identity"]),
            contract_snapshot=ContractSnapshot(
                issue_ids=tuple(contract_raw.get("issue_ids", []) or []),
                requirements_text=str(contract_raw.get("requirements_text", "")),
                adopted_identity=str(contract_raw.get("adopted_identity", "")),
                adopted_context=str(contract_raw.get("adopted_context", "")),
            ),
            policy=StrongPolicyIdentity(
                strong_route=str(policy_raw.get("strong_route", "")),
                model_options=str(policy_raw.get("model_options", "")),
                protocol_version=str(policy_raw.get("protocol_version", "")),
            ),
            claim_id=str(raw.get("claim_id", "")),
            open_epoch=int(raw.get("open_epoch", 0)),
            reviewer_provenance=str(raw.get("reviewer_provenance", "")),
            verdict=str(raw["verdict"]),
            finding_ids=tuple(raw.get("finding_ids", []) or []),
            finding_set_revision=int(raw.get("finding_set_revision", 0)),
            accepted_at=float(raw.get("accepted_at", 0.0)),
            publication_status=str(raw.get("publication_status", PUBLICATION_PENDING)),
        )

    def _active_claim_from_raw(self, raw: Optional[dict]) -> Optional[ActiveClaim]:
        if raw is None:
            return None
        return ActiveClaim(
            claim_id=str(raw["claim_id"]),
            phase=str(raw["phase"]),
            head_sha=str(raw["head_sha"]),
            base_sha=str(raw["base_sha"]),
            contract_identity=str(raw["contract_identity"]),
            policy_identity=str(raw["policy_identity"]),
            based_on_version=int(raw["based_on_version"]),
            owner_id=str(raw.get("owner_id", "")),
            open_epoch=int(raw.get("open_epoch", 0)),
            claimed_at=float(raw.get("claimed_at", 0.0)),
        )

    def _closure_from_raw(self, raw: dict) -> ClosureCertification:
        return ClosureCertification(
            head_sha=str(raw["head_sha"]),
            base_sha=str(raw["base_sha"]),
            contract_identity=str(raw["contract_identity"]),
            policy_identity=str(raw["policy_identity"]),
            references_round_id=str(raw["references_round_id"]),
            finding_set_revision=int(raw["finding_set_revision"]),
            bounded=bool(raw["bounded"]),
            bounded_evidence=str(raw["bounded_evidence"]),
            accepted_at=float(raw.get("accepted_at", 0.0)),
            publication_status=str(raw.get("publication_status", PUBLICATION_PENDING)),
            closure_id=str(raw.get("closure_id", "")),
            source_identity=str(raw.get("source_identity", "")),
        )

    def _completion_from_raw(self, raw: Optional[dict]) -> Optional[CompletionRecord]:
        if raw is None:
            return None
        return CompletionRecord(
            head_sha=str(raw["head_sha"]),
            base_sha=str(raw["base_sha"]),
            contract_identity=str(raw["contract_identity"]),
            policy_identity=str(raw.get("policy_identity", "")),
            basis=str(raw["basis"]),
            accepted_at=float(raw.get("accepted_at", 0.0)),
            open_epoch=int(raw.get("open_epoch", 0)),
        )

    # -- read-side helpers ----------------------------------------------

    @contextmanager
    def guard_projection(self, pr_number: int, expected_version: int) -> Iterator[None]:
        """Keep a cycle revision current across a local ledger write.

        Callers may already hold serialized_transition. Take only the store
        lock shared by every cycle writer and never call back into the cycle
        or perform remote work while holding it.
        """
        with self._locked():
            state = self._read()["prs"].get(self._pr_key(pr_number))
            if not isinstance(state, dict):
                raise StaleTransitionError("Review cycle is no longer available")
            self._check_version(state, expected_version)
            yield

    def current_version(self, pr_number: int) -> int:
        with self._locked():
            state = self._read()
            pr_state = state["prs"].get(self._pr_key(pr_number))  # type: ignore[union-attr]
            if not isinstance(pr_state, dict):
                return 0
            return int(pr_state.get("transition_version", 0))

    def snapshot(self, pr_number: int) -> PrReviewCycleSnapshot:
        with self._locked():
            state = self._read()
            raw_pr = state["prs"].get(self._pr_key(pr_number))  # type: ignore[union-attr]
            if not isinstance(raw_pr, dict):
                raw_pr = self._default_pr_state(pr_number)
            return self._snapshot_from_raw(raw_pr)

    def _snapshot_from_raw(self, raw_pr: dict) -> PrReviewCycleSnapshot:
        findings_raw = raw_pr.get("findings", {})
        assert isinstance(findings_raw, dict)
        findings = {finding_id: self._finding_from_raw(raw) for finding_id, raw in findings_raw.items()}
        all_findings = tuple(sorted(findings.values(), key=lambda f: f.finding_id))
        open_findings = tuple(finding for finding in all_findings if finding.status == OPEN)

        accepted_round_id = str(raw_pr.get("accepted_strong_round_id", ""))
        accepted_round = None
        all_rounds: List[StrongAuditRound] = []
        for raw_round in raw_pr.get("strong_rounds", []) or []:
            assert isinstance(raw_round, dict)
            parsed_round = self._strong_round_from_raw(raw_round)
            all_rounds.append(parsed_round)
            if parsed_round.round_id == accepted_round_id:
                accepted_round = parsed_round

        ordinary_pass = raw_pr.get("ordinary_pass")
        ordinary_head = ordinary_base = ordinary_contract = ordinary_opening_token = ""
        if isinstance(ordinary_pass, dict):
            ordinary_head = str(ordinary_pass.get("head_sha", ""))
            ordinary_base = str(ordinary_pass.get("base_sha", ""))
            ordinary_contract = str(ordinary_pass.get("contract_identity", ""))
            ordinary_opening_token = str(ordinary_pass.get("opening_token", ""))

        active_claim = self._active_claim_from_raw(raw_pr.get("active_claim"))
        accepted_closure = None
        accepted_closure_id = str(raw_pr.get("accepted_closure_id", ""))
        for raw_closure in raw_pr.get("closures", []) or []:
            if isinstance(raw_closure, dict) and raw_closure.get("closure_id") == accepted_closure_id:
                accepted_closure = self._closure_from_raw(raw_closure)
                break
        completion = self._completion_from_raw(raw_pr.get("completion"))
        closed = bool(raw_pr.get("closed", False))
        open_epoch = int(raw_pr.get("open_epoch", 0))
        applicable_completion = completion if completion is not None and completion.open_epoch == open_epoch else None
        requires_new_strong_round = bool(raw_pr.get("requires_new_strong_round", False))

        phase, waiting_reason = self._compute_phase(raw_pr, open_findings, accepted_round, active_claim, applicable_completion, closed, requires_new_strong_round, accepted_closure)
        pending_effect = ""
        if accepted_closure is not None and accepted_closure.publication_status == PUBLICATION_PENDING:
            pending_effect = EFFECT_CLOSURE_PUBLICATION
        elif accepted_round is not None and accepted_round.publication_status == PUBLICATION_PENDING:
            pending_effect = EFFECT_STRONG_PUBLICATION

        return PrReviewCycleSnapshot(
            repository=self.repo_name,
            pr_number=int(raw_pr["pr_number"]),
            phase=phase,
            transition_version=int(raw_pr.get("transition_version", 0)),
            waiting_reason=waiting_reason,
            open_epoch=int(raw_pr.get("open_epoch", 0)),
            closed=closed,
            ordinary_pass_head_sha=ordinary_head,
            ordinary_pass_base_sha=ordinary_base,
            ordinary_pass_contract_identity=ordinary_contract,
            ordinary_pass_opening_token=ordinary_opening_token,
            accepted_strong_round=accepted_round,
            active_claim=active_claim,
            findings=all_findings,
            open_findings=open_findings,
            finding_set_revision=int(raw_pr.get("finding_set_revision", 0)),
            completion=applicable_completion,
            accepted_closure=accepted_closure,
            retry_not_before=float(raw_pr.get("retry_not_before", 0.0)),
            attempt_error_reason=str(raw_pr.get("attempt_error_reason", "")),
            wait_policy_identity=str(raw_pr.get("wait_policy_identity", "")),
            pending_effect=pending_effect,
            requires_new_strong_round=requires_new_strong_round,
            strong_inconclusive=_inconclusive_wait(raw_pr),
            strong_rounds=tuple(all_rounds),
            closures=tuple(self._closure_from_raw(raw) for raw in raw_pr.get("closures", []) or [] if isinstance(raw, dict)),
            wait_history=tuple(
                SupersededWait(
                    reason=str(raw.get("reason", "")),
                    retry_not_before=float(raw.get("retry_not_before", 0.0)),
                    superseded_at=float(raw.get("superseded_at", 0.0)),
                    superseded_by=str(raw.get("superseded_by", "")),
                    superseding_observation=str(raw.get("superseding_observation", "")),
                )
                for raw in raw_pr.get("wait_history", []) or []
                if isinstance(raw, dict)
            ),
        )

    @staticmethod
    def _record_superseding_observation(pr_state: dict, observation: str) -> None:
        history = pr_state.get("wait_history", [])
        if isinstance(history, list) and history and isinstance(history[-1], dict) and not history[-1].get("superseding_observation"):
            history[-1]["superseding_observation"] = observation

    @staticmethod
    def _compute_phase(
        raw_pr: dict,
        open_findings: Tuple[Finding, ...],
        accepted_round: Optional[StrongAuditRound],
        active_claim: Optional[ActiveClaim],
        completion: Optional[CompletionRecord],
        closed: bool,
        requires_new_strong_round: bool,
        accepted_closure: Optional[ClosureCertification],
    ) -> Tuple[str, str]:
        if closed:
            return PHASE_CLOSED, "PR is closed; reopening requires fresh observations"
        if completion is not None:
            return PHASE_COMPLETE, ""
        if active_claim is not None and active_claim.phase == CLAIM_STRONG_AUDIT:
            return PHASE_STRONG_RUNNING, "strong audit in progress"
        if requires_new_strong_round:
            if isinstance(raw_pr.get("ordinary_pass"), dict):
                return PHASE_STRONG_PENDING, "prior closure was EXPANDED; a new independent strong round is required"
            return PHASE_ORDINARY_REVIEW, "prior closure was EXPANDED; awaiting a new applicable ordinary PASS"
        if accepted_closure is not None and accepted_closure.publication_status == PUBLICATION_PENDING:
            return PHASE_ORDINARY_CLOSURE, "closure accepted; publication acknowledgement pending"
        if accepted_round is not None and accepted_round.publication_status == PUBLICATION_PENDING:
            return PHASE_ORDINARY_CLOSURE if accepted_round.verdict == VERDICT_FINDINGS else PHASE_STRONG_PENDING, "strong result accepted; publication acknowledgement pending"
        if accepted_round is not None and open_findings:
            return PHASE_ORDINARY_CLOSURE, f"{len(open_findings)} strong finding(s) outstanding"
        if accepted_round is not None and accepted_round.verdict == VERDICT_FINDINGS and not open_findings:
            return PHASE_ORDINARY_CLOSURE, "all findings dispositioned; awaiting bounded closure certification"
        retry_not_before = float(raw_pr.get("retry_not_before", 0.0))
        if retry_not_before > time.time():
            return PHASE_STRONG_PENDING, str(raw_pr.get("attempt_error_reason", "strong audit retry deferred"))
        attempt_error = str(raw_pr.get("attempt_error_reason", ""))
        if attempt_error and isinstance(raw_pr.get("ordinary_pass"), dict):
            return PHASE_STRONG_PENDING, attempt_error
        if isinstance(raw_pr.get("ordinary_pass"), dict):
            return PHASE_STRONG_PENDING, "ordinary PASS recorded; strong audit required"
        return PHASE_ORDINARY_REVIEW, "awaiting an applicable ordinary PASS"

    # -- transition guards -------------------------------------------------

    def _check_version(self, pr_state: dict, expected_version: Optional[int]) -> None:
        if expected_version is None:
            return
        current = int(pr_state.get("transition_version", 0))
        if current != expected_version:
            raise StaleTransitionError(f"Expected transition version {expected_version}, current is {current}")

    def _bump(self, pr_state: dict) -> None:
        pr_state.pop("pending_strong_result", None)
        pr_state["transition_version"] = int(pr_state.get("transition_version", 0)) + 1

    @staticmethod
    def _validate_identity(provenance: RoundProvenance, contract: ContractSnapshot) -> None:
        if not provenance.head_sha.strip() or not provenance.base_sha.strip():
            raise ValueError("Head and base identities must be nonempty")
        if not contract.issue_ids or not all(value.strip() for value in contract.issue_ids):
            raise ValueError("Contract snapshot requires authoritative issue identities")
        if not contract.requirements_text.strip():
            raise ValueError("Contract snapshot requires complete Requirements text")

    @staticmethod
    def _validate_policy(policy: StrongPolicyIdentity) -> None:
        if not policy.strong_route.strip() or not policy.model_options.strip() or not policy.protocol_version.strip():
            raise ValueError("Strong policy route, options, and protocol version are required")

    @staticmethod
    def _validate_finding(finding: Finding) -> None:
        required = (
            finding.finding_id,
            *finding.requirement_ids,
            *finding.requirement_texts,
            finding.counterexample,
            finding.expected_behavior,
            finding.actual_behavior,
            finding.evidence,
            finding.affected_boundary,
            finding.focused_regression_scenario,
        )
        if not finding.requirement_ids or len(finding.requirement_ids) != len(finding.requirement_texts) or not all(value.strip() for value in required):
            raise ValueError("Finding requires a unique identity and complete evidence payload")
        if finding.is_regression_gap and not all(value.strip() for value in (finding.plausible_incorrect_implementation, finding.why_tests_admit_it, finding.material_consequence)):
            raise ValueError("Regression-gap findings require implementation, test-gap, and consequence evidence")

    # -- public transition API ----------------------------------------------

    def record_ordinary_pass(
        self,
        pr_number: int,
        provenance: RoundProvenance,
        contract: ContractSnapshot,
        expected_version: Optional[int] = None,
        opening_token: str = "",
    ) -> PrReviewCycleSnapshot:
        """Record an applicable ordinary PASS for the given H/B/M.

        This is the prerequisite for a required strong audit (REQ-003) and,
        after strong findings exist, the ordinary-convergence half of a
        closure certification for a repair head H2 (REQ-005).
        """
        self._validate_identity(provenance, contract)
        with self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.setdefault(self._pr_key(pr_number), self._default_pr_state(pr_number))
            self._check_version(pr_state, expected_version)
            if pr_state.get("closed"):
                raise NotApplicableError("Cannot record an ordinary PASS for a closed PR")
            previous = pr_state.get("ordinary_pass")
            # Reentry reasserts the same ordinary convergence before admission.
            if pr_state.get("pending_strong_result") and isinstance(previous, dict) and (previous.get("head_sha"), previous.get("base_sha"), previous.get("contract_identity"), previous.get("opening_token")) == (provenance.head_sha, provenance.base_sha, contract.identity, opening_token):
                return self._snapshot_from_raw(pr_state)
            changed = not isinstance(previous, dict) or (previous.get("head_sha"), previous.get("base_sha"), previous.get("contract_identity")) != (provenance.head_sha, provenance.base_sha, contract.identity)
            inconclusive = _inconclusive_wait(pr_state)
            if inconclusive and isinstance(previous, dict):
                changed = changed or previous.get("opening_token", "") != opening_token
                if not changed:
                    pr_state["strong_inconclusive"] = True
            if changed:
                pr_state["completion"] = None
                pr_state["accepted_closure_id"] = ""
                retained_deadline = float(pr_state.get("retry_not_before", 0.0))
                retained_reason = str(pr_state.get("attempt_error_reason", ""))
                if (isinstance(previous, dict) or inconclusive) and (retained_deadline > 0.0 or retained_reason):
                    history = pr_state.setdefault("wait_history", [])
                    if isinstance(history, list):
                        history.append(
                            {
                                "reason": retained_reason,
                                "retry_not_before": retained_deadline,
                                "superseded_at": time.time(),
                                "superseded_by": "current-target-change",
                                "superseding_observation": "ordinary PASS established a new H/B/M",
                            }
                        )
                    pr_state["retry_not_before"] = 0.0
                    pr_state["attempt_error_reason"] = ""
                    pr_state["strong_inconclusive"] = False
                    pr_state["wait_policy_identity"] = ""
                active = pr_state.get("active_claim")
                if isinstance(active, dict) and (active.get("head_sha"), active.get("base_sha"), active.get("contract_identity")) != (provenance.head_sha, provenance.base_sha, contract.identity):
                    pr_state["active_claim"] = None
            pr_state["ordinary_pass"] = {
                "head_sha": provenance.head_sha,
                "base_sha": provenance.base_sha,
                "contract_identity": contract.identity,
                "contract_snapshot": {"issue_ids": list(contract.issue_ids), "requirements_text": contract.requirements_text, "adopted_identity": contract.adopted_identity, "adopted_context": contract.adopted_context},
                "open_epoch": pr_state.get("open_epoch", 0),
                "opening_token": opening_token,
                "recorded_at": time.time(),
            }
            self._bump(pr_state)
            self._write(state)
            return self._snapshot_from_raw(pr_state)

    def _candidate_digest(self, pr_number: int, pr_state: dict, payload: dict) -> str:
        authority = {key: value for key, value in pr_state.items() if key != "pending_strong_result"}
        return _stable_identity(self.repo_name, str(pr_number), json.dumps([authority, payload], sort_keys=True))

    def _resume_candidate(self, pr_number: int, pr_state: dict, target: ActiveClaim, opening: str) -> Optional[ActiveClaim]:
        raw = pr_state.get("pending_strong_result")
        if not isinstance(raw, dict) or not opening or raw.get("opening") != opening:
            return None
        payload = dict(raw)
        if payload.pop("digest", None) != self._candidate_digest(pr_number, pr_state, payload):
            return None
        try:
            prior = self._active_claim_from_raw(payload["claim"])
            if prior is None or (prior.head_sha, prior.base_sha, prior.contract_identity, prior.policy_identity, prior.open_epoch) != (target.head_sha, target.base_sha, target.contract_identity, target.policy_identity, target.open_epoch):
                return None
            candidate = PendingStrongResult(payload["verdict"], payload["reviewer_provenance"], tuple(self._finding_from_raw(item) for item in payload["findings"]), payload.get("inconclusive_reason", ""))
            return replace(prior, owner_id=self.controller_id, candidate=candidate)
        except (KeyError, TypeError, ValueError, AttributeError):
            return None

    def claim_strong_audit(
        self,
        pr_number: int,
        provenance: RoundProvenance,
        contract: ContractSnapshot,
        policy: StrongPolicyIdentity,
        expected_version: Optional[int] = None,
        allow_retry_override: bool = False,
        expected_opening_token: str = "",
        resume_candidate: bool = False,
    ) -> ActiveClaim:
        """Atomically claim the strong-audit phase for exactly one H/B/M/P.

        A duplicate claim for the same identity returns the existing claim
        unchanged (idempotent under retries/duplicate wakes). A claim for a
        newer identity supersedes any older in-progress claim so an older
        result cannot later publish authority (REQ-009).
        """
        self._validate_identity(provenance, contract)
        self._validate_policy(policy)
        with self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.setdefault(self._pr_key(pr_number), self._default_pr_state(pr_number))
            self._check_version(pr_state, expected_version)
            if pr_state.get("closed"):
                raise NotApplicableError("Cannot claim a strong audit for a closed PR")
            retained_deadline = float(pr_state.get("retry_not_before", 0.0))
            now = time.time()
            if retained_deadline > now and not allow_retry_override:
                raise NotApplicableError("Strong-audit retry is deferred")
            retained_reason = str(pr_state.get("attempt_error_reason", ""))
            inconclusive = _inconclusive_wait(pr_state)
            if inconclusive and pr_state.get("wait_policy_identity") == policy.identity and not allow_retry_override:
                if retained_reason == CHECKOUT_CONFIG_READ_FAILURE:
                    raise NotApplicableError(f"Prior Strong INCONCLUSIVE remains unresolved. Subsequent checkout failed. {retained_reason}. Awaiting target change or explicit revalidation")
                raise NotApplicableError(f"Saved {retained_reason}. Awaiting target change or explicit revalidation")
            if retained_deadline > 0.0 or retained_reason:
                superseded_by = "current-target-change" if inconclusive else "automatic-due-recheck"
                if allow_retry_override and (retained_deadline > now or inconclusive):
                    superseded_by = "explicit-operator-recheck"
                history = pr_state.setdefault("wait_history", [])
                if isinstance(history, list):
                    history.append(
                        {
                            "reason": retained_reason,
                            "retry_not_before": retained_deadline,
                            "superseded_at": now,
                            "superseded_by": superseded_by,
                            **({"strong_inconclusive": True} if inconclusive else {}),
                            "superseding_observation": "",
                        }
                    )

            # This check belongs inside the serialized read/validate/write
            # transition. A caller may have observed pending work immediately
            # before another controller established completion.
            completion = pr_state.get("completion")
            findings = pr_state.get("findings", {})
            completion_applies = (
                isinstance(completion, dict)
                and int(completion.get("open_epoch", -1)) == int(pr_state.get("open_epoch", 0))
                and completion.get("head_sha") == provenance.head_sha
                and completion.get("base_sha") == provenance.base_sha
                and completion.get("contract_identity") == contract.identity
                and completion.get("policy_identity") == policy.identity
                and not pr_state.get("requires_new_strong_round")
                and not any(isinstance(raw, dict) and raw.get("status") == OPEN for raw in findings.values())
            )
            if completion_applies:
                raise NotApplicableError(f"Applicable {completion['basis']} completion already exists")
            accepted_id = str(pr_state.get("accepted_strong_round_id", ""))
            for raw_round in pr_state.get("strong_rounds", []) or []:
                if not pr_state.get("requires_new_strong_round") and isinstance(raw_round, dict) and raw_round.get("round_id") == accepted_id and raw_round.get("publication_status") == PUBLICATION_PENDING:
                    raise NotApplicableError("Accepted strong result awaits publication acknowledgement")

            ordinary_pass = pr_state.get("ordinary_pass")
            if not isinstance(ordinary_pass, dict):
                raise NotApplicableError("No applicable ordinary PASS recorded")
            if ordinary_pass.get("head_sha") != provenance.head_sha or ordinary_pass.get("base_sha") != provenance.base_sha or ordinary_pass.get("contract_identity") != contract.identity:
                raise NotApplicableError("Ordinary PASS does not apply to the requested H/B/M")
            if expected_opening_token and ordinary_pass.get("opening_token") and ordinary_pass.get("opening_token") != expected_opening_token:
                raise NotApplicableError("Ordinary PASS does not apply to the current PR opening")

            existing_raw = pr_state.get("active_claim")
            if isinstance(existing_raw, dict) and existing_raw.get("phase") == CLAIM_STRONG_AUDIT:
                existing = self._active_claim_from_raw(existing_raw)
                assert existing is not None
                if existing.head_sha == provenance.head_sha and existing.base_sha == provenance.base_sha and existing.contract_identity == contract.identity and existing.policy_identity == policy.identity:
                    if existing.owner_id != self.controller_id:
                        raise ClaimContendedError("Another controller owns the active strong-audit execution")
                    return existing

            claim = ActiveClaim(
                claim_id=uuid.uuid4().hex,
                phase=CLAIM_STRONG_AUDIT,
                head_sha=provenance.head_sha,
                base_sha=provenance.base_sha,
                contract_identity=contract.identity,
                policy_identity=policy.identity,
                based_on_version=int(pr_state.get("transition_version", 0)),
                owner_id=self.controller_id,
                open_epoch=int(pr_state.get("open_epoch", 0)),
                claimed_at=time.time(),
            )
            if resume_candidate and existing_raw is None:
                claim = self._resume_candidate(pr_number, pr_state, claim, expected_opening_token) or claim
            pr_state["active_claim"] = {
                "claim_id": claim.claim_id,
                "phase": claim.phase,
                "head_sha": claim.head_sha,
                "base_sha": claim.base_sha,
                "contract_identity": claim.contract_identity,
                "policy_identity": claim.policy_identity,
                "policy": {
                    "strong_route": policy.strong_route,
                    "model_options": policy.model_options,
                    "protocol_version": policy.protocol_version,
                },
                "based_on_version": claim.based_on_version,
                "owner_id": claim.owner_id,
                "open_epoch": claim.open_epoch,
                "claimed_at": claim.claimed_at,
            }
            if claim.candidate is not None:
                pr_state["active_claim"]["resumed_version"] = int(pr_state["transition_version"]) + 1
            pr_state["completion"] = None
            pr_state["retry_not_before"] = 0.0
            pr_state["attempt_error_reason"] = ""
            pr_state["strong_inconclusive"] = False
            self._bump(pr_state)
            self._write(state)
            return claim

    def defer_strong_result(self, pr_number: int, claim: ActiveClaim, opening: str, candidate: PendingStrongResult) -> None:
        """Relinquish execution and checkpoint only the unaccepted response."""
        if not opening or not candidate.reviewer_provenance.strip() or candidate.verdict not in (VERDICT_PASS, VERDICT_FINDINGS, "INCONCLUSIVE") or bool(candidate.findings) != (candidate.verdict == VERDICT_FINDINGS):
            raise ValueError("Incomplete Strong response")
        if len({item.finding_id for item in candidate.findings}) != len(candidate.findings):
            raise ValueError("Duplicate Strong finding")
        for item in candidate.findings:
            self._validate_finding(item)
            if item.origin_round_id != claim.claim_id:
                raise ValueError("Wrong Strong finding origin")
        with self.serialized_transition(), self._locked():
            state = self._read()
            pr_state = state["prs"][self._pr_key(pr_number)]
            active = pr_state.get("active_claim")
            if (
                not isinstance(active, dict)
                or self._active_claim_from_raw(active) != replace(claim, candidate=None)
                or claim.owner_id != self.controller_id
                or active.get("resumed_version", claim.based_on_version + 1) != pr_state["transition_version"]
                or pr_state["ordinary_pass"]["opening_token"] != opening
            ):
                raise UnknownClaimError("Strong producer no longer owns this target")
            pr_state["active_claim"] = None
            self._bump(pr_state)
            payload = dict(asdict(candidate), claim=active, opening=opening)
            payload["digest"] = self._candidate_digest(pr_number, pr_state, payload)
            pr_state["pending_strong_result"] = payload
            self._write(state)

    def abandon_claim(
        self,
        pr_number: int,
        claim_id: str,
        reason: str = "",
        retry_not_before: float = 0.0,
        *,
        inconclusive: bool = False,
    ) -> None:
        """Release a claim (deferred/errored attempt) without accepting a result."""
        with self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.get(self._pr_key(pr_number))
            if not isinstance(pr_state, dict):
                return
            active_claim = pr_state.get("active_claim")
            if isinstance(active_claim, dict) and active_claim.get("claim_id") == claim_id and ("resumed_version" not in active_claim or active_claim.get("owner_id") == self.controller_id):
                if reason == CHECKOUT_CONFIG_READ_FAILURE and active_claim.get("policy_identity") == pr_state.get("wait_policy_identity"):
                    history = pr_state.get("wait_history")
                    if isinstance(history, list) and history and isinstance(history[-1], dict) and history[-1].get("strong_inconclusive") is True and not history[-1].get("superseding_observation"):
                        inconclusive = True
                self._record_superseding_observation(pr_state, reason)
                pr_state["active_claim"] = None
                pr_state["strong_inconclusive"] = inconclusive
                pr_state["attempt_error_reason"] = reason
                pr_state["retry_not_before"] = retry_not_before
                pr_state["wait_policy_identity"] = str(active_claim.get("policy_identity", ""))
                self._bump(pr_state)
                self._write(state)

    def reject_stale_claim(self, pr_number: int, claim_id: str) -> None:
        """Release a stale claim while restoring the wait it selected.

        A target observation that became stale never consumed the selected wait,
        so it must not replace that wait with an availability result observed for
        the old target or leave a supersession record behind.
        """
        with self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.get(self._pr_key(pr_number))
            if not isinstance(pr_state, dict):
                return
            active_claim = pr_state.get("active_claim")
            if not isinstance(active_claim, dict) or active_claim.get("claim_id") != claim_id or ("resumed_version" in active_claim and active_claim.get("owner_id") != self.controller_id):
                return
            history = pr_state.get("wait_history", [])
            if isinstance(history, list) and history and isinstance(history[-1], dict) and not history[-1].get("superseding_observation"):
                selected_wait = history.pop()
                pr_state["strong_inconclusive"] = selected_wait.get("strong_inconclusive", False)
                pr_state["attempt_error_reason"] = str(selected_wait.get("reason", ""))
                pr_state["retry_not_before"] = float(selected_wait.get("retry_not_before", 0.0))
            else:
                pr_state["attempt_error_reason"] = ""
                pr_state["retry_not_before"] = 0.0
            pr_state["active_claim"] = None
            self._bump(pr_state)
            self._write(state)

    def record_strong_result(
        self,
        pr_number: int,
        claim_id: str,
        verdict: str,
        reviewer_provenance: str,
        findings: Optional[List[Finding]] = None,
    ) -> StrongAuditRound:
        """Accept a strong-audit result for the claim that produced it.

        A result whose claim is not the currently active one is rejected: an
        older result arriving after a newer claim superseded it must not gain
        authority (REQ-009). Findings are appended as a new durable bundle;
        an already-known finding id is preserved rather than overwritten so
        the originating payload is never silently rewritten (REQ-004).
        """
        if verdict not in (VERDICT_PASS, VERDICT_FINDINGS):
            raise ValueError(f"Unknown strong-audit verdict: {verdict!r}")
        from .strong_correction_scope import acceptance_lock, register_births

        with acceptance_lock(self.repo_name, pr_number, findings), self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.get(self._pr_key(pr_number))
            if not isinstance(pr_state, dict):
                raise UnknownClaimError("No review-cycle state exists for this PR")
            active_claim = pr_state.get("active_claim")
            if not isinstance(active_claim, dict) or active_claim.get("claim_id") != claim_id or active_claim.get("phase") != CLAIM_STRONG_AUDIT:
                raise UnknownClaimError("Claim is not the currently active strong-audit claim")
            if active_claim.get("resumed_version", pr_state["transition_version"]) != pr_state["transition_version"]:
                raise UnknownClaimError("Resumed Strong authority changed")
            if active_claim.get("owner_id") != self.controller_id:
                raise UnknownClaimError("This controller does not own the active execution claim")
            if int(active_claim.get("open_epoch", -1)) != int(pr_state.get("open_epoch", 0)):
                raise UnknownClaimError("Claim belongs to a prior PR open epoch")
            ordinary_pass = pr_state.get("ordinary_pass")
            if not isinstance(ordinary_pass, dict) or (ordinary_pass.get("head_sha"), ordinary_pass.get("base_sha"), ordinary_pass.get("contract_identity")) != (active_claim.get("head_sha"), active_claim.get("base_sha"), active_claim.get("contract_identity")):
                raise UnknownClaimError("Claim is no longer applicable to the current ordinary PASS")

            findings = findings or []
            if verdict == VERDICT_FINDINGS and not findings:
                raise ValueError("A FINDINGS verdict requires at least one finding")
            if verdict == VERDICT_PASS and findings:
                raise ValueError("A PASS verdict cannot carry findings")
            self._record_superseding_observation(pr_state, f"accepted {verdict}")
            finding_ids = [finding.finding_id for finding in findings]
            if len(finding_ids) != len(set(finding_ids)):
                raise ValueError("Finding IDs must be unique within a result")
            for finding in findings:
                self._validate_finding(finding)
                if finding.origin_round_id != claim_id:
                    raise ValueError("Finding origin must identify the producing audit claim")

            existing_findings = pr_state.get("findings", {})
            assert isinstance(existing_findings, dict)
            finding_set_revision = int(pr_state.get("finding_set_revision", 0))
            new_finding_ids: List[str] = []
            for finding in findings:
                if finding.finding_id in existing_findings:
                    raise ValueError("Finding identity already exists; originating payload is immutable")
                existing_findings[finding.finding_id] = {
                    "finding_id": finding.finding_id,
                    "origin_round_id": finding.origin_round_id,
                    "requirement_ids": list(finding.requirement_ids),
                    "requirement_texts": list(finding.requirement_texts),
                    "counterexample": finding.counterexample,
                    "expected_behavior": finding.expected_behavior,
                    "actual_behavior": finding.actual_behavior,
                    "evidence": finding.evidence,
                    "affected_boundary": finding.affected_boundary,
                    "is_regression_gap": finding.is_regression_gap,
                    "plausible_incorrect_implementation": finding.plausible_incorrect_implementation,
                    "why_tests_admit_it": finding.why_tests_admit_it,
                    "material_consequence": finding.material_consequence,
                    "focused_regression_scenario": finding.focused_regression_scenario,
                    "status": OPEN,
                    "disposition_evidence": "",
                    "disposition_head_sha": "",
                    "delivery_status": DELIVERY_NONE,
                    "correction_scope": finding.correction_scope,
                }
                new_finding_ids.append(finding.finding_id)
            if new_finding_ids:
                finding_set_revision += 1

            sequence = int(pr_state.get("strong_round_sequence", 0)) + 1
            round_record = StrongAuditRound(
                round_id=uuid.uuid4().hex,
                sequence=sequence,
                head_sha=str(active_claim["head_sha"]),
                base_sha=str(active_claim["base_sha"]),
                contract_identity=str(active_claim["contract_identity"]),
                policy_identity=str(active_claim["policy_identity"]),
                contract_snapshot=ContractSnapshot(
                    issue_ids=tuple(ordinary_pass["contract_snapshot"]["issue_ids"]),
                    requirements_text=str(ordinary_pass["contract_snapshot"]["requirements_text"]),
                    adopted_identity=str(ordinary_pass["contract_snapshot"].get("adopted_identity", "")),
                    adopted_context=str(ordinary_pass["contract_snapshot"].get("adopted_context", "")),
                ),
                policy=StrongPolicyIdentity(
                    strong_route=str(active_claim["policy"]["strong_route"]),
                    model_options=str(active_claim["policy"]["model_options"]),
                    protocol_version=str(active_claim["policy"]["protocol_version"]),
                ),
                claim_id=claim_id,
                open_epoch=int(active_claim["open_epoch"]),
                reviewer_provenance=reviewer_provenance,
                verdict=verdict,
                finding_ids=tuple(new_finding_ids),
                finding_set_revision=finding_set_revision,
                accepted_at=time.time(),
                publication_status=PUBLICATION_PENDING,
            )
            pr_state["strong_round_sequence"] = sequence
            strong_rounds = pr_state.setdefault("strong_rounds", [])
            assert isinstance(strong_rounds, list)
            strong_rounds.append(
                {
                    "round_id": round_record.round_id,
                    "sequence": round_record.sequence,
                    "head_sha": round_record.head_sha,
                    "base_sha": round_record.base_sha,
                    "contract_identity": round_record.contract_identity,
                    "policy_identity": round_record.policy_identity,
                    "contract_snapshot": ordinary_pass["contract_snapshot"],
                    "policy": {"strong_route": round_record.policy.strong_route, "model_options": round_record.policy.model_options, "protocol_version": round_record.policy.protocol_version},
                    "claim_id": round_record.claim_id,
                    "open_epoch": round_record.open_epoch,
                    "reviewer_provenance": round_record.reviewer_provenance,
                    "verdict": round_record.verdict,
                    "finding_ids": list(round_record.finding_ids),
                    "finding_set_revision": round_record.finding_set_revision,
                    "accepted_at": round_record.accepted_at,
                    "publication_status": round_record.publication_status,
                }
            )
            pr_state["accepted_strong_round_id"] = round_record.round_id
            pr_state["finding_set_revision"] = finding_set_revision
            pr_state["active_claim"] = None
            pr_state["requires_new_strong_round"] = False
            if verdict == VERDICT_FINDINGS:
                # A repair is now required; the prior ordinary PASS no
                # longer applies to whatever new head follows.
                pr_state["ordinary_pass"] = None
            self._bump(pr_state)
            register_births(self.repo_name, pr_number, round_record, findings, int(pr_state["transition_version"]))
            self._write(state)
            return round_record

    def acknowledge_publication(self, pr_number: int, round_id: str) -> None:
        """Confirm that the strong-audit review (and any thread bookkeeping) published.

        Idempotent: acknowledging an already-acknowledged round is a no-op.
        """
        with self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.get(self._pr_key(pr_number))
            if not isinstance(pr_state, dict):
                raise UnknownClaimError("No review-cycle state exists for this PR")
            for raw_round in pr_state.get("strong_rounds", []) or []:
                assert isinstance(raw_round, dict)
                if raw_round.get("round_id") == round_id:
                    if raw_round.get("publication_status") == PUBLICATION_ACKNOWLEDGED:
                        return
                    raw_round["publication_status"] = PUBLICATION_ACKNOWLEDGED
                    self._bump(pr_state)
                    self._write(state)
                    return
            raise UnknownClaimError("Unknown strong-audit round identity")

    def set_finding_delivery_status(self, pr_number: int, finding_id: str, delivery_status: str) -> None:
        """Record the repair-message delivery state for a finding (production concern)."""
        if delivery_status not in (DELIVERY_NONE, DELIVERY_PENDING, DELIVERY_UNKNOWN, DELIVERY_RETIRED):
            raise ValueError(f"Unknown delivery status: {delivery_status!r}")
        with self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.get(self._pr_key(pr_number))
            if not isinstance(pr_state, dict):
                raise UnknownClaimError("No review-cycle state exists for this PR")
            findings = pr_state.get("findings", {})
            assert isinstance(findings, dict)
            raw_finding = findings.get(finding_id)
            if not isinstance(raw_finding, dict):
                raise UnknownClaimError("Unknown finding identity")
            raw_finding["delivery_status"] = delivery_status
            self._bump(pr_state)
            self._write(state)

    def certify_closure(
        self,
        pr_number: int,
        provenance: RoundProvenance,
        contract: ContractSnapshot,
        policy: StrongPolicyIdentity,
        references_round_id: str,
        finding_set_revision: int,
        dispositions: List[FindingDisposition],
        bounded: bool,
        bounded_evidence: str,
        new_findings: Optional[List[Finding]] = None,
        expected_version: Optional[int] = None,
        source_identity: str = "",
        expected_open_epoch: Optional[int] = None,
    ) -> PrReviewCycleSnapshot:
        """Certify an ordinary-closure result for repair head H2 (REQ-005/REQ-006).

        Completes the cycle for H2 without another strong audit only when
        every precondition holds: the accepted strong round and finding-set
        revision are unchanged, B/M/P are unchanged from that round, an
        applicable ordinary PASS exists for H2, every outstanding finding has
        an evidence-backed FIXED/INVALID disposition, and the cumulative
        repair is BOUNDED. `new_findings` discovered during closure join the
        tracked obligations rather than being suppressed; if any remain OPEN
        after applying dispositions, the cycle does not complete.

        A non-empty ``source_identity`` names the retained evidence that
        produced this certification. Replaying a source that the cycle already
        committed returns the current snapshot unchanged, so recovery after an
        interrupted caller can never create a second closure identity.
        ``expected_open_epoch`` fences the certification to one PR opening.
        """
        self._validate_identity(provenance, contract)
        self._validate_policy(policy)
        if not bounded_evidence.strip():
            raise ValueError("Closure scope requires reviewer-produced cumulative-diff evidence")
        with self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.get(self._pr_key(pr_number))
            if not isinstance(pr_state, dict):
                raise NotApplicableError("No review-cycle state exists for this PR")
            if source_identity and any(isinstance(raw, dict) and raw.get("source_identity") == source_identity for raw in pr_state.get("closures", []) or []):
                return self._snapshot_from_raw(pr_state)
            self._check_version(pr_state, expected_version)
            if expected_open_epoch is not None and int(pr_state.get("open_epoch", 0)) != expected_open_epoch:
                raise NotApplicableError("The PR open epoch changed since the closure evidence was produced")
            if pr_state.get("closed"):
                raise NotApplicableError("Cannot certify closure for a closed PR")
            if pr_state.get("requires_new_strong_round"):
                raise NotApplicableError("A prior closure was EXPANDED; a new independent strong round is required first")
            if isinstance(pr_state.get("active_claim"), dict):
                raise StaleTransitionError("A newer strong-audit claim supersedes this closure result")

            if pr_state.get("accepted_strong_round_id") != references_round_id:
                raise NotApplicableError("Closure does not reference the currently accepted strong round")
            if int(pr_state.get("finding_set_revision", 0)) != finding_set_revision:
                raise NotApplicableError("Closure references a stale finding-set revision")

            accepted_round_raw = None
            for raw_round in pr_state.get("strong_rounds", []) or []:
                assert isinstance(raw_round, dict)
                if raw_round.get("round_id") == references_round_id:
                    accepted_round_raw = raw_round
                    break
            if accepted_round_raw is None:
                raise NotApplicableError("Referenced strong round does not exist")
            if accepted_round_raw.get("base_sha") != provenance.base_sha or accepted_round_raw.get("contract_identity") != contract.identity or accepted_round_raw.get("policy_identity") != policy.identity:
                raise NotApplicableError("Base commit, contract, or strong policy changed since the accepted strong round")

            ordinary_pass = pr_state.get("ordinary_pass")
            if not isinstance(ordinary_pass, dict) or ordinary_pass.get("head_sha") != provenance.head_sha or ordinary_pass.get("base_sha") != provenance.base_sha or ordinary_pass.get("contract_identity") != contract.identity:
                raise NotApplicableError("No applicable ordinary PASS recorded for the repair head")

            findings = pr_state.get("findings", {})
            assert isinstance(findings, dict)

            new_findings = new_findings or []
            new_ids = [finding.finding_id for finding in new_findings]
            if len(new_ids) != len(set(new_ids)) or any(finding_id in findings for finding_id in new_ids):
                raise ValueError("New closure finding IDs must be unique and previously unseen")
            for new_finding in new_findings:
                self._validate_finding(new_finding)
                if new_finding.origin_round_id != references_round_id:
                    raise ValueError("Closure finding origin must identify the referenced audit round")

            open_ids = {finding_id for finding_id, raw in findings.items() if isinstance(raw, dict) and raw.get("status") == OPEN}
            disposition_ids = [disposition.finding_id for disposition in dispositions]
            if len(disposition_ids) != len(set(disposition_ids)):
                raise ValueError("Each finding may be dispositioned only once")
            if set(disposition_ids) != open_ids:
                raise ValueError("Closure must disposition the complete current open finding set")
            for disposition in dispositions:
                if disposition.status not in (FIXED, INVALID):
                    raise ValueError(f"Disposition status must be FIXED or INVALID, got {disposition.status!r}")
                if not disposition.evidence.strip():
                    raise ValueError("A finding disposition requires evidence")
                if disposition.head_sha != provenance.head_sha:
                    raise ValueError("Finding disposition evidence must apply to the closure head")

            for new_finding in new_findings:
                findings[new_finding.finding_id] = {
                    "finding_id": new_finding.finding_id,
                    "origin_round_id": new_finding.origin_round_id or references_round_id,
                    "requirement_ids": list(new_finding.requirement_ids),
                    "requirement_texts": list(new_finding.requirement_texts),
                    "counterexample": new_finding.counterexample,
                    "expected_behavior": new_finding.expected_behavior,
                    "actual_behavior": new_finding.actual_behavior,
                    "evidence": new_finding.evidence,
                    "affected_boundary": new_finding.affected_boundary,
                    "is_regression_gap": new_finding.is_regression_gap,
                    "plausible_incorrect_implementation": new_finding.plausible_incorrect_implementation,
                    "why_tests_admit_it": new_finding.why_tests_admit_it,
                    "material_consequence": new_finding.material_consequence,
                    "focused_regression_scenario": new_finding.focused_regression_scenario,
                    "status": OPEN,
                    "disposition_evidence": "",
                    "disposition_head_sha": "",
                    "delivery_status": DELIVERY_NONE,
                }
                pr_state["finding_set_revision"] = int(pr_state.get("finding_set_revision", 0)) + 1

            for disposition in dispositions:
                raw_finding = findings.get(disposition.finding_id)
                if not isinstance(raw_finding, dict):
                    raise NotApplicableError(f"Disposition references unknown finding {disposition.finding_id!r}")
                raw_finding["status"] = disposition.status
                raw_finding["disposition_evidence"] = disposition.evidence
                raw_finding["disposition_head_sha"] = disposition.head_sha
                if raw_finding.get("delivery_status") in (DELIVERY_PENDING, DELIVERY_UNKNOWN):
                    raw_finding["delivery_status"] = DELIVERY_RETIRED

            outstanding = [raw for raw in findings.values() if isinstance(raw, dict) and raw.get("status") == OPEN]

            if not bounded:
                # EXPANDED (or unproven bounded) repair scope requires a new
                # independent strong round on the current ordinary-passed H2.
                closures = pr_state.setdefault("closures", [])
                assert isinstance(closures, list)
                closures.append(
                    {
                        "head_sha": provenance.head_sha,
                        "base_sha": provenance.base_sha,
                        "contract_identity": contract.identity,
                        "policy_identity": policy.identity,
                        "references_round_id": references_round_id,
                        "finding_set_revision": int(pr_state.get("finding_set_revision", 0)),
                        "bounded": False,
                        "bounded_evidence": bounded_evidence,
                        "accepted_at": time.time(),
                        "source_identity": source_identity,
                    }
                )
                pr_state["requires_new_strong_round"] = True
                self._bump(pr_state)
                self._write(state)
                return self._snapshot_from_raw(pr_state)
            closure = ClosureCertification(
                head_sha=provenance.head_sha,
                base_sha=provenance.base_sha,
                contract_identity=contract.identity,
                policy_identity=policy.identity,
                references_round_id=references_round_id,
                finding_set_revision=int(pr_state.get("finding_set_revision", 0)),
                bounded=bounded,
                bounded_evidence=bounded_evidence,
                accepted_at=time.time(),
                publication_status=PUBLICATION_PENDING,
                closure_id=uuid.uuid4().hex,
            )
            closures = pr_state.setdefault("closures", [])
            assert isinstance(closures, list)
            closures.append(
                {
                    "head_sha": closure.head_sha,
                    "base_sha": closure.base_sha,
                    "contract_identity": closure.contract_identity,
                    "policy_identity": closure.policy_identity,
                    "references_round_id": closure.references_round_id,
                    "finding_set_revision": closure.finding_set_revision,
                    "bounded": closure.bounded,
                    "bounded_evidence": closure.bounded_evidence,
                    "accepted_at": closure.accepted_at,
                    "publication_status": closure.publication_status,
                    "closure_id": closure.closure_id,
                    "source_identity": source_identity,
                }
            )
            if not outstanding:
                pr_state["accepted_closure_id"] = closure.closure_id

            self._bump(pr_state)
            self._write(state)
            return self._snapshot_from_raw(pr_state)

    def acknowledge_closure_publication(self, pr_number: int, closure_id: str) -> PrReviewCycleSnapshot:
        """Confirm closure publication/bookkeeping and grant authority when all effects are done."""
        with self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.get(self._pr_key(pr_number))
            if not isinstance(pr_state, dict) or pr_state.get("accepted_closure_id") != closure_id:
                raise NotApplicableError("Closure is not the currently accepted closure")
            if pr_state.get("closed") or isinstance(pr_state.get("active_claim"), dict):
                raise NotApplicableError("Closure is no longer applicable")
            closure_raw = next(
                (raw for raw in pr_state.get("closures", []) if isinstance(raw, dict) and raw.get("closure_id") == closure_id),
                None,
            )
            if closure_raw is None:
                raise NotApplicableError("Unknown closure identity")
            round_raw = next(
                (raw for raw in pr_state.get("strong_rounds", []) if isinstance(raw, dict) and raw.get("round_id") == closure_raw["references_round_id"]),
                None,
            )
            if round_raw is None or round_raw.get("publication_status") != PUBLICATION_ACKNOWLEDGED:
                raise NotApplicableError("Strong-audit publication is not yet confirmed")
            ordinary = pr_state.get("ordinary_pass")
            if not isinstance(ordinary, dict) or (ordinary.get("head_sha"), ordinary.get("base_sha"), ordinary.get("contract_identity")) != (closure_raw["head_sha"], closure_raw["base_sha"], closure_raw["contract_identity"]):
                raise NotApplicableError("Closure is stale for the current ordinary PASS")
            closure_raw["publication_status"] = PUBLICATION_ACKNOWLEDGED
            pr_state["completion"] = {
                "head_sha": closure_raw["head_sha"],
                "base_sha": closure_raw["base_sha"],
                "contract_identity": closure_raw["contract_identity"],
                "policy_identity": closure_raw["policy_identity"],
                "basis": "ORDINARY_CLOSURE",
                "accepted_at": time.time(),
                "open_epoch": pr_state.get("open_epoch", 0),
            }
            self._bump(pr_state)
            self._write(state)
            return self._snapshot_from_raw(pr_state)

    def accept_strong_pass_completion(
        self,
        pr_number: int,
        round_id: str,
        expected_version: Optional[int] = None,
    ) -> PrReviewCycleSnapshot:
        """Authorize completion from an accepted, published strong PASS.

        Requires the referenced round to still be the accepted round, carry
        verdict PASS, and have a confirmed publication before merge authority
        is granted (REQ-003).
        """
        with self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.get(self._pr_key(pr_number))
            if not isinstance(pr_state, dict):
                raise NotApplicableError("No review-cycle state exists for this PR")
            self._check_version(pr_state, expected_version)
            if pr_state.get("closed"):
                raise NotApplicableError("Cannot authorize completion for a closed PR")
            if pr_state.get("accepted_strong_round_id") != round_id:
                raise NotApplicableError("Round is not the currently accepted strong round")

            round_raw = None
            for raw_round in pr_state.get("strong_rounds", []) or []:
                assert isinstance(raw_round, dict)
                if raw_round.get("round_id") == round_id:
                    round_raw = raw_round
                    break
            if round_raw is None:
                raise NotApplicableError("Unknown strong-audit round identity")
            if round_raw.get("verdict") != VERDICT_PASS:
                raise NotApplicableError("Referenced round is not a PASS")
            if round_raw.get("publication_status") != PUBLICATION_ACKNOWLEDGED:
                raise NotApplicableError("Strong-audit publication is not yet confirmed")
            if int(round_raw.get("open_epoch", -1)) != int(pr_state.get("open_epoch", 0)):
                raise NotApplicableError("Strong-audit round belongs to a prior PR open epoch")
            if isinstance(pr_state.get("active_claim"), dict):
                raise NotApplicableError("A newer validation attempt is active")
            ordinary = pr_state.get("ordinary_pass")
            if not isinstance(ordinary, dict) or (ordinary.get("head_sha"), ordinary.get("base_sha"), ordinary.get("contract_identity")) != (round_raw.get("head_sha"), round_raw.get("base_sha"), round_raw.get("contract_identity")):
                raise NotApplicableError("Strong PASS is stale for the current ordinary PASS")
            findings = pr_state.get("findings", {})
            if any(isinstance(raw, dict) and raw.get("status") == OPEN for raw in findings.values()):
                raise NotApplicableError("Outstanding findings prevent PASS completion")

            pr_state["completion"] = {
                "head_sha": round_raw["head_sha"],
                "base_sha": round_raw["base_sha"],
                "contract_identity": round_raw["contract_identity"],
                "policy_identity": round_raw["policy_identity"],
                "basis": "STRONG_PASS",
                "accepted_at": time.time(),
                "open_epoch": pr_state.get("open_epoch", 0),
            }
            self._bump(pr_state)
            self._write(state)
            return self._snapshot_from_raw(pr_state)

    def is_completion_authorized(self, pr_number: int, head_sha: str) -> bool:
        """Return whether completion is currently authorized for exactly this head."""
        snapshot = self.snapshot(pr_number)
        if snapshot.closed or snapshot.completion is None:
            return False
        if snapshot.completion.open_epoch != snapshot.open_epoch:
            return False
        return snapshot.completion.head_sha == head_sha

    def mark_closed(self, pr_number: int) -> None:
        """Record that the PR is closed; it grants no dispatch or merge authority."""
        with self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.setdefault(self._pr_key(pr_number), self._default_pr_state(pr_number))
            pr_state["closed"] = True
            self._bump(pr_state)
            self._write(state)

    def mark_reopened(self, pr_number: int) -> None:
        """Record that the PR reopened: any reuse now requires fresh observations.

        Advances the open epoch so a completion or claim accepted under the
        prior opening can never again authorize an effect, even though its
        historical record is retained for audit purposes.
        """
        with self.serialized_transition(), self._locked():
            state = self._read()
            prs = state["prs"]
            assert isinstance(prs, dict)
            pr_state = prs.setdefault(self._pr_key(pr_number), self._default_pr_state(pr_number))
            pr_state["closed"] = False
            pr_state["open_epoch"] = int(pr_state.get("open_epoch", 0)) + 1
            pr_state["ordinary_pass"] = None
            pr_state["active_claim"] = None
            self._bump(pr_state)
            self._write(state)
