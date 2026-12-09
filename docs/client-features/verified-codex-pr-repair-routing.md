# Verified Codex PR repair routing

Repair effects for a PR associated with accepted Codex Cloud work use the durable,
repository-and-PR-specific publication attribution rather than the source Issue's
current cloud binding, task URLs, cached session fields, or backend preference. The
recorded backend reconstructs the original Codex client while historical Issue
bindings remain unchanged.

Normal CI continuation, unresolved-review repair, adversarial feedback,
merge-conflict follow-up, and upheld-adjudication delivery fail closed when the
attribution is unresolved, unavailable, conflicting, or changes before the final
provider call. Existing head, quota, shutdown, blocker, and repair-budget gates
continue to apply. Recipient-scoped delivery identities keep confirmed and
indeterminate receipts attached to the actual task, independently of PR-body URL
annotation.

Repair delivery traces are emitted only after the verified recipient accepts
delivery, so an attribution deferral or successful body annotation is never
presented as provider delivery. Codex CI requests additionally emit
`pr.ci-repair-request` with the exact head, canonical CI request identity and
admitted failure identities. Its `ACCEPTED_HANDOFF` outcome and explicit unknown
`attempt_started` mean a current or historical delivery receipt is confirmed;
they do not assert a new execution or green CI. The existing generic dashboard
projection exposes these facts without a renderer or schema change.

Ordinary Codex review repair distinguishes a current fence-construction refusal
from uncertain delivery using an exception on that invocation's native sender
stack, bound to the task and exact feedback identities. Only the ordinary review
coordinator explicitly opts in for that call; a repair target alone does not
enable the proof. Native CI, conflict and Strong paths retain their normal false
result on fence-construction refusal, including concurrent calls on the same
client. The opt-in is carried in call arguments, never shared client state.
Its authenticated coordinator releases only the fresh outer reservation acquired atomically by that
invocation. A later evaluation repeats all normal owner, adoption, head, quota
and automation checks before delivering to the existing task. Concurrent claims
are rechecked under the reservation's cross-process lock and never adopted by
the losing invocation. The exact ordinary no-send claim release revalidates the
pinned controller authority after acquiring the feedback-state lock and again
immediately before atomic replacement, including remove-only writes. Authority
loss while waiting or preparing the temporary file retains the original state
byte for byte, including unrelated pending and confirmed evidence.
Generic false results, provider uncertainty and historical claims remain guarded;
missing native journal entries or unrelated confirmed receipts grant no replay.
No existing claim is migrated or cleared on startup. Controlled production-path
coverage lives in `tests/test_codex_app_review_repair.py`.

A failed CI execution may admit one separate recovery request for the same
canonical CI request. Its retained receipt must match the current owner and
repair target, and complete native evidence must identify that request as the
current failed execution. The final provider boundary repeats the routing and
native failure checks. The actual transport baseline is the prior usable assistant
turn, not the failed turn. A narrowly bound failure witness is retained on the
new recovery record before sending so replacement of the failed native branch
cannot strand the original operation's retirement. An otherwise authorized new
CI request similarly retains its failed predecessor before replacing native
history. Each original head remains bound to its original operation, while the
new request requires its own fresh target authority. These direct witnesses do
not grant a send or replenish the recovery budget. The latest accepted work still
needs fresh native completion evidence, and the whole owner remains subject to
current-task and terminal-PR retirement checks. The same trace adds `effect=failed-execution-recovery`,
`native_request_identity`, `recovery_of`, `failed_turn_id` and `new_request_sent`
while retaining the original CI identity and delivery-only outcome. A consumed
recovery is reused across restart and cannot start an automatic recovery chain.

For an independently authorized new CI request, multiple logical receipts may
identify one failed non-CI follow-up rather than multiple physical sends. Complete
native history must tie every member to the same current failed user/assistant
pair. The consumer requires one accepted durable accounting operation whose
`CodexSendProvenance` lists exactly those members, with the same payload
fingerprint, causal baseline, acceptance time, current owner and recorded repair
scope. The historical receipt and provenance must agree on their valid recorded
head SHA; a distinct CI request may target a newer head on the same repository,
PR, owner incarnation, head branch and base branch. The new request requires its
own fresh head authority, including the final recheck. Matching text or receipt
metadata alone never proves grouping. Missing
members or provenance, conflicting scope, mixed CI/non-CI members and multiple
credible accepted or uncertain sends remain blocked. A settled, explicitly
proven nondelivery is not another acceptance; unknown outcomes remain ambiguous.
Legacy records are never backfilled to manufacture this proof.

The proven non-CI group keeps the ordinary non-CI policy. It grants no recovery
attempt or failure witness and never replays its review payload or a historical
CI payload. The distinct CI request still needs fresh authorization, a matching
usable transport baseline and the existing final owner/head fence. That fence
rechecks the same complete group and current failed pair before reservation.
Accepted reentry reuses the new CI receipt without another POST. The existing
`pr.ci-repair-request` trace remains a delivery-only event: `new_request_sent`
distinguishes the first acceptance from receipt reuse, with no recovery identity
or assertion of execution success. The mounted dashboard displays these existing
fields. Controlled regressions live in
`tests/test_codex_ci_failed_execution_recovery.py`.

The optional CI status comment has its own refusal outcome. A received ordinary
GitHub forbidden response to the exact comment POST is retained in the existing
repository pending-work store, scoped to PR, task, accepted native request
identity and stable Controller reporting authority for `issues:write`. Later
ordinary reconciliation, including reconstructed clients and storage, reports
accepted provider delivery and the refused notice separately and attempts no
repeat comment for that unchanged scope. Token renewal does not clear a refusal.
A distinct accepted native delivery remains eligible under normal authorization
and comment deduplication. The native provider receipt continues to own send
idempotency; this notice record grants no resend or recovery authority.

Only correlated, received, non-rate-limit 403 responses are retained this way.
Comment-read failures, indeterminate writes, throttles and other publication
failures keep their existing readback/deduplication and error treatment. A
refused notice is an operational block, never a successful publication or timed
retry. This preserves the shared GitHub request policy's distinction between
ordinary forbidden blocks and timed throttle retries.

`tests/test_codex_ci_status_notification.py` drives `process_pull_request` through
real native CI delivery receipts and the GitHub comment adapter with fixed local
HTTP responses. It covers retained refusals, storage/client reconstruction,
renewed tokens, a new accepted CI identity, and rate-limit/non-forbidden controls.
