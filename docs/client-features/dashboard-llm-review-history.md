# Dashboard LLM review history

Focused requirement verification belongs to the current ordinary review
attempt. The dashboard shows the coordinator's final outcome after that
verification. A preliminary hold is not a second published decision or retry.

Native environment recovery appears in the existing adversarial-validation
Decision Log. A scheduled recheck shows its original deadline and attempt; a
reserved or spent hold shows why automatic work cannot continue. A successful
readiness observation shows the newly allocated successor separately from the
eventual native-test and semantic review results. The detail evidence rows keep
the original attempt ID/sequence, durable phase, recheck outcome and successor
ID/sequence without exposing full saved command arguments. No event grants
approval or merge authority. The finite lifecycle and operator actions are
documented in [native environment recovery](native-test-environment-recovery.md).

Opt-in native test environment preparation appears in the existing adversarial
validation detail and native review report. Its `preparation_*` facts show the
selected profile and request identities, preparation/readiness stage, observed
process exits and source fences separately from `verification_*` test facts.
A completed setup or failed readiness check can coexist with a definitely
unstarted test. Successful preparation followed by a failing test retains that
test's actual exit even if adjudication fails. Unknown observations stay unknown,
and a historical ready record supplies no live readiness or merge authority.
The existing generic detail rows render these facts without a new workflow or
schema; the bounded production-to-view regression is listed in
`docs/dashboard-observability.md`.

Ordinary Codex review repair stopped during current fence construction remains
an unsuccessful `pr.repair-delegation` attempt (`FAILED`). After its authenticated
coordinator releases that invocation's fresh claim, a later admitted same-task
delivery appears as `ACCEPTED_HANDOFF`; receipt reuse remains `DEFERRED`. The
existing outcome view makes no execution or completion claim from that release.
Historical, uncertain and concurrent claims remain guarded. Controlled coverage
is in `tests/test_codex_app_review_repair.py`; event schema and rendering are
unchanged.
The refusal proof is enabled only by the ordinary coordinator for its current
call. CI, conflict and Strong paths keep their existing status behavior even
when running concurrently on the same client; no dashboard event changes.
Authority changes while waiting for the feedback-state lock or writing the
temporary release document retain the original claims and appear as the existing
`DEFERRED` authority wait. Only an authorized atomic release permits a future
evaluation; it is never rendered as a provider delivery or completion.

Cloud unresolved-review receipt waits expose a fixed `reason` and the evaluated
snapshot's `head_sha` in the existing repair-delegation detail facts. Reasons
distinguish unclassified same-author discussion, already-delivered actionable
feedback and unconfirmed delivery receipts. Unclassified discussion can be an
acknowledgment; it is not inferred reviewer guidance or a provider-liveness
signal. Existing public diagnostic projection preserves these two safe facts
without exporting reply prose, author logins or private receipt content. See
[Provider-aware unresolved review repair](provider-aware-unresolved-review-repair.md)
for exact reason values and their limits. Outcomes and delivery gates are unchanged.

The classification includes authenticated PR-side receipt evidence for excluded
native reply IDs after loss of local state or removal of a guidance marker.
Untrusted receipt authors do not establish delivery. This observation neither
adds actionable feedback nor reconstructs persisted delivery state.

An explicit retry of failed scoped local verification appears in the existing
repair-delegation stage with `explicit_retry_requested`; the published report
identifies its attempt number. Earlier failed reports remain history. A retry
request itself does not establish correction or merge completion.

Ordinary reviews with concrete requirement violations show correction handoff
through the existing repair-delegation stage. A matching `VIOLATED` entry does
not mean evidence is missing; unmatched or unverified entries still show a
reconciliation wait. Repair dispatch, publication, independent verification,
and confirmed merge remain separate history facts.

An ordinary review can hand off a current demonstrated defect while older
addressed findings await lifecycle closure. The correction history refers only
to actionable feedback; pending closure remains unverified and cannot appear as
approval or merge completion. Unchanged closure evidence waits without adding
another ordinary reviewer invocation to history.

