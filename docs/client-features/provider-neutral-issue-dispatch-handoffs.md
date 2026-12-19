# Provider-neutral Issue dispatch handoffs

`IssueDispatchGuard` is the durable admission authority for one logical Issue
implementation attempt. Its identity consists only of repository owner/name,
Issue number, and the caller-supplied implementation-attempt identifier.
Backend configuration names and resolved providers describe candidate handoffs;
changing either does not create another logical attempt.

The guard writes a unique claim incarnation to SQLite before authorizing a
remote callback. Pending, accepted, indeterminate, failed, and deferred claims
suppress every other candidate, including local candidates and candidates for a
different cloud provider. Only an adapter-classified `NOT_STARTED` observation
durably releases the current incarnation. Exceptions, missing responses,
missing tasks, and absent PRs remain indeterminate. Late finalization from a
released incarnation cannot alter its successor.

Consumers receive structured `DispatchResult` values rather than parsing action
strings. Results retain the logical identity, backend, provider, provider task
or session reference, diagnostic, claim incarnation, and secondary-tracking
completeness. `LOCAL_COMPLETED` means only that the synchronous invocation
finished; it does not claim merge or requirement satisfaction. Remote acceptance
requires a provider reference. If secondary tracking fails, accepted ownership
and its incomplete-tracking state remain durable and suppress replacement work.

CloudRun and `cloud.csv` are migration inputs. Matching CloudRun records become
suppressing attempt ownership. Pending records remain uncertain, and
contradictory run/binding references for the requesting attempt defer.

When a requesting attempt has no matching CloudRun of its own, an issue-level
`cloud.csv` binding is first resolved against every other attempt's durable
`REMOTE_ACCEPTED` handoff for the same repository/Issue (exact provider family
and case-sensitive task/session id; a missing legacy backend does not defeat
the match, but an incompatible populated one does). A binding uniquely
attributed this way to a different attempt is that attempt's own ownership,
not the requesting attempt's: it does not block ordinary dispatch, is never
copied onto the requesting attempt, and the other attempt's record and
`cloud.csv` binding are left untouched. `get_other_attempt_ownership` exposes
this attribution for diagnostics without suppressing or authorizing either
attempt. Only a genuinely unassociated binding (no qualifying accepted
handoff), or one matching several attempts or an incompatible backend, still
blocks automatic dispatch for that Issue. A caller may explicitly authorize a
separate new attempt in that remaining ambiguous case; the old binding is
retained in the legacy ownership table and remains inspectable rather than
being assigned to the new attempt.

`dispatch_candidates` consumes a caller-ranked sequence without partitioning it
by execution mode. Local and remote adapters acquire the same claim, each unique
candidate is attempted at most once, and only a confirmed `NOT_STARTED` result
releases ownership and advances the sequence. Empty or fully rejected sequences
return an explicit deferred result rather than silently selecting a default.

Provider clients must supply genuine provider references. In particular, a
successful Claude Routine HTTP status without a usable session reference is an
indeterminate send; no locally generated session identifier is persisted. The
legacy cloud selector likewise advances only for explicit pre-submission quota
or not-started rejections. General post-boundary failures stop the pass.

Both ordinary engine routes now resolve the aliases supplied by their existing
public local or cloud selector and pass that single ranked sequence to the same
boundary. The selected local alias is instantiated as a one-backend manager, so
its invocation cannot rotate to another configuration. The engine retains the
structured result alongside presentation actions and distinguishes synchronous
local completion from a provider-accepted remote handoff. Difficult/high-score
and explicitly owned retry routes remain on their dedicated continuations.

Claude Routine publishes its genuine
provider reference to the dispatch adapter before secondary CloudManager
tracking; a binding failure therefore remains `REMOTE_ACCEPTED` with
`tracking_complete=false` across restart. Local workflow exceptions propagate
back to the adapter, which retains workspace side effects and records an
indeterminate result instead of `LOCAL_COMPLETED` or launching a fallback.
