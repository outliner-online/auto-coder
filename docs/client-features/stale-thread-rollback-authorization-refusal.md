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

The ordinary reconfirmed-resolved-root repair exception is a separate delivery
mode. Its evidence cannot admit this stale-gate exception, even when that exact
ordinary evidence would permit repair after the stale gate clears. Mixed sender
inputs are rejected; current roots in the stale intake must be explicitly
unresolved, and an unknown/null native state supplies no authority. No resolved
root, unrelated open sibling or ordinary repair permission removes the stale
rollback blocker.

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

## Independent current repair while rollback remains blocked

The ordinary PR entry retains its unconditional stale-rollback return before
adjudication, validation, publication, closure and merge. A repair-only intake
can deliver independently actionable current evidence to an existing cloud owner.
It requires complete eligible current-head CI evidence and the exact native
reviewer App REQUEST_CHANGES verdict: current commit, current producing attempt,
NEEDS_FIX/NEEDS_TESTS status, and confirmed retained ordinary publication.
Legacy comment verdicts and missing, unreadable or unbound ordinary evidence
cannot authorize this intake.

The shared REST review normalizer preserves native `commit_id` alongside `id`,
`state`, `body`, `submitted_at` and `user`; a missing or null commit remains null,
never inferred from the review body. Repair-only native classifications opt in
to `get_pr_reviews_strict(require_complete=True)`: reaching the page bound without
an observed terminal page is unavailable authority, including at the final sender
callback. Existing default readers retain their bounded partial-list behavior.
`tests/test_gh_cache_pr_reviews.py` verifies the schema and pagination contract
from raw HTTP JSON. The canonical repair fixture also uses this real normalizer,
so current-commit handoff and wrong/null-commit or truncated-list refusal are
verified through the production adapter rather than pre-normalized mock rows.

`_repair_current_review_while_stale_blocked` enters the normal
`_dispatch_effective_correction` with `repair_only_thread_ids`. The normal
attempt/accepted-cycle fences, target/base/contract/policy binding, accepted
source projection and effective decision are reacquired before any handoff.
For managed repairs this same target check supplies the current adoption and
ordered requirement manifest digest. Repair-only intake discards caller-supplied
identities. A missing contract or changed manifest cannot authorize the prior
observation, even when its requirement number and PR head still match.
Corrections use exact accepted canonical IDs and the ordinary observation's
retained causal owner aliases, never shared requirement prose, paragraph
matching or the legacy text/root fallback. Each selected owner must have exactly
one authenticated, complete, non-outdated, natively unresolved current root.
Accepted-source dispositions must select that exact root; a selected resolved
historical root cannot be replaced with a prose-matching sibling. Pending stale
identities are excluded even when discussion projection makes them appear open.

Delivery uses the same `_compose_actionable_feedback`,
`_send_adversarial_validation_feedback_to_cloud_task` and
`_deliver_adversarial_cloud_feedback` path as normal nonpass correction. Canonical
bundles, allowance/binding checks, validation snapshots, corrective generations,
pending reservations, native readback and authenticated receipts keep their
normal identities. Normal accepted or uncertain generations therefore cannot be
resent under a stale refusal, and settling the stale gate cannot duplicate a
repair delivered here. The final ordinary sender guard rechecks the current
native verdict, target, owner and selected unresolved roots.

The restricted sender freezes the admitted head branch, base branch and head
SHA used by the canonical repair prompt. Both admission and the provider's
last-mile callback compare fresh strict repair metadata with that same target.
The existing full strict PR read also fences the admitted base SHA, open state
and available repository identities. A same-head base retarget or head-branch
rename cannot send instructions for the old target or record confirmed delivery.
An unconfirmed reservation retains the normal uncertainty policy.

Retained publication/evidence readiness is checked before native review or
thread lists. Reviewer identity is resolved once for each necessary observation
and shared by its verdict and thread scans; the final callback observes a fresh
identity rather than caching it across fences. Synthetic transport tests with
1 and 300 extra native roots assert the same bounded App and list request counts,
with no reviewer or list requests when retained authority is not ready.

The restricted option admits no local task allocation, new task, checkpoint,
publication, independent reassessment, adjudication, resolution, approval or
merge. Exhaustion holds without publishing another exhaustion comment. The stale
thread, transition, marker and receipt remain unconditional merge blockers after
handoff; this option changes no unresolve/refusal recovery rule.

`tests/test_stale_blocked_canonical_repair.py` drives the real ordinary PR entry
with a real retained and published ordinary attempt, canonical ledger/source
mapping, reopened stale-refusal state and synthetic GitHub/provider transport.
It verifies shared normal/stale delivery identities, uncertain-send suppression,
settled-gate deduplication, shared-prose/ambiguous siblings, resolved roots,
unbound attempts and unavailable authority. Existing closure/refusal regressions
remain in `tests/test_review_thread_closure_receipt.py`; ordinary publication
and resumption regressions remain in `tests/test_effective_decision_pr_flow.py`.
No live target is used.
