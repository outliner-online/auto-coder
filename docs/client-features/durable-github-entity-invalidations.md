# Durable GitHub Entity Invalidations

A claimed PR invalidation or pending PR evaluation passes its uncached REST
response directly to initial admission once. The repository, PR number and
commit history head must agree, and the same native metadata and publication
checks apply. A list or queue snapshot cannot substitute for that response.
Dependency readiness and reserved dispatch retain their independent refreshes.

When an active execution on the same logical owner prevents ordinary PR
admission, the worker retains the PR invalidation with a 60-second retry
deadline. The deadline survives restart and respects longer existing bounds.
At expiry the scheduler sends the PR through fresh ordinary admission, including
current HEAD, CI and review checks. A still-active execution defers it again.
Finishing the execution requires no new webhook to resume evaluation.

This wait uses the existing timed PR processing path. Free global capacity
cannot lift it. An owner record or provider membership alone does not trigger
it. See [capacity waits](durable-pr-capacity-waits.md) for the separate case
where the implementation limit prevents admission.

A typed GitHub failure while verifying a PR closing directive or Issue-bearing
branch during startup ownership discovery is retained unchanged under the
repository's `startup-reconciliation` pending-work identity. The daemon remains
responsive to shutdown while recovery is incomplete, retained slots remain
occupied, and an unverified PR never receives fabricated standalone ownership.
Existing pending-work policy controls resumption: eligible admission/throttle
failures retry automatically; indeterminate transport failures remain an
operational block for targeted `pending-work retry` or a fresh startup attempt.
A successful recovery repeats discovery before enumeration and preserves open
implementation PR membership.

Caught operational failures during durable entity reevaluation retain a SQLite
retry deadline at least 60 seconds after handling, in addition to later existing
stabilization or retry bounds. Transport errors and malformed authoritative
responses do not mean absence or completion. Generic scheduler wakes, newer or
duplicate notifications, and reconstruction cannot clear this deadline; the
ordinary invalidation scheduler automatically refreshes current authority when
it becomes due. Newer notifications received during the failed evaluation remain
part of its unfinished generation. Definitely-not-sent governor deferrals retain
their existing independent deadlines, and cancellation still releases interrupted
work for recovery.

An ordinary managed Codex Cloud Issue's structured, same-execution pre-submission
read deferral retains `issue_provider_read_deferred` at its recorded deadline,
plus any later existing queue or stabilization bound. It does not use the generic
60-second failure retry or specification-intake classification. The worker stops
with its processing claim intact if this write fails. Refill and pending Issue
evaluation can hand the exact wait to this same native queue without taking an
existing claim. An older in-flight evaluation leaves a follow-up generation and
preserves this deadline when it completes. Generic notifications and restart do
not shorten it. Early queued races re-park before authority reads; due selection
re-enters all normal Issue, edition, generation, ownership and provider gates.
See `tests/test_ordinary_cloud_read_wait_worker.py` for production-worker,
resumption, failure, unknown-delivery and handoff regressions at both read sites.

For a previously verified managed Codex publication whose required source
Issue GET returns HTTP 500, 502, 503 or 504, or a classified 403/429 throttle,
the worker retains the same PR invalidation with the HTTP status and a deadline
at least 60 seconds away. GitHub's existing response classifier distinguishes
primary and secondary throttles from access denial. A later Retry-After,
primary rate-limit reset or existing queue bound takes precedence. The normal
HTTP governor continues to enforce its shared cooldown and episode backoff
before another request can send. At the deadline
the ordinary worker reads current authority again before eligibility checks.
The processor also propagates this retry when a later revalidation fails after
healthy ingress, before projection, empty-diff closure, or label handling.
Conflicting or
unaccepted Codex launches keep their existing ownership fence.

