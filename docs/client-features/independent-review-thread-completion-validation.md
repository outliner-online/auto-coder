# Independent Review-Thread Completion Validation

A saved current-head PASS does not make an unresolved authenticated adversarial
finding newly actionable implementation feedback. Such a remaining thread is
admitted for independent per-thread closure, even without an implementer reply
and even at the normal review-count limit. The saved PASS is not reused as a
substitute for that thread's disposition. Initial admission and the post-Codex
recheck retain the same closure input. The prompt identifies this as unfinished
closure after PASS, without claiming a head change or an explicit `--force`.
Its heading and discussion instructions live in `prompts.yaml` and use
`render_prompt(..., include_header=False)` because they are fragments within
the complete validator prompt. Ordinary prompt rendering still includes its
global header by default; label-selected fragments preserve this option.
Unauthenticated, truncated, and unrelated human-review blockers retain their
ordinary blocking/repair behavior. No thread is resolved from PASS alone.

Production emits `pr.review-thread-gate` with `DEFERRED` and reason
`saved PASS requires independent thread closure`; it emits no corrective
handoff for those remaining authenticated findings before independent validation.
The production regression is
`test_unresolved_adversarial_finding_revalidates_new_head_or_saved_pass` in
`tests/test_adversarial_validation_pr_flow.py`.

A completed semantic PASS is retained independently from its required native
thread settlement. Until authoritative GitHub readback confirms every required
thread effect, production exposes `VALIDATED — THREAD RESOLUTION PENDING`, emits
no final PASS or APPROVE review, and does not merge. Reentry, duplicate webhooks,
and process reconstruction reuse the retained normalized assessment and retry
only settlement. Once settlement is confirmed, the same attempt publishes its
final PASS and eligible approval once; changed substantive discussion revokes
reuse and follows normal independent reassessment.

With optional Strong review disabled, the ordinary retained assessment remains
the recovery source after native resolution is confirmed and until final
publication is confirmed. Resolution alone never admits a replacement reviewer.
Recovery preserves the original head/base, contract/policy, and registered latest
attempt checks; incomplete discussion readback still defers publication.

## Current-head review after acknowledged cloud repairs

A current head with no applicable verdict can proceed to its first independent
validation when only acknowledged ordinary external review threads remain.
An authentic older-head adversarial finding can also continue to revalidation
while those ordinary threads remain unresolved. Both paths require the cloud
repair producer to observe that all selected ordinary discussions are complete,
end with the PR implementer's explicit addressed marker, and have no newly
actionable feedback or observed indeterminate delivery for that task. A delivered
correction, unclassified reply, truncated discussion, pending provenance
clarification, exhausted repair allowance, or unavailable ownership does not
supply this admission. Ordinary-only admission retains the configured review-count
limit; an addressed marker does not create an exception to that limit.

This observation is carried by
`CloudReviewRepairResult.acknowledged_no_actionable_feedback`. It grants only
admission to the existing validator. Ordinary external roots are not added to
its claimed-thread closure inputs, the configured numeric reviewer allowlist
is unchanged, and unresolved ordinary threads still block the final merge.
If the post-Codex review check observes any different ordinary blocking-thread
snapshot, this automatic admission is not reused. Once a verdict exists for
the head, normal saved-result recovery, repair and deduplication apply; the
addressed marker does not force another same-head review.

The transition emits `pr.review-thread-gate` with outcome `DEFERRED`,
`effect=acknowledged-review-reassessment`, `examined_head`,
`blocking_thread_ids`, and `revalidation_thread_ids`. The last list is empty
when only ordinary external roots remain. These facts distinguish review admission
from delivery, accepted closure and merge completion.

## First current-head review after completed Codex feedback

An ordinary Codex Cloud repair can finish with a partial correction or a
reported verification blocker, leaving its external thread unresolved and
without an addressed marker. Confirmed delivery deduplication still prevents
resending the same feedback. When there is no applicable saved verdict for the
current head, Auto-Coder can admit its first independent validation after
observing all of the following together:

- Every selected actionable feedback identity has confirmed delivery evidence,
  and the complete discussion contains no newly actionable or uncertain source.
