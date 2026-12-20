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

## Startup family reconciliation

Open-entity sync completes its own observation before the managed-family sweep.
Startup readiness and the retained startup effect remain incomplete until the
sweep returns while admission is open. During this sweep, a drain stops new
family routing and parent settlement. The governor cancels waiting reads and
the daemon interrupts an active GitHub read, including a stalled response body.
Received rate-limit headers still count. The routing thread remains owned
through cleanup, and mutation delivery evidence keeps its existing authority.

The daemon drains its recovery tasks without starting the producer or workers.
The next normal startup reads active plans again and checks fresh native
relationships. A retained startup obligation still goes through the pending
scheduler with its existing retry history. The status view uses the existing
startup completion flag and drain lifecycle. No new dashboard event or
projection is needed. The process regression in
`tests/test_startup_family_drain.py` covers both entry paths and restart.

During a cancellable startup relationship read, pages of one resource reuse
one default async HTTP transport on the same event loop. The synchronous
reader closes the pool and loop on success, failure or drain. Concurrent
resource reads own separate pools. Each page still passes through cache,
governor admission and response accounting independently. The offline
pagination cases in `tests/test_issue_relationship_http_cache.py` exercise
reuse, overlapping readers and shutdown between pages or during a response.

The checkpoints between family observations apply only to the startup sweep.
Ordinary workers and capacity refill retain their existing dispatch checks and
deferral reasons. Periodic reconciliation continues to offload routing and
parent settlement directly with their original arguments.

During startup, controller authentication reads on the default client
also participate in cancellation, including discovery of the specification
repository's App installation. Each attempt keeps its admitting governor's
observation hook. HTTPX selects the route, including environment proxies and
NO_PROXY exclusions. Owned proxy reads use the same proxy and TLS options
as the synchronous route. Supplied clients retain their configured transports
and mounts.

Drain stops a new startup credential mint before admission or releases its
unsent reservation if admission has just finished. Once dispatched, the mint
remains synchronous and its result is processed normally. The offline tests in
`tests/test_github_request_outcomes.py` and `tests/test_github_controller_auth.py`
cover proxy routing, discovery acceptance, admission and an in-flight mint.

On the standard asyncio loop, the startup read runs only the blocking system
hostname lookup on a daemon thread. It passes the original resolver arguments
and uses the returned addresses in order. Cancellation closes the HTTP task
and pool without joining a stalled lookup. A late result cannot resume the
request. The process tests above hold installation discovery and resolution
separately and check graceful exit and normal restart.