Native managed-intake Bot denials do not participate in webhook custody. The
ordinary `invalidate_entity` path writes its existing durable transition without
opening or revoking the optional denial store. During later intake, an indexed
read of the scoped native Issue/comment delivery history fences older denials.
That history survives queue completion and restart; distinct native deliveries
remain distinguishable when their pending generations coalesce. Duplicate
deliveries, unrelated entities and ordinary unchanged specification observations
do not advance the scoped fence. A claimed invalidation always requires fresh
native intake, including when no delivery identifier was supplied. These facts
only disable negative reuse; they cannot authorize a submission or provider call.
See `tests/test_native_bot_webhook_handoff.py` for actual webhook/queue handoff,
optional-cleanup failure, stale-denial restart and claim controls. Existing queue
write, acknowledgement, coalescing and recovery semantics are unchanged.

Scheduled changed-Issue custody is likewise independent of optional Bot-denial
bookkeeping. A successful complete native list produces ordinary durable
invalidations and the normal cursor update even when the denial table cannot be
created, migrated, read or maintained. Optional schema work uses its own
transaction after mandatory intake schema commits. Failed/partial native
enumeration produces no handoff or cursor advancement, and retains its primary
error if optional cleanup also fails. Real mandatory state and cursor failures
still propagate. `tests/test_native_bot_polling_handoff.py` verifies those exact
producer/queue/cursor boundaries with SQLite authorizers and an actual mandatory
database lock, plus optional change-journal indexing/read controls.