- The authoritative current PR and existing originating Codex task still have
  the exact expected ownership and target.
- Native chronological history shows a completed assistant turn later than
  every selected feedback request's retained pre-send baseline. The provider
  reports the task as `COMPLETED`, or a later failed request is independently
  confirmed idle under the exception below.

An addressed marker and an older authenticated App finding are not required for
this path. An unmarked same-author reply remains diagnostic discussion; its prose
is not reclassified as new corrective guidance. Provider completion alone does
not establish that the implementation satisfies the review or Issue contract.
Missing, truncated, unavailable, mismatched or uncertain evidence retains the
existing wait, as do active provider work and exhausted repair allowance.

The observation grants admission to the existing validator only. Ordinary
external roots are not promoted into claimed-thread closure inputs or resolved,
and their final merge gate remains active. A changed post-Codex blocking-thread
snapshot cannot reuse this admission. The configured review-count limit,
saved-verdict recovery and same-head deduplication still apply. This does not
resend feedback, clear receipts, manufacture acceptance clocks or renew the
no-commit checkpoint budget after a head change.

A later CI request can fail after the selected review corrections completed
and their commit was pushed. A CLI `FAILED` summary does not invalidate those
earlier completions. The CLI can exit nonzero for that failed state, leaving
no normalized summary; an absent summary also requires the same independent
native proof. For this case, complete native history must corroborate
the exact current failed/error request and response, matching their identities,
statuses, timestamps and parent/child relationships, with no active or queued
work. The current native observation is checked again after the completion
reads. Cancellation, incomplete or changing evidence, and any selected baseline
without a positively observed completed successor retain the wait. Missing
historical baselines do not use this failed-task exception. Initial PR recovery
and successful current-task settlement retain their existing success criteria.
The returned `completed` readiness describes the selected older feedback; it
never declares the later failed request successful.

Production emits `pr.review-thread-gate` with outcome `DEFERRED`,
`effect=completed-cloud-review-reassessment`, `examined_head` and
`blocking_thread_ids`. The event records review admission, not a fresh repair
handoff, accepted closure or successful merge. Regression coverage is in
`tests/test_completed_cloud_review_reassessment.py` and
`tests/test_codex_completed_review_feedback.py`,
`tests/test_codex_failed_task_review_feedback.py`, and
`tests/test_codex_failed_current_task.py`.

## First current-head review with retained historical feedback

A selected historical request can disappear from native task history even while
its confirmed receipt remains. The separate
[settled-current-task observation](settled-codex-task-review-reassessment.md)
requires complete coherent current execution, stable ownership and receipts,
and the existing first-review admission gates. It admits independent review
without declaring the missing correction complete. Ordinary thread closure and
merge restrictions remain unchanged. Its deferred trace uses
`effect=settled-cloud-task-reassessment`.

## Current-head review of a previously published reviewer correction

