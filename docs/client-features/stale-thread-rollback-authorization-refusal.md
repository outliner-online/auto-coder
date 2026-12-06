# Stale Thread Rollback Authorization Refusal

A stale review-thread resolution continues to block the normal PR merge path.
For its exact `unresolveReviewThread` operation, explicitly opted in with
`stale_rollback=True`, the GitHub adapter preserves a
bounded typed refusal only from a fresh HTTP 200 GraphQL response whose errors
all have type `FORBIDDEN` and the exact mutation path, with no successful data.
Messages alone, HTTP status alone, cached errors, mixed errors, other GraphQL
operations, timeouts and unconfirmed results do not establish this refusal.
No response text or credential is stored as refusal evidence.

The existing stale registry retains `authorization_refused`, the repository,
PR, thread, root comment, closure operation key and a digest of the verified
public controller sender identity. Repeated PR evaluations, process restarts,
new heads and controller history edits alone cannot resubmit that rollback.
A verified change of sender can admit one fresh attempt for the same exact
rollback; a new refusal pins the new sender. Unknown sender evidence stays
blocked. This path has no separate explicit retry authorization signal and adds
no retry command, permission change or alternate writer.

Every evaluation still scans GitHub markers and reads the exact native thread
and receipt. A fresh unresolved observation follows existing receipt and marker
settlement without another unresolve. Failed or incomplete reads, identity
mismatches and failed cleanup retain the blocker. Other threads and transient
failures retain their existing independent recovery rules. Ambiguous outcomes
require native reconciliation before another attempt.

The existing `pr.review-thread-gate` blocked event and processing action expose
why authorization was refused and that retry requires a verified sender change.
The event retains `phase: stale-rollback-pending` and adds `reason` and
`authorization_refused_thread_ids` when a durable refusal exists. The dashboard's
existing stage detail projection displays these fields; no schema or renderer
change is needed. See `docs/dashboard-observability.md` for verification.

Controlled production-entry regressions live in
`tests/test_review_thread_closure_receipt.py` (`test_pr_refusal_*`,
`test_pr_verified_sender_change_permits_one_new_attempt`,
`test_pr_nondefinitive_errors_remain_retryable`,
`test_pr_ambiguous_or_unverified_refusal_needs_readback_before_retry`, and
`test_pr_denial_does_not_suppress_another_threads_allowed_rollback`). They reopen
real durable state, measure exact outbound counts, retain merge blockers and
verify native receipt/marker settlement. All GitHub responses are synthetic.

Implementation boundaries are `util/gh_cache.py` (bounded refusal and uncertain
unresolve transport), `review_thread_validation.py` (durable suppression and
reconciliation), `pr_blocker_closure.py` (initial stale rollback), and
`pr_processor.py` (existing blocked status). Uncertain unresolve transport is
returned without the shared adapter's immediate network retry only when opted
in at the stale call site; the stale path
retains its transition and reconciles before another attempt. Other GraphQL
operations and ordinary non-stale unresolve calls keep the shared retry/error
behavior.

The only opt-in producers are normal stale registry recovery in
`_retry_pending_stale_review_thread_rollbacks` and the head-advanced resolve
compensation in `_execute_durable_thread_closures`. Both retain a typed refusal
in the same durable registry and stop immediately on an uncertain send. An
uncertain send leaves its exact transition intact; the next attempt requires
fresh complete native thread/receipt reconciliation, including across restart.

The accepted-review closure compensation in `pr_processor.py` (authority changed
during resolution), the publication-failure rollback loop in
`review_thread_validation.py`, and adjudication overrule reversal in
`_apply_review_adjudication_effects` are deliberately not opted in. Their existing
immediate retry/error contracts and durable handoff remain unchanged. If their
retained obligation later reaches normal stale recovery, that distinct recovery
attempt opts in and retains any definitive refusal before returning blocked.
There is no caller that opts in and then repeats an uncertain/definitive send in
its local loop or flattens that result before durable recovery.

Production-adapter negative controls
`test_non_stale_unresolve_keeps_production_adapter_transport_retries` and
`test_non_stale_unresolve_keeps_production_adapter_graphql_error` exercise the
same exact mutation without opt-in: a lost response retries normally (two calls
for one transient failure, four on exhaustion), and structured denial remains
an ordinary `ValueError`. The publication rollback handoff is covered by
`test_publication_rollback_keeps_prior_errors_then_hands_off_to_stale_recovery`.
The existing production stale uncertainty controls still assert no extra sends
while native readback fails, followed by one reconciled attempt.

Run the focused production-entry regressions with the repository's locked
Python environment:

```sh
uv run --locked pytest -q tests/test_review_thread_closure_receipt.py tests/test_review_thread_validation.py tests/test_pr_blocker_closure.py tests/test_gh_cache_exception_observations.py tests/test_gh_cache_timeouts.py
```

These regressions stop at the ordinary merge eligibility boundary. They do not
claim a live GitHub mutation, an actual merge, or deployment verification.
