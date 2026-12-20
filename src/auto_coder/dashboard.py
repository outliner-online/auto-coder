"""
Dashboard module for Auto-Coder using NiceGUI.
"""

import asyncio
import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import FastAPI
from nicegui import ui

from . import dashboard_slots
from .automation_engine import AutomationEngine
from .dashboard_adjudication_ui import register_adjudication_page
from .dashboard_detail import (
    DetailSelection,
    SelectionMode,
    build_observed_path_diagram,
    events_for_execution,
    evidence_rows,
    execution_finished_event,
    execution_start_event_present,
    executions_for_item,
    format_fact_value,
    is_resolvable_item_number,
    is_supported_item_type,
    resolve_selected_execution,
    unscoped_events_for_item,
)
from .dashboard_probe_admission import mount_probe_summary, render_probe_review
from .dashboard_repo_jobs import RepoJobPageState, facts_rows, observation_time, pending_observations, select_execution, selected_observations, status_text
from .dashboard_reviews import list_row, record_signature, selection_error
from .execution_trace import get_trace_collector
from .implementation_slots import ImplementationSlotSnapshot, ImplementationSlotSnapshotUnavailable
from .logger_config import get_logger
from .open_target_observations import open_targets_notice
from .probe_admission_metrics import ProbeReview, selected_probe_review
from .repo_job_trace import (
    RepoJobKind,
    RepoJobSnapshot,
    executions_for_target,
    get_repo_job_trace_collector,
    observations_for_execution,
    resolve_repo_job_target,
)
from .review_audit import ReviewAuditRecord, ReviewAuditStore, StorageHealth
from .trace_logger import get_trace_logger

logger = get_logger(__name__)


