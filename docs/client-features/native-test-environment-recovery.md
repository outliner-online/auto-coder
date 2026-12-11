# Native test environment recovery

An ordinary review can select a valid native test but be unable to launch it
because its configured environment is unavailable. A controller-confirmed
interruption can retain one recovery opportunity. A saved verdict, diagnostic
string, command output or formerly ready checkout does not create this
opportunity.

## Interrupted request and publication

The validator captures the complete request before bounded display metadata is
produced. It includes the repository and PR, head and base, validation snapshot,
requirement manifest and adoption, complete review-input identity, effective
profile and configuration digests, exact requested and translated target,
command arguments, failure stage and remaining selection-correction allowance.
The controller adds the original attempt ID and start sequence and the current
PR opening. This distinguishes a later reopening at the same commit from the
original work.

Only a definitely unstarted test with intact source and revision fences and a
confirmed missing executable or normally completed nonzero preparation/readiness
command qualifies. Source drift, invalid configuration, timeout, interruption,
unknown execution, a launched test and failed adjudication do not qualify.
Preparation remains separate from test and semantic evidence.

The accepted interruption is staged in the existing adversarial-attempt store
before native publication. It remains inert until the corresponding dedicated
reviewer App's native review is confirmed with the same commit, attempt ID,
start sequence and effective `INCONCLUSIVE` verdict. Activation records the
native review identity and marks publication in the same durable write. Exact
publication reconciliation after a lost response uses the same transition. A
legacy comment or conflicting App, attempt or verdict cannot activate it.

## Single-use durable lifecycle

The existing `AdversarialValidationAttemptRepository` owns the recovery record
inside its original attempt entry. The deadline is derived once, normally sixty
seconds after confirmed activation. Repeated observations and process restart
preserve that deadline and request identity.

| Phase | Meaning |
| --- | --- |
| `staged` | An accepted interruption awaits exact native publication confirmation. |
| `pending` | Confirmed publication retains one finite delayed recheck. |
| `reserved` | One live controller has durably acquired the recheck before setup. |
| `spent` | The owned recheck failed or was unverifiable; no additional automatic recheck is granted. |
| `consumed` | Matching live readiness atomically allocated one distinct successor attempt. |
| `invalidated` | A positive identity change or newer attempt permanently retired the old opportunity. |

Reservation and successor allocation use the existing cross-process transition
lock followed by the short attempt-store lock. Two processes that observe the
same pending origin cannot both reserve it. Store locks are never held across
setup, native tests or model calls. A reservation grants no test, provider,
publication, correction or merge effect by itself.

The reservation owner is local to its repository instance and process. A token
read from disk cannot reconstruct that ownership. An interrupted reservation is
never reclaimed by elapsed time or redelivery. Failure to read or persist a
transition grants no new execution. A successor persistence operation is
single-use even when its commit is uncertain: the surviving state is reserved
or consumed, and neither can replay after restart.

Consumption requires the actual preparation handle produced by successful fixed
commands in the same still-bound checkout, with current source, target and
configuration checks. A persisted `ready` receipt is not such a handle. The
store revalidates the origin and allocates the successor and consumes its budget
in one write. The successor is tagged with its original recovery attempt and
cannot replenish the budget if it fails again. Independently authorized later
ordinary attempts remain available.

Temporary evidence unavailability before reservation preserves pending work.
Confirmed changes to the opening, head, base, contract, review inputs or runner
configuration invalidate the old identity. Starting a newer attempt for the PR,
even on another head, also invalidates active older opportunities. Restoring old
configuration or returning to an earlier head cannot revive invalidated work.
The original attempt and accepted semantic evidence remain historical records.

## Automatic scheduling and ordinary gates

After exact publication confirmation, ordinary PR processing returns a non-error
deferred outcome with the record's original deadline. The existing durable
invalidation queue retains that wake across restart; no new commit, webhook or
manual force is needed. Failed queue persistence retains the original processing
claim instead of acknowledging the work. A temporary metadata or contract outage
may defer observation again under the existing read policy without changing the
original recovery deadline or spending an unreserved opportunity.

At the due wake, current automation, CI, review-thread, review-count and scheduler
admission still apply. An applicable environment hold remains non-passing at the
review limit; the cap cannot authorize a new review or clear the PR for merge.
Existing correction, closure, explicit force, changed-head and quota recovery
paths keep their independent precedence and policies.

The owner reserves before preparing a fresh isolated worktree. It keeps that
worktree and its source binding alive while readiness, successor allocation,
the exact native test and ordinary adjudication run. The test starts before the
fresh reviewer call, uses the saved target and remaining single selection
correction allowance, and supplies the real outcome together with accepted
observations and unfinished questions. A formerly accepted observation keeps
its evidence origin. Preparation or a zero test exit alone never grants PASS.
The ordinary acceptance, publication, CI, thread, Strong and final merge gates
remain independently required.

## Spent opportunities and operator action

A failed, interrupted or uncertain recheck has no automatic environment timer.
Its reserved/spent state remains visible and non-passing. Fix the deployment's
tooling or repository profile, then use an independently authorized ordinary
review trigger, such as the existing explicit force operation. A controller
restart, duplicate invalidation or returning to the old configuration cannot
reclaim the origin's spent reservation. Generic saved INCONCLUSIVE, BLOCKED and
ERROR results and post-test adjudication failures receive no environment retry.

## Processing diagnostics

The existing `pr.adversarial-validation` stage emits
`native-environment-recheck-scheduled`, `native-environment-recovery-wait`,
`native-environment-recovery-admitted` and `native-environment-recheck-failed`
effects. Bounded facts identify the reason, original attempt, durable phase,
original recheck deadline, observed recheck outcome and successor where one
exists. Admission means one successor was allocated; it does not mean the test
or review passed. See [dashboard observability](../dashboard-observability.md).

## Verification

`tests/test_native_recovery_attempts.py` exercises real fixed preparation and
readiness commands in a committed temporary repository. Its contention case
starts two independent processes after both read the same pending state, proves
that the losing process actually contends on the operating-system lock while
the winner holds its reservation write, and observes exactly one preparation
and successor. It also checks exact publication, unchanged deadlines after
restart, spent and interrupted reservations, changed inputs and openings,
supersession on another head, source rejection and persistence failures before
and after atomic replacement. Setup alone never launches the test in these
store-boundary cases. Production review and worker integration provide the
separate qualification, scheduling, adjudication and effect checks.

`tests/test_native_recovery_continuation.py` executes real native processes and
checks source/configuration/input drift, live-workspace ownership, session loss,
compound requirement evidence and the original correction allowance.
`tests/test_native_recovery_pr_flow.py` exercises real preparation, native review
confirmation, restart, contender admission, failed rechecks, the review cap and
independent final CI. `tests/test_native_recovery_worker.py` exercises the actual
durable worker and queue, including a rejected SQLite deferral write. Run these
four bounded files with `INSIDE_TARGET_EXECUTION=true bash scripts/test.sh
--ci-tests-only` followed by their paths. The complete source suite runs in CI.
