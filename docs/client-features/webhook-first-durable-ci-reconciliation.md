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
across restart. The shared invalidation controller owns due watches and ordinary
PR admission. No per-PR polling thread, run-appearance timeout, or monitor-owned
merge path remains.  Dispatch claims remain a separate
suppressing safety record when observations are missing or unavailable.

Ordinary PR registration and manual dispatch open an initialized queue without
replaying startup SHA correlation recovery. Creating or migrating the schema,
opening the queue normally at startup, and explicit recovery still reconcile
legacy receipts. Watch retirement and registration still require SQLite writes.
If persistence fails, PR processing defers or dispatch is blocked. A concurrent
writer can therefore still delay or prevent registration.

While a PR claim is processing, periodic watches for that PR keep their
original deadlines but do not wake the scheduler or advance the claim's
generation. The controller rechecks processing state in the watch transaction.
After completion, release or restart recovery, an overdue watch becomes eligible
again. It uses the normal idle comparison or coalesces with pending work,
preserving retry and capacity guards. Other PRs and accepted webhook batches
keep their own deadlines and can still trigger reevaluation.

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

For an idle ordinary PR watch, reuse of a saved INCONCLUSIVE, BLOCKED or ERROR
verdict can record a comparison digest of verified terminal CI. It covers the
PR revision, observation authority, workflow runs and attempts, check identities
and outcomes. A green result alone cannot establish this wait. The digest grants
no permission to publish, repair or merge.

At the 300-second deadline the controller reads strict open PR metadata and
fresh exact-head workflow and check pages through the shared governor. A match
advances only the watch clock. Changed, incomplete or unavailable evidence and
watches without a baseline take the ordinary path. Independent dispatch watches,
pending effects and webhook batches retain their own processing. The controller
checks the watch epoch and deadline again after the read so a concurrent delivery
keeps its wake. See `tests/test_ci_watch_recovery.py`.

The comparison includes the PR identity, base revision, branch, draft status,
author, labels and body from the strict response. Missing base or lifecycle
evidence ends the probe before it requests CI pages. The controller checks
local PR obligations, review publication and repair operations, and review
cycle retries before the probe and again before accepting a match. A stopped
reader leaves unsettled timers due for the next controller.

A retained manual fallback can leave both the ordinary watch and an unbound
`ci.yml` watch active on one head. Ordinary saved-review evaluation can bind
both to the same digest only when the complete observation contains a successful
completed `workflow_dispatch` run for `.github/workflows/ci.yml` with a known
run and attempt. The run ID must match the receipt saved by the holder of
the accepted dispatch claim. The observer checks the receipt again before
settling a shared timer. Matching timestamps, head, workflow and event type
cannot identify a particular dispatch. A missing receipt, an unrelated run
or an unresolved claim keeps ordinary recovery active. Known-empty CI
continues to wait under the existing progress policy.

The earlier deadline triggers one shared read. A match advances both watches
by 300 seconds from that attempt. The transaction rechecks membership, epochs,
deadlines and effect state. A changed or unavailable result wakes ordinary
processing and leaves future independent deadlines intact. Another head,
another workflow, an independently pinned run, unresolved publication or a
new webhook cannot be settled by this comparison. The dispatch claim remains
under its existing owner.

The queue keeps comparison digests in an adjacent SQLite file with the
`.ci-waits` suffix. The shared queue schema stays readable and writable by
the deployed controller. A digest must match the native watch key, observation
epoch, last attempt and deadline. Missing evidence or a clock advanced by
another version requires ordinary evaluation. The queue rechecks these
values after the network read before advancing any clock. While the reader
owns a due watch, the scheduler still waits on independent webhook deadlines
and wakes on reader completion.

Comparison storage is optional. Each access uses a separate connection
with no SQLite lock wait. Only startup may initialize an empty file. The
queue checks the schema on every use and never attaches the file or puts
comparison triggers on native tables. An unavailable, busy, read-only or
unrecognized store sends the due watch through ordinary admission. Loss
during a probe also prevents suppression without repeating the network read.

The native watch owns the comparison version. Its existing
`observation_availability` text holds a `ci-wait-v1:` token with a fresh
random nonce. This token has no CI or merge authority. With no webhook
batch bound, `batch_watchdog_at` retains the exact periodic deadline used
for the comparison. Both controller versions clear that saved deadline
on watch registration, retirement and restoration, even when the epoch and
next deadline stay identical. A real webhook takes over the batch fields
and advances the epoch as before.

The controller rechecks the group and its previous version before renewal.
Under the native writer lock it commits the comparison first and publishes
the matching token with the native clock change. A crash between commits
leaves a version mismatch and the original watch due. Revocation uses only
native data, so an older copy of the file cannot undo it. Legacy unversioned
comparisons require ordinary evaluation.