def prepare_log_rows(logs: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Format logs for display in the dashboard table, reversed (newest first)."""
    rows = []
    # Reverse logs to show newest first
    for log in reversed(logs):
        dt = datetime.fromtimestamp(log["timestamp"]).strftime("%H:%M:%S")
        rows.append(
            {
                "time": dt,
                "category": log["category"],
                "message": log["message"],
                "details": str(log.get("details", "")),
            }
        )
    return rows


def init_dashboard(app: FastAPI, engine: AutomationEngine, repo_name: str) -> None:
    """Initialize the dashboard and mount it to the FastAPI app.

    ``repo_name`` is the single repository this daemon process (and hence
    this dashboard) is scoped to; detail views select diagnostic evidence
    for exactly that repository (REQ-001) rather than any repository an
    incoming request happens to name.
    """

    review_store = ReviewAuditStore()
    register_adjudication_page(repo_name)

    def render_review(record: ReviewAuditRecord, container: Any, probe: ProbeReview | None) -> None:
        """Render retained values as inert text; only recorded IDs are linked."""
        container.clear()
        with container:
            ui.label(f"Review ID: {record.review_id}").classes("font-mono text-sm")
            ui.label(f"{record.repository} · {record.target_type} #{record.target_number} · {record.review_kind}")
            ui.label(f"Created/observed: {record.creation_time}; lifecycle: {record.lifecycle.value}; mode: {record.execution_mode.value}")
            ui.label(f"Latest recorded verdict: {record.native_verdict or 'unavailable'} (historical evidence, not current authorization)").classes("font-bold")
            ui.label(f"Reviewed generation: {record.reviewed_generation or 'unavailable'}").classes("font-mono text-sm")
            ui.label(f"Policy identity: {record.policy_identity or 'unavailable'}").classes("font-mono text-sm")
            if record.source_review_id:
                ui.link(f"Reused from {record.source_review_id}", f"/detail/{record.target_type}/{record.target_number}?review_id={record.source_review_id}")
            elif record.execution_mode.value == "REUSED":
                ui.label("Reuse source provenance unavailable (legacy record).").classes("text-amber-600")
            if probe is not None:
                render_probe_review(probe)
            ui.label("Normalized report").classes("font-bold mt-2")
            ui.code(json.dumps(record.native_report, indent=2, sort_keys=True, default=str) if record.native_report is not None else "Report unavailable")
            ui.label("Backend interactions").classes("font-bold mt-2")
            if not record.interactions:
                ui.label("No new LLM execution was recorded.")
            for interaction in record.interactions:
                ui.label(
                    f"{interaction.interaction_id}: {interaction.completion_status}; "
                    f"backend={interaction.backend_alias or interaction.backend_type or 'unavailable'}, "
                    f"provider={interaction.provider_alias or 'unavailable'}, requested model={interaction.requested_model or 'unavailable'}, "
                    f"reported model={interaction.reported_model or 'unavailable'}; {interaction.start_time} → {interaction.end_time or 'unfinished/unknown'}"
                ).classes("text-sm")
            ui.label("Recorded effects/dispositions").classes("font-bold mt-2")
            if not record.effects:
                ui.label("No persistence/application/publication effect was recorded.")
            for effect in record.effects:
                ui.label(f"{effect.observation_time}: {effect.disposition} — {json.dumps(effect.details, sort_keys=True, default=str)}").classes("text-sm")
            ui.label("Execution Trace is process-local and separate; trace evidence may be unavailable after eviction or restart.").classes("text-xs text-gray-500 mt-2")

    @ui.page("/")
    def main_page() -> None:
        ui.label("Auto-Coder Dashboard").classes("text-2xl font-bold mb-4")
        ui.link("LLM Reviews — retained repository history", "/reviews").classes("text-lg text-blue-600 font-bold mb-4")
        ui.link("Dependency Rescan — repository job diagnostics", "/jobs/dependency-rescan").classes("text-lg text-blue-600 font-bold mb-4")

        # Search Section
        ui.label("Search").classes("text-xl font-bold mt-4")
        with ui.row().classes("gap-2 items-center"):
            search_type = ui.select(["pr", "issue"], value="pr", label="Type").classes("w-32")
            search_number = ui.number(label="Number", value=1, format="%.0f").classes("w-32")
            ui.button("Go", on_click=lambda: ui.navigate.to(f"/detail/{search_type.value}/{int(search_number.value)}"))

        # Active Workers Section
        ui.label("Active Workers").classes("text-xl font-bold mt-4")
        workers_container = ui.row().classes("w-full gap-4")

        # Implementation Slots Section (Issue #1993).
        #
        # This is a distinct observation from Active Workers/Queue above: a
        # remote handoff or a retained PR can occupy a durable implementation
        # slot after every local worker for it has gone idle, so occupancy is
        # read from the controller's own slot-snapshot boundary
        # (`AutomationEngine.get_implementation_slot_snapshot`), not derived
        # from local worker/queue state (REQ-001). The panel refreshes
        # independently of `refresh_status()` below, in its own background
        # thread via `asyncio.to_thread`, so a slow or lock-contended
        # observation cannot block this page's event loop or the Workers/
        # Queue/Open Items refresh (REQ-005, REQ-006).
        ui.label("Implementation Slots").classes("text-xl font-bold mt-4")
        slots_banner = ui.label("Loading implementation slot occupancy...").classes("text-sm text-gray-500 mb-1")
        slots_summary_row = ui.row().classes("w-full gap-6 items-center mb-2")
        slots_owners_container = ui.column().classes("w-full gap-2")

        slots_state: Dict[str, Any] = {"refreshing": False, "known": None}
        slots_cache: Dict[str, Any] = {}
        slots_elements: Dict[str, Any] = {}

        def render_owner_card_body(row: dashboard_slots.SlotOwnerRow) -> None:
            with ui.row().classes("items-center gap-3"):
                ui.link(f"{row.kind.capitalize()} #{row.number}", row.detail_path).classes("text-blue-500 font-bold")
                class_classes = "text-xs uppercase font-bold " + ("text-red-600" if row.class_label == "emergency" else "text-gray-500")
                ui.label(row.class_label).classes(class_classes)
                if row.capacity_parked:
                    ui.label("Slot released while paused").classes("text-xs text-gray-600")
            if row.executions:
                for execution in row.executions:
                    ui.label(f"Execution {execution.execution_id} (pid: {execution.pid_display}, started_at: {execution.started_at_display})").classes("text-xs font-mono text-gray-600")
            else:
                ui.label("No recorded executions").classes("text-xs text-gray-400")
            if row.implementation_prs:
                with ui.row().classes("gap-2 items-center"):
                    ui.label("Implementation PRs:").classes("text-xs text-gray-500")
                    for pr_number in row.implementation_prs:
                        ui.link(f"#{pr_number}", f"/detail/pr/{pr_number}").classes("text-xs text-blue-500")
            if row.provider_sessions:
                # Rendered as plain label text (never as a link or
                # interpreted markup): a provider session identifier is
                # opaque recorded evidence, not a navigable trace id
                # (REQ-003, AS-006).
                ui.label("Provider sessions: " + ", ".join(row.provider_sessions)).classes("text-xs font-mono text-gray-600")
            ui.label(f"admission_pending: {row.admission_pending_display}; admission_established: {row.admission_established_display}").classes("text-xs text-gray-500")

        def create_owner_card(row: dashboard_slots.SlotOwnerRow) -> Any:
            card = ui.card().classes("w-full")
            with card:
                render_owner_card_body(row)
            return card

        def update_owner_card(card: Any, row: dashboard_slots.SlotOwnerRow) -> None:
            card.clear()
            with card:
                render_owner_card_body(row)

        def sync_owners(rows: tuple) -> None:
            # Owners are patched by key, not rebuilt wholesale on every
            # tick: an owner whose row is unchanged keeps its exact DOM
            # node, and one owner's new membership/execution never tears
            # down a sibling owner's card (REQ-005). A full rebuild of
            # `slots_owners_container` only happens when the set or order
            # of owner keys itself changes (admission/release, or the
            # panel's very first data), matching the snapshot's own stable
            # (kind, number) sort order.
            current_keys = tuple(row.key for row in rows)
            if current_keys != slots_cache.get("owner_keys"):
                slots_owners_container.clear()
                slots_elements.clear()
                with slots_owners_container:
                    if not rows:
                        ui.label("No recorded implementation owners (known empty store).").classes("text-gray-400")
                    else:
                        for row in rows:
                            slots_elements[row.key] = create_owner_card(row)
                slots_cache["owner_keys"] = current_keys
            else:
                previous_rows_by_key = slots_cache.get("rows_by_key", {})
                for row in rows:
                    if previous_rows_by_key.get(row.key) != row:
                        update_owner_card(slots_elements[row.key], row)
            slots_cache["rows_by_key"] = {row.key: row for row in rows}

        def render_summary(summary: dashboard_slots.SlotPanelSummary, stale: bool, diagnostic: Optional[str]) -> None:
            # The summary row (repository/source/counters) is only cleared
            # and rebuilt when those values actually change; the banner text
            # is cheap to update every tick via `set_text`. Neither touches
            # `slots_owners_container`, so an unchanged successful snapshot --
            # or a stale-but-otherwise-unchanged one -- never rebuilds owner
            # rows or resets page scroll (REQ-005).
            summary_sig = (summary.repository, summary.storage_path, summary.normal_used, summary.normal_limit, summary.normal_available, summary.emergency_usage)
            if summary_sig != slots_cache.get("summary_sig"):
                slots_summary_row.clear()
                with slots_summary_row:
                    ui.label(f"Repository: {summary.repository}").classes("text-sm")
                    ui.label(f"Source: {summary.storage_path}").classes("text-xs text-gray-500 font-mono")
                    ui.label(f"Normal: {summary.normal_used}/{summary.normal_limit} used, {summary.normal_available} available").classes("text-sm font-bold")
                    ui.label(f"Emergency: {summary.emergency_usage}").classes("text-sm")
                slots_cache["summary_sig"] = summary_sig
            if stale:
                slots_banner.set_text(f"STALE - last successful observation {summary.observed_at_display}; current refresh unavailable: {diagnostic}")
                slots_banner.classes(replace="text-sm text-red-600 font-bold mb-1")
            else:
                slots_banner.set_text(f"Implementation slots as of {summary.observed_at_display} (local recorded evidence, not live GitHub/provider status).")
                slots_banner.classes(replace="text-sm text-gray-500 mb-1")

        def render_known(snapshot: ImplementationSlotSnapshot, stale: bool, diagnostic: Optional[str]) -> None:
            # Both pure projections are computed FIRST, before either one
            # touches the DOM: a failure in either (not just a storage read
            # failure) then fails atomically, before `sync_owners` has
            # mutated any owner row -- never leaving a partially-updated
            # DOM mixing old and new state (REQ-004, REQ-006).
            rows = dashboard_slots.owner_rows(snapshot)
            summary = dashboard_slots.summarize(snapshot)
            slots_cache["panel_mode"] = "known"
            sync_owners(rows)
            render_summary(summary, stale, diagnostic)

        def render_never_known(diagnostic: str) -> None:
            # Before any successful observation: an explicit unavailable
            # status only, never a fabricated zero/free capacity or an
            # empty-success message (REQ-004).
            slots_banner.set_text(f"Implementation slot occupancy unavailable: {diagnostic}")
            slots_banner.classes(replace="text-sm text-red-600 font-bold mb-1")
            if slots_cache.get("panel_mode") != "never-known":
                slots_summary_row.clear()
                slots_owners_container.clear()
                slots_elements.clear()
                slots_cache["panel_mode"] = "never-known"
                slots_cache["owner_keys"] = None
                slots_cache["rows_by_key"] = {}
                slots_cache["summary_sig"] = None

        def safe_apply_unavailable(diagnostic: str) -> None:
            # A rendering failure while displaying the unavailable/stale
            # state itself must not be able to escape the refresh timer
            # either (REQ-006): this is the last line of defense, so it
            # only logs rather than re-raising.
            known = slots_state["known"]
            try:
                if known is None:
                    render_never_known(diagnostic)
                else:
                    # A read/validation/contention failure after a
                    # successful observation preserves that entire
                    # last-known snapshot (rows and counters together) with
                    # a stale indication; the last-successful observation
                    # time is never advanced here (REQ-004).
                    render_known(known, stale=True, diagnostic=diagnostic)
            except Exception:
                logger.exception("Implementation Slots panel: failed to render unavailable/stale state")
                # Last resort: even if the fuller re-render above itself
                # failed, the banner text alone must still reach the user
                # as a diagnostic (REQ-006) rather than silently keeping
                # whatever text happened to be displayed before.
                try:
                    slots_banner.set_text(f"Implementation slot panel error: {diagnostic}")
                    slots_banner.classes(replace="text-sm text-red-600 font-bold mb-1")
                except Exception:
                    logger.exception("Implementation Slots panel: failed to render the fallback banner text")

        def safe_apply_known(observation: ImplementationSlotSnapshot) -> None:
            # `slots_state["known"]` only advances to `observation` after
            # `render_known` completes successfully -- a rendering/
            # projection failure partway through (owner rows updated, then
            # the summary/banner update raises, say) must not promote a
            # partially-rendered snapshot to "last known", and must remain
            # a slot-panel diagnostic rather than escaping this timer
            # callback and disturbing the rest of the page (REQ-004, REQ-006).
            try:
                render_known(observation, stale=False, diagnostic=None)
            except Exception as exc:
                logger.exception("Implementation Slots panel: failed to render a known snapshot")
                safe_apply_unavailable(f"slot panel rendering failed: {exc}")
                return
            slots_state["known"] = observation

        async def refresh_slots() -> None:
            # At most one observation request in flight per mounted page: a
            # timer tick that lands while the previous one is still awaiting
            # its background thread is a no-op, so refresh ticks never queue
            # up or apply out of order (REQ-005). Nothing in this function
            # body may raise past this `try`: an observation or rendering
            # failure must remain a slot-panel diagnostic, never propagate
            # into the timer/page or pause the independent Workers/Queue/
            # Open Items refresh (REQ-006).
            if slots_state["refreshing"]:
                return
            slots_state["refreshing"] = True
            try:
                try:
                    observation = await asyncio.to_thread(engine.get_implementation_slot_snapshot, repo_name)
                except Exception as exc:
                    safe_apply_unavailable(f"slot observation raised: {exc}")
                    return
                if isinstance(observation, ImplementationSlotSnapshot):
                    safe_apply_known(observation)
                elif isinstance(observation, ImplementationSlotSnapshotUnavailable):
                    safe_apply_unavailable(observation.diagnostic)
                else:
                    safe_apply_unavailable("implementation slot observation returned an unrecognized result")
            finally:
                slots_state["refreshing"] = False

        # Populates on initial load (immediate=True, the default) and every
        # second thereafter, independently of `refresh_status()` below.
        ui.timer(1.0, refresh_slots)

        # Queue Section
        ui.label("Queue").classes("text-xl font-bold mt-4")
        queue_container = ui.column().classes("w-full gap-2")

        # Open Issues/PRs Section
        ui.label("Open Issues/PRs").classes("text-xl font-bold mt-4")
        open_items_container = ui.column().classes("w-full gap-2")

        def refresh_status() -> None:
            status = engine.get_status()

            # Update Workers
            workers_container.clear()
            with workers_container:
                active_workers = status.get("active_workers", {})
                if not active_workers:
                    ui.label("No active workers")
                else:
                    for wid, worker_data in active_workers.items():
                        with ui.card().classes("w-64"):
                            ui.label(f"Worker {wid}").classes("font-bold")
                            if worker_data:
                                item_type = worker_data.get("type", "")
                                item_number = worker_data.get("number")
                                if item_type == "dependency" and item_number == 1:
                                    ui.link("Dependency Rescan", "/jobs/dependency-rescan").classes("text-blue-500 font-bold")
                                elif is_supported_item_type(item_type) and is_resolvable_item_number(item_number):
                                    ui.link(f"{item_type.capitalize()} #{item_number}", f"/detail/{item_type}/{item_number}").classes("text-blue-500 font-bold")
                                else:
                                    ui.label("Unsupported internal work item").classes("text-amber-600 font-bold")
                                ui.label(worker_data.get("title", "No Title")).classes("text-sm text-gray-500 truncate")
                            else:
                                ui.label("Idle").classes("text-gray-400")

            # Update Queue
            queue_container.clear()
            with queue_container:
                queue_items = status.get("queue_items", [])
                if not queue_items:
                    ui.label("Queue is empty")
                else:
                    # Header for queue table
                    with ui.row().classes("w-full font-bold border-b"):
                        ui.label("Type").classes("w-20")
                        ui.label("Number").classes("w-20")
                        ui.label("Priority").classes("w-20")
                        ui.label("Title").classes("flex-grow")

                    for item in queue_items:
                        with ui.row().classes("w-full border-b py-2 items-center"):
                            item_type = item.get("type", "")
                            item_number = item.get("number")
                            if item_type == "dependency" and item_number == 1:
                                ui.label("Job").classes("w-20")
                                ui.link("Rescan", "/jobs/dependency-rescan").classes("w-20 text-blue-500")
                            else:
                                ui.label(item_type.capitalize()).classes("w-20")
                                if is_supported_item_type(item_type) and is_resolvable_item_number(item_number):
                                    ui.link(f"#{item_number}", f"/detail/{item_type}/{item_number}").classes("w-20 text-blue-500")
                                else:
                                    ui.label("Invalid").classes("w-20 text-amber-600")
                            ui.label(str(item.get("priority"))).classes("w-20")
                            ui.label(item.get("title", "")).classes("flex-grow truncate")

            # Update Open Issues/PRs
            open_items_container.clear()
            with open_items_container:
                open_items = status.get("open_items", [])
                ui.label(open_targets_notice(status.get("open_target_observation", {}), empty=not open_items))
                if open_items:
                    # Header for table
                    with ui.row().classes("w-full font-bold border-b"):
                        ui.label("Type").classes("w-20")
                        ui.label("Number").classes("w-20")
                        ui.label("Status").classes("w-48")
                        ui.label("Created At").classes("w-48")
                        ui.label("Title").classes("flex-grow")

                    for item in open_items:
                        with ui.row().classes("w-full border-b py-2 items-center"):
                            item_type = item.get("type", "")
                            item_number = item.get("number")
                            status_str = item.get("status", "Unknown")
                            created_at = item.get("created_at", "")
                            # Format created_at slightly nicer if it's ISO
                            if created_at and "T" in created_at:
                                try:
                                    created_at = created_at.split("T")[0]  # Just date
                                except Exception:
                                    pass

                            ui.label(item_type.capitalize()).classes("w-20")
                            ui.link(f"#{item_number}", f"/detail/{item_type}/{item_number}").classes("w-20 text-blue-500")

                            # Colorize status
                            status_color = "text-black"
                            if "Processing" in status_str:
                                status_color = "text-green-600 font-bold"
                            elif "Queued" in status_str:
                                status_color = "text-blue-600"

                            ui.label(status_str).classes(f"w-48 {status_color}")
                            ui.label(created_at).classes("w-48 text-sm text-gray-500")
                            ui.label(item.get("title", "")).classes("flex-grow truncate")

        # Initial load
        refresh_status()

        # Auto-refresh every 1 second
        ui.timer(1.0, refresh_status)

    @ui.page("/reviews")
    def reviews_page() -> None:
        ui.label("LLM Reviews").classes("text-2xl font-bold mb-2")
        ui.label("Durable local history; latest means latest recorded, not currently authoritative.").classes("text-sm text-gray-500")
        ui.link("Back to Dashboard", "/").classes("text-blue-500")
        mount_probe_summary(review_store, repo_name)
        with ui.row().classes("items-end gap-2"):
            target_type = ui.select(["", "issue", "pr"], value="", label="Exact target type")
            target_number = ui.input(label="Exact target number")
            review_kind = ui.select(["", "issue_specification", "issue_decomposition", "pr_adversarial"], value="", label="Review kind")
            page_size = ui.number(label="Page size (1–200)", value=50, min=1, max=200, format="%.0f")
        banner = ui.label("Loading retained review history...")
        rows_container = ui.column().classes("w-full")
        report_container = ui.column().classes("w-full border-t mt-4 pt-4")
        state: Dict[str, Any] = {"high_water": None, "before": None, "pinned_snapshot": False, "last_ok": None, "signature": None, "selected": None, "refreshing": False}

        def select(record: ReviewAuditRecord) -> None:
            probe = selected_probe_review(review_store, repo_name, record)
            signature = (record_signature(record), probe)
            if state["signature"] == signature:
                return
            state["selected"] = record.review_id
            state["signature"] = signature
            render_review(record, report_container, probe)

        def refresh(reset: bool = False) -> None:
            if state["refreshing"]:
                return
            state["refreshing"] = True
            try:
                if reset:
                    state["high_water"] = None
                    state["before"] = None
                    state["pinned_snapshot"] = False
                size = max(1, min(200, int(page_size.value or 50)))
                result = review_store.get_recent_history(
                    repo_name,
                    limit=size,
                    high_water_mark_seq=state["high_water"] if state["pinned_snapshot"] else None,
                    before_seq=state["before"],
                    target_type=target_type.value or None,
                    target_number=str(target_number.value).strip() or None,
                    review_kind=review_kind.value or None,
                )
                if result.health is not StorageHealth.AVAILABLE:
                    stale = state["last_ok"] or "never"
                    banner.set_text(f"Review audit unavailable; retained display is stale as of {stale}.")
                    banner.classes(replace="text-red-600 font-bold")
                    return
                state["last_ok"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                banner.set_text(f"Local audit snapshot observed {state['last_ok']}.")
                banner.classes(replace="text-sm text-gray-500")
                signature = tuple(record_signature(record) for record in result.records)
                if signature != state.get("rows_signature"):
                    rows_container.clear()
                    with rows_container:
                        if not result.records:
                            ui.label("No matching retained records. Missing history does not prove no review occurred.")
                        for record in result.records:
                            row = list_row(record)
                            with ui.card().classes("w-full"):
                                ui.link(f"{row.kind} · {row.target}", row.detail_path).classes("font-bold text-blue-600")
                                ui.label(f"{row.observed_at} · {row.lifecycle} · {row.mode} · {row.verdict}")
                                ui.label(f"Generation: {row.generation}; {row.backend}").classes("text-xs")
                                ui.button("Inspect here", on_click=lambda current=record: select(current)).props("flat dense")
                        if result.records:
                            ui.button(
                                "Older snapshot page",
                                on_click=lambda: older(result.records[-1].creation_sequence, result.records[0].creation_sequence),
                            ).props("flat")
                    state["rows_signature"] = signature
                if state["selected"]:
                    selected = review_store.get_evaluation(repo_name, state["selected"])
                    if selected.record is not None:
                        select(selected.record)
            finally:
                state["refreshing"] = False

        def older(before: int, high_water: int) -> None:
            if not state["pinned_snapshot"]:
                state["high_water"] = high_water
                state["pinned_snapshot"] = True
            state["before"] = before
            refresh()

        ui.button("Apply exact filters", on_click=lambda: refresh(True)).classes("mt-2")
        refresh()
        ui.timer(1.0, refresh)

    @ui.page("/jobs/dependency-rescan")
    def dependency_rescan_page() -> None:
        """Render process-local dependency-rescan evidence without side effects."""
        target = resolve_repo_job_target(repo_name, RepoJobKind.DEPENDENCY_RESCAN.value)
        if target is None:  # defensive: the constant above is validated
            ui.label("Dependency-rescan diagnostics unavailable.").classes("text-red-600")
            return

        ui.label("Repository Dependency Reconciliation").classes("text-2xl font-bold mb-2")
        ui.label(f"Repository: {repo_name}").classes("text-sm text-gray-500")
        ui.label("Read-only, process-local observations; completion means scan, durable handoffs, and claim acknowledgement—not downstream Issue success.").classes("text-sm text-gray-500")
        ui.link("Back to Dashboard", "/").classes("text-blue-500")
        banner = ui.label("Loading local repository-job snapshot...")
        pending_container = ui.column().classes("w-full mt-4")
        history_container = ui.column().classes("w-full mt-4")
        detail_container = ui.column().classes("w-full mt-4")
        state = RepoJobPageState()

        def choose(execution_id: Optional[str]) -> None:
            state.pinned_execution_id = execution_id
            state.signature = None
            refresh_job()

        def render_snapshot(snapshot: RepoJobSnapshot) -> None:
            selection = select_execution(snapshot, target, state.pinned_execution_id)
            observations = selected_observations(snapshot, selection)
            pending = pending_observations(snapshot, target)
            signature = (
                snapshot.process_run_id,
                tuple((item.observation_id, item.outcome, item.facts) for item in snapshot.observations),
                tuple(snapshot.executions.items()),
                state.pinned_execution_id,
                snapshot.observations_truncated,
                snapshot.execution_metadata_truncated,
            )
            if signature == state.signature:
                return
            state.signature = signature
            banner.set_text(f"Local snapshot as of {observation_time(max((item.timestamp for item in snapshot.observations), default=0))}; process run {snapshot.process_run_id}.")
            banner.classes(replace="text-sm text-gray-500")

            pending_container.clear()
            with pending_container:
                ui.label("Repository intake and pending evidence").classes("text-xl font-bold")
                if not pending:
                    ui.label("No retained intake, queued, or recovered-pending observations. This does not prove no work exists.")
                for item in pending:
                    ui.label(f"{observation_time(item.timestamp)} · {item.kind} · {item.label}")
                    for name, value in facts_rows(item.facts):
                        ui.label(f"{name}: {value}").classes("text-xs")

            executions = list(reversed(executions_for_target(snapshot, target)))
            history_container.clear()
            with history_container:
                ui.label("Scan attempt history").classes("text-xl font-bold")
                ui.button("Follow latest", on_click=lambda: choose(None)).props("flat dense")
                if not executions:
                    ui.label("No retained scan attempt history.")
                for execution in executions:
                    attempt_events = observations_for_execution(snapshot, execution.execution_id)
                    ui.button(
                        f"{execution.execution_id} · {status_text(execution, attempt_events)}",
                        on_click=lambda identity=execution.execution_id: choose(identity),
                    ).props("flat dense")
                if snapshot.observations_truncated or snapshot.execution_metadata_truncated:
                    ui.label("History is truncated/evicted; older evidence is unavailable.").classes("text-amber-600 font-bold")

            detail_container.clear()
            with detail_container:
                if selection.pinned_evicted:
                    ui.label(f"Pinned attempt {selection.pinned_execution_id} is unavailable (evicted or from another process run).").classes("text-amber-600 font-bold")
                    return
                if selection.execution is None:
                    ui.label("No scan attempt selected.")
                    return
                ui.label(f"Attempt {selection.execution.execution_id}").classes("text-xl font-bold font-mono")
                ui.label(f"Original start sequence: {selection.execution.start_sequence}; status: {status_text(selection.execution, observations)}")
                for item in observations:
                    with ui.card().classes("w-full"):
                        ui.label(f"{observation_time(item.timestamp)} · {item.stage_id} · {item.kind} · outcome: {item.outcome or 'unavailable'}").classes("font-bold")
                        ui.label(item.label)
                        for name, value in facts_rows(item.facts):
                            ui.label(f"{name}: {value}").classes("text-xs")
                        if item.facts:
                            for number in item.facts.target_issue_refs.numbers:
                                ui.link(f"Target Issue #{number} (reevaluation requested; result not inferred)", f"/detail/issue/{number}")
                            for number in item.facts.source_issue_refs.numbers:
                                ui.link(f"Source Issue #{number}", f"/detail/issue/{number}")
                            if item.facts.target_issue_refs.truncated or item.facts.source_issue_refs.truncated or item.facts.trigger_delivery_refs.truncated:
                                ui.label("Partial list: retained references were clipped; displayed rows are not aggregate totals.").classes("text-amber-600")

        def refresh_job() -> None:
            if state.refreshing:
                return
            state.refreshing = True
            try:
                try:
                    snapshot = get_repo_job_trace_collector().get_snapshot(target)
                    newest_sequence = max((item.sequence for item in snapshot.observations), default=0)
                    if newest_sequence < state.last_sequence and snapshot.process_run_id == getattr(state.last_snapshot, "process_run_id", None):
                        return
                    render_snapshot(snapshot)
                    state.last_sequence = newest_sequence
                    state.last_snapshot = snapshot
                except Exception as exc:
                    stale = "retained display is stale" if state.last_snapshot is not None else "no successful snapshot has been displayed"
                    banner.set_text(f"Repository-job snapshot unavailable ({stale}): {exc}")
                    banner.classes(replace="text-red-600 font-bold")
            finally:
                state.refreshing = False

        refresh_job()
        timer = ui.timer(1.0, refresh_job)
        ui.context.client.on_disconnect(timer.deactivate)

    @ui.page("/detail/{item_type}/{item_number}")
    def detail_page(item_type: str, item_number: int) -> None:
        if item_type == "dependency" and item_number == 1:
            ui.navigate.to("/jobs/dependency-rescan")
            return
        ui.label(f"Detail View: {item_type.capitalize()} #{item_number}").classes("text-2xl font-bold mb-4")

        # Back button
        ui.link("Back to Dashboard", "/").classes("text-blue-500 mb-4 inline-block")

        if not is_supported_item_type(item_type) or not is_resolvable_item_number(item_number):
            ui.label(f"Invalid or unresolved target: {item_type!r} #{item_number}. " "This repository's diagnostic evidence cannot be selected for it.").classes("text-red-600 font-bold")
            return

        ui.label(f"Repository: {repo_name}").classes("text-sm text-gray-500 mb-2")

        if item_type == "pr":
            ui.link("Open separate GitHub review-adjudication surface", f"/adjudication/pr/{item_number}").classes("text-blue-600 font-bold mb-3")

        ui.label("Review History").classes("text-xl font-bold mt-2")
        ui.label("Durable review evidence (separate from the process-local Execution Trace below).").classes("text-sm text-gray-500")
        review_status_banner = ui.label("Loading retained review history...").classes("text-sm text-gray-500")
        review_history_container = ui.column().classes("w-full mb-4")
        review_report_container = ui.column().classes("w-full mb-6")
        request = getattr(getattr(ui.context, "client", None), "request", None)
        candidate_review_id = request.query_params.get("review_id") if request is not None else None
        requested_review_id = candidate_review_id if isinstance(candidate_review_id, str) else None
        review_state: Dict[str, Any] = {
            "list_signature": None,
            "report_signature": None,
            "last_ok": None,
            "refreshing": False,
        }

        def refresh_review_history() -> None:
            """Patch durable history without disturbing selection or scroll."""
            if review_state["refreshing"]:
                return
            review_state["refreshing"] = True
            try:
                history = review_store.get_related_evaluations(repo_name, item_type, str(item_number))
                related = None
                if item_type == "issue":
                    related = review_store.get_decomposition_evaluations_for_member(repo_name, str(item_number))
                if history.health is not StorageHealth.AVAILABLE or (related is not None and related.health is not StorageHealth.AVAILABLE):
                    stale = review_state["last_ok"] or "never"
                    review_status_banner.set_text(f"Review audit unavailable; retained display is stale as of {stale}.")
                    review_status_banner.classes(replace="text-sm text-red-600 font-bold")
                    return

                records = list(history.records)
                known = {record.review_id for record in records}
                if related is not None:
                    records.extend(record for record in related.records if record.review_id not in known)
                records.sort(key=lambda value: value.creation_sequence, reverse=True)
                list_signature = tuple(record_signature(record) for record in records)
                if list_signature != review_state["list_signature"]:
                    review_history_container.clear()
                    with review_history_container:
                        if not records:
                            ui.label("No retained reviews for this target; missing history does not prove no review occurred.")
                        if history.truncated:
                            ui.label("Target history is truncated to the latest 500 retained reviews; older records are omitted.").classes("text-sm text-amber-600")
                        for record in records:
                            related_label = "related captured parent-set review" if record.target_number != str(item_number) else "target review"
                            ui.link(
                                f"{record.review_kind}: {record.native_verdict or 'no verdict'} · {record.execution_mode.value} ({related_label})",
                                f"/detail/{record.target_type}/{record.target_number}?review_id={record.review_id}",
                            ).classes("text-blue-600")
                    review_state["list_signature"] = list_signature

                if requested_review_id:
                    selected_read = review_store.get_evaluation(repo_name, requested_review_id)
                    if selected_read.health is not StorageHealth.AVAILABLE:
                        stale = review_state["last_ok"] or "never"
                        review_status_banner.set_text(f"Review audit unavailable; retained display is stale as of {stale}.")
                        review_status_banner.classes(replace="text-sm text-red-600 font-bold")
                        return
                    error = selection_error(selected_read.record, item_type, item_number)
                    probe = None
                    if error:
                        selected_signature: Any = ("error", error)
                    elif selected_read.record is not None:
                        probe = selected_probe_review(review_store, repo_name, selected_read.record)
                        selected_signature = (record_signature(selected_read.record), probe)
                    else:  # selection_error already covers this; keep narrowing explicit.
                        selected_signature = ("error", "unavailable")
                    if selected_signature != review_state["report_signature"]:
                        if error:
                            review_report_container.clear()
                            with review_report_container:
                                ui.label(error).classes("text-red-600 font-bold")
                        elif selected_read.record is not None:
                            render_review(selected_read.record, review_report_container, probe)
                        review_state["report_signature"] = selected_signature

                review_state["last_ok"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                review_status_banner.set_text(f"Local audit snapshot observed {review_state['last_ok']}.")
                review_status_banner.classes(replace="text-sm text-gray-500")
            finally:
                review_state["refreshing"] = False

        refresh_review_history()
        review_timer = ui.timer(1.0, refresh_review_history)

        status_banner = ui.label("Loading...").classes("text-sm text-gray-500 mb-2")

        # Navigation container (Follow latest / older / newer execution)
        navigation_container = ui.row().classes("w-full items-center mb-2 gap-2")

        # Execution identity/origin header
        identity_container = ui.column().classes("w-full mb-4 gap-0")

        # Activity Diagram container
        diagram_container = ui.row().classes("w-full mb-6")

        # Observed-evidence panel container
        evidence_container = ui.column().classes("w-full mb-6")

        # Decision log (all events for the selected execution)
        logs_container = ui.column().classes("w-full mb-6")

        # Unscoped/legacy diagnostic evidence, kept visually separate and
        # never attributed to any execution (REQ-007).
        legacy_container = ui.column().classes("w-full")

        state: Dict[str, Any] = {"mode": SelectionMode.FOLLOW_LATEST, "pinned_execution_id": None, "refreshing": False, "last_refresh_ok_at": None}
        mermaid_holder: Dict[str, str] = {"code": ""}
        # Rendered-projection cache and persistent element handles (issue #1978).
        # A periodic refresh that observes the same projection as last time
        # must not touch the DOM at all (REQ-002/REQ-004): every section below
        # is only cleared/rebuilt when its own signature changes, and rows/
        # content for unchanged-shape tables and the Mermaid diagram are
        # patched in place via NiceGUI's reactive props rather than recreated,
        # which is what keeps scroll position, pagination, and Follow/pinned
        # selection stable across ticks (REQ-003).
        render_cache: Dict[str, Any] = {}
        elements: Dict[str, Any] = {}

        def pin(execution_id: str) -> None:
            state["mode"] = SelectionMode.PINNED
            state["pinned_execution_id"] = execution_id
            refresh_details()

        def follow_latest() -> None:
            state["mode"] = SelectionMode.FOLLOW_LATEST
            state["pinned_execution_id"] = None
            refresh_details()

        def refresh_details() -> None:
            # A plain synchronous callback cannot itself be re-entered by
            # this single-threaded client event loop, but the guard makes
            # that guarantee explicit rather than implicit (REQ-008): a
            # refresh already in flight is never superseded by a nested one.
            if state["refreshing"]:
                return
            state["refreshing"] = True
            try:
                try:
                    snapshot = get_trace_collector().get_snapshot(item_type=item_type, item_number=item_number, repository=repo_name)
                except Exception:
                    stale_at = state["last_refresh_ok_at"] or "never"
                    status_banner.set_text(f"Snapshot read failed; showing data as of last successful local refresh ({stale_at}).")
                    status_banner.classes(replace="text-sm text-red-600 font-bold mb-2")
                    return

                state["last_refresh_ok_at"] = datetime.now().strftime("%H:%M:%S")
                status_banner.set_text(f"Local snapshot as of {state['last_refresh_ok_at']} (not live GitHub/provider state).")
                status_banner.classes(replace="text-sm text-gray-500 mb-2")

                executions = executions_for_item(snapshot, repo_name, item_type, item_number)
                selection: DetailSelection = resolve_selected_execution(executions, state["mode"], state["pinned_execution_id"])
                selected_events: List[Any] = []
                if selection.execution is not None:
                    selected_events = events_for_execution(snapshot, selection.execution.execution_id)

                following = state["mode"] is SelectionMode.FOLLOW_LATEST
                current_index: Optional[int] = None
                if selection.execution is not None:
                    for i, summary in enumerate(executions):
                        if summary.execution_id == selection.execution.execution_id:
                            current_index = i
                            break

                # --- Navigation (Follow latest / older / newer execution) ---
                nav_sig = (following, selection.pinned_evicted, current_index, tuple(e.execution_id for e in executions))
                if nav_sig != render_cache.get("nav_sig"):
                    navigation_container.clear()
                    with navigation_container:
                        ui.button("Follow latest", on_click=follow_latest).props(f"dense {'flat' if not following else 'unelevated'}")

                        def pin_relative(offset: int, index: Optional[int] = current_index) -> None:
                            if index is None:
                                return
                            target = index + offset
                            if 0 <= target < len(executions):
                                pin(executions[target].execution_id)

                        btn_older = ui.button(icon="arrow_downward", on_click=lambda: pin_relative(-1)).props("dense flat").tooltip("Older execution")
                        if current_index is None or current_index <= 0:
                            btn_older.disable()

                        if selection.pinned_evicted:
                            ui.label("Pinned execution no longer retained").classes("font-bold text-red-600")
                        elif current_index is not None:
                            ui.label(f"Execution {current_index + 1} of {len(executions)} ({'following latest' if following else 'pinned'})").classes("font-bold")
                        else:
                            ui.label("No retained executions").classes("font-bold text-gray-500")

                        btn_newer = ui.button(icon="arrow_upward", on_click=lambda: pin_relative(1)).props("dense flat").tooltip("Newer execution")
                        if current_index is None or current_index >= len(executions) - 1:
                            btn_newer.disable()
                    render_cache["nav_sig"] = nav_sig

                # --- Execution identity/origin header ---
                started_present = execution_start_event_present(selected_events) if selection.execution is not None else None
                finished_event = execution_finished_event(selected_events) if selection.execution is not None else None
                identity_sig = (
                    snapshot.events_truncated,
                    selection.pinned_evicted,
                    selection.pinned_execution_id if selection.pinned_evicted else None,
                    selection.execution.execution_id if selection.execution is not None else None,
                    snapshot.process_run_id if selection.execution is not None else None,
                    started_present,
                    (finished_event.outcome, finished_event.timestamp) if finished_event is not None else None,
                )
                if identity_sig != render_cache.get("identity_sig"):
                    identity_container.clear()
                    with identity_container:
                        if snapshot.events_truncated:
                            ui.label("Note: retained diagnostic history has been truncated by bounded retention; earlier events (for this and other items) may be missing.").classes("text-sm text-amber-600")

                        if selection.pinned_evicted:
                            ui.label(f"The pinned execution {selection.pinned_execution_id!r} is no longer retained locally. " "This does not mean it never existed or that it failed; its evidence has simply been evicted.").classes("text-red-600")
                        elif selection.execution is None:
                            ui.label("No execution has been observed locally for this item in this process run. " "This does not indicate there was never earlier work, nor that any remote work has finished.").classes("text-gray-500")
                        else:
                            summary = selection.execution
                            ui.label(f"Execution: {summary.execution_id}").classes("font-mono text-sm")
                            ui.label(f"Process run: {snapshot.process_run_id}").classes("font-mono text-sm text-gray-500")
                            if not started_present:
                                ui.label("Start evidence for this execution has been evicted; this history is partially retained (incomplete).").classes("text-sm text-amber-600")
                            if finished_event is not None:
                                ui.label(f"Completion: {finished_event.outcome or 'unknown'} (observed {datetime.fromtimestamp(finished_event.timestamp).strftime('%Y-%m-%d %H:%M:%S')})").classes("text-sm")
                            else:
                                ui.label("Completion: not yet recorded for this execution.").classes("text-sm text-gray-500")
                    render_cache["identity_sig"] = identity_sig

                # --- Activity diagram: patched in place via Mermaid's reactive
                # `content` prop (no clear/rebuild) whenever only the diagram
                # text changes, so the diagram never flickers on an ordinary
                # tick; a full rebuild only happens the first time or when it
                # toggles between "no events" and "has events" (REQ-004).
                mermaid_code = build_observed_path_diagram(selected_events)
                mermaid_holder["code"] = mermaid_code
                diagram_kind = "code" if mermaid_code else "empty"
                if diagram_kind != render_cache.get("diagram_kind"):

                    def copy_mermaid() -> None:
                        # Reads the holder at click time, never a value captured
                        # by an earlier refresh, so this always copies the
                        # diagram currently displayed for the selected execution.
                        ui.run_javascript(f"navigator.clipboard.writeText({json.dumps(mermaid_holder['code'])})")
                        ui.notify("Copied!")

                    diagram_container.clear()
                    with diagram_container:
                        with ui.row().classes("items-center gap-2 mb-2"):
                            ui.label("Processing Path (observed order, not asserted control flow)").classes("text-xl font-bold")
                            if mermaid_code:
                                ui.button(icon="content_copy", on_click=copy_mermaid).props("flat round dense").tooltip("Copy Mermaid Code")

                        if mermaid_code:
                            elements["mermaid"] = ui.mermaid(mermaid_code).classes("w-full bg-white p-4 rounded shadow")
                        else:
                            ui.label("No observed events for this execution.")
                    render_cache["diagram_kind"] = diagram_kind
                    render_cache["mermaid_code"] = mermaid_code
                elif mermaid_code and mermaid_code != render_cache.get("mermaid_code"):
                    elements["mermaid"].set_content(mermaid_code)
                    render_cache["mermaid_code"] = mermaid_code

                # --- Observed evidence table: rows patched in place (no
                # clear/rebuild) whenever the section already shows a table,
                # so the QTable's own client-side pagination state is never
                # reset by an update that merely appends/changes rows
                # (REQ-002, REQ-003, AS-005).
                evidence = evidence_rows(selected_events)
                evidence_has_rows = bool(evidence)
                if evidence_has_rows != render_cache.get("evidence_has_rows"):
                    evidence_container.clear()
                    with evidence_container:
                        ui.label("Observed Evidence (local diagnostics only, not live GitHub/provider state)").classes("text-xl font-bold mb-2")
                        if evidence:
                            columns = [
                                {"name": "time", "label": "Observed At", "field": "time", "align": "left"},
                                {"name": "stage", "label": "Stage", "field": "stage", "align": "left"},
                                {"name": "outcome", "label": "Outcome", "field": "outcome", "align": "left"},
                                {"name": "facts", "label": "Facts", "field": "facts", "align": "left"},
                            ]
                            elements["evidence_table"] = ui.table(columns=columns, rows=evidence, pagination=10).classes("w-full")
                        else:
                            ui.label("No evidence facts recorded for this execution.")
                    render_cache["evidence_has_rows"] = evidence_has_rows
                    render_cache["evidence_rows"] = evidence
                elif evidence != render_cache.get("evidence_rows"):
                    elements["evidence_table"].rows = evidence
                    render_cache["evidence_rows"] = evidence

                # --- Decision log table: same in-place row patching as evidence. ---
                log_rows = []
                for event in reversed(selected_events):  # newest-first (REQ-009)
                    fact_lines = [f"{k}: {format_fact_value(v)}" for k, v in sorted((event.facts or {}).items())]
                    log_rows.append(
                        {
                            "time": datetime.fromtimestamp(event.timestamp).strftime("%H:%M:%S"),
                            "stage": event.label or event.stage_id,
                            "kind": event.kind,
                            "outcome": event.outcome or "unknown",
                            "facts": "\n".join(fact_lines) if fact_lines else "",
                        }
                    )
                logs_has_rows = bool(log_rows)
                if logs_has_rows != render_cache.get("logs_has_rows"):
                    logs_container.clear()
                    with logs_container:
                        ui.label("Decision Log").classes("text-xl font-bold mb-2")
                        if log_rows:
                            columns = [
                                {"name": "time", "label": "Time", "field": "time", "align": "left"},
                                {"name": "stage", "label": "Stage", "field": "stage", "align": "left"},
                                {"name": "kind", "label": "Kind", "field": "kind", "align": "left"},
                                {"name": "outcome", "label": "Outcome", "field": "outcome", "align": "left"},
                                {"name": "facts", "label": "Facts", "field": "facts", "align": "left"},
                            ]
                            elements["logs_table"] = ui.table(columns=columns, rows=log_rows, pagination=10).classes("w-full")
                        else:
                            ui.label("No events recorded for this execution.")
                    render_cache["logs_has_rows"] = logs_has_rows
                    render_cache["log_rows"] = log_rows
                elif log_rows != render_cache.get("log_rows"):
                    elements["logs_table"].rows = log_rows
                    render_cache["log_rows"] = log_rows

                # --- Unscoped/legacy diagnostic evidence: rebuilt only when a
                # table appears/disappears; rows patched in place otherwise. ---
                unscoped = unscoped_events_for_item(snapshot, repo_name, item_type, item_number)
                legacy_raw = get_trace_logger().get_logs(item_type=item_type, item_number=item_number, limit=500)
                unscoped_rows = [
                    {
                        "time": datetime.fromtimestamp(e.timestamp).strftime("%H:%M:%S"),
                        "stage": e.label or e.stage_id,
                        "outcome": e.outcome or "unknown",
                        "supported": "supported" if e.supported else "unsupported schema",
                    }
                    for e in reversed(unscoped)
                ]
                legacy_raw_rows = prepare_log_rows(legacy_raw)
                legacy_shape = (bool(unscoped_rows), bool(legacy_raw_rows))
                if legacy_shape != render_cache.get("legacy_shape"):
                    legacy_container.clear()
                    with legacy_container:
                        if unscoped_rows or legacy_raw_rows:
                            ui.label("Unscoped / legacy diagnostic evidence (not attributed to any execution)").classes("text-lg font-bold mb-2")
                        if unscoped_rows:
                            columns = [
                                {"name": "time", "label": "Time", "field": "time", "align": "left"},
                                {"name": "stage", "label": "Stage", "field": "stage", "align": "left"},
                                {"name": "outcome", "label": "Outcome", "field": "outcome", "align": "left"},
                                {"name": "supported", "label": "Schema", "field": "supported", "align": "left"},
                            ]
                            elements["unscoped_table"] = ui.table(columns=columns, rows=unscoped_rows, pagination=10).classes("w-full mb-4")
                        if legacy_raw_rows:
                            ui.label("Legacy raw diagnostic text (pre-migration; inert text only)").classes("text-md font-bold mb-2")
                            columns = [
                                {"name": "time", "label": "Time", "field": "time", "align": "left"},
                                {"name": "category", "label": "Category", "field": "category", "align": "left"},
                                {"name": "message", "label": "Message", "field": "message", "align": "left"},
                                {"name": "details", "label": "Details", "field": "details", "align": "left"},
                            ]
                            elements["legacy_table"] = ui.table(columns=columns, rows=legacy_raw_rows, pagination=10).classes("w-full")
                    render_cache["legacy_shape"] = legacy_shape
                    render_cache["unscoped_rows"] = unscoped_rows
                    render_cache["legacy_raw_rows"] = legacy_raw_rows
                else:
                    if unscoped_rows and unscoped_rows != render_cache.get("unscoped_rows"):
                        elements["unscoped_table"].rows = unscoped_rows
                        render_cache["unscoped_rows"] = unscoped_rows
                    if legacy_raw_rows and legacy_raw_rows != render_cache.get("legacy_raw_rows"):
                        elements["legacy_table"].rows = legacy_raw_rows
                        render_cache["legacy_raw_rows"] = legacy_raw_rows
            finally:
                state["refreshing"] = False

        refresh_details()

        # Auto-refresh every 1 second while connected; NiceGUI cancels
        # page-scoped timers automatically on client disconnect, and this
        # explicit hook makes that stop deterministic (REQ-008).
        detail_timer = ui.timer(1.0, refresh_details)

        def stop_detail_timers() -> None:
            review_timer.deactivate()
            detail_timer.deactivate()

        ui.context.client.on_disconnect(stop_detail_timers)

    # Mount NiceGUI at /dashboard
    # Note: When using mount_path, pages defined with '/' will be available at mount_path + '/'
    ui.run_with(
        app,
        mount_path="/dashboard",
        storage_secret=os.getenv("DASHBOARD_SECRET", "auto-coder-dashboard-secret"),
        title="Auto-Coder Dashboard",
    )