A reviewer correction published by an older release has its own independent-review
obligation even when an ordinary discussion has no newly actionable feedback.
The [legacy publication policy](editable-pr-reviewers.md#existing-publication-records)
uses the retained publication and exact candidate lineage for admission only.
It preserves ambiguous same-author replies, delivery receipts, post-Codex
snapshot checks and the final unresolved-thread merge restriction. This route
emits `effect=published-reviewer-correction-reassessment` separately from cloud
completion or acknowledged-repair admission.

## Reusable closure status reply

Each independent `ADDRESSED` decision carries a deterministic binding to the
complete native-thread discussion supplied to validation. Auto-Coder performs
an authoritative read before canonical acceptance and again immediately before
resolution; an added, edited, removed, incomplete, or ambiguous substantive
comment leaves the thread unresolved for a later independent evaluation. The
one authenticated, schema-valid controller closure receipt is housekeeping and
is excluded from this binding, while forged or marker-looking ordinary replies
remain substantive evidence. On recovery, retained ordinary results are checked
against the current discussion before reuse; a changed discussion admits a new
independent review, while an unavailable authoritative read defers processing.
Two-tier closure effects use the same authenticated receipt protocol; historical
two-tier status replies remain part of the substantive discussion.

The discussion binding is checked before the producing ordinary assessment can
certify the review cycle or publish its closure, including recovery of an
unapplied retained source. Complete changed evidence remains retained but
non-authorizing and admits a fresh independent input; incomplete evidence defers.
Already resolved native threads do not bypass this check. Only the exact retained
ADDRESSED thread identities may be included in the new validation's local
classification view after resolution; this never unresolves a native thread or
adds unrelated findings to the correction scope. Superseded pending sources
still reach the owning attempt's ordinary rejection instead of blocking a newer
source forever. A genuinely unchanged, valid owned receipt does not cause review
churn.

Ordinary-only processing also retains earlier per-thread discussion bindings when a
newer ordinary review does not evaluate those threads. A later unrelated PASS
therefore cannot hide a changed discussion after reconstruction. Invalidating one
source converts every still-live accepted binding, including the latest ordinary
result, into exact non-authorizing revalidation inputs before clearing the headline.
Canonical correction acceptance is revoked through the existing revision-checked
ledger transition using strictly observed native roots. Unavailable roots defer;
simultaneous or later edits on another accepted root cannot disappear.

Ordinary-only processing retains the exact changed thread identities separately
from its revoked closure authority. This checkpoint survives process reconstruction
and head/base changes, including externally resolved threads. The next input
recollects those complete discussions before consuming a saved same-head PASS;
the checkpoint cannot itself accept a correction or resolve a thread. Only a
confirmed independently accepted closure clears its corresponding identity.
Unavailable discussion waits without another reviewer, and successful receipt-only
recovery does not repeat the review. Production-coordinator regressions are in
`tests/test_ordinary_discussion_revalidation.py`.

When two-tier and canonical consumers independently accept the same root/head,
a current, complete discussion binding plus the new canonical acceptance can
reuse the confirmed same-head resolution. A receipt by itself, a pending foreign
operation, a changed head or a rollback obligation cannot authorize that reuse.
The controller does not issue a second resolve for the already confirmed effect.

Independently accepted closure maintains one controller-owned reply per exact
API origin, repository, PR, thread and root comment. The reply begins with
`<!-- auto-coder-review-thread-closure:v1 -->` and contains a versioned metadata
envelope, the full validated head, its closure state, and the validator's
rationale and evidence. Repeated processing, reconstructed clients and
publication-failure reopening update this reply instead of appending another
explanation, resolve-intent marker and cleared marker. Historical replies remain
unchanged.

The operation key binds the accepted head, supplied base and requirement
revision, root finding, canonical blocker ownership, correction scope and
concern IDs. Retry-attempt IDs, ledger revisions and generated explanation
wording do not change the reply identity. The receipt records external effects;
it never supplies an `ADDRESSED` disposition or substitutes for current
independent adjudication, canonical persistence or compound-root gating. New
substantive review input and changed head or scope continue through independent
validation before any new closure effect.

| Receipt state | Meaning |
| --- | --- |
| `PENDING` | GitHub durably exposes intent for this operation before resolution. The resulting thread state or cleanup may still need reconciliation. |
| `RESOLVED` | Resolution was confirmed for the validated head and the same reply was updated to record completion. |
| `ROLLBACK_REQUIRED` | Review publication failed after closure. Reopening remains required for this exact operation, including at the same head and after local registry loss. |
| `ROLLED_BACK` | Rollback of the bound operation was confirmed; this does not authorize a later resolution. |

Every actual resolve, including a second resolve after review-publication
failure, first re-arms the same reply as `PENDING`. An earlier completed reply
cannot protect a new resolve. A complete strict observation of a matching
already-resolved operation allows its confirmed effect to be reused after fresh
independent acceptance; it does not cause another reply or resolve mutation.

Receipt lookup authenticates the author through the active GitHub credential,
requires the exact thread and root once, and reads all comment pages. Foreign
lookalikes cannot be adopted. Missing target threads, truncated observations,
duplicate, malformed or unsupported owned receipts, failed reads and unconfirmed writes
produce explicit unfinished outcomes. Only a complete valid observation with
no owned receipt permits first publication. POST and update effects are read
back; an accepted write whose response was lost is reconciled from GitHub state
instead of causing a blind replacement reply.

Resolution, stale recovery and publication-failure rollback use the same
bounded PR lock from `runtime_locks.file_lock`. Ordinary PR processing holds
this lock across closure effects, reviewer publication and any required
publication-failure rollback as one interval, so startup recovery cannot
interleave before that rollback finishes. Its key includes normalized API
origin, case-normalized repository and PR number under the
`review-thread-closures` runtime namespace. The root is
`AUTO_CODER_RUNTIME_ROOT`, or `~/.auto-coder/runtime` by default. Contention
defers the invocation; a later invocation acquires the lock and observes the
winner's current receipt before publishing. This coordinates participants
sharing that runtime namespace.

## Recovery and legacy histories

The strict pre/post head checks, bounded rollback attempts and durable
`StaleReviewThreadRegistry` remain in the execution path. A pending receipt is
also GitHub-side recovery evidence when local persistence fails. Cleanup after
confirmed rollback records the exact receipt operation key, so a later retry
can finish that historical operation without reopening a newer legitimate
resolution or overwriting a different operation's receipt. Missing provenance
does not authorize clearing an unrelated pending operation.

After review-publication failure, the controller first updates the existing
authenticated reply to `ROLLBACK_REQUIRED`, preserving its exact operation and
head, before recording the local transition and attempting to reopen the
thread. This state survives simultaneous local-registry write failure and
failed unresolve attempts. Reconstructed processing discovers it even at the
same head and blocks further closure or merge until rollback is confirmed. It
cannot be promoted back to `RESOLVED` or rebound to a new closure. An already
unresolved thread needs receipt cleanup only; recovery does not send another
unresolve. If the receipt update fails, a successfully stored local transition
still protects rollback. Both recovery paths use the same bounded PR lock.

Mutable receipts are interpreted independently of chronological legacy
`BLOCKER`/`CLEARED` events: editing a comment does not move it to the end of the
thread. Legacy head-bound and headless markers remain conservatively readable.
A completed receipt does not cancel an active legacy blocker. After confirmed
rollback, an observed active legacy event is closed using its existing
`CLEARED` marker format; a subsequent complete history already containing that event's
clear does not cause another housekeeping reply.

A confirmed GitHub resolve with an unconfirmed receipt-completion update keeps
`effect_state=CONFIRMED` but reports a `marker-cleanup` warning and an unfinished
closure. The existing `pr.review-thread-closure` BLOCKED event exposes the exact
phase and reason, and PR processing does not merge that invocation. This keeps
the semantic verdict, native thread effect and outstanding cleanup distinct.
Controlled transport regressions are in
`tests/test_review_thread_closure_receipt.py`; the real-resolver publication
failure/retry integration is
`test_real_thread_closure_reuses_reply_after_pr_publication_failure` in
`tests/test_adversarial_validation_pr_flow.py`.

  review_thread_completion_validation:
    description: "A fresh backend_adversarial_validation run also independently adjudicates any unresolved review thread an eligible automated reviewer authored and a cloud implementation agent explicitly claimed as addressed, and Auto-Coder resolves the thread only when that independent verdict, evidence, and the still-current PR head all confirm it."
    implementation: |
      ReviewThreadDisposition, VALID_REVIEW_THREAD_DISPOSITION_STATUSES,
      run_adversarial_validation(claimed_review_threads_section=...),
      parse_adversarial_validation_response (thread_dispositions parsing)
      in src/auto_coder/adversarial_validator.py,
      ClaimedReviewThread, ReviewThreadClassification, classify_review_threads,
      render_claimed_review_threads_section, resolve_addressed_review_threads,
      StaleReviewThreadRegistry, retry_pending_stale_review_thread_rollbacks
      in src/auto_coder/review_thread_validation.py,
      execute_durable_thread_closures in src/auto_coder/pr_blocker_closure.py,
      ClosureReceipt, observe_closure_receipt, put_receipt, closure_receipt_lock
      in src/auto_coder/review_thread_closure_receipt.py,
      ClaimedReviewThreadGateState, _resolve_eligible_review_thread_ids,
      _get_claimed_review_thread_state
      in src/auto_coder/pr_processor.py,
      ReviewThreadComment, ReviewThread.comments, resolve_review_thread,
      reply_to_review_thread, update_review_thread_comment
      in src/auto_coder/util/gh_cache.py,
      pr.adversarial_validation ($claimed_review_threads, thread_dispositions
      output schema) in src/auto_coder/prompts.yaml
    configuration:
      file: "~/.auto-coder/config.toml or repository-scoped config.toml"
      example: |
        [github]
        pr_review_allowlist = [199175422, 123456789]
    behavior:
      - "Before the merge-gate unresolved-review-thread check skips validation, Auto-Coder fetches every review thread with its full comment list (stable numeric author identity ID, informational login, and body) via GraphQL and classifies each unresolved thread: a thread counts as 'claimed' only when its root author's stable identity ID is in the effective repository-scoped `[github].pr_review_allowlist` AND at least one reply carries the `auto-coder-review-addressed:v1` marker. Login and display-name strings never influence authorization. Missing, malformed, unconfigured, empty, or non-allowlisted identity data fails closed to an ordinary unresolved blocker."
      - "`[github].pr_review_allowlist` accepts only positive integer GitHub identity IDs; strings, booleans, zero, negative values, and other malformed values raise configuration validation errors instead of being coerced. Repository-specific config lists replace the global list through the standard partial-override precedence."
      - "When every unresolved thread is claimed (or there are none), merge processing proceeds to a fresh adversarial validation run instead of being skipped; the run's prompt includes a 'Claimed-Addressed Review Threads' section listing each claimed thread's ID, original finding (the root comment), and full chronological discussion (including the implementation agent's rationale)."
      - "Adversarial-validation response parsing supports both Codex JSONL events and Claude CLI stream-json events. Claude streams must begin with system/init and contain exactly one successful terminal result; malformed, truncated, or failed streams fail closed without treating event metadata as the validator verdict."
      - "Every PR-processing entry point uses the same claimed-aware merge transition workflow. A quick/single-PR pass cannot bypass independent validation or re-delegate claimed-addressed threads, and when claimed and ordinary unresolved threads coexist only the ordinary blockers are included in repair delegation."
      - "The validator returns one independent disposition per claimed thread in a `thread_dispositions` list: `ADDRESSED` (the original defect is demonstrably gone on the current head), `STILL_VALID` (it remains), or `INCONCLUSIVE` (the evidence cannot establish either safely). The prompt explicitly forbids deriving ADDRESSED merely from the implementation agent's claim, a GitHub `outdated` state, a moved/deleted diff line, a passing test alone, or a pushed commit alone; every disposition requires a concrete rationale and evidence grounded in the current implementation."
      - "Thread dispositions are parsed leniently and independently of the PR-level verdict: a malformed or incomplete entry is dropped (logged) without failing the PR-level PASS/NEEDS_FIX/INCONCLUSIVE/BLOCKED result, and a thread may be ADDRESSED while the PR itself is NEEDS_FIX for an unrelated defect, or vice versa."
      - "The controller binds each produced disposition to the complete substantive discussion supplied to that validation and retains that binding with ordinary-result recovery. Closure re-observes the native thread before canonical acceptance, when reconciling an already-resolved receipt, and immediately before resolution; any added, edited, removed, incomplete, or ambiguous ordinary discussion revokes stale acceptance and requires independent reevaluation. Only a schema-valid authenticated owned closure receipt or strict two-tier closure-status envelope is excluded from the binding; marker-looking, malformed, duplicated, or unauthenticated comments remain substantive."
      - "An accepted closure keeps its discussion dependency even after a newer plain PASS on the same head. A replacement must be an actually retained, publication-confirmed independent PASS for the same head/base/contract/policy, open epoch, strong round, audited head and finding revision, covering the accepted sources and all previously ADDRESSED threads with current bound evidence. Recovery preserves the original immutable publication identity and reconciles unknown writes instead of creating a new operation."
      - "Resolution is fail-closed end to end (`resolve_addressed_review_threads`): it acts only on independently accepted ADDRESSED dispositions for threads actually claimed in this run, persists canonical acceptance and enforces all owned obligations before effects, and refuses stale heads. Each actual resolve requires the authenticated reusable reply to be observably PENDING for its exact operation. Missing, ambiguous or failed receipt evidence and unconfirmed resolve effects produce unfinished outcomes without blocking successful sibling closures or fabricating resolution."
      - "Stale-resolution BLOCKER/CLEARED comments are authoritative only when their author matches the login proven by Auto-Coder's active GitHub credential; exact lookalike markers from humans or implementation agents are ignored. A resolved thread with a truncated comment list has incomplete latest-marker evidence regardless of which marker is visible, so merge processing fails closed without attempting an automatic unresolve from that partial page."
      - "Every resolution-time head comparison and stale-marker head comparison uses a strict direct REST lookup that bypasses the shared GitHub GET cache. A stale-marker scan that performs a head comparison repeats that authoritative lookup after scanning all threads and requires the same head SHA, so a push from H1 to H2 during the scan fails closed without mutation. A missing, malformed, failed, or changed authoritative lookup cannot validate a resolution or dismiss an H1 blocker."
      - "Before attempting a stale-resolution rollback, Auto-Coder durably records a fail-closed rollback-transition state. A later run reconciles that transition only when the strict GitHub lookup returns the exact thread once with an explicit boolean resolved state: an unresolved thread advances to cleanup without another unresolve, while a still-resolved thread retries rollback under the existing durable guard; missing, duplicate, malformed, or failed lookup evidence remains blocking. After confirmed rollback, a failed receipt update or required legacy CLEARED write becomes cleanup-only state bound to the historical receipt operation; if cleanup-state persistence also fails, the pre-mutation transition remains available. Resolve and unresolve mutations require the exact requested thread ID and literal expected resolved state."
      - "`_merge_pr`'s existing pre-merge safeguard re-fetches the authoritative GitHub review-thread state after any resolution and before merging, so automatic merge proceeds only when no unresolved thread remains (claimed-but-unresolved threads included) and every other merge gate also passes."
      - "Closure execution returns one typed outcome for every claimed thread selected in the invocation, including omitted, rejected, non-authorizing, failed, unconfirmed, and not-attempted work. Each outcome keeps the independent decision, durable acceptance, and exact GitHub effect state separate and carries the repository, PR, evaluated head, attempt, root, and known blocker identities."
      - "PR processing emits confirmed and unfinished counts plus each unfinished thread ID, phase, and reason on `pr.review-thread-closure`. A semantic PASS remains a semantic PASS, but an unfinished closure produces a failed processing outcome and prevents merge without being delegated as an implementation defect; a later independently admitted successful attempt can progress normally."


### Missing original discussion binding recovery (issue #2744)

An accepted closure can have an empty original discussion binding when its
authenticated finding root was already resolved before the producing ordinary
review. That empty input still grants no authority. Recovery may use the existing
replacement-binding path only after a later registered, independently retained
and publication-confirmed PASS covers the exact accepted sources and current
complete ADDRESSED discussion for the same target, policy, epoch and finding
revision. A bare PASS, native resolved state or newly computed digest is
insufficient. The original accepted payload and effect identity stay immutable;
uncertain effects are reconciled rather than blindly resent. Other unresolved
threads and all merge gates remain blocking.

The production resumption/transport regression
`test_missing_original_discussion_binding_recovers_only_from_independent_current_evidence`
in `tests/test_single_review_ordinary_closure_flow.py` retains real attempt,
closure, decision and effect stores across reconstruction. Controlled model and
GitHub boundaries distinguish valid later evidence from a bare PASS or later
changed discussion. Run `bash scripts/test.sh
tests/test_single_review_ordinary_closure_flow.py tests/test_pr_review_effects.py
tests/test_ordinary_discussion_revalidation.py`. Existing
`pr.review-thread-closure` confirmed/unfinished facts describe this recovery;
there is no new event schema or dashboard behavior.

When an accepted closure lacks its original discussion binding, a later retained
PASS must explicitly classify this exact authenticated thread as `ADDRESSED`,
with nonempty independent evidence and its complete current discussion digest.
A matching digest with `INCONCLUSIVE` is insufficient, even if the PR-level
verdict is PASS and the native thread is already resolved. The production-flow
regression supplies that orthogonal model response before normal retention,
reconstructs the stores and resumes the original immutable uncertain effect;
it must remain nonauthorizing without another resolve or false confirmation.

### Missing discussion after a later approval (#3346)

If the pending accepted closure and a later published ordinary PASS both
omit the authenticated finding thread, settlement records that thread on
the later decision. The write compares the whole saved decision under lock.
A concurrent replacement or independent invalidation wins. The marker binds
the accepted source and closure to the native thread and root. It leaves
the original effect, ordinary verdict and prior retry history intact.

On restart, ordinary admission checks the active closure, target, Strong
round, finding revision, opening and root again. It includes the complete
discussion even for an already resolved thread. Unchanged input uses the
existing single discussion reassessment allowance. Only a published
independent ADDRESSED result with current evidence can satisfy the missing
binding. A marker, a receipt or another bare PASS leaves settlement pending.

If the original closure covered A but omitted B and the later PASS
omits both, only B gets a pending request. The independent review also
receives resolved A so a replacement can satisfy the existing coverage
rule. A keeps its original evidence and needs no duplicate native action.
A new substantive reply is included in the review.

Immediately before admission the store compares the complete saved
decision, including the producer and scoped request, under the lock used
to spend the retry. A changed decision leaves the new owner’s state
untouched and stops the stale reviewer. Discarding an outdated deferred
result cannot renew a spent reassessment for unchanged input.

If acceptance of that reassessment waits for a head lookup, the controller
can [resume the deferred proposal](deferred-pr-validation-results.md#deferred-discussion-reassessment)
on its original spent decision. The unpublished attempt still blocks
closure effects while it awaits acceptance.

### Resolved Strong findings in the first ordinary closure

When a repair head needs ordinary closure, Auto-Coder supplies the complete
discussions of already resolved Strong roots alongside the unresolved inputs.
This also applies when no earlier corrective handoff selected those roots.
Each additional root must match the retained canonical association, the
confirmed publication of its originating Strong round and the reviewer
identity. OPEN and RECURRENCE blockers retain ordinary closure duties.
A VERIFIED_CORRECTION root also supplies its discussion when the Strong
finding still needs lifecycle closure. This input does not create a second
ordinary resolve or rollback obligation. Explicit
discussion reassessments and unresolved threads keep their existing gates.

The ordinary validator binds each independent `ADDRESSED` answer to the
discussion it received. The accepted source supplies those bindings to the
immutable closure effect. After a restart or CI wait, unchanged evidence can
complete the same operation and reach the normal merge gate without another
review. The head, base, contract, policy, opening, owning findings, attempt,
publication, native receipts and final merge checks still apply.

An unavailable read defers confirmation and preserves the producing result.
An omitted root remains pending for independent validation. Neither a receipt
nor a resolved flag fills a gap in an older payload. A substantive edit or
reply requires independent reassessment, and a reopened thread remains subject
to native settlement. The replacement evidence rules above still apply.

### Settlement after bounded acceptance

The ordinary approval waits for the producing bounded closure to finish
its effects. A confirmed native resolve can still need authenticated receipt
or discussion readback. The controller reuses the accepted source and the
original effect identity across restarts. The retained follow-up marker alone
does not prove a change. Only a current accepted binding covering every marked
root with independent ADDRESSED evidence can retire a preserved marker without
a reviewer. The store clears those markers only if the entire decision
still matches the verified snapshot under its write lock. A concurrent marker,
decision or publisher change leaves the new record intact and defers admission
until the next authoritative read. An invalidated binding still requires
independent assessment.

Concurrent closure callbacks add omitted roots to the current marker set
under the decision store lock. A late callback cannot attach its markers
to another producer. Adding a root keeps any existing invalidation in force.
If a withheld PASS omitted an invalidated root, that root still needs the
existing bounded reassessment before settlement can resume.

After confirmed approval the attempt records the effective PASS when the raw
NEEDS_TESTS came solely from accepted gaps that the lifecycle closed. Prior
attempts and unrelated findings keep their own outcomes.
