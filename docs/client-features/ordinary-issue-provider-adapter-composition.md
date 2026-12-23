# Ordinary Issue provider-adapter composition

Ordinary Issue dispatch keeps candidate ranking in the repository-scoped quota
selector and passes that ordered list to `OrdinaryIssueAdapterComposition`. The
composition resolves configured aliases, constructs the existing local backend
manager or calls the existing remote provider effect owner, and adapts observed
acceptance into the shared `AdapterOutcome` used by `IssueDispatchGuard`.

The boundary receives the Issue snapshot, attempt identity, retry authority,
provider candidates, and narrow effect-owner ports explicitly. It does not own
an `AutomationEngine`, transport client, or state-store replacement. The guard
continues to permit fallback only after `NOT_STARTED`; local or remote
acceptance, local completion, and indeterminate entry stop candidate selection.
Remote acceptance still comes from the provider observer, matching cloud
binding, or matching accepted Codex run rather than action text.

## Ordinary Codex Cloud publication conflicts

Direct Codex Cloud callers can also supply a managed attempt and incarnation.
They receive a list of actions on accounting or publication refusal, including
when a concurrent submission makes a reconstruction receipt stale. The ordinary
adapter explicitly opts into typed refusals with `ordinary_dispatch=True`.
Only the invocation refused before entry is deferred. The winning submission
retains its publication role and delivery evidence even if its response is lost.

A reserved implementation role excludes competing publishers before submission.
Only a confirmed binding identifies a native PR. Provider delivery has separate
evidence in the submission journal. A missing task ID cannot rule out delivery.

For fresh managed launches without retry authority, capacity, accounting setup
and operation registration precede role acquisition. The first step inside the
owner-locked callback reserves the role. Final contract and destination checks
still run with that role in place. A refusal before callback entry creates no
role and reports a deferred dispatch with incomplete accounting. The dispatch
guard continues to suppress fallback and automatic re-entry.

A distinct active implementation owner stops submission. A fresh launch
settles its newly registered operation as undelivered under the fence. Retry
launches still check publication ownership before accounting reconstruction
so a blocked retry claim cannot be imported as outstanding work.
An explicit retry records `definitely-not-started` against its unchanged creation
claim. The guard releases only the rejected incarnation and ends the candidate
sequence without fallback. The retry cannot reopen the earlier generation,
release its slot or retire its role. A changed claim or failed settlement keeps
dispatch suppressed. Existing records require no migration.

If a managed explicit retry wins a new role and production accounting fence
setup raises before execution, the controller can withdraw only that exact
unpublished reservation. It compares the current handoff under a SQLite write
transaction and verifies the binding and member claim under their ledger locks.
Only confirmed withdrawal allows the unsent result to commit. A reused role,
recovered member claim, changed handoff, observed PR or uncertain write keeps
dispatch suppressed. Existing accounting and publication history are retained.
This rule does not cover exceptions from fence execution or provider submission.

