# Durable CI residual correlation with provisional watch wakes

The owner-selected post-success residual interval is 300 seconds (#3042), with
explicit proposed #1881 REQ-004/006 acceptance changes. Known PR notifications
retain their existing two-second quiet window capped at ten seconds. The separate
300-second PR watchdog and all authoritative CI/merge/rerun/cancel gates are
unchanged. This local candidate does not activate a Release or edit an Issue.

Every original numberless notification with a SHA retains a durable residual
obligation even when active exact repository/full-SHA watches identify PRs to
wake promptly. Those known pairs live in `ci_provisional_wakes`, with their wake's
applied state. They do not create ordinary `ci_delivery_targets` before full
association enumeration. Explicit numbered notifications keep their direct route.
A provisional pair records only an observation wake, never membership or a result.

The daemon promotes and queues due known PR work independently of its one owned
residual reader. Both already-due work and notifications arriving during a blocked
lookup retain their own quiet/watch deadlines. Residual-only deadlines are omitted
from the known-work wait while that reader is active, preventing zero-delay polling
on another due SHA. Each authoritative settlement wakes the scheduler before
the reader can block on its next SHA; reader completion also wakes it to reconsider
durable deadlines. Cancellation stops further claims, refuses unsent reads through the
existing read-cancellation boundary, and joins an entered reader through return
and settlement. Known work still uses the normal queue and authoritative worker;
its subsequent GitHub reads remain subject to the same shared governor.

Complete, non-superseded authoritative enumeration materializes all returned
associations, including secondary PRs beyond page one. Materialization carries
forward a provisional pair's applied state; its already-scheduled wake/epoch is
not repeated. Newly discovered pairs schedule their own existing PR batch. Batch
promotion reads both relations with distinct delivery evidence and atomically
marks both applied, including when enumeration precedes the known wake.

A separate per-repository/exact-SHA deadline retains 300 seconds after successful
durable completion. Dirty generations honor it and the bounded quiet deadline;
new receipts/restart cannot shorten retained retry constraints. Clean residual
scopes never poll the commit API. Full empty or merged-only results settle only
the current generation, never future absence. Partial pages, failures and
supersession remain unresolved. Strict authenticated pagination and the shared
request governor are unchanged; no extra PR metadata read replaces this lookup.

The representation supports a normal handoff to exact old #3037 on the same
retained SQLite state. Its anti-join still sees original numberless receipts as
unmapped and attaches every enumerated association. It may schedule a redundant
fresh known-PR observation during this compatibility handoff; strict write gates
and durable effect claims still apply. This is not external-effect replay.

On re-upgrade/startup recovery, the existing live scope's deduplicated receipt
count identifies its newest unmapped receipts in SQLite insertion order. Backfill
runs even if new columns already exist. It does not revive an older settled-empty
generation, including equal receipt timestamps. Legacy completed generations are
settled rather than fabricated into new scopes. Legacy applied ordinary pairs
acknowledge provisional pairs; a legacy-consumed batch with an unacknowledged
provisional pair is conservatively requeued once. Existing candidate success
floors and legacy retry deadlines are preserved, then normal 300-second rollover
continues after the next recorded candidate completion.

This compatibility contract covers normal exact-#3037 operations and retained
state, not arbitrary history deletion, schema exports that discard new relations,
concurrent old/new controllers, or restoration over newer accepted work/effects.
No such speculative history repair is performed. The 257-test earlier candidate
and its incompatible representation remain separately preserved for review.

Regressions: `tests/test_ci_residual_correlation.py`, real worker cases in
`tests/test_ci_watch_own_batch.py`, and unchanged auth/cancellation regressions.
The isolated `rollback_compat_probe.py` exercises actual #3037 code against copies
of candidate state, including live legacy receipts, empty generations, restart,
retry, rollover, supersession, and unique evidence.
