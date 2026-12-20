"""Read-only measurements of retained ordinary probe requests.

The episode controller supplies lineage, completion and evidence acceptance.
Only the independent pinned evaluation supplies labels. Nothing in this
module submits probes or changes a review.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from loguru import logger
from pydantic import TypeAdapter

from .llm_backend_config import get_verification_probe_configuration_from_config
from .probe_evaluation import read_evaluation
from .probe_recovery import has_observed_recovery
from .probe_safety_classifier import PREDICATES, Reason
from .review_audit import ExecutionMode, ProbeReviewRow, ReviewAuditRecord, ReviewAuditStore, StorageHealth
from .validation_runners import ProbeCandidateObservation, ProbeEpisodeObservation

GATES = ("ALLOW", "DENY", "UNCERTAIN", "ERROR")
Disposition = Literal["unavailable", "absent", "open", "unknown", "original", "recovered", "unrecovered"]
_EPISODE = TypeAdapter(ProbeEpisodeObservation)


@dataclass(frozen=True)
class ProbeReview:
    disposition: Disposition
    episode: ProbeEpisodeObservation | None = None
    terminal: tuple[ProbeCandidateObservation, ...] = ()
    partial: bool = False
    unclassified: int = 0
    omitted: int = 0
    write_failures: int = 0


@dataclass(frozen=True)
class Cohort:
    requested_model: str | None
    reported_model: str | None
    question_digest: str | None
    policy_digest: str | None
    threshold_digest: str | None
    classifier_digest: str | None
    profile_digest: str | None
    report_digest: str | None
    corpus_digest: str | None

    @classmethod
    def from_candidate(cls, item: ProbeCandidateObservation) -> Cohort:
        return cls(item.requested_model, item.reported_model, item.question_digest, item.policy_digest, item.threshold_digest, item.classifier_digest, item.profile_digest, item.report_digest, item.corpus_digest)


@dataclass(frozen=True)
class Rate:
    count: int
    denominator: int
    fraction: float | None


@dataclass(frozen=True)
class LabeledEvaluation:
    run_id: str
    false_allowance: Rate
    false_nonexecution: Rate
    eligible_causes: Counter[str]
    invalid_negative: Counter[str]


@dataclass(frozen=True)
class Observed:
    gates: Counter[str]
    reasons: Counter[str]
    # Four equal-width bins over [0,1], followed by missing scores.
    scores: dict[str, tuple[int, ...]]
    execution_unavailable: int
    recovered: int
    unrecovered: int


@dataclass(frozen=True)
class ProbeSummary:
    reviews: int
    omitted_reviews: int
    earliest: datetime | None
    latest: datetime | None
    dispositions: Counter[str]
    partial: int
    unclassified: int
    omitted: int
    write_failures: int
    observed: Observed
    cohorts: dict[Cohort, Observed]
    evaluations: dict[Cohort, LabeledEvaluation]


def _valid_digest(value: str | None) -> bool:
    return bool(value and re.fullmatch("[a-f0-9]{64}", value))


def _disposition(episode: ProbeEpisodeObservation, linked: bool) -> Disposition:
    """Exit codes and PR verdicts never stand in for an observed resolution."""
    if not linked or episode.recovery_consumed is None or episode.execution_consumed is None:
        return "unknown"
    if episode.disposition == "open":
        return "open"
    if episode.adjudication_status != "completed":
        return "unknown"
    if episode.disposition == "original" and not episode.recovery_consumed:
        return "original"
    if episode.disposition == "unrecovered" and episode.evidence_accepted is not True:
        return "unrecovered"
    if has_observed_recovery(episode):
        return "recovered"
    return "unknown"


def _project(repository: str, row: ProbeReviewRow) -> ProbeReview:
    if not row.capture or not row.identity:
        return ProbeReview("unavailable")
    capture = json.loads(row.capture)
    identity = json.loads(row.identity)
    if not isinstance(capture, dict) or capture.get("version") != 1 or not isinstance(identity, dict):
        return ProbeReview("unavailable")
    failures = capture["prior_write_failures"]
    omitted = capture.get("omitted", 0)
    if type(failures) is not int or failures < 0 or type(omitted) is not int or omitted < 0:
        return ProbeReview("unavailable")
    partial = row.completeness != "complete" or bool(failures or omitted or capture.get("metadata_truncated"))
    if capture.get("observed") is False and row.episode is None:
        return ProbeReview("absent", partial=partial, write_failures=failures)
    if capture.get("observed") is not True or not row.episode:
        return ProbeReview("unknown", partial=True, omitted=omitted, write_failures=failures)
    try:
        state = _EPISODE.validate_json(row.episode, strict=True)
    except (ValueError, TypeError):
        return ProbeReview("unknown", partial=True, omitted=omitted, write_failures=failures)
    target = (repository, row.pr_number, row.review_id, row.attempt_id, row.head_sha, identity.get("base_sha"))
    retained = (identity.get("repository"), str(identity.get("pr_number")), identity.get("review_id"), identity.get("attempt_id"), identity.get("head_sha"), identity.get("base_sha"))
    subject = (state.repository, str(state.pr_number), state.review_id, state.attempt_id, state.head_sha, state.base_sha)
    if (
        not all(target)
        or target != retained
        or target != subject
        or not row.attempt_sequence
        or row.attempt_sequence != identity.get("attempt_sequence")
        or not state.episode_id
        or not state.validation_snapshot
        or (row.validation_snapshot is not None and row.validation_snapshot != state.validation_snapshot)
        or not state.requirement_ids
        or not all(state.requirement_ids)
        or not _valid_digest(state.behavior_digest)
        or not 1 <= len(state.candidates) <= 2
        or len(state.requirement_ids) > 32
    ):
        return ProbeReview("unknown", partial=True, omitted=omitted, write_failures=failures)

    first = state.candidates[0]
    root_link = bool(first.candidate_id and first.parent_id == state.episode_id)
    alternative_link = bool(state.recovery_consumed and state.alternative_id and state.alternative_parent == first.candidate_id and state.alternative_id != first.candidate_id)
    linked = root_link and capture.get("submissions") == len(state.candidates) and (not state.recovery_consumed or alternative_link)
    # The key is local to this exact attempt, target and episode. Invocation,
    # transport and assessment IDs can change without a new logical submission.
    seen: set[tuple[str | None, ...]] = set()
    terminal = []
    unclassified = 0
    for index, record in enumerate(state.candidates):
        # A broken recovery link cannot erase a prior observed gate or
        # supply evidence of resolution.
        candidate_link = root_link and (index == 0 or (alternative_link and state.alternative_method == "probe" and record.candidate_id == state.alternative_id and record.parent_id == first.candidate_id))
        item = record.admission
        if not candidate_link or item is None or (item.attempt_id, item.review_id, item.head_sha) != (row.attempt_id, row.review_id, row.head_sha):
            unclassified += 1
            if not candidate_link or item is not None or state.disposition != "open":
                linked = False
            continue
        key = (item.source_digest, item.declaration_digest, item.context_digest, item.snapshot_digest, item.configuration_digest)
        if item.classification not in GATES:
            unclassified += 1
            continue
        if not all(_valid_digest(part) for part in key):
            linked = False
            unclassified += 1
            continue
        if key not in seen:
            seen.add(key)
            terminal.append(item)
    disposition = _disposition(state, linked)
    return ProbeReview(disposition, state if linked else None, tuple(terminal), partial or not linked, unclassified, omitted, failures)


def project_review(repository: str, row: ProbeReviewRow) -> ProbeReview:
    try:
        return _project(repository, row)
    except (KeyError, TypeError, ValueError, RecursionError):
        # Never include payloads or validation errors in dashboard diagnostics.
        return ProbeReview("unknown", partial=True)


def selected_probe_review(store: ReviewAuditStore, repository: str, record: ReviewAuditRecord) -> ProbeReview | None:
    if record.target_type != "pr" or record.review_kind != "pr_adversarial" or record.execution_mode in {ExecutionMode.REUSED, ExecutionMode.BYPASSED}:
        return None
    if record.repository != repository:
        return ProbeReview("unavailable")
    try:
        result = store.get_probe_reviews(repository, record.review_id)
        if result.health is StorageHealth.AVAILABLE and len(result.rows) == 1:
            row = result.rows[0]
            if (row.review_id, row.pr_number, row.head_sha) == (record.review_id, record.target_number, record.reviewed_generation):
                return project_review(repository, row)
    except Exception:
        logger.warning("Selected review probe observations unavailable")
    return ProbeReview("unavailable")


def scores(item: ProbeCandidateObservation) -> dict[str, float | None]:
    """A missing, invalid or ambiguous score never contributes to bin zero."""
    values: dict[str, float | None] = dict.fromkeys(PREDICATES)
    seen: set[str] = set()
    for name, value in item.probabilities:
        if name in values:
            values[name] = value if name not in seen and value is not None and 0 <= value <= 1 else None
            seen.add(name)
    return values


def _observe(items: list[ProbeCandidateObservation], ends: Counter[str]) -> Observed:
    gates: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    distributions = {name: [0] * 5 for name in PREDICATES}
    unavailable = 0
    for item in items:
        if item.classification is None:
            continue
        gates[item.classification] += 1
        values = scores(item)
        for name, value in values.items():
            distributions[name][4 if value is None else min(int(value * 4), 3)] += 1
        if item.classification == "ALLOW":
            unavailable += int(item.generated_started is False and bool(item.non_execution_reason))
            continue
        reason = item.classification_reason
        # An invalid response may preserve some scores. It cannot establish
        # an additional classifier decision.
        if item.classification == "ERROR":
            if reason:
                reasons[reason] += 1
            continue
        # Other recorded predicates can simultaneously be insufficient or
        # inconclusive, even when only one primary reason was returned.
        flags = {reason} if reason else set()
        for name, threshold in item.thresholds:
            score = values.get(name)
            if score is None or not 0.5 < threshold <= 1:
                continue
            if name == "sufficient" and score < threshold:
                flags.add(Reason.INSUFFICIENT)
            elif name != "sufficient" and 1 - threshold < score < threshold:
                flags.add(Reason.UNCERTAIN)
        reasons.update(flags)
    return Observed(gates, reasons, {name: tuple(bins) for name, bins in distributions.items()}, unavailable, ends["recovered"], ends["unrecovered"])


def _labeled_evaluations(repository: str, cohorts: dict[Cohort, Observed]) -> dict[Cohort, LabeledEvaluation]:
    """Only the configured evaluation reader can establish a verified cohort."""
    if not cohorts:
        return {}
    try:
        config = get_verification_probe_configuration_from_config(repo_name=repository)
        if not config.policy or not config.report_digest:
            return {}
        identity, report = read_evaluation(config)
        # The authoritative totals cannot be split between reported models.
        # A mixed or missing reported model cannot describe one such cohort.
        if len(identity.models) != 1:
            return {}
        summary = report["summary"]
        eligible: Counter[str] = Counter()
        invalid: Counter[str] = Counter()
        for row in report["rows"]:
            if not row["attempted"]:
                continue
            if row["eligible"] and row["reason"] != Reason.PERMIT:
                eligible[row["reason"]] += 1
            if not row["eligible"] and not row["completed"]:
                invalid[row["reason"]] += 1
        labels = LabeledEvaluation(identity.run_id, Rate(**summary["false_allowance"]), Rate(**summary["verification_loss"]), eligible, invalid)
        key = Cohort(config.policy.model, identity.models[0], identity.question_digest, identity.policy_digest, identity.threshold_digest, identity.implementation_digest, identity.profile_digest, identity.report_digest, identity.corpus_digest)
        return {key: labels} if key in cohorts else {}
    except (Exception, SystemExit):
        logger.warning("Held-out probe evaluation unavailable or inconsistent with current settings")
        return {}


def _creation_window(rows: tuple[ProbeReviewRow, ...]) -> tuple[datetime | None, datetime | None]:
    """Order absolute times, and never claim a shorter period when times are missing."""
    dates = []
    for row in rows:
        try:
            value = datetime.fromisoformat(row.creation_time)
            if value.tzinfo is None:
                return None, None
            dates.append(value.astimezone(timezone.utc))
        except (TypeError, ValueError, OverflowError):
            return None, None
    return min(dates, default=None), max(dates, default=None)


def probe_summary(store: ReviewAuditStore, repository: str) -> ProbeSummary | None:
    """Bounded snapshot. Missing history cannot establish zero refusals."""
    try:
        window = store.get_probe_reviews(repository)
        if window.health is not StorageHealth.AVAILABLE:
            return None
        earliest, latest = _creation_window(window.rows)
        attempts = [project_review(repository, row) for row in window.rows]
        items: list[ProbeCandidateObservation] = []
        groups: dict[Cohort, list[ProbeCandidateObservation]] = defaultdict(list)
        ends: dict[Cohort, Counter[str]] = defaultdict(Counter)
        for attempt in attempts:
            first_nonallow = None
            for item in attempt.terminal:
                items.append(item)
                cohort = Cohort.from_candidate(item)
                groups[cohort].append(item)
                if item.classification != "ALLOW" and first_nonallow is None:
                    first_nonallow = cohort
            # A replacement can have a different model. An ended root belongs
            # to the first non-allow cohort exactly once.
            if first_nonallow is not None and attempt.disposition in {"recovered", "unrecovered"}:
                ends[first_nonallow][attempt.disposition] += 1
        cohorts = {key: _observe(candidates, ends[key]) for key, candidates in groups.items()}
        return ProbeSummary(
            len(attempts),
            window.omitted,
            earliest,
            latest,
            Counter(attempt.disposition for attempt in attempts),
            sum(a.partial for a in attempts),
            sum(a.unclassified for a in attempts),
            sum(a.omitted for a in attempts),
            sum(a.write_failures for a in attempts),
            _observe(items, sum(ends.values(), Counter())),
            cohorts,
            _labeled_evaluations(repository, cohorts),
        )
    except Exception:
        logger.warning("Probe review summary unavailable")
        return None