This also applies when an older native thread is resolved while its Strong
lifecycle obligation remains OPEN and has no current adjudication. Pending
historical reconciliation is retained separately from actionable correction
identities. A complete closure proposal can remain pending alongside the repair;
a missing or malformed closure assessment does not erase the independently
retained ordinary correction. None of these states implies accepted closure.
Repeated unchanged processing and reconstructed processing reuse that evidence
without adding reviewer or provider effects. Publication receipts and identical
observation bookkeeping do not create new review eligibility; genuine applicable
authority or target changes retain their normal next action.

One ordinary review can validate several previously resolved Strong roots.
The `pr.review-thread-closure` entry counts confirmed and unfinished roots
separately from reviewer invocations. An unavailable discussion read leaves
the effect pending. Resuming the same proof after CI or readback recovers
does not add another model invocation. The final merge has its own event.

Recovery of a previously published BLOCKED decision records reuse of its
producing ordinary attempt. The repair-delegation event carries
`effect=adversarial-feedback-replay`, `source_attempt_sequence` and
`additional_model_execution=false`; confirmed delivery shows corrective
handoff, while unsuccessful delivery remains a correction wait. Recovery does
not create a new ordinary review or mark the pending closures complete.

A legacy record with no authoritative ordinary payload gets at most one
versioned recovery admission for the same semantic authority binding. That new
review appears as an executed ordinary attempt, while subsequent recovery uses
retained evidence. Unavailable-route, quota, allowance and indeterminate-delivery
outcomes remain correction waits; durable-write failure remains operational
failure. The existing review-disposition fields and generic history renderer
continue to distinguish each from verified review and merge completion. Runnable
coordinator, interruption and receipt tests are listed in
`docs/dashboard-observability.md`.

A canonical correction verified before its Strong lifecycle closes remains a
reconciliation wait. Its recovery uses the existing ordinary-review and
strong-audit stages; only accepted lifecycle closure and final merge produce
their corresponding completion events. The ledger's closed status alone never
appears as review clearance or merge completion.
New exact-head Strong findings retain their ordinary corrective-handoff event
even while a historical correction awaits lifecycle closure; its blocker IDs
name only the new round's accepted corrections.

When a repair review encounters stale base/contract/policy authority, the
Execution Trace records the renewed strong audit's current head/base and
publication result. Audit completion alone does not close historical findings;
their independent closure and the confirmed merge remain separate events.
Review-thread closure recognizes concrete browser spec citations as regression
evidence even when the reviewer does not use the words `test` or `oracle`.
Accepted citations follow the existing confirmed-closure history; production-only
paths and green CI alone still leave the independent-decision outcome unfinished.
A saved Strong INCONCLUSIVE appears as deferred in `pr.strong-audit`.
The reason identifies reuse. The latest outcome retains the bounded
category or a later checkout read failure if it interrupted a legacy retry. This observation represents no new model interaction, corrective
handoff or approval. An unavailable renewed reviewer is shown as deferred in the same stage timeline.

Automatic local rereview without a retained private workspace records a fresh
provider invocation while carrying durable finding obligations forward. A stored
session ID alone never makes the history a resumed interaction. Explicit
continuation failures remain failures, with no fallback success recorded.

Muse no-edit reviews permit shell inspection by default. Their existing audit
entries still record the actual provider result: shell availability is not
verification completion, and a result rejected by the repository snapshot or
Git-command mutation audit remains a failed interaction. No history schema,
polling behavior, or dashboard authorization changes accompany this capability.
The runnable production-boundary coverage is documented under Muse execution
in `docs/dashboard-observability.md`.

The dashboard exposes the mounted repository's durable local review audit at
`/dashboard/reviews` and from the **Review History** section of Issue and PR
detail pages. This history is independent of open-item, queue, worker, and
process-local trace retention, so a completed or closed target remains
discoverable after restart when its audit database is retained.

History pages use creation-sequence snapshot pagination (50 records by
default, bounded to 200) and apply exact target and review-kind filters in the
audit query before the page limit. A selected record displays the captured
generation and policy identity, native report, backend interactions, requested
and separately reported model, reuse provenance, and recorded effects. Parent
decomposition records are related to a child only through captured membership;
they remain parent-set reviews and link to their captured parent target.
The repository first page follows newly retained records; navigating to an
older page pins that page's high-water snapshot. Target detail history reads
the latest 500 records and explicitly labels the view when older records are
omitted by that bound.

