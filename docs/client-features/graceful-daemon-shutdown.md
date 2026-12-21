# Graceful daemon shutdown

The long-running `process-issues` daemon handles both SIGINT and SIGTERM by
entering an observable draining state. Draining stops candidate admission and
capacity/provider dispatch, preserves queued and newly delivered webhook
invalidations for restart, and waits *only* for an already-admitted, still
in-flight LLM invocation to reach its durable checkpoint (Issue #2010; see
[LLM invocation admission and shutdown protection](llm-invocation-admission.md)
for what that boundary is). Durable remote provider work does not delay
shutdown either: a local handoff receipt settles the wait without waiting for
the remote task itself to finish.

Every other local operation -- an update check, a session-reconciliation
scan, a worker's post-invocation git/GitHub bookkeeping, a queued or
not-yet-admitted validation -- is interrupted instead of awaited: its
`new_work_allowed()`-guarded business logic bails out at its next check
point, and any subprocess it owns (see `shutdown_interrupt.py`) is killed
immediately, unless that subprocess belongs to the one still-admitted
invocation's own controlled provider call or tool tree. None of this
unrelated work's own natural completion, external response, maintenance
interval, retry/backoff deadline, or normal network/process timeout ever
delays the daemon's exit; a stopped mid-flight operation leaves its work
durably pending for a fresh authoritative reevaluation on restart rather than
being executed merely to empty a queue. A second SIGINT explicitly
force-stops the drain and is logged separately as forced, not graceful.
Repository Compose services allow a 30-minute stop grace period, and the
image's exec-form entrypoint delivers Docker's SIGTERM directly to
Auto-Coder.

An owned callback can consume its scheduler task's cancellation while finishing
its durable checkpoint. After it returns, capacity refill, worker, and producer
loops check the daemon lifecycle before starting another iteration or wait.
Capacity refill does not observe another candidate or begin its next polling
interval, a worker's early `continue` still finalizes its current claim without
waiting for another queue item, and a failed producer operation does not enter
its error backoff during draining. Shutdown therefore reaches the existing
STOPPED transition without a second interrupt or the normal polling deadline.

## Startup recovery and readiness

The daemon resumes interrupted implementation arrivals using their exact
adopted generation. It also recovers durable invalidations, unsettled jobs,
ownership and pending effects. Open Issue and PR collections supply identities
for work missed while offline. Startup readiness follows successful recovery
and identity synchronization while the engine is running. Draining before
completion still prevents worker admission. A retained startup obligation
uses the same recovery path through the pending scheduler.

Startup no longer enumerates managed plans or reads every family's Issue
bodies, parents, children and prerequisites. The existing producer and
individual operations retain their normal routing and authorization checks.
No replacement startup pass is scheduled.

On 2026-12-21 at revision `4a504f29`, Outliner's development worker finished
open-entity sync at 08:18:33.303 UTC and started its first worker at
08:28:45.358 UTC. The 612-second gap included 602 Issue and relationship
reads among 793 GitHub responses. The preceding launch took 627 seconds
between those milestones, with 576 such reads. These are pre-change
observations from [#3373](https://github.com/outliner-online/auto-coder/issues/3373).

Run `bash scripts/test.sh tests/test_startup_family_drain.py` for fresh and
retained recovery, worker startup, first claim and graceful termination.
The offline process fixture records each milestone separately. It provides
no production latency guarantee.
