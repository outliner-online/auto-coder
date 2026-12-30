# Worker decisions for current required CI

The opt-in readiness decision uses the ordinary in-handler result for one
open PR in the worker repository. Its purpose is to tell a subscriber when
a particular revision merits another look. The original controller gates
retain all review, deployment, repair and merge authority.

## Evidence and request cost

A completion identifies a particular native operation. A completed check
must match its check-run ID, App ID, name and accepted conclusion. An
Actions job also needs the exact native check link, GitHub Actions publisher,
job URL and newest explicit run attempt. A successful legacy status must
match the current status ID and context. Workflow and suite names, retrieval
hints and unrelated successes cannot stand in for an applicable result.

The worker keeps the uncoerced check fields from the ordinary inventory.
Pending, empty, stale or incomplete ordinary evidence cannot start a branch
decision. On a passing ordinary result, the worker can use one branch read,
each necessary active-rule and combined-status page once, and a final strict
PR read. The last read also serves any native workflow, scanning, quality or
deployment rule. There is no additional inventory of runs, checks, jobs or
logs. Within the same batch the same current decision needs no further
GitHub reads. An unavailable decision leaves ordinary processing intact.

The effective policy combines classic checks and active branch rules.
A publisher-qualified context requires its GitHub App. Failed legacy
statuses and an unsuccessful nonempty combined status block the decision.
GitHub can report a pending aggregate for an empty legacy status list.
That empty list cannot supply a required result. A check may finish with
success, neutral or skipped under the existing check policy.

An unprotected branch or a branch without any identified required check
or status supplies no readiness verdict. Ambiguous duplicate operations,
an unrelated completion, a changed head or base, or an invalidated claim
also suppress readiness. The optional evaluator preserves the ordinary
PR route and its diagnostics. Wire-level regression coverage lives in
`tests/test_ci_ready_evaluation.py` and `tests/test_pr_ci_diagnostic_reads.py`.

## Worker activation and retention

Set `AUTO_CODER_CI_READY_ENABLED=1` only on the intended worker. The default
is off. Continue using the worker's existing authenticated GitHub webhook
and credentials. No subscription, dashboard request or management operation
enables worker evaluation. Keep the native invalidation database on persistent
storage. Its location follows `AUTO_CODER_INVALIDATION_DB` and otherwise
defaults to `~/.auto-coder/entity-invalidations.sqlite3`.

An accepted CI webhook first commits the existing delivery record and watch
obligations. When enabled, the worker also retains the minimum operation
fields needed to correlate a completion. SHA-only receipts still require
the queue's existing PR routing. The active processing claim takes the newly
promoted rows once. Even a claim stopped before ordinary CI consumes that
opportunity. A timer, scan or reconnect cannot spend it later.

The worker compares the active claim and its unique token, the persistent
PR delivery journal, the raw head delivery journal and the pending CI batch.
The final comparison, event insertion and positive decision share one short
SQLite writer transaction. All GitHub work takes place outside that transaction.
Each repository, PR and head receives one immutable event ID, UTC occurrence
time and 1-based position. A same-head positive after a rerun uses that same
record, including after a clean restart. A new head receives its own position.

An accepted invalidation fences delivery immediately, including before a CI
batch becomes due. The ordinary strict PR path also revokes a superseded,
retargeted, closed, merged or confirmed absent subject before author filtering.
The same rule applies to existing strict resumption reads. A confirmed merge
revokes the decision even while product settlement is pending and before
the closed webhook arrives.
A fresh positive is necessary for release. Loss of operation evidence, native
history, event continuity or the open worker's database identity prevents
confirmation. Keep the entire SQLite database and journal together during
recovery. Recreating a lost database starts a new source and invalidates old
cursors. There is no subscriber replay of a lost history.

### First installation on an existing queue

When enabled, a worker opening a populated native delivery journal with
no readiness objects starts one background installation attempt. Ordinary
queue construction does not wait for that attempt. Empty journals and
existing readiness schemas still open inline. The private bridge uses only
the store published by that queue after commit. During installation or
after failure, subscriptions cannot obtain a watermark from that worker.
Native intake continues. Missed operations are never backfilled.

The installation connection requires WAL and waits up to 100 ms for
`BEGIN IMMEDIATE`. It checks the native columns and readiness objects again
under the writer lock. Only first creation gets a 1.5 second SQLite progress
budget, checked every 5,000 VM instructions and again before commit.
The index, five CI tables, two [specification event](specification-pr-events.md)
tables and source seed commit together. The writer adds the two tables to
an intact original CI schema in one transaction without replacing the seed. WAL readers can
continue, but other writers can wait for this entire transaction. SQLite
cannot preempt a stalled filesystem operation, commit or checkpoint with
a progress callback. Allow space for the index, sort and WAL. Live reads
and writes keep their 250 ms progress budget and unchanged lock waits.

Contention, interruption or an overrun leaves retention unavailable on
that queue instance. There is no polling retry. Reopening the queue retries
an absent schema or validates the committed one without changing its seed.
An incomplete schema, unexpected stored readiness DDL or invalid source
fails closed without repair. Even a hand-built equivalent schema with
different SQL text can be rejected. The active store and its readers pin
the file identity and seed. Preserve the native database and WAL together.

For an isolated regression run, use
`bash scripts/test.sh --ci-tests-only tests/test_ci_ready_store.py tests/test_worker_management_bridge.py::test_bridge_requires_the_committed_queue_store`.
The synthetic 288,423-row case injects elapsed time into SQLite progress
checks. The verified subscription test in
`tests/test_management_event_delivery.py::test_authenticated_reload_worker_to_verified_webhook`
also builds that history and requires local TLS and Unix sockets.

## Local delivery view

The private worker reader exposes a repository-bound source and high-water
position, ordered pages of at most 50 retained events, and a check of one
exact event. Pages include fenced events so a consumer can retain unresolved
work. Registration starts at the current watermark. A known stale event
returns false. An unknown event, mismatched cursor or unavailable history
raises `ReadyUnavailable`. Readers open SQLite read-only and make no network
request. The worker never receives a subscription credential.

The PR detail stage `pr.ci-readiness` reports a local retention result.
Callback acknowledgement and confirmation from a client are independent.
See `tests/test_ci_ready_store.py` for concurrency, recovery and failure
controls, and `tests/test_ci_ready_worker.py` for signed HTTP intake, wire
cost, acceptance during final verification and the mounted dashboard.
