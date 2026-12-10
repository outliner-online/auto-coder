# Durable ordinary review-thread resolve refusal

An ordinary accepted blocker closure retains a fresh, exact-field GraphQL
`FORBIDDEN` response for `resolveReviewThread` when GitHub provides no confirmed
effect. The retained record binds the repository, pull request, exact thread,
stable closure identity, and verified Controller sender authority. Reprocessing,
restart, a new review attempt, or a new head therefore cannot repeat the same
mutation while that refusal remains applicable.

The refusal is not successful closure. The normal native thread readback and
final unresolved-thread merge gate remain authoritative: an unreadable or still
unresolved thread stays unfinished, while a fresh exact read showing the thread
resolved settles the existing closure receipt without another resolve mutation.
An independently verified sender change reopens normal eligibility for a still
unresolved thread. It never turns the prior refusal's PENDING receipt into
evidence of a successful stale resolve. Across rotation, the same closure's
external resolution settles the exact original receipt under current authority
and verified historical attribution, without rebinding its operation or head.
If the active controller cannot update that historical receipt, the refusal
and original receipt remain pending, the native thread stays untouched, and
closure remains visibly unfinished without merge. Independent required rollback
receipts and trusted stale markers retain their separate recovery authority.
Flattened
messages, cached responses, transport failures, mixed GraphQL errors, unrelated
fields, and responses without an exact structured refusal continue through the
existing ambiguous or transient failure behavior and are not retained as a
definitive authorization decision.

Release maintenance ports this boundary for #3129 without changing the existing
repository-bound `pull_requests:write` and `contents:write` credential request.
The ordinary PR regression in `tests/test_adversarial_validation_pr_flow.py`
uses controlled offline transport, counts outbound resolves and native reads,
reopens a real temporary registry, and observes unfinished closure and zero
merges until exact readback settles the receipt. Mixed errors remain retryable;
positive closure and interrupted receipt settlement retain their existing paths.
The existing `pr.review-thread-closure` BLOCKED event exposes the unfinished
resolve-confirmation reason; no new trace schema or dashboard projection is needed.