**Probe admission** on `/dashboard/reviews` is a separately refreshed snapshot
of up to 200 retained ordinary PR reviews in the mounted repository. It is
independent of list filters and pagination. **Inspect here** and the selected
PR review show the attempt's own controller receipt, including candidate
decisions, missing scores and linked alternative evidence. Open
**Reasons, scores and held-out evaluations** to compare cohorts. See
[probe admission measurements](probe-admission-metrics.md) for the observation
window, denominators and limits of independently labeled comparisons.

Review history is historical evidence, not authorization or live state.
`EXECUTED`, `REUSED`, `LOCAL_ONLY`, and `BYPASSED` retain their distinct
meanings; a native PASS or READY is not merge, publication, or implementation
completion. Missing audit, report, trace, model, or legacy reuse provenance is
shown as unavailable rather than inferred. The Execution Trace remains a
separate, process-local panel.

If a provider returns but result handoff or session persistence fails, its
interaction remains `RAISED` in review history. A further failure while recording
session cleanup does not replace the original operational error or turn the
interaction into a completed result. Invocation checkpoint protection remains
process-local and does not certify publication or recovery in this view.

For explicit-local PRs, the Execution Trace's existing repair-delegation stage
also covers adversarial failure and saved-report replay. It displays
`route_disposition=LOCAL_EXECUTION` and `local_phase` for a pending local
correction, with a deferred outcome until independent validation. Routing
refusal is failed; local publication alone does not certify a successful review
or merge.

Codex execution-safety failures retain a bounded, redacted executor diagnostic
in the interaction error. The existing strong-audit Execution Trace reason and
durable pending reason carry that diagnostic too, so missing worker credentials
or failed cgroup confirmation remain visible while the review stays pending.
These diagnostics do not certify review completion or authorize provider retry.

Complete nonbounded finding convergence from a retained INCONCLUSIVE closure
assessment appears in the existing ordinary-closure trace as accepted evidence
with `renewed_strong_required=true` and `additional_model_execution=false`.
The original review verdict remains in history; this event confirms lifecycle
convergence, while Strong audit and merge confirmation remain separate gates.

Strong-audit preparation failures also appear in the existing Execution Trace
reason: exact-base fetch/verification, reviewed-diff, and tracked-path failures
include Git exit codes and bounded redacted diagnostics. They occur before a
provider invocation, so no completed review-history interaction is implied.
Missing base commits are fetched by their pinned SHA before evidence collection;
failed preparation retains the pending audit without granting merge authority.

An editable local review can show `runtime_provider=true` on its workspace
preparation event when the controller selected a configured runtime provider.
The review evidence records runtime readiness and actual check outcomes.

The views poll the local audit once per second. They retain the last successful
display as stale when a read fails, preserve a selected review by `review_id`,
and avoid rebuilding unchanged report/list content. Dashboard actions only
read the mounted repository's audit root and update client state: they do not
query GitHub/providers, dispatch or retry reviews, mutate authorization/audit
state, or accept repository/file paths from the request. Report content is
rendered as inert text.

Ordinary adversarial reviews retain every semantic finding in the native report,
even when equivalent observations share a single published root. Attached-thread
counts describe GitHub publication, not the number of findings displayed here;
publication confirmation still appears as a separate effect. Blocker identity
matching and same-batch root consolidation do not change this view's audit schema,
polling, or authorization boundaries.

Historical two-tier root parsing preserves each distinct correction's retained
owner during publication reconciliation. This prevents a false ambiguity from
blocking publication while keeping the native report and publication effect
separate in this view. Contradictory explicit identities remain a publication
failure in the existing validation trace; parsing success alone does not confirm
publication.

