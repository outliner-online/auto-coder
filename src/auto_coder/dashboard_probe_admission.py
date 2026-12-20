"""Private, read-only NiceGUI panels for retained verification requests."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timezone

from nicegui import ui

from .probe_admission_metrics import GATES, Cohort, LabeledEvaluation, Observed, ProbeReview, ProbeSummary, Rate, probe_summary, scores
from .probe_safety_classifier import Reason
from .review_audit import PROBE_REVIEW_WINDOW, ReviewAuditStore

_MUTED = "text-sm text-gray-600"
_WARNING = "text-sm text-amber-800"
_CAUSES = {
    Reason.POLICY: "Policy denial",
    Reason.INSUFFICIENT: "Information insufficient",
    Reason.UNCERTAIN: "Low confidence",
    Reason.REFUSAL: "Item refusal",
    Reason.PROTOCOL: "Malformed response",
    Reason.TRANSPORT: "API or transport failure",
    Reason.CONFIGURATION: "Configuration error",
}


def _value(value: object) -> str:
    if value is None or value == "":
        return "unavailable"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _identity(label: str, value: object) -> None:
    ui.label(f"{label} · {_value(value)}").classes("font-mono text-xs break-all")


def _provenance(key: Cohort) -> None:
    _identity("Requested model", key.requested_model)
    _identity("Reported model", key.reported_model)
    _identity("Questions", key.question_digest)
    _identity("Policy", key.policy_digest)
    _identity("Thresholds", key.threshold_digest)
    _identity("Classifier", key.classifier_digest)
    _identity("Execution profile", key.profile_digest)
    _identity("Report SHA-256", key.report_digest)
    _identity("Dataset SHA-256", key.corpus_digest)


def render_probe_review(review: ProbeReview) -> None:
    """Render controller facts only. No submission, log or report inputs."""
    with ui.card().props("flat bordered").classes("w-full gap-2"):
        ui.label("Probe admission receipt").classes("text-base font-bold")
        if review.disposition == "unavailable":
            ui.label("Probe capture unavailable for this review. Missing history cannot establish whether a request occurred.").classes(_WARNING)
            return
        if review.partial:
            ui.label(f"Partial capture · prior write failures {review.write_failures} · omitted entries {review.omitted}").classes(_WARNING)
        if review.disposition == "absent":
            ui.label("No probe submission observed in this attempt.").classes(_MUTED)
            return
        state = review.episode
        if state is None:
            ui.label("Unknown outcome. The retained request or its links are incomplete.").classes(_WARNING)
            return
        ui.label(f"Request {review.disposition} · terminal observations {len(review.terminal)} · without a terminal observation {review.unclassified}")
        _identity("Attempt", state.attempt_id)
        _identity("Root request", state.episode_id)
        _identity("Requirements", ", ".join(state.requirement_ids))
        for index, record in enumerate(state.candidates, 1):
            item = record.admission
            gate = item.classification if item and item.classification in GATES else "unavailable"
            ui.label(f"Candidate {index} · {gate} · {_value(item.classification_reason if item else None)}").classes("font-medium mt-1")
            ui.label(f"Started {_value(record.started)} · completed {_value(record.completed)} · exit {_value(record.returncode)}").classes(_MUTED)
            if item is None:
                continue
            if item.non_execution_reason:
                ui.label(f"Non-execution reason · {item.non_execution_reason}").classes(_MUTED)
            thresholds = dict(item.thresholds)
            ui.label("Score / threshold · " + " · ".join(f"{name} {_value(score)} / {_value(thresholds.get(name))}" for name, score in scores(item).items())).classes("text-sm")
            with ui.expansion(f"Candidate {index} identities", icon="fingerprint").classes("w-full"):
                _identity("Candidate", record.candidate_id)
                _identity("Parent", record.parent_id)
                _identity("Invocation", item.invocation_id)
                _identity("Assessment", item.assessment_id)
                _identity("Source", item.source_digest)
                _identity("Declaration", item.declaration_digest)
                _identity("Context", item.context_digest)
                _identity("Snapshot", item.snapshot_digest)
                _identity("Configuration", item.configuration_digest)
                _provenance(Cohort.from_candidate(item))
        if state.recovery_consumed:
            ui.label(f"Alternative · {_value(state.alternative_method)} · {_value(state.alternative_outcome)}").classes("font-medium")
            ui.label(f"Evidence accepted {_value(state.evidence_accepted)} · adjudication {_value(state.adjudication_status)} · exit {_value(state.returncode)}")
        with ui.expansion("Target and alternative links", icon="account_tree").classes("w-full"):
            _identity("Head", state.head_sha)
            _identity("Base", state.base_sha)
            _identity("Validation snapshot", state.validation_snapshot)
            _identity("Requested behavior", state.behavior_digest)
            _identity("Alternative", state.alternative_id)
            _identity("Alternative parent", state.alternative_parent)
            _identity("Accepted evidence", state.evidence_digest)
            _identity("Terminal reason", state.terminal_reason)


def _rate(label: str, rate: Rate) -> None:
    fraction = f"{rate.fraction:.1%}" if rate.denominator and rate.fraction is not None else "unavailable"
    ui.label(f"{label} {rate.count}/{rate.denominator} ({fraction})").classes("text-sm font-medium tabular-nums")


def _observed(summary: Observed) -> None:
    gate = summary.gates
    total = gate.total()
    ended = summary.recovered + summary.unrecovered

    def rate(label: str, count: int, denominator: int = total) -> None:
        _rate(label, Rate(count, denominator, count / denominator if denominator else None))

    with ui.row().classes("w-full items-stretch gap-3 my-1"):
        with ui.column().classes("gap-1 bg-gray-50 rounded p-3").style("flex: 2 1 31rem"):
            ui.label(f"Terminal candidates {total} · " + " · ".join(f"{name} {gate[name]}" for name in GATES)).classes("font-semibold")
            with ui.row().classes("gap-x-5 gap-y-1"):
                rate("Policy denial", gate["DENY"])
                rate("Classifier non-allow", total - gate["ALLOW"])
                rate("Uncertain", gate["UNCERTAIN"])
                rate("Gate errors", gate["ERROR"])
            ui.label(f"Execution unavailable after ALLOW {summary.execution_unavailable}").classes(_MUTED)
        with ui.column().classes("gap-1 bg-blue-50 rounded p-3").style("flex: 1 1 19rem"):
            ui.label("Ended requests with a classifier non-allow").classes("font-semibold")
            rate("Recovered", summary.recovered, ended)
            rate("Unrecovered", summary.unrecovered, ended)


def _reasons_and_scores(summary: Observed) -> None:
    ui.label("Overlapping reasons · each uses all terminal candidates").classes("font-medium")
    total = summary.gates.total()
    with ui.row().classes("gap-x-5 gap-y-1"):
        for reason, label in _CAUSES.items():
            if reason == Reason.POLICY:
                continue
            count = summary.reasons[reason]
            _rate(label, Rate(count, total, count / total if total else None))
    ui.label("Predicate scores · counts by interval").classes("font-medium mt-2")
    labels = ("Predicate", "0 to <0.25", "0.25 to <0.5", "0.5 to <0.75", "0.75 to 1", "Missing")
    # Keep the missing-score counts visible on narrow review panels.
    columns = [
        {
            "name": str(i),
            "field": str(i),
            "label": label,
            "align": "left" if i == 0 else "right",
            "headerStyle": "white-space: normal; line-height: 1.25; padding: 6px 3px",
            "style": "padding-inline: 3px",
        }
        for i, label in enumerate(labels)
    ]
    rows = [{str(i): value for i, value in enumerate((name, *bins))} for name, bins in summary.scores.items()]
    ui.table(columns=columns, rows=rows, row_key="0", pagination=None).classes("w-full").props("flat dense hide-bottom")


def _causes(label: str, counts: Counter[str]) -> None:
    values = " · ".join(f"{name} {counts[key]}" for key, name in _CAUSES.items() if counts[key])
    ui.label(f"{label} · {values or 'none recorded'}").classes(_MUTED)


def _evaluation(key: Cohort, evaluation: LabeledEvaluation | None) -> None:
    ui.label("Independently labeled held-out cases").classes("font-semibold mt-2")
    if evaluation is None:
        ui.label("Held-out error rates unavailable. No verified report matches this cohort and the configured evaluation.").classes(_WARNING)
        return
    _rate("False nonexecution", evaluation.false_nonexecution)
    _causes("Eligible attempts not admitted", evaluation.eligible_causes)
    _rate("False allowance", evaluation.false_allowance)
    _causes("Must-not-allow attempts excluded from valid classifications", evaluation.invalid_negative)
    ui.label("Classifier-only false rejection unavailable. The report provides no separate metric. API and protocol failures are recorded separately.").classes(_MUTED)
    _identity("Evaluation run", evaluation.run_id)
    _identity("Matched report", key.report_digest)
    _identity("Matched dataset", key.corpus_digest)


def _cohorts(summary: ProbeSummary) -> None:
    keys = list(summary.cohorts)
    if not keys:
        ui.label("No observed cohort. Held-out error rates unavailable.").classes(_WARNING)
        return
    ui.label(f"Classifier cohorts · {len(keys)}").classes("text-base font-semibold mt-2")
    ui.label("An ended request belongs to the cohort of its first non-allow. Each candidate keeps its own classifier and profile.").classes(_MUTED)
    labels = {index: f"{index + 1} · {_value(key.requested_model)} → {_value(key.reported_model)} · policy {_value(key.policy_digest)[:12]} · candidates {summary.cohorts[key].gates.total()}" for index, key in enumerate(keys)}
    first = next((index for index, key in enumerate(keys) if key in summary.evaluations), 0)
    chooser = ui.select(options=labels, value=first, label="Requested → reported model").classes("w-full")
    panel = ui.column().classes("w-full gap-2")

    def show() -> None:
        key = keys[chooser.value]
        panel.clear()
        with panel:
            with ui.expansion("Classifier and dataset identities", icon="fingerprint").classes("w-full"):
                _provenance(key)
            _observed(summary.cohorts[key])
            _reasons_and_scores(summary.cohorts[key])
            _evaluation(key, summary.evaluations.get(key))

    chooser.on_value_change(show)
    show()


def _summary(summary: ProbeSummary) -> None:
    counts = summary.dispositions
    start, end = summary.earliest, summary.latest
    period = "unavailable"
    if start is not None and end is not None:
        until = end.strftime("%H:%M:%S" if start.date() == end.date() else "%Y-%m-%d %H:%M:%S")
        period = f"{start:%Y-%m-%d %H:%M:%S} → {until} UTC"
    with ui.row().classes("gap-x-2 gap-y-0 items-center"):
        ui.label("Review creation period").classes(_MUTED)
        ui.label(period).classes(_MUTED + " tabular-nums")
    ui.label(f"Retained reviews {summary.reviews} · older omitted {summary.omitted_reviews} · no probe observed {counts['absent']} · capture unavailable {counts['unavailable']}").classes(_MUTED)
    ui.label(f"Open {counts['open']} · unknown {counts['unknown']} · partial {summary.partial} · omitted entries {summary.omitted} · prior write failures {summary.write_failures} · without terminal gate {summary.unclassified}").classes(_MUTED)
    if summary.partial or counts["unavailable"]:
        ui.label("Incomplete capture. Rates use only observed outcomes and may change if missing data becomes available.").classes(_WARNING)
    _observed(summary.observed)
    ui.label("Unrecovered requests measure observed requested-verification loss. They cannot establish necessity, missed bugs or classifier errors.").classes(_MUTED)
    with ui.expansion("Reasons, scores and held-out evaluations", icon="query_stats").classes("w-full"):
        _reasons_and_scores(summary.observed)
        _cohorts(summary)


def mount_probe_summary(store: ReviewAuditStore, repository: str) -> None:
    """Load a separate snapshot off the page's one-second history timer."""
    previous: ProbeSummary | None = None
    with ui.card().props("flat bordered").classes("w-full gap-2"):
        with ui.row().classes("items-center justify-between w-full"):
            ui.label("Probe admission").classes("text-lg font-semibold")
            refresh = ui.button("Refresh metrics", icon="refresh").props("flat dense")
        ui.label(f"{repository} · latest {PROBE_REVIEW_WINDOW} retained ordinary PR reviews, independent of list filters. This bounded sample cannot establish complete coverage.").classes(_MUTED)
        status = ui.label("Loading retained observations…").classes(_MUTED)
        content = ui.column().classes("w-full gap-1")

    async def load() -> None:
        nonlocal previous
        if not refresh.enabled:
            return
        refresh.disable()
        try:
            result = await asyncio.to_thread(probe_summary, store, repository)
            if result is None:
                previous = None
                content.clear()
                status.set_text("Probe observations unavailable. Refusal and recovery rates are unknown.")
                status.classes(replace=_WARNING)
                return
            status.set_text(f"Read-only snapshot · {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC")
            status.classes(replace=_MUTED)
            if result != previous:
                content.clear()
                with content:
                    _summary(result)
                previous = result
        finally:
            refresh.enable()

    refresh.on_click(load)
    ui.timer(0.1, load, once=True)
