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