Scope ambiguity now continues through a conservative split that preserves all
existing owners. After durable split admission, `pr.adversarial-validation` emits
`phase=reconciliation-split`, `outcome=completed`, and a reason identifying the
split and historical root or considered owners. This event confirms only the
ledger split. Native publication still has its separate confirmed/failed audit
effect, and the subsequent validation verdict still controls repair and merge.
The existing detail trace displays the split without changing the native report.

Recovery of missing GitHub review-list anchors uses an individually verified
comment receipt before confirming publication. It preserves the same separate
publication effect and historical native report; an unavailable or mismatched
receipt remains incomplete rather than appearing as confirmed publication.

Pending publication recovery before validation appears in the existing
`pr.adversarial-validation` trace stage with `phase=publication-recovery` and a
failed outcome when recovery cannot confirm the receipt. The reason is retained
in processing status and the trace. Confirming original anchors after a later
commit allows normal validation and repair routing to resume; it does not grant
merge approval from an older verdict.

A completed OpenSandbox review correction with an unchanged head shows a
completed `llm.local-execution` continuation. Scoped verification can separately
report that the covered correction remains unverified at that head. The
terminal agent reply is retained in the private job artifact. Review and
publication evidence continue to control their respective decisions.

An invalid canonical correction reference appears as an `ERROR` review with
`correction_reference_invalid`, the rejected binding reason, and the existing
bounded raw-answer preview. The native GitHub review also labels the original
model verdict as historical evidence. Successful diagnostic publication
confirms only the native `COMMENT`, without a correction handoff or thread
closure. Existing audit and history fields carry this distinction; an error
diagnostic never counts as an independently verified correction or merge approval.

Saved non-pass review replay recognizes exact `STILL_VALID` thread dispositions,
including strong-audit roots, without requiring repeated finding prose. The
existing repair-delegation stage reflects local admission failure as `FAILED`
and pending correction as `DEFERRED`. The worker diagnostic also exposes the
deferred outcome and its actions through the existing generic trace details.
Scoped local verification includes exact human-review roots already owned by a
pending repair generation, while preserving their ordinary GitHub merge gate.
Empty-root failures recorded before reviewer entry can recover on the same head;
the existing repair-delegation event shows the resulting dispositions and pending
reasons. The explicit-target Reason and action list expose those reasons as well.
When settled scoped verification covers all requested local feedback at the
current target, the ordinary repair-delegation trace shows a deferred
`verified_scope` phase and the explicit-target Reason keeps independent review
and outstanding closure visible. Scoped closure records confirmed and unfinished
counts and the phase and reason for each unfinished thread in the detail view.
Head-only history without a full authority binding can lead to a bounded
native closure readback or an eligible ordinary independent review. These use
`scoped-local-closure-readback` and `scoped-local-reconciliation` in the existing
stage details.

If the scoped read reconfirms the exact adopted contract and all authenticated
reviewer roots after an unavailable ordinary eligibility lookup, the worker
uses the existing `scoped-local-reconciliation` attempt event. If the read
cannot establish that authority, the existing reconciliation wait detail
records the blocker before any new repair or review.

Accepted-finding adjudication of a shared historical review root uses Strong
source aliases, and historical roots with the declared oracle-gap fields retain
the test-oracle category. The dashboard continues to display the existing
effective `review_disposition` and publication outcomes; an ambiguous accepted
source remains reconciliation, while an accepted current closure can proceed to
verification. There are no new history fields or inferred completion states.

An unresolved authenticated adversarial thread after a saved current-head PASS
appears as deferred independent closure in the existing review-thread gate stage,
with its examined head and reason. It does not appear as a newly accepted repair
handoff. The review-history PASS and confirmed GitHub thread-resolution effects
remain separate evidence; neither is inferred from the other.

Strong findings awaiting correction appear through the existing
`pr.repair-delegation` stage with `effect="strong-findings-before-validation"`,
the examined head, canonical blocker IDs, handoff and wait reason. Confirmed
handoff is `ACCEPTED_HANDOFF`; unavailable publication, identity or repair route
is `DEFERRED`. `ordinary_reviewer_admitted=false` indicates that no ordinary
reviewer was admitted to rediscover the unchanged Strong findings. Correction
completion subsequently uses the existing ordinary validation/closure history.