If the retry transaction fails, the affected worker exits with its processing
claim retained; it neither acknowledges the entity nor immediately releases it
for another read. A repository-scoped `worker.failure-backoff` diagnostic reports
`deferred` only after persistence succeeds, or `failed` when persistence failed.
An error-free pending PR-review result also remains unfinished: completion is
revoked before its retry transaction. If that transaction fails, the worker
stops with the same processing claim and emits only failed persistence evidence;
it cannot acknowledge the claim or clear a newer generation. A successful
transaction preserves the pending-review deadline and any later existing bound.
The dashboard detail evidence displays the recorded reason, retry time and
generation. This diagnostic is retry scheduling evidence, not implementation,
provider delivery or business completion. Diagnostic failures cannot change the
durable transition. See `tests/test_invalidation_failure_backoff.py` for the real
worker/scheduler/SQLite and dashboard-row regressions.

  durable_github_entity_invalidations:
    description: "Coalesces webhook notifications into durable authoritative reevaluations keyed by GitHub entity identity."
    implementation: |
      DurableInvalidationQueue, EntityIdentity in src/auto_coder/entity_invalidation.py,
      invalidate_entity, _enqueue_pending_invalidations, _worker_loop in src/auto_coder/automation_engine.py,
      process_github_payload in src/auto_coder/webhook_server.py
    behavior:
      - "Relevant webhook deliveries persist only repository, entity type (issue or pr), and entity number; payload snapshots are not queued as authority. Complete Issue payloads also update a process-local advisory observation cache used solely to refuse admission. Relevant entity notifications invalidate repository-wide negative results before queue I/O, so parent, sibling, and reverse-dependency edits fence in-flight results; out-of-order snapshots cannot restore old refusal evidence."
      - "Completed BLOCKED admission results can be reused without GitHub calls for up to 300 seconds, keyed to the repository change epoch and effective configuration. READY, successful admission, deferred results, and incomplete publication are never cached as refusals. Restart discards the cache and startup reconciliation invalidates prior observations. A miss always follows the existing cache-bypassing admission path; cached evidence never starts implementation."
      - "If usable refusal evidence arrives during a worker's initial Issue-refresh admission wait, that unsent GET is cancelled and the worker rechecks the completed refusal before acknowledging its generation. Evidence that changed again releases the claim for reevaluation. Closure/family preparation, Review routing, and final execution reads retain their authoritative path. Webhook intake wakes local admission waiters after fencing and updating observations."
      - "Durable reissue-required stops are consulted before family enumeration and validation, including a known parent's terminal stop. Webhook body/relationship changes discard inherited negative evidence; terminal Issue-number markers themselves survive edits. Workers acknowledge completed refusals instead of retrying them as operational errors, preserving newer invalidation generations. Dashboard traces expose issue.cached-blocked-admission with the actual reason and negative-only evidence source."
      - "Notifications received while an entity is dirty or waiting in the worker queue coalesce into its current generation; only a notification received after a worker begins processing advances the generation and forces one subsequent evaluation. That evaluation may only refuse from local evidence; otherwise it refreshes authoritative state."
      - "Dirty and in-flight records use SQLite durability. Startup recovers interrupted work before workers enter steady-state processing."
      - "A record is completed after an explicit completed negative admission, or authoritative fetching and the resulting eligibility or processing decision; operational failures and cancellation return it to the dirty set. Incomplete blocked-publication effects are not a completed negative admission."
      - "GitHub delivery identifiers are persisted for deduplication, preventing a redelivery from advancing the entity generation or causing duplicate processing by itself."
      - "Webhook arrival order never selects the state used for a decision: semantically redundant or out-of-order notifications coalesce by identity, and the worker reads the current authoritative entity only after claiming that identity."
      - "GitHub issue, pull request, review, comment, review-thread, workflow, check, and commit-status events use an explicit material-action mapping; unsupported actions do not schedule work."
      - "Supported workflow, job, check, suite, and status deliveries are atomically persisted before HTTP acknowledgement; intake performs no GitHub lookup and malformed supported deliveries fail closed."
      - "CI deliveries retain only correlation identities and deduplicate by repository/delivery UUID. SHA-only obligations are correlated later with complete REST pagination and remain pending after lookup failure or restart."
      - "Known PR and unresolved SHA scopes advance durable observation epochs immediately, then coalesce with a two-second quiet window capped ten seconds after the first event; newer activity during an in-flight reevaluation is retained as one follow-up."
      - "Delivery UUID, event type, and action are retained with each affected entity for duplicate-delivery diagnostics, while signature verification and configured-repository scoping occur before invalidation."
      - "Steady-state Issue discovery is event-driven. After startup reconciliation, the ordinary product producer lists open PR identities at most hourly on its existing maintenance loop and registers previously unknown ones through the same durable queue. Workers fetch authoritative PR state and apply the normal admission rules."
      - "Each process startup performs one fail-closed, cache-bypassing REST reconciliation of every currently open Issue and pull request before webhook-driven steady state begins. The scan emits stable identities through the same durable invalidation queue as webhooks and preserves the shared creation-anchored Issue stabilization deadline; it never processes snapshots directly. Periodic PR discovery is a separate, PR-only operation. Partial enumeration keeps startup explicitly not reconciled and prevents steady-state loops from starting, while invalidation generations preserve newer concurrent webhook changes."
      - "A typed, definitely-not-sent governor deferral during a worker's strict authoritative refresh is retained on the same durable entity identity with its reason, API origin, generation, and an independent retry lower bound. The bound is no earlier than one second after handling, the governor deadline, the existing retry guard, or Issue stabilization; webhook and generic wakes cannot bypass it, restart recovery preserves it, and eligibility automatically wakes the ordinary strict-refresh path without holding worker or implementation capacity."
      - "A successful strict PR response must identify the requested pull request. Empty or mismatched metadata remains a visible malformed-authority error and leaves its reevaluation pending; only an authoritative 404 can represent absence."

## Confirmed managed product PR non-delivery

The ordinary closed-PR worker consumes the product merge policy's affirmative
`closed_without_delivery` evidence separately from permission to finalize managed
work. It retires only that PR's CI watches and completes the claimed invalidation
generation, then uses the existing owner-reclamation scheduler and slot safeguards.
This does not deliver or cancel the work, close its Issue, or start implementation.
An active sibling remains independently monitored and can retain owner capacity.

Unknown or in-flight merge effects, unavailable or conflicted evidence, formal
specification holds, and external merges without required attribution still defer.
A closed snapshot alone supplies no non-delivery authority. Watch retirement must
persist before the worker acknowledges completion; failures retain a durable retry.
Newer invalidations survive completion of the older claim, and a fresh open-PR
refresh restores existing watch history through the normal reopening path.