The dashboard shows a deferred Codex Cloud dispatch for this refusal. See
[dashboard observability](../dashboard-observability.md#codex-quota-transport).

## Ordinary Codex Cloud read deferrals

For a fresh ordinary managed Codex Cloud attempt, an exact typed retryable
GitHub read refusal during provider-entry or final fenced contract revalidation
can carry the effect owner's structured proof that submission was never entered.
Presentation strings and absent journals never establish that proof. The fenced
site must first settle its newly registered operation as definitely not delivered
and retire its exact unpublished product role under the existing owner lock.
Stale ownership or any failed settlement retains suppressing unknown state.

The dispatch guard retains the Issue, adopted revision, logical attempt,
execution incarnation, phase, reason and retry deadline durably. This disposition
ends the candidate sequence without fallback or an immediate retry. Before the
deadline even healthy reads cannot admit another send. Afterward normal Issue
processing must recheck the original adoption, repository pair, current contract,
provider admission and ownership. Only then may it reserve a new execution
incarnation for the same logical attempt; earlier accepted or unresolved delivery
is never released. Changed adoption during the wait cannot retarget that attempt.
No explicit retry authority, PR follow-up or other-provider behavior changes.
The original thirteen-column `issue_dispatch_handoffs` schema stays unchanged.
Typed read evidence is additive side storage keyed to the exact repository,
Issue, attempt and incarnation, and bound to a snapshot of its suppressing
`deferred` guard row. Publication of that evidence, guard finalization and exact
cleanup are transactional. An older controller can still admit unrelated work
and reads an unfinished wait as suppressing ownership, even after its deadline.
If an old writer changes the guard row, its previous side evidence cannot
authorize release; missing or mismatched evidence retains suppression. Current
normal admission alone can consume unchanged qualified evidence when due.
No historical accepted/unresolved receipt is rewritten and no release procedure
or incompatible table alteration is introduced.

`tests/test_issue_dispatch_shared_version_store.py` loads the exact deployed
`9b9dce266e35f139ceb37c67b1a8cf2fe687db96` guard from local Git objects and
checks old→new→old admission and new→old→new unfinished waits in isolated stores.
It also checks old-writer changes, atomic side-write/cleanup failure and ordinary
adopted-contract resumption at both read sites. The native invalidation schema
is unchanged and its free-form reason remains readable by that old queue.
Slot accounting and publication roles continue using their existing settled and
withdrawn records; they add no persistent fields or enum values.

`IssueImplementationService` records the existing semantic
`implementation_not_started` receipt only from this durable result, preserving
the owned-start history while allowing normal re-evaluation. It retains the
slot and its accounting rather than releasing unrelated owner work. The engine
also carries the recorded deadline in its existing `retry_not_before` field.
The durable invalidation worker consumes this typed result explicitly, retaining
`issue_provider_read_deferred` at the effective deadline rather than applying its
generic operational-failure backoff. Later queue retry or stabilization bounds
still take precedence. A failed wait write stops the worker with its processing
claim retained and the error visible; it cannot acknowledge or release that claim.

Capacity refill and an already-running pending Issue evaluation transfer this
same execution's wait to the existing native invalidation queue. Only a confirmed
durable handoff completes the old pending-evaluation effects. This is provider
read-wait custody, not specification-intake authority. Refill skips the waiting
target before another strict snapshot read. New notifications, restart and an
older in-flight completion cannot erase the retained retry deadline. Due work
uses the ordinary invalidation scheduler and all current Issue gates.
The ordinary evaluation entry and implementation lane also consult this native
wait before spending authority reads. Explicit retry and continuation authority
retain their existing separate handling.

`tests/test_ordinary_cloud_read_deferral.py` drives `_dispatch_issue_candidates`
with a real adopted Git artifact and isolated durable stores. It reopens those
stores across early and eligible passes, counts actual fake-transport entries,
and covers lost responses, string-only refusals, stale ownership, failed writes,
already published roles and changed adoption.
`tests/test_ordinary_cloud_read_wait_worker.py` additionally drives native
invalidation, worker persistence, scheduler due selection and healthy resumption
for both sites. It checks later orthogonal bounds, unknown-delivery controls,
failed wake writes, refill/pending-work custody and older-completion races.

The original extraction does not change difficult/high-score routing, synchronous
legacy dispatch, ordinary quota ordering, prompt construction, notifications,
or trace event fields and stages. It is therefore observability-neutral: the
same production selection and local-job events are emitted at the same effect
boundaries, so the dashboard production-to-view contract and its documented
trace scenarios are unchanged.

The read-deferral correction adds a deferred `issue.dispatch.codex-cloud` result
with `phase`, `reason` and `retry_at` facts. See the runnable production trace
contract in [dashboard observability](../dashboard-observability.md).

## Issue destination admission

An implementation Issue may select an existing branch in its own work
repository. Put one case-sensitive field at the beginning of a line.

```text
Target-Branch: release/R
```

Use a short Git branch name. Indented lines, quoted examples, fenced code,
HTML comments and parent descriptions cannot select a destination. An empty
or duplicate field, invalid name, missing branch or unverifiable GitHub
response defers new work. Correct the field or restore access before the
first binding. A tag, local checkout or revision expression alone cannot
supply the required remote head.

The ordinary adapter checks the adopted pair and uses the Issue dispatch
database to bind the branch name once per repository and Issue. Without a
field it retains the adopted implementation branch. Competing admissions
read back the winning binding. Retries and subsequent body edits cannot
retarget the Issue. The explicit head may advance. New targeted work waits
while it is missing or unreadable. Previously issued effects retain their
own identity. Pre-upgrade work without a binding requires reconciliation
before applying an explicit declaration.

The controller exposes the stored choice through
`IssueDispatchGuard.bound_destination`. A controller slot pins its adoption
before candidate selection. Only subsequent implementation attempts and
publication receipts count as pre-existing implementation work at this
boundary. A missing binding for a previously targeted local job stops
readmission even when the original field has since been removed.

Local daemon and explicit `process-issues --only` execution use the durable
[Issue workspace](asynchronous-issue-job-workspaces.md) and its selected
source. The synchronous fallback without a job store cannot preserve a
targeted workspace and defers the Issue. The shared worker configuration
stays unchanged.

For [cloud implementation](codex-cloud-initial-pr-publication-contract.md),
the Codex Cloud route supplies the repository environment and the selected
branch to the CLI. Claude Routine cannot select a branch in its text-only
HTTP request, so explicit targets defer before any POST. A retained launch
or retry record that contradicts the binding also defers before dispatch.
When the high-score cloud selector is empty, the controller checks both
local and cloud history before returning a prior receipt or starting a
synchronous implementation. A matching receipt keeps its original provider
claim even if the branch is temporarily unreadable. A missing or conflicting
binding blocks fallback even after the Issue author removes the field.

## Ordinary implementation after a replacement adoption

A worker can start a fresh implementation when a replacement specification
for the same submitted member supersedes a settled local `CANNOT_FIX`.
It checks the ordered adoption, family source, repository pair, destination,
slot and provider pins, transferred job, result artifact and publication
evidence. Running work, conflicting ownership, missing evidence or uncertain
publication requires reconciliation. A specification merge alone cannot
release an earlier attempt.

The worker serializes admission for the Issue and uses a durable retry request
keyed by the adopted implementation generation. Slot acquisition compares
the idle reservation incarnation, generation and activity revision, then
rechecks the adoption. A restart after a confirmed pre-dispatch refusal can
use the non-start receipt bound to the exact owned execution. A new
attempt keeps the previous ownership record. If capacity prevented
acquisition and the adoption changes, the worker invalidates only a
confirmed unused automatic request after checking for active work.
A confirmed PR for the current job and its retained binding count as
an already admitted implementation. Conflicting roles still defer. Duplicate wakes for an owned generation
do not create another retry. An explicit retry still needs its own authorized
request. Cloud thread follow-up cannot cross adoptions.

The new execution and provider claim receive separate immutable pins. Prior
jobs and evidence remain available. Product publication, current CI, review
and merge authorization still follow the ordinary product workflow.