For generic cloud review-thread repair, `pr.repair-delegation` reports
`ACCEPTED_HANDOFF` only after a newly accepted delivery with a durable receipt.
An unchanged poll with only prior receipts reports `DEFERRED`, preserving the
unresolved-thread gate. An explicit same-account guidance reply can produce one
new handoff; its repeated polls are deferred. The existing trace schema and
renderer remain unchanged; neither state establishes implementation completion.

Failed-CI Codex review intake uses the same repair-delegation stage. Its internal
facts include `effect=review-thread-repair` and `ci_failure=true`; the existing
public projection exposes `phase=failed-ci-review-intake`, `head_sha` and
`reason` with the accepted, deferred or failed outcome. Delivery while CI is
failed adds no independent reviewer interaction, reassessment, closure or merge
evidence. The existing detail renderer needs no new schema. Runnable regressions
and the delivery limits are documented in `docs/dashboard-observability.md`.

When unrelated requirement coverage remains unverified, an independently
substantiated correction can still appear as a corrective handoff. The retained
coverage and pending review obligations remain visible; a handoff is not an
approval or completion. Replaying a previously blocked decision uses the existing
`pr.repair-delegation` stage with `effect=adversarial-feedback-replay` and
`additional_model_execution=false`. Reconstructed polling reuses a confirmed
handoff rather than adding another model review or provider request.

For a Codex corrective handoff, `cross_route_confirmed` counts findings covered
by a confirmed ordinary source receipt under the accepted review's exact task
and generation. The repair-delegation detail shows the count alongside the
handoff and wait reason. App publication and thread closure have separate
evidence.
An unrelated completed turn or ambiguous request history preserves this count
for the accepted repair. A fresh failed-correction handoff requires the original
request fingerprint's native causal completion and a new independent rejection.

When acknowledged cloud corrections leave ordinary review threads unresolved,
the current head can enter its first independent review even without an authentic
older-head finding. An existing authentic older-head finding can also continue
to revalidation. The existing review-thread gate records a deferred
`acknowledged-review-reassessment` effect with the examined head, ordinary
blocking thread IDs and authenticated revalidation thread IDs; that last list
is empty for ordinary-only admission. This admission is separate from the
preceding deferred repair observation and the following validator result.
It is not an explicit force request, an external-thread closure, or merge
completion. Changed post-Codex discussion, newly actionable feedback, observed
uncertain delivery, the review-count limit and same-head verdict reuse retain
their existing behavior.

A completed Codex correction with confirmed delivery receipts and a native
completed assistant turn later than each retained pre-send baseline can admit
its first independent current-head review even when the implementer's latest
reply reports incomplete work and has no addressed marker. The existing
review-thread gate records `DEFERRED` with
`effect=completed-cloud-review-reassessment`, `examined_head` and
`blocking_thread_ids`. This event exposes no task identity or comment content,
and the preceding receipt-only repair event remains deferred. Provider completion
is not independent verification: ordinary external threads stay unresolved and
block merge, while review history separately records the validator's actual
execution and result. Changed discussion, uncertain delivery, active provider
work, the reviewer limit and saved-verdict deduplication retain their existing
admission behavior. Runnable regressions are listed in
`docs/dashboard-observability.md`.

The same completed-feedback event applies when a later CI request failed but
all selected older feedback has positive native completion evidence and the
exact current failed/error request is independently confirmed idle twice.
It describes completion of the selected feedback, not success of the later
failed request. Missing selected completion, cancellation, active work or
changed current evidence still defer without a review invocation. The
production regression exercises the real readiness observer and the mounted
detail renderer; no new event origin or schema is introduced.

### Retained feedback with a settled current Codex task

When historical pre-send evidence is absent, the separate first-current-head
admission appears as `pr.review-thread-gate`, outcome `DEFERRED`, with
`effect=settled-cloud-task-reassessment`, `examined_head`, and
`blocking_thread_ids`. The existing detail renderer presents these facts without
a new origin or schema. This records permission to independently inspect the
current head; it does not describe the absent historical request as completed.
Delivery, later independent findings, correction and merge retain their own
separate stages. See [the admission contract](settled-codex-task-review-reassessment.md).