Successful PR-local retirement emits `pr.closed-nondelivery` as `COMPLETED` with
`work_settled=false`; it is not a successful merge-delivery event.

For a closed and merged product PR without retained approval, a confirmed role with
captured adoption evidence and a dated native merge bypass the passive wait for
[external delivery proof](external-product-delivery.md). If those inputs
are missing on an otherwise matching PR, the policy returns the typed
`MISSING_RETAINED_APPROVAL` pending cause. The strict refresh supplies both
the closed state and the exact native evidence for this wait. The worker
requires a confirmed implementation binding, the adopted repository pair,
matching base and head identities, full head and merge revisions, eligible work
and no ambiguous operation. Incomplete evidence keeps ordinary reconciliation.

A merged-PR invalidation uses one reconciliation outcome per claim. If native
merge evidence changes during the strict refresh, the worker defers the claim
for a fresh observation. It cannot retry immediately against a different head.

The queue retains the PR watches and a visible pending reason. Its existing
deferral origin stores a versioned comparison key covering those revisions,
binding, captured adoption evidence, work generation and operation. On ordinary wakes and restart
the consumer checks that local evidence and approval absence. Every 300 seconds
it renews an unchanged wait locally, without another GitHub read or trace result.
A changed local record, newly retained approval or conflicting strict refresh
releases the wait for normal verification. The key grants no authority.
A newly accepted relevant native PR event (including a due CI
delivery batch) or an authorized management recheck releases only this passive
wait for its target. Duplicate deliveries and unchanged watch promotions do not.
An event arriving during reconciliation retains a prompt follow-up generation.
Independent operational retry guards and stabilization bounds still apply.
Intake writes the wake marker into the existing deferral-reason field while
processing; the shared queue's tables, columns and SQL schema remain identical to the pinned
former version. It replaces neither an independent future retry reason nor its
deadline. A new processing pass consumes the marker before reading current
evidence, so it cannot release another unchanged passive wait. The accepted
native/operator intake transaction owns the marker; generic generation advances,
duplicate deliveries and unrelated targets cannot manufacture a fresh recheck.
Unknown/in-flight delivery, holds, unavailable or mismatched native evidence,
actual retained approvals and sibling PRs keep their ordinary behavior.

`tests/test_closed_product_invalidation.py` exercises the production consumer,
real SQLite restart, controlled clock, authenticated strict HTTP transport counts,
fresh evidence, explicit rechecks and independent peer behavior. Missing approval
never settles work, retires ambiguous state, writes native state or dispatches a
provider; actionable open PRs still require the ordinary independent approval.

## Periodic registration of missed product PRs

After successful startup reconciliation, the ordinary producer checks the
configured product repository's open PRs at most hourly, using a monotonic
deadline checked by the existing maintenance loop.
It uses a complete REST listing and queues only previously unregistered PR
numbers. A failed listing leaves the queue and startup status intact and can
be retried at the next hourly opportunity. Discovery stops on drain.

The existing open-target registry remembers PRs from startup and strict open
observations. Strict closed or absent observations remove a PR so a later
listing can discover it again. Startup rebuilds the registry after restart.
Before inserting, the queue checks its existing durable work row and rechecks
the live registry inside the write transaction. This covers a webhook that
registers or completes a PR while discovery is in progress and preserves normal
webhook generations. The shared SQLite schema stays the same.
Registrations carry no head, CI status, or execution authority.
Later webhook events, startup recovery, and CI-watch processing follow their
existing paths. The worker's strict refresh supplies the PR and current CI
checks for admission and evaluation.

`bash scripts/test.sh --ci-tests-only tests/test_periodic_pr_discovery.py`
drives the recurring producer and ordinary PR worker offline with the recorded
Outliner PR #6289 branch, head, base and successful run. It covers early wakes,
both webhook orderings, a webhook evaluation completing before periodic
registration, recovery of a committed row after a queue handoff failure, and
rediscovery after closed and absent observations.
