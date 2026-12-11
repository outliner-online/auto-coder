# Implementation-slot occupancy on the dashboard

The mounted `/dashboard/` main page shows a distinct Implementation Slots
section after Active Workers, populated on initial load and refreshed on
its own one-second cadence from `ImplementationSlotRepository.snapshot()`
through `AutomationEngine.get_implementation_slot_snapshot`, independent
of local worker/queue state. Before any successful observation it shows an
explicit unavailable reason, never a fabricated zero/free display; after a
successful observation, a later read failure preserves the entire
last-known snapshot with a stale indicator and an unchanged
last-successful timestamp instead of mixing old rows with new counters.
Every recorded owner is shown -- including one with no active local
worker, empty membership lists, or admission flags absent from a legacy
reservation -- with its executions (PID/`started_at` when recorded),
implementation PR numbers, provider-session identifiers, and
`admission_pending`/`admission_established` (`false` distinguished from
not recorded), all described as recorded evidence rather than a
running/completed/free assertion. Normal usage counts each non-emergency
owner currently using capacity once regardless of membership size. The panel
marks a retained owner that yielded capacity during a PR pause as
**Slot released while paused**. Emergency usage is reported
separately, and usage above the configured limit is shown, not clamped.
Owner and PR entries link to the existing repository-scoped detail view.
Refreshing this panel never issues a GitHub/provider request, a liveness
probe, or a slot reservation/release/reconciliation call, and a slow
filesystem observation runs off the page's event loop so it cannot
block the rest of the dashboard.

A GitHub transport failure during startup PR ownership discovery leaves the
recorded owners and capacity intact. The panel continues to show those durable
reservations while startup recovery is retained as pending work; an uncertain
Issue lookup does not turn an occupied slot into free capacity. Indeterminate
transport delivery remains subject to the existing operational retry policy.

A pending PR evaluation or merge resumption that freshly observes a terminal PR
reconciles existing ownership before admitting implementation work. Idle
standalone PR reservations leave the active occupancy snapshot and are not
recreated by a retained merge retry. A live execution still retains its slot.
The detail view marks the obsolete resumption's refresh as superseded; this is
lifecycle evidence, not a claim that this resumption performed a merge.

A PR observation blocked by an existing execution or occupied capacity returns
a deferred PR outcome and emits `pr.implementation-admission` as deferred. The
worker reports the wait rather than successful processing; the mounted detail
view preserves the admission reason and the occupied slot remains visible.
Pending local repairs receive fair runner turns even if an older job repeatedly
fails pre-entry authorization or preparation.

Fresh autonomous drafts without a configured local repair backend are checked
for a usable provider route before acquiring new capacity. A blocked or
uncertain route reports deferred implementation admission with its reason and
creates no slot row. Existing retained ownership stays visible and is not
reclaimed from current PR prose; see
[PR lifecycle directives and fresh draft admission](pr-lifecycle-directive-admission.md).

In the specification-repository workflow, a native `implementation-ready` label
presents adopted contract readiness even while slots are full. It does not add
occupancy or indicate an execution start. Label effects run in the existing independent pending-work handler, so a pending
label transport or API failure leaves ordinary
admitted dispatch and existing slot/trace views unchanged; unfinished presentation
is diagnosed through `managed-readiness-projection` pending work. No new dashboard
execution state is inferred from either `review-ready` or `implementation-ready`.

Held native admission labels and parent submission boundaries can establish
presentation ancestry when native label and Issue timestamps coincide or an
initial opening-label timeline entry is delayed. These optional reconciliation
outcomes still leave the existing slot counts and execution traces unchanged;
missing historical admission evidence remains pending presentation, not occupied
capacity or an implementation failure.