### Reviewer results waiting for GitHub confirmation

Ordinary semantic PASS awaiting native review-thread settlement appears as
`pr.adversarial-validation` / `DEFERRED`, `phase=thread-settlement`, with the
original attempt identity and `VALIDATED — THREAD RESOLUTION PENDING`
disposition. With Strong disabled, authoritative resolution resumes that same
assessment through final publication; it does not add a reviewer interaction.
Incomplete readback remains pending. Confirmed publication uses the existing
completed PASS event and separate merge stages.

A completed reviewer interaction can remain unaccepted while current HEAD or
other required input evidence is unavailable. The existing Decision Log then
shows `pr.adversarial-validation` / `DEFERRED` with
`effect=validation-result-retained`, the acceptance or publication-reconciliation
phase, the original
`attempt_id` and `attempt_sequence`, `examined_head`, the concrete `reason`
(such as `rate_limit_cooldown` or `publisher_publication_pending` with its
diagnostic detail), and `retry_not_before`.

After current inputs are confirmed unchanged, `effect=validation-result-resumed`
records resumption of that same attempt without another LLM call. It does not
add an executed interaction or imply approval, publication or merge. Those
boundaries retain their own result events. A confirmed target/input change or
newer applicable attempt records `SUPERSEDED` with
`effect=validation-result-superseded`; the old native report remains history.
An unavailable observation continues to wait and is not evidence of a changed
head. The audit appends a pending acceptance effect with the actual reason and
retry deadline while retaining the native verdict. If GitHub accepted the review
before local acknowledgment was interrupted, exact native-publication
reconciliation appends a confirmed effect without another POST; audit records
remain non-authorizing. See [deferred PR validation results](deferred-pr-validation-results.md).

