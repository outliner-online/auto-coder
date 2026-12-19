# Capacity-refill fault isolation

The long-running automation engine contains ordinary Python exceptions at the
capacity-refill boundary. A local implementation-slot observation failure is
reported as `capacity_unavailable`; the engine retains its refill opportunity
and retries only that observation after a bounded delay. A validated read of
the real slot store clears this transient disposition and immediately permits a
fresh refill evaluation.

Every read-only capacity check in a refill pass uses the same validated slot
snapshot boundary. A failed entry, per-candidate, or post-dispatch observation
therefore remains `capacity_unavailable`; post-dispatch failures also keep the
refill opportunity pending when the recovered store identity is unchanged.

An unexpected candidate failure is not safe replay evidence. The engine records
an `intervention_required` pause for the actual Issue (or the repository when a
target cannot be identified). A pending-work persistence failure always widens
that pause to the repository because no Issue in the repository can prove a
durable timed handoff while the shared store is unavailable. Existing records
are left intact. Other target-scoped faults leave established invocation
ownership intact and continue considering independent Issues. All automatic candidate origins
consult the same engine-lifetime pause before beginning evaluation, so a queued,
pending-work, or newly enumerated copy cannot bypass it. Intervention pauses do
not expire and are discarded only with the engine instance; they are not a new
durable replay authority.

Supported strict-snapshot admission refusals encountered during refill
enumeration are retained as ordinary timed pending work before another target
read can occur. Pending-work entries consult intervention barriers before any
strict refresh or revision supersession, leaving their durable effects
unfinished while paused. An unreadable pending-work store instead creates a
repository intervention fault with ERROR diagnostics.

`get_status()` exposes active entries through the additive `refill_faults`
collection. Each entry includes repository, optional target, phase, exception
class, disposition, and a UTC epoch `retry_not_before` (or `null`). The first
observation of a changed fault is also logged at ERROR with its traceback.
Cancellation and process stop signals are never converted into refill faults.

On the Release maintenance path, a typed network transport failure from the
ordinary initial strict Issue resource GET is unavailable read evidence. Only
the exact GET operation, repository and Issue identity at that pre-effect call
site qualify. The controller retains one coalesced `issue-processing` obligation
with reason `read_unavailable`. Fresh intake uses an unknown content revision;
a pending handler whose first strict read confirms its retained revision binds
its second-read handoff to that exact claimed identity. It preserves the existing
retry count and unfinished effects, including completed-effect receipts, rather
than creating a second empty-revision owner. The binding is scoped to the engine,
repository, Issue and stage and is reset on return or exception. It emits a
Deferred `issue.strict-refresh` result carrying the original delivery certainty.
An indeterminate GET remains indeterminate delivery, without implying that GitHub
never received it. No admission, ownership reservation, label write or provider
handoff is authorized by the failed read.

The existing pending store applies its one-second retry floor, maximum retained
deadline and existing three-attempt budget. Duplicate automatic intake leaves the
retained read to the pending scheduler even after its deadline; read exhaustion
is retained as `read_unavailable_retries_exhausted` and stays blocked. This reason
distinguishes this bounded handoff from pre-existing empty-revision operational
blocks, whose intake dispositions remain unchanged. The existing selected
pending-work retry can rearm this read-specific exhausted row; it resets only
that selected budget and still resumes through fresh ordinary admission. A reopened store and new controller resume through the strict reader and
ordinary readiness, relationship, dependency and ownership gates. Edited content
is freshly evaluated, never restored from the carried candidate. Closure, lost
readiness, new unresolved children or another active owner prevent implementation.

The exception does not cover refill enumeration, later serialized/final snapshots,
relationship reads, explicit retries, lifecycle continuation, attempt advancement,
mutations, PR reads, generic failures, or failed persistence.
Those retain their existing dispositions; no historical intervention record is
cleared. Main has a different ordinary Issue identity-validation boundary and
requires a separate reachability assessment and port. Scheduled page overlap
(#3158), historical fault replay, production operations and deployment are outside
this change. Offline regressions live in `tests/test_initial_issue_read_recovery.py`.

Revision-scoped coalescing and sustained-failure regressions use the real strict
HTTP adapter and handler/store settlement boundary in
`tests/test_initial_issue_read_recovery.py`. The threaded second-read cases also
drive the real scheduler. A stale retained revision is superseded after one fresh
GET, before common dispatch; recovery after a retained second-read failure
consumes one ordinary evaluation. Later same-resource reads, mutations and
unknown post-effect failures retain their previous non-automatic dispositions.

A received HTTP 503 on that same initial native resource GET also qualifies as
unavailable read evidence (#3177). It retains `remote_error`, HTTP 503,
`http_response_received` and applicable Retry-After metadata. The strict adapter
preserves that typed response only for the Issue resource; relationship reads
and other statuses keep their previous policy. The initial caller still proves
pre-effect scope: a later snapshot or post-effect 503 receives no reevaluation
authority. Retained reads at either pending refresh share the same existing
three-attempt budget, retained deadline and governor admission. No old
intervention pause is cleared. The independent received-response regression is
`tests/test_received_issue_503_recovery.py`; the existing initial-read matrix
also runs received 503 controls alongside the no-response cases.

The first snapshot can fail after GitHub returns 503 headers but before the
body finishes. The controller uses the matching wire receipt and its Retry-After
even in that case. It makes no immediate second request. A body interruption
on another status or outside initial admission keeps its original disposition.
Successful responses and unrelated resource reads need no 503 metadata.
