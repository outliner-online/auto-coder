# Webhook-first durable CI reconciliation

If another CI delivery arrives while its SHA-to-PR lookup is running, the older
lookup result is discarded and the newer durable correlation retains its quiet
window for retry. This expected supersession does not terminate the invalidation
controller, apply stale PR membership, or prevent other ready PR batches from
being promoted. The pending correlation survives restart.
If a companion controller does fail, supervisor cancellation waits for owned
local work to finish and then propagates, preventing cancelled workers from
continuing or leaving daemon shutdown waiting forever. Explicit graceful drains
still finalize the owned operation's result through their existing checkpoints.

Manual workflow dispatch now publishes a durable repository, pull request,
exact-head and workflow watch before making the external request.  CI webhook
bursts advance that obligation through the shared two-second quiet window,
while a retained 300-second deadline provides targeted missed-event recovery
across restart.  The shared invalidation controller promotes due watches into
the normal pull-request evaluation path; no per-PR polling thread, run-appearance
timeout, or monitor-owned merge path remains.  Dispatch claims remain a separate
suppressing safety record when observations are missing or unavailable.

When a due CI batch schedules an authoritative PR reevaluation, the same SQLite
transaction services due, healthy, active watches advanced by that still-unserved
webhook observation. The following watch pass does not promote that observation
a second time or advance an in-flight generation twice. Raw deliveries, applied
target metadata and every observation epoch remain intact. Future, blocked and
already-serviced watch clocks remain independent, and failed persistence rolls
back the combined promotion.

When an exactly headed delivery starts a new PR batch, intake retains the watch's
pre-batch independent deadline and binds that watch to this batch's first receipt.
Further matching deliveries can move only this batch's webhook wake to its quiet
deadline (two seconds after the latest receipt, capped at ten after the first).
The effective wake remains the earlier of that deadline and the retained independent
deadline. For receipts at 0, 1 and 1.5 seconds, a watch formerly advanced to 2 now
shares the batch's 3.5-second observation, unless an independent deadline is sooner.
This binding survives restart; it does not identify CI results or confer authority.
Raw deliveries and epochs are never deduplicated by semantic result.

Unknown/mixed heads, legacy rows without a binding, lifecycle restoration, explicit
watch rechecks and SHA correlation discard the binding conservatively, retaining
the original early webhook trigger. Blocked watches remain blocked. Independent
watchdog, governor, stabilization and retry clocks are not unified or shortened.
After a promotion, same-head reruns start a new observation; the normal worker still
fetches authoritative PR and CI state and runs every admission/protection gate.
This reduces duplicate reads within a provably shared burst, not repeated no-effect
work across separate bursts. Regressions: `tests/test_ci_watch_own_batch.py` and
`tests/test_pr_worker_observation_status.py`.

An ordinary durable PR reevaluation retires every stored CI watch for that PR
before completing its generation when its cache-bypassing GitHub read confirms
the PR is closed, merged, or authoritatively absent. Operational read failures
retain both the watch and reevaluation responsibility. Open and reopened PRs
continue to retire only obsolete heads and activate the current-head watch, so
periodic recovery resumes only after a fresh authoritative open observation.
These terminal/open lifecycle transitions precede author-admission filtering;
changing an allowlist cannot strand or revive watches contrary to strict state.

Upon receiving GitHub webhooks for CI (`workflow_run`, `check_run`, `check_suite`)
or repository entities (`pull_request`, `issues`), the webhook receiver immediately
evicts matching cached HTTP responses from the Hishel SQLite cache by head SHA and
entity path (`/pulls/{n}` and `/issues/{n}`). All CI observation reads send
`Cache-Control: no-cache` to ensure stale cached check-run or workflow-run status
is never consumed. When background correlation resolves PR numbers from a commit
SHA, it advances the active `ci_watches.next_reconcile_at` directly to `eligible_at`
and evicts the PR's HTTP cache. When a normal PR evaluation waits for CI, it
retains the active watch's 300-second fallback from the last reconciliation
attempt, including across restart. Waiting itself does not schedule an earlier
recurring CI fetch. Relevant webhooks still advance eligibility through the
two-second quiet/ten-second maximum window; explicit operator actions and pending
operational retries retain their existing timing. Every eligible reevaluation
still obtains current CI evidence and passes the existing merge/security gates.


Commit-to-PR correlation selects the repository-bound controller credential with
`pull_requests:read` on every strict REST page. Pagination is limited to the exact
GitHub API resource with pagination-only query changes before further credential
selection. Documented numeric repository aliases are validated for the same
origin and exact commit/pulls endpoint; only their query is used to reconstruct
the original owner/repository URL. Invalid links or PR targets, partial reads, acquisition errors and
shared governor deferrals retain the existing durable unresolved obligation;
complete empty results remain distinct. No additional lookup or watch clock is
introduced. See `tests/test_ci_commit_correlation_credentials.py`.

Engine-backed ordinary PR processing reuses the engine's initialized durable
invalidation queue, bound to the repository of that processing call. It does not
reopen the environment-selected database or repeat schema/legacy correlation
recovery during current-head watch registration. The retained explicit manual
workflow-dispatch executor uses that same queue for its workflow-specific watch.
Standalone PR processing still explicitly initializes its configured database;
startup/restart legacy recovery remains unchanged. A repository binding mismatch
or failed exact retirement/registration defers processing before dispatch or merge.
SQLite write contention remains an error; queue reuse does not waive persistence,
change retry clocks, or establish CI success. Dispatch-watch persistence failures
also propagate the existing structured `DEFERRED` result.

`tests/test_ci_watch_registration_queue.py` drives `process_pull_request` and the
engine's reserved PR entry with isolated real SQLite and controlled CI adapters.
SQL capture distinguishes startup recovery from exact steady-state watch writes;
writer reservations exercise retirement, current-head ensure and explicit
workflow ensure failures. The retained explicit executor is selected in its test
because the ordinary known-empty policy currently waits for CI evidence.