Reviewer experiments produce review findings or an inconclusive result for the
admitted commit. A post-edit check and a controller-dispatched implementer fix
have separate provenance. Historical records of reviewer publication remain
inspectable. During recovery, an unsent candidate may retire; uncertain
delivery may be confirmed only by observing the exact candidate. A confirmed
older publication still requires CI and independent review. See
[Editable PR review workspaces](editable-pr-reviewers.md#existing-publication-records).

### Failed review publication with no transmission

The existing failed native-review publication and reconciliation entries retain
`definitely_not_sent` alongside the original attempt, head, phase and failure
reason. This is transport-boundary evidence for that invocation, independent of
the semantic verdict. True permits release of a publisher reservation created by
that invocation only; it does not confirm publication, complete a correction or
authorize merge. An earlier uncertain publication remains pending even if a
later invocation fails before sending. Decision Log facts preserve the same
certainty in the existing failed `pr.adversarial-validation` publication stage.

Mixed ordinary reviews with newly attached roots use the publisher's completed
exact body/review-ID receipt for native binding. Success and refusal continue
through the existing repair-delegation handoff/wait facts; receipt reuse is not
review publication, thread reopening or lifecycle completion. The synthetic
production-flow and final-callback controls in
`tests/test_resolved_ordinary_native_publication_binding.py` verify this route.

Resolved historical roots admitted by exact current ordinary evidence remain
repair-only. The existing `pr.repair-delegation` event records
`resolved_ordinary_root_count` alongside `blocker_ids`, `handoff` and `wait_reason`.
The count identifies selected transport roots, not completed corrections. Saved
delivery uses `effect=adversarial-feedback-replay` with
`additional_model_execution=false`; unavailable authority remains a wait. Decision
Log facts expose these values through the existing generic detail view without
claiming thread reopening, lifecycle closure, approval or merge completion.
Last-mile native authority refusal remains a repair-delegation association wait;
processing actions identify it as definitely not sent. It is not provider completion. Accepted or uncertain
wire outcomes keep their existing receipt semantics even if later bookkeeping
fails.

Exact completed-remediation generations over resolved ordinary roots use these
same facts and outcomes. Readback of a historical false `DISPATCHED` checkpoint
re-enters ordinary repair delegation without another model execution. Confirmed
new transport reports `DISPATCHED`; unknown prior transport remains a wait, and
last-mile reservation/authority refusal reports definitely not sent. No new
processing origin or event schema is introduced. The synthetic production-flow
regressions in `test_resolved_ordinary_repair_delivery.py` also verify these facts
through the existing Decision Log renderer.

Missing historical pre-validation capture and incomplete selected-root generation
coverage remain `WAITING_FOR_ASSOCIATION_EVIDENCE` waits. Unknown transport on any
selected root takes precedence as `INDETERMINATE_DELIVERY`, even when another root
has a confirmed receipt. Processing actions distinguish current receipts, old
settled duplicates, eligible requests, ineligible roots and unknown reservations;
an eligible subset alone cannot yield a dispatched handoff. These use the existing
`handoff` and `wait_reason` facts, with no new event schema or renderer contract.

Fresh ordinary attempts persist their remediation snapshot before backend
computation, so an acceptance-head outage retains both the completed result and
its original evidence. Resumed delivery uses that same attempt's snapshot and
reports the ordinary repair-delegation handoff; later owner activity cannot replace
it. A failed initial snapshot write emits the existing failed
`pr.adversarial-validation` stage with `phase=remediation-snapshot` and invokes no
backend or dependent effect. This adds no event fields or processing origin.

Future ordinary Codex review-thread requests retain source/scope provenance
privately in their existing native reservation. Complete, incomplete and
unbounded capture dispositions are evidence only and do not appear as dashboard
authority or receipt facts. Optional source/target freshness changes downgrade
capture and retain the existing send outcome. An exact request-envelope integrity
refusal uses the existing failed `pr.repair-delegation` outcome; accepted and
unknown sends keep their existing outcomes. The App coordinator trace regressions remain in
`tests/test_codex_app_review_repair.py`; the private before-wire and restart
contract is verified in `tests/test_ordinary_repair_provenance.py`.

Phase-one [ordinary source births](ordinary-source-births.md) remain private
producer evidence. A pending or sealed birth and its possible-coverage records
are never displayed as an independently authorized correction, provider receipt
or review completion. Existing repair-delegation outcomes and mixed-feedback
holds remain controlling; no dashboard projection or event schema changes.
The captured publisher/reservation/restart regressions are in
`tests/test_ordinary_source_birth.py`.
The same-repository multi-owner birth correction remains private evidence:
verified foreign native work no longer appears as missing current-owner history,
and no new handoff or pair authority is projected. Captured sender and held
controls are in `tests/test_ordinary_source_birth_multi_owner.py`.

[Prepared ordinary proposals](prepared-ordinary-repair-proposals.md) are private
pre-effect evidence. Staging does not turn the existing mixed-feedback wait into
a handoff, acceptance or completion event, including after a separate native
DISJOINT decision. Existing receipt/delegation outcomes and dashboard projection
remain unchanged. The captured controller and native-proof controls are in
`tests/test_ordinary_repair_proposal.py`.
Repeated prepared-proposal polls now perform only historical integrity checks
and remain the same held outcome. A stale or corrupt record is not refreshed
into current authority. Scoped artifact-byte reuse and the unlocked live-read
phase change no public receipt or review-history fact; production counting and
no-wire controls are in `tests/test_ordinary_repair_proposal_cost.py`.

[Typed ordinary pair admission](independently-adjudicated-ordinary-pair-admission.md)
can now project a new ordinary handoff only after exact native independent proof,
fresh revalidation, atomic owner reservation and a confirmed new provider receipt.
The existing repair-delegation fields/outcomes display the result; unknown new
delivery and every older unknown remain pending. A verdict creates no completion
event.
No private comparison content is projected. Production captured transport and
trace regressions are in `tests/test_ordinary_pair_admission.py`.

A bounded ordinary closure can show a confirmed native resolution followed
by a reconciliation wait while the controller verifies the discussion.
Resuming the accepted assessment reuses its attempt. A deferred effect adds
no reviewer execution. The approval and the later merge remain separate events.

If the closure publication lookup fails after acceptance, the deferred
ordinary review shows the lookup reason. Resuming the unchanged assessment
does not add a reviewer invocation.
