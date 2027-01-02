# Dashboard observability verification

For settled review corrections, run
`bash scripts/test.sh --ci-tests-only tests/test_strong_findings_repair_order.py::test_settled_strong_correction_reentry tests/test_pr_worker_observation_status.py::test_worker_classifies_pr_evaluation_without_claiming_effects`.
The public processor emits a blocked `pr.repair-delegation` event with
`local_phase=settled_indeterminate` and no ordinary reviewer admission.
The worker test checks the blocked reason in dashboard log rows, durable
acknowledgement across restart and acceptance of a fresh invalidation.

Collection excludes unverified bot authors before shared-branch cleanup.
A durable worker encountering the same refusal projects the existing
`pr.origin-validation` stage as `DEFERRED`, including when metadata changes
at reserved dispatch. The event schema and author and dependency policy stages
are unchanged. Verify both unattended entry points with
`bash scripts/test.sh --ci-tests-only tests/test_codex_cloud_unsafe_branch.py tests/test_dependabot_slotless_admission.py::test_worker_rechecks_bot_before_reserved_cleanup`.
Verify collection priority with
`bash scripts/test.sh --ci-tests-only tests/test_adversarial_review_blocked_priority.py::TestAdversarialReviewBlockedPriorityIntegration::test_controller_local_pr_keeps_ordinary_blocked_priority_without_widening_bots tests/test_automation_engine.py::TestGetCandidates::test_get_candidates_keeps_unattributed_dependency_bots_fenced_when_ignore_disabled`.

Ordinary same-thread Cloud correction recovery uses the existing
`pr.repair-delegation` producer and stage-detail projection. Run
`bash scripts/test.sh --ci-tests-only tests/test_cloud_pr_followup.py::test_disconnected_review`
for authenticated history fixtures, including the failed `terminal_failure`
trace for both immediately available and late refusals, deferred publication
and the expected-head lease.
The original failed invocation remains in the job history. The same test
injects interruption before workspace handoff, before local settlement and
after terminal refusal but before allowance completion. The last case
checks a fresh failed trace and exactly one allowance advance. Receipt
consumption returns through the same review delegation producer. A retained
answer alone emits no successful handoff or publication event.

The opt-in Outliner development review scheduler uses the unchanged explicit
`process-issues` entry point and its ordinary review/repair/refusal trace
producers. It adds no native processing origin, provider route, event schema,
merge or completion authority; scheduler waits and uncertain receipts are local
operator state, not dashboard success. The dashboard projection is therefore
unchanged. Run `bash scripts/test.sh --ci-tests-only
tests/test_development_review_supervisor.py -q` for scheduler admission, durable
replay fences and outcome controls. See the [operator contract](client-features/outliner-development-review-supervisor.md).
The startup `--auto-merge` opt-in uses that same ordinary exact-PR entry point,
including its existing native `pr.merge-gate`, `pr.merge-delivery` and refusal
events. Default review-without-merge still reaches the blocked merge gate.
No production origin, provider routing, durable resumption path or event schema
changes: existing head receipts continue to block rescheduling in either mode.
Local `auto_merge` permission and GitHub-readback `merge_observed` status are
operator receipts, not dashboard completion or native product verification.
The dashboard projection and its native merge event owners therefore remain
unchanged. The scheduler test file above covers both command modes, immutable
uncertain receipts, exact scope and authoritative readback. Run
`bash scripts/test.sh --ci-tests-only tests/test_native_merge_attempt_authority.py
tests/test_controller_merge_permissions.py -q` for offline production sender
authorization, forbidden/uncertain receipt retention and exact-head reconciliation.
Explicit `--only` terminal-failure admission now reaches those same native
producers; broad discovery retains its green-CI requirement. The local
`native_repair_evaluated` outcome establishes only a bound native evaluation,
never accepted delivery or implementation progress. The local attempt pins run
ID/attempt; no stdout or scheduler result synthesizes dashboard CI or repair
success. This is observability-neutral for the production-to-view contract:
native routing and trace producers are unchanged. The native failed-CI intake
and refusal projection tests below remain the dashboard oracle; run
`bash scripts/test.sh --ci-tests-only tests/test_codex_cloud_pr_review_flow.py
tests/test_review_without_merge.py -q` alongside the scheduler regressions.

Reviewer-requested CI repetitions continue through the ordinary
`pr.adversarial-validation` producer. Outstanding acquisition and configuration/
environment blocks emit `Deferred`, `effect=reviewer-ci-evidence` and
`evidence_only=true`, `review_disposition=RECONCILIATION_WAIT`, with the examined
head and bounded per-attempt diagnostics. Prompt capture includes the actual
delivered repeat capability and evidence in the initial or focused reviewer turn.
They are evidence waits, not implementation failure, successful repair, approval
or merge. Existing stage/fact rendering displays them without a new schema or
processing origin. Native readback only requests the existing independent review
admission; subsequent ordinary review and CI/merge gates retain their authority.
The public-entry regression
`tests/test_effective_decision_pr_flow.py::test_public_ordinary_reviewer_requests_ci_repeat_and_resumes_with_evidence`
joins a real reviewer response, durable rerun intent, unchanged-pending deduplication
and a fresh attempt's delivery into the next normal review prompt. Run it with
`bash scripts/test.sh --ci-tests-only` plus that explicit test selector, together
with `tests/test_reviewer_ci_repeat.py` and `tests/test_reviewer_ci_profiles.py`.
See [Reviewer-requested CI repetitions](client-features/reviewer-requested-ci-repetitions.md)
for production entry, configuration, evidence limits and operator readback.
The public handler's receipt-only pass, for green and non-green CI, emits the same stage as
`Deferred`, with `effect=reviewer-ci-evidence-continuation`, `evidence_only=true`,
the examined head, `delivered`, `delivery_modes` and `logical_review_ids` facts.
Modes distinguish `review_context_restored` from `same_session_resumed`.
It does not emit successful review,
repair or merge evidence. The existing fact renderer displays delivery/refusal;
no stage schema or processing origin is added. Runnable public-handler controls
are `tests/test_effective_decision_pr_flow.py::test_public_handle_delivers_repeat_evidence_before_red_unknown_routes_once`
and `::test_unrelated_red_pr_without_repeat_request_keeps_existing_route`, run
through `bash scripts/test.sh --ci-tests-only` with those explicit selectors.
They assert original logical-review delivery, no publication or effect on that
pass, unchanged-digest suppression, and resumption of normal terminal routing.
`tests/test_effective_decision_pr_flow.py::test_fresh_codex_manager_restores_same_logical_review_from_durable_ledger`
adds first/next worker passes with fresh real BackendManager instances at a
controlled provider boundary, explicit read-only delivery, persistent logical
review/result identity, and no session-continuation claim for local Codex.
Pending receipts emit `effect=reviewer-ci-evidence-pending` without a model turn.
The 502/401/403 controls in `tests/test_reviewer_ci_repeat.py` distinguish
retryable accepted-send readback from real permission refusal without another POST.
The same file checks the final PR and workflow admission after a 502 catalog
fallback. Competing attempts and a changed head retain the existing evidence
wait and stale acquisition states. No new reviewer outcome or view is needed.

Ordinary Codex review repair's current fence-construction refusal releases only
its authenticated invocation's fresh reservation. The existing
`pr.repair-delegation` producer reports the unsuccessful attempt as `FAILED`;
a later independently admitted delivery reports `ACCEPTED_HANDOFF`, and receipt
reuse remains `DEFERRED`. Historical or concurrent unknown claims still produce
no accepted delivery. No schema, renderer, processing origin or completion
meaning changes. Run `bash scripts/test.sh --ci-tests-only tests/test_codex_app_review_repair.py`
for the controlled native refusal/recovery, authority-loss, concurrent reservation,
generic-false and persisted-unknown controls. The dashboard continues to display
those existing outcome facts. The proof is an explicit ordinary-only call option;
concurrent CI, conflict and Strong refusals retain their existing status behavior.
`test_app_review_missing_identity_proof_does_not_escape_to_concurrent_paths`
checks that split using missing retained publication identity on the same client.
The existing `tests/test_codex_subject_separation.py::test_actual_ordinary_unknown_then_native_ci_continuation_uses_verified_subject`
`missing_new_head_identity` variants retain their CI expectations unchanged.
`test_app_review_fence_refusal_rechecks_authority_inside_state_lock` changes the
synthetic controller fingerprint before lock acquisition or during temporary
file writing. The unchanged `pr.repair-delegation` producer reports a `DEFERRED`
authority wait with zero provider transport and byte-identical retained state.
The existing same-task recovery control still reports `ACCEPTED_HANDOFF` only
after a fresh authorized delivery. This strengthens the persistence guard without
changing events, processing origins, provider routes or dashboard rendering.

The existing `pr.adversarial-validation` producer reports the final ordinary
decision after bounded observation completion. A provisional INCONCLUSIVE
does not emit a separate hold or publication. The existing
`requirement_observation_completion` evidence phase records the focused turn.
Only an actionable decision can enter correction. An approval can still be
blocked by independent merge gates. The stage schema and renderer are unchanged.

    INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only tests/test_effective_decision_pr_flow.py::test_initial_hold_is_resolved_before_publication tests/test_dashboard_observability.py::TestNewOriginCoverage::test_asynchronous_pr_adversarial_validation_origin_is_recorded tests/test_requirement_observation_progress.py

When that evidence narrows a bounded repair, the existing
`pr.repair-delegation` outcome remains authoritative: only currently demonstrated
owned concerns enter the payload, and verification-only or uncertain progress
produces no confirmed dispatch. This changes neither the event schema nor the
dashboard renderer; focused payload/store coverage lives in
`tests/test_bounded_repair_bundle.py`.

Mixed ordinary reviews can bind their resolved-root repair to a completed exact
publisher receipt without changing publication or rendering. The existing
`pr.repair-delegation` stage still exposes `handoff`, `wait_reason`, canonical
`blocker_ids` and `resolved_ordinary_root_count`; no event schema, processing
origin, renderer or merge/closure meaning changes. Run
`bash scripts/test.sh --ci-tests-only tests/test_resolved_ordinary_native_publication_binding.py tests/test_resolved_ordinary_repair_delivery.py`.
The new production-path fixture publishes a decorated summary with one new root
and one retained resolved finding, verifies dispatched facts, then restarts and
replays without duplicate transport or publication. Native review edits, wrong
IDs/authors/commits/states, missing or superseding reviews, unusable/ambiguous
publication receipts and final-callback revocation remain waits. Unrelated new
roots stay outside the correction. The existing resolved-root file retains the
zero-inline and current authority/generation/unknown-transport controls.

Fresh-attempt snapshot persistence precedes computation and every completed-result
deferral. In `tests/test_deferred_pr_validation.py`,
`test_prevalidation_completed_repair_survives_deferred_resolved_correction` uses a
real deferred ordinary result and restart, changes the later observer, and verifies
the original completed-turn token produces exactly one admitted resolved-root
request with the existing `pr.repair-delegation` dispatched fact.
`test_snapshot_persistence_failure_stops_fresh_review_before_backend` verifies the
existing `pr.adversarial-validation` failed stage and `phase=remediation-snapshot`
with no backend/publication/transport effect, followed by a normal fresh retry.
`test_deferred_remediation_snapshot_cannot_leak_to_replacement_attempt` checks
that a changed head gets its own capture and a newer admitted owner retains its
existing wait without copying the superseded attempt's snapshot.
Run the bounded deferred file with the resolved-root file below. The existing
negative late-evidence test still preserves an empty original snapshot, and replay
cannot populate it. No additional event fields, renderer, origin or merge/closure
authority is introduced.

Pre-validation provenance and complete delivery coverage use the same ordinary
repair-delegation stage and renderer. Missing provenance returns
`WAITING_FOR_ASSOCIATION_EVIDENCE`; any unknown selected-root transport returns
`INDETERMINATE_DELIVERY` before duplicate-success claims or partial sends. Existing
processing actions report selected/current-receipt/settled-duplicate/eligible/
ineligible/unknown counts, without adding structured event fields. In
`tests/test_resolved_ordinary_repair_delivery.py`, run
`test_missing_prevalidation_snapshot_cannot_use_completion_observed_on_replay`,
`test_completion_during_validation_is_not_prevalidation_evidence`,
`test_unresolved_selected_unknown_is_checked_before_duplicate_or_partial_delivery`,
`test_ineligible_resolved_root_prevents_partial_success_and_transport`,
`test_exact_baseline_receipt_alone_never_authorizes_resolved_resend` and
`test_confirmed_current_receipts_survive_missing_snapshot_without_resend` with the
bounded file command below. These distinguish late capture, known current and
historical receipts, mixed selections, exact-generation deduplication, and wait
classification. The restart recovery test uses a real persisted snapshot and the
existing `EffectiveDecisionStore.update` API to synthesize historical
`DISPATCHED` state; it never disables a provider to create the state.
`tests/test_deferred_pr_validation.py::test_deferred_ordinary_result_cannot_capture_later_remediation_as_prevalidation`
also verifies the actual deferred-result resume path cannot retrofit historical
capture; the first unresolved-root handoff remains available.

Resolved ordinary corrections with an exact finding-correlated completed repair
generation retain the same `pr.repair-delegation` emission and generic Decision
Log renderer. `test_completed_exact_resolved_correction_delivers_new_request_once`
checks the actual correction entry point, normal new transport and readback of
an earlier false `DISPATCHED` checkpoint, including persisted exact receipts,
restart deduplication and rendered `handoff`/`resolved_ordinary_root_count` facts.
`test_completed_generation_never_overrides_unknown_prior_transport` checks
unknown prior transport at intake and a reservation inserted at the final sender
callback; both prevent transport and preserve the older reservation.
`test_branch_progress_without_correlated_repair_never_renews_delivery` and
`test_advanced_generation_still_requires_final_current_authority` keep unrelated
head/owner activity and changed current authority non-authorizing. Run these
with the bounded resolved-root file command below. No new event fields,
processing origins, merge/closure outcomes or renderer code are needed.

The integrated stale-gate and ordinary resolved-root routes retain separate
admission and final-sender authority. The existing stale-rollback blocked stage
remains blocked even when ordinary resolved-root evidence is current. The
integration regressions in `tests/test_resolved_ordinary_repair_delivery.py`
exercise that evidence with and without an unrelated native open sibling, then
verify ordinary delivery only after the stale gate clears. Mixed sender inputs
are refused before observations or effect admission. Run that file together with
`tests/test_stale_blocked_canonical_repair.py` and
`tests/test_gh_cache_pr_reviews.py`; the latter two retain bounded identity/read
counts and the one shared REST normalizer. Native unknown resolved state stays
non-authorizing. No additional event schema, merge/closure condition, renderer
or processing origin is introduced by the integration.

Exact current ordinary repair may retain a resolved historical root solely as
its existing cloud transport identity. Production keeps `pr.repair-delegation`
and adds `resolved_ordinary_root_count` to its existing handoff facts; the generic
Decision Log detail renderer displays it with the canonical blocker IDs and
handoff/wait outcome. This does not render closure or merge completion. Saved
first delivery still emits `effect=adversarial-feedback-replay` and
`additional_model_execution=false`. No processing origin or renderer change is
required. `tests/test_resolved_ordinary_repair_delivery.py` enters the public PR
coordinator with real persisted ordinary attempts, canonical ownership, App
publication, REST review normalization and synthetic Codex Cloud/Claude Routine
provider transport. It checks first delivery, replay
facts through `TraceCollector` and `dashboard_detail.evidence_rows`, unrelated-root
exclusion, accepted/uncertain deduplication and authority refusals without thread
mutation or merge. Run
`bash scripts/test.sh tests/test_resolved_ordinary_repair_delivery.py`.

`test_resolved_repair_checks_actual_native_sender_callback` additionally drives
the real Codex Cloud sender/owner fence and Claude Routine quota/CLI assignment
boundary with synthetic transports. Mutation occurs inside the actual final
callback, after the outer pending reservation: head/base refs, SHAs and
repositories, open status, native supersession, root set and owner must all
remain current. Native REST normalization is real and supersession remains
visible despite a deliberately stale caching-adapter control. Refusal emits the
existing repair-delegation wait with association evidence unavailable;
processing actions explain that it was definitely not sent. Only this
invocation's reservation is removed.
Successful and uncertain native controls verify receipt retention and no resend
after restart. No stage/schema, renderer, merge or closure gate changes are
introduced. Include `tests/test_claude_followup_admission.py` in the bounded run
to check the unchanged ordinary Claude quota path.

Adversarial native tests and temporary programs retain one metadata-only
`verification_execution` receipt. Existing `pr.adversarial-validation` stage
events now include explicit started/completed facts, actual exit status,
test/probe identity, execution outcome, final verification phase and semantic
adjudication status. Unknown observations render as `unknown`; false renders
as false. A completed process followed by failed adjudication remains a
nonpassing validation event with completed process facts.

For a classified temporary program the same event adds
`probe_classification`, `probe_classification_reason`,
`probe_non_execution_reason`, `probe_preparation_started`,
`probe_release_attempted`, `probe_limit_denied`, `probe_settled` and
`probe_usable`. The generic
detail view displays these facts alongside `verification_started`. Trusted
preparation can start and still end in a definite generated-code non-start.
Missing release evidence leaves start unknown. On the
[delegated Linux profile](client-features/adversarial-verification-probes.md),
run `INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only -q tests/test_pr_adversarial_validation_evidence.py`
for the production policy refusal and completed nonzero projections.

The same validation detail records `probe_episode`, `probe_candidates`,
`probe_first_non_start_reason`, `probe_alternative`, `probe_recovery_consumed`,
`probe_execution_consumed`, `probe_evidence_accepted` and `probe_disposition`.
An accepted counterexample can recover evidence while the implementation
still needs a fix. A recovery turn can be consumed with no process launch.
Run `bash scripts/test.sh --ci-tests-only -q tests/test_pr_adversarial_validation_evidence.py::test_policy_refusal_is_not_execution_or_a_defect_in_production_views`
to exercise policy denial, unsuccessful recovery and final adjudication
through the ordinary handler and mounted detail view.

The [probe admission panel](client-features/probe-admission-metrics.md)
uses durable attempt evidence on `/dashboard/reviews` and in a selected PR
review. The ordinary validation controller supplies pending and completed
episode observations through `observe_verification_execution`. The dashboard
reads the retained producer and the independently verified held-out report.
The existing `pr.adversarial-validation` trace still describes a single
execution. Replay, rendering and refresh emit no stage events and cannot
change admission, adjudication, retry, publication or merge.

Run the following focused checks with real headless Chromium installed.
They cover processor effects under capture and read failure, a paused
classification, an accepted native counterexample, interrupted adjudication,
overlapping reasons, exact history selection, missing scores and both matching
and mismatched synthetic evaluation reports.

```sh
AUTO_CODER_REQUIRE_BROWSER=1 bash scripts/test.sh --ci-tests-only -q \
  tests/test_probe_admission_metrics.py tests/test_dashboard_probe_admission.py \
  tests/test_dashboard_reviews.py tests/test_dashboard_detail.py
```

On the [delegated Linux profile](client-features/probe-process-ownership.md),
run `bash scripts/test.sh --ci-tests-only -q tests/test_probe_recovery_integration.py::test_six_actual_submissions_separate_verification_loss_and_launch_failure`
to verify six real submissions across five root requests, including a
nonzero generated counterexample accepted as evidence of a defect. The source
shard owning that test receives the required cgroup delegation.

Opt-in native environment preparation retains nested typed `preparation`
metadata in that receipt and adds `preparation_*` facts to the same stage
events. Status, failed stage, profile/configuration/request digests, original and
translated target, revision and reuse are separate from test execution. Each
observed preparation/readiness operation reports its own started/completed,
actual exit, outcome and fence facts. A readiness exit of 7 therefore renders
`preparation_readiness_exit_code: 7` together with `verification_started: false`
when the test never launched. A ready environment followed by a failing test
and malformed adjudication preserves the actual test exit. Missing observation
facts remain `unknown`; no diagnostic supplies execution or merge authority.

The same production stage now reports single-use native environment recovery.
`_record_native_recovery_wait` emits `DEFERRED` events with effects
`native-environment-recheck-scheduled`, `native-environment-recovery-wait`,
`native-environment-recovery-admitted` and `native-environment-recheck-failed`.
Facts include `origin_attempt_id`, `origin_attempt_sequence`,
`environment_recovery_phase`, `environment_recheck_deadline`,
`environment_recheck_outcome`, `successor_attempt_id`,
`successor_attempt_sequence`, `reason` and the current `retry_not_before`.
The origin deadline stays fixed even if unavailable metadata delays observation.
Reserved/spent holds have no new environment wake. Admission records allocation
only; actual test and adjudication outcomes follow through the existing receipt.
These facts flow through `TraceCollector` and the generic
`dashboard_detail.evidence_rows` projection. No new event kind or renderer is
introduced. Production regressions are
`tests/test_native_recovery_pr_flow.py::test_environment_recovery_runs_exact_native_check_before_fresh_adjudication`
and
`tests/test_native_recovery_pr_flow.py::test_environment_recovery_failed_recheck_is_spent_without_another_timer`.
The actual worker/queue scheduling and failed-write responsibility are covered
by `tests/test_native_recovery_worker.py`. Run those two files with
`INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only`.

CI retrieval facts separately show observation availability, collection/run/job
dispositions, known omitted-job counts and an explicit unknown-count flag.
Unavailable job catalogs and unavailable logs are distinct from budget omissions
and superseded collections. Compact report lines and native audit records retain
the same metadata graph without raw CI logs or program output.

The production regression starts at `_handle_pr_merge`, executes real bounded
native/probe subprocesses, uses actual attempt/audit capture and follows
`_record_pr_stage` → `TraceCollector` → `dashboard_detail.evidence_rows`.
`tests/test_pr_adversarial_validation_evidence.py` covers completed execution
followed by transport or malformed adjudication failure, real nonzero execution,
target refusal, current CI log unavailability, source/HEAD rejection and
unrelated post-return cleanup errors. `tests/test_verification_reporting.py`
covers unknown/false rendering, CI catalog-versus-budget distinctions, redaction
bounds and EXHAUSTED retry-marker preservation. Existing detail rows render
these facts; no new processing origin, event kind, public API schema or dashboard
workflow is introduced. See
[verification outcome mapping](client-features/adversarial-verification-outcomes.md)
for limits and regression commands.

`test_native_preparation_evidence_reaches_audit_report_and_dashboard_separately`
in `tests/test_pr_adversarial_validation_evidence.py` exercises both preparation
outcomes above from the real `_handle_pr_merge` entry, with committed temporary
repository tests and real preparation/readiness/test subprocesses. It follows
the actual attempt capture, native audit/report, `_record_pr_stage`,
`TraceCollector` and `dashboard_detail.evidence_rows` boundaries, checking that
operational preparation failure is visible without a fabricated test process or
defect. Run this bounded case with
`INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only tests/test_pr_adversarial_validation_evidence.py::test_native_preparation_evidence_reaches_audit_report_and_dashboard_separately`.
`tests/test_verification_metadata_roundtrip.py` separately proves typed saved
preparation stages and full identities survive ordinary and deferred reloads.

Ordinary native-review publication failures preserve the existing
`pr.adversarial-validation` / `FAILED`, `phase=publication`, exact `attempt_id`,
`examined_head` and `reason`, and add `definitely_not_sent` to the trace facts and
publication/reconciliation audit-effect details. True means this invocation
entered no review or clarification-comment mutation. It does not mean an earlier
attempt is unsent or that the review was accepted. A fresh publisher reservation
can be released only with that invocation's typed no-send proof; pre-existing or
ambiguous reservations remain retained. The generic evidence renderer continues
to display these facts without a new stage or dashboard-owned decision.

Run `bash scripts/test.sh tests/test_ordinary_publisher_identity.py
tests/test_github_app_reviewer.py` for actual publisher payload failure,
repeated same-head retry, restart with a replacement head, uncertain transport,
pre-existing publisher preservation and compare-and-swap refusal. These tests
must distinguish no emitted review from unconfirmed delivery and must not infer
approval, handoff or merge from reservation release.

An ordinary finding reported outside the current diff now uses a visibly marked
transport-only changed-line attachment. The existing native-publication and
corrective-handoff events remain authoritative; a successful attachment is not
semantic approval. Regression coverage also verifies the original canonical
boundary, authenticated root readback, lost-response recovery and downstream
handoff without duplicate reviews or dropped findings. The transport note is
included in the exact publication receipt; it changes no event schema, processing
origin or dashboard decision authority.

PR review experiments run in a disposable checkout. The ordinary
`pr.adversarial-validation` and `pr.strong-audit` stages report review outcomes
for the admitted commit. Corrective delivery follows acceptance of actionable
review findings. An experiment that passes after changing the implementation
does not constitute verified coverage, closure, or a published implementation
change. The dashboard retains historical publication events from older releases.
See [Editable PR review workspaces](client-features/editable-pr-reviewers.md).

PR `Worker` diagnostics distinguish admission `skipped`, processing `deferred`,
and an error-free `evaluated` observation. A successful function return alone
does not mean completed business effects; the evaluated row explicitly carries
`effect_confirmation=not_inferred`. Skipped rows retain the gate reason and all
three retain actions. Existing effect-specific traces remain the authority for
actual dispatch, publication and merge. `bash scripts/test.sh
tests/test_pr_worker_observation_status.py` drives real worker/SQLite claims and
the dashboard's `prepare_log_rows` projection. It also verifies that combined
due batch/watch promotion preserves epochs, follow-up, restart, raw deliveries,
the 300-second watch, and transaction failure. Coalescing those two scheduling
owners adds no business-effect event or dashboard-owned decision.

Reusing a saved same-head adversarial-validation `ERROR` emits a deferred
`pr.adversarial-validation` stage result with `effect=saved-validation-wait`,
`saved_verdict=ERROR`, `examined_head`, and
`reason=saved_error_requires_revalidation_trigger`. This is an observed review
wait, not a new reviewer execution or successful PR completion. The worker's
existing Deferred log and trace retain the action diagnostic; the invalidation
evaluation is acknowledged without manufacturing `worker.failure-backoff`.
The existing detail evidence renderer shows the wait and its facts without a
new schema or renderer branch. Run `bash scripts/test.sh
tests/test_automation_engine.py -k 'saved_adversarial_error or adversarial_validation_execution_failure or published_validation_status_failure'`
for explicit/worker origins, real saved-report lookup, durable acknowledgement
and reconstruction, repeated external invalidation, unchanged report/attempt
history, no merge/revalidation/timer, and the production-to-view evidence rows.
The native-review/legacy-comment matrix covers both unlimited validation and
`MAX_ADVERSARIAL_VALIDATIONS=1` already reached, with no optional strong tier.
At the reached cap the same exact deferred facts must appear; a skipped-limit
event is not a replacement for the saved-error wait. Run `bash scripts/test.sh
tests/test_adversarial_validation_pr_flow.py tests/test_invalidation_failure_backoff.py
tests/test_pr_lifecycle_contract.py` for the aggregate review-limit, forced,
changed-head, changed-provenance, exhaustion, queue and merge-boundary controls.
New execution and saved-result read failures
remain failed; see [structured PR outcomes](client-features/structured-pr-processing-outcomes.md).

The early unresolved-thread gate emits a failed `pr.review-thread-gate` result
with `phase=saved-result-lookup`, exact `examined_head` and the original `reason`
when reviewer-App identity resolution, native-review reading, or required legacy
fallback reading fails. It returns before ordinary provenance waiting or repair
delegation. The durable worker records its existing `worker.failure-backoff`
obligation instead of acknowledging the failed evaluation. The generic dashboard
evidence rows preserve the failed lookup separately from the deferred operational
retry. Run `bash scripts/test.sh tests/test_automation_engine.py -k
early_saved_review_lookup` for actual early lookup/classification through explicit
and durable-worker origins, original diagnostics, reconstructed retry ownership,
no reviewer/merge/provider send, and successful-read provenance-wait controls.
The legacy failure cases leave the real public PR/Issue comment methods intact
and inject failure below them at `_get_issue_comments`, covering the former
exception-to-empty boundary. Controls retain native authority without a legacy
read, successful legacy saved-ERROR reuse, and successful native/legacy
provenance waits; informational comment reads still return an empty list on a
read failure. `tests/test_gh_cache_issue_comments.py` additionally exercises the
real REST edge and strict-reader failure propagation.

Issue pending-work own settlement retains an unfinished obligation rather than
claiming implementation progress. The scheduler preserves the already armed
regular wait; an independent wake changes scan timing only. No stage outcome or
fact schema changes: the existing `issue-pending-work-resumption` origin still
enters ordinary production admission, and the dashboard continues to show its
actual Deferred/allowed/refused processing evidence and retained pending work.
Interrupted recovery now runs concurrently with other eligible work; it uses the
same production handler and trace emissions, without adding or suppressing events.
The same-scheduler recovery and shutdown regression is
`tests/test_pending_work_resumption.py::test_interrupted_issue_recovery_does_not_block_other_work_or_shutdown`.
Run `bash scripts/test.sh tests/test_issue_pending_wait_cadence.py
tests/test_github_pending_work.py tests/test_pending_work_resumption.py` to exercise
real SQLite retention, protected-owner admission, strict refresh timing, regular
expiry on either side of settlement, repeated unchanged deferrals, unrelated
internal completions, nearer/later unrelated deadlines, and independent idle/in-flight wakes.
An unexpected initial strict Issue refresh failure is retained as an
`evaluation_failed` operational block in the pending-work snapshot; it does not
enter the admission trace. Run `bash scripts/test.sh
tests/test_pending_work_resumption.py::test_initial_snapshot_failure_blocks_until_selected_retry`
to verify retention, generic wakes, and selected retry at the production handler.
Unexpected candidate-processing failures after a successful refresh use the same
operational block and existing pending-work snapshot, without a new trace schema.
The local-job-store and subsequent-candidate variants of that regression also
check exact last_error, zero not-before and failed-boundary call counts.

Ordinary PR capacity deferrals emit target-scoped `pr.capacity-wait` events.
`deferred` / `implementation_capacity_unavailable` means SQLite retention
committed; `completed` / `capacity_guard_released` means only that the capacity
scheduling guard was released. `failed` / `capacity_wait_persistence_failed`
means the worker stopped with its claim unfinished. All carry
`effect=scheduling-only`; the generic evidence rows must not present them as
implementation, review, or merge completion. Run `bash scripts/test.sh
tests/test_pr_capacity_waiters.py` for the producer-to-detail evidence oracle.
Operational behavior: [durable PR capacity waits](client-features/durable-pr-capacity-waits.md).

Durable worker failures emit repository/target-scoped `worker.failure-backoff`
stage results under origin `durable-invalidation-worker`. `deferred` means the
unfinished entity's retry deadline was committed; its facts retain the reason,
deadline and generation. `failed` with `retry_state_persistence_failed` means the
worker stopped without releasing or completing its processing claim. A short
diagnostic execution binds failures that occur before ordinary PR/Issue execution
scope exists; it is not a provider invocation or implementation result. The
generic detail renderer projects these recorded outcomes and facts without a new
dashboard control-flow claim. Diagnostic failure cannot change retry ownership.
The same failed outcome applies when an error-free pending PR-review result
cannot persist its wake: no successful deferral or completion is observed, and
the processing claim (including newer generation responsibility) remains owned.
Run `bash scripts/test.sh tests/test_invalidation_failure_backoff.py
tests/test_entity_invalidation.py` for worker/scheduler/SQLite, reconstructed
deadline, concurrent notification, failed transaction, and production evidence-row
checks. The operational behavior is documented in
[`durable-github-entity-invalidations.md`](client-features/durable-github-entity-invalidations.md).

Private target reevaluation adds a trusted-socket command-intake origin without
adding a dashboard-owned outcome or processing lifecycle. Bounded Loguru
diagnostics correlate the operation ID, exact target, accepting process run,
and durable disposition; the durable receipt says only
`accepted_for_reevaluation`, while the existing controller traces continue to
own all later blocked, deferred, execution, publication, and merge outcomes.
The real socket and persistence projection are exercised by `bash
scripts/test.sh tests/test_worker_management_bridge.py -k reevaluation`.

Management journal operation IDs, phases, targets, and safe categories use the existing Loguru sinks without changing worker command/trace lifecycle events. Its separate contract is documented in [`client-features/management-operation-journal.md`](client-features/management-operation-journal.md).

Multiple beta Supervisors are managed by exact target ID, each with its own
signed bridge, lock, journal operation lane and unavailable status. Authenticated
MCP responses retain the target ID alongside instance/channel/repository for
successful and failed target observations and retained operations. Existing
worker Issue/PR traces already carry repository and invocation identities, so
this management-only change adds no worker processing origin, structured trace
schema, dashboard rendering branch or aggregate. The dashboard must continue
to show each repository's worker history independently rather than coalescing
entries with `channel=beta`. Run `bash scripts/test.sh
tests/test_management_worker_lifecycle.py -k two_beta_targets` for production
MCP dispatch and isolation, and `bash scripts/test.sh
tests/test_worker_network_integration.py` on the Supervisor Integration Tests
runner for three independently authenticated private bridges, peer failure
isolation and durable Supervisor operation readback across manager restart.
Registry validation and journal fencing are checked by
`tests/test_management_worker_registry.py`.

Current containment prerequisite observation is observability-neutral: the
read-only `containment_observation` CLI produces local unavailable JSON without
operation admission/dispatch, worker effects, recovery outcomes or Issue/PR trace
events. It has no successful containment profile yet. The independent-process
refusal/readback regressions run with `bash scripts/test.sh --ci-tests-only
tests/test_management_containment_observation.py -m 'not supervisor_integration'`;
they do not substitute for root/Docker/controller containment acceptance. The v3
report additionally inventories every Docker container and its configured restart
route. Its real Docker separate-consumer regression is a required node in the
Supervisor isolated-containers profile; current inventory agreement remains local
diagnostic evidence without granting closure, admission or recovery success.
The v3 process facts and standalone `proc_observation` reader remain local,
non-authorizing diagnostics: neither emits operation/worker/recovery trace events
nor adds a dashboard processing origin. Run their real process and OS fixture
regressions with `.venv/bin/python -m pytest tests/test_management_proc_observation.py`;
the disposable listener case requires authorized OS bind permission. See
[`management-current-containment-observation.md`](client-features/management-current-containment-observation.md)
for the missing authorities and remaining acceptance scenarios. Any later
integration into recovery issuance must assess its own production trace-to-view
contract.

Local management recovery uses a private Supervisor mailbox rather than the
management operation journal or worker Issue/PR trace lifecycle. The owning
Supervisor logs the bounded request ID and transition status; the complete local
status is read with `management recovery-status`. The real-CLI scenarios in
`tests/test_management_recovery_integration.py` verify these outcomes and their
process effects. This path does not introduce a dashboard-owned event schema.

When the Supervisor cannot observe its own process start token, it logs that
its lifetime is unavailable and holds physical effects until a valid observation
returns. It retains its owner fence and existing child without reporting a new
process identity. The real-process bootstrap test verifies this hold and resume.

Management self-update adds a fixed authenticated MCP origin to that same journal
and dispatcher. Admission and durable Supervisor handoff log the operation ID and
exact source SHA; reconnect-proof failures log only a safe category. Its protected
readback joins the original journal to process receipts rather than creating a
worker execution or dashboard outcome. No worker trace schema or dashboard
renderer changes are required because worker admission, provider execution, and
beta/release state remain untouched. The production origin, actual replacement,
reconnect, and bounded recovery are verified by `bash scripts/test.sh
tests/test_management_self_update_integration.py
tests/test_management_self_update_failures.py
tests/test_management_self_update_supervisor.py`. Operator-visible states and
recovery instructions are documented in
[`client-features/management-mcp-self-update.md`](client-features/management-mcp-self-update.md).

Authenticated worker source deployment and process-control operations add separate
SQLite lifecycle snapshots and Supervisor readback evidence. These remain
management diagnostics queried through MCP, not a dashboard-owned Issue/PR
processing origin, provider routing decision, trace stage or renderer outcome.
The ordinary worker trace producers and dashboards are unchanged; the focused
authenticated test in `tests/test_management_worker_lifecycle.py` checks that
the management operation reports source selection, stop, new-worker and
recovery outcomes independently of Issue/PR completion.

Local CI base-update diagnostics retain the durable `Update Base` stage and its
`details.result` key while making the result value truthful to the typed repair
consumer. Values now distinguish `pushed`, `up_to_date`, `delegated`, `deferred`,
`refused`, `quality_refused`, `failed`, and `applied_unconfirmed` (as well as the
existing policy `skipped`); only a synchronized applied result with a known head
uses `pushed`. The display description follows that value and does not grant CI,
review, publication, or merge authority. Run `bash scripts/test.sh
tests/test_local_ci_repair_execution.py -k base_update` for the production
consumer classifications and trace-recorder fault isolation.

Current-head ordinary test-oracle-gap completion adds a bounded reviewer round
inside the existing adversarial-validation invocation. It does not introduce a
new processing origin, structured trace schema, durable resume path, or dashboard
outcome: the final result continues through the existing `Adversarial Validation
Result` trace and reviewer-session checkpoint, while failures are visible as the
ordinary BLOCKED diagnostic `test_oracle_gap_completion_failed`. The focused
production regression is
`tests/test_adversarial_test_oracle_gaps.py::test_current_gap_closure_persists_while_historical_gap_blocks_new_head`;
run it with
`bash scripts/test.sh tests/test_adversarial_test_oracle_gaps.py -k current_gap_closure_persists_while_historical_gap_blocks_new_head`.

Ordinary repairs proceed while independently addressed accepted findings await
lifecycle closure. Production emits the existing `pr.repair-delegation` stage
with `review_disposition=CORRECTIVE_HANDOFF` for confirmed delivery; pending
closure alone emits a reconciliation wait and never review/merge completion.
The durable pending-closure source list keeps replay scoped to actionable roots.
No event schema or renderer changes are required. Run `bash scripts/test.sh
tests/test_effective_review_decision.py tests/test_effective_decision_application.py
tests/test_effective_decision_pr_flow.py tests/test_dashboard_observability.py`.
`test_new_violation_is_handed_off_once_while_accepted_correction_awaits_closure`
drives the real validator, effective decision, authenticated publication and
local/cloud repair boundaries, asserts the production handoff event, and checks
same-head replay without another reviewer or delivery. Its companion
`test_missing_closure_assessment_waits_at_the_same_head_without_repeating_validation`
checks deferred closure recovery and explicit-force eligibility.

The same repair disposition applies when a historical native thread has already
been resolved but its accepted Strong obligation still lacks current adjudication.
`test_resolved_historical_root_does_not_suppress_current_correction_or_repeat_reviews`
drives that transition with complete, missing and malformed closure assessments,
for Codex Cloud and local routes, while reconstructing durable stores between
polls. It checks the emitted repair-delegation facts and one reviewer, one native
review, one new root and one corrective request; local allowance state remains
identical after the first admission. Historical closure and reconciliation source
lists remain separate from the dispatched correction identities.
`test_same_boundary_historical_owner_never_enters_current_canonical_repair_bundle`
checks that the actual persisted repair bundle selects only the current owner
even when the historical owner shares the exact file boundary. No APPROVE or
merge-completion event is permitted by this handoff.

Normalized corrective evidence now survives independently of the optional
closure extension in the existing effective-decision record. The interruption,
legacy-envelope recovery and receipt-loss regressions in
`tests/test_effective_decision_pr_flow.py` exercise the actual shared coordinator,
authenticated publisher and original provider boundary. Saved evidence emits the
existing `adversarial-feedback-replay` effect with
`additional_model_execution=false`; a legacy record without reusable evidence
may admit one bounded recovery review and then uses the normal retained path.
Route, quota, allowance and uncertain-delivery cases remain `CORRECTION_WAITING`,
unavailable decision persistence remains `OPERATIONAL_FAILURE`, and retained
historical adjudication without actionable evidence remains `RECONCILIATION_WAIT`.
Semantic retry novelty excludes identical observation and publication bookkeeping;
the ledger revision still fences concurrent writes and approval. These changes
reuse the same trace schema and dashboard renderer. The bounded command above
includes the new recovery and effect-count regressions.
`test_genuinely_ambiguous_association_spends_one_focused_attempt_per_evidence_revision`
keeps fresh admission observable after a relevant association is repaired, while
`test_transient_target_outage_retains_the_assessment_and_resumes_without_a_model_call`
resumes the owning lifecycle's retained closure without another reviewer.

`test_saved_blocked_violation_recovers_to_repair_before_force_can_start_validation`
exercises historical BLOCKED recovery with local/cloud origins and automatic/
forced admission while the producing attempt remains applicable. The separate
`test_superseded_saved_correction_cannot_dispatch_older_evidence` refuses replay
after a newer registered attempt, including a failed unpublished attempt. It uses the
existing repair-delegation stage with `effect=adversarial-feedback-replay`,
`source_attempt_sequence` and `additional_model_execution=false`. No new event
schema or renderer is required: delivery uses the existing handoff/wait facts;
reusing evidence cannot render closure or merge completion.

Independently evidenced ordinary corrections also retain the existing handoff
trace when unrelated requirements remain unverified. The full coverage stays
visible and never becomes approval or merge clearance. The regression
`tests/test_effective_decision_pr_flow.py::test_unverified_coverage_does_not_strand_saved_independent_test_correction`
drives both saved-review entry routes after reconstruction of a historical
BLOCKED decision with a spent reconciliation revision. It asserts exactly one
provider handoff, unchanged coverage, `effect=adversarial-feedback-replay`, and
`additional_model_execution=false`, with no new reviewer, publication, closure,
or approval. Run `bash scripts/test.sh tests/test_effective_review_decision.py
tests/test_effective_decision_pr_flow.py -k 'independent or unverified'`.
No event schema, processing origin, persisted format, or renderer change is
needed; existing handoff and wait facts describe the actual effect.

Capacity-refill exception containment adds the engine-status `refill_faults`
collection; no execution-trace stage, provider route, durable-resumption record,
or dashboard event schema changes. The collection reports repository, actual
Issue when known, phase, exception class, disposition, and retry eligibility.
`tests/test_capacity_refill.py` exercises production status projection, target
isolation, continued independent dispatch, and clearing only after a validated
slot-store observation. Pending-work retention failures are projected as
repository-scoped `pending_work_persistence` intervention faults, while nested
child failures preserve the innermost child target. Existing generic status consumers remain compatible
because the field is additive; an unexpected refill fault is also emitted via
the configured loguru ERROR sinks rather than represented as a successful trace.
The production regressions also cover entry/per-candidate/post-dispatch capacity
reads, refill-enumeration timed deferrals, unreadable pending-work enumeration,
and pending-handler suppression before strict refresh. These use the same status
schema and existing pending-work trace behavior; no new dashboard event is added.

For a separately published correction, the worker includes
`external_correction_request_id` in the scoped `pr.repair-delegation` facts.
The generic detail table displays the operator request alongside the generation
and examined head. Binding alone emits no verification success.
Run `bash scripts/test.sh tests/test_external_correction.py::test_cli_and_pending_worker`
to exercise the operator command, published diagnostic retry, worker and mounted view.

Explicit retries of completed failed local verification keep the existing
`pr.repair-delegation` / `effect=local-validation-scoped` stage, generation and
examined head. The `explicit_retry_requested` fact distinguishes the operator
request; outcome, unverified count and concrete reasons still describe the
actual verification. The native report includes its retry number and prior
reports remain durable history. No stage, outcome enum or renderer changes.
Run `bash scripts/test.sh tests/test_local_review_validation.py
tests/test_dashboard_observability.py` for retained failure, atomic single-owner
retry, forbidden live/unconfirmed/partial retries and production trace routing.

Ordinary demonstrated requirement violations now retain `NEEDS_FIX` instead of
being mislabeled as missing coverage. The existing effective-decision consumer
emits the ordinary correction handoff and repair-delegation stages; unresolved
evidence still emits reconciliation waits, and neither outcome implies merge.
No processing origin, provider route, durable format, event schema, or renderer
changes. Run `bash scripts/test.sh tests/test_effective_review_decision.py
tests/test_effective_decision_application.py tests/test_dashboard_observability.py`.
The decision regression binds a nested read-only Grid violation to its exact
requirement and checks non-approving repair, while unmatched and unverified
coverage continues to block. The dashboard review-history contract retains the
distinction between correction handoff, confirmed publication, and approval.
Reworded actionable feedback retains exact independently upheld native roots
before the same repair handoff; its trace still reports execution or waiting
from the actual local repair outcome. Run `bash scripts/test.sh
tests/test_local_review_repair.py` for fresh, saved, and reworded root matching
with unrelated threads excluded. This changes no event fields or dashboard view.

Ordinary Controller-App merge credential selection (issue #3078) is
observability-neutral: only the requested mutation permission changes to
`contents:write`. Processing origins, admission, durable resumption, sender
bindings and event schemas are unchanged. `pr.merge-delivery` still reports
`COMPLETED` only for a correlated receipt; uncertain delivery retains its
existing `DEFERRED` result. Missing grants use the existing failed merge path,
without a completion or Issue settlement. No dashboard renderer change is
needed. Run `bash scripts/test.sh tests/test_controller_merge_permissions.py
tests/test_merge_operation_adapter.py` for exact-head send/receipt, missing-grant,
historical refusal and matching/mismatched read-only reconciliation coverage.

Merge-operation resumption now refuses foreign repositories before opening a
trace. Accepted resumptions retain the stored operation repository in the
`merge-operation-resumption` execution, strict GitHub refresh and normal candidate
handoff. Escaping refresh errors remain `FAILED`; handled GitHub request errors
remain `DEFERRED`. Neither retry pacing nor a 404 produces merge completion.
For confirmed merges with pending linked Issues, the same execution records
`pr.merge-operation-resume-refresh` as `DEFERRED` while closure remains uncertain
or `COMPLETED` when settled. This describes closure recovery only. Run
`bash scripts/test.sh tests/test_controller_merge_permissions.py::test_worker_recovers_only_journaled_closure_after_restart`.
No event schema or renderer change is needed. Run
`bash scripts/test.sh tests/test_merge_operation_resumption_isolation.py tests/test_dashboard_observability.py`.
The shared-store collision test checks retained repository attribution through the
real handler and collector; the parametrized failure test checks failure/deferred
outcomes and durable pacing across repeated due checks and scheduler reconstruction.
`test_run_loop_consumes_failure_self_wake_without_retrying_before_deadline`
starts the actual scheduler loop and observes its callback's completion wake
causing a second dispatch pass without another attempt. Explicit wakes before
the fake-clock deadline also leave the attempt count unchanged; a wake at the
deadline permits exactly one next attempt. Queue barriers and bounded waits
observe the loop without sleeping through retry intervals. The operation retains
a confirmed approval receipt and a prior merge-throttle observation throughout.
The existing `test_merge_operation_resumption_reaches_detail_view_as_superseded`
continues to cover the production changed-head exit through the mounted detail view.

Unfinished authenticated adversarial threads after a saved current-head PASS
reach independent closure instead of another implementation repair. Production
emits `pr.review-thread-gate` with `DEFERRED`, the examined head, and reason
`saved PASS requires independent thread closure`. The existing dashboard stage
projection shows pending validation rather than an accepted repair handoff;
PASS itself does not prove that the remaining GitHub thread was resolved.
Run `bash scripts/test.sh tests/test_adversarial_validation_pr_flow.py
-k unresolved_adversarial_finding_revalidates_new_head_or_saved_pass` for the
production admission and trace regression, including the review-limit boundary
and preservation of the post-Codex recheck input. No stage or outcome enum is added.

Ambiguous review scopes now retain an independent split owner rather than failing
publication before repair. After durable admission, production emits the existing
`pr.adversarial-validation` stage with `phase=reconciliation-split`,
`outcome=completed`, and `reason` identifying the split and prior owners. This
completion describes the ledger operation only: the existing review-audit effect
still requires authenticated native publication confirmation, and later verdict,
repair, and merge stages retain their meanings. No outcome enum or event-schema
change is needed. Run `bash scripts/test.sh tests/test_pr_finding_reconciliation.py
tests/test_dashboard_observability.py tests/test_pr_adversarial_review_audit.py`.
`test_historical_multi_owner_root_splits_and_replays` drives production splitting,
checks the execution-scoped event, preserves all original owners, and verifies
restart-stable routing with root 4176063590. The ambiguous-owner cases of
`test_publication_confirms_one_root_per_blocker` exercise actual publication intent
confirmation after a fresh split. Dashboard review history documents that the
split event and confirmed publication effect remain separate.
`test_ambiguous_review_split_reaches_mounted_detail` verifies that the production
split event is visible in the mounted detail view while the execution remains
blocked for unresolved defects; splitting alone never renders a merge success.

Local conflict repair retains the existing remediation stage and schema.
Normal local conflict remediation now stops at durable admission before any
controller checkout, while execution-time authority revocation remains visible
through the existing deferred local-job and remediation events; no event schema
or dashboard view changes are required.
Typed CI/conflict repair dispatch is observability-neutral: it wraps the same
production effect owners and preserves the existing `pr.repair-delegation` and
`pr.mergeability-remediation` stages, outcomes, and detail keys. No processing
origin, dashboard projection, structured event schema, or runnable production-
to-view probe changes; `tests/test_pr_repair_dispatch.py` verifies that typed
refusal and deferral evidence is not promoted to acceptance.
`pr.mergeability-remediation` reports `COMPLETED` with `result=success` only
after the local resolver confirms its push; a failed repair (including retained
markers) reports `FAILED` with `result=failed`, rather than an invented degrading
merge verdict. No new dashboard projection or provider-handoff outcome is added.
Run `bash scripts/test.sh tests/test_local_conflict_workspace.py
tests/test_conflict_resolver.py tests/test_cloud_conflict_delegation.py`.
`test_local_conflict_repair_emits_confirmed_remediation_outcome` drives production
remediation for both outcomes and verifies the execution-scoped stage and facts.

Per-item runtime owner-lock acquisition timeouts now return retryable `DEFERRED`
results through the unified dispatch boundary. They emit
`issue.implementation-admission` or `pr.implementation-admission` with the failure
reason and preserve the affected item's execution identity. The existing generic
detail projection shows both admission and execution as deferred, without a new
outcome enum or trace schema. Run
`bash scripts/test.sh tests/test_dashboard_observability.py -k owner_lock_timeout`
for real-lock contention, mounted-view evidence, and successful admission after
release. `bash scripts/test.sh tests/test_capacity_refill.py` verifies that a
per-item ownership failure leaves refill pending and does not stop later
candidates in the same pass.

Ordinary adversarial publication now keeps distinct correction scopes under
distinct blocker IDs and combines equivalent same-batch observations into one
root. This preserves the existing `pr.adversarial-validation` stage and the
review-audit publication/reconciliation effect schema: only confirmed native
roots produce a confirmed publication, while incomplete associations retain the
existing failure path. No processing origin, provider route, resumption path,
trace field, or dashboard projection changes. The native semantic report still
retains every finding independently of attached-thread counts. Run
`bash scripts/test.sh tests/test_pr_finding_reconciliation.py tests/test_github_app_reviewer.py
tests/test_pr_adversarial_review_audit.py tests/test_adversarial_validation_pr_flow.py
tests/test_dashboard_reviews.py` to exercise root confirmation, retained
audit effects, production-stage consumption, and the existing history projection.

Invalid controller-reference bindings are rejected at validation as `ERROR` with
`diagnostic_category=correction_reference_invalid`, before independent closure or
actionable finding reconciliation. The existing native report retains a bounded
raw-answer preview; the existing publication effect can confirm
the diagnostic `COMMENT` without asserting repair or closure. This changes no
trace fields or dashboard projection. Run
`bash scripts/test.sh tests/test_effective_decision_pr_flow.py::test_unknown_canonical_reference_publishes_diagnostic_without_closing_threads
tests/test_pr_finding_reconciliation.py -k 'unknown_canonical_reference or production_ordinary_prompt or first_ordinary_review'`
for the PR #5783 failure, withheld thread dispositions, successful diagnostic
publication, the production failure stage and dashboard review-history projection,
preserved blocker ownership, and a valid forced same-head retry. Run
`bash scripts/test.sh tests/test_pr_finding_reconciliation.py::test_invalid_reference_withholds_closure_and_dynamic_check_authority`
for unknown and duplicated IDs withholding lifecycle closure and dynamic checks.

`test_publication_confirms_one_root_per_blocker` verifies both distinct-defect
publication and equivalent-observation consolidation without a pending intent.
`tests/test_pr_finding_reconciliation.py::test_two_tier_historical_roots_preserve_distinct_retained_owners`
replays the PR #2417 two-tier comment format through the real ledger and verifies
that distinct scopes do not create a false publication ambiguity. Historical
scope parsing changes no trace schema: contradictory explicit identities reach the
existing `pr.adversarial-validation` publication failure, and confirmed publication
continues through the existing audit effect and dashboard history projection.
`tests/test_github_app_reviewer.py::test_recovers_retained_review_with_missing_list_anchors`
drives the same durable confirmation boundary when GitHub omits list anchors:
an authenticated individual receipt confirms the original roots; mismatched
identity, body, anchor, author, or unavailable receipt keeps the operation pending.
The production stage and audit effect continue consuming the existing recovery
result; this adds no trace fields, outcomes, provider routes, or dashboard schema.
Cloud merge-conflict receipt recovery retains the existing
`pr.mergeability-remediation` stage and schema. A recovered accepted receipt or
a newly confirmed send reaches `ACCEPTED_HANDOFF`; a busy delivery lock, legacy
pending reservation, or indeterminate provider receipt reaches `DEFERRED` with
`result=unconfirmed`. No pending reservation is acceptance evidence. The runnable
receipt and concurrent-sender regressions live in
`tests/test_cloud_conflict_delegation.py`, including
`test_reconciled_conflict_delivery_emits_truthful_remediation_stage` which drives
the production remediation and reads the execution-scoped stage outcome for
all three provider delivery states. The cross-instance production fence
regression is
`tests/test_codex_work_fence.py::test_followup_fence_reenters_engine_owner_lock_with_fresh_repository`.

Issues #2077 and #2078 add `IssueDispatchGuard` and its provider-neutral ranked
candidate boundary. The guard introduces no new processing origin,
execution-trace stage, structured event field, or dashboard projection: its
machine-readable `DispatchResult` and SQLite claim are admission authority, while
the actual adapters retain the existing `issue.dispatch.selection` and
provider-specific dispatch stages documented below. `tests/test_issue_dispatch.py`
drives reservation, mixed local/remote ordering, fallback refusal, restart,
legacy CloudRun/`cloud.csv`, conflict, and persistence-failure boundaries. The
ordinary engine stores this result on `CandidateProcessingResult` without a new
dashboard schema; existing route and provider-stage emissions remain authoritative.
Issue #2079 changes candidate admission to the unified repository-scoped
`[backend]` groups but does not change the trace schema: the selected resolved
type still determines `issue.dispatch.selection`'s `candidate_pool`, and the
structured dispatch outcome remains the source of no-start diagnostics. The
ordinary route now emits `issue.dispatch-route` with `route=ordinary` instead
of deriving `cloud` or `local` from the legacy global mode switch; the selected
adapter remains visible in the subsequent selection event. The
mixed-pool production-to-view regression is exercised by
`tests/test_dashboard_observability.py`; configuration and group-order coverage
lives in `tests/test_unified_ordinary_backend_selector.py`.
Run `bash scripts/test.sh tests/test_issue_dispatch.py tests/test_cloud_backend.py`
for this admission contract; the existing dashboard suites remain the
production-to-view oracle for adapter trace emissions.

For an Issue with an explicit target, `issue.dispatch.selection` shows the
bound branch in `implementation_branch`. A text-only Claude Routine request
or a Codex Cloud target that disappears during final admission produces
`issue.dispatch.claude-routine` or `issue.dispatch.codex-cloud` with
`DEFERRED` and the refusal reason. The mounted Issue detail shows the
provider's deferred stage. Neither case emits an accepted task. Accepted
receipt reconciliation retains the original owner and has no new trace
schema or provider-send stage.
Run `bash scripts/test.sh --ci-tests-only tests/test_cloud_issue_destination.py`
to check both mounted detail views, CLI and HTTP effects, and restart recovery.

Issue #3205 reuses the ordinary synchronous job route for `codex-exec-cloud`.
The model runs remotely while the controller waits for the CLI, so
`issue.dispatch.selection` reports `candidate_pool=local` and the selected
alias alongside `backend_type=codex-exec-cloud`. Durable acceptance uses
`issue.dispatch.local-job`. The existing `llm.local-execution` events show
the alias, invocation and phase in the mounted detail view. The legacy
`codex-cloud` branch keeps its asynchronous stages. Run
`bash scripts/test.sh tests/test_codex_exec_cloud_routing.py tests/test_dashboard_observability.py::test_local_llm_dispatch_reaches_mounted_detail_before_return`
to exercise the dispatch and detail-view boundaries.

For #3438 a fresh difficult Issue keeps `issue.dispatch-route` with
`route=high-score-cloud`. When the selected alias resolves to
`codex-exec-cloud`, the same selection and local-job events above link it
to the supervised job. A pre-selection rejection produces no job. Check
the invocation's durable start receipt separately for a thread identity.
Other supported synchronous candidates use the same local-job event.
The startup Cloud indicator follows the enabled ordinary pool independently
of this route. Run `bash scripts/test.sh --ci-tests-only tests/test_ordinary_cloud_read_deferral.py::test_registered_hosted_adapter tests/test_ordinary_cloud_read_deferral.py::test_difficult_cloud_entry tests/test_ordinary_cloud_read_deferral.py::test_difficult_configured_pool tests/test_unified_ordinary_backend_selector.py::test_cloud_mode_uses_effective_ordinary_pool`.

For #3266 the existing explicit retry path emits `issue.dispatch.local-job`
with the new job ID, `cloud_predecessor` and `hosted_check_pending`. Only
the ordinary finalizer reports PR publication. The CLI start, native turn
and staging ref do not establish hosted verification. Operator text and
native messages stay out of dashboard facts. Missing hosted proof follows
the existing ordinary product review wait. A deferred PASS can collect the
missing named job during `validation-result-resumed`. The CI observation uses
the existing CI stage and the original review attempt remains authoritative.
Run `bash scripts/test.sh --ci-tests-only tests/test_deferred_pr_validation.py::test_resume_named_hosted`.
The dispatch flag remains a
historical handoff fact. The merge decision rechecks the durable proof.
Run `bash scripts/test.sh --ci-tests-only tests/test_specification_product_verification.py::test_hosted_followup_requires_current_native_job`.
Exercise the dispatch with
`bash scripts/test.sh --ci-tests-only tests/test_cloud_issue_followup.py tests/test_codex_exec_cloud_push.py::test_issue_test_only_push_reaches_controller_publication tests/test_dashboard_observability.py::test_local_llm_dispatch_reaches_mounted_detail_before_return`.

Managed Git delivery stays inside the same supervised CLI invocation. A fresh
managed Issue checks the Cloud-provided checkout before edits and uses the
existing refusal outcome if setup fails. Same-thread Issue follow-ups and PR
corrections use scratch setup. The admission-time transport
choice is stored on the job and does not change the selected backend.
A staging push has no publication or review outcome of its own. For an
Issue, proof that the fetched source still descends from the pinned base
and joint readback of the fetched tips run inside this same invocation.
Failure stops handoff before backend success. Receipt,
remote and tree checks finish before backend success, so the existing
`llm.local-execution` outcome and mounted detail projection remain valid
without a new event or schema. Run
`bash scripts/test.sh --ci-tests-only tests/test_codex_exec_cloud_push.py tests/test_pr_correction_job.py`
to check delivery refusal, failed CLI exits and the separate correction
publication gate. The rendered checkout preflight and the absence of staging
and publication on refusal are exercised by
`bash scripts/test.sh --ci-tests-only tests/test_codex_exec_cloud_push.py::test_issue_checkout_after_dispatch`.

Issue #2285 refines that same admission gate: an issue-level `cloud.csv`
binding with no matching CloudRun for the requesting attempt is now first
resolved against every other attempt's durable `REMOTE_ACCEPTED` handoff
before it is classified as attempt-unassociated. A uniquely attributed
other-attempt match no longer defers the requesting attempt, so
`issue.dispatch.selection`/`issue.dispatch-route` now fire for candidates that
a stale other-attempt binding previously blocked; this is observability-neutral
for the event schema itself, since it introduces no new `DispatchOutcome`
value, processing origin, or structured event field — only an existing
`DEFERRED`-vs-admitted admission decision moves in cases that are now provably
unambiguous. `tests/test_issue_dispatch.py` covers the classifier (unique
other-attempt attribution, still-suppressing current-attempt claims, ambiguous
multi-attempt and backend-conflicting bindings, and restart durability);
`tests/test_unified_ordinary_backend_selector.py::test_ordinary_dispatch_reaches_candidate_when_binding_is_attributed_to_another_attempt`
drives the same fix through `_dispatch_issue_candidates`, the real production
ordinary-dispatch boundary.


Issue #2002 mounts the read-only repository dependency-rescan projection at
`/dashboard/jobs/dependency-rescan`. It consumes only the shared
`RepoJobTraceCollector` snapshot produced by the real webhook/durable-worker
path covered in `tests/test_dependency_rescan_repo_job_trace.py`; it does not
derive stages or counts from dashboard queue rows or Issue results. The view
keeps pre-execution intake/pending evidence separate, follows attempts by start
sequence, pins exact execution identity, reports retention and stale-read
uncertainty, and links recorded local targets back to normal Issue details.
`tests/test_dashboard_repo_jobs.py` covers projection semantics, mounted routing,
the exact legacy alias, absent-count handling, and the negative completion
oracle. Run `bash scripts/test.sh tests/test_dashboard_repo_jobs.py
tests/test_dependency_rescan_repo_job_trace.py tests/test_repo_job_trace.py` for
the joined producer-to-page boundary. This is process-local diagnostic history,
not complete live dependency state or persistent cross-restart history.

Issue #1986 joins the existing Issue/decomposition and PR adversarial review
producers to the durable `/dashboard/reviews` and detail-page Review History
views. The projection reads `ReviewAuditStore` only: it introduces no GitHub or
provider polling, review dispatch, authorization write, or new trace event
schema. `tests/test_dashboard_reviews.py` verifies database-side exact filters,
captured decomposition membership, stable deep links, and distinct requested
versus reported models; `tests/test_review_audit.py`,
`tests/test_issue_specification_decomposition_review_audit.py`, and
`tests/test_pr_adversarial_review_audit.py` remain the runnable producer and
retention coverage. The producer suites now also project their real emitted
READY/PASS/error/fallback/stale rows through the dashboard view model, while
`tests/test_dashboard_detail_scroll_stability.py` drives the mounted detail
page in headless Chromium and verifies that a newly retained review appears on
the timer without replacing the deep-linked report DOM. Run
`bash scripts/test.sh tests/test_dashboard_reviews.py
tests/test_review_audit.py tests/test_issue_specification_decomposition_review_audit.py
tests/test_pr_adversarial_review_audit.py` and, with Chromium installed,
`bash scripts/test.sh tests/test_dashboard_detail_scroll_stability.py`.
Review rows are historical evidence,
not approval, publication, implementation, or merge authorization.

A retryable managed Codex source Issue read at PR ingress emits
`pr.codex-origin-revalidation` with outcome `deferred` and facts `reason`,
`http_status` and `retry_not_before`. The trace shows the requested retry
deadline. The durable invalidation can retain a later existing deadline.
The dashboard detail evidence renders this stage through the generic evidence
rows. The production worker and rendering regression is
`tests/test_managed_codex_app_pr_attribution.py::test_durable_worker_revalidates_managed_codex_source`.
The worker regression covers raw native Issue 429 and classified primary and
secondary 403 throttle responses through the production HTTP governor, plus
plain 403 and 401 controls. It checks the HTTP status and retry deadline
rendered in dashboard detail evidence, then resumes the same PR with current
source authority.
The same file's `test_native_worker_revalidation_without_retired_history`
drives the strict native Issue reader, governor, real author allowlist and durable
worker on a fresh installation. Temporary reads
emit the same deferred status/deadline facts, with no acknowledgement until
recovery. It preserves the plain 401/403, and conflicting/unaccepted launch controls.
The same file's `test_second_processor_source_read_retains_durable_pr_wake`
covers a 503 after healthy ingress. It checks that the processor preserves the
diagnostic and deadline through the worker's durable deferral before projection,
empty-diff closure, and label handling.

Issues #2101 and #2210 add the read-only `STRONG_AUDIT` and `ORDINARY_CLOSURE`
reviewer execution boundary consumed by the existing two-tier lifecycle. Production
PR reentry emits the existing stage/result schema as `pr.strong-audit` or
`pr.ordinary-closure`; ordinary-closure facts include phase/backend, target head and
base, contract/policy identities, finding revision and IDs, and the accepted or
deferred reason. No new dashboard projection is needed because these events use the
existing PR stage timeline, while accepted closure remains distinct from publication
or merge confirmation. Durable retry wakes reuse those stage identities and facts;
their invalidation deadline is scheduling state, not a new dashboard event schema.
Issue #2407 removes the closure-only reviewer invocation: the existing
`pr.ordinary-closure` stage is now recorded when the retained assessment of the
one ordinary attempt is applied (or deferred), and gains the facts
`evidence_status`, `source_attempt_id`, `source_attempt_sequence`,
`additional_model_execution` (always `false`), `renewed_strong_required`,
`closure_published` and `publication_reason`, so a closure publication that
consumed an existing ordinary attempt is distinguishable from model execution.
Retained evidence waiting on an unavailable observation is a deferred
`pr.ordinary-closure` event with `evidence_status: UNAVAILABLE`. No new origin,
admission gate or dashboard projection is added; production-to-view coverage is
`tests/test_single_review_ordinary_closure_flow.py` and
`tests/test_effective_decision_pr_flow.py`.

For #3244, `tests/test_single_review_ordinary_closure_flow.py::test_terminal_error_then_verified_pass_resumes_accepted_publication`
drives `_handle_pr_merge` after reopening the stores. It checks the existing
`pr.two-tier-review-effect` confirmation against the actual closure POST,
original source, acknowledgement, reviewer count and merge entry. A failed
transport leaves the effect pending. Historical ERROR remains in the attempt
registry. The timeline continues to report the original publication and its
outcome through the existing reason field. The companion regression
`test_historical_error_pass_requires_original_native_evidence` covers the
same effect after observing pre-upgrade attempts and native receipts.
`test_mixed_legacy_pair_followed_by_current_approval` covers later approvals
and concurrent starts. `test_recovered_closure_reconciles_lost_response_once_across_restart`
checks that an uncertain effect becomes confirmed with the same operation
and native receipt before the independent CI gate permits merge.

Issue #2678 also checks the producing discussion at the ordinary closure target
observer before cycle acceptance and during retained-source recovery. Its
`pr.ordinary-closure` DEFERRED reason includes `discussion-freshness` for a
complete mismatch; unavailable discussion remains non-authorizing. The existing
review-thread gate and later ordinary validation retain their normal identities.
No new event schema or dashboard projection is introduced. Runnable production
regressions in `tests/test_single_review_ordinary_closure_flow.py` include
`test_production_collection_revalidates_discussion_changed_during_review`,
`test_changed_discussion_after_retention_never_certifies_during_recovery`,
`test_resolved_accepted_source_rechecks_discussion_before_reuse`, and
`test_incomplete_discussion_cannot_certify_the_producing_ordinary_result`.
These inspect cycle acceptance/publication, actual next validator discussion and
resolve/merge effects, including valid receipt-only updates and incomplete reads.

The ordinary-only path uses the same existing saved-review wait and independent
validation events after reconstructing its non-authorizing discussion checkpoint.
It adds no event schema or projection: the next ordinary attempt is visible in
the existing review history, while an incomplete read admits no attempt. Runnable
`tests/test_ordinary_discussion_revalidation.py` covers same/changed heads, external
resolution, reconstruction, incomplete reads and receipt-only deduplication.
`test_two_accepted_ordinary_sources_survive_selected_invalidation` additionally
passes two independently accepted roots through actual production revalidation,
including simultaneous and successive edits and both conclusive dispositions.
Canonical revocation uses the existing ledger history and the next attempt uses
existing ordinary validation events; no new event schema or projection is added.

Stale base/contract/policy recovery after ordinary convergence emits
`pr.strong-audit` with the current `head`, `base`, `reason`,
`publication_reason`, and `renewed_strong_required=true`. COMPLETED means only
the renewed audit was accepted and published; retained findings still require
independent closure and merge has its own confirmation event. Unavailable
execution is DEFERRED. The existing stage timeline displays these facts without
a new schema. Runnable coverage is
`tests/test_single_review_ordinary_closure_flow.py::test_base_advanced_before_review_renews_audit_without_erasing_findings`
and `tests/test_pr_review_cycle.py::test_renewed_strong_pass_preserves_open_findings_until_exact_closure`.
`tests/test_single_review_ordinary_closure_flow.py::test_renewed_pass_at_repair_head_closes_retained_findings_without_another_repair`
verifies that this PASS does not emit another corrective handoff and only reaches
merge after independent exact closure.

After a renewed Strong audit experiments with source, its review can report
demonstrated findings about the original revision. The controller checks the
current head, base, contract and policy before accepting them. A passing result
from a modified tree cannot clear retained findings. The existing
`pr.strong-audit` event records the reason and whether the *review* was
published. The PR branch keeps its admitted commit. Real-Git coverage includes
`tests/test_editable_pr_review_flow.py::test_renewed_strong_experiment_keeps_original_head_and_open_finding`
and `tests/test_editable_pr_review_flow.py::test_renewed_strong_experiment_rejects_changed_target`.

Automatic local reviewer selection uses the existing interaction mode to report
fresh execution when the manager does not retain the original private workspace;
the durable finding bundle remains supplied. The production prompt-selection
regression is `tests/test_adversarial_validator.py::TestRunAdversarialValidation::test_local_rereview_starts_fresh_when_private_workspace_was_released`
(all six local adapter types). No event schema or dashboard projection changes;
an explicit continuation refusal remains a failed interaction.

Dynamic-check target corrections and result follow-ups now make this same
transport selection before entry. A local backend whose previous private root
was released emits a new `llm.local-execution` with invocation mode `fresh` and
keeps the existing PR execution identity. Cloud or retained-local continuations
keep their existing mode; a rejected explicit continuation never falls back to
fresh execution. The validation-attempt prompt fingerprint and manifest describe
the actual complete fresh-call prompt. Review results and thread dispositions
use the existing stage timeline. Run
`bash scripts/test.sh tests/test_adversarial_dynamic_followup.py` for the real
manager's released-workspace recovery, both target-correction paths, exact prompt
fingerprints, refusal without fallback, and source-edit rejection. These checks
cover the changed producer boundary; existing local-execution mounted-view
coverage remains authoritative for rendering those unchanged events.
The parametrized `test_unbounded_scope_requires_a_renewed_strong_audit_and_never_authorizes_merge`
in `tests/test_single_review_ordinary_closure_flow.py` also covers a complete
EXPANDED/UNKNOWN assessment carrying INCONCLUSIVE: production emits
`evidence_status: ACCEPTED`, `renewed_strong_required: true`, and
`additional_model_execution: false`, while merge remains blocked. Run
`bash scripts/test.sh tests/test_single_review_ordinary_closure_flow.py`.
This reuses the existing stage and facts; no dashboard event schema or provider
route changes are needed.
`test_retained_nonbounded_convergence_recovers_a_closed_ledger_and_open_cycle_without_another_review`
in the same test module drives restart recovery of the cross-store disagreement
through PR processing and confirms convergence without a duplicate ordinary
review or merge.
Historical controller migration (issue #2875) keeps the existing processing
origins and stage schemas. Unavailable account/history evidence and incomplete
native PR conversation reads return the existing deferred/blocked repair results;
no `Cloud Review Repair` or `Cloud Task Adversarial Feedback` success is emitted
for an unconfirmed settlement. Accepted-but-unsettled feedback is retained in the
existing review-repair JSON as `observed_feedback`, allowing later reconciliation
without a second provider send. Closure failures retain the original reply and
rollback obligation, and use the existing `pr.review-thread-closure` unfinished
reason. The detail view already displays these action/stage reasons, so no renderer
or event-schema migration is required. Run `bash scripts/test.sh
tests/test_controller_feedback_history.py tests/test_review_thread_closure_receipt.py
tests/test_pr_review_effects.py` for native consumer recovery, post-acceptance
settlement refusal and duplicate-suppression evidence; the feedback tests assert
that the existing success traces are absent while authority is unavailable.
Verified Controller App account proof (issue #3026) retains the production
`pr.review-thread-gate` failure and `phase=stale-rollback-registry` reason when
canonical account evidence is rejected. Successful proof allows the existing
recovery to continue to the next ordinary check; it does not emit merge success.
No trace schema or detail renderer change is needed because the existing stage
and diagnostic fields already expose both outcomes. Run `bash scripts/test.sh
--ci-tests-only tests/test_review_thread_closure_receipt.py -k app_provider` for
the real provider/client/`_handle_pr_merge` chain with synthetic GitHub responses,
including an unchanged pending receipt on failed proof and recovery of that exact
reply after valid proof. These tests assert the production gate emission and
the closed effect boundary, without claiming live deployment verification.
At the native GitHub boundary, refused authority uses the existing `REFUSED` /
`DEFINITELY_NOT_SENT` request outcome with diagnostic
`controller_authority_refused`. The governor releases only that request's owned
reservation, using the existing `released` decision and `definitely_not_sent`
reason; it records no mutation completion or rate-budget consumption. Native
barrier and real single-slot governor regressions are
`tests/test_controller_authority_transport.py` and
`tests/test_github_authority_governor.py`. These preserve the same diagnostic
schema and dashboard projection.

Issue #2260 adds `pr.review-thread-closure` to the existing PR stage timeline.
Blocked events expose `confirmed_count`, `unfinished_count`, and an `unfinished`
array whose entries contain the exact thread ID, failed or unconfirmed phase,
reason, independent decision, durable-acceptance state, and GitHub-effect state.
This uses the existing stage/result detail projection; no dashboard renderer or
schema migration is required. Run `bash scripts/test.sh
tests/test_review_thread_validation.py tests/test_pr_blocker_closure.py
tests/test_adversarial_validation_pr_flow.py` for producer, wrapper, and production
consumer coverage.
Issue #2577 retains this event and its fields for the reusable closure reply.
If GitHub confirms resolution but the receipt's completion update cannot be
confirmed, production emits `pr.review-thread-closure` with `BLOCKED`,
`confirmed_count: 1`, `unfinished_count: 1`, and one unfinished entry carrying
`phase: marker-cleanup`, the publication failure reason, `decision: ADDRESSED`,
`acceptance_state: CONFIRMED` and `effect_state: CONFIRMED`. The two counts can
overlap because a confirmed native resolution still has unfinished cleanup.
The semantic PASS is retained, but this invocation cannot merge and emits no
`pr.merge-completion`. The existing timeline/detail projection already exposes
these fields and blocked outcomes, so no event schema or renderer change is
needed. The production-emission oracle is
`tests/test_adversarial_validation_pr_flow.py::test_real_thread_closure_reuses_reply_after_pr_publication_failure[receipt-cleanup-observability]`;
its `publication-retry` companion verifies real closure, review-publication
failure, reopening and retry through the same single comment identity. The
`publication-rollback-storage-loss` case combines failed publication, failed
local rollback writes and failed native reopening, then reconstructs the client
and empty registry. The retained `ROLLBACK_REQUIRED` receipt keeps processing
at the existing stale-rollback gate without further validation, publication or
merge until reopening succeeds. This recovery uses the same blocked outcome
and dashboard projection; it adds no event field or renderer state. Run these
cases with `bash scripts/test.sh
tests/test_adversarial_validation_pr_flow.py::test_real_thread_closure_reuses_reply_after_pr_publication_failure`.
Browser spec citations (`.spec.ts` and JavaScript/module variants) now satisfy the
test-evidence recognition step without requiring the words `test` or `oracle`.
`tests/test_pr_blocker_closure.py::test_oracle_closure_recognizes_cited_browser_spec`
and `test_oracle_closure_rejects_production_only_or_green_ci_evidence` cover this
distinction. Production still emits the same confirmed or independent-decision
closure outcomes; the timeline/detail projection and event fields are unchanged.
Canonical closure scope is now rendered from the PR ledger before reviewer
admission, using the resolver's exact alias association. The existing
`pr.review-thread-closure` BLOCKED facts remain authoritative when a fresh PASS
contains unmatched concern IDs: processing fails and stops before the strong or
final merge gates, with no `pr.merge-completion` emission or repair handoff.
`tests/test_single_review_ordinary_closure_flow.py::test_canonical_concern_ids_reach_ordinary_review_and_control_merge`
checks these producer facts, the exact reviewer input, successful resolution and
merge, and unchanged-head reuse without another reviewer. The same file's
`test_unavailable_canonical_closure_scope_does_not_start_a_reviewer` checks
fail-closed scope acquisition before model invocation. Run both with
`bash scripts/test.sh tests/test_single_review_ordinary_closure_flow.py`.
These corrections use the existing timeline/detail projection and review-wait
stage without introducing an event field, processing origin, or renderer change.
Run `bash scripts/test.sh tests/test_pr_review_execution.py
tests/test_pr_review_cycle.py tests/test_two_tier_pr_gate.py
tests/test_strong_audit_producer.py` for prompt,
portable-bundle, identity, disposition-completeness, cumulative-scope, durable
acceptance, renewed-audit coverage, and configured quota-strategy admission at
the production strong-audit origin. The quota-strategy correction changes only
whether the existing `pr.strong-audit` stage proceeds or records its existing
EXHAUSTED deferral; it adds no trace field, stage, schema, or dashboard renderer.
Surplus-reserve rechecks likewise reuse the durable deadline, waiting reason,
and existing `pr.strong-audit` DEFERRED projection. Explicit forced and due
automatic rechecks retain the superseded wait in cycle history. Existing stage
facts expose a redacted `superseded_waits` projection (prior reason, deadline,
recheck origin, and fresh observation) and `latest_outcome`; raw provider
payloads and credential-bearing state remain private.

Codex execution-safety errors now preserve up to 2,000 redacted characters of
the executor diagnostic. The existing `pr.strong-audit` DEFERRED reason and
durable waiting reason therefore expose preparation/termination failures without
adding a stage, event field, or renderer. Run `bash scripts/test.sh
tests/test_codex_client.py tests/test_strong_audit_producer.py` for diagnostic
preservation, redaction, bounding, and restart-persistent pending-state coverage.
Replacement remains withheld and no accepted strong result is fabricated.

Strong-audit evidence preparation verifies and, when absent, fetches the exact
reviewed base SHA. Preparation failures flow through the existing
`pr.strong-audit` DEFERRED reason and durable waiting reason, distinguishing base
fetch/verification, reviewed-diff, and tracked-path errors with exit codes and
bounded redacted Git diagnostics. Successful acquisition continues the existing
audit stage; origins, event fields, and dashboard projection remain unchanged.
Run `bash scripts/test.sh tests/test_strong_audit_producer.py` for the real shallow
checkout with an independently advanced missing base, caller-state preservation,
and restart-persistent failure diagnostics without reviewer invocation.
`tests/test_adversarial_validation_pr_flow.py::TestAdversarialValidationPRFlow::test_configured_strong_tier_blocks_real_merge_boundary_after_cached_ordinary_pass`
also verifies that unavailable-route and base-fetch diagnostics reach the
production `pr.strong-audit` DEFERRED event and mounted dashboard detail without
merging or invoking CI repair.

For #3473, fresh editable local Outliner reviews emit
`local.review-test-preparation` through the execution trace. The stage
records the exact head, invocation and tier, elapsed seconds, and either
dependency reuse or a redacted failure reason. For #3481, readiness
includes the standalone Outliner scripts test package when applicable. Reuse
means every required dependency tree was reattached. A completed stage
records readiness and supplies zero test results. On failure the provider stays
unlaunched and the existing nonpassing review path applies. PR Detail renders
the stage through its existing execution-trace projection.
Run `bash scripts/test.sh tests/test_review_test_workspace.py
tests/test_editable_pr_review_flow.py` for the preparation stage outcomes,
slot lifecycle, scripts dependency and lock checks, and ordinary/Strong
dispatch wiring.

For #3485, the same stage emits `runtime_provider=true` when an editable
review has a configured runtime provider. The event records launcher
configuration and staging. Runtime readiness and actual check outcomes appear
in the review evidence. Run `bash scripts/test.sh tests/test_review_runtime_provider.py`
for real launcher process, failure and isolation controls.

For #3451, `pr.strong-audit` remains DEFERRED on reuse of a saved
INCONCLUSIVE. The reason identifies the wait and `latest_outcome` preserves
the current diagnostic. For the legacy checkout interruption the reason
also identifies the earlier unresolved INCONCLUSIVE. No periodic review wake or new model interaction
is required. Run
`bash scripts/test.sh tests/test_strong_audit_origins.py::test_automatic_inconclusive_wait_survives_restart_until_explicit_revalidation tests/test_strong_audit_producer.py::test_recorded_runtime_wait_replay`.
The worker uses simulated transports. The regression uses synthetic legacy
records for both a current RUNTIME wait and a later checkout interruption.
Neither processes the live PR.

Two-tier finding publication retains the `pr.two-tier-review-effect` schema but
uses the `github-reviewer-app:threads-v1` effect destination. Confirmation now
includes each finding's native root review comment; a matching summary alone
does not establish delivery, and later replies do not substitute for roots.
`tests/test_github_app_reviewer.py::test_exact_review_creates_one_diff_thread_per_finding`
verifies the actual nested-review request and ordinary diff-anchor fallback;
`test_exact_review_reconciliation_requires_every_finding_thread` verifies complete
versus missing root sets; `test_exact_review_does_not_publish_on_changed_head`
verifies the pre-publication head fence. Run these with
`bash scripts/test.sh tests/test_github_app_reviewer.py tests/test_pr_review_effects.py`.
The existing production effect event and dashboard timeline need no additional
field or renderer to display the confirmed/deferred result.
Accepted ordinary closure also emits `pr.review-thread-closure` with
`effect="accepted-ordinary-closure"`, the evaluated head, confirmed/unfinished
counts, and unfinished thread IDs, phases and reasons. `COMPLETED` means every
selected authenticated FIXED/INVALID root is confirmed resolved; `BLOCKED`
retains pending closure bookkeeping for retry. Confirmed validation publication
alone cannot complete this effect. The existing dashboard stage timeline and
detail renderer display these facts without a schema migration. Run
`bash scripts/test.sh tests/test_pr_review_effects.py`; the parametrized
`test_accepted_closure_resolves_only_its_authenticated_finding_and_resumes`
drives real cycle acceptance and durable effect consumption, asserts production
trace emissions and unrelated-root preservation, and covers reply/mutation
failures, response-loss reconciliation, missing/untrusted roots and head-change
rollback before successful retry.

Run `bash scripts/test.sh tests/test_completed_discussion_revalidation_recovery.py`
for the three-root producer and resumed merge regression. The
`test_first_closure_binds_resolved_strong_discussion` case checks a single
completed accepted-ordinary-closure event with three confirmations and zero
unfinished roots. CI can still defer merge after this event.

A failed publication lookup after durable closure acceptance keeps
`pr.adversarial-validation` deferred with the reconciliation reason. Run
`bash scripts/test.sh tests/test_single_review_ordinary_closure_flow.py::test_pending_closure_lookup_failure_holds_approval_and_resumes`
to check the wait and subsequent reuse of the accepted source.

For a verified root still awaiting bounded closure, inspect
`pr.review-thread-closure` for the accepted ordinary effect and
`pr.adversarial-validation` for a deferred reconciliation wait. A retained
marker with current proof should produce no new discussion reassessment.
Run `bash scripts/test.sh tests/test_completed_discussion_revalidation_recovery.py`.
The cases `test_verified_root_settlement` and
`test_confirmed_resolve_with_retained_marker` check model and native
effect counts through restart, including a readback outage. A concurrent
decision change during marker verification emits the existing deferred
reconciliation wait on `pr.adversarial-validation` and stops admission.
`test_omitted_root_callbacks_merge_only_for_the_same_producer` checks that
concurrent omissions retain every required discussion input. Marker addition
is bookkeeping and emits no reviewer or completion event.

Ledger-ahead recovery keeps `pr.adversarial-validation` nonapproving until
independent lifecycle closure. It reuses `pr.ordinary-closure` and, when audit
authority changed, `pr.strong-audit`; no renderer or event schema changes are
needed. Run `bash scripts/test.sh tests/test_effective_decision_application.py
tests/test_effective_decision_pr_flow.py`. The regressions
`test_ledger_ahead_of_lifecycle_allows_only_independent_closure` and
`test_ledger_ahead_reconciliation_resumes_independent_closure_without_approval_shortcut`
verify incomplete projection retention, exact-source recovery, refusal on
unavailable/ambiguous evidence, accepted closure before APPROVE, and the separate
final merge gate.
`test_new_exact_head_strong_findings_dispatch_while_historical_closure_is_pending`
also checks that the current round alone reaches corrective handoff while all
historical lifecycle obligations remain retained.
Publication recovery preserves those production emissions: an accepted result
with a pending effect records `pr.strong-audit` as `DEFERRED` with reason
`resuming accepted review publication without model execution`, then records
`pr.two-tier-review-effect` as `COMPLETED` only for a confirmed authenticated
receipt, or `DEFERRED` for unavailable reconciliation or an active sender.
The existing timeline displays these reasons without a new projection.
`tests/test_pr_adversarial_review_audit.py::test_pending_publication_reentry_never_invokes_a_reviewer`
asserts production reentry, retained retry scheduling, and the emitted pending
publication facts; `tests/test_pr_review_effects.py::test_production_consumer_recovers_with_a_new_executor`
drives receipt recovery, positive-absence replay, and unavailable lookup through
the real durable cycle/effect consumers. Run both modules with
`bash scripts/test.sh tests/test_pr_review_effects.py tests/test_pr_adversarial_review_audit.py`.
`tests/test_pr_review_effects.py::test_strong_finding_threads_enter_normal_authenticated_revalidation`
checks that strong roots use the existing reviewer-thread admission path, while
spoofed authors remain blocked and neither path resolves a thread. This retains
the existing `pr.review-thread-gate` event schema and unresolved-thread semantics.

GitHub webhook-driven cache eviction and durable CI waiting (Issue #1882 REQ-003/004)
improve the turnaround time from CI completion to validation launch. Upon webhook intake,
matching HTTP cache entries in Hishel SQLite storage are evicted, CI observation requests
pass `Cache-Control: no-cache` to prevent reading stale checks, and when PR Actions checks
are in progress the PR is marked DEFERRED while its active CI watch retains the
300-second fallback from the last reconciliation attempt across restart. Relevant
webhooks retain their two-second quiet/ten-second maximum coalescing window, and
explicit operator/retry wakes remain independent. This admission-timing correction introduces
no new production trace stage, origin, provider route, structured event schema, or dashboard
projection. The existing PR processing trace reports `PRProcessingOutcome.DEFERRED` with the
action message "GitHub Actions checks are still in progress for PR #<number>, skipping to next PR".
Production-boundary tests in `tests/test_gh_cache_eviction.py`, `tests/test_entity_invalidation.py`,
and `tests/test_pr_processor.py::TestPRMergeChecksInProgress` cover cache eviction,
durable fallback, coalesced webhook wakes and fresh CI reads at `_handle_pr_merge`;
run `bash scripts/test.sh tests/test_pr_processor.py::TestPRMergeChecksInProgress tests/test_ci_watch_own_batch.py tests/test_pr_worker_observation_status.py`.

The generation-aware Issue routing store is a pre-worker durability boundary:
it classifies and orders Review and Implementation lane records but does not yet
execute either lane or emit a processing result. Consequently it introduces no
new production trace stage, origin, outcome, provider route, structured event,
or dashboard projection. `tests/test_issue_stage_routing.py::test_invalidation_and_startup_recovery_route_authoritative_standalone_decision`
drives the real durable invalidation worker and startup enumeration through
authoritative GitHub refresh and lifecycle-decision reads, then verifies the
durable Review-to-Implementation handoff and restart-preserved arrival. The
same test module supplements that production boundary with classification,
coalescing, supersession, and owned-start unit coverage. The Review and
Implementation worker changes
which consume these records must add their production-to-view trace coverage;
the routing store must not fabricate worker activity before that handoff exists.
Run `bash scripts/test.sh tests/test_issue_stage_routing.py` for this boundary.
That production suite also covers partial family validation ending in ERROR,
departed-child membership cleanup, and offline closure followed by reopening;
these routing-only state transitions remain intentionally absent from the
execution timeline until a stage worker actually claims them.
Closure revocation now runs at that same routing-only boundary before
Parent-Issue reconciliation and removes pending local eligibility, including
Implementation arrivals still owned by a closed family parent. This changes no
trace origin, outcome, event schema, provider routing, or dashboard projection:
failed persistence or later relationship failure retains the existing durable
invalidation retry, while successful cleanup only changes which lane records
remain available for a future stage worker. The scoped cleanup and
pre-reconciliation ordering regressions live in `tests/test_issue_stage_routing.py`.
Per-Issue refresh serialization only orders those existing durable routing
effects; it adds no trace event, dashboard state, or provider-routing signal.
Closed-period sequencing and the worker's read-through-effect serialization are
likewise routing durability details with no new production event shape or view.
Dependency-cache waits now refresh semantic routing before emitting the existing
`issue.cached-dependency-wait` event. The event schema and operational meaning
are unchanged: it still reports only an Implementation prerequisite wait and
does not claim Review execution, READY evidence, or provider admission.
The final post-processing routing refresh likewise emits no additional stage:
it consumes durable validation evidence for lane bookkeeping, while the existing
validation and implementation-admission events remain the observable outcomes.
Automatic tracking-parent dispatch now persists all open children independently
and emits `issue.hierarchy-admission` as `deferred` with `child_issue_numbers` and
`authorizes_execution=false`. This reports durable handoff, never child execution
or parent completion. Run `bash scripts/test.sh tests/test_dashboard_observability.py
-k daemon_parent_child_handoff` for the production-to-mounted-detail regression
and `bash scripts/test.sh tests/test_decomposition_validation_lifecycle.py
-k daemon_parent_queues` for duplicate/restart and all automatic-origin coverage.
Shutdown before handoff records the same deferred hierarchy stage with a reason
and no handed-off child list. `tests/test_graceful_shutdown.py::test_parent_routing_snapshot_failure_cannot_abandon_validation_batch`
checks joined validation ownership and retention of the parent obligation.
Issue #2081 corrected an earlier defect in this same area: an
execution-routing-only change (configured backend, alias, model, fallback
order/membership, quota-based selection) no longer rebinds the engine-owned
`SpecificationValidationLifecycle`/`DecompositionValidationLifecycle`
instances, no longer changes `ValidationIdentity`/`DecompositionIdentity`,
and is not interpreted as a new Review arrival or Implementation generation.
`AutomationEngine._get_specification_validator`/`_get_decomposition_validator`
now cache one lifecycle per repository unconditionally for the process
lifetime; execution routing is read fresh only inside `decide()`, once per
freshly model-computed decision, purely to record as diagnostic execution
provenance (`ValidationDecision.execution_provenance` /
`DecompositionDecision.execution_provenance`), never to gate reuse. This is
observability-neutral for the dashboard's trace stages, origins, outcomes,
and event schemas: no new stage, origin, outcome, or event is introduced, and
`evaluation_source` keeps the same three values (`model`,
`local-only`, `stored-decision-reuse`) it already had for individual
validation. `DecompositionDecision` did not previously carry an
`evaluation_source` field at all, so `issue.decomposition-validation-job`
facts always reported the generic `getattr(...)` fallback `"unrecorded"`;
decomposition decisions now report their real evaluation source the same
way individual decisions already did (mirrored for REQ-009 symmetry), which
is a genuine, intentional improvement to that job's observed facts, not a
regression to guard against. What otherwise changed is durable *reuse
eligibility* and *identity*, not the dashboard's stages, origins, or event
schemas. The production routing suite in
`tests/test_issue_stage_routing.py` (see
`test_running_engine_retains_standalone_classification_across_provider_policy_change`
and `test_running_engine_retains_both_family_categories_across_policy_change`)
covers backend/model changes and exact restoration for standalone and family
work, proving zero additional backend invocations and no Review requeue.
`tests/test_specification_validation_lifecycle.py` and
`tests/test_decomposition_validation_lifecycle.py` cover execution
provenance capture/preservation, an in-flight route change during an
analyzer call, and retained-but-non-authoritative legacy on-disk records
from before this migration (`legacy_policy_unproven`). Run
`bash scripts/test.sh tests/test_issue_stage_routing.py tests/test_specification_validation_lifecycle.py tests/test_decomposition_validation_lifecycle.py`
for this boundary.

Issue #2061 binds each durable Implementation generation (`issue_stage_routing.py`)
to the existing production implementation-ownership authority
(`ImplementationSlotRepository`, `implementation_slots.json`) via the new
`implementation_ownership.py` adapter, ahead of the dedicated Implementation
worker migration (#2055) that will later drain the Implementation lane
directly. This is an admission-gate and durable-resumption change, not a new
processing origin, outcome, provider route, or structured event: the real
admission boundary in `AutomationEngine._process_single_candidate_unified`
already reported
`ExplicitTargetOutcome.SKIPPED`/`DEFERRED` for every other admission refusal
before this change; a generation already durably owned now reports the same
existing `SKIPPED` outcome with the action text "Skipped - Implementation
generation already has a durable production start" instead of falling
through to a capacity/duplicate-execution refusal, and a superseded or
ambiguous binding reports the same existing `DEFERRED` outcome family. No new
execution-trace stage, event kind, or dashboard projection is introduced. The
one new durable field this adds — `implementation_generation` on an
`ImplementationSlotRepository` owner record — is adapter-internal bookkeeping
analogous to the pre-existing, likewise unexposed `validation_identity`
field on the same owner record; it is not surfaced in
`ImplementationOwnerSnapshot` or the Implementation Slots panel, consistent
with that existing field.
Production-boundary regressions for this handoff, including crash-before-
acquisition, persisted-execution acquisition, supersession/exact-reversion,
ambiguous/legacy bindings, and stale-provider-recovery continuation, live in
`tests/test_implementation_ownership.py`; run
`bash scripts/test.sh tests/test_implementation_ownership.py` for this boundary.

Issue #2484 adds an `issue.implementation-duplicate-suppression` stage-result
when the same owned semantic generation is refused. Its existing `SKIPPED`
outcome is unchanged; the facts now carry the exact generation and the same
read-only, attributable explanation shown by CLI and worker results. Local job
invocation outcome and confirmed PR association remain separate evidence, and
missing diagnostic evidence cannot change admission, acknowledgement, retry,
or publication state. Run
`bash scripts/test.sh tests/test_implementation_skip_diagnostic.py tests/test_implementation_ownership.py`
for this production-to-view boundary.

The detail view is a projection of **observed local evidence**. It does not query
GitHub or a provider and it does not turn absent, unavailable, partial, throttled,
or superseded evidence into a pass or failure. An accepted provider submission is
a handoff, not proof that a pull request was published or that implementation
completed. Each top-level evaluation or durable resumption has a distinct execution
identity; late evidence remains attached to the execution scope that produced it.

Inherited specification BLOCKED publication withdraws an explicitly submitted
child's readiness while preserving the parent's readiness. The existing blocked outcome
and incomplete-publication reporting remain authoritative; no new origin,
provider route, or event schema is introduced. Readiness completion covers only
the child label; the child BLOCKED decision still denies its dispatch. Dashboard consumers must not infer label mutation from a BLOCKED
verdict alone. Run
`bash scripts/test.sh tests/test_specification_validation_lifecycle.py tests/test_validation_publication_resumption.py`
for the production lifecycle regressions, including
`test_inherited_blocked_preserves_parent_with_restart_retry` and
`test_inherited_blocked_edit_after_comment_preserves_both_labels`.

## Implementation workspace tests and Muse interactive refusal

Muse no-edit hosts permit shell inspection by default while retaining
`--disable-write`, confirmed `allowAll`, repository snapshots, and Git trace
auditing. The provider-local capability change adds no trace schema or routing
change: `llm.local-execution` still reports completed on a normal return and
failed when shell mutation invalidates the result; neither is review approval.
`tests/test_muse_msp.py::test_muse_noedit_continuation_allows_shell_inspection`
executes real shell Git queries for fresh, configured, and resumed no-edit hosts;
`test_muse_noedit_shell_mutation_rejects_result` verifies rejection of file writes
and transient Git lifecycle changes. `test_muse_msp_noedit_maps_host_and_wire_options`
also covers explicit shell disabling. Run
`bash scripts/test.sh tests/test_muse_msp.py tests/test_dashboard_observability.py`.

`llm.local-execution` now brackets each local client call at BackendManager's
shared dispatch boundary, after preparation and initial tests. Its start reaches
the mounted detail view before the client returns, including named aliases,
fresh calls and explicit continuations, and read-only reviews. Cloud calls and
refused/preparation-failed calls do not produce a local start. Facts include
backend alias/type, provider, requested model, invocation ID, invocation mode,
and implementation/read-only phase. Matching logs include the current repository,
Issue/PR target and execution ID. Prompts, responses, commands and raw errors are
excluded. The result is completed for a normal client return and failed for a
raised exception/interruption (exception class only); neither means successful
implementation, handoff, publication or merge. Start is dispatch evidence, not
provider liveness. Existing schema version 1, scope propagation, generic diagram
and decision-log rendering, and the public API fact allowlist are preserved.

A historical Muse `issue_review.checkout` setting cannot start an individual Issue-body review. The current controller reviews the registered specification PR. `tests/test_issue_review_checkout.py` verifies that the historical checkout remains unchanged and no provider process starts. Checkout-binding regressions independently exercise repository-owned Git metadata and the retained decomposition analyzer. Run
`bash scripts/test.sh tests/test_issue_review_checkout.py tests/test_decomposition_review_checkout.py tests/test_dashboard_observability.py::test_local_llm_preparation_failure_never_emits_start tests/test_dashboard_observability.py::test_local_llm_dispatch_reaches_mounted_detail_before_return`.

Local Issue implementation start comments consume this same production start
boundary through a context-bound side effect in both durable-runner and
synchronous ordinary-Issue origins. They add durable GitHub delivery
state but no processing origin, admission gate, provider route, outcome, trace
event, event fact, dashboard projection, or public API field. Consequently the
existing `llm.local-execution` production-to-view contract and its runnable
dashboard tests remain the authoritative visual observability coverage; focused
comment/outbox regressions live in
`tests/test_local_issue_start_notification.py`.
The Codex Cloud Issue start comment (#3464) waits for the native client call to
unwind before delivery so the exact stdout receipt can supply its thread URL.
This timing and the URL affect only the GitHub notice. Production trace
emissions, event fields and dashboard projections use the existing client
boundary. Run `bash scripts/test.sh --ci-tests-only tests/test_cloud_issue_start_notification.py`
for the ordinary runner replay with synthetic Cloud and GitHub transport.
Indeterminate readback pacing (#3184) adds only a durable eligibility deadline
inside that notification side effect. It changes no processing admission,
provider execution, settlement outcome or structured trace field, so production
trace emissions and the mounted dashboard projection remain unchanged.
`tests/test_local_issue_start_notification_pacing.py::test_runner_readback_pacing_survives_restart_and_eventually_confirms`
checks the ordinary recovery path across restart, failed reads and GitHub
cooldown, with exact transport counts and zero provider execution. Run
`bash scripts/test.sh --ci-tests-only tests/test_local_issue_start_notification_pacing.py tests/test_local_issue_start_notification.py`.

`tests/test_dashboard_observability.py::test_local_llm_dispatch_reaches_mounted_detail_before_return`
drives the real shared manager boundary with controlled client calls, asserts
the start and log while the client is pending, exact caller attribution, fresh
and continuation modes, provider attribution, success/failure/interruption pairing,
decision-log visibility, payload exclusion and negative controls for all cloud
backend types.
`tests/test_dashboard_observability.py::test_local_llm_preparation_failure_never_emits_start`
checks draining admission and failed workspace preparation without any provider
call, start event or start log. The executable Muse regression below also checks the new stage
on interactive failure. Run
`bash scripts/test.sh tests/test_dashboard_observability.py tests/test_muse_msp.py`.

`local.workspace-tests` emits a start and a result for the target repository's
initial `scripts/test.sh` run in each newly created editable clone. Its facts
identify the invocation and script; the result adds the exit code and the private
log's relative path. Ordinary test failures are baseline evidence for repair,
whereas launch failure or timeout prevents provider submission. Neither a passed
baseline nor a failed baseline asserts implementation completion. A controller-designated CI-repair invocation instead emits only a result with outcome `skipped`, `baseline: not_run`, and `reason: ci_repair_policy` (no exit code or log path). No-edit roots
and retained-root continuation emit no new initial-test stage.

Explicit `AUTO_CODER_DEFER_LOCAL_TESTS=1` emits that same skipped baseline result
with `reason=operator_deferred_until_merge`. It provides no verification evidence.
`tests/test_ci_repair_bootstrap_exemption.py::test_operator_deferral_skips_baseline_and_passes_instruction`
drives the backend manager through a real local CLI and checks the event.
Conclusive dispatch non-start restores a generation-bound continuation receipt
and emits `issue.implementation-not-started` with `DEFERRED`, its generation,
reason, and `provider_started=false`. This permits normal daemon redispatch,
while historical start ownership and indeterminate outcomes remain protected.
`tests/test_implementation_ownership.py::test_normal_admission_resumes_confirmed_non_start_without_only`
drives normal admission through a conclusive no-start disposition, observes the
exact production trace facts, and verifies the next normal admission dispatches.
Run `bash scripts/test.sh tests/test_implementation_ownership.py tests/test_ci_repair_bootstrap_exemption.py`.

Physical-checkout serialization preserves the existing implementation, handoff,
publication and local-call trace boundaries. Waiting for checkout ownership is
not provider execution and emits no `llm.local-execution` start. Console/file
logs identify a contended checkout and its later acquisition once per wait; no origin,
provider route, durable retry authority or event schema changes. Regression
`tests/test_checkout_lock.py` exercises concurrent Issue/PR checkout use and
shutdown while waiting. Run `bash scripts/test.sh tests/test_checkout_lock.py`.

Private workspace storage admission estimates copy space plus a 1 GiB reserve
before writing a snapshot. Insufficient capacity follows the preparation-failure
path: no initial-test stage or `llm.local-execution` start is emitted, and no
provider dispatch is claimed. Report-directory omission and disposal of settled
idle sessions before fresh tasks, at close, or on manager collection emit no new
provider interaction or implementation outcome. Existing fresh/continuation audit
identity includes explicitly reserved sessions surviving intervening fresh tasks;
`tests/test_local_execution_boundary.py::test_retained_continuation_survives_intervening_fresh_calls`
checks exact-root continuity and retirement after consuming the reservation. Existing dispatch/result
pairing is unchanged; no schema or renderer change
is required. `tests/test_worktree_isolation.py::test_insufficient_capacity_refuses_before_context_copy`
checks preparation cleanup, and
`tests/test_muse_msp.py::test_muse_retained_workspace_has_bounded_manager_lifetime`,
`test_muse_new_task_cannot_dispose_active_continuation`, and
`test_muse_new_task_and_close_preserve_unsettled_writer_root`, along with
`test_muse_failed_invocation_releases_settled_workspace` drive manager lifecycle
through executable MSP hosts. The preparation negative control
`tests/test_dashboard_observability.py::test_local_llm_preparation_failure_never_emits_start`
covers the shared production-to-view boundary. Run
`bash scripts/test.sh tests/test_worktree_isolation.py tests/test_muse_msp.py tests/test_dashboard_observability.py`.

`llm.muse-interactive-request` emits a blocked result when an unattended MSP host
requests approval or user input, or resumes with pending requests. It preserves
only bounded correlation identifiers and the request method/reason. Raw commands,
approval subjects, and prompt text are excluded. The event separately records the
invocation's requested policy and the host-confirmed effective policy, using
`unknown` when optional mode metadata is absent. Editable fresh and resumed sessions
require confirmed `allowAll` for unattended implementation; no-edit invocations
require confirmed `allowAll`, while explicit-denial invocations require confirmed
`denyUnmatched` before a turn. The host automatically authorizes no-edit shell
inspection; `--disable-write` and mutation auditing remain active. Unexpected
interactive requests still fail without submitting an individual decision.
Under confirmed `denyUnmatched`, an approval the host resolves by policy within its
five-second observation window emits no blocked stage; an unresolved one is blocked
with method `approval/settlement-expired` or `approval/unresolved-at-completion`.

Both producers use schema version 1 and the current caller execution scope. The
generic mounted detail renderer displays their new stages without a renderer or
schema change. `tests/test_dashboard_observability.py::test_muse_initial_tests_and_interactive_refusal_reach_mounted_detail`
drives a failed baseline followed by a real executable MSP host's approval
notification and asserts exact outcomes, shared identity, exit code, omission of
subject text, and visibility in the mounted detail page.
`tests/test_muse_msp.py` additionally covers before/after-ack interactive requests,
pending-resume requested/effective policy diagnostics, editable/read-only policy
confirmation, dependency preparation before provider launch, read-only exclusion,
and launch failure with zero provider submission. The pending-resume regression is
`test_muse_pending_resume_reports_requested_and_effective_approval_policy`.
`test_muse_noedit_automatic_permission_reaches_mounted_detail` drives the real
client/manager through an executable MSP peer that requires `allowAll` and runs
shell inspection. It verifies completed read-only dispatch/result pairing and
mounted detail without an interactive-blocked stage. This covers the changed
admission policy without adding a schema, provider route, or renderer field.
Run `bash scripts/test.sh tests/test_muse_msp.py tests/test_local_execution_boundary.py tests/test_dashboard_observability.py`.

## Updating observable processing

Codex Cloud adversarial redelivery now derives each finding's remediation generation
from the completed WHAM assistant response linked to the exact accepted request
fingerprint and its own native parent chain. A chronological successor alone
cannot produce that proof. Observation occurs before a new
validation, and the accepted validation-to-generation association is durable;
replaying an older validation cannot borrow a later generation. Cached legacy
tokens require current native proof of that exact request before authorizing
delivery. This changes provider observation and restart
recovery, but not the existing `Cloud Task Adversarial Feedback` trace stage,
outcome, or fields: only a successful follow-up emits that event, while duplicate
or not-yet-completed generations remain action diagnostics. Pre-publication
snapshot persistence is a causal durability gate and does not emit a success event;
recovering an earlier provider receipt likewise cannot emit or satisfy a later
generation's delivery. The production-path
regression
`tests/test_adversarial_validation_pr_flow.py::TestAdversarialValidationCodexFeedback`
reconstructs clients across the durable boundary and proves one emission-worthy
delivery for a completed turn, immutable rejected-generation retry, per-finding
batch baselines, and suppression for replayed validations and provenance-only
activity. Run it
with `bash scripts/test.sh tests/test_codex_wham_client.py tests/test_adversarial_validation_pr_flow.py`.

Explicit Issue restart (`--only <issue> --force --retry`) keeps the
`explicit-single-target` origin and emits `issue.manual-retry` after admission,
with the Issue owner, request, attempt, semantic generation, owned phase, and
explicit flag reason. `completed` means retry ownership was
authorized, not that a provider accepted it. Existing provider dispatch stages
report the subsequent handoff or failure. No event schema change is needed.
The CLI action carries the same request and attempt identities. A historical
same-generation tombstone remains visible in durable ownership history but no
longer turns an otherwise authorized new explicit request into a duplicate
skip; ordinary wakes and invocations without all three flags remain unchanged.
When a stopped local predecessor is explicitly superseded, production first
emits `issue.retry-predecessor-retirement` with outcome `superseded`, the retry
request, predecessor job, and predecessor execution identities. This records
operator abandonment only; it is separate from authorization of the new attempt
and from provider completion/publication. Existing trace projection handles this
stage without a schema change. The parameterized
`tests/test_stopped_issue_retry.py::test_stopped_predecessor_retry_reaches_new_attempt_and_mounted_detail`
drives both running and paused predecessors through production admission and the
mounted detail view; the same file checks protected live/unknown writers,
readiness, result checkpoints, concurrent resume, and crash-interrupted receipt
projection. Run `bash scripts/test.sh tests/test_stopped_issue_retry.py`.
`tests/test_specification_validation_lifecycle.py::test_manual_retry_retained_provider_admission_and_trace`
checks the real admission path and emitted authorization for every flag boundary;
`tests/test_dashboard_observability.py::test_manual_retry_authorization_reaches_mounted_detail`
checks its mounted detail projection. Run
`bash scripts/test.sh tests/test_stopped_issue_retry.py tests/test_specification_validation_lifecycle.py::test_manual_retry_retained_provider_admission_and_trace tests/test_dashboard_observability.py::test_manual_retry_authorization_reaches_mounted_detail tests/test_process_issues_cloud_only.py`.

Family reconciliation emits `issue.family-discovery` after confirming related
declarations against validated, cache-aware GitHub reads. Its facts identify
`discovery_source=cached-open-issue-list`,
`live_scope=related-declarations-and-native-children`,
`declared_issue_numbers`, `discovery_payload=issue-bodies`, and `authorizes_execution=false`. The one-hour list
cache discovers candidates; family confirmation uses HTTP freshness and
revalidation rather than bypassing valid cached responses.
This completed stage does not claim complete live repository discovery or
implementation readiness. The production-path regression
`tests/test_parent_issue_reconciliation.py::test_family_discovery_refreshes_only_related_issues_and_records_scope`
checks both the bounded GitHub calls and the actual collector event; stale
declarations and uncached native-member conflicts are covered in the same file.
`tests/test_dashboard_observability.py::test_family_discovery_scope_reaches_mounted_detail`
joins that production event to the mounted detail view without issuing any
repository-wide strict discovery request.
The `--only` startup pass emits `issue.explicit-relationship-discovery`
with `discovery_source=cache-aware-open-issue-list`, `discovery_payload=issue-bodies`,
`live_scope=target-and-related-family`, and `authorizes_execution=false`.
Both discovery events carry `relationship_reads=http-cache-freshness`.
The source describes a cache policy rather than an unconditional cache hit.
`tests/test_dashboard_observability.py::test_explicit_cached_discovery_reaches_mounted_detail`
checks the production event and mounted detail view.
`tests/test_parent_issue_reconciliation.py::test_only_parent_reconciles_every_declared_child_before_unified_processing`
runs the real explicit-entry/decomposition/family path with both warm and cold
caches, rejects any enriched Issue-list or PR-connection call, and proves that
related declarations are materialized without refreshing unrelated Issues.
The mounted family and explicit detail tests also assert `discovery_payload=issue-bodies`.
`tests/test_only_discovery_cache.py` verifies the memory TTL boundary, repository
isolation, and paginated cache-backed discovery without enrichment. It also drives
the real HTTP-cache factory with a controlled wire transport: fresh persistent
responses avoid wire admission, while expired responses return to that boundary.
The private cache isolates credential variants and preserves wire timeout and
operation identity; local cache results remain diagnostic-only quota evidence.
`tests/test_gh_cache_timeouts.py` exercises the cached GhApi wire boundary:
omitted/`None` timeouts become 30 seconds, explicit settings survive cache
conversion, and a CI read timeout emits the existing `transport_failure` outcome
with indeterminate delivery and releases the governor for the next PR read.
Run `bash scripts/test.sh tests/test_gh_cache_timeouts.py` for this regression.
This changes no execution-trace schema or dashboard projection: a timeout remains
failed request evidence, never a successful CI result or a completed PR event.
The streaming GraphQL regressions in `tests/test_only_discovery_cache.py` exercise
this same production boundary: classification precedes admission, refused work
never reaches the wire, and accepted bodies remain intact. These transport
diagnostics do not create an implementation-ready or completed Issue event.

Early dependency waiting emits `issue.cached-dependency-wait` as `deferred`
before authoritative refresh/family validation. The Issue execution includes
`waiting_on`, `retry_at`, `evidence_source=local-issue-observation`, and
`authorizes_execution=false`. No slot or provider execution is implied.
`test_cached_dependency_wait_reaches_mounted_detail` in
`tests/test_dashboard_observability.py` runs the production gate and mounted
detail projection with zero GitHub calls; `test_worker_skips_before_refresh_validation_and_slot`
in `tests/test_dependency_observation_cache.py` verifies the real worker releases
the candidate while retaining a durable retry. Run both with
`bash scripts/test.sh tests/test_dependency_observation_cache.py tests/test_dashboard_observability.py`.
The process-local per-Issue trust expires after 300 seconds and is discarded at
startup. Issue webhooks wake advisory waits; GitHub cooldowns remain in force.

Worker occupancy includes pre-dispatch GitHub refresh, submitted-parent validation,
and dependency expansion. `test_worker_status_owns_candidate_during_pre_dispatch`
in `tests/test_entity_invalidation.py` holds each production worker boundary open,
checks the dashboard's `get_status()` projection, and verifies release and durable
completion. This occupancy correction changes no processing origin, admission gate,
outcome, or structured event schema; existing execution traces remain unchanged.
Run it with `bash scripts/test.sh tests/test_entity_invalidation.py`.

Issue refusal caching emits `issue.cached-blocked-admission` with outcome
`blocked`, the refusal reason, `evidence_source=local-negative-cache`, and
`authorizes_execution=false`. A worker can reach this boundary before its first
GitHub refresh; it still opens an Issue execution and finishes it as blocked.
No validation, dispatch, or successful completion is inferred from a cache hit.
`test_cached_terminal_refusal_reaches_mounted_detail_without_github` in
`tests/test_dashboard_observability.py` joins the real admission path to the
mounted detail view and asserts zero GitHub calls and no slot creation.

The observation cache is separate from authoritative GitHub admission: relevant
webhooks invalidate negative results for the entire repository, including parent,
sibling, and reverse-dependency effects, and complete Issue payloads update the
advisory body/label observation. Results from before an invalidation cannot be
saved afterward. Ordinary cached refusals expire after 300 seconds and are lost
on restart; this is an expiry bound, not a processing delay. Durable
`reissue_required` markers remain terminal across body edits. Incomplete
publication and operational retries remain outside the negative-result cache.

Webhook intake can also finish an already waiting initial Issue refresh through
the same negative boundary. A cancelled unsent GET is not a network success or
execution completion: the worker rechecks its refusal, emits the existing
`issue.cached-blocked-admission` event only for a still-valid refusal, and otherwise
releases the durable generation for reevaluation. Dependency observation GETs
cancelled by matching usable webhook evidence still run authoritative Review
routing before emitting the existing `issue.cached-dependency-wait` deferral.
`tests/test_dashboard_observability.py::test_cached_dependency_wait_reaches_mounted_detail`
now covers both preexisting observations and a webhook arriving during admission
waiting, asserting zero transport sends for the cancelled dependency GET and the
real deferred stage in the mounted detail. The refusal race is covered by
`tests/test_issue_admission_cache.py::test_worker_cancels_waiting_refresh_when_webhook_supplies_refusal`.
Governor diagnostics separately report `cancelled/local_observation_available`;
they do not fabricate an entity stage. The renderer and structured event schema
are unchanged because these paths reuse their existing blocked/deferred outcomes,
facts, execution origins, and durable claim completion/release boundaries. Bounded
fallback polling, one-time ticket insertion, and measured exhaustion diagnostics
are exercised by `tests/test_github_request_governor.py` without changing the
production-to-view projection. Run `bash scripts/test.sh
tests/test_github_request_governor.py tests/test_dependency_observation_cache.py
tests/test_issue_admission_cache.py tests/test_issue_relationship_http_cache.py
tests/test_dashboard_observability.py`.
`tests/test_issue_relationship_http_cache.py::test_cancelled_webhook_observation_read_does_not_create_http_authority`
also drives the real Hishel/HTTP boundary: a cancelled read sends nothing and
cannot populate HTTP authority, the next strict read sends once, and only that
actual response may satisfy a subsequent cache hit.

When changing a processing origin, gate, outcome, provider route, resumption handler,
or event schema:

1. Identify every reached business outcome and external effect independently of its
   diagnostics. Add or update the structured event at the production boundary where
   that outcome becomes known. Stage labels and facts are emitted through
   `TraceCollector.record_event` in the processing modules; execution identity is
   opened with `TraceCollector.start_execution` at worker, scheduler, and resumption
   entry points.
2. Update the affected inventory row below and its runnable regression. The test must
   execute the production entry point, control services only at their external
   boundary, read the real collector snapshot, and take that snapshot through the
   mounted detail-page refresh. Assert business results and effect counts separately
   from displayed stages and outcomes.
3. Update this guide and the relevant fragment(s) under `docs/client-features/`,
   or state a concrete reason in the PR description why the change is
   observability-neutral.
4. Run `bash scripts/test.sh tests/test_dashboard_observability.py` locally. The same
   file is collected by the complete `Test Source for Runtime` shards; failures are mandatory test
   failures, not semantic prompt-evaluation advice.

Changing `dashboard.py`, approving a screenshot/generated snapshot, or editing a
Mermaid node map is not sufficient: none proves that a real producer still emits
the evidence. The renderer is generic, so a valid new production-emitted stage and
repeated stage occurrences require no static graph edit. Display-text-only changes
likewise do not require meaningless producer changes.

An unchanged periodic CI watch (#3231) emits the existing `pr.ci-observation`
diagnostic outside ordinary PR execution. Its completion describes the CI read
only. There is no worker outcome, provider attempt, publication or merge to
display. Changed evidence or an unassociated fallback enters the existing
durable worker trace. A stored dispatch run ID only correlates the watch.
It adds no new stage or outcome to the manual dispatch trace. Run
`bash scripts/test.sh --ci-tests-only tests/test_ci_watch_recovery.py tests/test_pr_worker_observation_status.py`
to check the admission boundary and worker outcome projection.
The adjacent SQLite comparison file adds no dashboard event or authority.
A stale clock returns to the existing admission path. The deployed writer and
blocked-reader cases in the same selection exercise both transitions.
Setup and runtime failure tests verify that timer, webhook and approval
work remains on that same worker trace. The native comparison token and
saved watchdog are internal eligibility checks. Neither emits a provider
attempt or supplies a new dashboard outcome.

Periodic registration of missed product PRs (#3477) feeds the existing
`durable-invalidation-worker` processing origin. The listing provides PR
numbers only. Advisory open-target rows gain titles and state from the worker's
strict PR reads, using the same status projection as webhook-discovered PRs.
The listing emits no independent worker outcome or provider attempt.
`tests/test_periodic_pr_discovery.py` exercises the production maintenance loop,
webhook intake, durable queue, strict refresh, and recorded open-target
observation and counts one ordinary worker dispatch.

Terminal PR CI-watch retirement is observability-neutral: it changes the durable
producer's eligibility for future periodic invalidations, not a processing
origin, trace outcome, provider route, or structured event schema. The worker's
existing closed/absent lifecycle result remains the Dashboard authority; the
regressions in `tests/test_entity_invalidation.py` instead verify the underlying
database, restart, and due-promotion behavior that prevents phantom queue work.

Post-adversarial CI refresh reuses the existing `pr.ci-eligibility` stage rather
than introducing a new event schema. A newly pending observation emits `deferred`
and a newly failing or unavailable observation emits `blocked`, both with
`phase=post-adversarial-validation`; merge is not attempted. The production-path
regression `test_new_nonpassing_ci_observation_after_validation_blocks_merge` in
`tests/test_adversarial_validation_pr_flow.py` proves that a validator-accepted
replacement observation is applied again at the outer merge gate.

The opt-in worker readiness observer (#3326, #3329) adds the
`pr.ci-readiness` stage under an ordinary PR execution only for a claimed
webhook batch with a candidate completion. The existing PR detail renderer
shows `required CI readiness`. Facts identify the PR, examined head and
local status. A retained decision has a stable opaque event ID and
`completed` outcome. A changed target, unconfirmed decision or superseded
publication is `skipped`. Failed retention is `unknown`. The stage says
nothing about delivery, a client wake, review, CI dispatch or merge.
Missing diagnostics supply no evidence. The existing best-effort PR recorder
keeps the original processing route independent of trace availability.

`bash scripts/test.sh --ci-tests-only tests/test_ci_ready_worker.py` drives
signed HTTP intake through strict PR creation, the ordinary handler and
mounted detail projection. It also counts actual governed requests, exercises
an accepted head change during final verification and checks that neither
unavailable storage nor a branch refusal changes the original review route.
`bash scripts/test.sh --ci-tests-only tests/test_ci_ready_store.py` covers
the distinct native ledger, restart, concurrency and lost-history boundaries.

Ordinary entry no longer emits a diagnostic-only CI observation (#3125).
The duplicate legacy `CI Status` summary is also absent. The retained production
observer still emits `pr.ci-observation` with exact head, cycle, invalidation
epoch, availability and outcome for every required observation. Pending remains
`deferred`, and unavailable evidence remains `unknown`; neither authorizes an
effect. The independent waiting-deployment policy and its fresh pre-effect
checks remain intact. This removes an observation occurrence without changing
the event schema, processing origin, provider route, or dashboard projection.
The dashboard renders structured stage events and their facts, without requiring
the legacy summary. Missing observations remain absent evidence. The observer's
existing best-effort recorder cannot block an authorized action when tracing
fails. `bash scripts/test.sh --ci-tests-only tests/test_ci_repair_focused_verification.py`
retains the production trace-failure oracle and exact `Update Base` records.
`bash scripts/test.sh --ci-tests-only tests/test_pr_ci_diagnostic_reads.py`
verifies the ordinary entry, governed wire counts, production diagnostic facts,
and no effects for pending, changed-head, unavailable and pre-decision-stop
controls. The existing unavailable-CI mounted-view regression in
`tests/test_dashboard_observability.py` verifies that unknown evidence is never
rendered as success or failure.
If a durable CI delivery fences that green refresh during the final head check,
the controller emits the same stage with `phase=pre-merge-authority` and obtains
one newer authoritative observation before allowing the merge mutation.
CI delivery persistence/fencing and the final authority-check/merge mutation use
one short authority barrier, so a delivery cannot become accepted in the gap
between the proof and mutation. The barrier does not cover provider reads.

Changed-file evidence completion retains the existing
`pr.adversarial-validation` stage and processing origin. Its non-PASS event now
preserves `diagnostic_category` and `diagnostic_reason`, allowing the generic
Observed Evidence panel to distinguish unavailable completion sessions,
same-session discontinuity, invalid or contradictory path accounting,
absence-only IRRELEVANT rejections, evidence incompleteness, and stale
validation snapshots without coercing any of them into success. The completion
round now also rejects a response whose backend fell back to a fresh session
instead of resuming the original reviewer session
(`changed_file_completion_session_discontinuity`) and merges a later round's
newly recovered paths with evidence already recovered in an earlier round
instead of discarding it, so a focused completion cannot invalidate prior
same-snapshot recovery. `_apply_coverage_and_verdict_precedence` separately
rejects an IRRELEVANT classification justified only by the evidence being
unavailable (`absence_only_irrelevance_rejected`), and the evidence-recovery
parser rejects a duplicate/contradictory path before any verdict is computed.
Revalidating a snapshot before authorizing a completion-round PASS now uses
genuinely cache-bypassing retrieval for the diff, changed-file listing, and
linked Issue body (`bypass_cache=True`) instead of the general HTTP cache, and
the validation snapshot digest now also binds the raw diff content itself
(not just the authoritative REST listing), so a changed raw diff for an
already-decided file invalidates the snapshot even when the REST listing of
omitted files is unchanged. A path the initial round left UNAVAILABLE may
still transition to RECOVERED (or reveal a new finding) in the completion
round without being treated as a rejected contradiction; only a path already
RECOVERED/IRRELEVANT before that round must stay stable, and that gap is now
also retained diagnostically (in `summary`/`diagnostic_reason`) even when a
demonstrated finding or material test-oracle gap determines the top-level
NEEDS_FIX/NEEDS_TESTS verdict, instead of being silently dropped once a
higher-precedence verdict wins. Rather than trying to enumerate every way of
asserting absence-only irrelevance (an unwinnable paraphrase arms race — a
bare "This path is irrelevant." offers no absence clause to even match),
`_lacks_independent_irrelevance_scope_basis` instead requires an affirmative,
recognized *verification* marker to be present at all — a citation,
comparison, or verification action (e.g. a `.gitattributes` marker, or an
explicit "confirmed via"/"identical to" citation). A bare file-category
label alone (e.g. a generated/vendored/binary-asset reference, "This is
generated code.") does not count: it is itself just as bare an assertion as
"this path is irrelevant", so only a verification marker actually grants
basis, though category labels are still recognized so their own wording gets
masked out of the negation search below. A verification action word
("confirmed", "verified", "cross-referenced", "out of scope") likewise only
grants basis when its own preposition (via/by/to/from/per) is actually
followed by a concrete object — "Already reviewed." names no such object, so
it no longer counts either, and moved into the (masked-only) category
bucket alongside the file-category labels. A positive lookahead confirms that
the preposition has an object without consuming it. Consequently, in
"Verified by no independent evidence.", the complete word "no" remains visible
to the later `\bno\b` negation check. It checks each verification match
against the negation cues in its own clause — on either side of the marker,
so "no `.gitattributes` ... was obtained" and "the `.gitattributes` file was
not obtained" are both caught — so a marker invoked only to say it was NOT
obtained does not count as affirmative evidence. Because a recognized marker
can itself contain a generic negation word as an idiom (e.g. "no reviewable
logic"), every matched span is masked out of the text before that negation
search runs, so one marker's own wording can never be misread as negating a
*different* marker sharing the same clause; anything else is rejected
regardless of phrasing.

A persistent failure on one changed-file REST page no longer blocks
validation before the reviewer ever runs: the successfully retrieved page's
evidence is carried into context and reaches the bounded completion round
alongside an explicit `unresolvable_file_count`, and `pass_with_unresolvable_changed_file_count`
still fails closed at final verdict precedence so that gap can never
authorize PASS. Both the cached and cache-bypassing changed-file pagination
recognize any `GitHubRequestError` — the production diagnostic boundary's
(`CachedGhApi`/`DiagnosticTransport`) typed wrapper covering both a raw
transport exception and a permanent API-level rejection (e.g. an HTTP 500) —
as eligible to preserve already-retrieved records; only its
`TRANSPORT_FAILURE` classification (and a bare `httpx` transport exception)
is actually retried; every other classification is not worth retrying but
still raises `PartialPRChangedFilesError` with whatever was already fetched
rather than discarding it. An exception unrelated to the GitHub request
boundary (a genuine bug, not a retrieval failure) still propagates untouched
rather than being downgraded to a partial recovery. The per-file REST patch
completeness check
(`_github_file_record_has_complete_patch`) no longer excludes content lines
that happen to start with `++`/`--` (e.g. `++counter;`): GitHub's per-file
`patch` field never carries unified-diff `+++`/`---` file headers, only hunk
headers and content, so that exclusion was misclassifying complete evidence
as unavailable. The production orchestration regressions
`test_controller_recovers_exact_paths_in_one_same_session_round`,
`test_completion_rejects_response_from_a_rotated_backend_session`,
`test_completion_round_preserves_prior_recovered_path`,
`test_completion_transitions_unavailable_path_to_recovered_with_new_finding`,
`test_bypass_cache_uses_genuinely_cache_bypassing_retrieval`,
`test_unresolvable_file_count_reaches_completion_but_blocks_final_pass`,
`test_stale_raw_diff_for_an_already_decided_file_is_rejected_at_finalization`,
`test_unresolvable_file_count_is_retained_as_diagnostic_alongside_a_demonstrated_finding`,
`test_irrelevance_with_negated_marker_in_an_earlier_clause_is_still_accepted`,
and `test_partial_changed_file_page_failure_retains_successfully_retrieved_evidence`
(all in `tests/test_adversarial_validator.py`), plus
`tests/test_gh_cache_pr_changed_files_pagination.py` (including its
production-typed-error and unrecognized-exception cases), prove these
boundaries; existing dashboard stage rendering remains generic.

## Implementation Slots panel (Issue #1993)

The main dashboard's Implementation Slots section is a separate
observation from the detail view's diagnostic trace: it projects
`ImplementationSlotRepository.snapshot()` (Issue #1992's coherent
read-only boundary) through `AutomationEngine.get_implementation_slot_snapshot`,
not the worker/queue state `get_status()` already reports. A persisted
execution, PR, or provider-session reference is recorded evidence of
ownership, not a claim that the owning process is currently running or
that a PR/session is still live -- the panel labels it as such rather than
inferring a running/completed/free state.

*   **Known vs. unavailable** are kept explicitly distinct, never coerced
    into a zero/free display: before any successful read, an unavailable
    observation shows only a diagnostic reason; after one, a later failure
    preserves the entire last-known snapshot (rows and counters together)
    with a stale indicator and an unchanged last-successful timestamp,
    never a partial mix of old rows and new counters.
*   **Writer contention**: observations read one atomically published file image
    without acquiring writer locks. Slow hierarchy admission can leave the
    published image unchanged but cannot make the panel unavailable. Pending
    admissions remain recorded evidence, not successful dispatch claims.
    `tests/test_implementation_slots.py::test_snapshot_reads_published_image_while_local_writer_holds_lock`
    and `tests/test_implementation_slots.py::test_snapshot_does_not_wait_for_another_process_store_lock`
    verify observations during local and cross-process writes.
    `tests/test_dashboard_slots_observability.py::test_empty_capacity_refresh_stays_known_during_writer_lock`
    verifies that the mounted panel continues showing a known 0/2 observation.
    This changes no admission decisions or structured trace events.
*   **Capacity honesty**: normal usage counts each non-emergency owner
    once regardless of how many executions/PRs/sessions it has recorded;
    emergency usage is reported separately and excluded from normal usage;
    usage above the configured limit is displayed, not clamped.
*   **Non-interference**: loading, refreshing, or navigating from this
    panel never issues a GitHub/provider request, a liveness probe, or a
    slot reservation/release/reconciliation call -- it is display-only.

Pure projection logic (`format_optional_bool`, `owner_row`, `summarize`,
...) lives in `dashboard_slots.py` and is unit-tested directly in
`tests/test_dashboard_slots.py`, independent of NiceGUI, matching
`dashboard_detail.py`'s existing split for the detail view.

Production-to-mounted-main-page regressions live in
`tests/test_dashboard_slots_observability.py`: real `ImplementationSlotRepository`
writes (admission, execution start/finish, PR/session membership, capacity
override, emergency admission, legacy/absent-field records, storage
read/parse failures) reach the mounted main page's actual `ui.timer`
callback, distinguishing production ownership, capacity/emergency honesty,
startup against the correctly-bound store, unknown-vs-empty, and
legacy/falsy-field observation without repair. Real-browser scroll/DOM/
non-blocking coverage (an unchanged tick, a membership-only update for one
owner, and a delayed observation boundary) lives in
`tests/test_dashboard_slots_scroll_stability.py`, mirroring the detail
view's own `test_dashboard_detail_scroll_stability.py` pattern.

This section does not add a new lifecycle/admission policy: the underlying
recorded meaning of an owner, an execution, or an admission flag is
entirely owned by `implementation_slots.py` and Issue #1992's snapshot
contract; this panel only renders that already-defined observation.

## Parent relationship transport failure and throttle isolation

Candidate evaluation retains a typed parent-read transport failure as deferred
pending Issue work and emits `issue.parent-reconciliation` with `DEFERRED`, the
original diagnostic, and delivery certainty. The shared outer boundary also
records untyped operational reconciliation failures as deferred. These reuse the
existing stage and execution outcome schema. Indeterminate delivery remains an
operational block rather than fabricated completion or an unsent retry.
`tests/test_dashboard_observability.py::test_parent_transport_failure_reaches_mounted_detail`
executes the real native-parent reconciliation wrapper, verifies no implementation
dispatch, and checks matching stage/execution identity and deferred outcomes in the
mounted detail view. The candidate boundary and durable certainty are covered by
`tests/test_pending_work_resumption.py::test_native_target_transport_failure_defers_candidate_without_dispatch`
and `test_unwrapped_parent_operational_failure_does_not_stop_candidate_worker`.

Classified transmitted parent GET throttles use this same production stage and
deferred outcome, with the throttle classification in `reason` and
`http_response_received` delivery. The parametrized mounted-detail test above
covers both transport uncertainty and a received primary throttle.
`tests/test_parent_transmitted_throttle.py::test_transmitted_parent_403_at_capacity_dispatch`
drives the production cached HTTP boundary and common capacity candidate route
with a quota-zero 403 and a distinct ordinary forbidden 403, then checks retained
deadlines and a fresh parent read through pending-work resumption. The existing
event schema is unchanged; a throttle is visible as unfinished evaluation and
never as successful relationship evidence or implementation permission.
The runnable regression includes a repeated received throttle followed by the
shared governor's longer unsent cooldown, and a secondary throttle whose positive
remaining quota must not turn the ordinary primary-reset time into a new wait.

Scheduler-admitted due work retains its claim through common admission instead of
being rejected again against wall time. The duplicate throttle intake guard is
limited to durable parent-reconciliation work, leaving generic repository pending
work under its normal scheduler. This adds no trace schema or stage: a resumed
evaluation uses the existing current-readiness outcome rather than a fabricated
`evaluation_failed` from clock disagreement. Runnable coverage is in
`tests/test_repository_pending_work_adoption.py::test_default_routing_places_each_obligation_in_its_own_store_only`
and `tests/test_parent_throttle_pending_claims.py`, including reopened-store due
claims, interrupted recovery, unclaimed-origin controls and scope isolation.
`test_retained_owner_parent_generation_preflight_isolates_transport_failure`
reproduces the retained-owner generation check through relationship preflight,
family refresh, and the failing native-parent read, verifying that the existing
provider session and occupied implementation slot survive.
Run `bash scripts/test.sh tests/test_pending_work_resumption.py tests/test_dashboard_observability.py`.

## Startup PR ownership lookup recovery

Startup PR ownership discovery preserves typed GitHub lookup failures instead
of wrapping them as owner-resolution defects. The existing secret-safe GitHub
request diagnostics retain `transport_failure` and delivery certainty, and the
startup warning reports the retained pending-work reason and eligibility. This
is repository recovery, not an entity execution: no new entity trace, stage,
outcome, or schema is introduced. Existing pending-work status reports the
`startup-reconciliation` obligation and operational block for indeterminate
delivery; the implementation-slot panel keeps its recorded occupied capacity.
`tests/test_pending_work_resumption.py::test_startup_owner_lookup_transport_failure_is_retained_and_resumed`
drives real owner resolution, durable startup deferral, and the startup stage
handler for both closing directives and branch markers, checking incomplete
recovery, retained capacity, and successful membership discovery on retry.
Run `bash scripts/test.sh tests/test_pending_work_resumption.py tests/test_implementation_slots.py`.

The non-throttle startup error regression additionally enters the actual
`start_automation` lifecycle, production ownership discovery, strict enumeration,
registered startup handler and durable scheduler using controlled HTTP 404/503,
429 and secondary-limit 403 responses. Non-throttle observations retain the
existing `evaluation_failed` operational block without spending throttle retries;
the startup warning truthfully reports no automatic retry and safe operator
guidance. `pending-work list` retains the sanitized classification/status in
`last_error`; the existing dashboard pending-work snapshot reports the blocked
reason and zero deadline. The reachable dashboard never implies that startup is
complete or that occupied capacity was released. Available and malformed-page
controls preserve the success and fail-closed paths, and the official selected
retry restores startup after correction without altering another obligation.
These are repository lifecycle diagnostics, so no entity trace emission, origin,
stage, outcome or schema changes are needed. Run
`bash scripts/test.sh tests/test_startup_pending_remote_errors.py tests/test_github_pending_work.py`.

The same lifecycle regression now reopens retained startup rows before boot:
remote/authentication/forbidden/indeterminate/exhausted blocks and future
deadlines send no new request merely because the controller restarted. Due,
interrupted and officially selected work still reaches the registered recovery
handler without duplicate enumeration, including a barrier-controlled completion
during the initial pending-row read. The last permitted throttle attempt retains
the prior count and exhausts without another automatic attempt. Existing status,
occupied capacity and startup warnings remain the repository-level evidence;
there is no new entity trace or dashboard schema. Controlled 503 responses with
ordinary `errors` and Retry-After now stay `remote_error` in the existing request
diagnostic event rather than claiming secondary throttling. Successful-HTTP
GraphQL throttle and true HTTP 403/429 controls are in
`tests/test_github_request_outcomes.py`.

The due and selected-malformed cases in
`tests/test_startup_pending_remote_errors.py` drive an actual HTTP-200 invalid
listing through the strict reader, registered startup handler, scheduler and
durable store. Repeated due scans and generic wakes send no further requests
after the same obligation becomes `evaluation_failed`; startup remains
incomplete, worker lanes stay closed and capacity remains owned. The HTTP
diagnostic correctly remains `success`, while the semantic pending-work block
keeps the unfinished effect and throttle count with a zero deadline and safe
operator guidance. Correction plus the official selected retry completes a fresh
enumeration. Fresh-inline invalid listings still propagate; handler controls in
`tests/test_worker_startup_failure.py` prove that unrelated implementation,
storage, transport and governor errors retain their existing paths. No new
event schema, entity execution or dashboard projection is introduced.

## Codex quota transport

Fresh ordinary accounting setup or registration refusal before callback entry
reports `issue.dispatch.codex-cloud` / `DEFERRED` with `provider_started=false`
and reason `accounting refused before fenced entry`. The dispatch guard remains
suppressing because accounting is incomplete. Run
`tests/test_ordinary_cloud_role_conflict.py::test_fresh_accounting_refusal_precedes_publication`
for both refusal boundaries.

A managed explicit retry whose own unpublished role is withdrawn after
accounting setup refusal emits the same deferred accounting reason after exact
settlement. Only the rejected retry is released. Run
`tests/test_ordinary_cloud_retry_publication.py::test_nonconflicting_retry_setup_refusal`
with no predecessor and with a previously withdrawn role.

A distinct active implementation role can block ordinary submission. After
exact release, `issue.dispatch.codex-cloud` reports `DEFERRED` with
`provider_started=false` and reason `implementation publication role already owned`.
The Issue detail diagram shows Codex Cloud dispatch as deferred. This result
applies only to the rejected invocation and carries no read cooldown.
An ordinary legacy-only retry reaches this fence even with an earlier
reservation. An altered claim remains indeterminate. Run
`bash scripts/test.sh --ci-tests-only tests/test_ordinary_cloud_retry_publication.py::test_ambiguous_prior_stops_retry_before_accounting tests/test_ordinary_cloud_role_conflict.py::test_changed_retry_claim_cannot_be_settled_as_unsent`.
Run `tests/test_ordinary_cloud_role_conflict.py::test_lost_submission_then_distinct_unsent_retry`
to check the engine event and mounted detail after a synthetic lost response.

Ordinary managed Codex Cloud Issue read cooldowns proven to precede submission
emit `issue.dispatch.codex-cloud` / `DEFERRED`, with reason
`github read deferred before submission`, `phase=provider-entry` or
`phase=fenced-revalidation`, and the effective Unix `retry_at`. The guard retains
the structured wait across restart; early reevaluation never sends. These facts
describe a pre-submission deferral, not accepted Cloud work or an operator retry.
Guard persistence uses additive, exact-incarnation side evidence without altering
the deployed handoff row schema. This storage correction is observability-neutral:
qualified waits still expose the same deferred result, phase and effective
deadline; accepted/unknown or changed rows still suppress replacement. It adds
no trace stage, processing origin, outcome or dashboard field. The exact old/new
store round trips in `tests/test_issue_dispatch_shared_version_store.py` verify
that behavior, while the ordinary worker/refill trace regressions below retain
the production-to-view checks.
Failed exact settlement, generic errors and lost submission responses retain
unknown delivery and do not emit this proof-bearing deferred event.
The Issue service also emits the existing `issue.implementation-not-started`
receipt with `provider_started=false`, preserving semantic start history and
the slot's accounting. It does not emit a slot-release claim for this wait.
After the actual queue write, `issue.dispatch.read-wait` records a deferred
scheduling execution with origin `issue-provider-read-wait`, reason
`issue_provider_read_deferred`, phase, effective `retry_at`, logical attempt,
execution incarnation and `effect=scheduling-only`. The effective deadline
includes any stricter native queue bound. This event is neither specification
intake nor provider acceptance. The original processing error stays visible in
the worker's deferred diagnostic. A failed worker wait write instead emits
`worker.failure-backoff` / `FAILED` with `retry_state_persistence_failed`, stops
the worker and retains its claim; no successful scheduling event is emitted.
Refill/pending-work handoff failures retain their existing intervention barrier
and unfinished pending effects. `tests/test_ordinary_cloud_read_wait_worker.py`
drives both production sites through native invalidation, worker, reopened
stores and scheduler selection, reads the committed scheduling facts, and checks
failed persistence and generic/lost-response negative controls. This uses the
existing generic stage/fact rendering; no dashboard schema or global cadence
changes.
`tests/test_ordinary_cloud_read_deferral.py::test_typed_read_wait_reopens_then_sends_once_through_ordinary_admission`
drives both production sites and reads the execution-scoped stage facts before
checking the early wait and subsequent single accepted send. The same module's
negative cases exercise the real guard and stores for failed settlement and
unresolved delivery. Existing stage rendering displays the deferred outcome and
facts without a dashboard schema change; the queue scheduling origin is
documented separately above.
`test_normal_engine_reopens_semantic_ownership_after_unsent_read` in the same
module enters through the full ordinary engine on each pass and verifies the
durable semantic non-start receipt is consumed only by an admitted send;
`test_normal_reentry_rechecks_provider_admission_and_active_execution` checks
that current provider and active-owner gates still refuse replacement.

Codex quota reads use the app-server account API. This transport change does not
introduce a new processing origin, provider dispatch, durable resumption path, or
trace schema: quota retrieval still feeds the existing eligible, insufficient, and
retrieval-failed branches. API-key fallback now requires a confirmed account type;
unknown authentication takes the existing retrieval-failed branch. Cloud admission
still emits `issue.dispatch.codex-cloud` with a deferred usage-limit outcome when
quota cannot authorize submission. Dashboard rendering and production emissions
therefore need no new stage or field for the transport itself.

`tests/test_codex_app_server.py`, `tests/test_codex_usage_checker.py`, and
`tests/test_quota_selector.py` exercise the new read boundary and its decisions;
`tests/test_dashboard_observability.py::test_codex_app_server_failure_remains_deferred_in_detail_view` drives the real Cloud admission path from a failed account read to the mounted detail view and asserts that no task or comment is sent.

Codex pair admission gates new submissions after retained receipt/run recovery.
Recovery without a current pair restores the existing duplicate-suppression
`issue.dispatch.codex-cloud` / `SKIPPED` event for ordinary accepted runs; retry
reconciliation keeps its original receipt and structured acceptance outcome.
This correction adds no origin, provider route, event field or renderer behavior.
The missing/invalid-pair retry boundary also disables new creation atomically
inside the claim transaction. Its concurrent-unsent regression in
`tests/test_codex_cloud_pair_recovery.py` asserts no attempt allocation, role
reservation or client entry; this guard emits no new trace stage or schema.
The quota and slot-cleanup detail-view tests above and
`test_cloud_submission_slot_cleanup_reaches_detail_view` supply an explicit
resolved pair so their production paths reach the intended submission outcomes.
Run those two tests plus `tests/test_codex_cloud_pair_recovery.py` for deterministic
coverage of the existing dashboard contract and no-send recovery. See
[workflow role bindings](client-features/workflow-pr-role-bindings.md).

Managed explicit legacy Codex Cloud retry attempt comments are best-effort
display. An unconfirmed comment now logs a warning and permits an otherwise
authorized dispatch using the journal's allocated number. The existing
`issue.dispatch.codex-cloud` producer still reports the actual accepted,
unknown, failed or deferred provider result; a failed comment supplies no
acceptance or ownership evidence. No trace schema, processing origin, provider
route, or dashboard rendering changes. The runnable
`tests/test_managed_codex_retry_attempt_projection.py` asserts accepted production
trace emission after a failed comment, exact durable attribution and replay,
and no sends through required admission/allocation/ownership failures. See
[durable retry handoffs](client-features/durable-explicit-retry-dispatch-handoffs.md).

## Production-origin coverage inventory

CI correlation supersession is covered by
`tests/test_ci_webhook_intake.py::test_ci_drain_survives_delivery_during_lookup_and_promotes_other_prs`
and `test_superseded_correlation_preserves_delivery_and_retry_across_restart`.
A new delivery during SHA lookup retains the pending correlation, discards the
stale lookup result, and lets independent PR batches proceed. This is trace-neutral:
correlation occurs before an entity execution is opened, and its existing durable
invalidation path still creates the worker execution and emits PR processing
stages. The controller logs supersession instead of false correlation completion;
no CI verdict, completed implementation, or synthetic dashboard execution is emitted
from a webhook or lookup. Run these regressions with
`bash scripts/test.sh tests/test_ci_webhook_intake.py tests/test_dashboard_observability.py`.
The related supervisor-cancellation regression is
`tests/test_graceful_shutdown.py::test_supervisor_cancellation_waits_for_owned_work_then_stops_caller`.
Owned local work still reaches its real boundary before cancellation propagates;
the existing worker cancellation and durable-claim cleanup paths remain the
authority. This creates no new execution origin or trace schema, and an explicit
graceful drain still finalizes its result through the existing checkpoints.

Cloud submission rejection is covered by
`tests/test_dashboard_observability.py::test_cloud_submission_slot_cleanup_reaches_detail_view`.
It drives ordinary and high-score Cloud routing through the real submission
journal and slot cleanup, checks capacity availability independently, and mounts
the resulting detail view. The `issue.cloud-submission-slot-release` stage reports
`slot_released=true` with `completed` only after atomic removal; retained work
reports `slot_released=false` with `deferred`. Accepted and indeterminate
submissions do not enter this cleanup path. A completed cleanup stage describes
capacity recovery, not successful implementation; dispatch remains deferred.

Live durable candidates are served by dedicated Issue and PR worker pools,
each with MAX_CONCURRENT_TASKS workers, preserving arrival order within each
priority and type. The dashboard queue snapshot groups PRs first for display;
it does not imply a cross-pool execution order or that processing has started.
Worker IDs remain unique across pools. This scheduling change is trace-neutral: processing origins, execution
scope creation, admission gates, and terminal emissions are unchanged, and an
already running Issue is not interrupted. The real enqueue/worker/restart and
queue-status contract is covered by
`tests/test_candidate_queue.py::test_durable_prs_overtake_issue_backlog_without_losing_generations`.
Independent progress while either lane is busy is covered by
`tests/test_candidate_queue.py::test_dedicated_workers_progress_while_other_type_is_busy`;
cancellation without consuming another lane is covered by
`tests/test_candidate_queue.py::test_typed_queue_waiters_cancel_without_consuming_other_lane`.

Authoritative-refresh admission deferrals remain before candidate processing and
therefore do not open or finish an implementation execution. This is deliberately
trace-neutral: the existing durable-invalidation-worker origin begins only after a
current authoritative candidate exists, so representing a definitely-not-sent read
as a successful, failed, or completed execution would invent an outcome. The durable
reason, API origin, generation, and deadline are operational queue diagnostics, and
`tests/test_entity_invalidation.py::test_worker_persists_real_strict_refresh_deferral_without_candidate_error`
drives the production worker and strict-read adapter and verifies that processing is
not dispatched.

The `specification-intake` pending-work stage retains target Issue read failures from ordinary and capacity-refill intake. Its diagnostic records the Issue, API origin, delivery certainty, and retry deadline. `tests/test_pending_work_resumption.py::test_native_target_recheck_retains_admission_deferral` exercises bare and wrapped unsent deferrals when an operation checks the target Issue. `test_native_target_transport_throttle_is_retained_across_intake_origins` checks received throttles through both ordinary and refill dispatch.

The initial strict target snapshot in common Issue dispatch now retains the same
typed, definitely-not-sent Governor refusals before any implementation effect.
This is observability-neutral: it reuses the existing `Deferred` disposition,
`issue-processing` pending-work identity, and structured operational diagnostic
without adding an origin, event field, or dashboard renderer. Runnable coverage
in `tests/test_pending_work_resumption.py::test_initial_dispatch_snapshot_retains_supported_admission_deferral`
asserts the diagnostic and durable handoff, while
`test_initial_dispatch_snapshot_does_not_reclassify_unsupported_refusal` guards
the failure/deferred distinction.
`test_future_retained_deadline_blocks_duplicate_common_dispatch` and
`test_future_retained_deadline_blocks_capacity_refill_before_strict_read`
verify that worker and refill wakes do not create an early strict-read trace or
alter the durable deadline. `test_due_resumption_preserves_effects_after_later_snapshot_failure`
keeps the pending effects visible under distinct non-automatic authentication
and evaluation-failure blocks after a resumed-evaluation failure,
and `test_ordinary_worker_reports_retained_issue_as_deferred` verifies the
existing worker trace uses the deferred outcome instead of a generic failure.
`test_future_retained_deadline_blocks_invalidation_worker_before_strict_read`
drives durable-notification intake and verifies it is retained at the same
deadline before target refresh, dependency evaluation, or stage routing.

Shared-governor incarnation ownership changes the existing HTTP admission gate but is
dashboard-observability neutral. Governor admission still occurs before an Issue or PR
processing execution outcome becomes known, and the durable pending-work paths still
record the same typed deferral; emitting a dashboard completion or failure for live-owner
contention or orphan recovery would invent business progress. Secret-safe operational
diagnostics and the SQLite state are the appropriate evidence. The production-boundary
regressions are `tests/test_github_request_governor.py`, while
`tests/test_entity_invalidation.py::test_worker_persists_real_strict_refresh_deferral_without_candidate_error`
continues to cover the unchanged trace handoff.

Controller authentication clients selected before engine construction now resolve the
current governor at each send. Exact-scope credential reuse avoids repeated successful
App verification/installation/mint diagnostics when CI and PR reads alternate scopes;
it does not create entity progress or certify any business read. Cold authentication
requests refused during cooldown retain the existing secret-safe HTTP/governor diagnostics
and the typed, definitely-not-sent `rate_limit_cooldown` deferral with its retry deadline,
including expired credential checkout and the CI status caller's credential selection.
Genuine HTTP/malformed authentication failures remain sanitized. Cached credentials still
reach the ordinary business-request gate and the same typed deferral. No entity
trace event, dashboard outcome, projection field or durable-resumption schema changes:
the change closes an HTTP admission timing gap rather than introducing a processing stage.
The production-to-view contract therefore needs no new dashboard emission. Runnable
mocked-HTTP coverage (including refusal without a wire send and response/failure settlement)
is `bash scripts/test.sh --ci-tests-only tests/test_github_controller_auth.py tests/test_github_request_outcomes.py`;
specifically `test_scope_cache_and_auth_http_remain_governed_during_cooldown` and
`test_late_bound_auth_transport_keeps_each_attempt_observation_pair`. The former covers
cold, warm and expired exact scopes through the production GitHubClient adapter and
prevents CI observation after pending credential checkout; the latter retains attempt
settlement coverage. `test_app_checkout_keeps_genuine_request_failures_sanitized` covers
the unchanged genuine rejection/malformed response boundary.
The short first-use initialization lock and same-instance contention retry are likewise
trace-neutral: they occur inside the existing HTTP governor boundary and neither create
an entity execution nor alter the typed pending-work handoff. The runnable production
boundary checks are
Issue #2230 consumes that attribution to project the verified task link into
the authoritative PR body. Confirmed-present, confirmed-updated, deferred,
unavailable, and failed publication are returned as ordinary PR-processing
actions; they do not add a provider route, task outcome, trace stage, or
structured event field, so the dashboard continues to use the existing PR
processing projection. `tests/test_codex_pr_attribution.py` drives the strict
GitHub read/update boundary, stale-body preservation, equivalent-link
idempotency, ambiguous-write restart recovery, and the no-verified-origin
control. Run `bash scripts/test.sh tests/test_codex_pr_attribution.py` for this
production-to-action boundary.

`tests/test_github_request_governor.py::test_simultaneous_first_use_converges_and_preserves_live_request`
and `tests/test_github_request_governor.py::test_pre_schema_pragma_contention_recovers_same_governor_instance`.

These are collected pytest node IDs, not future test plans. Producer tests assert
business results/effect counts and the real structured snapshot. The joined tests
also mount and refresh the detail view from that snapshot.

| Production origin | Runnable checks |
| --- | --- |
| Shared GitHub admission queue (operational gate; no entity execution) | `tests/test_github_request_governor.py::test_separate_process_waiters_take_capacity_in_registration_order`; `tests/test_github_request_governor.py::test_queue_diagnostics_report_unsent_lifecycle_with_attempt_and_owner`; `tests/test_pending_work_resumption.py::test_wrapped_reconciliation_admission_deferral_is_durably_retained` covers the existing `Deferred` result and durable handoff for `admission_queue`, without inventing task completion. |
| Cached negative Issue admission, before strict refresh or family enumeration | `tests/test_dashboard_observability.py::test_cached_terminal_refusal_reaches_mounted_detail_without_github`; `tests/test_issue_admission_cache.py::test_worker_acknowledges_terminal_refusal_without_strict_refresh_or_validation`; `tests/test_issue_admission_cache.py::test_worker_cancels_waiting_refresh_when_webhook_supplies_refusal` verifies an unsent initial refresh is cancelled when negative evidence arrives, and that evidence removed before acknowledgment cannot authorize or complete work; `tests/test_issue_admission_cache.py::test_completed_contract_refusal_is_reused_until_webhook_then_strictly_refreshed` |
| Codex Cloud quota acquisition and admission | `tests/test_dashboard_observability.py::test_codex_app_server_failure_remains_deferred_in_detail_view` |
| Standalone sibling-dependency admission (empty vs nonempty declaration) | `tests/test_dashboard_observability.py::test_standalone_dependency_gate_reaches_mounted_detail_view` |
| Explicit owner Objective scope request/decision | `tests/test_objective_scope_workflow.py::test_requested_preflight_and_accepted_decision_reach_mounted_issue_detail` drives verified Issue comments through `github-objective-scope`, the durable preflight/decision store and the mounted detail; pending assessment is DEFERRED and accepted evidence is COMPLETED, without a semantic-review or implementation success claim. |
| Normal/explicit Issue processing and pre-worker admission | `tests/test_decomposition_validation_lifecycle.py::test_signed_owner_family_resumes_with_member_evidence_before_dispatch` covers confirmed member evidence and a pending Objective reaching the existing readiness stage and mounted detail; `tests/test_dashboard_observability.py::test_issue_admission_reaches_mounted_detail_view`; `tests/test_dashboard_observability.py::TestNewOriginCoverage::test_explicit_single_target_origin_is_recorded`; `tests/test_issue_production_instrumentation.py::TestPreAdmissionGateVisible::test_author_disallowed_issue_records_skip_without_dispatch` |
| Normal/explicit PR processing | `tests/test_dashboard_observability.py::test_pr_admission_reaches_mounted_detail_view`; `tests/test_pr_production_instrumentation.py::TestPrAdmissionGateVisible::test_author_disallowed_pr_records_skip_without_dispatch`; `tests/test_pr_production_instrumentation.py::TestPrAdmissionGateVisible::test_dependency_bot_pr_admission_records_skip_without_dispatch` (Issue #1995: the common `pr.dependency-bot-admission` gate, reached by every PR-processing origin, not only the `_get_candidates` prefilter) |
| Controller-published Cloud CI repair | `tests/test_cloud_pr_followup.py::test_outliner_6282_ordinary_ci_admission` replays the failed-CI PR through ordinary worker ingress, the native metadata refresh and the final CI authority read. Verified Controller publication reaches `pr.repair-delegation` with `admission_status=admitted` and the durable job ID before provider entry. Early identity refusals appear in `pr.origin-validation`. Refused final offers report `admission_status=deferred` in `pr.repair-delegation` and leave no repair handoff. The runner cases continue through the same job to the simulated provider command. The runner refuses a legacy offer with missing or contradictory native author data. A pre-entry runner refusal retains the job for retry through the existing authorization checkpoint, and a late author change prevents a Cloud send. Run `bash scripts/test.sh --ci-tests-only tests/test_cloud_pr_followup.py::test_outliner_6282_ordinary_ci_admission`. |
| Individual/decomposition validation jobs | `tests/test_dashboard_observability.py::test_standalone_dependency_gate_reaches_mounted_detail_view` drives the real standalone worker and lifecycle for fresh model evaluation, stored-decision reuse, and a local-only Objective-integrity result; `tests/test_specification_validation_lifecycle.py::test_async_logical_owner_allows_changed_generation_validation` drives retained provider ownership through production reevaluation; `tests/test_specification_validation_lifecycle.py::test_exact_caller_manifest_binding_prevents_same_markdown_reuse_across_restart` proves that distinct caller manifests cannot share an otherwise identical individual-review decision; `tests/test_issue_review_service.py::test_closed_child_is_decomposition_context_but_not_an_individual_review_gate` proves closed children remain in decomposition evidence without creating an individual job; `tests/test_issue_production_instrumentation.py::TestValidationJobsGetTheirOwnExecutionIdentity::test_traced_validation_job_does_not_borrow_ambient_worker_scope`; `tests/test_issue_production_instrumentation.py::TestValidationJobsGetTheirOwnExecutionIdentity::test_disabled_decomposition_validation_is_distinguishable_from_blocked`; `tests/test_dashboard_observability.py::TestOutcomeMatrixCoverage::test_queued_validation_is_distinguishable_from_disabled_and_blocked`; `tests/test_dashboard_observability.py::TestJoinedProductionToView::test_validation_scheduler_job_is_a_distinct_execution_from_the_worker` covers the parent/direct-child scheduler and mounted detail callback. Producers have separate execution identities; caller observations reference the exact decision identity, which now includes the ordered authoritative manifest binding. Reused and local-only lifecycle decisions are labeled by evaluation source, and disabled bypasses remain observations rather than fresh model executions. Closed-subject exclusion occurs before a job exists, so it emits no fabricated review PASS/READY event and requires no dashboard schema or projection change. Evidence is process-local and is not restart-readable review history. |
| Issue pending-work resumption | `tests/test_issue_production_instrumentation.py::TestDurableResumptionCreatesAnotherExecution::test_resumption_origin_and_identity_differ_from_a_fresh_evaluation` |
| Validation-publication resumption | `tests/test_dashboard_observability.py::TestNewOriginCoverage::test_validation_publication_resumption_origin_is_recorded` (drives `_ValidationPublicationStageHandler` and reads the real `TraceCollector` snapshot back); `tests/test_validation_publication_resumption.py::test_validation_publication_stage_handler_resumes_after_restart_without_readiness_label` (same production handler, asserts the durable-effect/no-duplicate-delivery contract rather than the diagnostic trace) |
| Decomposition-publication resumption (Issue #2026) | `tests/test_decomposition_validation_publication_resumption.py::test_decomposition_publication_stage_handler_resumes_after_restart` (drives the new `_DecompositionPublicationStageHandler`, registered on its own `DECOMPOSITION_PUBLICATION_STAGE`, through the same `origin="decomposition-publication-resumption"` trace scope as the specification handler; asserts the durable per-effect completion contract). Before Issue #2026 the decomposition (parent-set) BLOCKED route did not participate in the pending-work store at all, so an interrupted findings comment or readiness withdrawal for a parent submission had no resumption path or trace emission; this closes that gap without changing the specification-route emission. |
| Submitted-parent durable child handoff | `tests/test_dashboard_observability.py::test_daemon_parent_child_handoff_reaches_mounted_detail` verifies independent durable child work and a deferred hierarchy stage in the mounted parent detail view; `tests/test_decomposition_validation_lifecycle.py::test_daemon_parent_queues_all_open_children_without_inline_dispatch` verifies coalescing and restart for worker, refill and pending-work origins. |
| PR pending-work resumption | `tests/test_pr_production_instrumentation.py::TestPrResumptionSupersededHead::test_pending_work_resumption_records_superseded_on_changed_head`; `tests/test_dashboard_observability.py::TestJoinedProductionToView::test_pr_pending_work_resumption_reaches_detail_view_as_superseded` |
| Merge-operation resumption | `tests/test_pr_production_instrumentation.py::TestMergeOperationResumeSupersededHead::test_merge_operation_resumption_records_superseded_on_changed_head`; `tests/test_dashboard_observability.py::TestJoinedProductionToView::test_merge_operation_resumption_reaches_detail_view_as_superseded` |
| Asynchronous PR adversarial validation | `tests/test_dashboard_observability.py::TestNewOriginCoverage::test_asynchronous_pr_adversarial_validation_origin_is_recorded` (drives `_handle_pr_merge` through the real `AdversarialValidationScheduler` admission and reads the real `pr.adversarial-validation` event back; `test_take_pr_actions_preserves_structured_adversarial_failure` mocks `_handle_pr_merge` itself, so it does not exercise this emission) |
| Codex Cloud failed-correction redelivery generation | `tests/test_adversarial_validation_pr_flow.py::TestAdversarialValidationCodexFeedback::test_codex_completed_turn_redelivers_failed_correction_once_after_restart`, `test_rejected_failed_correction_retains_first_observed_generation_when_later_turn_appears`, `test_codex_batch_keeps_each_findings_own_remediation_baseline`, `test_initial_provider_receipt_recovery_does_not_satisfy_later_generation`, and `test_accepted_validation_snapshot_survives_initial_thread_lookup_failure`, plus `tests/test_codex_wham_client.py::TestCodexWhamClient::test_provider_newest_first_history_uses_timestamp_order_for_both_selectors` (use the production routing/client and provider-shaped WHAM boundaries to verify validation association, chronological ordering, immutable selected generations, per-finding baselines, crash-window receipt recovery, failed routing, and duplicate suppression). The route retains the existing `Cloud Task Adversarial Feedback` event schema and emits it only after confirmed follow-up delivery. |
| Material test-oracle gap reconciliation | `tests/test_adversarial_test_oracle_gaps.py::test_same_head_addressed_gap_thread_persists_before_unrelated_inconclusive_resolution` covers omitted and explicit-OPEN response variants and reopens the durable reviewer store before the external thread-resolution boundary. `test_recorded_gap_compact_and_replaced_scope_hydrate_the_same_canonical_record`, `test_recorded_gap_references_reject_unknown_conflicting_and_ordered_duplicates`, and `test_equivalent_recorded_gap_duplicates_consolidate_without_order_effects` cover canonical ID hydration plus fail-closed references and duplicate ordering. This changes response admission and the reconciled validation outcome but introduces no processing origin or structured event field; accepted results still use the existing `pr.adversarial-validation` emission, and rejected references still use the existing `Adversarial Validation Parse Failure` diagnostic consumed by the dashboard. |
| Operator follow-up to stopped Cloud PR CI repair (#3483) | The explicit PR target keeps the existing `pr.implementation-admission` and `pr.repair-delegation` stages. A busy owner or unsettled repair defers implementation admission. Once reserved, follow-up refusals emit repair delegation with `admission_status=deferred`, the selected stopped job ID and the reason. Successful admission uses the ordinary `admission_status=admitted` event and successor job ID. The dashboard uses the existing stage detail and runner delivery evidence. PR closure, a changed base, or a moved head ref during the historical native turn read leave the admitted job without a send intent or a provider start. An existing checkout lock refuses the command before authentication or stage recording. Run `bash scripts/test.sh --ci-tests-only tests/test_cloud_pr_followup.py::test_outliner_6282_ordinary_ci_admission` for the ordinary and production CLI replays. |
| Operator follow-up in a retained OpenSandbox PR session (#3567) | The CLI refuses a disabled recorded backend before starting PR admission. It uses `pr.repair-delegation` for exact-head and base refusals and the admitted successor job. The runner emits `llm.local-execution` in the same `pr.execution`, with the recorded `codex-opensandbox` backend, `invocation_mode=continuation`, and the successor execution incarnation. The PR detail shows admission and continuation in the same attempt. Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_session_publication.py -k 'operator_followup or operator_repeat'` to replay exact-head and CI-authority refusals, an empty operator turn, ordinary duplicate refusal and same-thread manual continuation. |
| Operator PR repair backend selection (#3577) | The durable admission emits `pr.repair-delegation` with the selected alias. OpenSandbox emits `llm.local-execution` in the same `pr.execution` with backend type `codex-opensandbox`, the admitted execution incarnation and invocation mode `fresh` or `continuation`. The explicit result includes the actual editor and model for verified terminal replies. Lost final receipt readback preserves the completed turn when the broker has the exact acknowledgment and confirmed pause. Acknowledged terminal turns retain their same-head receipts. A contradictory `NO_CHANGE` settles the job as failed, and a definite startup refusal emits failed execution with its broker diagnostic. Confirmed merge emits an authorized or pending native PR cleanup effect in `pr.merge-delivery`, including retired or retained PR siblings linked to the merged head by verified native or synchronous publications. Readback of a lost startup-refusal reply preserves the failure diagnostic and cleanup identity even while pause is pending. Cleanup requires authenticated readback of confirmed pause. Managed Issue cleanup also accepts verified one-shot publication lineage after canonical delivery. Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_continuous.py::test_operator_resubmission_starts_fresh_pr_assignment tests/test_z_local_ci_repair_job.py::test_resubmitted_ci_repair_uses_only_selected_synchronous_factory` for paired worker and broker framing, retry after explicit refusal, same-head contradiction, ordinary continuation after native or synchronous one-shot publications including a restored tree, exact cleanup after one-shot or ordinary successor merges, delayed pause recheck and chained alias resolution. |
| Effective review decision application (issue #2403) | `tests/test_effective_decision_pr_flow.py` drives `_handle_pr_merge` end to end with the production Strong acceptance path, the real `run_adversarial_validation` parse, the real `GitHubAppReviewer` over a recording HTTP transport and the provider/local-execution boundary: `test_contradictory_raw_pass_becomes_actionable_repair_and_never_approves` (local and cloud origin), `test_saved_pass_never_clears_an_open_accepted_finding_and_pending_work_reaches_its_route_once` (automatic, single-PR and `--force`), `test_race_with_a_newly_accepted_blocker_is_rejected_then_consumed_as_a_test_repair`, `test_newer_registered_attempt_stops_the_old_participant_and_a_fresh_read_cannot_restore_its_authority`, `test_repaired_head_closes_the_finding_through_the_ordinary_producer_before_any_pass_exists`, `test_completed_no_change_at_the_same_head_converges_or_retains_the_same_blocker`, the three interruption-boundary tests, the unavailable-route/quota/exhausted-allowance tests and `test_genuinely_ambiguous_association_spends_one_focused_attempt_per_evidence_revision`. No processing origin or admission gate is added. The existing `pr.adversarial-validation`, `pr.repair-delegation`, `pr.ordinary-closure` and `pr.review-thread-closure` events gain a `review_disposition` fact (`CORRECTIVE_HANDOFF`, `CORRECTION_WAITING`, `RECONCILIATION_WAIT`, `OPERATIONAL_FAILURE`, `REVIEW_VERIFIED`), repair delegation also carries `handoff`, `wait_reason` and `blocker_ids`, and a new `pr.merge-completion` event (`MERGE_COMPLETED`) is recorded only when the merge is confirmed, so an enqueued repair, a refused approval, a COMMENT or a raw PASS is never rendered as completion. The durable decision record is `~/.auto-coder/<repo>/effective_review_decisions.json` (a resumption path consumed by the existing PR processing origin). |
| Adversarial gap-state acceptance fence | `tests/test_adversarial_validation_pr_flow.py::TestAdversarialValidationPRFlow::test_forced_only_retry_runs_for_an_already_validated_head` (registers a newer attempt before the owning serialized application boundary and proves the stale reviewer checkpoint is not saved or published). `tests/test_effective_decision_pr_flow.py::test_checkpoint_write_preserves_result_and_returned_disposition` runs the real validator with failing and successful checkpoint saves: persistence failure retains the original normalized PASS and checkpoint proposal, records attempt `AWAITING_ACCEPTANCE`, emits deferred `pr.adversarial-validation` with `effect=validation-result-retained` and a retry deadline, and returns `RECONCILIATION_WAIT` with no review publication, correction or merge. The successful control reaches the final merge boundary. `tests/test_pr_adversarial_review_audit.py::TestStaleHeadPublicationAndRestart::test_head_observation_failure_before_durable_acceptance_appends_pending_effect` verifies that unavailable HEAD confirmation appends a non-authorizing pending audit effect with the same retry obligation while preserving the native verdict. |
| Deferred PR validation result acceptance | `tests/test_deferred_pr_validation.py` drives the real PR coordinator, validator parse, attempt registry and publication boundary through post-model GitHub refusal and reconstructed same-attempt resumption. It verifies one model invocation, retained retry timing, no effects while unavailable, current-input invalidation and mounted Decision Log facts. `tests/test_deferred_pr_validation_store.py` checks durable normalized result/checkpoint recovery and exact-attempt retirement. The existing `pr.adversarial-validation` stage emits deferred `validation-result-retained` and `validation-result-resumed`, or superseded `validation-result-superseded`; facts retain the attempt, head, reason and retry time. `tests/test_ordinary_publisher_identity.py` also preserves the original pending result and publisher binding when publication identity cannot be confirmed, with a specific publisher-pending diagnostic and no new effects. No new provider execution or effect completion is inferred from retention/resumption. |
| PR adversarial-validation backend exhaustion (`EXHAUSTED`) | `tests/test_adversarial_validation_config.py::TestResolveAdversarialValidationAvailabilityExhaustion` (candidate-route classification: whole-set exhaustion, disabled/incapable exclusion, non-quota unavailability, quota-unknown/runnable fallback, missing-reset-time cooldown); `tests/test_adversarial_validator.py::TestRunAdversarialValidation::test_run_adversarial_validation_reports_exhaustion_instead_of_blocked` (fresh selection surfaces `EXHAUSTED` instead of the generic `BLOCKED`); `tests/test_adversarial_validation_pr_flow.py::TestAdversarialValidationPRFlow::test_fresh_exhaustion_publishes_exhausted_and_does_not_merge`, `test_exhausted_same_sha_not_due_skips_revalidation`, `test_exhausted_same_sha_due_triggers_automatic_retry_without_force`, and `test_exhausted_retry_superseded_by_newer_attempt_performs_no_publication` (drive `_handle_pr_merge` end to end: publication, fail-closed non-merge, same-HEAD dedup while not due, the automatic due retry without `--force`, and supersession of a pending retry by a newer same-HEAD attempt). `EXHAUSTED` reuses the existing `pr.adversarial-validation` event schema; the new distinguishing signal is `Outcome.DEFERRED` (instead of `Outcome.BLOCKED`) plus a `retry_not_before_epoch` metadata field, and the retry-not-before time itself is carried durably in the published comment/review body rather than in a new local store, so it survives restart without a bespoke schema addition. |
| Forced same-head admission past the unresolved-thread gate (issue #2106) | `tests/test_adversarial_validation_pr_flow.py::TestClaimedReviewThreadValidationFlow::test_forced_revalidation_reaches_validation_despite_same_head_error_and_unresolved_thread`, `test_forced_revalidation_with_mixed_threads_only_promotes_authentic_root`, `test_forced_revalidation_bypasses_post_codex_recheck_blocker`, and `test_non_forced_run_with_same_head_error_and_unresolved_thread_does_not_start_validation` (drive `_handle_pr_merge` end to end through the initial unresolved-thread gate and the post-Codex-review recheck). Both existing `pr.review-thread-gate` and `pr.repair-delegation` events keep their schema; the new admission path is distinguished by a `Continuing to forced adversarial validation` / `Forcing adversarial validation ... via explicit --force` action rather than a new field. The forced attempt still reuses the unchanged `pr.adversarial-validation` event for its own result. |
| Current-head review after acknowledged cloud repairs | `tests/test_adversarial_validation_pr_flow.py::TestClaimedReviewThreadValidationFlow::test_acknowledged_mixed_reviews_admit_only_current_head_reassessment` drives the coordinator through mixed App/external threads and an unreviewed current head with only acknowledged ordinary roots, unchanged and changed post-Codex observations, same-head reuse, active and uncertain corrections, review-count limits, and the final merge gate. `tests/test_codex_cloud_pr_review_flow.py::test_review_repair_acknowledgement_preserves_delivery_and_closure_boundaries` and `test_review_repair_native_uncertainty_prevents_acknowledged_admission` exercise the production observation producer. The existing `pr.review-thread-gate` stage emits `DEFERRED` with `effect=acknowledged-review-reassessment`, `examined_head`, `blocking_thread_ids` and `revalidation_thread_ids`. For ordinary-only admission, `revalidation_thread_ids` is empty. This records only current-head review admission; the existing repair stage remains deferred, only authenticated findings enter closure, and unresolved external roots still block merge. The generic detail renderer displays these existing-schema facts without a new origin, outcome or history schema. |
| First current-head review after completed ordinary Codex feedback | `tests/test_completed_cloud_review_reassessment.py` exercises the production repair observation and coordinator admission; `tests/test_codex_completed_review_feedback.py` exercises native completion evidence. `tests/test_codex_failed_task_review_feedback.py` and `tests/test_codex_failed_current_task.py` cover a later failed/error request with positively completed older feedback, exact complete idle native history, a stable current-task recheck and immutable receipts; the production coordinator regression uses the real readiness observer and mounted detail view. The completed-feedback event never declares that later failed request successful. Confirmed selected delivery receipts, complete discussion, exact current PR/task ownership and a native completed assistant turn chronologically later than every retained pre-send baseline admit review only when no current-head saved verdict exists. The existing `pr.review-thread-gate` stage emits `DEFERRED` with `effect=completed-cloud-review-reassessment`, `examined_head` and `blocking_thread_ids`. The existing generic detail renderer displays admission separately from the deferred repair observation and subsequent validation; no task identity or comment content is added. Ordinary roots retain their closure/merge gate, and saved-verdict deduplication, reviewer limits and uncertain-delivery waits remain active. |
| First current-head review with retained historical Codex feedback | `tests/test_codex_settled_review_feedback.py` exercises complete native graph/current-turn evidence and immutable confirmed receipts when an old baseline is absent. `tests/test_completed_cloud_review_reassessment.py` drives the production observer/coordinator, unchanged and changed post-Codex thread snapshots, review limits, saved verdicts, final merge refusal and mounted dashboard detail for both readiness outcomes. The existing `pr.review-thread-gate` emits `DEFERRED` with `effect=settled-cloud-task-reassessment`, `examined_head` and `blocking_thread_ids`. It records first-review admission from settled current execution, without asserting historical request completion or settling work accounting. The generic detail renderer needs no new origin/schema; receipt deduplication, correction allowance and thread closure/merge authority are unchanged. |
| Current-head review after a legacy published reviewer correction | `tests/test_published_reviewer_correction_reassessment.py` drives the coordinator with a recorded legacy publication, real Git history, a formatting descendant, ordinary unresolved threads, changed post-Codex discussion, new or uncertain feedback and saved-verdict suppression. It checks the mounted detail view. The existing `pr.review-thread-gate` emits `DEFERRED` with `effect=published-reviewer-correction-reassessment`, `examined_head` and `blocking_thread_ids`. The generic renderer needs no schema change. This records independent-review admission from confirmed publication, not cloud completion, new delivery, closure or merge. Ordinary thread and final merge gates remain active. |
| Fresh review-thread read at the merge boundary (issue #2106) | Same tests as above, plus `test_forced_revalidation_with_mixed_threads_only_promotes_authentic_root` (asserts `merge_pr` is not called and the human thread remains unresolved). This adds one more `pr.review-thread-gate` emission (`phase: "merge-boundary"` in its metadata) immediately before merge, reusing the existing event name/schema; it fires for every merge attempt (forced or not) whenever the review-thread gate is enabled, not only the forced path. |
| Green-CI non-merge routing (issue #2195) | `tests/test_pr_adversarial_validation_kill_switch.py::TestAS005NonAdversarialMergeGatesStillApply::test_legacy_false_merge_result_is_deferred_without_ci_repair` covers the opaque legacy-false result. `tests/test_adversarial_validation_pr_flow.py::TestAdversarialValidationPRFlow::test_configured_strong_tier_blocks_real_merge_boundary_after_cached_ordinary_pass` reaches the production-created pending strong-audit gate, while `test_definitive_merge_rejection_remains_failed_without_ci_repair` verifies rejection mapping. Together they assert returned dispositions and zero CI/provider/local repair effects. The shared boundary emits `pr.merge-route` with `Outcome.DEFERRED` for pending or unconfirmed work and `Outcome.FAILED` for a definitive rejection, always with the merge reason and `ci_failure=false`; existing strong-audit and merge-delivery owners are unchanged. |
| Two-tier accepted-review publication (issue #2209) | `tests/test_pr_review_effects.py` exercises exact accepted payload preservation, reservation contention, uncertain-response reconciliation across restart, and stale-authority rejection at the production effect journal. Its parametrized `test_production_consumer_publishes_exact_accepted_record_and_persists_receipt` covers both PASS and FINDINGS through real cycle acceptance and verifies that claim-owned findings survive publication under the distinct accepted round ID. Production PR processing emits `pr.two-tier-review-effect` after the strong-audit stage with `effect="review-publication"`, the current review-cycle phase, and a receipt/reconciliation reason. `COMPLETED` means the authenticated exact publication was confirmed; every unconfirmed, unavailable, or contended effect is `DEFERRED`, remains outside CI-repair routing, and cannot grant merge authority. |
| PR adversarial-review durable audit (issue #1985) | `tests/test_pr_adversarial_review_audit.py` (drives `_handle_pr_merge` and the real `BackendManager`/`run_adversarial_validation` boundary for one-call PASS/ERROR execution, post-feature and legacy reuse, local-only-blocked and disabled-bypassed non-executions, backend-fallback and dynamic-follow-up multi-call reviews, and a paired instrumented/instrumentation-disabled comparison including an injected audit-write failure). This is observability-neutral for the existing `pr.adversarial-validation` execution-trace event and `TraceCollector`/dashboard-detail schema covered above: it adds a separate, independently-queryable `ReviewAuditStore` (`review_kind="pr_adversarial"`) recording the same boundaries this table already covers (admission/reuse/bypass, execution, publication/reconciliation), but introduces no new processing origin, admission gate, outcome value, provider-routing branch, or structured `_record_pr_stage`/`TraceCollector` field, and its own recording never runs in a path that decides eligibility, merge safety, or review/publication policy. |
| Muse MSP session continuation and protocol admission (issues #2192, #2301, #2326, #2345, #2382, #2390, and #2396) | `tests/test_muse_msp.py::test_muse_msp_fresh_then_exact_resume`, `test_muse_msp_editable_fresh_rejects_unconfirmed_allow_all_before_turn`, `test_muse_msp_one_shot_denial_does_not_leak`, `test_muse_msp_resume_establishes_allow_all`, `test_muse_msp_named_backend_uses_protocol_client_name`, `test_muse_msp_initialize_refusal_clears_prior_session_and_stops_protocol`, `test_muse_msp_strict_host_rejects_invalid_client_names`, `test_muse_msp_strict_host_accepts_compliant_control_name`, `test_muse_msp_noedit_maps_host_and_wire_options`, `test_muse_msp_resume_reestablishes_automatic_approval`, `test_muse_msp_resume_rejects_unverified_approval_change_before_turn`, `test_muse_incompatible_resume_state_fails_without_fresh_fallback`, `test_muse_msp_rejects_incompatible_initialization_before_session`, `test_muse_msp_rejects_invalid_turn_acknowledgement`, `test_muse_editable_git_state_is_preserved_for_shared_handoff`, `test_muse_direct_edit_refuses_before_provider_submission`, `test_muse_settles_descendant_writer_before_return`, `test_muse_wrong_terminal_turn_is_immediate_protocol_failure`, and `test_muse_nonzero_exit_invalidates_completed_protocol` drive strict client-name admission, refusal after prior success, mode-sensitive fresh start, exact-session invocation-policy selection, invocation-local denial, named configuration, no-edit `allowAll` shell admission, malformed-envelope rejection, advisory unknown-fingerprint admission, approval-change acknowledgement rejection, editable private-Git handoff, direct-call binding refusal, descendant settlement, terminal-turn correlation, process-status validation, and fail-closed continuation through executable MSP hosts and the real backend manager. `tests/test_dashboard_observability.py::test_muse_noedit_automatic_permission_reaches_mounted_detail` verifies automatic no-edit permission through completed dispatch/result and mounted detail, while `tests/test_dashboard_observability.py::test_muse_initial_tests_and_interactive_refusal_reach_mounted_detail` verifies that approval diagnostics separately expose requested and effective policy, including confirmed `allowAll` and unknown metadata on pending resume. `tests/test_pr_adversarial_review_audit.py::TestReq010OneCallExecution::test_muse_peer_commit_reaches_publication_with_original_head_and_attempt` retains the operation-bound Git-state/publication oracle. These provider-local gates reuse the existing backend interaction audit and `pr.adversarial-validation` event schema: valid-envelope success remains on the Muse route regardless of fingerprint identity, initialization refusal terminates before session dispatch, exact-session or process failure is reported explicitly instead of creating a fresh fallback interaction, and editable Git state changes only the files delivered by the existing shared handoff. The existing Muse interactive event gains explicit requested/effective policy facts; no processing origin, outcome, or dashboard renderer changes are required. Continuity truth remains carried by the existing `_last_continue_session_resumed` control boundary rather than a new dashboard field. |
| OpenCode shared local-edit adoption (issue #2346) | `tests/test_opencode_backend.py::test_editable_private_commit_delivers_files_and_preserves_caller_history` drives a private checkpoint commit through the real backend manager and shared handoff, while `test_editable_direct_client_refuses_without_shared_binding` proves an unbound editable call is refused before provider submission. No processing origin, outcome, provider route, durable-resumption schema, structured event, or dashboard rendering changes are required: this migration changes provider-local Git permission and admission behavior only, and successful files continue through the existing local handoff and backend interaction trace. |
| Generation-safe retained local continuation (issue #2353) | `tests/test_local_session_continuation.py` exercises denied, unavailable, stale, unsettled, concurrently active, exact-binding, new-turn, and same-path-recreation admission outcomes. `tests/test_worktree_isolation.py::test_retained_checkpoint_ignores_new_ignored_build_artifacts` and `tests/test_muse_msp.py::test_muse_ignored_build_output_allows_handoff_and_retained_review` cover handoff-scope checkpoint advancement with private ignored build output, while preserving genuine source and caller-checkpoint mismatch rejection. The join is inside `BackendManager` before local provider submission. It reuses the existing backend interaction audit (`invocation_mode=continuation`, exact session identity, and returned/raised completion); no structured trace schema or dashboard rendering changes are required because lifecycle permission is controller-local admission evidence rather than a new processing origin or durable dashboard resumption record. |
| Fresh ordinary local execution routing (issue #2386) | `tests/test_backend_manager_session_continuation.py` verifies that remembered local history cannot select continuation, that ordinary calls reset continuity reporting, and that aliases are classified by resolved backend type while cloud automatic selection remains intact. `tests/test_muse_msp.py` and `tests/test_opencode_backend.py` cross the concrete local adapter boundaries. The correction reuses the existing backend interaction audit's `fresh` invocation mode and actual returned session identity; it changes no processing origin, outcome, structured event schema, durable resumption record, or dashboard renderer. |
| Issue specification/decomposition review durable audit (issue #1984; incremental evidence #2355) | `tests/test_issue_specification_decomposition_review_audit.py` (drives `AutomationEngine._traced_validation_job`/`_schedule_parent_validations` and the real `SpecificationValidationLifecycle`/`DecompositionValidationLifecycle`/`BackendManager` boundary for a fresh EXECUTED READY round-trip readable after a fresh-collector restart, REUSED reuse-provenance linking plus a legacy-decision-with-no-association fallback, malformed-backend-output/local-Objective-integrity-refusal/disabled-BYPASSED as distinct outcomes, a parent+open-child+closed-child decomposition identity, two scheduler waiters coalescing onto exactly one review, and an unwritable audit store that never changes the returned decision). Mirrors the PR adversarial audit above: it adds a separate, independently-queryable `ReviewAuditStore` (`review_kind` `"issue_specification"`/`"issue_decomposition"`) recording the same "Individual/decomposition validation jobs" boundary this table already covers, but introduces no new processing origin, admission gate, outcome value, provider-routing branch, or structured `TraceCollector` field, and its own recording never runs in a path that decides Issue readiness, remediation, or publication. Incremental review changes semantic admission inside that existing job and adds native-report fields for mode, predecessor, delta, finding dispositions, and coverage; it adds no `TraceCollector` event field or dashboard outcome. |
| PR repair exhaustion and operator resumption (issue #2142) | `tests/test_pr_repair_exhaustion.py` (covers end-to-end non-convergence stopping dispatch across all repair origins, fail-closed non-merge, canonical blocker hold clearing upon human revalidation, atomic operator grants and re-evaluation scheduling via CLI `auto-coder pr-repair resume`, crash recovery of unfulfilled grant re-evaluations, and review limits never turning into repair success). When repair allowance is exhausted, automatic merge and repair delegations are blocked with `Outcome.BLOCKED` and metadata containing `{"reason": "repair allowance exhausted", "blocker_ids": list(...), "machine_readable_reason": "AUTO_REPAIR_EXHAUSTED"}`; explicit operator resumption records a trace under `pr.repair-resumption` before scheduling re-evaluation in `PendingWorkStore`. |

The broader outcome matrix is kept by the production suites above plus
`TestDispatchRouteRecorded`, `TestDispatchOutcomesAreHonest`,
`TestCiObservationAvailabilityIsNotABoolean` (`known`, `unavailable`, and a
`known` -> `unavailable` -> `known` sequence),
`tests/test_dashboard_observability.py::TestOutcomeMatrixCoverage` (`known_empty`,
`partial`, `throttled`, and `superseded` CI availability; ordinary-cloud routing to
Claude Routine and Codex Cloud backend types; corrective work accepted without a
repair claim), the durable resumption suites, and `tests/test_dashboard_detail_logic.py`.
Together they cover admission without dispatch; disabled/queued/blocked validation;
local, Claude Routine, and Codex Cloud routing (ordinary and high-score);
handoff without publication; known, known-empty, partial, unavailable, throttled,
and superseded CI evidence; corrective acceptance without a repair claim; ambiguous
merge delivery and idempotent resumption; pinned retention; recorder failure;
repeated and unknown stages; and non-mutating dashboard refreshes.

## Negative controls

`tests/test_dashboard_observability.py::test_missing_producer_emission_is_rejected_by_joined_oracle`
suppresses a required producer emission and proves the production-to-view assertion
rejects it. `TestAdditionalNegativeAndMutationControls::test_concurrent_items_never_share_or_swap_execution_identity`
drives two different Issues through the real worker entrypoint concurrently and
asserts their execution identities and event scopes stay fully disjoint -- proving
scope reattribution across concurrently propagated execution contexts is rejected,
not merely asserted at the unit level. CI availability tests
(`TestOutcomeMatrixCoverage` and `TestAdditionalNegativeAndMutationControls::test_unavailable_ci_evidence_is_never_rendered_as_success_or_failure`,
the latter through the mounted detail view) reject boolean coercion, and
handoff/publication tests (`TestJoinedProductionToView::test_accepted_handoff_reaches_detail_view_without_pr_publication`)
reject invented completion. Generic unknown-stage and display-format tests in
`tests/test_dashboard_detail_logic.py` and `tests/test_execution_trace.py` ensure
those semantic controls do not become a touched-file or static-diagram rule.

## Standalone dependency admission

The final Issue dispatch boundary emits `issue.sibling-dependency-gate`. A
completed gate means the dependency check passed, not that implementation
finished. Empty `Blocked-By:` on an authoritatively parentless Issue can pass;
nonempty or malformed parentless declarations and unavailable relationship
evidence remain deferred. Native child validation remains unchanged. The joined
regression above uses the production reconciliation path, checks whether dispatch
is reached independently, and renders the actual collector event in the detail
view. No static diagram mapping or new dashboard request is needed.

For a new owner submission, `issue.specification-intake` reports invalid
sibling declarations as blocked and unconfirmed dependency writes as deferred.
A tracking plan requires fresh GitHub agreement before drafting. The
`test_review_` cases in `tests/test_managed_issue_intake.py` cover validation,
readback, retry and specification publication through this intake.

Explicit local cancellation and successor registration return management
receipts outside worker execution. A later submission of the untouched
successor as a tracking parent uses the same intake and child gates.
`tests/test_initial_specification_cancellation.py::test_management_cancels_exact_initial_and_registers_a_fresh_tracking_family`
checks this handoff through independent store reads. The mounted intake
regression below covers subsequent worker observations.

For a managed family, the same sibling gate checks the child’s adopted specification
and the current GitHub closure of each declared prerequisite. An open
prerequisite yields a waiting admission with the Issue number. A closed
prerequisite supplies no product-delivery verdict. See
`tests/test_managed_family_routing_observation.py::test_later_adoption_closure_and_fresh_worker_fence`
and `tests/test_managed_family_routing_observation.py::test_registered_routing_preserves_intake_trace_and_mounted_detail`.
Tracking parents emit
`issue.container-parent-completion` separately. The execution detail includes the
decision, reason and available plan ID. A completed sibling gate permits dispatch.

### Claude PR implementation admission

Admission uses the existing Claude session alias rule: a published
`session_<S>` URL also matches a recorded `cse_<S>` provider session, preserving
the Issue owner and completed admission at full capacity. Unknown sessions
remain deferred under their standalone PR owner. The production trace schema
and detail renderer are unchanged; the runnable regression below covers both
stored spellings through the common processing boundary and mounted detail view.

`tests/test_dashboard_observability.py::test_claude_pr_slot_admission_reaches_detail_view`
executes the unified PR admission boundary with a real, full slot store and
mounts the resulting PR detail page. A Claude session URL matching recorded
ownership reuses the Issue slot; an unknown session remains a standalone PR
and is deferred. The `pr.implementation-admission` result reports the resolved
`owner` and either `reused_owner` on admission or `reason` on deferral. Completion
of this stage means admission passed, not that the PR merged. Both cases assert
unchanged occupancy independently of the rendered outcome.

For an ordinary PR blocked by an active execution on its owner,
`pr.implementation-admission` records `deferred`, the owner, the reason
`active execution already exists` and the requested `retry_not_before`.
The deadline describes the admission decision. The worker persists the wait
separately and may preserve a later bound. Free capacity alone cannot release
this wait. `tests/test_pr_owner_contention.py::test_linked_owner_wait` checks
the dashboard evidence row, SQLite disposition and subsequent ordinary admission.

Actual `dependabot[bot]` PRs use the same `pr.implementation-admission` stage
under per-PR serialization, with `capacity_class=slotless-dependabot` and
`feature_slot_reserved=false` on admission. Contention or retained execution
ownership emits `deferred` and its reason. Completion means ordinary processing
was admitted without feature-slot accounting; approval and merge still require
their own confirmed effect stages. The existing detail renderer and event schema
need no changes. `tests/test_dependabot_slotless_admission.py::test_slotless_admission_reaches_mounted_detail`
joins full feature occupancy, production PR/CI/merge processing and the mounted
detail view, and checks the unchanged feature store independently.

Temporary slotless admission holds include `retry_not_before` in that stage and
use the existing durable PR processing wake, with the actual hold reason and
`pr-processing-cycle` origin. Stored provider membership is reported explicitly
with a null deadline; it does not claim provider liveness or schedule repeated
polling. The queued-worker/scheduler/SQLite regressions in
`tests/test_dependabot_slotless_admission.py` cover the first event before a CI
watch exists, restart, the 59/60-second boundary, released execution/lock,
transient reads, unchanged feature occupancy, and non-looping policy/identity or
provider holds. The renderer and event schema remain unchanged.

## Adversarial CI evidence reuse

Ordinary initial CI log collection uses the existing `pr.ci-observation`
producer for its one optional fresh exact-head read and the existing validation
collection metadata for run/attempt/job dispositions. The public-entry regression
`tests/test_effective_decision_pr_flow.py::test_public_pr_collects_current_native_ci_before_ordinary_review`
checks emitted cycle, availability and head facts against the actual producer
observations, including unavailable reads and scoped reuse. Run that node through
`bash scripts/test.sh --ci-tests-only`. This integration is observability-neutral:
no processing origin, outcome mapping, trace schema or dashboard decision changes;
the existing CI rows still describe diagnostics independently of review and final
merge authority. No dashboard renderer change is required.

Attempt ZIP collection remains on the same production observation and validation
metadata path. Its source dispositions distinguish complete logs from skipped,
missing, ambiguous, over-budget and unavailable sources independently of inline
preview truncation. Catalog-informed archive/preview ordering adds no observation
reads, stage schemas, processing outcomes or dashboard decisions. The focused
`tests/test_ci_review_evidence.py` regressions
`test_context_hints_reach_late_native_job_after_cataloging_all_runs`,
`test_byte_boundaries_drop_secret_fragments_before_redaction` and
`test_over_limit_preview_requires_integrity_and_retains_no_searchable_source`
cover retrieval priority and bounded preview diagnostics without granting merge
or Requirement authority. Run these through `bash scripts/test.sh --ci-tests-only`.

Removing the ordinary-review workflow count cap (#3234) retains the same producer
and validation metadata path: every current observed run/attempt is indexed,
while existing source and archive budgets remain enforced. Explicit preview
truncation is independent of source availability, and publication failures or
resource exhaustion cannot label a packet complete. No processing origin,
trace schema, dashboard outcome mapping or gate authority changes; no renderer
change is required. Run
`tests/test_ci_review_evidence.py::test_every_exact_head_run_reaches_ordinary_reviewer_file`
and `tests/test_ci_review_evidence.py::test_all_run_replay_negative_and_resource_controls`
through the same test script to check five and twelve current runs, archive call
counts, reviewer-visible file integrity and negative controls. The existing
`ci_job_log_dispositions` field counts source outcomes. Preview shortening
alone does not report a truncated source. The existing report and trace test
`tests/test_pr_adversarial_validation_evidence.py::test_unavailable_native_ci_logs_reach_metadata_report_and_real_trace_rows`
checks the unavailable archive through the production emitter.

The attempt-only streaming transport uses the existing GitHub request dispatcher:
one native Actions:read GET produces its ordinary governor receipt, while the
credential-free signed foreign transfer produces no GitHub quota receipt or
additional observation read. Transfer rejection remains an unavailable-log
diagnostic in the same validation metadata, without changing the processing
origin, trace schema, CI gate or dashboard decision. No renderer change is
required. `tests/test_gh_cache_attempt_logs.py` covers single-send accounting,
bounded/early-stop failures, credential isolation, redirect rejection, redacted
diagnostics and the ordinary reviewer file handoff through this production path.
Run that file through `bash scripts/test.sh --ci-tests-only`.

Canonical-suite evidence reuse consumes the existing `pr.ci-observation`
decision without changing its trace schema or the production CI gate. Rejected
dynamic targets are validator protocol diagnostics, not implementation defects.


An explicit `--only` lookup deferred before candidate creation reports `deferred`
with the governor reason and retry deadline in the CLI result. There is no
candidate execution trace yet: no processing origin or provider dispatch has
started. Governor transaction contention uses the existing structured diagnostic
fields (`decision=deferred`, `delay_reason=governor_transaction_contention`).
The dashboard execution schema and production processing emissions are unchanged.
Regression coverage: `tests/test_automation_engine.py::TestAutomationEngine::test_explicit_target_preserves_governor_deferral`
and `tests/test_github_request_governor.py::test_reservation_lock_contention_recovers_same_governor`.

Outcome-persistence lock contention also emits `governor_transaction_contention`.
The completed response is retained and blocks further sends until persisted;
this diagnostic does not mean that the preceding request was never sent.
No candidate execution or provider-success event is emitted by this retry.

Coverage: `tests/test_github_request_governor.py::test_outcome_lock_contention_retains_response_before_next_send` exercises successful and throttled responses.

The final merge gate owns its read phase independently of candidate selection.
This scope-lifetime correction preserves production trace stages, facts, and
outcome mappings: successful merges use the existing merge result, and newly
non-passing CI still emits `pr.ci-eligibility`. No renderer or schema change is
needed. The runnable regressions
`test_webhook_fence_after_green_final_refresh_forces_new_ci_gate` and
`test_ci_delivery_cannot_be_accepted_between_authority_check_and_merge_mutation`
in `tests/test_adversarial_validation_pr_flow.py` enter production without an
externally supplied phase and cover refreshed green, pending, repeated
invalidation, and the delivery/merge barrier.

The CLI preserves a diagnostic-bearing `deferred` result before explicit target
resolution, without changing production traces or asserting a resolved target type.
This presentation correction is observability-neutral: origins, admission, provider
routing, and event schemas are unchanged.
`tests/test_process_issues_cloud_only.py::test_process_issues_only_completion_status_uses_target_outcome`
verifies preserved deferrals, missing diagnostics, and target-number mismatches.

Issue relationship reads use the shared HTTP cache and emit request outcomes
under `controller-issue-read`. Fresh hits have local-cache provenance and do not
reserve a governor slot. Expired responses revalidate; local mutations invalidate
previous snapshots and relationship pages before readback.
`tests/test_issue_relationship_http_cache.py::test_explicit_preflight_and_repeated_family_checks_send_each_resource_once`
checks real cache transport request counts across repeated engine checks, and
`test_issue_cache_hit_records_local_provenance_without_admission` verifies wire
admission and local provenance. Run `bash scripts/test.sh tests/test_issue_relationship_http_cache.py tests/test_dashboard_observability.py`.

Governor admission aggregates its retained reservation history inside SQLite,
returning one row instead of materializing the whole hour in Python while holding
the shared write lock. This is trace-neutral: admission decisions, retry deadlines,
request outcomes, and their production emission points remain unchanged; it changes
only the cost of computing those same decisions. No new dashboard stage is implied.
`tests/test_github_request_governor.py::test_admission_materializes_bounded_rows_with_retained_history`
covers bounded result allocation for 100 and 10,000 retained requests;
`test_aggregated_admission_rejects_invalid_live_timestamps` preserves fail-closed
handling of corrupted evidence. Run `bash scripts/test.sh tests/test_github_request_governor.py`.

Fair GitHub admission adds ordered, unsent tickets inside that same HTTP gate.
Operational diagnostics emit `queued/admission_queue` and ticket release reasons;
typed deferrals can now carry `admission_queue`. These are capacity observations,
not Issue/PR execution, provider dispatch, or task completion. Production processing
trace emission points and the dashboard execution schema remain unchanged because
an unsent ticket establishes no business progress. Wrapped queue deferrals retain
the existing `Deferred` result and durable pending-work identity/deadline.
`tests/test_github_request_governor.py::test_waiting_request_prevents_completion_owner_from_reclaiming_capacity`
and `test_separate_process_waiters_take_capacity_in_registration_order` exercise
the production admission gate, and `test_terminated_waiting_process_releases_unsent_ticket_without_cooldown`
checks that an unsent ticket cannot invent a network-recovery outcome.
`tests/test_pending_work_resumption.py::test_wrapped_reconciliation_admission_deferral_is_durably_retained`
covers both `request_in_flight` and `admission_queue` through the production
reconciliation result and durable writer. Run `bash scripts/test.sh tests/test_github_request_governor.py tests/test_pending_work_resumption.py tests/test_dashboard_observability.py`.

Explicit startup passes its completed relationship preflight into child-generation
validation. This removes a duplicate internal discovery pass; the original
`issue.explicit-relationship-discovery` event and all downstream admission events
retain their meaning. Coverage:
`tests/test_parent_issue_reconciliation.py::test_child_generation_reuses_completed_explicit_relationship_preflight`.

Automatic specification-repair budget exhaustion remains represented by the ordinary
category-specific BLOCKED production outcome and effects; it no longer fabricates the
terminal `reissue_required` admission outcome. The diagnostic explicitly identifies
the durable episode pause, while existing validation event kinds and dashboard outcome
projection remain unchanged because the semantic verdict is still BLOCKED. Run the
production lifecycle regressions with
`bash scripts/test.sh tests/test_specification_validation_lifecycle.py tests/test_decomposition_validation_lifecycle.py`.
Publication-only BLOCKED processing leaves the repair count unchanged; explicit
repair authorization persists its count before its initiator runs. Every normal-worker
and stale-session production call site that applies a freshly reviewed standalone,
inherited-child, or decomposition BLOCKED decision now performs that authorization
immediately before publishing the decision's diagnostic/readiness effects; durable
recovery of an already-decided pending publication (`_ValidationPublicationStageHandler`)
continues to republish those same effects without re-authorizing, so a replay never
double-counts. Complete-family individual blocking, unconditional durable-reissue
refusal during category disablement, and closed-parent effect refusal all return
through the existing Issue blocked/skipped result instrumentation, so no event schema
or dashboard projection change is needed.

# Review adjudication snapshots

The GitHub adjudication boundary exposes a read-only snapshot containing the
registered context, raw finding, contributing Issue references, actual actor and
source-comment identities, effective graph result and tips, and observation
revision. Context publication is an output of reconciliation, not an operator
decision or PASS signal. `SOURCE_UNAVAILABLE` suspends positive applicability
while retained history remains visible; no new trace event schema or dashboard
admission/outcome mapping is introduced by this boundary.

The boundary is invoked inside the existing PR-processing execution scope, so
its configured read or persistence failure is reported through the existing PR
error outcome rather than a new event kind. Successful refreshes are available
through the engine's read-only adjudication snapshot accessor; publication does
not emit PASS, repair, or review-resolution events. Issue-originated reverse
invalidation and startup recovery use the existing durable invalidation worker
origin and therefore preserve the production-to-view routing contract.

# Review adjudication effect orchestration

Applying an authorized adjudication decision's owned effect (Issue #2019) is a
new production origin distinct from the read-only snapshot boundary above: it
introduces a new `pr.review-adjudication-effect` stage, recorded once per
applied or attempted `UPHOLD`/`OVERRULE`/`REOPEN` effect via the existing
`_record_pr_stage` scoped-event helper, alongside the existing merge-gate
stages for the same PR-processing pass. Its outcome mapping reuses the
existing `Outcome` enum rather than inventing new terminal states: `delivered`
/`retired`/`reconciled` map to `COMPLETED`, `pending` to `DEFERRED`, `unknown`
to `UNKNOWN`, and a failed overrule reversal (`reconciliation-required`) to
`BLOCKED`. Facts carry the context/decision identity, effect status, and gap
identity when applicable, so a dashboard consumer can distinguish a confirmed
repair delivery from a still-pending one without conflating it with PR
approval or implementation verification (REQ-010).

This is new provider routing reuse, not a new provider: `UPHOLD` delivery
resolves the PR's existing durable cloud-task association exactly the way
ordinary unresolved-review-thread repair delegation already does
(`_resolve_cloud_task_origin`), so the existing provider-admission and
follow-up-support diagnostics remain the sole source of truth for whether a
repair route exists; this stage only reports what was attempted with it.
`OVERRULE`/`REOPEN` reuse the existing GitHub reply/resolve/unresolve
mutations already instrumented via `PRActionList` and (for resolve) the
existing thread gate, adding a distinct auditable marker
(`auto-coder-review-adjudication-overruled:v1`) rather than a new mutation
kind.

An adjudication-forced revalidation bypasses the ordinary same-head
adversarial-validation suppression the same way an explicit `--force` run
already does (`forced_same_head_revalidation`); it does not add a new
suppression-bypass event, since the existing forced-revalidation action
messages already cover both origins.

`tests/test_review_adjudication_orchestrator.py` covers the effect-planning
decision logic (idempotent same-generation suppression, shared test-oracle-gap
ownership, reopen-on-supersession) against real ledger state built the same
way the #2018 GitHub boundary itself builds it.
`tests/test_pr_processor_adjudication_effects.py` drives the full
read -> plan -> deliver/retire -> journal path against a fake GitHub client
and the real cloud-task-origin resolution path (mocking only the external
`CloudManager`/`CodexCloudClient` boundary, the same seam
`tests/test_codex_cloud_pr_review_flow.py` already uses), and confirms a raw
adjudication envelope reply is excluded from the generic cloud
review-feedback path it would otherwise be forwarded through verbatim. Run
`bash scripts/test.sh tests/test_review_adjudication_orchestrator.py tests/test_pr_processor_adjudication_effects.py`.

# Per-invocation shutdown-protection wiring

Issue #2009 wires the standalone `InvocationAdmissionGate`/`InvocationHandle`
model (Issue #2008, `invocation_admission.py`) into real production LLM
invocation boundaries: the shared `BackendManager._execute_backend_with_providers`
call (covering `run_llm_prompt`/`run_llm_noedit_prompt`/`run_prompt`, explicit
and automatic session continuation, and every backend/provider rotation
retry), the `SpecificationValidationLifecycle`/`DecompositionValidationLifecycle`
decision checkpoints, and the
`AutomationEngine` daemon lifetime (one gate per lifetime, installed alongside
the existing `install_admission_check` in `_run_local_critical`, closed on
`request_graceful_shutdown`, forced on `request_force_stop`).

This is an admission-gate and durable-resumption change, not a new processing
origin, outcome, provider route, or structured event. During ordinary RUNNING
operation the gate always admits, so every existing `_record_dispatch_stage`/
`TraceCollector` stage, origin, outcome, and provider-routing decision is
produced exactly as before (Issue #2009's REQ-010). The gate only ever refuses
admission while the daemon is already DRAINING/STOPPED/FORCED — the same
graceful-shutdown window `docs/client-features/graceful-daemon-shutdown.md`
already documents — and that refusal surfaces through the same pre-existing
`new_work_allowed()`-guarded "Deferred ... graceful shutdown is draining"
action text and `AutoCoderRetryableBackendError` paths those call sites already
had; it does not add a new dashboard-visible outcome value or event kind.
`SpecificationDecision`/`DecompositionDecision.evaluation_source` and their
existing persisted-decision schema are unchanged: this only adds a checkpoint
around the already-existing `store.save()` write, deferring invocation
settlement until that write is confirmed (or leaving it visibly unsettled and
retriable on a write failure), never altering what gets persisted or how a
dashboard/reuse consumer reads it. `gate.snapshot()`/`AutomationEngine.
invocation_admission_snapshot()` is new, purely diagnostic, process-internal
state (unsettled invocation identity/stage/lifecycle-state/checkpoint-failure
count) with no prompt/response/credential content; it is not wired into any
dashboard panel or `TraceCollector` event.

Post-provider handoff and session-persistence failures preserve their original
exception and leave the invocation checkpoint protected. Failure-bookkeeping
errors are separate log diagnostics, rather than replacement outcomes. The
existing backend interaction audit still records `RAISED`, including when
failure-state persistence also fails; the mounted review history consumes that
same completion status without a new event schema, stage, origin, or renderer.
`tests/test_backend_manager_review_audit.py::test_post_provider_checkpoint_failure_records_raised_interaction`
verifies the durable interaction row, and
`tests/test_invocation_admission_wiring.py::test_post_provider_failure_preserves_original_error_and_unfinished_checkpoint`
verifies original exception identity, one provider call, failure-count retention,
and explicit checkpoint recovery for deferred and ordinary callers. Run both
files through `bash scripts/test.sh` with the invocation tests below.

`tests/test_invocation_admission_wiring.py` drives the real production
boundaries end to end with a fake CLI client at the outermost provider-
transport seam: per-attempt admission across backend rotation, a deferred
checkpoint that stays protected until the caller's own durable write confirms
it, a checkpoint write failure that leaves the invocation unsettled and
retriable without a second paid call, admission refusal while draining (no
provider call at all), and the `AutomationEngine`
gate's installation/close/force lifecycle. Run
`bash scripts/test.sh tests/test_invocation_admission_wiring.py tests/test_invocation_admission.py tests/test_specification_validation_lifecycle.py tests/test_decomposition_validation_lifecycle.py`.

# Repository-scoped internal job trace interface

Issue #2000 (child A of the #1999 dependency-rescan observability tracking
parent) adds `src/auto_coder/repo_job_trace.py`, a new
producer/snapshot-consumer diagnostic interface for repository-scoped
internal jobs (currently `dependency-rescan`), identified by
`RepoJobTarget(repository, job_kind)` rather than an Issue/PR number. This
is observability-neutral for every existing processing origin, admission
gate, outcome, provider route, durable resumption path, and structured
event schema: `execution_trace.py`'s schema-version-1 `StructuredEvent`/
`TraceCollector`, `dashboard_detail.py`, and `entity_invalidation.py`'s
`dependency:1` durable token/generation/lifecycle are untouched, and no
production code path calls the new module yet -- it has no producer wired
into `entity_invalidation.py`'s dependency fan-out (child B, #2001) and no
dashboard route (child C, #2002). `tests/test_repo_job_trace.py` is a
model-level regression suite for this new interface's own contract
(target isolation from the Issue/PR namespace including the "Dependency #1"
sentinel-collision case, fresh execution identity per retry/recovered
attempt, explicit-reference-only correlation, bounded/truthful snapshot
retention and clipping, restart-safe absence of fabricated history, and
diagnostic-failure/business-outcome independence); it intentionally does
not claim a production-to-view regression, which is owned by #2001/#2002
once a real producer and dashboard route exist. Run
`bash scripts/test.sh tests/test_repo_job_trace.py tests/test_execution_trace.py tests/test_dashboard_detail_logic.py`
for this boundary.

Issue #2001 (child B of the #1999 dependency-rescan observability tracking
parent) wires a real producer into `repo_job_trace.py`'s
`(repository, "dependency-rescan")` target: `AutomationEngine.
_expand_dependency_obligation` now opens its own `RepoJobExecutionScope`
around authoritative enumeration (`GitHubClient.get_open_entities_strict`)
and every per-Issue handoff, `AutomationEngine.invalidate_entity` records
dependency-triggering webhook intake (event/action/delivery/source-Issue
evidence) and, when called from inside that scan's scope, each Issue
handoff's actual committed disposition, and `AutomationEngine._worker_loop`
records the dependency job's own durable-claim acknowledgement as a late
stage-reached fact against the same execution id once the outer claim
completion/release actually happens. `DurableInvalidationQueue.invalidate`/
`complete`/`recover` gained `invalidate_with_transition`/
`complete_with_outcome`/an enriched `recover` return value that observe the
real committed transition (`new_pending`/`coalesced`/`followup_required`,
`cleared`/`followup_pending`/`stale_no_op`, and the actual recovered
identities) at the same locked state-owning boundary that performs it; the
existing `invalidate()`/`complete()` Boolean return and every other
durable-queue behavior (webhook acceptance/rejection, coalescing,
stabilization deadlines, retry/claim transitions, CI/PR paths) are
unchanged -- these are thin wrappers over the richer calls, and no existing
caller consumed `recover()`'s previous `None` return. This still adds no new
processing origin, admission gate, outcome, or provider route for Issue/PR
processing itself (`execution_trace.py`'s schema-version-1 interface,
`dashboard.py`'s `active_workers`/queue status projection, and every
downstream Issue/PR execution scope are untouched and continue exactly as
before); it is purely additive diagnostic evidence for the repository-scoped
scan that surrounds them, and a diagnostic-recorder failure at any of these
boundaries is caught and logged without changing the real webhook response,
durable transition, or scan/handoff outcome it describes (REQ-009). A
dashboard route for this evidence remains child C (#2002)'s scope.
`tests/test_entity_invalidation.py` adds direct `DurableInvalidationQueue`
coverage for the three richer transition/outcome/recovery APIs, and
`tests/test_dependency_rescan_repo_job_trace.py` is the production-path
regression suite: it drives real `/hooks/github` deliveries through
`create_app`, the real durable queue, and the real worker loop, then reads
back `RepoJobTraceCollector`'s snapshot to verify intake evidence (accepted,
duplicate, and persistence-failure), a running scan visible mid-enumeration/
mid-handoff, discovered-Issue-count and per-disposition handoff totals
derived from the recorded transitions (not a legacy Boolean or queue
length), an incomplete scan on enumeration/handoff failure, recovered
pending work after a restart, and that diagnostic-recorder failure changes
none of the real business outcome. Run
`bash scripts/test.sh tests/test_repo_job_trace.py tests/test_entity_invalidation.py tests/test_dependency_rescan_repo_job_trace.py`
for this boundary.

# Shutdown wait narrowed to protected LLM invocations

Issue #2010 changes what `AutomationEngine.start_automation`'s graceful
shutdown branch actually waits on before reporting the daemon STOPPED, and
narrows what the existing "Draining local critical operation(s)"/"Waiting for
N local critical operation(s)" diagnostics may call critical: this is an
admission-gate/durable-resumption change to *when the daemon exits*, not a
new processing origin, outcome, provider route, or structured event, so
`execution_trace.py`'s schema, `TraceCollector` stages, and every existing
dispatch/outcome/provider-routing record continue exactly as before.

`AutomationEngine._wait_for_protected_invocations` (new) is awaited first and
blocks only on `self.invocation_gate.snapshot()` reaching graceful readiness
-- the same `InvocationAdmissionGate` Issue #2009 already wired into every
real LLM invocation boundary, now finally consulted for the daemon's own
exit. `_wait_for_interrupted_local_work` (the renamed former
`_wait_for_local_critical_operations`) still reaps `_critical_operations`
bookkeeping afterward, but is expected to settle quickly instead of blocking
on an unrelated operation's own completion, because two new mechanisms
interrupt that unrelated work as soon as `request_graceful_shutdown` closes
admission: the cooperative `new_work_allowed()` checks already threaded
through `issue_processor.py`/`pr_processor.py`/`validation_scheduler.py`, and
a new one in `utils.CommandExecutor`'s command-execution loop that kills any
locally owned subprocess that is not part of the one still-admitted
invocation's own controlled provider call or tool tree
(`shutdown_interrupt.mark_invocation_active`/`is_invocation_active`, set only
around the actual provider call inside `BackendManager
._execute_backend_with_providers`). `update_manager.maybe_run_auto_update`
now runs its upgrade command through `CommandExecutor.run_command` instead of
a bare `subprocess.run`, specifically so this interruption reaches the
concrete "update check" operation the reported regression named.

`request_graceful_shutdown`'s own diagnostics are split accordingly: a
"Waiting for N protected LLM invocation(s)" line names each unsettled
invocation's repository/target/stage/state from `gate.unsettled_snapshot()`,
and a separate "Interrupting N unrelated local operation(s)" line reports
`_critical_operations`'s coarser descriptions without calling them critical
or paid work. `AutomationEngine.get_status()`'s existing
`local_critical_operations` diagnostic field is unchanged (still the same
coarse thread-ownership descriptions, still process-internal-only, not
dashboard-routed); a new sibling field, `protected_invocations` (the same
repository/target/stage/state tuples), is added next to it for the same
purpose, with no prompt/response/credential content.

`tests/test_graceful_shutdown.py` adds regressions for: an unrelated
maintenance operation's real subprocess being killed rather than joined once
shutdown closes admission (mirroring the reported "update check" hang) while
a concurrently admitted invocation's own subprocess is left untouched; the
daemon reporting STOPPED once the protected gate drains even while an
interrupted non-LLM operation is still winding down; and `update_manager`'s
own `maybe_run_auto_update`/`check_for_updates_and_restart` regression suite
(`tests/test_update_manager.py`) is updated for the `CommandExecutor.
run_command` call it now makes. Run
`bash scripts/test.sh tests/test_graceful_shutdown.py tests/test_invocation_admission_wiring.py tests/test_invocation_admission.py tests/test_update_manager.py tests/test_utils.py`
for this boundary.

The scheduler-loop shutdown regression retains these same lifecycle states,
structured fields, and production diagnostics. Lifecycle checks after owned
callbacks prevent capacity polling, worker queue waits, and producer error
backoffs from surviving the drain; the existing `engine_stop` / `gracefully
drained` event can consequently be emitted once checkpoint ownership settles.
No dashboard schema or projection change is needed.
`tests/test_graceful_shutdown_wait_loops.py` exercises the real refill and drain
paths, including actual process exit on SIGTERM, and
`tests/test_graceful_shutdown_loop_boundaries.py` checks early worker completion
and producer failure/startup boundaries. Run both files through
`bash scripts/test.sh` together with the existing graceful-shutdown suite.

Startup recovery (#3373) sets `startup_reconciliation.complete` after durable
recovery and open-entity sync while admission remains open. The daemon no
longer waits for a semantic pass over managed families. Recovery queues
identities without emitting an Issue-stage outcome. The existing worker-start
and graceful `engine_stop` diagnostics and dashboard fields are unchanged.
Run `bash scripts/test.sh tests/test_startup_family_drain.py` for fresh and
retained startup, missed-event recovery and exact-generation restart.

Issue #2102 adds the production merge-authorization projection for that lifecycle.
Its trace-facing diagnostics expose the selected phase/backend, audited and current
heads, waiting reason, outstanding stable finding IDs, and the direct-strong-pass or
bounded-ordinary-closure completion basis. These fields belong on the existing PR
review/action detail surfaces; the feature does not add a Dashboard page. A pending
strong audit, unconfirmed publication, open finding, active newer attempt, or stale
head/base/contract/policy identity must be rendered as waiting or blocked, never as
a successful review or merge authorization.

# Individual evidence transport and retained authority

Individual specification-review evidence interning changes only the reversible
prompt representation. Existing Review-lane origins, durable decision/audit fields,
coverage/dispositions, currentness fences and dashboard projections remain the
same schema. The semantic policy identity now binds the receiving instruction
templates as well: an older-policy decision is not reused, and the existing
review history records a fresh FULL assessment. Invalid required transport evidence follows the existing fail-closed ERROR
path; a smaller payload is not a readiness or progress event. Run
`bash scripts/test.sh tests/test_individual_evidence_envelope.py
tests/test_specification_analyzer.py tests/test_specification_validation_lifecycle.py
tests/test_specification_regression_fixtures.py tests/test_specification_drift_sequence.py
tests/test_issue_review_service.py`
for complete reconstruction, production-boundary coverage and retained authority
behavior. Semantic replay is separately advisory; see the individual rereview
client-feature fragment for commands and evidence limits.

The real Review lane is also exercised for standalone and reconciled-child
FULL/INCREMENTAL sequences with persisted accepted predecessors, retained
resolved findings and changed closed-sibling evidence. Its actual outgoing
model request is independently reconstructed; these are transport/authority
assertions, not fixed semantic verdicts or deployment evidence.

The bound-input profile changes the existing policy identity and produces an
ordinary fresh FULL assessment for unproven older records. It adds no processing
origin or dashboard event schema. Unreadable required history yields the existing
local ERROR with no semantic call, while exact current reuse retains its original
producing mode beneath the REUSED view. Coverage in the same lifecycle and real
Review-lane tests checks those outcomes and preservation of accepted record bytes.

# Explicit Issue-review rerun authority

Explicit review reruns add durable authorization state but do not add a new
structured dashboard event or change an existing event schema. The existing
individual/decomposition validation-job traces continue to describe actual
review executions; request inspection uses the durable rerun operation status
(`pending`, `deferred`, `satisfied`, or `superseded`) and its decision
reference/source. This is intentionally observability-neutral for the trace
pipeline: reset acceptance, cache cleanup, and queue admission are not review
outcomes and must not be emitted as successful validation jobs. Runnable
authority and stale-completion coverage lives in
`tests/test_issue_review_rerun.py`, while Review-lane coalescing coverage
remains in `tests/test_issue_review_worker.py`. Production acceptance and
admission/deferred-state coverage lives in `tests/test_issue_review_service.py`;
the durable operation status, rather than a trace event, exposes a request
that cannot currently enter the Review lane.

### Explicit Issue-review rerun management origin

`auto-coder review rerun` is an observability-neutral management origin for the
existing Review lane: it only resolves authoritative scope, advances durable
rerun authority, and creates the same retained Review-lane arrival consumed by
the controller. It does not add an execution stage, run a backend inline, or
create implementation work. Consequently the existing individual and
decomposition validation-job trace entries remain the production execution
oracle; command output is an acceptance receipt and is not review-completion
telemetry.

# Claude follow-up quota deferrals

The `Claude Follow-up Deferred` trace event records the PR, operation, backend,
task, typed quota reason, delivery certainty, and retry deadline. The same event
is accompanied by a warning (not a worker-failure error), and credentials are
excluded. PR processing exposes the machine-readable `DEFERRED` outcome rather
than a successful handoff or ordinary failure.

The `claude-followup-quota-recovery` daemon task services due waits without an
external event. Recovery uses the ordinary PR execution path, so its refreshed
evaluation and eventual delivery or successor deferral remain visible in the
existing PR stage trace rather than introducing a parallel success signal.
# CI repair initiation authority

The synchronous local CI-repair extraction is observability-neutral: it retains
the existing `Update Base` trace emissions and PR repair-delegation outcomes,
while moving their execution composition into `local_ci_repair_execution`.
Focused service regressions live in `tests/test_local_ci_repair_execution.py`,
and public-entry coverage remains in
`tests/test_ci_repair_focused_verification.py`.

CI-triggered Codex Cloud repair delegation now emits the existing
`pr.repair-delegation` stage only after a fresh exact-head admission at the
provider boundary. Refused admissions remain failed/deferred actions with the
specific current-evidence reason and do not emit an accepted-handoff outcome or
a provider receipt. Initiation logs include the bound PR head and qualifying
failure identities; no structured event schema or dashboard field changed.


Codex-associated repairs additionally revalidate the durable PR publication
origin immediately before provider transport. Attribution failures remain
deferred/failed actions and do not emit the existing accepted delivery events;
confirmed deliveries continue to identify the admitted provider and task. This
is observability-neutral for the dashboard schema: no event or field was added,
and URL annotation remains outside the delivery oracle. The runnable routing and
zero-send regressions are in `tests/test_verified_codex_pr_repair_routing.py`.

# Issue Implementation worker lane

The dedicated Issue Implementation lane changes admission ordering and durable
resumption, but is observability-neutral at the production-to-view boundary.
It enters the existing Issue execution scope and continues to emit the same
readiness, dependency, ownership, provider-selection, and dispatch stages; the
durable lane arrival and its two authoritative refreshes are scheduling
authority rather than a second implementation outcome. The dashboard must
therefore keep treating the existing production ownership/dispatch stages as
the success oracle and must not infer a start merely from a pending or claimed
Implementation-lane row.

For an adopted managed specification, the running producer checks this lane
when normal slots are free. The Issue execution records the existing
`implementation-lane-pump` origin. The `test_producer_dispatches_the_adopted_specification_once`
regression in `tests/test_managed_specification_workflow.py` drives the producer
through adoption and repeated maintenance with slots initially free or full.
It checks that the slot execution and implementation attempt both identify
the adopted specification and that a dependent child waits for delivery of
its prerequisite.

## Explicit retry dispatch handoff journal

Identity-based explicit retry dispatch adds a durable handoff journal between
retry ownership and the local/provider creation boundary. The journal is a
machine-readable recovery authority, not a dashboard event source: it records
`claimed`, `definitely-not-started`, `accepted`, `indeterminate`, and
`completed` creation states plus projection completion. Existing dispatch
stage events continue to describe the same provider calls and outcomes, and no
event schema, processing origin, stage identifier, or dashboard rendering is
changed by retry predecessor promotion. The durable query surface now separates
`accepted-current`, `accepted-tracking-incomplete`, and `accepted-historical`;
these are tracking dispositions rather than new execution-trace outcomes. The
production adapter checks are
`tests/test_codex_retry_promotion.py::test_owned_retry_promotes_attributed_predecessor_and_replay_preserves_run`,
`test_older_accepted_retry_is_retained_as_historical_when_later_receipt_exists`,
and `test_unrecognized_conflict_retains_accepted_receipt_as_incomplete`. A later
controller integration may add a production origin and must add its own
production-to-view scenario then.
Durable-authority revalidation, accepted-CloudRun receipt recovery, and the
shared Claude/Codex promotion fence retain those existing dispatch event
schemas and outcomes; they change whether a provider call or pointer projection
is authorized, not the dashboard representation. Their production-boundary
checks are additionally covered by
`tests/test_codex_retry_promotion.py::test_claimed_retry_recovers_receipt_from_matching_accepted_run`,
`test_unreadable_or_mismatched_durable_authority_prevents_creation`,
`test_binding_installed_after_admission_is_not_treated_as_predecessor`, and
`test_acceptance_and_cross_provider_promotion_share_one_stale_writer_fence`.
Accepted-run write recovery, migrated matching-pointer confirmation, recognized
earlier-winner replacement, and fenced projection acknowledgement remain
observability-neutral extensions of this same boundary. They introduce no new
trace event or dashboard outcome; their durable disposition regressions live in
`tests/test_codex_retry_promotion.py`.

The enclosing controller now distinguishes provider tracking from joined
handoff completion and registers unfinished accepted Codex receipts under the
`codex-retry-handoff` pending-work stage. This changes durable resumption and
explicit-result classification but is dashboard-observability-neutral: the
existing explicit execution scope receives the authoritative SUCCESS,
DEFERRED, SKIPPED, or FAILED result, while pending work is already exposed by
daemon status and is not rendered as provider or implementation success. No
structured trace fields or dashboard view are added. Joined-boundary and
legacy provider-only checkpoint regressions are
`tests/test_codex_retry_promotion.py::test_controller_confirms_accepted_receipt_only_after_slot_membership`
and
`test_controller_reconstructs_missing_owner_without_starting_execution`.
The same pending-work consumer now performs non-creating run reconstruction and
conditional predecessor promotion before acknowledgement. This remains
observability-neutral because it changes durable local projection state without
adding or reinterpreting a production trace event; persisted dispositions and
the existing explicit-result outcome remain the operator oracle. The production
mutation regression is
`test_daemon_reconstructs_run_and_promotes_captured_legacy_predecessor`, while
`test_run_mismatch_schedules_live_handoff_and_next_turn_repairs` covers retained
deferred discovery when provenance is initially unavailable.
Missing-owner reconstruction and over-limit capacity accounting remain
observability-neutral for the same reason: they repair durable ownership and
the existing handoff checkpoint without introducing a trace stage, outcome, or
dashboard field. `test_missing_owner_recovery_counts_over_limit_and_preserves_existing_owner`
guards that production accounting boundary.

Issue #2023 adds the separate `/dashboard/adjudication/pr/<number>` operator
surface. Its authoritative observations come from
`AutomationEngine.get_review_adjudication_snapshots`, publication receipts come
from the authenticated publication journal, and delivery/retirement state comes
from `AdjudicationEffectStore`; these are displayed independently and never
collapsed into PASS, approval, or implementation success. Existing PR and Issue
diagnostic pages retain their process-local trace source and perform no GitHub
query. `tests/test_dashboard_adjudication.py` joins the production reader,
authenticated session, common renderer, GitHub reply adapter, receipt recovery,
and durable effect projection.
The mounted client-state regressions in
`tests/test_dashboard_adjudication_browser.py` additionally drive a real
headless browser through conflict provenance links, preview/edit races,
rationale-preserving authoritative refresh, and reload recovery of an uncertain
publication ID without another draft or submit. Run them with
`bash scripts/test.sh tests/test_dashboard_adjudication_browser.py` in a
Playwright-provisioned environment.
The reload regression waits for initial findings before saving the uncertain
publication ID, verifies no initial status lookup, then waits for recovery and
findings after reload and asserts exactly one lookup of the original ID. This
test synchronization changes no production trace emission or dashboard state.
## Codex PR attribution observability boundary

Codex PR-origin attribution is local bookkeeping evaluated during existing PR
processing; it does not add an admission decision, provider call, or dashboard
stage. Its `VERIFIED`, `UNRESOLVED`, `UNAVAILABLE`, and `CONFLICT` dispositions
are consumed by provider-effect routing and are deliberately not presented as
task-lifecycle outcomes. The existing PR processing stage remains the runnable
dashboard observation boundary; attribution-specific diagnostics stay in the
durable attribution registry until a dedicated operator surface is introduced.

Issue #3105 preserves native head/base repository names in PR detail normalization
so strict invalidation observations reach that existing attribution boundary
intact. The ingress fence still emits `pr.origin-validation` with
`DEFERRED` on unverified managed publication, while verified publication can pass
the same fence. This repairs evidence transport without changing trace schemas,
processing origins, provider delivery emissions or the generic dashboard renderer;
verification is not task completion. The strict-fetch/actual-formatter/ingress
regressions verify durable attribution, missing/deleted/conflicting coordinates
and exactly one PR read. Run
`bash scripts/test.sh --ci-tests-only tests/test_managed_codex_app_pr_attribution.py tests/test_github_client.py tests/test_github_author_allowlist.py::TestGitHubClientAuthorIdExtraction`.

## Ordinary synchronous Cloud corrections

For [same-thread PR corrections](client-features/codex-exec-cloud.md#ordinary-pr-corrections-on-the-implementation-thread)
(#3367), `pr.repair-delegation` reports CI admission as
`effect=local-pr-repair-admission` with the captured backend alias, job ID and
admission status. The local job runs the synchronous Cloud CLI. Review uses
`route_disposition=RECOVERED_SYNCHRONOUS` and `local_phase=pending`.
Both admissions are deferred pending execution. Lost CI ownership emits a
deferred reason before dispatch. The generic detail view preserves these facts
without treating admission as delivery or exposing a thread link.
For #3374 the same deferred stage covers a CI observation followed by a
branch advance. The immutable job records the tested SHA and failed CI
links. The result records the edit base or a `NO_CHANGE` action. Neither
admission nor that action supplies a passing CI or review event.

Run `bash scripts/test.sh --ci-tests-only tests/test_cloud_pr_followup.py`
to check both production stage records and subsequent controlled resume calls.
The same assertions cover publication after a confirmed stopped-Issue
follow-up. The existing PR stages keep the publishing job as the owner while
the delivery check verifies the original thread and retained continuation.

## Explicit-local unresolved-review routing observability

For #3384, ordinary processing of a retained same-thread identity failure
keeps the existing deferred `pr.repair-delegation` event. A confirmed leased
publication reports `route_disposition=RECOVERED_SYNCHRONOUS` and
`local_phase=awaiting_validation` in dashboard stage details. The durable
failure remains available for inspection. After a restart at the unsent
identity-recovery checkpoint (#3405), the same stage reports deferred
`awaiting_validation` only after the saved commit is pushed. Changed authority,
conflicting candidate evidence, and ambiguous send state leave the settled
correction awaiting reconciliation. Publication grants no CI or review approval.
The restart cases assert the existing production stage facts and Git effects,
including an allowance epoch or job owner change immediately before the send
latch. A refused latch leaves publication pending. For #3590 the same tests
cover authenticated failure artifacts with and without a saved final response.
A contradiction with the native response leaves the failure retained and emits
no `awaiting_validation` stage detail. The response stays in the private artifact.
Run `bash scripts/test.sh --ci-tests-only tests/test_review_identity_recovery.py`.

The separately authenticated recovered synchronous route (issue #3219) uses the
same production `pr.repair-delegation` stage. Accepted durable correction work
emits `route_disposition=RECOVERED_SYNCHRONOUS`, `local_phase=pending` and
`Outcome.DEFERRED`; this is neither a provider-task receipt nor published code.
The existing generic dashboard detail projection preserves the route facts.
Fresh ordinary evaluation of an identified synchronous publication with lost
recovery permission emits `UNAVAILABLE` and a failed repair-delegation outcome;
competing exact-PR provider ownership emits `CONFLICT`. Neither is a legacy
linked-Issue handoff. The same `UNAVAILABLE` result covers a changed or disabled
backend alias and an unresolved local publication key after job-store loss.
The restart regression runs ordinary processing in a fresh interpreter with
the store absent or recreated empty. A corrupt database can instead defer at
`pr.origin-validation` before review. Independent provider publication
roles continue to use their own evidence in each case.
A transient workflow ownership error reports `UNAVAILABLE` and a conflicting
read reports `CONFLICT`. A confirmed absence permits direct PR attribution
only for that evaluation. The ordinary regression
`test_transient_role_read_cannot_dispatch_historical_issue` covers the three
read results and role replacement. `test_source_role_must_survive_until_assignment`
checks the last provider callback against the selected product role and
recipient. Neither a failed ownership check nor a withheld send counts as
delivery. These use the existing delegation facts and dashboard projection.
Validation handoffs and Strong findings retain their existing delivery and
wait outcomes. A rejected owner check supplies no delivery confirmation.
In the same module, `test_validation_cannot_regain_historical_issue_after_transient_role`,
`test_validation_transport_rechecks_source_at_assignment` and
`test_validation_resolved_root_cannot_replace_direct_pr_with_same_issue_task`
check the dispatcher and final command boundary. An undelivered ordinary
UPHOLD remains pending at `pr.review-adjudication-effect`, covered by
`test_upheld_review_cannot_delegate_recovered_pr_to_historical_issue`.
The regression counts legacy resolver entry as well as simulated sends and
checks an independent provider publication still reaches its own task.
The same regression records the actual examined head and
unresolved-review phase after valid native ingress and passing CI, and verifies
zero provider initialization, transport, correction offers or source replays on
duplicate/restarted evaluation. Provider-only PR controls retain their old lane.
Disagreement between selected recovered-synchronous and fresh explicit-local
observations (or the reverse) also emits `CONFLICT` / failed repair delegation
without allowance admission or job offer. The deterministic public-processing
regression injects only native routing observations, preserves the real selector,
and verifies that a later stable evaluation can still use either executable
route. This uses the existing stage and generic projection; no origin or schema
is added.
`tests/test_recovered_synchronous_review_correction.py` drives public ordinary PR
processing after exact manual recovery, asserts this real emission, then drives
the scoped durable runner through controlled Cloud command output and native Git
publication. Restart, indeterminate results and fresh authority rejection retain
the existing correction states. See
[Recovered synchronous correction](client-features/recovered-synchronous-review-correction.md)
for the boundary and the independent runtime coverage limits.

Issue #2298 reuses the existing `pr.repair-delegation` stage for explicit-local
review correction. Its facts now include the machine-readable
`route_disposition`: `LOCAL_REQUIRED`, `CONFLICT`, and `UNAVAILABLE` are emitted
with `Outcome.FAILED`, remain merge-blocking, and never represent cloud handoff
or local completion; ordinary accepted cloud delivery continues to use `CLOUD`
and `Outcome.ACCEPTED_HANDOFF`. No dashboard renderer or processing origin is
added because the generic stage-detail projection already preserves facts and
outcomes. `tests/test_explicit_local_review_repair_routing.py` exercises the
production routing boundary, authoritative reread, stale-decision invalidation,
and zero-cloud-send behavior; the joined existing cloud controls are in
`tests/test_codex_cloud_pr_review_flow.py` and
`tests/test_verified_codex_pr_repair_routing.py`.

Saved non-pass replay selects exact `STILL_VALID` native thread dispositions,
including strong-audit roots. `pr.repair-delegation` preserves the existing
route/effect facts and propagates local failures into the processing result;
pending repairs remain deferred. The existing `Worker` trace reports deferred
PRs with `outcome=deferred` and action diagnostics instead of a success message.
The generic dashboard detail projection already displays these facts.
Runnable regressions:
`tests/test_local_review_repair.py::test_validated_local_feedback_overrides_addressed_claim_and_excludes_unrelated_threads`,
`tests/test_local_review_repair.py::test_report_disposition_does_not_repair_unverified_or_addressed_root`,
`tests/test_local_review_repair.py::test_adversarial_repair_processing_status_matches_stage`,
and `tests/test_entity_invalidation.py::test_worker_reports_deferred_pr_with_repair_diagnostic`.

| Parent/dependency reconciliation admission deferral (issue #2302) | `tests/test_pending_work_resumption.py::test_wrapped_reconciliation_admission_deferral_is_durably_retained`, `tests/test_pending_work_resumption.py::test_capacity_refill_durably_retains_wrapped_admission_deferral`, and `tests/test_entity_invalidation.py::test_worker_retains_wrapped_stage_routing_admission_deferral` exercise the production Issue-processing, capacity-refill, and durable-invalidation boundaries. A typed, definitely-not-sent governor refusal wrapped by parent reconciliation is emitted as `Deferred`, with repository, Issue, stage, reason, API origin, retry deadline, and delivery certainty in the existing loguru stream, and is retained by the existing pending-work or invalidation stage. No dashboard schema changes are required: the existing Issue stage outcome remains `Deferred`; this change preserves typed admission evidence and durable resumption rather than introducing a new outcome or event shape. |
| Received native-parent throttle reconciliation | `tests/test_parent_transmitted_throttle.py::test_transmitted_parent_403_at_capacity_dispatch` drives the real cached HTTP boundary through capacity refill and pending-work resumption. `tests/test_dashboard_observability.py::test_parent_transport_failure_reaches_mounted_detail` verifies the existing `issue.parent-reconciliation` stage reaches the mounted detail view as `Deferred`, with the received throttle reason and original delivery certainty. Primary and secondary throttle responses remain distinct from ordinary forbidden 403 and parent 404; readiness is checked afresh before implementation. No event schema changes are required. |

## Managed ordinary review backend startup failure

The existing `pr.adversarial-validation` deferral reports the sanitized backend
startup diagnosis in `reason` once the managed review inputs are reconfirmed.
If the inputs changed, the stage reports the identity mismatch. The dashboard
displays the existing reason field. Run `bash scripts/test.sh --ci-tests-only
tests/test_adversarial_validation_pr_flow.py::test_managed_review_startup_diagnostic_preserves_input_fence -q`
to verify the final action, stage reason and absence of review publication,
merge or repair.

# Local unresolved-review correction

Fresh adversarial failure and cached-report replay now use that same local
correction route. The existing `pr.repair-delegation` event carries
`effect=adversarial-fix-feedback`, `adversarial-test-feedback`, or
`adversarial-feedback-replay`, plus `examined_head`, `route_disposition`, and
`local_phase`. Pending local correction emits `DEFERRED`; refused routing emits
`FAILED`, while confirmed cloud delivery retains `ACCEPTED_HANDOFF`.
`tests/test_adversarial_validation_pr_flow.py::TestAdversarialValidationPRFlow::test_green_ci_with_adversarial_needs_fix_comments_and_stops`
drives publication through local correction and verifies the production stage
facts and deferred outcome in the mounted detail page. `tests/test_local_review_repair.py` verifies addressed-claim
rejection, bounded finding/test-gap selection, and changed-head refusal.
Run `bash scripts/test.sh tests/test_local_review_repair.py
tests/test_adversarial_validation_pr_flow.py tests/test_dashboard_observability.py`.
The dashboard's generic stage-detail projection displays these existing facts;
no renderer or processing-origin change is required.

The existing `pr.repair-delegation` stage now reports
`route_disposition=LOCAL_EXECUTION` while an explicit-local unresolved-review
correction is executing, indeterminate, publication-pending, completed with no
change, or awaiting independent validation. These remain non-success PR outcomes;
the stage does not treat local invocation or publication as a resolved finding or
merged pull request. No structured event schema changes are introduced.
Backend-unavailable, allowance-not-admitted, and terminal-failure reasons use the
same stage and existing reason/route fields; no dashboard event schema changes are
required.

## Interrupted local review correction recovery

The production local correction store emits `pr.local-repair-recovery` only when
OS process identity proves that an executing owner exited. Its deferred event
records `attempt_id`, `owner_pid`, `local_phase`, `workspace_path`, and `reason`
under the caller's PR execution. Admission selects `not_started` for a fresh
checkout retry or `publication_pending` for retained committed output. Recovery
is not implementation success or finding settlement. The generic detail
projection displays the new stage without a renderer or schema change.

`tests/test_dashboard_observability.py::test_interrupted_local_repair_recovery_reaches_mounted_detail`
executes the real recovery and mounts the detail view after an exited controller,
checks exact identity/facts and deferred outcome, and rejects duplicate recovery
on completed replay. `tests/test_local_review_repair.py` additionally verifies
real process exit with partial output, live-owner exclusion, PID reuse, reboot,
zombie evidence, unreadable/missing identity, incarnation fencing, and committed
publication recovery without another model call. Run
`bash scripts/test.sh tests/test_local_review_repair.py tests/test_dashboard_observability.py tests/test_implementation_slots.py`.
See `docs/client-features/local-unresolved-review-correction.md` for retention and
legacy-record limits.

## Local Issue publication admission

For per-Issue destinations, `issue.dispatch.selection` reports the selected
`implementation_branch` for each Issue independently. The existing local
handoff stage identifies the durable job. Unavailable or contradictory
publication evidence reaches `issue.local-publication-finalization` as
`DEFERRED` with a diagnostic. The selection and handoff regression
`tests/test_local_issue_destination.py::test_daemon_jobs_keep_distinct_sources_and_pr_bases_in_reverse_order`
checks the emitted branch facts and the mounted detail view for both jobs.
Run `bash scripts/test.sh tests/test_local_issue_destination.py` for this
trace and the corresponding real Git and publication evidence.

Local Issue implementation continues to emit `issue.local-commit-push` as
`COMPLETED`, `SKIPPED`, or `FAILED` from the controller publication result. New-PR
creation is admitted only after `COMPLETED`, including a successful controller
push of existing committed changes when the working tree is clean. Recovery
fetches the intended remote base and verifies an effective diff before pushing.
Fetch, inspection, or push failure reports `FAILED` and never creates a PR.
A clean tree with no effective base diff reports `SKIPPED` for commit/push and
`BLOCKED` for `issue.pr-publication`, including the reason that the Issue remains
open. Existing PR reuse remains a completed publication and retains ownership.
These outcomes use the existing generic stage-detail projection without adding
an event schema or processing origin.
`tests/test_issue_processor.py::TestKeepLabelOnPRCreation::test_apply_issue_actions_creates_pr_only_after_published_change`
drives new-change publication, clean-tree recovery, existing-PR reuse, empty
diff, and failed fetch/inspection/push through the production processing boundary.
See `docs/client-features/local-issue-pr-publication-recovery.md`.

Asynchronous job publication recovery emits
`issue.local-publication-finalization` from the `startup-recovery` origin for
each resumed durable job. The generic stage-detail projection exposes the exact
job ID, disposition, optional PR number, and diagnostic. Confirmed publication,
authenticated no-change, and `CANNOT_FIX` dispositions are `COMPLETED`; an
unconfirmed commit, push, PR, or owner association remains `DEFERRED`. This adds
no renderer or event-schema fields. The production finalization boundary and
its restart dispositions are exercised by
`tests/test_issue_job_finalizer.py`; run
`bash scripts/test.sh tests/test_issue_job_finalizer.py tests/test_dashboard_observability.py`.

When the create response lacks a usable PR number, `issue.pr-publication` reports
`FAILED` and `issue.local-publication-finalization` remains `DEFERRED`.
The dispatch receipt retains the POST evidence independently of the trace.
`bash scripts/test.sh tests/test_issue_job_finalizer.py::test_controller_create_evidence_survives_restart`
checks the mounted detail view for missing, zero and nonnumeric PR numbers and inspects the
reopened store across failed and successful attempts.

The authenticated `pr-safety retry-issue-pr-creation` command emits
`issue.local-publication-finalization` from `explicit-single-target` with
`pr_creation_retry=true`, the original job, disposition, PR number and
redacted diagnostic. The mounted Issue detail shows “Operator Issue PR creation retry”.
`COMPLETED` requires settlement, including any required OpenSandbox binding.
`DEFERRED` includes a second unknown create response. No implementation or
push stage runs. Startup can reconcile a late marked PR without resending.
Run `bash scripts/test.sh --ci-tests-only tests/test_issue_pr_creation_retry.py`
for CLI, transport, mounted detail and restart coverage.

# Codex retirement-accounting fence

Initial-PR recovery stops observing after durable queue handoff or verified
closed/merged publication. It retains the same `pr_observed` record and PR
identity for retirement accounting; `handoff_complete` also records that a
closed PR requires no queue delivery. This boundary has no execution-trace
scope and creates no dashboard processing event. Removing subsequent recovery
waiting logs changes neither the ordinary PR queue's production emissions nor
the reclamation view. No renderer or structured schema change is required.
`tests/test_codex_pr_recovery.py::test_completed_publication_stops_polling_across_restart`,
`test_failed_handoff_keeps_polling_until_verified_pr_closure`, and
`test_closed_pr_completion_write_failure_remains_retryable` verify this boundary.

Codex retirement registration and reconstruction are safety gates within the
existing Issue dispatch, retry, continuation, repair, and recovery origins.
They do not add or rename a processing origin, route, user-visible outcome, or
structured trace schema: blocked work continues to use the originating path's
existing deferred/unknown outcome. Consequently no dashboard event mapping or
browser assertion changes for this integration; its production contract is
covered by the source-bound accounting and pre-transport fence tests.
The fence is now invoked by initial Issue dispatch, Codex Cloud follow-ups, and
the direct initial-PR recovery sender, and active reservations are reconstructed
before the recovery loop starts. These paths retain their existing stage and
outcome emissions; accounting refusal is reported through the existing
deferred/unknown diagnostics rather than a new dashboard event.

Accepted retry receipts can now bind a previously unbound accounted retry during
reconstruction. This removes a false continuation admission refusal while retaining
the same provider route and success-only `Codex Cloud Feedback` emission; task
binding itself emits no delivery success and never settles execution. No trace
schema or dashboard projection changes are required.
`tests/test_codex_work_reconstruction.py::test_production_followup_is_registered_before_wham_post`
covers the production retry claim, accepted receipt, fenced WHAM delivery, and
restart reconstruction. `tests/test_codex_cloud_pr_ci_flow.py` covers the existing
delivery-success and deferred-failure trace boundary. Run
`bash scripts/test.sh tests/test_codex_work_accounting.py tests/test_codex_work_reconstruction.py tests/test_codex_cloud_pr_ci_flow.py`.

Codex CI correction delivery also emits `pr.ci-repair-request` through the
production trace collector. Its `ACCEPTED_HANDOFF` event includes `task_id`,
`head_sha`, `ci_request_identity`, `ci_failure_identities`,
`delivery_confirmed=true`, `attempt_started=null`, and `ci_success=false`.
These identify the accepted logical request, including durable duplicate replay;
they never assert that a new provider turn started, implementation progressed,
or CI passed. Deferred or rejected sends emit no accepted delivery event.
The legacy `Codex Cloud Feedback` log uses the same receipt-limited wording and
facts. The generic mounted detail view renders the new stage and evidence without
changing the structured schema or renderer.

A bounded recovery after a causally verified failed Codex CI execution uses that
same production stage with `effect=failed-execution-recovery` and label
`CI failed-execution recovery`. `ci_request_identity` remains the canonical CI
request, while `native_request_identity`, `recovery_of`, and `failed_turn_id`
identify its separately journaled recovery. `new_request_sent` distinguishes a
newly accepted provider POST from reuse of an earlier receipt; neither value
establishes execution progress. `attempt_started=null` and `ci_success=false`
remain unchanged. Refused or indeterminate recovery is deferred and never emits
an accepted delivery event. The mounted detail projection exposes these facts
without changing its renderer or structured event schema.

Run `bash scripts/test.sh --ci-tests-only tests/test_codex_ci_failed_execution_recovery.py
 tests/test_ci_repair_feedback.py tests/test_codex_cloud_pr_ci_flow.py`. The native
regressions drive fresh CI observation, actual continuation/journal/accounting,
and the mounted detail view. They distinguish new same-head failures from stable
evidence replay and one bounded recovery after a verified execution failure,
including the usable-turn transport resolver, failed-branch history replacement,
restart deduplication and final-boundary refusal. The new recovery journal retains
the original failure witness for retirement; otherwise authorized later CI
requests retain their own failed predecessors before replacing native history.
These directly bound witnesses keep the original operation's historical target,
while every new send needs fresh current-target authority. The failed execution
ID remains distinct from the actual transport baseline, and neither proves
recovery success. The latest accepted work still needs fresh native completion.
Witness retention is internal accounting evidence and adds no dashboard event or
new provider authority. Indeterminate ownership and cancellation-only evidence
cannot start work.

A new CI request following one proven bundled non-CI send uses the existing
`pr.ci-repair-request` production emission and mounted dashboard projection.
This admission requires complete native history and one accepted durable send
whose exact membership, payload, baseline, owner and repair scope verify all
logical receipts; receipt count alone is not physical send count. Final authority
rechecks the group and the distinct CI request. A verified historical review may
remain bound to head A while the freshly authorized CI request targets head B on
the same repository, PR, owner incarnation and branches. The event's `head_sha`
identifies B; the historical receipt and provenance retain A unchanged.
`test_new_ci_after_review_head_advance_preserves_historical_scope` exercises both
single-member and bundled real sender receipts and asserts this trace binding;
`test_review_head_advance_retains_scope_and_final_authority_guards` blocks foreign
scope, invalid historical SHAs and a head change at the final fence.
No event fields or renderer change
is needed: `ci_request_identity` and `native_request_identity` identify the new CI
request, `recovery_of` and `failed_turn_id` are empty, and `new_request_sent` is
true for its acceptance and false for receipt reuse. `attempt_started=null` and
`ci_success=false` still prevent a delivery receipt from claiming execution or
green CI. Refused ambiguous groups emit no accepted delivery event.
`tests/test_codex_ci_failed_execution_recovery.py::test_new_ci_after_verified_bundled_review_sends_once`
drives the production sender, trace and mounted detail for acceptance and reentry;
`test_bundled_review_predecessor_fails_closed` asserts zero accepted trace events
and zero additional outbound calls for damaged provenance and stale final
authority. Both run with the focused command above using controlled local facts.

Normal and startup reclamation now consume that same reconstructed accounting,
fresh Codex/PR observations, and guarded settlement certificates before removing
active capacity. This is observability-neutral: it introduces no processing
origin, provider route, outcome, or structured event field. Retention and release
continue through the existing loguru reclamation diagnostics and capacity-refill
path; `tests/test_codex_reclamation_composition.py` exercises the production
predicate/settlement/removal composition, while dashboard renderers have no new
event to map.

Busy owner guards are deferred without waiting, preserving the reservation and
rescheduling the durable reclamation obligation by 60 seconds. This is
observability-neutral: it changes internal lock scheduling and debug diagnostics,
with no new processing origin, admission decision, provider route, dashboard
outcome, or structured event field. The existing capacity-refill emission path
still follows committed retirement only. Runnable regressions in
`tests/test_implementation_reclamation_scheduler.py::test_busy_owner_is_deferred_without_blocking_other_reclamation`
cover actual thread and process contention, retained incarnation, retry cadence,
other-owner release, and eventual retirement after the guard is released.
Recovery-linked PR candidates, first-check settlement from durable handoff
evidence, final guarded token revalidation, and provider-selective startup
reconstruction remain internal safety decisions on that same reclamation path;
they do not introduce a dashboard origin, outcome, route, or event schema.

Journaled follow-up completion now uses the actual prepared message, native
baseline/user/assistant graph, complete history, and the same reservation's
verified PR handoff. Ordinary due checks refresh reconstruction before consuming
these facts. A committed retirement retains the native witness in historical
accounting and changes the existing slot projection from occupied to available;
read-only evidence collection and ambiguous delivery leave it occupied. This is
capacity evidence, not evidence of implementation progress or delivery success.
No new structured origin or renderer field is introduced. Production sender,
HTTP normalization, due-check, restart and public slot-projection assertions are
covered by `tests/test_codex_followup_reclamation.py`; its read-only collection
case also asserts unchanged file journals, logical SQLite contents and accounting
(SQLite WAL/shared-memory lifecycle is not a logical source mutation). The
existing-PR producer binding is retained before sending. A historical unbound
record requires the exact supported producer contract in its fingerprint-bound
native input; duplicate/missing messages, conflicting journal bindings or graph
edges remain unknown. No binding is backfilled from the initial task handoff.

## Definitive Parent-Issue refusal settlement

The durable invalidation worker emits a `Worker` BLOCKED diagnostic when an
authoritative, typed Parent-Issue specification refusal is durably settled. Its
details identify `repository`, `generation`, `reason`, `outcome=blocked`, and
the generation-aware `acknowledgement` (`cleared`, `followup_pending`, or
`stale_no_op`). This uses the existing worker trace schema and dashboard
projection; no new outcome or provider-routing value is introduced. Regression
coverage in `tests/test_entity_invalidation.py` drives raised and returned
worker boundaries, generation-followup service without restart, cleanup
failure recovery, and the real GitHubClient relationship reconciler. It
verifies that a completed refusal is not reported as `worker_error`.

### Pending-work repository ownership boundary

Pending-work ownership is an execution admission boundary rather than a new processing
origin or outcome. A repository-bound scheduler's snapshot excludes foreign rows, so
foreign obligations cannot appear as executable work in that repository's dashboard
status. Ownership refusals happen before claim and before handler entry and are emitted
to the configured Loguru console/file sinks with both repository names; they do not
create a stage-result event because no repository execution was authorized.

Runnable regression coverage: `tests/test_github_pending_work.py` exercises scoped
snapshots/deadlines and alternate-entry refusal, while the production resumption suites
exercise the registered stage handlers.

The repository-store cutover command is an offline storage administration boundary,
not an execution or resumption origin: it never invokes a scheduler handler, provider,
or GitHub request. It therefore adds no production trace event, outcome, routing field,
or dashboard projection. `tests/test_pending_work_migration.py` exercises the shipped
command and real SQLite readiness/migration boundary, including source retention,
durable receipts, owner rejection, WAL-backed committed state, and replay prevention.

Repository-specific pending-work adoption (Issue #2377) changes only which SQLite file
each existing production writer and consumer uses. The stage names, obligation identity
fields, outcomes, and trace events are unchanged, and the operator `list`/`retry`
commands and the refusal of a non-READY repository are storage-administration and
admission boundaries that emit no new dashboard event. `AutomationEngine` status still
reports its bound repository's `pending_work` snapshot. Runnable regression coverage:
`tests/test_repository_pending_work_adoption.py` drives the real deferral writers, the
normal store factory, the shipped CLI, and the scheduler consumers under a temporary home.

Codex no-edit sandbox composition (issue #2387) reuses the existing backend
interaction and adversarial-validation trace/outcome boundaries. The inner
sandbox argument changes only inside the bound supervised launch; identity or
mode mismatch and failed enforcement remain existing pre-start failures, while
denied operations remain advisory and unsettled writers remain backend execution
failures.
The same no-edit launch sets `GIT_OPTIONAL_LOCKS=0` to prevent read-only Git
inspection from attempting an optional index refresh; the live conformance
command includes `git status --short` and asserts successful reads while
required mutations still exercise the existing denial producer.
No provider route, review claim/result identity, structured event field, or
renderer changes are needed. Runnable conformance is
`bash scripts/test.sh tests/test_codex_noedit_runtime.py` in the prepared live
container profile, plus `tests/test_invocation_process_supervisor.py` and
`tests/test_local_execution_boundary.py` for admission/output-transfer failures.

The local supervisor records blocked filesystem operations as warning diagnostics
without converting an otherwise successful provider exit into a failure. Existing
backend-interaction and adversarial-validation production emissions therefore
report the actual accepted review outcome instead of a protection error caused
solely by a denied attempt. Denial evidence remains in the interaction log; it is
not a new dashboard event or verdict. Enforcement/monitor failures and uncertain
settlement still take the existing failure path. No provider route, structured
trace schema or dashboard renderer changes are needed. Runnable coverage is
`tests/test_filesystem_confinement.py::test_codex_noedit_denied_write_preserves_success_after_exit_zero`,
`tests/test_local_execution_boundary.py::test_retained_continuation_policy_denial_allows_caller_handoff`,
and the live denied-write cases in `tests/test_codex_noedit_runtime.py`.

Retained-root checkpoint advancement uses the shared handoff source scope rather
than including new ignored build artifacts. This changes local continuation
admission, while preserving the existing backend interaction completion/session
identity and fresh/continuation audit paths; no new event schema or renderer is
needed. `tests/test_muse_msp.py::test_muse_ignored_build_output_allows_handoff_and_retained_review`
drives the real backend manager, handoff, retained lifecycle and executable MSP
host through successful implementation and exact-session review without a fresh
fallback. `tests/test_worktree_isolation.py` covers ignored build output, preserved
baseline paths, private tracked files and concurrent ignored caller context edits.
Run `bash scripts/test.sh tests/test_worktree_isolation.py tests/test_muse_msp.py tests/test_local_session_continuation.py`.

## Pending ordinary review publication recovery

Saved ordinary decisions also retain their publisher authority before any send.
A changed or unknown publisher is surfaced by the existing
`pr.repair-delegation` failure event with `review_disposition=OPERATIONAL_FAILURE`
and a non-secret `reason`; the processing result remains failed/PENDING and
there is no provider handoff or extra model invocation. There is no new trace
schema or dashboard renderer behavior. The production-flow regression
`tests/test_ordinary_publisher_identity.py::test_production_ordinary_resumption_holds_without_canonical_intent`
covers restart and forced processing without a canonical intent. Run
`bash scripts/test.sh tests/test_ordinary_publisher_identity.py`.


Before a fresh ordinary PR adversarial validation (including a changed head with
no saved verdict), `_handle_pr_merge` recovers accepted pending publications.
Unconfirmed recovery emits `pr.adversarial-validation`, `Outcome.FAILED`, with
`phase=publication-recovery`, `examined_head`, and `reason`, and records a failed
processing status. No reviewer invocation is started. Recovery success continues
through the normal current-head validation and repair stages without authorizing
merge from an older review. The existing dashboard trace renderer needs no schema
change. See `docs/client-features/dashboard-llm-review-history.md`.

Runnable regression coverage:
`bash scripts/test.sh tests/test_github_app_reviewer.py tests/test_adversarial_validation_pr_flow.py`.
`test_recovers_retained_review_with_missing_list_anchors` covers relocated original
line/range coordinates and contradictory receipts at the production recovery
boundary. `TestAdversarialValidationPRFlow::test_same_sha_pass_does_not_skip_incomplete_publication_recovery`
covers both an existing PASS and no saved current-head verdict, asserting no
model invocation or merge and the emitted recovery phase and failed status.

## Local repair generation revalidation

Pending local generations receive verification of only their unsettled covered
roots, including already-resolved original roots. Unrelated findings are excluded.
The generation/head checkpoint prevents duplicate reviewer invocation after restart
or `--force`. An actionable same-head ordinary verdict routes to repair rather
than repeated full validation.

The scoped producer emits `pr.repair-delegation` with
`effect=local-validation-scoped`, `route_disposition=LOCAL_EXECUTION`,
`generation_id`, `examined_head`, `unverified_count`, and `unverified_targets`
(blocker ID, available thread ID, reason). Missing or inconclusive targets produce
`BLOCKED` and `local_phase=awaiting_validation`; complete scoped verification
produces `COMPLETED` and `local_phase=validation_complete`. Both defer PR
processing and never imply a full validation PASS or merge approval. Publication
and settlement failures emit `FAILED` with the retained phase and reason. A head
refresh emits `DEFERRED` with `effect=local-validation-head-refresh`.
Scoped closure uses `pr.review-thread-closure` with confirmed and unfinished
counts, the scoped effect, and the thread ID, phase, and reason for each unfinished
closure. When ordinary correction admission encounters only already verified
feedback at the current target, `pr.repair-delegation` reports `DEFERRED` with
`local_phase=verified_scope` and a reason explaining that independent review and
outstanding closure still apply. A bounded `scoped-local-closure-readback` event
records native receipt observations without claiming canonical acceptance. An
eligible independent attempt records `scoped-local-reconciliation` with its
attempt ID. The repair-delegation stage reports a specific authority refusal when
the remaining verified ordinary roots lack a matching canonical scope or
configured reviewer identity. The generic detail table displays these facts and the explicit-target
Reason reflects the deferral.

An unavailable ordinary Issue eligibility lookup can be reconciled by the
scoped read for the same adopted contract and exact authenticated roots.
Successful admission uses the existing `scoped-local-reconciliation` attempt
event and independent closure uses its existing receipt and trace. Missing,
changed or unrelated root evidence emits the existing
`pr.adversarial-validation` reconciliation wait with its reason. The worker
regression covers these paths with
`bash scripts/test.sh --ci-tests-only tests/test_local_review_validation.py -k incident`.

Exact ordinary roots owned by the pending generation, including human comments,
now enter this scoped lane without acquiring automatic thread-closure authority.
A saved empty-root failure can resume before reviewer entry when those roots are
available; the eventual event retains the same generation/head and actual
dispositions or unverified reasons. Executed or indeterminate reviewer attempts
remain suppressed. Explicit-target Reason and processing actions carry the
unverified reasons instead of reporting green CI as the deferral cause.

`tests/test_local_review_validation.py::test_production_pending_lane_excludes_unrelated_threads_and_reports_missing_target_in_mounted_view`
drives the production admission and scoped reviewer through partial results,
native GitHub report publication, settlement, and forced replay. Its collector and
mounted detail assertions retain the same unverified target and reason exposed in
the GitHub report. `test_same_commit_actionable_validation_routes_to_local_repair_even_with_force`
asserts repair routing and zero full-review or merge calls for both actionable
verdicts. `test_pending_scope_partial_result_is_visible_and_not_repeated_after_restart`,
`test_incomplete_verification_is_published_as_unverified_not_still_valid`, and
`test_pending_diagnostic_cannot_absorb_later_completed_report` cover durable
partial replay, malformed/omitted evidence, and concurrent publication scopes.
The production pending-lane test also drives resolved and unresolved ordinary
human roots through this same collector and mounted view.
`test_missing_roots_before_backend_entry_can_resume_at_same_head` verifies
same-head recovery and separate diagnostic/report publication;
`test_missing_root_recovery_claim_has_only_one_owner` verifies atomic readmission.
`tests/test_local_review_validation.py::test_ordinary_repair_after_scoped_verification`
drives ordinary processing through confirmed scoped publication and unfinished
canonical closure, then checks persisted allowance, durable job admission, and
both production trace stages on repeated evaluation. It also exercises new
feedback, a still-valid finding, changed head, base, contract or discussion,
compound roots, authenticated ordinary roots and refused controls, uncertainty,
and bounded continuation after the incident's older head-only settlement.
A root added after a published error admits one new evaluation. The trusted
ordinary-root case observes the actual read-only review input while leaving
the existing stage fields, canonical closure, and merge gate in place.
The existing local repair tests retain exact-root authentication, admission, and
causal settlement coverage. Run `bash scripts/test.sh
tests/test_local_review_validation.py tests/test_local_review_repair.py
tests/test_adversarial_validation_pr_flow.py tests/test_dashboard_observability.py`.

## Public diagnostic API (read-only consumer)

`/api/status` and `/api/logs` (see `docs/client-features/public-diagnostic-api.md`)
are an additional read-only consumer of `TraceCollector` snapshots, engine
worker/queue state and the slot snapshot. They add no trace emissions, origins,
outcomes or event-schema fields; the runnable regressions are `tests/test_public_api.py` and
`tests/test_public_api_incremental.py` (incremental `after_sequence`/`cursor` pages adopt the
collector's continuity snapshot at the HTTP boundary only, adding no emission authority).
`/api/validation-attempts` is observability-neutral for trace emission: it reads only the durable
review-audit attempt record captured by ordinary PR adversarial validation (no new origin, admission gate,
outcome, routing, resumption path or event schema), and `tests/test_public_validation_attempts.py` proves the
production `_handle_pr_merge` origin → audit capture → mounted HTTP route path.

# Complete CI job detail pagination

`tests/test_workflow_job_pagination.py::test_local_pr_repair_receives_failure_beyond_first_page`
drives the production `_handle_pr_merge` route with the real details reader and
proves that a later-page failure reaches log summarization and one local repair
invocation without merging. The same module covers 37/101/200-job listings,
run-URL logs, partial-page failure, and advisory exclusions. Run it with
`bash scripts/test.sh tests/test_workflow_job_pagination.py`.

This is observability-neutral: completing REST job-detail inputs introduces no
processing origin, admission gate, outcome, provider route, durable resumption
path, or trace schema change. Existing CI eligibility and repair execution
stages remain the dashboard's evidence; retrieving all jobs never implies
repair completion. See `docs/client-features/complete-workflow-job-pagination.md`.

Shared review-root association regression coverage: `tests/test_accepted_finding_bridge.py::test_shared_root_non_strong_owner_does_not_make_accepted_disposition_ambiguous` verifies that an accepted closure survives a separately retained historical owner without changing that owner; `test_shared_root_multiple_strong_owners_remains_ambiguous` preserves the reconciliation gate for genuinely ambiguous accepted sources. `tests/test_pr_finding_reconciliation.py::test_strong_regression_root_category_uses_declared_oracle_fields` checks historical oracle classification. Production continues to emit the existing `pr.adversarial-validation` and `pr.review-thread-closure` events with the derived `review_disposition`; this correction changes neither their schema nor the dashboard mapping of `RECONCILIATION_WAIT` and `REVIEW_VERIFIED`.

Strong-findings correction precedes reviewer admission at the audited head.
`pr.repair-delegation` emits `effect="strong-findings-before-validation"`,
`examined_head`, `handoff`, `wait_reason`, `blocker_ids` and
`ordinary_reviewer_admitted=false` for the accepted finding handoff; failures
retain the same effect/head with a concrete `reason`. Accepted delivery uses
`ACCEPTED_HANDOFF`, pending publication/association/delivery uses `DEFERRED`.
Neither is review clearance or merge completion. The existing durable decision
and provider repair journals resume this work before ordinary review, even with
`--force`. Run `bash scripts/test.sh tests/test_strong_findings_repair_order.py`
to verify no ordinary attempt/model call before correction, cloud deduplication,
unavailable-route deferral, trace facts and one combined review after observed
same-head completion.

External review feedback intake uses the existing `pr.repair-delegation` stage
and its unchanged `review-thread-repair` effect, route, local phase, and outcome
fields. Controller-assigned IDs are retained in the canonical ledger and repair
payload; they do not imply reviewer authentication, closure, or merge completion.
Ledger admission failure is a failed repair dispatch, never a successful handoff.
`tests/test_codex_cloud_pr_review_flow.py::test_external_and_managed_feedback_share_the_repair_bundle`
exercises production dispatch with the real ledger and bundle, verifies that
both identities reach the provider, and checks that no thread is resolved.
See [External review feedback tracking](client-features/external-review-feedback-tracking.md).

Ordinary Codex producer provenance remains private to the existing native
reservation. It adds no processing origin, event fields, provider route or
resumption authority. Optional freshness failures downgrade private capture without
changing the existing send outcome. Request-envelope integrity refusal uses the existing
failed `pr.repair-delegation` / `review-thread-repair` result; capture completeness
is never a dashboard receipt or separation verdict. The unchanged stage/outcome
mapping is exercised by `tests/test_codex_app_review_repair.py`; exact pre-wire
source/scope binding, unknown response retention and restart are exercised by
`tests/test_ordinary_repair_provenance.py`. Run both through
`bash scripts/test.sh --ci-tests-only tests/test_codex_app_review_repair.py
tests/test_ordinary_repair_provenance.py`.

Private runtime allocation for supervised no-edit providers is observability-neutral:
it changes only the HOME/TMPDIR writable roots supplied to the existing supervisor,
without changing admission, provider selection, outcomes, durable resumption, or trace
schemas. Existing `llm.local-execution` completion remains required; allocating runtime
state is not review clearance. Run `bash scripts/test.sh tests/test_opencode_noedit_live.py`
with the pinned CLI to verify real no-edit startup and refusal of stale session roots.
See [Invocation-local filesystem confinement](client-features/invocation-filesystem-confinement.md).

# Durable local conflict-repair execution

Issue #2558 changes the execution and recovery boundary behind an already
accepted local merge-conflict job, but adds no dashboard event schema or new
processing stage. The adapter's result remains a durable local-job artifact;
external publication and the existing `pr.mergeability-remediation` outcome stay
owned by downstream controller code. `tests/test_local_conflict_repair_job.py`
exercises exact H/B merge evidence, editor-entry refusal after authority changes,
and controller-produced clean completion without treating any of those states as
an externally published repair.

# Attempt-bound local job evidence

`LocalJobStore` adds a durable resumption boundary but no production dashboard
event yet: this stage is only the evidence producer and has no worker/domain
adapter from which a scoped trace can truthfully report execution. In
particular, accepted, claimed, and `result_recorded` envelopes must not reuse a
completion outcome or the existing `LOCAL_COMPLETED` presentation. A later
consumer integration must add its production trace and mounted-view contract
when it becomes responsible for execution or downstream effects.

`tests/test_local_job_handoff.py` is the runnable contract for this currently
headless boundary. It covers real Issue and PR admission authorities, durable
reopen, one-winner contention, stale-write rejection, restart reconciliation,
atomic upstream ownership transfer versus adapter entry, exact-job result
artifacts, and the explicit separation between invocation evidence, downstream
pending, and terminal settlement. Run `bash scripts/test.sh
tests/test_local_job_handoff.py`.

## Durable local-job continuation evidence

`LocalJobStore` now also persists executor-fenced provider-session, background
task, result-frontier, candidate-output, and continuation-command evidence for an
accepted local job. This is a durable resumption-path extension, but remains a
headless evidence producer: it performs no provider dispatch and therefore adds
no processing origin, trace event, outcome, or dashboard renderer. In particular,
waiting, reconciliation, and command admission never reuse `LOCAL_COMPLETED` or
make downstream effects eligible. `tests/test_local_job_continuation.py` crosses
the real admission, claim, workspace-binding, SQLite reopen, stale-executor, task
frontier, and ambiguous-command boundaries. Run `bash scripts/test.sh
tests/test_local_job_continuation.py tests/test_local_job_handoff.py`.

Recovery of a retained Muse continuation remains on this durable evidence
boundary. The store now exposes the original absolute invocation deadline and a
specific reconciliation reason, while executor-token replacement identifies
the sole recovery writer. These are durable diagnostic fields rather than a
new structured dashboard event: detached recovery can run without an active
execution trace scope, and emitting a scoped success event would incorrectly
attribute an old accepted job to the startup poll that found it. Existing
local-job admission and downstream completion events remain unchanged. Run
`bash scripts/test.sh tests/test_local_job_runner.py
tests/test_local_job_continuation.py` to exercise the production recovery
entry, contested fencing, deadline refusal, and recovered downstream boundary.

Recorded Muse timeout/interruption results now reach their existing negative
finalization boundary once the retained host and its process group are proven
stopped. They emit `issue.local-publication-finalization` with disposition
`failed` or `interrupted` and outcome `FAILED`, rather than remaining deferred
while waiting for a successful assistant result that cannot exist. No new origin,
event schema, outcome value, or dashboard renderer is added. A live or unverified
writer still leaves the job pending; failure never authorizes PR publication.
Recovery uses the retained continuation executor token for both artifact and
downstream checkpoints, preserving takeover fencing.

Run `bash scripts/test.sh
'tests/test_explicit_local_issue_completion.py::test_explicit_issue_waits_for_local_execution_and_finalization[continuation_timeout]'
tests/test_local_job_runner.py tests/test_local_job_continuation.py` for the
production adapter/runner/finalizer path, exact execution release, unchanged
single-target failure event, mounted Issue detail, replay without a second
backend call, and live/unknown/descendant-writer refusal controls.

## Durable local runner execution

Runner admission and recovery are now restricted to the explicitly supplied
repository and registered job kinds, including exact-job command scopes. The
durable job row remains the production evidence for pre-provider ownership;
foreign controllers cannot change its state, execution incarnation, diagnostics,
or completion notifications. This changes admission scope without adding event
fields or claiming domain completion. Run `bash scripts/test.sh
tests/test_local_job_runner.py` for
`test_repository_scope_preserves_foreign_jobs_through_every_runner_phase` and
`test_foreign_runner_cannot_reclaim_a_live_job_with_an_unresolvable_container_pid`:
they cross the actual runner/SQLite boundary and assert preserved foreign rows,
uninterrupted own-job execution, and repository-local completion wakes.
`test_released_pending_row_cannot_enqueue_another_future_while_its_job_is_active`
also verifies that an externally released pre-entry row cannot accumulate
duplicate invocation-admission handles or hide the original active future.

`LocalJobRunner` adds durable provider-entry, runner-owner, actual-result, and
downstream-eligibility evidence to the same repository-scoped local-job store.
This is deliberately not presented as an existing `TraceCollector` completion:
the separately owned Issue/PR downstream consumer has not yet published its
domain outcome. The durable store is the truthful production observation at
this boundary; `tests/test_local_job_runner.py` crosses the real runner thread
and domain-adapter provider boundary, verifies finite capacity and drain
admission, reopens the store to recover committed results and authoritatively
dead pre-provider owners, suppresses ambiguous-owner replay, and verifies that
blocking downstream callbacks never occupy the submitting worker. It also
crosses the artifact-to-result crash window and verifies that same-process
downstream recovery settles the original invocation admission handle. These
recovery transitions retain the existing local-job schema and do not claim a
domain completion trace. Run `bash
scripts/test.sh tests/test_local_job_runner.py`.

The full-job Issue workspace producer records the fetched source identity,
private repository, and result manifest in durable local-job evidence. Its
production adapter is covered by the worker-independent and explicit-local Issue
routes below; preparation alone never claims provider entry or downstream
completion. The producer adds no separate processing origin, provider selection,
or event schema. `tests/test_issue_job_workspace.py` exercises the real Git
boundary, concurrent model-entry barriers, fresh remote-source preparation,
restart-readable results, and model-created-HEAD rejection. Run `bash
scripts/test.sh tests/test_issue_job_workspace.py tests/test_local_job_handoff.py`.

Terminal PR resumptions now emit `pr.pending-work-resume-refresh` or
`pr.merge-operation-resume-refresh` with `SUPERSEDED`, `reason=PR is terminal`,
and observed `state`/`merged` facts. Their execution also finishes as superseded
before implementation admission. Existing rendering shows the obsolete refresh
without a merge-delivery stage; the slot panel reflects ordinary reconciliation
releasing an idle standalone reservation while retaining live executions.
Run `bash scripts/test.sh tests/test_terminal_pr_resumption.py
tests/test_merge_operation_resumption_isolation.py tests/test_dashboard_observability.py`
for real handlers, durable stores, repeated due selection, and production trace
evidence reaching the mounted detail view. No schema or renderer changes.
# Explicit-local PR correction handoff

PR admission blocked by a retained execution or occupied capacity returns
`PRProcessingOutcome.DEFERRED`, matching the existing deferred
`pr.implementation-admission` trace and worker outcome. The mounted detail
regression covers both waits and successful admission:
`bash scripts/test.sh tests/test_dashboard_observability.py::test_claude_pr_slot_admission_reaches_detail_view`.
Fair local-job scheduling and fresh workspace binding on positively unentered
PR retries reuse existing runner/provider-entry and downstream traces; neither
preparation nor a rejected entry emits completion. Run
`bash scripts/test.sh tests/test_local_job_runner.py tests/test_pr_repair_workspace.py`
for later-job progress, exact-incarnation rebinding, disposal of released
unentered directories, and entered-work fencing. Pre-entry disposal is
observability-neutral: it changes filesystem retention only, while the same
pending transition, rejected provider entry, and downstream publication evidence
remain authoritative. Disposal never emits repair success or provider completion.
The repeated-refusal regression
`tests/test_z_local_ci_repair_job.py::test_repeated_pre_entry_refusals_do_not_accumulate_workspaces`
drives production CI admission, preparation, runner release, and immediate
cleanup, with zero editor calls and no result artifact. Cleanup decisions remain
in the ordinary logs. No event schema or renderer change is required.

The `pr.repair-delegation` stage reports an accepted/deferred local handoff with
its local phase while the durable local-job runner owns execution independently
of the PR worker. Runner completion schedules a durable PR invalidation, so the
ordinary current-head review and validation stages remain the authoritative
observable outcome rather than treating job acceptance as correction success.
Provider entry is recorded only after post-worktree authority revalidation;
definitely unstarted retries therefore emit no false completion. Restart may
recover a retained `publication_pending` controller checkpoint into the same
downstream PR invalidation without model reentry. PR-only runners filter both
execution and downstream discovery by job kind, so Issue finalization cannot
be presented as PR validation. These changes add no event schema or renderer
shape; `bash scripts/test.sh tests/test_pr_correction_job.py
tests/test_local_job_runner.py` is the runnable production-to-durable-wake
contract.

## Worker-independent local Issue handoff

The `issue.dispatch.local-job` stage emits `ACCEPTED_HANDOFF` with the selected
backend, durable `job_id`, and job state. This is intentionally not a completed
implementation event. After acceptance, the originating queue worker is free
and disappears from Active Workers, while the Issue's implementation slot and
the pending/running local-job record remain authoritative in-flight evidence.
Final publication continues to emit
`issue.local-publication-finalization`; only that separately owned finalizer
may report publication or terminal no-change/cannot-fix settlement.

## Explicit single-Issue local completion

Positive predecessor-terminal reconciliation emits
`llm.muse-retained-task-reconciliation` (`COMPLETED`, label `Retained Muse
predecessor reconciliation`) inside the live or resumed Issue execution, with
the task count, durable job identity, and native-journal evidence source.
It does not mean the PR was published. `bash scripts/test.sh
tests/test_muse_retained_result.py` exercises both the real MSP result boundary
and the production explicit recovery route, including the mounted Issue detail
stage in `test_issue_resume_recovers_retained_candidate_without_model_call`.
That mounted-view regression also traverses validated native omitted-tool-delta
markers and 174 retained predecessors. The event and publication semantics are
unchanged: only positively retained terminals authorize reconciliation; omitted
output deltas cannot manufacture completion.

Explicit `--only --resume` emits `issue.local-session-resume` under the exact
requested Issue with origin `explicit-single-target`. A completed outcome follows
confirmed session output and controller publication; an unsafe, missing, stale,
or unresolved continuation is deferred. It bypasses fresh Issue dispatch, so no
new `issue.dispatch.local-job` acceptance is emitted. The existing finalizer emits
`issue.local-publication-finalization` within this execution. The runnable
production-to-view regression is
`bash scripts/test.sh tests/test_explicit_issue_resume.py`, including
`test_only_resume_uses_retained_muse_session_and_publishes`, which starts with a
retained interrupted job, drives the actual MSP host, checkpoints its edits,
and mounts the Issue detail diagram. Publication replay and refusal controls
must not appear as successful provider re-entry.

Durable Muse Issue interruptions and timeouts with a retained session/root and
proven writer settlement emit `issue.local-session-pause` from `local-backend`
with DEFERRED. Facts retain `job_id`, `backend`, `provider_session`, and the bounded
reason. The job becomes `paused`, keeping its implementation execution and files;
it has no terminal result artifact and cannot publish or trigger validation.
Explicit `--resume` atomically reclaims that same job/session/root and emits the
existing resume/finalization outcomes. A live or unknown old writer still refuses
continuation. Ordinary duplicate diagnostics direct paused work to `--resume`.

Run `bash scripts/test.sh tests/test_issue_interruption_resume.py
'tests/test_explicit_local_issue_completion.py::test_explicit_issue_waits_for_local_execution_and_finalization[continuation_timeout]'
tests/test_implementation_skip_diagnostic.py` for real protocol-host timeout,
repeated interruption, killed-controller/store-reopen continuity, exact remote
file publication, single session creation, executor identity preservation,
pause-to-mounted-Issue detail, honest deferred completion, and resume guidance.
Existing generic stage rendering displays the new pause event; no structured
event fields or renderer shapes change.

The exact-session resume tests also exercise an orphaned predecessor terminal
reported during admission. Only a terminal correlated to the durable predecessor
can be treated as historical evidence; unknown-turn and foreign-session controls
still defer. Existing resume trace outcomes reflect the new turn's actual result,
never the predecessor's cancellation. Usage-limit retention and resumption share
the pause event and are covered by `tests/test_issue_interruption_resume.py`.

`process-issues --only` runs only the exact accepted local Issue job and waits
through controller-owned publication. `issue.dispatch.local-job` still denotes
ACCEPTED_HANDOFF. The finalizer emits `issue.local-publication-finalization`
with origin `explicit-single-target` for command-owned completion (daemon
recovery retains `startup-recovery`). Facts retain `job_id`, `disposition`,
`pr_number`, `diagnostic`, and `owner_restored`; published/no-change dispositions emit COMPLETED,
failed/interrupted/cannot-fix dispositions emit FAILED, and pending publication
emits DEFERRED. No renderer or event schema changes are needed: existing stage
results display these outcomes, while acceptance remains in-flight evidence.
Run `bash scripts/test.sh tests/test_explicit_local_issue_completion.py
tests/test_local_job_runner.py` to verify actual private-clone edits, confirmed
local Git push, exact-job isolation, single invocation, command waiting, and
finalization trace origins/outcomes including refusal and publication failure.

Exact manual Issue publication recovery uses the existing
`issue.local-publication-finalization` stage. Automatic remote-head conflicts
emit DEFERRED with `pending_reason=remote_head_conflict`, preserving original
publication checkpoints. The authenticated `pr-safety recover-issue-publication`
entry scopes the event to the retained Issue under `explicit-single-target`,
with `manual_recovery=true`, the actual disposition and PR number, a diagnostic,
and `pending_reason=recovery_unavailable` for failed evidence validation.
COMPLETED means publication ownership was associated, never review, CI or merge
completion. No new provider execution event is emitted. The generic detail view
needs no renderer changes. `tests/test_issue_publication_recovery.py` drives
production CLI and automatic runtime emissions through the mounted detail view,
asserting completed/deferred outcomes and independently checking zero push,
PR-create and model calls for recovery. Its real Git and controlled native REST
fixtures also cover restart before/after the separate operator receipt and a
last-moment head change before association. Run `bash scripts/test.sh
--ci-tests-only tests/test_issue_publication_recovery.py
tests/test_issue_job_finalizer.py tests/test_git_commit.py`.

Ordinary ingress now corroborates the settled operator receipt independently of
product-role discovery. It emits no provider creation, publication or review
completion claim. Missing/stale/conflicting recovery authority retains DEFERRED
at `pr.origin-validation`, with the publication failure reason;
valid recovery lets normal subsequent PR stages decide their own outcomes.
`tests/test_issue_publication_recovery_ingress.py::test_cli_settled_recovery_reaches_real_empty_history_ingress`
drives automatic deferral, the production operator CLI, persisted/reopened stores,
the production provenance resolver and current publication validation. Its
moved-head deferral reaches the mounted PR detail; successful ingress adds no
false gate completion. The same file tests stale/missing/supplied-only evidence,
including native continuation-head validation.
Run `bash scripts/test.sh --ci-tests-only
tests/test_issue_publication_recovery_ingress.py
tests/test_cloud_pr_followup.py::test_controller_publication_ordinary_review_ingress`.

References to accepted historical tasks for the same Issue reach ordinary
review without a false `pr.origin-validation` deferral when only the body
suggests a conflict. This includes a single URL pointing to a known different
head. Competing exact publication heads still defer. The worker checks author
admission at candidate creation and again after adjudication refresh.
`tests/test_managed_codex_app_pr_attribution.py::test_unattributed_candidate_rechecks_author_after_ingress`
exercises both gates without the async queue.
Unavailable optional launch, linked Issue or unbound job history alone also
produces no deferral for an unrelated human PR. A managed task with a
second reference or missing authority remains deferred before review.
The #6270 replay checks the final origin gate before the allowance read.
Run `bash scripts/test.sh --ci-tests-only
tests/test_codex_pr_attribution.py::test_task_links_at_ordinary_ingress_and_merge_preflight
tests/test_managed_codex_app_pr_attribution.py::test_managed_task_with_secondary_reference_defers_at_ingress
tests/test_managed_codex_app_pr_attribution.py::test_managed_ingress_requires_current_evidence`.

Recovered-origin family coalescing is trace-neutral: it changes repeated reads
inside one provenance proof, with independent closing native validation, but
creates no origin, outcome or provider/review completion event. The unchanged
`pr.origin-validation` stage still emits the actual deferred reason
on quota exhaustion, stale evidence or conflicting ownership. The public processor
regression `tests/test_recovered_pr_family_validation.py` drives real automatic
finalization, operator CLI recovery, reopened stores and ordinary processing to
the actual CI/review-routing gate (controlled pending CI). Its 300-GET primary
quota control reproduces the old deferred stage and verifies the revised route
reaches that next gate without a model, branch push or PR-create effect. The
existing mounted-detail regression above remains the production-to-view oracle;
there is no schema or renderer change. Run `bash scripts/test.sh --ci-tests-only
tests/test_recovered_pr_family_validation.py
tests/test_issue_publication_recovery_ingress.py`.

The command-owned `issue.local-completion` execution binds finalization events
to the requested Issue and reports its terminal outcome after the runner returns.
CLI JSON response extraction changes no provider-entry event or schema: a
confirmed summary authorizes result checkpointing, not publication by itself.
Malformed/failed streams and `CANNOT_FIX` produce failed command completion;
`tests/test_issue_job_workspace.py` supplies the invalid-stream negative controls.

New local Issue implementations and retries fetch `origin`'s configured base
branch into an empty private repository and pin that fetched commit. This changes
source selection without adding origins, providers, trace fields, or stages.
`issue.dispatch.local-job` remains acceptance evidence; workspace preparation is
still before provider entry. A missing remote branch or failed fetch records a
failed local result with `provider_entered=false`; the existing
`issue.local-publication-finalization` and command completion stages display
FAILED without commit, push, PR creation, or a local LLM start event.
Finalization releases only the transferred execution ID on pre-binding failure,
so its implementation-slot projection no longer remains falsely active; a newer
execution is preserved (`tests/test_issue_job_finalizer.py`). A successful
fetch is preparation evidence, not implementation or publication success.
`tests/test_explicit_local_issue_completion.py::test_explicit_issue_waits_for_local_execution_and_finalization`
now covers stale shared HEAD, new retry identity, and failed fetch through the
production adapter/runner/finalizer and mounted Issue detail, including confirmed
remote commit ancestry. Run `bash scripts/test.sh
tests/test_explicit_local_issue_completion.py tests/test_issue_job_workspace.py`.

The explicit local completion regression also mounts the production dashboard
Issue detail route and asserts that local completion, publication finalization,
and their actual outcomes reach its diagram. Refused entry displays Deferred
without a publication-finalization stage.

Disposable-directory exclusion during Issue result capture is observability-neutral:
no admission authority, provider routing, event schema or terminal-outcome rule
changes. Untracked cache writes stay outside result manifests; tracked and other
result changes retain their fail-closed publication verification.
Run `bash scripts/test.sh tests/test_issue_job_workspace.py` for tracked-path,
dirty-shared-context exclusion and generated-result controls.
The finalizer uses the same verified file scope and excludes untracked disposable
output from staging. Cache-only activity keeps the existing no-change completion;
actual source drift keeps the existing pending disposition. Explicit-completion
and finalizer regressions verify these outcomes and confirmed remote Git contents.

Tracked files covered by a later ignore rule remain publishable through the
same finalization stage. `tests/test_issue_job_finalizer.py::test_tracked_ignored_context_is_published_without_ignored_runtime_output`
verifies their remote contents and exclusion of ignored untracked output.
Separating tracked updates from new-file staging changes no event schema,
ownership, or origin; publication still emits COMPLETED only after its confirmed
remote Git and PR effects.

Unsettled local Issue jobs keep their implementation executions after the
accepting controller exits. Publication recovery may restore only the same
unretired owner incarnation after fresh Issue/family generation verification;
it never invokes the provider again or replaces a newer owner. The existing
`issue.local-publication-finalization` event reports `owner_restored=true` only
for that verified reconstruction. Run
`bash scripts/test.sh tests/test_local_issue_owner_recovery.py` for real durable
job and Git publication coverage, including changed/unreadable contracts,
replacement and retired owners, and unavailable job-authority negative controls.

Settled-job replay reports the same terminal finalization outcome from exact
artifacts and effect receipts, including after workspace disposal. A daemon
winning publication no longer produces a later false DEFERRED command result.
The real-Git replay in `tests/test_issue_job_finalizer.py` verifies that this
emits no duplicate publication effects; stage IDs and origins stay unchanged.

Local Issue prompt selection is observability-neutral: dispatch still emits
ACCEPTED_HANDOFF and the existing local completion/finalization stages own the
terminal outcome. The editing-only prompt changes neither admission nor provider
routing, and a returned summary alone still cannot claim publication. The actual
stored-input regression is `bash scripts/test.sh tests/test_cloud_backend.py`;
explicit completion regressions verify the terminal production-to-view contract.

Muse background observation is also observability-neutral at this producer
stage. The accepted local-job runner now binds the production Muse transport to
its fenced job identity, and the client durably records provider-local
task/result and continuation snapshots. These snapshots are recovery evidence,
not processing events: they do not add a processing origin, admission gate,
terminal domain outcome, structured trace event, or dashboard renderer. In particular,
foreground `turn/completed` and a candidate assistant item do not change the
existing local-job completion stages while task results remain outstanding.
The later scheduler integration owns production resumption and any corresponding
dashboard lifecycle.  Run `bash scripts/test.sh
tests/test_muse_background_observation.py tests/test_local_job_continuation.py`
to verify the current evidence boundary and durable fence. The separately
pinned real-host conformance in `tests/test_muse_background_live.py` earns the
Muse runtime support claim but emits no Auto-Coder processing event, so it does
not add a dashboard stage or change this observability-neutral assessment.

Live continuation now composes that evidence with both production local-job
adapters. The existing backend interaction remains open across the background wait
and native continuation, while the durable local job remains running until the
frontier-bound final output and writer settlement are confirmed. Therefore no new
processing origin, admission outcome, structured event, or dashboard renderer is
introduced: premature completion is suppressed rather than represented by a new
terminal state. `tests/test_muse_msp.py`, `tests/test_local_job_runner.py`, and
`tests/test_pr_correction_job.py` exercise the transport-to-runner handoff and the
Issue/PR-correction bindings. Runner artifact persistence, result recording,
recovery, and downstream promotion all carry the same executor token; transformed
domain manifests remain distinct from the provider output retained by the
continuation fence.
Late same-session activity observed during host shutdown is folded into that same
durable snapshot. It suppresses the existing terminal outcome rather than adding a
new trace event or dashboard state.
`tests/test_muse_msp.py::test_issue_adapter_runner_delivers_gate_controlled_muse_background_result`
crosses accepted Issue admission through the real production adapter and runner for
both successful completion and late-activity suppression.
`test_pr_correction_adapter_runner_delivers_gate_controlled_muse_background_result`
crosses the corresponding admitted correction, exact-head workspace, production
adapter, runner, and validation wake while retaining the same trace schema.
CI-failure and merge-conflict adapters also bind their existing Muse interaction
to the durable PR job. `tests/test_muse_msp.py::test_pr_repair_runner_records_real_muse_failure_for_cleanup`
crosses the real fixture transport, adapter, runner, finalizer and cleanup;
unresolved tasks and multiple sessions retain the workspace. This binding adds
durable settlement evidence to the existing local backend interaction, without
adding an origin, outcome, structured event or dashboard renderer.

The Issue #2506 scheduler adoption is observability-neutral. Candidate
collection now consumes the typed PR progress-policy route from the same single
current-head CI observation passed to the existing deployment-approval owner;
it removes a duplicate decision/read rather than adding a processing origin,
admission outcome, durable-resumption stage, provider route, structured event,
or dashboard rendering state. The existing `pr.ci-observation`, CI-watch, and
selected-candidate handler events remain the production-to-view contract.
`bash scripts/test.sh tests/test_known_empty_ci_conflict_admission.py
tests/test_pr_progress_policy.py tests/test_pr_lifecycle_contract.py` exercises
the real decoder, collector projection, handler projection, and retained
durable-watch boundary.

Issue #2506's diagnostic correction changes only human-readable log/action
wording: `KNOWN_EMPTY` now reports absent observations, while genuine pending
CI retains the executing-check wording and collector logs separately identify
route exclusion or retention. It adds no structured event field, outcome,
stage, origin, or dashboard renderer; existing CI availability and policy-route
evidence remain authoritative rather than the diagnostic text.

# Issue implementation execution service

Issue ownership-to-dispatch orchestration now runs through
`IssueImplementationService` for every ordinary Issue entry. This extraction is
observability-neutral: the controller supplies the existing trace callbacks,
and provider selection, dispatch outcomes, retry facts, non-start evidence, and
slot-release stages keep their established names and meanings. In particular,
handoff success remains provider-entry evidence rather than model completion,
publication, or merge evidence. Focused production-boundary coverage remains in
`tests/test_issue_implementation_worker.py` and
`tests/test_implementation_ownership.py`.
Durable local PR CI/conflict admission (issue #2555) is observability-neutral:
the ordinary local CI and definitive-conflict selectors now stop at a retained
`LocalJobStore` envelope before execution but add no new processing origin or
completed effect. Existing `pr.repair-delegation` stages remain authoritative
only for their emitted accepted/deferred outcome; job admission is not
publication, green CI, review clearance, or merge completion. Focused storage
and production-boundary coverage is in `tests/test_local_pr_repair_job.py`,
`tests/test_ci_repair_focused_verification.py`, and
`tests/test_pr_repair_dispatch.py`.
## Durable local PR CI/conflict handoff

Ordinary local CI-failure and merge-conflict routing now returns a typed `DEFERRED` repair handoff after the exact-head job and implementation-execution binding are durable. Existing PR repair-delegation and base-update traces remain authoritative: admission is active-job evidence only, never publication, passing CI, approval, merge, or slot retirement. The independently polled repository runner and exact-head finalizer produce later execution and publication evidence, followed by a fresh PR evaluation.

The production producer records `pr.repair-delegation` with
`effect=local-pr-repair-admission`, `repair_kind`, `backend`, `admission_status`
(`admitted` or `deferred`), `job_id`, and `reason`. Both cases have outcome
`DEFERRED`: only an admitted job has a job ID, and neither outcome means provider
entry, a completed repair, publication, or merge. A healthy ledger's absent
optional namespace permits a first repair; corrupt/unreadable state still refuses
admission. The selected backend comes from `[backend_for_failed_pr].order` or the
ordinary selector's local candidates without initializing a client. An empty
candidate set has an explicit reason instead of a generic blocked-admission loop.
The generic mounted detail renderer and structured event schema are unchanged.

For durable local conflict repair, an unreadable or changed base branch tip
uses the existing deferred admission diagnostic. A verified already-current
head settles without provider entry, publication or a new-head wake, so it
does not produce a remediation-completed trace. The exact-candidate check still
controls whether publication enqueues the existing new-head processing path.
The real-Git boundary regressions run with
`bash scripts/test.sh tests/test_durable_local_pr_repair_lifecycle.py`.
After admission, a positively changed tip produces a durable superseded result
and releases the exact execution through ordinary settlement. The replacement
claim uses the existing admission event and a new job ID. Neither supersession
nor a retry after an unreadable ref produces provider or publication evidence.

Runnable production-to-view coverage:

```bash
bash scripts/test.sh tests/test_local_pr_repair_admission_regression.py
```

`test_first_local_repair_admission_replays_and_reaches_mounted_detail` covers
real first-use CI/conflict admission, a cloud-only ordinary pool with a configured
local repair alias, retained execution identity, duplicate observation, no provider
entry, and the mounted stage. `test_refused_admission_preserves_reason_in_mounted_detail`
covers corruption of either ledger and an explicitly disabled repair pool, with no
job/receipt and the original refusal reason in the collected stage. Strict guard
regressions additionally preserve exhaustion and required-state errors.

Explicit restart attachment, including `--force`, also emits this stage with
`admission_status=retained`, the original backend/job ID, and
`execution_restored`. The latter is true only when a never-started pending
job's missing execution record was restored under its existing idle lifecycle
owner. A competing execution, missing claim/owner, or unknown provider entry
remains `DEFERRED` with the refusal reason and no new admission. Attachment
does not report editing, publication, or merge completion. The generic detail
renderer displays the existing facts table without a schema change.

`test_changed_base_retires_unentered_job_and_executes_fresh_repair` drives
explicit processing through strict changed-base observation, atomic retirement of
the unentered job, fresh admission, and runner execution. Production emits the
same stage with `admission_status=superseded`, the retired job ID and backend,
the retirement reason, and `provider_started=false`. The test checks these facts
and the mounted detail rendering before verifying the replacement job's retained
base identity. `test_stale_retirement_preserves_uncertain_or_claimed_jobs` covers
unavailable/incomplete reads and concurrent runner ownership; neither admits a
replacement. `test_explicit_pending_reason_includes_preparation_failure` verifies
that the explicit result preserves the runner's operational diagnostic.

For ordinary CI supersession (#3246), the durable invalidation worker emits
`pr.repair-delegation` with `admission_status=superseded`, `prior_state`,
`prior_head`, `current_head`, the old job ID and `provider_started=false` after
the matching release. The facts table distinguishes this deferred old job from
the current head's review. If the runner refuses entry before retirement, the
single successful retry reports `prior_state=pending` and the original job ID.
The failed RUNNING comparison emits no supersession event.
If provider entry wins, `pr.implementation-admission`
defers without a supersession event. Release replay does not report another
repair. Run `test_ordinary_webhook_races_workspace_entry` and
`test_ordinary_ci_retirement_restart` in the recovery file below for the
worker, SQLite checkpoint, slot and restart assertions.

Same-target route supersession (#3386) emits the same deferred
`pr.repair-delegation` stage with `reason=CI_ORIGIN_UPGRADED`, equal
`prior_head` and `current_head`, the retired job ID and `provider_started=false`.
The mounted detail facts show which job was released. A replayed release
does not emit another supersession. Run
`bash scripts/test.sh --ci-tests-only 'tests/test_cloud_pr_followup.py::test_original_thread[False-upgrade]' 'tests/test_cloud_pr_followup.py::test_original_thread[False-upgrade_restart]' tests/test_cloud_pr_followup.py::test_upgrade_refusals`
for the ordinary controller, mounted detail, restart and send boundaries.

An unavailable CI release journal uses the existing pending startup
reconciliation obligation. It emits no new supersession or publication event.
`test_startup_retries_unavailable_ci_release_before_slot_reconciliation` in
`tests/test_local_pr_repair_recovery.py` covers the retained obligation and
exact release on recovery. For the separate, logged cleanup failure run
`bash scripts/test.sh tests/test_local_job_workspace_cleanup.py::test_startup_reclamation_failure_does_not_block_reconciliation`.

Workspace preparation fetches the admitted base SHA even if the remote base
branch tip has advanced while strict PR metadata still advertises that SHA.
This is observability-neutral: the retained job, execution, provider routing,
admission event, result manifest, and publication gates keep the same identities
and meanings. No replacement-admission event is appropriate for branch-tip
movement alone. Run `bash scripts/test.sh tests/test_pr_repair_workspace.py
tests/test_z_local_ci_repair_job.py` for real-Git workspace regressions and the
moving-base production runner case, which verifies one editor entry and a result
manifest retaining the admitted B for the original job.

```bash
bash scripts/test.sh tests/test_local_pr_repair_recovery.py tests/test_local_pr_repair_engine_entry.py tests/test_local_issue_owner_recovery.py
```

`test_explicit_restart_runs_only_original_pr_job_and_reaches_mounted_detail`
drives the production explicit entry, real stores, local runner, finalizer and
mounted detail view for standalone and Issue-owned PRs, with and without a
missing execution and `--force`. It asserts the original execution/job identity,
one invocation, deferred outcome, and unchanged lifetime owner. The controlled
adapter returns `CANNOT_FIX`; settlement is not evidence of a published repair.
`test_missing_execution_refuses_uncertain_or_competing_authority` verifies that
refused recovery never reaches a fresh offer or changes slot state.
`test_dead_pr_controller_retains_every_unsettled_job_execution` checks all three
PR job kinds and every job state, foreign-repository isolation, and reclamation
only after settlement or absence of retained responsibility.

Explicit fresh management initialization reports its one-time request, launch,
unknown outcome and authenticated readiness through the private local status
command and bounded supervisor log messages. It does not create a dashboard job
or change the dashboard event schema; a process launch alone is not reported as
authenticated readiness. The isolated fresh-initialization and supervisor tests
exercise refusal, claim and status boundaries.
An incomplete host namespace scan records its attempt and PID/TID in the host
observer's warning sink. Up to two further complete observations revalidate host
authority and procfs visibility; they never reuse partial absence evidence or
repeat a launch claim. These host-only observations do not create worker
dashboard events or change the existing availability/readiness interpretation.
Run `bash scripts/test.sh tests/test_management_fresh_initialization.py` for
bounded rescan/refusal regressions; the dedicated root host selection in
`supervisor-integration-tests.yml` retains its 19 real cases and no-skip check.

## Local PR repair startup recovery

The existing pending-work snapshot reports retained local PR repair
publication under stage `local-pr-repair-finalization`, with an entity of
`local-job:<job-id>` and the execution incarnation as its revision. Its status,
deadline, retry count, unfinished finalization effect, and operational block
use the same production-to-dashboard contract as other pending-work stages.
Rediscovery intentionally preserves those fields; publication receipts remain
in the local-job effect journal rather than being inferred from the presence
of a pending-work row.

The existing snapshot reason `indeterminate_local_commit` denotes a waiting
repair with a scheduled proof check. It is neither a throttle attempt nor
a publication result. The finalizer emits no new processing origin or
terminal trace for this wait. Run
`tests/test_pr_repair_finalizer.py::test_commit_proof_scheduler` for the
scheduler, receipt and strict-read checks. An accepted authenticated PR
delivery can advance the existing deadline after local receipt validation.
This preserves the existing invalidation origin and finalization identity.

### Accepted closure discussion after a newer ordinary PASS

The production recovery path continues to emit the existing
`pr.review-thread-closure` unfinished phase/reason when retained discussion is
changed or cannot be confirmed, including when a newer plain PASS supersedes
the ordinary verdict. The accepted closure remains the dependent source until
an actual scope-bound independent correction supplies current discussion
evidence. That correction is retained in the ordinary effective-decision
record; the original closure publication and effect operation identities stay
unchanged, so uncertain writes are reconciled rather than silently retried.
There is no new event schema or dashboard projection: the existing unfinished
reason and retained ordinary attempt identify the block and its reevaluation.

Run `bash scripts/test.sh tests/test_single_review_ordinary_closure_flow.py`.
`test_newer_plain_pass_does_not_replace_accepted_discussion_binding` drives the
production forced ordinary review, reconstruction, publication and merge paths
with add/edit/delete, unchanged and authenticated receipt-only controls. It
checks both retained resolved closures and pending publication, fresh
STILL_VALID/ADDRESSED outcomes, and refusal of replacement records with changed
scope, missing source coverage or missing/mismatched thread evidence.

### Semantic PASS awaiting native thread settlement

A completed ordinary semantic PASS with unfinished required GitHub thread
effects emits `pr.adversarial-validation` as `DEFERRED` with
`phase=thread-settlement` and the visible review disposition
`VALIDATED — THREAD RESOLUTION PENDING`. The retained attempt and normalized
assessment are reused across ordinary reentry and reconstruction; repeated
settlement reads emit the existing `pr.review-thread-closure` unfinished facts
without another reviewer execution. Neither this disposition nor a semantic
PASS renders review completion, approval, or merge completion. After
authoritative settlement confirmation, the same attempt emits the existing
final review publication and merge events once. No event schema or processing
origin changes.

Run `bash scripts/test.sh tests/test_single_review_ordinary_closure_flow.py -k
unresolved_thread_reuses_semantic_pass_until_authoritative_resolution` for the
production coordinator, durable assessment reuse, pending visibility, final
publication, and merge-boundary regression.

The ordinary-only recovery path also retains its original assessment after
native resolution becomes authoritative, even when optional Strong review is
disabled. It uses the existing deferred thread-settlement and completed PASS
events; no schema, origin, or dashboard projection change is required. Run
`tests/test_ordinary_pass_settlement_resumption.py` for mocked unconfirmed/failed
settlement, reconstruction, incomplete readback, once-only publication, existing
authority guards, and the deferred-to-completed production trace assertions.

### Recorded open-target enumeration

`AutomationEngine._reconcile_open_github_entities` supplies the dashboard's
advisory open identities from its existing complete strict enumeration. Successful
strict per-target reads update open/closed/404 observations before admission
filtering; they never confer execution authority. `get_status()` projects those
rows and `open_target_observation` (availability, complete observation time, source
and diagnostic reason). `dashboard.py` renders the tested `open_targets_notice`
projection, distinguishing unavailable, stale and observed empty from known rows.
Transport failures retain prior targets. This changes no trace event schema or
public diagnostic allowlist, and it adds no GitHub polling.

Verification: `pytest -q tests/test_open_target_observations.py
tests/test_entity_invalidation.py`. These tests use real reconciliation, durable
invalidations, strict-target boundaries, the engine status projection and the
production presentation function. They cover nonempty/empty startup, failed
enumeration, open/closed/404, non-admitted authors, transport failures and a newer
target observation racing enumeration.


### Producer-only lifecycle progress

The private worker observation keeps its existing bounded heartbeat schema but
selects the actual retained producer-loop sample. Worker beats no longer hide
that sample or refresh its age; a new process without a producer beat reports
unavailable. General health snapshots still report the latest-any-loop stage.
This is management readiness evidence, not an Issue/PR progress or completion
event. No worker trace emission, dashboard projection, public API schema,
readiness predicate or deadline changes.

Run `bash scripts/test.sh tests/test_health_monitor.py
tests/test_worker_management_bridge.py tests/test_management_worker_lifecycle.py`.
`test_real_socket_keeps_producer_progress_when_worker_beats_interleave` reaches
the actual UDS listener, records real monitor calls between reads and checks
worker-only unavailable, unchanged repeated samples, genuine producer advances
and preserved general health state. The age regression proves unrelated worker
activity cannot freshen a stopped producer. Existing lifecycle tests retain
same-incarnation, installed-source, serving, gate and two-sample checks.

### Fresh-host exited-task namespace evidence

The trusted host observer can prove a missing task network link belongs to an
exited zombie, using the same held task directory and stable positive start
token around the ENOENT read. It still scans live sibling tasks and refuses
unknown state. This changes a host evidence predicate, not an Issue/PR origin,
trace schema, dashboard projection, deadline or launch authority. Existing
bounded host-observation failures remain the diagnostic surface.

Run `bash scripts/test.sh tests/test_management_fresh_initialization.py` for the
real held/unreaped-child and damaged-proof controls. The unchanged root host CI
selection also drives the actual guard/Supervisor/authenticated-readback path
in `tests/test_management_fresh_end_to_end.py` with a positively observed zombie
held through the retained-history case. That whole-host test remains distinct
from the single-real-task projection used by the focused kernel regression.


### Cache failure after GitHub response headers (issue #2742)

`_finalize_caching_failure` emits the existing secret-safe GitHub request
outcome with `event=wire_response_before_cache_failure` and supplies the known
wire evidence to the Governor. It preserves header status, delivery certainty
and throttle metadata; the caller still receives its original cache/body error
or cancellation. A header-based success classification is not decoded GraphQL
success, provider delivery, an entity stage completion, or merge clearance.
No new dashboard event/schema is added: this is internal HTTP admission
accounting, before an Issue/PR processing outcome is established. Existing typed
stage errors/deferrals and retained work remain the dashboard evidence. Do not
project a completed wire reservation as PR progress or synthesize an event for
an unobserved historical failure.

Run `bash scripts/test.sh tests/test_gh_cache_exception_observations.py` for both
production adapters, real SQLite contention, body failures with GET/POST,
header throttle preservation, before-wire refusal and cancellation. The checks
assert original failures, single sends, consumed receipts, durable occupancy
and later independently requested communication/cache-hit isolation. Existing
`tests/test_github_request_outcomes.py`, `tests/test_gh_cache_timeouts.py` and
`tests/test_github_request_governor.py` retain the wider boundary/pacing gates.


Missing namespace links do not make unrelated proof errors retryable. The real
held-directory lifetime reader propagates permission and malformed-evidence
errors; the scanner retains their cause with PID/TID and error class and refuses
immediately, even if that task would disappear before another scan. Only an
actual disappearing entry or a readable non-zombie/unstable proof remains an
unknown missing-link observation eligible for the existing bounded full rescan.
The positive stable-zombie proof is unchanged. The outer-helper regression
`test_missing_namespace_does_not_erase_hard_lifetime_proof_error` traverses real
temporary task directories and the real scanner/held-directory reader, with a
controlled OS stat-open PermissionError and malformed/zero-token files; a
hypothetical sleep removes the task, so a forbidden retry cannot hide the error.
This is a unit boundary control, not a claim of a real-kernel EACCES reproduction.
Run `bash scripts/test.sh tests/test_management_fresh_initialization.py`.

An explicit `ProcessLookupError` with `errno.ESRCH` while opening or reading the
held task lifetime after its missing namespace link is also task-disappearance
evidence for a complete rescan, never absence proof. The bounded three-attempt
limit and per-attempt authority/profile checks remain unchanged. Other or absent
error numbers remain immediate hard refusals.
`test_missing_namespace_reobserves_only_explicit_task_disappearance` exercises
the real scanner and held-directory reader against real temporary task entries,
with controlled OS stat-open errors: transient disappearance requires a second
whole scan, persistent ESRCH retains its original cause after three scans, and
mismatched/unknown error numbers cannot be erased by a later task exit. These
unit controls reproduce the recorded CI error class, not a claim of a native
ESRCH reproduction.


The final namespace refusal includes the last observation's diagnostic in the
outer `HostObservationUnavailable` text, retaining its original chained cause.
The actual host command prints that text, so the final PID/TID and missing-link
or ESRCH reason remain visible even when all three scans encounter different
tasks. Earlier retry warnings do not substitute for the final failure. The
command-boundary regression
`test_fresh_host_command_reports_the_final_incomplete_scan` drives the actual
CLI/refusal handler and bounded observer with three distinct controlled tasks;
no claim or listener grant is created. Retry, evidence and launch authority
are unchanged. Run `bash scripts/test.sh
tests/test_management_fresh_initialization.py`.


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


For #3346, a later published PASS can omit the same finding as the pending
closure. The existing `pr.review-thread-closure` stage reports the exact
unfinished thread at `effect-confirmation`. The next ordinary admission
reports `saved-discussion-reassessment` on `pr.adversarial-validation` with
the selected thread and examined head. The dashboard can display both
events using its existing fields. Only subsequent effect confirmation
counts as settlement. Run `bash scripts/test.sh
tests/test_completed_discussion_revalidation_recovery.py -k advanced_slot`
to exercise the production stages and restart gates. In the mixed case
only the missing thread is marked. Previously covered siblings can appear
in the review input without another native resolution. If another writer
changes the decision before the retry is spent, the coordinator records
the existing review wait and starts no reviewer. The reassessment event
describes input selection and does not prove that a reviewer started.

A transient head failure after that review uses the existing
`validation-result-retained` and `validation-result-resumed` events on
`pr.adversarial-validation`. Both identify the reassessment attempt.
The earlier saved approval owns the spent request until acceptance.
Only the later publication and thread confirmation demonstrate settlement.
Run `bash scripts/test.sh tests/test_completed_discussion_revalidation_recovery.py
-k "advanced_slot and deferred"` for the restart and competing-owner cases.

The PR2745 qualification also repairs a test-harness scheduling precondition:
`test_large_unread_prompt_does_not_block_cancellation` uses real cooperative
sleep while exercising the actual four-MiB unread prompt, real process and
positive cancellation settlement. It reuses the restoring sparse-switch
fixture from `tests/test_local_conflict_repair_job.py`; both tests retain their
original three/five-second limits and complete result assertions. The cancellation
test always requests cancellation and joins its owned thread on assertion
failure. Removing only its real-sleep admission fails the controlled schedule.
This is test-only scheduling/cleanup, not a changed production cancellation or
dashboard behavior. Run both affected test files through `scripts/test.sh`.


### Integration review repairs: unchanged authority and failure evidence (#2746)

Resumed Issue candidate exceptions now settle as the existing `EVALUATION_FAILED`
block, with the same identity, effects and retry accounting. Generic wakes and
ordinary scans do not provide retry authority. The operator can distinguish this
block from an error-free protected-owner Deferred using existing pending-work
state and the candidate-evaluation warning; no success or completion is inferred.
Run `bash scripts/test.sh tests/test_pending_work_resumption.py` for initial
refresh, actual local job-store and subsequent candidate-failure controls.

`wire_response_before_cache_failure` still means only received-header evidence.
The original retryable body exception carries an internal no-replay marker to
the existing outer wrapper; there is no new public event or mutation-success
claim. The actual GraphQL closure regression proves one POST, original exception,
one durable reservation settlement and an independently requested next operation.
Run `bash scripts/test.sh tests/test_gh_cache_exception_observations.py`.

An already-resolved native thread plus a newer PR-level PASS with an exact
`INCONCLUSIVE` thread digest cannot confirm the old uncertain closure effect.
The required `ADDRESSED` disposition remains independent of native resolved state
and PR-level coverage. No effect identity, immutable payload or review history
is rewritten. Run `bash scripts/test.sh tests/test_single_review_ordinary_closure_flow.py`
for the real model-boundary/retention/reconstruction/resumption control. These
fixture-driven production tests are not evidence that a historical provider
message was delivered or that an external GitHub mutation succeeded.

The preceding controller wait's expiry is captured before queued handler execution,
including when waiting, asynchronous scans or scheduling consume the interval. This corrects
the timing of existing `issue-processing` resumptions, without adding a trace
origin, event, outcome, permission or dashboard schema. Existing retained
identity/effect and Deferred observations remain authoritative; an elapsed
regular wait is only scan eligibility. Run `bash scripts/test.sh
tests/test_issue_pending_wait_cadence.py` for the real protected-owner scan-delay
regression, repeated-turn cadence and unchanged common-admission controls.

### Saved non-pass review reassessment (issue #2759)

The ordinary saved-result consumer now honors the real replay service's
`requires_reassessment` signal. It emits `pr.adversarial-validation` / `Deferred`
with `effect=saved-review-reassessment`, `requires_reassessment=true`,
`examined_head`, and `saved_verdict` before revisiting existing current-target
admission. This event is neither correction delivery nor review completion: no
`pr.repair-delegation` delivery or reused-review audit is emitted for this
transition. The resulting independent review or actual admission refusal retains
its existing authority and trace. The early unresolved-thread route is unchanged.
The dashboard's existing stage and fact rendering needs no schema change.

Run `bash scripts/test.sh tests/test_saved_review_reassessment_pr_flow.py
 tests/test_replay_saved_nonpass_attached_threads.py` for public-entry regressions
through the real replay service, both saved verdicts, reconstructed legacy state,
a blocking independent result governing the next processing pass, actionable
feedback controls, early-route reassessment and scheduler refusal. The regressions
assert reviewer attempts, review publication transport, absent stale repair,
closure/merge boundaries, and reassessment trace facts separately from delivery.
See [saved PR review resumption](client-features/saved-pr-review-resumption.md).

### Saved correction with resolved discussion evidence

Before typed ordinary correction replay, selected canonical roots with new
resolved-thread discussion become durable independent-review inputs. Production
emits `pr.adversarial-validation` / `Deferred` with
`effect=saved-discussion-reassessment`, exact `thread_ids`, `examined_head`,
`saved_verdict`, `requires_reassessment=true`, and `reason`. The existing detail
renderer displays these facts; no new stage, outcome, or dashboard schema is
introduced. The event grants neither clearance nor corrective delivery.

Run `bash scripts/test.sh tests/test_ordinary_discussion_revalidation.py
tests/test_saved_review_reassessment_pr_flow.py` for reconstructed public PR
coordinator coverage, both ordinary-only and accepted-Strong corrections,
resolved replies without claim markers, current independent dispositions,
omitted-disposition false success, unchanged-evidence reuse, and retained merge
safeguards. These controlled transport regressions verify production routing and
trace facts; they do not claim production deployment or runtime progress.

## Shared-account review guidance delivery

Ordinary Codex review repair preserves the repository's scoped GitHub authority
through the native fence. This authority handoff retains the existing
`pr.repair-delegation` producer, schema and dashboard projection: fresh confirmed
delivery is `ACCEPTED_HANDOFF`, while receipt-only repeats remain `DEFERRED`.
`bash scripts/test.sh --ci-tests-only tests/test_codex_app_review_repair.py`
exercises the ordinary PR coordinator, both adopted-receipt checks, these trace
outcomes, final authority refusals and indeterminate no-POST controls using only
local transport. No new processing origin, provider selection or resumption
path is introduced.

The generic cloud `pr.repair-delegation` stage now reports `DEFERRED` for a poll
whose actionable feedback already has delivery receipts, instead of implying a
fresh `ACCEPTED_HANDOFF`. A new explicit same-account guidance reply uses the
existing native comment delivery identity and can emit one accepted handoff;
unchanged polls remain deferred. There are no new trace fields, stage IDs or
renderer changes. The unresolved-thread merge gate remains authoritative.

Run `bash scripts/test.sh tests/test_codex_cloud_pr_review_flow.py`.
`test_shared_account_guidance_reaches_production_gate_once` enters
`_take_pr_actions` and the real repair delegate with retained PR receipts, marked
and unmarked implementation acknowledgments, explicit new guidance and repeated
polls. It asserts the stage sequence DEFERRED, DEFERRED, ACCEPTED_HANDOFF,
DEFERRED, one provider send, and absent resolution/merge effects. The
parameterized uncertain-receipt test also covers shared-account guidance without
allowing a duplicate send after both receipt writes fail. The role declaration
and its legacy limitation are documented in
[Provider-aware unresolved review repair](client-features/provider-aware-unresolved-review-repair.md).

The shared-account production regression also covers an operator annotation of
an existing unmarked native reply: the unmarked poll is deferred, adding the
role marker to that same comment permits one handoff, and subsequent wording
edits and repeated polls are deferred with unchanged receipt identity. This
adds no new processing origin or trace field and performs no live annotation.

Receipt-only review delivery diagnostics now populate the existing `reason` and
`head_sha` facts on `pr.repair-delegation`. Fixed reasons distinguish
`unclassified_same_author_reply`, `actionable_feedback_already_delivered`, and
`unconfirmed_delivery_receipt`; the head is the evaluated PR snapshot. An
unclassified reply can be an ordinary acknowledgment and is not automatically
actionable. Delivery selection, receipt reservations, outcomes and merge gates
are unchanged. The public API already allowlists both facts and the dashboard
already renders stage facts, so no API schema or renderer change is needed.
No prose, author login or provider task/receipt content is exported.

`tests/test_codex_cloud_pr_review_flow.py::test_review_delivery_reason_reaches_public_projection_without_changing_effects`
drives the real PR gate, delegate, trace collector and public event projection
over controlled GitHub/provider I/O. It checks ordinary same-author replies,
addressed claims (including contradictory guidance), third-party reviews,
adjudication envelopes, confirmed/pending native identities, fixed public facts,
unchanged receipt bytes and zero sends/mutations for waits. This receipt-only
fixture explicitly disables independent validation and asserts that it is not
invoked; newly admitted validation can legitimately persist a separate report
snapshot. Review-enabled first-admission behavior and its dashboard projection
are covered by
`tests/test_adversarial_validation_pr_flow.py::TestClaimedReviewThreadValidationFlow::test_acknowledged_mixed_reviews_admit_only_current_head_reassessment`.
Fresh third-party feedback remains a positive one-send control. This is
controlled integration evidence, not a claim of live recovery or private
retained-store diagnostics.

The same regression now covers an absent local receipt file with authenticated
PR-side receipts for both the root and an excluded same-author reply whose
guidance marker was removed without changing its native ID. It expects
`actionable_feedback_already_delivered`, the evaluated head and the unchanged
deferred outcome; a foreign-author reply receipt instead leaves the diagnostic
unclassified. Both cases prove no receipt-file creation, no reconciliation of
excluded IDs, no send and no GitHub mutation. The public fact allowlist and
renderer remain unchanged.

## Cloud review feedback during failed CI

Failed-CI Codex intake emits the existing `pr.repair-delegation` stage with
internal facts `effect=review-thread-repair`, `ci_failure=true`, `thread_count`,
`route_disposition` and `local_phase`. The public allowlist retains
`phase=failed-ci-review-intake`, `head_sha` and `reason`, allowing the existing
detail renderer to identify this route without exposing those internal fields.
Newly confirmed delivery is `ACCEPTED_HANDOFF`; prior receipts remain `DEFERRED`,
and unavailable or failed preparation/delivery retains its existing outcome.
The same phase identifies unavailable thread-read diagnostics. No new public
schema, provider identity, comment prose or receipt content is introduced.

Run `bash scripts/test.sh tests/test_codex_cloud_pr_review_flow.py`.
`test_failed_ci_delivers_new_guidance_once_before_continuation` drives the actual
PR entry, delegate, receipts, TraceCollector and public event projection through
new guidance and repeated polls. It checks one-time delivery, receipt fallback,
checkpoint suppression and unchanged validation/merge boundaries.
`test_failed_ci_review_intake_preserves_delivery_boundaries` covers pending and
rejected delivery, read errors, absent/provenance-only threads and a disabled
gate. These controlled regressions do not establish live implementation progress.
See [provider-aware review repair](client-features/provider-aware-unresolved-review-repair.md#ordinary-feedback-while-codex-ci-is-failing)
for the routing contract; CI classification remains unchanged.

## Authenticated accepted-source release workflow dispatch

`management/source_release_dispatch.py` uses the independent management journal
and fixed GitHub REST boundary. Admission and bounded observation use the existing
Loguru sinks with operation ID and fixed outcome categories; Actions run identity
is exposed separately from source commit in authenticated operation readback.
There is no Issue/PR execution, scheduler admission, LLM/provider routing, or
structured dashboard event in this path. Consequently the existing dashboard
projection is unchanged: a workflow run, including success, must not imply source
promotion or installed-worker deployment. Confirmed source catalog/Release/ref
readback is exposed only as `SOURCE_PROMOTION_CONFIRMED` or
`COMPLETED_BUT_SUPERSEDED`, always with `worker_deployed=false`.

Run `bash scripts/test.sh --ci-tests-only tests/test_management_source_release_dispatch.py`.
The suite crosses production HTTPS MCP admission, real OAuth consent/current
policy, persistent SQLite, the actual acceptance validator/catalog publisher and
controlled GitHub workflow transport. It checks response loss/restart, unresolved
listings, immutable run/evidence mismatches, partial artifacts and policy/grant
loss; no test-only authority flag or canned successful run is the promotion
oracle. See `client-features/management-source-release-dispatch.md` for the schema
and safe uncertainty projection. This is an observability-neutral management
addition: it introduces no production-to-dashboard event or deployment outcome.

### NEW-instance host preflight and origin record (Issue #2672 DRAFT)

`fresh_host preflight --request-file PATH` emits only a local `assessed-only`
JSON diagnostic with `launch_authorized: false`. An explicit separate
`fresh_host begin` command writes a non-authorizing 0600 protected origin
record and `inspect-begin` reopens it in another process. Neither path
provides production admission, launch, process ownership, an authorized
resumption or a dashboard-event producer; it
cannot report authenticated readiness or success. No production trace or view
schema changes are required because no processing path consumes these diagnostics
as authority.
The existing fresh initialization/recovery emissions retain their meaning.
See `docs/client-features/management-new-instance-preflight.md` for the bounded
subset and missing REQ-001–005 gates. Run `bash scripts/test.sh --ci-tests-only
tests/test_management_new_instance_preflight.py
tests/test_management_new_instance_begin.py
tests/test_management_new_instance_profile.py
tests/test_management_new_instance_admission_fence.py` to verify host refusal,
source/profile reinspection, overlapping scans, original-record O_EXCL
contention and real guard-lock contention. The separate
`tests/test_management_new_instance_docker_created.py` supervisor integration
suite inspects disposable Docker CREATED-state origins and invalidation after
a real Docker start. None of these component diagnostics establish continuous
prior-startup exclusion, a first management launch or authenticated readiness.

### Authenticated release-worker source deployment (isolated-host acceptance)

`management/release_worker_deployment.py` remains a read-only provenance
consumer with `deployment_authorized=false` and `worker_deployed=false` in
its returned facts. The separate authenticated
`auto_coder_deploy_release_source` MCP action connects it to the existing
per-instance lifecycle journal, signed Supervisor, and operator policy. The
paired direct commit and annotated-operation selection refs distinguish
subsequent promotions of the same SHA. Operation readback now reports staged
artifact, original effect receipts, release identity, heartbeats and recovery
state. This does not add a new dashboard event, renderer, private trace or
Docker privilege. Existing management admission/reconciliation logs retain
their configured Loguru stdout and rotating-file sinks.

Run `uv run pytest tests/test_release_worker_deployment.py
tests/test_management_source_release_dispatch.py`. Component regressions verify
original producer linkage, isolated Git objects and journal reconstruction,
current same-SHA operation selection, authenticated replay/CONFLICT/BUSY,
policy failure, controlled lost replies, recovery and provenance refusal.
The separate mandatory isolated-container suite uses actual independently
installed prior/candidate worker versions through the authenticated release
entry, signed Supervisor and genuine producer observations. It covers held
terminal/OS exit, candidate failure and prior recovery, lost effect replies
across reconstruction, failed pre-effect durability and same-SHA supersession.
Neither controlled GitHub transport nor disposable host acceptance proves a
live release deployment. Exact-head CI/review and the host acceptance record
remain merge gates; see `client-features/release-worker-source-deployment.md`.

## Prospective original management-attempt admission

The optional `fresh-original-attempts-v1` host admission origin emits Loguru
records with `original_history`, `original_attempt`, `original_boundary` and
`evidence_only=true` after durable `anchor`, `claimed`, `never-created`,
`unresolved` and `grant-possible` writes. Contention emits `original_boundary=contested`
without inventing an admitted attempt. Filename, function and line remain in the
shared configured diagnostic sinks. The existing application's colored console
and rotating file configuration is retained; provenance helpers do not replace
its sinks. Read-only verification adds no success/launch/recovery event.

These host commands have no repository Issue/PR execution or dashboard job;
adding such a job would misrepresent admission facts as execution. Therefore
there is no dashboard event-schema or renderer change. The dashboard continues
to have no recovery-success evidence for this origin. A possible grant,
prospective enrollment, matched bounded object or unavailable legacy history
must never project as recovery success or continuous exclusion.

Run `bash scripts/test.sh --ci-tests-only tests/test_management_original_attempts.py`.
`test_original_admission_trace_retains_boundaries_without_recovery_success`
drives the real original admission/refusal producer, inspects structured Loguru
fields and source locations, and checks that no success/recovery claim appears.
The process contention cases use those actual post-fsync emissions as observable
barriers. The separately required real Docker `original-lineage` cutover and
original-host durable-boundary cases exercise the actual host producers and
independent evidence consumer. They establish only the selected prospective
profile, never a recovered legacy history or recovery-success projection.

Chronological predecessor validation refuses a descendant anchored before its
parent's durable claim, before any new original boundary can be appended. This
changes refusal eligibility without adding a trace field, dashboard job or
success event. Run `bash scripts/test.sh --ci-tests-only
tests/test_management_original_event_order.py
tests/test_management_original_attempts.py` for the ordering/refusal and existing
structured-emission oracles. The full-origin acceptance commands and REQ/AS map
are in `client-features/management-original-attempt-provenance.md`.

Managed release startup abandonment emits the existing health-log event envelope
with category `engine_startup_failure`, fixed message
`startup_reconciliation_abandoned`, and empty detail. Its sticky failure identity
is exposed only in the identity-bound private worker observation and authenticated
management lifecycle projection. No exception text is added to that fact. The
controller remains non-serving and retains its invocation owners through the
ordinary drain; the event is never an Issue/PR success or a producer heartbeat.
`bash scripts/test.sh tests/test_worker_startup_failure.py` checks the actual
production health JSONL event, private UDS fact, owned checkpoint and genuine
terminal, plus wrapped/grouped operational and cancellation exclusions.
`tests/test_release_worker_deployment.py` covers the separately correlated
recovery drain, original-authority and persistence gates with a controlled signed
boundary. The installed release acceptance case is listed separately in the
required isolated-container profile. Dashboard processing events/renderers need
no new target outcome: this failure precedes serving and is a daemon/management
diagnostic, not a completed Issue/PR execution.

## Management recovery ownership evidence and one-shot issuance

The prospective original-genesis producer, full-scope recovery-containment
observer, and `management/recovery_epoch.py` host issuer have separate authority
lifetimes. Genesis and containment diagnostics remain evidence-only. The current
observer emits `observation_only=True`, `recovery_grant=False`, and
`admission_created=False`; it never writes an operation or readiness outcome.
The issuer's actual append-only writer emits `recovery_epoch_phase=reserved`,
`intent`, `consumed`, and `receipt`, with request/target bindings and
`grant_delivered=False`. These events occur after their durable record/head
boundaries, and their Loguru source locations identify the real writer. A later
`grant-send-completed` observation means that one socket send completed; it does
not acknowledge delivery, launch a child, or establish current readiness.

The explicit bootstrap custody origin logs `consumer-custody` only after a
verified complete offer and exact consumed grant. `consumer-unavailable` and host
`unavailable` retain `current_ready=False`. A shutdown signal while awaiting an
offer immediately fails that prelaunch endpoint. An exited issuer or lost fence
makes current custody unavailable without changing historical receipts or
inventing a recovery success. Both CLI origins use the existing Loguru stdout
and file sinks; the host file is `/var/log/auto-coder/recovery-epoch.log` and the
bootstrap file is in its separate target state's `logs` directory.

These host commands do not enter an Issue/PR processing attempt, implementation
slot, management operation admission, dispatch, or worker lifecycle. There is
therefore no dashboard event-schema or renderer addition. Creating a dashboard
success/job for a non-authorizing observation or an unacknowledged grant would
misrepresent the boundary. The separate #2825 consumer must own any future child
readiness/admission projection. Existing unknown originals and their key/target
exclusions remain unknown and excluded.

Run `bash scripts/test.sh --ci-tests-only
 tests/test_management_recovery_epoch_observability.py
 tests/test_management_recovery_epoch_state.py
 tests/test_management_recovery_epoch_authorization.py
 tests/test_management_recovery_epoch_join.py
 tests/test_management_recovery_epoch_peer.py
 tests/test_management_recovery_epoch_consumer.py
 tests/test_management_recovery_containment_resources.py`.
The observability test drives the real durable writer in a separate process and
checks the ordered structured phases, source locations, stdout and file output,
and absent grant/readiness claims. The real-signal consumer cases observe the
pre-offer barrier, cancellation, no custody-acknowledgment success, no target
store/child creation and released target exclusion. Dataclass join fixtures are
component scope checks, not evidence of native containment. The independent
systemd/Docker VM workflow `Management Recovery Epoch Acceptance` must traverse
actual original producers, controller/kernel observations, connected peer
custody and at-most-one issuance for integrated acceptance. See
`client-features/management-recovery-epoch.md`,
`client-features/management-original-genesis.md`, and
`client-features/management-recovery-containment-observation.md` for the fixed
profiles, interfaces and source-of-truth limits.

## Local Codex direct-process completion

Local Codex no longer requires all-descendant termination proof. The launcher
keeps filesystem confinement, records `direct_process_completion=established`
only after the direct process is reaped, and leaves `writer_completion=unknown`.
Its command diagnostics explicitly state `descendant termination is unproven`.
Timeout, cancellation, enforcement failure and malformed review output remain
failures; direct exit is not itself an accepted review verdict. OpenCode retains
its existing cgroup settlement policy. See
[Codex direct-process completion](client-features/codex-direct-process-completion.md).

No dashboard event schema or review-stage outcome taxonomy changes: these are
invocation-local evidence facts and command diagnostics, not new review verdicts
or processing stages. Existing strong/ordinary review producers still validate
payload identities and verdicts before their existing stage events. A dashboard
review success must not be interpreted as proof that every descendant exited.
Run `bash scripts/test.sh tests/test_codex_direct_process_supervisor.py
tests/test_codex_direct_completion_boundary.py tests/test_local_execution_boundary.py`
for actual non-root launcher denial/timeout/cancellation, truthful evidence,
result authorization and continuation checks. These launcher tests do not
substitute for the ordinary/strong review verdict gates or a live beta audit.
The monitored local Codex polling cadence reduces the delay between syscall
stops within the existing deadline. Dashboard evidence still comes from the
same enforcement observations and direct-process exit. The launcher tests
also exercise clean, unstaged, staged and deleted tracked states and
cancellation after a child emits output.

## Staged direct Codex operator entry

The one-shot `auto_coder.direct_codex` entry currently returns its invocation ID,
source head/checkpoint, direct-child boundary evidence and retained workspace in
its operator result. It does not enter the automation queue, select a dashboard
slot, perform publication or mark an Issue/PR complete. Existing private workspace
and supervisor diagnostics remain available. Unit tests in
`tests/test_direct_codex_entry.py` exercise its scope, not dashboard/live deployment
progress. Before production activation, its standalone start/failure/completion
results need a durable operation record; this staged entry is not evidence that
a target repository is making progress.


Retry PR-handoff reconstruction remains on the existing Codex reclamation path.
Correlating the dispatch receipt, accepted CloudRun and owned PR-recovery handoff
repairs missing internal publication/tracking facts; it emits neither a review
nor provider delivery success, and does not introduce a processing origin,
route, outcome or structured field. Retention/release diagnostics and the
capacity projection still follow the existing guarded retirement transaction.
Run `bash scripts/test.sh tests/test_codex_retry_handoff_reconstruction.py
tests/test_codex_reclamation_composition.py` for positive correlation,
incomplete/foreign evidence, source-token invalidation and guarded retirement.

CI own-batch watch scheduling changes only when a fresh normal PR evaluation is
enqueued. Existing coalesced-promotion counts and Worker evaluated/skipped events
remain the observable result, not a new success/effect event. No trace schema or
renderer changes are needed. `bash scripts/test.sh tests/test_ci_watch_own_batch.py
tests/test_pr_worker_observation_status.py` exercises real SQLite/controller/worker
processing, canonical CI reads and the existing skip-to-dashboard contract.
The deterministic 0/1/1.5-second burst reduces two evaluations to one; it does not
prove progress or authorize a merge in a live worker.

## PR-bound no-commit checkpoints

The normal accepted cloud review/adversarial handoff records its exact source,
PR/head/branch/owner, acceptance clock and checkpoint ordinal in the existing
review-delivery document. Normal PR reevaluation reaches
`pr.no-commit-recovery` only for this correction scope. Its stage-result facts
contain `provider`, `task_id`, `head_sha`, `ordinal`, `reason` and
`next_check_at`; unavailable observations additionally name `error_type` without
claiming receipt or completion. `accepted` emits `ACCEPTED_HANDOFF`; held or
unknown evidence emits `DEFERRED`; terminal/cap/baseline outcomes emit `SKIPPED`.
The existing generic stage timeline renders these events without a schema change.
No execution-status inference or new polling origin is introduced.

Run `bash scripts/test.sh --ci-tests-only tests/test_pr_no_commit_recovery.py
 tests/test_codex_cloud_pr_review_flow.py
 tests/test_dashboard_observability.py::test_pr_no_commit_checkpoint_reaches_mounted_detail`.
The first two suites cover durable source generation, hour/cap/unknown-delivery
admission and native sender boundaries. The mounted-detail regression begins at
ordinary passing-CI `_handle_pr_merge`, creates the accepted source and receipt,
then exercises an active-CI wait followed by a due Claude checkpoint and asserts
the actual stage facts and visible diagram label. This is assignment evidence,
not a reviewer verdict, observed implementation commit or merge authority.

Receipt recovery and scheduling use the same stage schema: confirmed original
source identities and their clock now commit atomically, and pending sources
are scoped to their PR. Completed PR workers wake the existing scheduler to
recompute its first watch deadline. No new origin or provider-state read is
added. `tests/test_codex_cloud_pr_review_flow.py` exercises a held POST on a
second PR, a Claude acceptance interrupted before later receipt promotion,
and the ordinary scheduler/worker loops starting with zero
watches and reaching all three checkpoints using only existing timer deadlines.
The mounted-detail checkpoint regression now uses Claude Routine.

`tests/test_codex_cloud_pr_review_flow.py::test_stale_peer_write_cannot_erase_accepted_claude_receipt_after_restart`
pauses a peer writer across Claude acceptance and restart, then reaches a due
checkpoint through ordinary review processing. Shared-file writers now merge
latest confirmed receipts under the existing file lock, preventing that stale
snapshot from erasing the accepted source or returning it to pending. This is
observability-neutral receipt preservation: the existing assignment/hold/terminal
stage facts and mounted timeline remain unchanged, and no unknown POST is
promoted by the merge. Run the regression with `bash scripts/test.sh
--ci-tests-only tests/test_codex_cloud_pr_review_flow.py::test_stale_peer_write_cannot_erase_accepted_claude_receipt_after_restart`.

The inverse interleaving is covered by
`tests/test_codex_cloud_pr_review_flow.py::test_stale_peer_snapshot_before_reservation_cannot_erase_unknown_claude_post`:
a peer snapshot predates the original reservation, and its later write must
preserve the unknown POST across restart. The writer now accepts explicit
pending additions and exact known-no-effect removals against the latest document;
bookkeeping updates add no pending claims. For Codex Cloud and Claude Routine, generic exception/False outcomes
retain the pending source, while the pre-send-refusal regression proves cleanup
removes only the current request's identities and remains retryable. No event
schema or processing origin changes: the existing indeterminate-delivery wait
remains the observable outcome, without another provider call.

The unknown-outcome retention policy applies only to the checkpoint capability
set (Codex Cloud and Claude Routine).

Ordinary Codex review repair preserves the native journal's definite rejection
outcome: a positive current-send rejection receipt must match the exact task and
complete identity set before their claims are released for retry. A missing key,
unknown or unreadable receipt retains the existing shared wait; native malformed
exact entries report indeterminate. Journal absence cannot prove rejection.
The existing repair result distinguishes rejection from unconfirmed delivery;
this restores transport outcome reporting without a new event schema or stage.
The bootstrap-policy retry regression and review-flow unknown-receipt regression
exercise these outcomes; Claude uncertainty is unchanged.

The native-journal regression exercises definite refusal, indeterminate delivery,
a lost-key peer write, a malformed exact entry and mixed identities through the
ordinary review producer. This hardens existing outcome reporting; it adds no
processing origin or event schema.

## Mixed Codex review delivery evidence

Native uncertainty participates in ordinary review intake alongside shared
producer claims. Mixed ordinary comments remain held with the existing
`unconfirmed_delivery_receipt` reason; new IDs or different canonical UUIDs do
not authorize separation. Sender-time local guards remain distinct from remote
rejection. `test_supported_external_feedback_producer_cannot_supply_mixed_split_resolution`
exercises this hold through the production merge entry, real source retention,
native journal and controlled transport, without changing old evidence. The
existing public projection regression verifies the same reason reaches the view.
Explicit scoped sources use the separate existing adjudication stage below.

## Explicit scoped adjudicated correction

The existing `pr.review-adjudication-effect` stage carries `effect_kind=SCOPED_FIX`
with its existing context/decision/status facts. `accepted` emits
`ACCEPTED_HANDOFF` for assignment only; `already_accepted` and `held_*` emit
`DEFERRED`. `delivery_unknown` emits `UNKNOWN`; `remote_rejected` emits `FAILED`
only with positive exact-send rejection evidence. Local duplicate suppression is
`held_native_duplicate`, never a remote refusal. No payload, older snapshot text,
owner incarnation, new endpoint or public fact field is exposed. The existing
stage renderer displays these facts without a schema or renderer change.

The native v2 source is consumed through the existing adjudication reader.
`scoped_review_followups` in the shared review-delivery document is the additional
durable resumption claim; prior claims never cause another provider send. Ordinary
v1 sources, receipt writers and #2889 recovery remain under their existing gates.
See [Scoped adjudicated cloud corrections](client-features/scoped-adjudicated-cloud-corrections.md).

Run `bash scripts/test.sh --ci-tests-only tests/test_scoped_review_followup.py tests/test_review_adjudication.py tests/test_review_adjudication_orchestrator.py tests/test_pr_processor_adjudication_effects.py tests/test_review_feedback_marker.py tests/test_codex_cloud_pr_review_flow.py`.
The new real-entry regression controls only source/GitHub/transport boundaries;
actual owner, attribution, native journal, accounting and source persistence are
used. It asserts old evidence preservation across repeated reconstruction.
The current common owner wildcard fence disables its former mixed positive
emission until exhaustive ordinary obligation authority exists. The baseline
adjudication regressions cover the existing stage contract. The scoped fixture also checks the emitted stage outcome/status mapping.

Scoped adjudication pre-wire source refusal now emits `held_source_not_sent`
through the existing deferred status mapping. Its private exact claim is settled
as `not_sent`, with its pending identity removed under the shared document lock;
older and peer claims are preserved. Unknown/crash-after-wire outcomes remain
reserved. `held_registered_obligation` and `held_obligation_overlap` distinguish
unsupported or duplicate requirement selections. No free-form replacement payload
or distinction field is accepted. The registered requirement/finding determines
the instruction; the same existing facts and public renderer are retained.
The real-entry scoped regression checks refusal after reservation, no wire call,
a subsequent authorized source held by the owner wildcard fence, and restart
fences alongside duplicate, whitespace-only and unrelated obligation controls.

### Ordinary legacy source evidence and rejection bookkeeping

`tests/test_legacy_review_source_evidence.py` reaches `_handle_pr_merge` with
real accepted canonical findings and durable Codex ownership. Exact historical
payload/native-fingerprint matching does not turn Finding `NONE` into an unsent
receipt. Distinct registered requirements, duplicate/paraphrased guidance and
incomplete historical evidence keep the existing mixed-batch
`unconfirmed_delivery_receipt` wait, unchanged across reevaluation.

A post-transport bookkeeping exception can carry exact positive native rejection
proof. Ordinary intake now consumes that proof under the shared lock and releases
only its current pending identities; generic exceptions and stale/mismatched
proof retain claims. The existing repair action reports rejection with the
bookkeeping failure. These use the existing repair-result event/stage and detail
renderer: no new processing origin, schema, dashboard status or recovery clock is
introduced. Other work-accounting records remain governed by their existing
settlement rules. Run `bash scripts/test.sh --ci-tests-only
tests/test_legacy_review_source_evidence.py tests/test_codex_cloud_pr_review_flow.py`.

## Common Codex before-wire provenance milestone

Native correction callers now persist private wire membership in existing owner
accounting before journal reservation/POST. Scope is always wildcard; no new
mixed-send eligibility or processing origin is enabled. Reserved/unknown legacy
and future operations hold later correction/publication sends under the owner
file lock, including forced broad continuation and the v2 prototype. The client
reports this as its existing local duplicate guard, not remote refusal; scoped
adjudication retains `held_native_duplicate` / `DEFERRED`. Other caller result
stages retain their existing mapping. No payload, owner incarnation, membership
list, endpoint or private provenance is added to the public projection.

Exact native outcome persistence precedes later bookkeeping. Positive definite
rejection remains distinguishable if that bookkeeping raises. Acceptance is not
lifecycle completion, and existing checkpoint clocks/observability remain owned
by #2889. Existing receipt reconciliation may update future wire outcome only
with exact fingerprint and whole native membership. No new polling is added.

Run `bash scripts/test.sh --ci-tests-only tests/test_codex_send_provenance.py
tests/test_codex_work_fence.py tests/test_codex_work_accounting.py
tests/test_codex_work_reconstruction.py tests/test_legacy_review_source_evidence.py
tests/test_codex_cloud_pr_review_flow.py tests/test_scoped_review_followup.py
tests/test_pr_no_commit_recovery.py`. These cover before-wire persistence, ordinary
acceptance, restart/legacy and forced wildcard holds, no-ambiguity broad baseline,
crashes, known rejection, existing native acceptance reconciliation and unchanged
legacy/scoped uncertainty. No dashboard schema or renderer change is required
because the boundary reuses existing assignment/hold/refusal distinctions.

### Narrowed verified-subject overlap

The owner file lock still serializes the decision, but wildcard overlap now uses
a positively verified repository/PR subject when current slot membership and the
exact CloudRun association both establish it. Another PR can proceed without
releasing the old operation. Same-PR SHA/base/close/reopen changes do not separate
work. Unknown legacy/unverifiable subjects retain the broader hold.

Existing initial-publication recovery may separate a prospective PR using its
existing fresh observation and durable immutable launch/head binding. Its grace,
causal and reservation-budget rules remain controlling. Accepted/unknown/rejected
wire outcome is retained independently from lifecycle settlement. No new provider
getter, permission, execution origin, dashboard schema or public subject field is
added. Existing caller outcomes and local-duplicate/deferred statuses continue to
describe POST versus hold; different-subject sends use their normal assignment
stages. This correction changes admission scope, not the public trace contract.

Run `bash scripts/test.sh --ci-tests-only tests/test_codex_subject_separation.py
tests/test_codex_send_provenance.py tests/test_codex_work_accounting.py
tests/test_codex_work_fence.py tests/test_codex_pr_recovery.py
tests/test_codex_cloud_pr_ci_flow.py tests/test_codex_cloud_pr_review_flow.py
tests/test_pr_no_commit_recovery.py`. The production-entry controls cover different
PRs tied to one Issue, exact same-subject force holds, missing associations/legacy
metadata, first-publication positives and refused observations, old/new incarnation
and cross-repository behavior. Same-PR mixed-send eligibility remains disabled for broad/legacy records; the
optional accepted Strong protocol below supplies the bounded future exception.

### Scoped final authority after owner-lock wait

The existing scoped `current_source`/registered-obligation check is passed through
the bounded native sender to `CodexWorkFence.execute`. It executes inside the
owner file lock immediately before accounting/native reservation and POST. A
false result or read failure raises a specific no-wire outcome, allowing exact
producer cleanup and the existing `held_source_not_sent` / `DEFERRED` projection.
Generic or post-wire exceptions remain uncertainty; this adds no remote-refusal
label or lifecycle settlement. The private callback is not an endpoint or flag.

The admission scope also now requires canonical writable head repository/ref
separation for different PR numbers; shared heads with different bases and
missing old/new head evidence retain local-duplicate holds. The same existing
caller outcomes and deferred view mapping apply. No event schema or renderer
changes are required.

Run `bash scripts/test.sh --ci-tests-only tests/test_scoped_final_authority.py
tests/test_codex_subject_separation.py tests/test_scoped_review_followup.py
tests/test_codex_cloud_pr_review_flow.py tests/test_codex_cloud_pr_ci_flow.py
tests/test_pr_no_commit_recovery.py`. The new production-entry regression uses a
real competing process and owner file lock, confirms a failed nonblocking flock,
then changes only remote head/decision evidence before releasing the lock. It
asserts zero POSTs and exact claim cleanup, plus unchanged positive and reserved
bookkeeping failure outcomes across restart. The subject regressions preserve
different-branch positives and add same-head/different-base negatives.

Scope delimiter: publication and ordinary non-scoped routes retain their existing
authority-check timing; the initial-publication remote observation still precedes
owner-lock wait. This generic freshness increment does not close that publication race. The later
accepted Strong protocol below reuses the scoped fence for its bounded mixed path. No extra polling or provider verification engine exists.


The optional [accepted Strong correction scope](client-features/accepted-strong-correction-scopes.md)
path now returns the existing ordinary `CloudReviewRepairResult`: actual acceptance
uses delivered/assigned projection, while unconfirmed or refused authority uses
`unconfirmed_delivery_receipt` and deferred diagnostics. A local guard is not a
remote rejection. No new public event fields, dashboard action or permission is
added. Producer births, owner snapshots and sealed/native accounting evidence stay
private. The optional attestation belongs to the exact existing accepted review
payload; absent attestation is omitted from its canonical JSON so legacy payload
identities and renderers are unchanged. Existing per-PR pending/merge blockers and
#2889 confirmed-delivery clocks retain their contracts.

Run `bash scripts/test.sh --ci-tests-only tests/test_strong_correction_scope.py
tests/test_pr_review_effects.py tests/test_codex_cloud_pr_review_flow.py
tests/test_codex_send_provenance.py tests/test_codex_subject_separation.py` for the
actual Strong acceptance/canonical/ordinary/native path, delivery/deferred outcomes,
legacy identities, wildcard holds and unchanged unrelated-subject behavior. These
controlled transport fixtures do not contact production.

Accepted Strong delivery additionally holds on old native lookup-key/repair-target
or persisted-status disagreement and on current canonical invalidation or
reconciliation needs. Existing local/deferred diagnostics remain controlling;
no remote-refusal or public event field is introduced. The physical-root body
refresh already runs in the final owner-fenced callback and is unchanged.
`tests/test_strong_correction_scope.py` covers preserved deficient old records and
actual owner-lock waits with canonical revocation or a remote root edit, alongside
the unchanged expanded-round positive.

For registered Strong tasks, malformed extra native journal rows now hold before
legacy reconciliation as well as exhaustive scope validation, preserving the raw
document. Existing unavailable/deferred diagnostics apply; ordinary tasks without
Strong provenance and the legacy journal reader/writer are unchanged. The extra-row
controls in `tests/test_strong_correction_scope.py` cover even a would-succeed
reconciliation without new POSTs or journal normalization.

## Fresh autonomous draft implementation refusal

A draft with no configured local repair backend and no usable existing cloud
origin is refused before a new durable implementation reservation. Production
emits the existing `pr.implementation-admission` stage with `deferred`, resolved
owner and reason, and returns the same deferred worker outcome. An uncertain
strict GitHub/provider read also defers without inventing free/occupied state.
The existing detail projection displays this reason; the read-only slot panel
continues to display only actual durable owners. Retained reservations are
never removed by this preflight or by reparsing current PR text.

Run `bash scripts/test.sh tests/test_lifecycle_admission_regression.py
 tests/test_issue_context.py tests/test_implementation_slots.py` for the exact
production narrative, startup reconciliation/restart, backend refusal before
admission, next eligible Issue admission with duplicate suppression, historical
membership retention and existing branch/native/provider/active-work cases.
The directive parser changes only evidence feeding existing ownership decisions;
no trace schema, origin, or renderer changes are needed.


The fresh-draft policy is evaluated atomically with owner absence and creation
under the slot-store lock, including admission retried after reconciliation.
A retirement racing an earlier owner snapshot still yields the existing
`pr.implementation-admission` deferred event and creates no fresh slot or
execution. A current head-reference/SHA mismatch also defers. The event schema,
owner/reason fields and renderer remain unchanged. The barrier regression
`tests/test_lifecycle_admission_regression.py::test_reconciliation_after_active_sample_cannot_recreate_unsupported_draft`
and capacity-retry case exercise actual reconciliation and admission; the
retained-execution case verifies that this refusal does not erase active work.
The Markdown-region extraction shares existing structural filtering without
changing role-assessment decisions; run `tests/test_role_structural_assessment.py`
alongside the lifecycle admission regressions.


### Draft repair origin continuity and lock scope

Fresh draft preparation now performs strict PR/provider reads outside the
shared slot-store lock. The atomic creation callback consumes only prepared
evidence, then rechecks owner absence; it does not hold capacity coordination
while waiting for GitHub. `test_strict_draft_preflight_does_not_hold_slot_store_lock`
pauses the strict read and proves an independent real store writer can finish.
The prior retirement-race, capacity-retry and retained-execution cases remain.

The bound draft's lifecycle Issue, provider/task, attribution token and head
constrain downstream origin resolution and final send validation. A changed
or unavailable origin yields the existing deferred repair outcome, never an
accepted handoff. The joined cases in
`tests/test_lifecycle_admission_regression.py` drive actual review/conflict
repair to captured transport, with related-Issue context unchanged, and cover
wrong-task prevention and binding/head/read failures. These outcomes reuse the
existing admission and `pr.repair-delegation` projection; no stage, schema or
renderer additions are required. CommonMark documentary-region filtering is
pure evidence extraction and emits no invented execution or completion.

Preparation requests also unwind before existing hierarchy reads; the regression
`test_draft_preparation_does_not_repeat_locked_hierarchy_reads` confirms zero
hierarchy reads for the preparation request and the normal three after evidence
is ready. The deployment registry's existing dispatch-authority guard remains
in place, so the independent-writer proof is specifically about the slot-store
mutex, not a claim that every admission guard is absent during preparation.

## Selective cancelled-CI recovery (Issue #2888)

The existing PR-processing origin now emits `pr.ci-cancellation-recovery` after
an explicitly enabled workflow's recovery evaluation. Facts include `effect`
(`selective-job-rerun`), `status`, safe `reason`, exact `run_id`, `attempt`,
`job_id`, retry-stable `logical_job`, durable `claim_id`, and the observed
`cancellation_signal`. `ci_success` is explicitly false: `accepted_handoff`
confirms only request acceptance, while `deferred` includes ambiguous delivery,
unsafe current identity, absent event verification and rejection. These do not
replace required checks, successful CI evidence, review, or merge completion.
The unchanged generic detail renderer presents the recorded stage and facts.

`tests/test_ci_cancellation_integration.py::test_real_pr_entry_selectively_recovers_and_shows_handoff_without_merge`
drives `_handle_pr_merge`, the actual recovery controller and SQLite claims,
controlled native REST, real HTTP webhook ingress, and the mounted dashboard
detail path. Its accepted and lost-response controls assert exact selective
POSTs, retained watch responsibility, no repair/review/merge, and distinct
handoff/deferred outcomes. The same file checks delivery deduplication, restart,
legacy schema migration, repository-scoped enablement and missing-event refusal.
`tests/test_ci_cancellation_repair_authority.py` proves independent test failure
admission while interruption-only aggregates stay red for merge and do not
trigger repair. The core suite covers current native identity, pagination,
competing claims and restart reconciliation. Native job pagination uses bounded
10-record requests while retaining complete-inventory checks. A failed native
read keeps its existing safe reason (for example, `github_remote_error`) in the
repair deferral, rather than inventing a disappeared-workflow diagnosis. This
changes neither trace schema nor renderer: the same recorded reason reaches the
detail projection, and unavailable evidence remains deferred. Run the explicit commands in
[the feature fragment](client-features/cancelled-pr-ci-recovery.md). The
[non-production GitHub fixture](ci-cancellation-fixture-evidence.md) is separate
external selectivity evidence and is not represented as infrastructure diagnosis.

The same public-entry regression also exercises `competing_execution` and
`identity_changed_before_send` during the final native reads. Both produce
`deferred` with the original claim, `ci_success=false` and zero POSTs. The
mounted detail retains the recovery stage. Run `bash scripts/test.sh --ci-tests-only
tests/test_ci_cancellation_integration.py tests/test_ci_cancellation_credentials.py
tests/test_ci_cancellation_recovery.py tests/test_reviewer_ci_repeat.py` for
the production-to-view, credential, invalidation and competing-run checks.

### Completed discussion review binding recovery

A published PASS whose producing normalized discussion binding was discarded
can retain a consumed admission key and a pending discussion input. The bounded
recovery path emits `pr.adversarial-validation` / `Deferred` with
`effect=saved-discussion-binding-recovery`, `examined_head`, exact `thread_ids`,
`requires_reassessment=true`, and `reason` only after its durable recovery
admission succeeds. This is a request for independent current-input review,
not review completion, correction delivery, closure acceptance or merge
permission. The existing dashboard detail view renders the stage and facts;
there is no new processing origin, outcome or renderer schema.

Run `bash scripts/test.sh tests/test_completed_discussion_revalidation_recovery.py
 tests/test_closure_discussion_origin_binding.py` for the production coordinator
regression, exact admission facts, reconstructed continuation, single-use
recovery allowance, incomplete/failed/interrupted recovery controls, and
originating-Strong-round binding checks. The original closure effect must become
confirmed without changing its payload or duplicating its publication. These
controlled transport regressions do not independently establish live GitHub
progress. See [saved PR review resumption](client-features/saved-pr-review-resumption.md).

## Deferred PR validation acceptance

A finished ordinary reviewer whose current-target confirmation is unavailable
emits `pr.adversarial-validation` / `DEFERRED` with
`effect=validation-result-retained`, `phase=gap-state-acceptance` (or
`publication-reconciliation` for original-publisher holds), producing
`attempt_id` and `attempt_sequence`, `examined_head`, the concrete `reason` and
`retry_not_before`. In particular, a governor `rate_limit_cooldown` is preserved
instead of being reduced to an unexplained failed head observation. This event
confirms pending-result retention only; it grants no review or effect authority.

Current-context resumption emits the same stage with `DEFERRED` and
`effect=validation-result-resumed`, retaining the original attempt. It adds no
reviewer interaction. A confirmed context/attempt change emits `SUPERSEDED` with
`effect=validation-result-superseded`. Publication, corrective delivery and merge
still need their existing independently recorded outcomes. These facts use the
existing generic Decision Log renderer without a new processing origin or schema.

Run `bash scripts/test.sh tests/test_deferred_pr_validation.py
 tests/test_deferred_pr_validation_store.py`. The joined controller regression
checks post-LLM refusal, persisted retry timing, state reconstruction, the
original attempt and one model invocation, unavailable/changed context controls,
and the actual production facts projected into the mounted PR detail's Decision
Log. Store tests cover normalized result/checkpoint restoration and exact-attempt
retirement. Operational behavior is documented in
[`deferred-pr-validation-results.md`](client-features/deferred-pr-validation-results.md).

## Recovering earlier reviewer publication records

The controller may encounter an unfinished reviewer publication from an older
release. A settled attempt with durable proof that no send started can retire
in `review_output_retired`. For an entered or uncertain send, only observation
of the existing candidate at the expected remote branch can confirm delivery.
An unavailable or conflicting observation remains pending. A recorded
`awaiting_validation` is a delivery fact; the live head still requires CI and
independent review. No recovery path initiates or retries a reviewer push.
The existing review decision log shows the phase, publication status and reason.
See [existing publication records](client-features/editable-pr-reviewers.md#existing-publication-records).

## Pull requests paused by the operator

When a fresh PR observation finds the `pending` label, the controller records
`pr.automation-pause` with outcome `blocked` and the observed head. The PR
detail view displays **Paused by user (pending label)**. The invalidation
worker acknowledges that evaluation without scheduling an automatic processing
retry. Removing the label wakes normal admission. The separate
`pr.automation-stop` stage reports Revert or commit-budget intervention.
On the main dashboard, a parked implementation owner retains its detail
link and PR memberships and displays **Slot released while paused**. Other
owners can use the returned capacity.

Run the worker-to-detail and ownership-to-panel regressions with:

```bash
bash scripts/test.sh --ci-tests-only \
  tests/test_dashboard_observability.py::test_pending_label_worker_pause_reaches_mounted_detail \
  tests/test_dashboard_slots_observability.py::test_parked_owner_reaches_mounted_slot_panel
```

Operators can find the label and resumption instructions in
[Pause Auto-Coder on a pull request](client-features/pending-pr-label.md).

## PR automation intervention stop

The production history guard emits `pr.automation-stop` with `blocked` when a
Revert/commit budget stop is latched, and `deferred` when authoritative history
or durable state is unavailable. Facts include `reason`, `head_sha`,
`observed_commits`, `commit_limit` and `revert_sha`. The durable worker logs
`outcome=blocked` and `requires_external_intervention=true`; it acknowledges that
evaluation without a repair or failure-backoff timer. The existing generic detail
renderer displays these facts. `tests/test_pr_automation_guard.py::test_worker_acknowledges_stop_without_retry_and_dashboard_shows_intervention`
drives the actual worker/history guard through the log projection. Related
behavior is documented in [PR automation intervention stops](client-features/pr-automation-intervention-stop.md).

## Cancelled jobs with a proven GitHub deadline

Repair admission retains the native `cancelled` result but accepts an exact
GitHub maximum-execution-time annotation joined to the current job/run/attempt.
The existing `pr.ci-repair-request` event records the admitted native check in
`ci_failure_identities`, while `delivery_confirmed=true` still reports only
provider delivery and `ci_success=false` remains explicit. The bounded provider
feedback includes the deadline reason, run, attempt and job; native merge status
is unchanged. The generic dashboard detail renderer and stage schema therefore
need no new success state. Run `bash scripts/test.sh --ci-tests-only
tests/test_ci_cancelled_timeout_evidence.py tests/test_ci_repair_feedback.py`
for exact evidence, refusal races and native continuation/durable-journal proof.

## Dependabot compatibility-repair participation

An actual Dependabot PR adopted for compatibility repair emits
`pr.dependabot-repair-participation` only after its repository/PR-scoped route
record is durably committed. The event includes the repository, initiating head
and admission reason; `completed` means participation was recorded, not that a
repair ran or succeeded. Subsequent capacity waits, durable repair acceptance,
publication and current-head CI continue to use the existing
`pr.implementation-admission`, `pr.repair-delegation` and effect-receipt stages,
so the generic detail projection does not infer completion from adoption.
Storage tests in `tests/test_dependabot_repair_participation.py` cover durable
reopen, idempotent contention, and malformed-state deferral.
Run `bash scripts/test.sh --ci-tests-only tests/test_dependabot_slotless_admission.py::test_adoption_reaches_detail_and_green_before_offer_keeps_capacity_gate`
to verify the production adoption event and deferred capacity outcome in the
mounted PR detail view, including a subsequent green head before job offer.

### Pre-dispatch worker access failure reconciliation

The Supervisor's `startup_access_failed` outcome precedes worker-management and
Issue/PR dispatch. It therefore has no worker-owned process run or execution
trace to synthesize. Production observability is the durable launch-bound
startup outcome, the authenticated `RECONCILED` operation readback and the
Supervisor's generation-bound reconciliation log. Existing failed operation
receipts remain unchanged; a reconciliation is not a successful worker drain
or successful job. Dashboard Issue/PR origins, event schemas and aggregates are
unchanged because no processing execution was admitted. Operator behavior and
proof boundaries are documented in `client-features/in-container-worker-supervisor.md`
and `client-features/management-worker-private-network.md`.
Run `bash scripts/test.sh --ci-tests-only tests/test_supervisor_startup_proof.py`
for closed proof and CLI boundary regressions and
`bash scripts/test.sh --ci-tests-only tests/test_supervisor_startup_access.py`
for the local HTTP/authenticated bridge/real subprocess event oracle. The latter
requires permission to create local TCP and Unix sockets; a denied socket is not
passing lifecycle evidence.

Startup proof scope is now corroborated against the Supervisor's pre-spawn
journal binding; missing historical scope stays unavailable. Reconciliation
readback after a lost response still uses the existing authenticated operation
receipt, and excludes separate restart/successor effects from resolved links.
These changes refine Supervisor proof admission only; they create no worker
execution or Issue/PR trace and require no dashboard event schema or rendering
change. The same proof and subprocess test files above cover these boundaries,
including retained history and the absence of a successor on readback alone.

Offline legacy Release preparation is observability-neutral: it writes a local
retained-byte evidence bundle while leaving the journal, processing admission,
UNKNOWN outcomes, worker/provider dispatch and trace schemas unchanged. It does
not emit a successful recovery or dashboard worker outcome. The prepared-only
hold and its limitations are documented in
[`client-features/legacy-release-worker-recovery.md`](client-features/legacy-release-worker-recovery.md).
Run `bash scripts/test.sh --ci-tests-only tests/test_legacy_release_recovery.py`
for local command and production lifecycle hold checks; these are not evidence
of an activated recovery or new processing origin.

Historical Release maintenance remains visible through private supervisor inspection and operation readback. A retained process may be suspended, draining, or stopped. An unresolved launch remains pending investigation. The old guidance opt-in and backend setting have no effect. Management startup, worker restart, and stale client requests preserve existing correction journals and their UNKNOWN outcomes. The management service exposes no guidance correction or publication operation.

The normal Issue and PR diagnostics, worker reevaluation, and operation timelines remain available. The current product Issue's terminal comment provides links to the adopted specification and product evidence. See [management Issue guidance retirement](client-features/management-issue-guidance-correction.md) and [retained Release maintenance](client-features/release-maintenance-startup.md).

### Confirmed Objective intake and owner scope decisions (#3012)

Verified owner readiness intake retains the exact submission before invalidation;
unsigned or collaborator intake remains pending. Parent, Review-lane descriptor
creation and retained-decision observation use the existing
`issue.readiness-admission` DEFERRED result before history, model work or dispatch.
No current snapshot becomes new-submission authority.

Explicit owner comments at the existing verified GitHub webhook create a durable
scope preflight and consume a separate subsequent owner confirmation. The narrow
`github-objective-scope` origin emits `issue.objective-scope-decision`: request
assessment is DEFERRED (`phase=pending`), while confirmed evidence is COMPLETED
(`phase=accepted`). Facts retain `request_id`, `phase` and the assessment plus returned preflight
identity in `reason`, so the owner can name the completed assessment in the
confirmation comment.
This is completion of an Objective decision, never a semantic-review READY or
implementation completion. Failures remain nonpassing. The existing generic
stage renderer and event schema require no modification, and the anonymous
read-only `/api` keeps its existing write prohibition and redacted projections.

Run the production-to-view and functional checks with:

```bash
bash scripts/test.sh --ci-tests-only tests/test_objective_scope_workflow.py tests/test_objective_evidence.py tests/test_decomposition_validation_lifecycle.py::test_signed_owner_family_resumes_with_member_evidence_before_dispatch tests/test_webhook_server.py::test_readiness_webhook_captures_submitted_revision_before_handoff tests/test_webhook_server.py::test_readiness_webhook_without_owner_approval_never_confirms
```

`test_requested_preflight_and_accepted_decision_reach_mounted_issue_detail` drives
both real signed request/confirmation producers and mounted detail outcomes.
`test_fresh_scope_decision_resumes_real_issue_flow_and_fences_old_reply` covers
standalone and child processing after restart, plus superseded delivery replay.
The remaining cases exercise exact revision selection without Requirements,
missing or conflicting sources, current preflight/owner provenance, expiry,
predecessor changes, old replies and ordinary edits. The Review-lane and retained
result regressions prove unconfirmed input cannot create admission history.

## CI commit-correlation credential routing

The strict commit-to-PR lookup now selects the exact repository's controller
`pull_requests:read` credential on every page, after validating Link targets
against the intended API origin and resource. The production strict request
boundary still emits its existing admission/HTTP outcome diagnostics. This is
trace-neutral: correlation precedes entity execution, and neither authentication
selection nor pagination validation creates an execution, CI verdict or merge
permission. The existing pending/complete correlation logs and durable retry
path remain unchanged; no dashboard stage, outcome or field changes are needed.
Malformed HTTP-200 payloads retain a successful HTTP diagnostic while the drain
retains the unresolved semantic obligation, without promoting partial PRs.
Documented numeric repository pagination aliases now contribute only validated
pagination controls to a reconstructed original-resource URL. This remains
observability-neutral: requests retain the same repository, endpoint, credential
scope and typed governor outcomes, and complete versus deferred correlations
still use the existing production logs and durable path. No trace schema or
dashboard projection changes are required.

Run `bash scripts/test.sh tests/test_ci_commit_correlation_credentials.py tests/test_ci_webhook_intake.py tests/test_ci_watch_own_batch.py` to exercise the
composed production client, per-page exact read scope and token refresh, shared
governor deferral, restart recovery, scoped pagination and malformed responses.
The numeric-alias cases additionally verify durable completion, original-resource
request URLs, partial-failure retention, cycle rejection and unfollowed redirects.
These are controlled transport fixtures, not evidence of live installation grants.

## Proposed 300-second CI residual correlation

Known exact repository/full-head watch targets and directly numbered CI events
retain their existing PR batch timing. Numberless known wakes are stored in the
separate provisional relation; ordinary association targets appear only after
complete API enumeration. Materialization preserves applied provisional wakes,
and distinct delivery evidence prevents a second normal wake or epoch for them.
Every original numberless receipt retains its independent residual obligation.
The owner-selected 300-second residual interval is independent of the unchanged
300-second PR watchdog. Clean residual scopes do not poll the commit API.

These remain existing pre-entity wakes and pending/complete/superseded correlation
diagnostics. The strict boundary retains all HTTP delivery/outcome facts; no local
hint, legacy handoff or residual timer emits a CI verdict, new provider route,
write permission, processing outcome or event schema. Intake's payload-number log
meaning is unchanged. Durable ordinary/provisional rows distinguish enumerated
associations from known wakes; no extra renderer or production trace is required.

Normal exact-#3037 rollback now enumerates both known and secondary targets because
provisional wakes do not satisfy its ordinary-target anti-join. Re-upgrade derives
only live pending receipts from the scope count and insertion order, retains
retry/deadline constraints, and does not revive settled-empty generations. A
compatibility-only redundant fresh observation cannot replay an external effect;
the unchanged exact identity/claim gates remain mandatory. Arbitrary destructive
history/schema rewrites or concurrent old/new controllers are outside this contract.

Run `bash scripts/test.sh tests/test_ci_residual_correlation.py tests/test_ci_watch_own_batch.py tests/test_ci_webhook_intake.py` for signed terminal intake,
real worker 2s/10s progression, second-page discovery, restart, quota failure,
supersession, materialization before/after known wake, legacy pending backfill and
native no-double-rerun proof. The offline actual-old-code handoff probe separately
verifies #3037 association rows and normal rollback/re-upgrade timing and evidence.

Known promotion and notification are now independent of the daemon's single owned
residual reader, including a known event arriving while an unrelated lookup is
blocked. This changes scheduling timing, not processing origin or authority:
the same `_enqueue_pending_invalidations` path creates the normal PR worker
execution and existing detail-view stages. Correlation remains pre-entity and
retains its pending/complete/superseded logs and strict HTTP diagnostics. No
synthetic execution, new outcome, trace field or dashboard renderer is needed.
The owned reader has an asyncio diagnostic task name; cancellation joins its real
return/settlement instead of leaving a live executor request untracked.

Run `bash scripts/test.sh tests/test_ci_known_promotion_during_residual.py` for the
production scheduler/queue plus controlled authenticated HTTP boundary: preexisting
and late numbered/watch work reaches the ordinary candidate queue before B's
response, B dispatches after its authoritative read even while C is then blocked,
and another due SHA does not cause busy polling or a second reader. Per-settlement
wakes prevent notification from waiting for the entire residual drain. Repeated cancellation and close
between claim and transmission retain durable obligations. This proves local
promotion/notification independence; it does not bypass origin-wide pacing for
the worker's subsequent authoritative GitHub reads.

Issue #3056 retains `pr.review-thread-gate` / `BLOCKED` with
`phase: stale-rollback-pending` for refused stale-thread rollbacks. The producer
in `_handle_pr_merge` now includes `reason` (authorization refusal and verified
sender-change retry condition) and `authorization_refused_thread_ids`, alongside
the existing blocked thread list. Processing actions expose the same condition.
The existing stage detail projection displays these fields without a renderer
or schema migration. Fresh exact unresolved readback still requires receipt and
marker settlement before processing crosses this gate; failed cleanup remains
blocked. The runnable production-emission and recovery oracles are
`bash scripts/test.sh --ci-tests-only tests/test_review_thread_closure_receipt.py
-k 'pr_refusal or pr_verified_sender_change or pr_nondefinitive or
pr_ambiguous_or_unverified or pr_denial'`. These use real reopened local stores
and synthetic native GraphQL/readback, with exact mutation counts and blocked
stage assertions. See `docs/client-features/stale-thread-rollback-authorization-refusal.md`
for classification and retry boundaries.

The adapter’s refusal and uncertainty handling explicitly opts in at the normal stale rollback and head-advanced
closure compensation call sites. It changes no event fields or dashboard
projection: opted-in refusal still flows through the same durable blocked gate;
ordinary reopen/publication compensation retains its original recovery contract.
The adapter negative controls and publication handoff test in
`tests/test_review_thread_closure_receipt.py` verify this boundary alongside the
existing production emission tests above.

Independent current review repair under a stale blocker retains
`pr.review-thread-gate` / `BLOCKED`. Its separate `pr.repair-delegation` event
uses the normal `effect=adversarial-feedback-replay`,
`phase=stale-blocked-review-intake`, evaluated `head_sha` and existing handoff
facts (`review_disposition`, `handoff`, `wait_reason`, `blocker_ids`). A fresh
confirmed handoff is `ACCEPTED_HANDOFF`; a retained confirmed handoff or evidence
wait is `DEFERRED`. These delivery events never clear the preceding gate or the
blocked processing outcome. Existing public fact projection and stage detail
rendering already support these facts; no schema or UI migration is needed.

For ordinary adversarial Codex repair, the `pr.repair-delegation` stage includes
`cross_route_confirmed` when receipt reuse covers one or more App findings.
The existing detail renderer displays the count with the handoff outcome and
wait reason. A mixed handoff can still send distinct work. The count describes
provider admission only, while review publication, thread closure and merge
retain their separate events. Run
`bash scripts/test.sh --ci-tests-only tests/test_cross_route_review_repair.py`
for the normal delivery entries, captured transport and reconstructed receipts.
The unrelated-turn and ambiguous-history controls retain `cross_route_confirmed`.
Only the exact accepted request's causal completion followed by a fresh
independent rejection admits another send. The focused regression asserts the
existing handoff facts alongside actual provider mutations and retained receipts.
The App-receipt continuation in the same regression retains two POSTs and four
native receipts after unrelated completed request C, including reconstruction
with old chronology-only completion IDs and snapshots. Exact App-request
completion followed by a fresh accepted rejection permits the third POST and
six receipts. The existing handoff outcome/facts and provider-feedback event
expose this decision without new trace fields or dashboard policy flags.

Native review normalization retains REST `commit_id`, and repair-only verdict
reads require an observed complete listing. Wrong/null commits and pagination
truncation retain the same blocked gate and emit no accepted handoff or confirmed
receipt, including when truncation appears at the actual sender callback. The
normalizer/pagination tests in `tests/test_gh_cache_pr_reviews.py` and the raw-JSON
canonical entry tests in `tests/test_stale_blocked_canonical_repair.py` exercise
these production boundaries. The existing event schema and detail renderer are
unchanged; default ordinary review listing policy is preserved.

The restricted target fence also rejects a changed head branch, base branch,
base SHA, repository identity or closed/unreadable PR at admission and the
provider's actual sender callback. These cases retain the existing blocked gate
and correction-wait facts; they emit no accepted handoff or confirmed receipt.
`test_repair_only_target_is_fenced_through_actual_sender` in
`tests/test_stale_blocked_canonical_repair.py` verifies both boundaries and an
unchanged-target control. Identity reuse and earlier retained-read readiness
change request counts only, without new stage fields or delivery authority;
the large-native-fixture request-count and readiness regressions in the same
file verify those bounds. Existing detail projection needs no renderer change.

The runnable producer/deduplication oracles are
`tests/test_stale_blocked_canonical_repair.py`. They combine real normal ordinary
publication and retained source/canonical authority with reopened refusal state
and synthetic GitHub/provider transport. They check one current canonical
handoff, normal accepted/uncertain generation suppression and no extra handoff
when the stale gate later settles. Shared-prose/ambiguous native roots and
missing normal authority produce no send. The stage assertions distinguish a
new handoff from retained delivery and preserve the unconditional blocked gate.
Existing `test_app_provider_no_blockers_crosses_real_pr_recovery_gate` verifies
unaffected normal entry. These are controlled local regressions, not live-target
or deployment evidence.

Registered planning-PR reconciliation (issue #3048) adds no implementation
candidate, worker origin, slot, or dashboard outcome. The production controller
reads only durable confirmed specification/cleanup role bindings at startup and
its existing maintenance cadence, then persists a repository-qualified snapshot
to a durable role-specific handoff inbox for a role consumer. This producer-to-inbox
delivery adds no dashboard event or outcome. `tests/test_planning_pr_observer.py` exercises exact
repository routing, current head/review/check/terminal observations, unavailable
transport retention, restart refresh, and revision-fenced acknowledgement. The
existing dashboard event schema and renderer are therefore unchanged.

## Refused ordinary Codex CI status notifications

`process_pull_request` retains the existing `pr.ci-repair-request` event with
`ACCEPTED_HANDOFF` when native delivery is confirmed. A separate
`pr.ci-repair-notification` event emits `BLOCKED` for a correlated ordinary
forbidden comment POST, including `native_request_identity`,
`delivery_confirmed=true`, `notification_outcome=forbidden` and `retained`
(false for the received refusal, true when replay consumes the stored result).
The generic detail view renders both stages and facts. A refused optional notice
does not change CI success, repair admission, merge gates or provider delivery.

The existing repository `github_pending_work.db` retains the
`codex-ci-status-notification` obligation with `publish-status-comment` unfinished
and no retry deadline. Its revision binds task, native accepted request and
stable reporting authority. Ordinary invalidations consult it after confirming
provider delivery; reconstructing state preserves the same block. No scheduler
or new provider execution origin is added. Throttled 403s and indeterminate or
other publication failures keep their existing treatment.

Run `bash scripts/test.sh --ci-tests-only tests/test_codex_ci_status_notification.py`.
`test_forbidden_notice_survives_ordinary_reconciliation_and_reconstruction`
checks the production public entry, exact write/send counts, durable refusal,
reconstructed state, token renewal, a distinct new delivery and mounted detail
projection. `test_non_forbidden_notice_keeps_existing_publication_retry` covers
primary and secondary 403 throttles and non-forbidden HTTP failures using local
fixed transports. These fixtures provide no evidence about deployed App grants
or the cause of a live denial.

### Original Issue evidence in managed specification review

Pinned-product object preparation (#3186) also uses the existing candidate
`deferred` result and diagnostic: `Product source unavailable at <pinned SHA>`.
The failing draft/review/repair call never starts a model execution or publishes
a candidate/review. There is no new processing origin, provider route, durable
resumption path, trace schema or dashboard projection field, so no production
trace emission change is required. The source refusal is not a model verdict.
See [pinned product objects](client-features/specification-pinned-product-objects.md).
Run `bash scripts/test.sh --ci-tests-only tests/test_specification_partial_clone.py`:
the native clone/private-launch cases verify exact source materialization and
hydrated reuse, including 3297 missing blobs acquired through one disposable
depth-one exact-commit fetch and a warmed retry with canonical transport offline.
Unavailable-source, full-acquisition deadline and service cases verify refusal
before the affected backend call and before publication on repeated attempts.
The full-acquisition path uses the same existing deferral and adds no trace event
or provider route. Ref-less runtime object caches use explicit disposable
alternates rather than relying on an advertised source HEAD. This is only a
checkout-construction correction at the same preflight boundary: it adds no
processing origin, provider route, durable state, outcome, trace or projection.
Run `bash scripts/test.sh --ci-tests-only tests/test_specification_ref_less_product.py`
for actual runtime-cache hydration, pinned private patch capture, warmed offline
reuse and source-unavailable/no-publication/same-attempt recovery controls.

Native intake temporarily deferred on repository-pair resolution resumes from
the retained owner event after restart. The worker checks current authority and
graph before continuing the same intake route. A missing or inapplicable
snapshot surfaces through the existing admission deferral and reason. The
worker test checks the deferred intake, child lifecycle refusal, and same-event recovery through
`AutomationEngine.observe_managed_issue`, including subsequent prompt inputs.
An explicit management request interrupted before snapshot acceptance returns a
deferral on retry and identifies the need for a new request ID. The management
workflow test exercises that diagnostic through `submit-work`. No trace schema
or dashboard projection field changes.

Draft and review report missing, mismatched, or oversized submitted text through
the existing deferred result and diagnostic. The registered specification PR
keeps its existing observation origin and exact-head review path. This check
adds no trace event or dashboard projection field. The original body remains
candidate input and is absent from the deferral diagnostic. The bounded
production-boundary regressions exercise intake replay, no publication on
deferral, and review at a changed head.

```sh
bash scripts/test.sh tests/test_managed_issue_intake.py tests/test_specification_candidate_family.py
```

## Ordinary accepted bounded corrections (#3136)

The ordinary review dispatch and existing native owner fence require a separately
accepted native v3 pair verdict for v2 proposals beside prior uncertain work.
The proposer/accepted bridge supplies identity, not independence authority.
`strong_correction_scope.deliver_ordinary` emits `pr.repair-delegation` with
`effect=accepted-scope-correction`, `examined_head`, `handoff`, `wait_reason` and
`reason`. Missing, forged, stale, unavailable or contradicted independent proof
uses `DEFERRED` / `scope_independent_pair_held_no_wire` before pending reservation.
A confirmed scoped receipt uses `ACCEPTED_HANDOFF` / `scope_new_receipt_confirmed`;
unknown transport uses `scope_native_unconfirmed`; positive rejection uses
`scope_native_rejected`. Target and final authority refusal use
`scope_target_changed_no_wire` and `scope_authority_refused_no_wire`. None closes
or confirms the prior uncertain operation. An invalid optional proposal leaves
the ordinary finding published and reaches the unchanged ordinary uncertainty
hold when no eligible birth exists.

The native context projection presents only an opaque digest, freshly verified
public native comment references and an `UNVERIFIED` v3 template for a comparable
blocked proposal. Full comparison state and private identifiers remain internal.
A separately allowlisted adjudicator needs existing authorized complete evidence;
otherwise dispatch stays held. This is not automatic recovery. Optional v3 proof
has its own durable ledger: stale, consumed, malformed or unavailable proof
does not change general verdict/source health, publication or repair effects. No new model
assessment, provider route, dashboard write endpoint, event schema or merge
exemption is added. V3 pair decisions produce no ordinary UPHOLD repair effect;
the ordinary producer above owns their send outcome. The generic decision/detail
projection remains the consumer. `bounded_*` cases in
`tests/test_strong_correction_scope.py` exercise the independent production
producer, emitted refusal/receipt certainty and mounted detail diagram. Run
`bash scripts/test.sh --ci-tests-only tests/test_strong_correction_scope.py`.

`tests/test_review_adjudication_github.py` covers optional proof/general verdict
isolation across refresh/restart and proof-store CAS. The bounded ordinary
traversal also asserts private sentinels never enter captured GitHub replies,
consumed proof cannot resend, and a fresh ordinary decision still publishes
and plans its normal effect. No trace schema or dashboard renderer changes are
needed: proof-only health is not a general lifecycle verdict.

Expected retained canonical-ledger unavailability likewise omits only optional
pair authority. `bounded_unavailable_canonical` verifies ordinary verdict,
publication/effect continuity and no scoped wire. It uses the existing held
outcome; no new trace or dashboard schema is required.

The phase-one prospective ordinary birth producer (#3147) adds only private
before-publication/sealed/possible-coverage evidence inside existing owner
accounting. These records are not delivery, independent pair authority or
lifecycle outcomes. No ordinary mixed-send gate is relaxed and no new trace
schema, provider route, dashboard field or render branch is introduced. Missing
tracked owner evidence retains the existing no-wire refusal, including for a
newly enrolled ordinary task. The production-to-view contract is therefore
unchanged: the existing `pr.repair-delegation` receipt/hold outcomes remain the
only public facts. `tests/test_ordinary_source_birth.py` verifies real publisher,
reservation and captured wire boundaries, restart/no-replay, competing owner
locks and the unchanged mixed hold; `tests/test_codex_app_review_repair.py`
continues to verify the coordinator trace. See
[Prospective ordinary source births](client-features/ordinary-source-births.md).

Ordinary birth inventory now distinguishes a positively bound, authenticated
separate owner/subject in the same repository from unaccounted native history.
This corrects private enrollment/sealing evidence only; native send admission,
receipt certainty and the existing repair-delegation trace schema are unchanged.
`tests/test_ordinary_source_birth_multi_owner.py` verifies real captured foreign
transport, current birth/restart, exhaustive negative holds, unchanged foreign
records and no pair authority or replay. No dashboard rendering change is needed
because neither a birth nor foreign-row exclusion is a public handoff outcome.

Prospective ordinary preparation (#3147) records private immutable request/scope
bytes before the existing mixed-feedback hold. It does not admit, reserve or
confirm an effect and therefore emits no new handoff outcome. The coordinator
retains its existing `unconfirmed_delivery_receipt` / indeterminate wait; optional
preparation failure logs only the exception class. Full proposals, task/owner
bindings and old inventories never enter trace facts or dashboard projection.
Normal ordinary messages prospectively include actual adopted Requirement text
through the same renderer; receipt certainty and delegation outcomes are unchanged.
`tests/test_ordinary_repair_proposal.py` exercises the real producer/controller,
captured old HTTP request, unchanged old records, native independent proof and
no new wire, plus concurrency/source revocation. This slice changes no trace
schema or dashboard renderer and provides no admission/merge authority.

The prepared-only ordinary cost correction makes persisted proposals checked
historical no-ops before optional reads. Neither a cache hit nor stale evidence
creates a public authority, acceptance or handoff fact. First preparation releases
the shared slot lock for live reads and compare-and-sets relevant evidence before
persistence; refusal retains the existing indeterminate wait. Scoped immutable
artifact-byte reuse preserves live authority checks. The production counting,
no-wire/old-byte and contention/CAS cases in
`tests/test_ordinary_repair_proposal_cost.py` verify this unchanged public
production-to-view contract; no trace schema or dashboard renderer changes apply.

Typed ordinary pair admission (#3147) uses the existing `pr.repair-delegation`
stage with `effect=ordinary-pair-correction`, `examined_head`, `handoff`,
`wait_reason` and `reason`. Only confirmed new delivery emits `ACCEPTED_HANDOFF`
with `ordinary_pair_native_confirmed`. Unknown delivery remains `DEFERRED` /
`ordinary_pair_native_unconfirmed`; positive refusal uses
`ordinary_pair_native_rejected`, and final authority refusal uses
`ordinary_pair_authority_refused_no_wire`. The older indeterminate receipt stays
indeterminate. A native DISJOINT alone emits no success or completion. Missing
proof retains the existing mixed-feedback wait without new optional polling.
The public native projection still contains only a digest and public comment IDs.
No private proposal, task, owner, old operation, receipt or verdict prose enters
trace facts. The existing dashboard handoff/receipt projection consumes these
unchanged fields and outcome types; no rendering or schema change is needed.
Runnable captured-boundary and trace assertions are in
`tests/test_ordinary_pair_admission.py`; prepared no-op/cost tests and frozen Strong
and ordinary authority tests remain controlling.

### Completed native Bot intake denials (#3157)

Ordinary native intake emits `issue.specification-intake` with `BLOCKED` and
`A positively identified non-human Issue author cannot submit native work` for
complete Bot evidence, including when a bounded durable denial is reused
after restart. Freshness lasts five minutes; only a strict native read or exact
complete evidence from the already scheduled changed-Issue collection renews it.
No per-candidate repository scan occurs. Unknown authors continue to emit `DEFERRED` with the existing
identified-owner diagnostic. The worker's `issue.sibling-dependency-gate` also
retains the reason. Neither outcome represents provider submission or completed
implementation. Existing origins, stage schema and detail renderer are sufficient;
no new event or renderer permission is introduced.

Run `bash scripts/test.sh --ci-tests-only tests/test_native_bot_intake.py`.
`test_bot_regular_cycles_restart_and_unrelated_human` counts native reads through
the production collector/worker and asserts blocked trace facts plus the mounted
Issue detail stage. `test_unknown_author_retries_and_recovers` asserts the
recoverable deferred trace and later human admission. The remaining cases prove
fresh reevaluation after source/identity/evidence changes and precedence of
explicit management work. See [family submission](client-features/managed-family-submission.md)
for the exact retained-evidence and repeating-read boundaries.
`test_unchanged_bot_does_not_add_paginated_collection_reads` reproduces the
first candidate's nine added page GETs and now requires zero added native reads.
`test_multiple_bots_share_scheduled_pages_without_candidate_read_fanout` counts
all strict and collection-page reads across two Bots, 250 newer Issues and restart;
the shared producer requests three pages once and six subsequent Bot entries add
none. Expiry uses a targeted strict read. Failed or partial collections do not
renew evidence. These changes retain the existing blocked/deferred reason facts,
stage schema, processing origins and generic mounted renderer.

Webhook custody for this optimization retains the original durable queue path;
it emits no negative-store revocation or submission-success event. The existing
scoped native delivery journal and accepted claim metadata fence stale denials
before intake can emit a reused `BLOCKED`. Missing fence evidence requires fresh
native intake. `tests/test_native_bot_webhook_handoff.py` injects optional cleanup
failure through `process_github_payload`, verifies real queue custody and restart,
and proves eligible human work reaches normal planning despite a physically
retained old denial and stale collector data. Its scoped journal test covers
coalescing, duplicate delivery, acknowledgement, unrelated entities and restart.
These changes reuse the same intake/sibling-gate facts and mounted renderer;
there is no event schema, origin or provider-routing change.

Run `bash scripts/test.sh --ci-tests-only tests/test_native_bot_webhook_handoff.py tests/test_native_bot_intake.py`
for the webhook and total-read controls.

Scheduled native discovery likewise cannot be replaced by optional denial
maintenance. `tests/test_native_bot_polling_handoff.py` verifies that a successful
native list still yields both real durable Issue invalidations and a committed
ordinary cursor under isolated denial-table SELECT/UPDATE/DELETE and schema
failures, then reaches normal human planning through the real queue adapter.
Cache failure is not a native-source failure or a submission result. Failed or
partial native collection retains its primary error, no durable outputs and no
cursor advancement even when optional cleanup also fails. Mandatory schema,
locking and cursor failures still surface normally. Optional index failure and a
real journal-read authorization failure do not confer authority or prevent
existing queue/native intake. This preserves the same producer, intake-stage
facts, durable handoff and generic mounted renderer; no new trace schema,
processing origin, provider route or success event is introduced.

Run `bash scripts/test.sh --ci-tests-only tests/test_native_bot_polling_handoff.py tests/test_native_bot_webhook_handoff.py tests/test_native_bot_intake.py`
for the combined optional-cache preservation and total-read regressions.

Successful changed-Issue offset-page overlaps preserve the original frozen-window
handoff semantics. `tests/test_managed_issue_polling_overlap.py` verifies two real
test-double page responses produce the 102 expected durable observations and the
frozen cursor despite a post-cutoff edit; later-window evidence remains live.
Negative-cache trust uses all snapshots, independently of discovery coalescing.
The in-window human control reaches the existing `issue.specification-intake`
deferred planning result and asserts its exact admission, reason and plan facts.
The existing mounted owner-wait and Bot-intake controls remain part of scoped
validation. No origin, stage emission, event field, provider route or renderer is
changed: this repairs which native observations reach the same controller, without
treating a poll or cache refresh as work completion. Page failures retain the
existing primary error and cursor behavior. Run
`bash scripts/test.sh --ci-tests-only tests/test_managed_issue_polling_overlap.py`
for the overlap, cache-trust and no-extra-page regressions.

### Product PR review with merge disabled

With `--no-auto-merge`, eligible PRs emit the ordinary review and required Strong
Audit traces. The merge boundary emits `pr.merge-gate` / `Blocked` with
`auto_merge=false`, the examined `head_sha`, and a configuration reason. The
scoped `--review-without-merge` option keeps its `review_without_merge=true` fact.
The target is Deferred at this boundary and repair outcomes and receipts keep
their existing meanings. The dashboard shows the blocked gate and any recorded
review stages. Merge completion requires a confirmed merge.
When a PR closes during scoped review, the command skips the ordinary terminal
checkout restoration. The review and merge-gate events already emitted remain
visible. `tests/test_review_without_merge.py::test_pr_closed_after_review_only_restores_ordinary_checkout`
exercises the scoped and ordinary paths with the same closed-state response.

`tests/test_review_without_merge.py::test_merge_prohibition_reaches_dashboard`
drives the actual CLI/candidate/coordinator path and mounts the production detail
view to verify the merge gate, head and mode fact for both options. The same file
replays Outliner PR #6289 with 72 successful and two skipped checks, exercises
explicit same-head revalidation, and covers guarded correction, scope, locks and
CI and worker admission. The strong audit regression checks durable ordinary
and strong review results through the explicit product PR entry. Run offline with

```sh
CI=true INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only tests/test_review_without_merge.py \
  tests/test_strong_audit_origins.py::test_no_auto_merge_records_required_strong_review
```

See [Single-PR development review without merge](client-features/review-without-merge.md).

The narrower Outliner CI recovery entry retains the same explicit origin.
Its baseline identifies the actually failed native workflow, not a green sibling.
The typed invocation artifact reports `independent_review` as `not_started` on
the pre-review CI-failure branch or `entered` on coordinator entry. Neither value
asserts publication. Ambiguous historical absence, native identity changes,
attempt/audit uncertainty and the entire ordinary CI gate can defer recovery.
Production `pr.adversarial-validation` deferrals explain native CI, prior-attempt,
thread or adjudication refusal without claiming repair delivery. After ordinary
publication completes, that stage reports `effect=ci-recovered-review`,
`examined_head`, `review_status`, `repair_requested=false` and `merge_allowed=false`.
Completion describes evaluation/publication, not a passing semantic verdict or
merge readiness. The supervisor's separate local reservation is not a new
dashboard origin. `tests/test_ci_recovered_review.py` joins the actual supervisor,
public CLI and review publisher boundary, verifies one publication after a
failed sibling recovers while primary CI stays green, retains an addressed claim
under ordinary closure gates, checks effect-boundary changes and audit
uncertainty, and mounts the production detail view for these facts. Run:

```sh
bash scripts/test.sh --ci-tests-only tests/test_ci_recovered_review.py tests/test_development_review_supervisor.py tests/test_review_without_merge.py -q
```

Development scan fairness is observability-neutral for the native dashboard:
unsettled or inconsistent CI leaves a per-PR `required_ci` (or post-preflight
`eligibility_changed`) observation in the existing local `status.json`, without
creating a native processing attempt or event for that held PR. An unrelated
eligible PR retains its normal native origin and stage emissions. Authentication,
transport and circuit-breaker failures retain the scan-wide local `held` outcome.
`tests/test_development_review_supervisor_fairness.py` verifies these observations,
receipt absence, native scheduling and repository-failure controls through the
production REST selector and scan. Run it with
`bash scripts/test.sh --ci-tests-only tests/test_development_review_supervisor_fairness.py -q`.

Scoped synchronous conflict failure also retains the existing failed repair
outcome and base-update/remediation trace stages. The invocation scope now reaches
conflict fallback, where local merge abort remains allowed and linked-Issue
rescheduling is suppressed before any Issue read/reopen/attempt mutation. This
adds no event schema, processing origin, provider route or success claim: the
existing failed repair evidence still describes the selected PR. The concrete
observability-neutral boundary is the fallback helper's return after merge abort,
before linked-Issue lookup. Coverage:
`tests/test_base_update_execution_git.py::test_remediation_failure_aborts_merge_without_rescheduling_issues_when_scoped`
drives both scoped and ordinary production paths with actual local Git conflicts.

Scoped missing-target rejection (#3142/#3143) occurs before pending-work admission
or any target observation. An authenticated PR-reader 404 is reported in the
existing explicit-target Failed result as absent or unavailable; it is not a
terminal lifecycle observation and cannot remove the previously recorded target,
retire a CI watch or trigger ownership/checkpoint reclamation. Forbidden,
transport, credential and mismatched-identity failures likewise preserve retained
state. No review, repair, absence, merge or cleanup stage is emitted for an
unidentified scoped target. Once identified, the existing admission and ordinary
review/repair trace stages remain authoritative; the schema and renderer are
unchanged. Ordinary authenticated 404 observations and cleanup are unchanged.
`tests/test_review_without_merge.py::test_native_unavailable_target_preserves_scoped_bookkeeping`
compares actual advisory observations, SQLite watch/job contents, ownership state
and reclamation calls across scoped and ordinary native responses.
`tests/test_review_without_merge.py::test_native_identified_pr_keeps_normal_scoped_review_admission`
checks the ordering and preserved admission/CI/review gates after identification.

### Stalled Codex Cloud initial publication (issue #3172)

Initial-publication recovery has no execution-trace scope. Candidate relevance
filtering, durable-origin relevance, all-state exact-head discovery and exact
continuation/native-current-assistant `not_created` confirmation update its private
recovery record and emit an actionable warning with task/turn/head coordinates;
they do not create a synthetic processing origin, dashboard event, retry or
retirement decision. Unknown continuation/provider metadata remains distinct from
confirmed absence. Reconciliation of removed mutable closing text revalidates
only an already confirmed exact native publication role and current receipt;
it cannot authorize replay on a second PR. The terminal decision refreshes native no-match and current
binding after bounded turn-history collection. Synthetic provider displays never
supply absence evidence; a native PR takes precedence over `not_created`. A late verified native PR uses the unchanged ordinary durable
PR queue and its production dashboard traces. No event schema or renderer changes
are required: this boundary has no independent dashboard projection. See
[the operator outcome](client-features/codex-cloud-initial-pr-recovery.md).

Run `bash scripts/test.sh --ci-tests-only
 tests/test_codex_initial_publication_reconciliation.py
 tests/test_codex_observation.py tests/test_codex_pr_recovery.py
 tests/test_codex_publication_head_reads.py
 tests/test_managed_codex_app_pr_attribution.py` for strict
candidate relevance, authority holds, exact versus unrelated/stale continuation,
provider metadata absence/conflict, manual recovery and repeated late handoff.
The tests drive the real read-only observer, WHAM parser and monitor tick with
offline transport and GitHub boundaries; the existing recovery fence tests retain
retired-task and under-lock receipt refusal coverage.
## Managed readiness label presentation (#3165)

Ordinary managed family routing commits the admitted lane and durable presentation
intent without outbound label I/O. The independently scheduled
`managed-readiness-projection` handler projects the eligible adopted generation
into native `implementation-ready` labels, including with full slots. A pending
label transport cannot delay ordinary implementation dispatch. For partial writes,
existing retry deadlines, throttle budgets and operational blocks are preserved.
Label failures log a repository/Issue diagnostic and leave ordinary dispatch and
its `implementation-lane-pump` trace unchanged. The label itself is not an
execution, admission, start or delivery event, so no new execution trace schema
or dashboard progress state is emitted. Pending-work diagnostics expose retained
presentation failures. Owner withdrawal ends projection without minting admission.

Runnable local regression selection:

```sh
bash scripts/test.sh --ci-tests-only tests/test_managed_readiness_projection.py tests/test_managed_specification_workflow.py::test_producer_dispatches_the_adopted_specification_once
```

These synthetic native transports prove full-slot projection through the real
pending scheduler, waiting/tracking exclusion, partial-effect restart, self-event
reuse of the same generation, and ordinary dispatch while the real label client
is blocked inside a synthetic POST. Fresh scoped readback adds no repository-wide
cache invalidations; existing mutation fencing remains unchanged. See the matching
dashboard feature note in `docs/client-features/implementation-slot-occupancy-on-the-dashboard.md`.

The startup registry includes `managed-readiness-projection` as a presentation
consumer, without a new admission or implementation event. During failed startup
enumeration, the composed-startup regression drives the actual handler against a
stale generation, asserts zero label writes and untouched foreign pending work,
and retains the existing zero producer/worker/local-poll assertions. The lifecycle
contract alias runs that same scenario independently. Exact handler-set and
repository/client-binding checks also cover both equal-Issue repository variants.
These checks preserve the production-to-view boundary; they do not infer
implementation start from handler registration. Runnable selection:

```sh
bash scripts/test.sh --ci-tests-only tests/test_codex_retry_promotion.py::test_composed_startup_holds_admission_across_failed_enumeration_and_reopens_retained_state tests/test_issue_lifecycle_contract.py::test_composed_startup_recovers_without_early_admission_or_foreign_mutation tests/test_pending_work_resumption.py::test_production_binding_isolates_equal_issue_due_and_overlapping_recovery
```

First-read presentation ancestry uses the admitted member's captured submission,
not a fold of the latest labels or the oldest Objective anchor. Exact native
submission events anchor the admitted action; competing equal-time actions stay
pending when their ancestry is ambiguous. Unproven ancestry stays pending without writes; proven later native actions
supersede only presentation. Case-equivalent repository configuration names share
the existing validated ownership key and canonical transport destination. Native
repository/Issue/generation/writer checks remain unchanged. These local checks add
no GitHub requests to the producer and no trace origin, stage schema or dispatch
route: `implementation-lane-pump` continues independently of presentation.

`tests/test_managed_readiness_projection.py` now holds the first timeline read
while the owner removes/reapplies `review-ready`, checks same-second and
owner/writer-overlap cases, root/child histories, missing evidence, own uncertain
effects and a case-variant bound scheduler. It asserts unchanged admitted work
and one specification request, preserves the fresh label, and verifies that
reentry does not repeat the held history read. Run the existing #3165 selection
above for these cases together with full-slot and blocked-label dispatch controls.

Unresolved readiness-add attribution survives retirement of mutating
presentation. Native source classification consults that durable ambiguity and
its already-read complete timeline independently of the current managed gate.
The first compatible same-account label epoch cannot mint a new owner submission
from an unconfirmed controller add; a proven later owner remove/re-add remains
valid input. Missing chronology stays conservative, and a later definite refusal
cannot settle an earlier possible add. This adds no wire request, trace origin,
provider send or implementation admission. The existing pending-work and
`implementation-lane-pump` meanings are unchanged.

The `retired_uncertain_same_actor_add`, `definitely_unsent_add` and
`definite_refusal_of_later_retry` cases in
`tests/test_managed_readiness_projection.py` drive real routing, the normal
durable scheduler's reload/retry and the authoritative native event classifier.
They assert exact label effects, no reissue after withdrawal, retained ambiguity,
later owner input and unchanged adopted work/specification counts. The ordinary
selection above also retains first-read, family, alias and blocked-POST controls.


Native admission now retains held opening labels and the authenticated parent
boundary locally. Equal-revision child labels covered by a later admitted parent
and delayed initial opening-label timeline entries can project at full slots.
This changes only optional presentation ancestry: work identities, slot ownership,
trace emissions, `implementation-lane-pump` and dashboard execution states are
unchanged. There are no added outbound reads during intake or routing. Historical
records without sufficient retained evidence remain pending, and missing timeline
entries can recover only where held admission evidence supports them. The
`native_parent_admits_preexisting_child_readiness`,
`native_opened_submission_projects_initial_readiness_at_full_slots`,
`native_admission_boundary_preserves_post_admission_owner_action` and
`opening_label_timeline_recovers_only_with_retained_admission_evidence` tests in
the existing #3165 selection cover full-slot production entry, later owner input
and durable reload. Their presentation results do not imply an execution start.


The held native opening evidence also covers an eligible child's equal-revision
initial label when a tracking parent was submitted by opening, without a parent
label event. Current root/owner/request and unchanged-history checks precede
child effects; missing or malformed opening evidence remains pending. The
`native_opened_parent_admits_preexisting_child_readiness` and
`opened_parent_boundary_holds_after_owner_change_or_without_exact_evidence`
regressions in the same #3165 file drive native intake, grouped adoption,
full-slot routing, scheduler reload and owner-change holds. This adds no provider
reads, work identity, trace origin or dashboard occupancy/execution state.

## Confirmed closed product PR non-delivery (Issue #3187)

The ordinary durable invalidation worker emits `pr.closed-nondelivery` with
`Outcome.COMPLETED`, the policy reason and `work_settled=false` only after
PR-local watch retirement and the existing owner-reclamation scheduling path.
This marks completion of PR monitoring, not product delivery or cancellation.
Uncertain policy results retain `pr.merge-delivery` / `Outcome.DEFERRED`; an
actual watch-persistence failure retains `worker.failure-backoff` and its durable
retry. The existing generic stage evidence projection displays these facts;
there is no provider route or event-schema change.

Runnable production-worker coverage:
`tests/test_closed_product_invalidation.py` verifies persisted queue/watch state,
restart, active sibling preservation, unresolved native attempts, evidence failure,
external merge without attribution, evidence hold, reopened/newer generation,
and persistence failure. The successful closure test also checks the completed
stage's projected facts and absence of a merge-delivery completion.

Issue #3268 extends the #3209 missing-approval wait. The strict refresh in
`_create_candidate_from_single` emits one `pr.merge-delivery` result with
`Outcome.DEFERRED` and the existing pending reason for an external merge lacking attribution.
A confirmed publication adoption or retained verification inputs can establish
ownership even after a head change. A successful external receipt records
delivery without producing an Auto-Coder approval or CI result.
`test_changed_external_head_without_final_review` in
`tests/test_external_product_delivery.py` exercises worker delivery, downstream
cleanup preparation, direct dependent eligibility and replay.
In the same file, `test_prior_native_operation` checks that an older unsent
or rejected operation can retire after external delivery. Unresolved effects
still take the existing deferred path. Superseding a retry emits no controller
merge success, approval or CI result.
The worker rechecks local evidence before persisting the wait. Local renewals
at the 300-second deadline emit no additional results. Other reconciliation
outcomes still use `_reconcile_closed_product_merge_outcome`. The generic
dashboard evidence rows show pending integration without implying completion.
The early-return recorder remains legacy/unscoped when no enclosing execution
exists; this cadence change does not introduce target-scoped trace coverage.
`test_external_merge_passive_reads_are_bounded_across_restart` in
`tests/test_closed_product_invalidation.py` drives that actual emission, asserts
deferred projected rows and no non-delivery retirement or completed delivery,
and counts physical authenticated strict reads across unchanged wakes/restart.
`test_fresh_recheck_releases_only_external_approval_wait` verifies fresh native
and explicit recheck recovery and independent peer retirement. Run
`bash scripts/test.sh --ci-tests-only tests/test_closed_product_invalidation.py
tests/test_specification_product_merge.py` for these production-boundary and
existing retained-approval safety controls.
`tests/test_specification_product_merge.py::test_durable_consumer_reevaluates_later_attributable_approval`
also drives the ordinary worker after restart with a genuinely captured open-PR
approval becoming available with or without a review event, plus mismatched proof.
`test_parked_merge_revalidates_changed_evidence` and
`test_independent_strict_refresh_revokes_only_changed_wait` cover local generation,
native revision, reopening and independent target behavior in the same selection.
The shared-version correction preserves the pinned queue SQL schema by retaining
the in-flight wake marker in existing deferral state. No trace origin, outcome,
provider route or dashboard schema changes: the marker is scheduling evidence,
never an approval or delivery result. The unmodified
`tests/test_issue_dispatch_shared_version_store.py::test_native_queue_footprint_remains_readable_and_writable_by_old_version`
compares the actual old/current `sqlite_master` tables and exercises old writes.
`test_processing_recheck_survives_shared_queue_connections_without_schema_change`
in `tests/test_closed_product_invalidation.py` drives native/operator/CI arrival
during the real strict-transport worker, cross-connection persistence, restart,
one-use wake consumption, duplicate and ordinary-hint controls without execution
or settlement. Independent future retry metadata and other pending outcomes
retain their existing deadlines.

## Replacement specification ownership

In ordinary Issue processing, `issue.specification-successor` identifies the
owned request, attempt, generation and owner after a settled predecessor.
The generic stage-result detail displays the acquisition separately from
`issue.manual-retry` and the subsequent provider handoff. A duplicate wake
uses `issue.implementation-duplicate-suppression`. Neither event establishes
publication or CI and review success.

Run `bash scripts/test.sh --ci-tests-only tests/test_ordinary_cloud_read_deferral.py::test_ordinary_amendment tests/test_ordinary_cloud_read_deferral.py::test_amendment_refuses_unresolved_ownership tests/test_ordinary_cloud_read_deferral.py::test_overlapping_amendment_after_restart tests/test_ordinary_cloud_read_deferral.py::test_successor_restart_before_handoff`
to check the worker trace and durable ownership.

For a difficult automatic replacement, the same successor event precedes
the high-score route and supervised handoff. The new job ID and thread
receipt belong to the new attempt. A manual retry event cannot substitute
for successor admission. Run
`bash scripts/test.sh --ci-tests-only 'tests/test_ordinary_cloud_read_deferral.py::test_difficult_cloud_entry[successor]' tests/test_ordinary_cloud_read_deferral.py::test_difficult_successor_refusal`.

For a legacy CLI capability failure, `issue.dispatch.codex-cloud` records
a skipped candidate and the reason before submission. A subsequent
`issue.dispatch.local-job` identifies the accepted backend alias and job.
Run `bash scripts/test.sh --ci-tests-only tests/test_ordinary_cloud_read_deferral.py::test_successor_cli`
to verify stage order, reopened receipts and unknown delivery retention.

### Registered Issue processing (#3375)

`AutomationEngine.observe_managed_issue` reports the registered plan and local
adoption decision through `issue.specification-intake`. Its existing `admission`,
`reason` and `plan_id` facts reach the mounted Issue detail. A missing adoption
or outstanding prerequisite still shows DEFERRED. An eligible intake stage
indicates a local receipt check only. The worker checks current target state,
authority and required prerequisites before dispatch. Sibling-dependency and
tracking-parent results remain separate stages. A changed Issue description
or an unavailable unrelated sibling no longer causes a family-wide deferral.

`test_registered_routing_preserves_intake_trace_and_mounted_detail` exercises
five registered waiting Issues and checks each stage, reason, plan and mounted
detail. `test_managed_family_wait_reaches_mounted_detail` covers the final
worker stages. The same routing suite counts native requests and verifies that
a cancellation during projection cannot queue work. No new event schema,
provider route or completion meaning is introduced.

```sh
bash scripts/test.sh --ci-tests-only tests/test_managed_family_routing_observation.py tests/test_dashboard_observability.py::test_managed_family_wait_reaches_mounted_detail
```

Issue #3215 adds diagnostic `codex-exec-cloud` start receipts in the protected
local-job database, independently of `llm.local-execution` runtime results.
A UUID means only thread created/attached; absent or rejected UUID evidence
leaves remote creation unknown. The client emits only this bounded conclusion
and execution ID in its diagnostic log and failure text. It does not emit a
completed stage or alter dispatch, admission, delivery, publication or
continuation authority. Existing production trace stages, schemas and mounted
view projections therefore stay unchanged; a start receipt must not be counted
as a successful execution in the dashboard. Run
`bash scripts/test.sh tests/test_codex_exec_cloud_progress.py tests/test_codex_exec_cloud_routing.py`
for the receipt producer/readback and existing routing gates. See
[Cloud CLI receipts](client-features/codex-exec-cloud.md#early-thread-receipts).

For [disconnected streams](client-features/codex-exec-cloud.md#disconnected-streams),
`observe_local_llm_call` still brackets one adapter invocation. The CLI exit
stays failed. Only verified history and normal result handling can let the
adapter return successfully. No new dispatch, async recovery, publication
event or dashboard schema is introduced. Run
`bash scripts/test.sh --ci-tests-only tests/test_codex_exec_cloud_history.py::test_supervised_patch`
to verify the production `llm.local-execution` start and result for the same
invocation, including completed patch import and stale-input failure.

For recovered PRs without local markers, the same scoped stage records the
request ID when the bound generation reaches verification. A regression runs
the production correction adapter with an offline response, the operator CLI
and public PR processing through a confirmed scoped retry. Run
`bash scripts/test.sh --ci-tests-only tests/test_recovered_synchronous_review_correction.py::test_external_recovered_verification`.

For a manually forwarded Cloud tip, the scoped `pr.repair-delegation`
event pairs `external_correction_request_id` with
`external_correction_source_job`, the controller job whose receipt history
ends at the retained baseline. The ordinary correction prerequisite still
returns `UNAVAILABLE`. Run
`bash scripts/test.sh --ci-tests-only tests/test_cloud_pr_followup.py::test_manual_child_verification`
to exercise the CLI, worker trace, refusal and stale evidence cases.

An externally bound `ADDRESSED` report completes scoped verification without
a `pr.review-thread-closure` event. The manual child test above checks the
initial result and restart after publication. Run
`bash scripts/test.sh --ci-tests-only tests/test_local_review_validation.py::test_scoped_thread_resolution_requires_eligible_ordinary_claim`
to check that ordinary eligible claims still reach the closure stage.

## Independent operator retries

Run `bash scripts/test.sh --ci-tests-only tests/test_ordinary_cloud_read_deferral.py::test_operator_retry_unknown_submission tests/test_ordinary_cloud_read_deferral.py::test_difficult_operator_needs_repository_environment tests/test_ordinary_cloud_read_deferral.py::test_difficult_operator_completed_job_publication`.
The mounted detail shows `issue.manual-retry` authorization before the
`issue.dispatch.local-job` handoff for both labels. The operator route
emits `issue.dispatch-route` with `provider_unavailable` if no backend
qualifies. Inspect the job and Cloud start receipt for actual entry.
Check `issue.local-completion` for failure or deferred publication.
A retained role can prevent branch creation after successful execution.

Run `bash scripts/test.sh --ci-tests-only tests/test_ordinary_cloud_read_deferral.py::test_operator_mixed_selection`
to compare the selected job and intercepted command with the operator result.
A locally incompatible alias can yield to a ranked private worker before
handoff. Inspect `issue.dispatch-route` for `provider_unavailable` and
`issue.local-completion` for the result after handoff. A failed or unconfirmed
command has one job and no second provider entry.

Run `bash scripts/test.sh --ci-tests-only tests/test_ordinary_cloud_read_deferral.py::test_operator_executable_receipt`
for the offline executable cases. A failed `issue.local-completion` after a
job handoff does not establish remote failure. Correlate the operator result
with the exact job and Cloud receipt. Only confirmed prelaunch refusal gives
`provider_not_started`. Nonzero exit, timeout, empty or malformed output and
an observed thread followed by failure give `provider_unknown`.

### Adopted specification Issue display (#3467)

A newly recorded adoption schedules an independent display update for its
original Issue. The controller log message `Adopted specification display
pending` identifies the repository, Issue and failure category. A readback
receipt records successful publication independently of the adoption. Display
status does not change any existing intake, approval, dispatch, delivery or
cleanup stage or dashboard rendering. The recovery record is for the display
only. The runnable regression uses the production planning progression
entry points and the repository's local GitHub boundary fixture.

```sh
bash scripts/test.sh --ci-tests-only tests/test_managed_specification_workflow.py -k adopted_issue_display
```

### Registered specification merge attribution

The registered specification scheduler logs the native commit and adoption
source on its existing adoption transition. Pending diagnostics identify
credential, delivery or independent evidence failures. The merge-policy
diagnostic distinguishes unavailable evidence from a repository with all
synchronous methods explicitly disabled. A pending merge response
or a timeout has no Controller completion outcome. A verified manual adoption
can release implementation eligibility while its Controller attempt remains
unresolved. The scheduler keeps the existing merge notification and structured
dashboard event schema.

Run `tests/test_specification_merge_attribution.py` for the scheduler and
transport regression using isolated Git and durable state. The fixture checks
the adopted revision, attribution, merge effect state and implementation gate
after restart. It uses controlled GitHub responses.

```sh
bash scripts/test.sh --ci-tests-only tests/test_specification_merge_attribution.py::test_scheduler_reads_live_repository_merge_policy_with_existing_contents_grant
```

The policy regression exercises the ordinary scheduler and repository-bound App
provider with the response shape observed in #3505. It checks the pending
diagnostic and absence of a merge attempt when the policy read fails or provides
no enabled method, and the exact-head send and native adoption when an explicit
method is available.

The [explicit registered specification pass](client-features/operator-specification-progression.md)
reports its outcome on the management CLI. It uses the existing registered
review and adoption diagnostics. It opens no product execution scope and
publishes no implementation-readiness display, so there is no new dashboard
origin, outcome, or event field. The ordinary display reconciler can project a
verified adoption when it resumes.

```sh
bash scripts/test.sh --ci-tests-only tests/test_specification_operator_progression.py
```

The regression drives the public CLI against temporary controller state and
local Git histories. A second registered PR retains its hold and receives no
review or merge. A lost native response leaves the selected PR pending even
when the fixture's GitHub transport has performed the merge.
The cross-process cases run competing operator and periodic entry points for
different PRs against the same work store and destination. They observe a
definitely unsent competing attempt. A changed destination after the final
checks also produces an unsent attempt. Both use the existing pending merge
diagnostics and introduce no dashboard event fields.

`tests/test_specification_cleanup_merge.py` also verifies that a destination
accepts later specification and cleanup claims after native cleanup settlement
while retaining the historical attempt. It verifies that inconsistent evidence
and an unresolved cleanup whose process has exited leave the existing pending
merge diagnostic available to operators.

## Development OpenSandbox Issue execution (#3499)

The Issue detail shows `issue.dispatch-route` with
the common dispatch route (`ordinary`, `operator` or `high-score-cloud`) and
`issue.dispatch.local-job` with the selected backend alias, backend type and
durable job ID. Its runner emits `issue.opensandbox` execution keyed by job ID and verified source commit.
An authenticated in-progress native start opens the shared
`llm.local-execution` stage with the verified model and drives the Issue
start notification. An ID-only response leaves the shared stage absent.
The `issue.opensandbox` result records validated import or failure.
The ordinary Issue parser records `cannot_fix` for a verified `CANNOT_FIX`
turn. A verified summary without changes reaches the existing independent
no-change finalization. A completion here records the execution
handoff. Publication still belongs to the existing completion stages. The
trace carries no broker socket, raw job response, or credential.

The notification uses the configured backend alias. The invocation stage
records that alias alongside its backend type and provider. A queued local
Issue whose alias now resolves to OpenSandbox remains pending before provider
entry and emits no OpenSandbox invocation. The original handoff can run when
the alias is restored. If the local client factory fails after the entry
checkpoint, the failed invocation result is retained and no Issue start
notification is generated.

Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_issue.py::test_verified_codex_start_reaches_the_issue_runner_and_github tests/test_local_issue_destination.py::test_queued_local_issue_defers_until_its_alias_returns_from_opensandbox tests/test_local_issue_start_notification.py::test_production_runner_posts_at_real_adapter_manager_boundary_after_false_start`.

The existing high-score Cloud pool selects the backend for a fresh difficult
Issue. `test_admitted_opensandbox_job_executes_after_default_changes` exercises
a high-score-only OpenSandbox alias and verifies its retained handoff and
publication after the settings change.
`tests/test_opensandbox_issue.py` changes the effective configuration in
both directions and observes the common job handoff and the retained
provider after restart. Obsolete trial variables have no effect on routing.
An authenticated fixture scope exclusion emits
`issue.dispatch.opensandbox-scope` with outcome `skipped` and
`provider_started=false` before any job transfer. The same test module
checks the subsequent handoff to a configured alternate and deferral when
the pool offers no alternate.
A worker with `AUTO_CODER_CHANNEL` set emits the same event with the local
development-worker refusal reason before any job transfer.
`test_ineligible_worker_releases_opensandbox_claim_before_transfer` covers
that refusal with and without a configured fallback.
`test_invalid_broker_settings_allow_ordinary_fallback` verifies the same
pre-handoff event and the resulting Codex handoff for invalid local socket,
UID, image and lease settings.
`test_ranked_opensandbox_alias_rechecks_ordinary_eligibility_before_transfer`
verifies the same skip before broker contact when the alias was disabled or
removed from the effective ordinary pool after ranking.
`tests/test_unified_ordinary_backend_selector.py::test_ranked_opensandbox_alias_rechecks_high_score_eligibility_before_transfer`
verifies the same skip and Codex handoff when a difficult Issue's alias is
disabled or removed after ranking in the independent high-score pool.
The same scope event precedes the alternate handoff for an ordinary
operator retry. `test_ordinary_operator_retry_uses_hosted_after_confirmed_fixture_exclusion`
exercises the effective pool and verifies that an unavailable scope read
defers the same attempt without transferring work or emitting a skip.

The [development controller](client-features/development-controller.md)
uses the common explicit dispatch route with its OpenSandbox-only admission
boundary. If no provider can enter, the existing
`issue.implementation-not-started` stage supports resubmission on the same
generation. Its PR retry continues to report
`issue.local-publication-finalization` under `explicit-single-target`.
Inspection and both broker readiness commands emit no execution. A
`review-pr` request without a matching retained OpenSandbox job stops before
native processing. An admitted request uses the ordinary explicit PR trace.
A retained Issue job without a confirmed product role records a deferred
`pr.origin-validation`. A confirmed product role with a missing session receipt
records a deferred `pr.repair-delegation` with effect `ci-failure-repair`.
A complete retained publication can reach `pr.repair-delegation` with effect
`local-pr-repair-admission`, status `admitted` and the exact repair job ID,
including with an empty ordinary backend pool.
Run `bash scripts/test.sh --ci-tests-only tests/test_review_without_merge.py::test_controller_failed_ci_requires_retained_publication -q`
to check all three cases through the controller, native CLI and PR detail view.

The broker's host budget and cgroup checks run inside the same authenticated
execution for initial work and retained repair. Resource refusal produces
the existing failed handoff. Only the broker-private archive contains
limits, counters and the refusal reason. There is no dashboard reader of
that archive and no new worker trace field, route or retry. The broker tests
below exercise concurrent admission, unavailable capacity, effective limit
mismatch and OOM evidence through the execution entry point. The private
restart sweep changes only lease and budget state. It does not rerun the
worker or emit another execution. Run
`bash scripts/test.sh --ci-tests-only tests/test_opensandbox_broker.py::test_resource_crash_recovery`
for process exits before and after the reservation and send checkpoints.
The broker records missing cgroup observations only in its private
archive. The existing timeout or interruption outcome is unchanged.
Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_broker.py::test_interrupted_cgroup_evidence_preserves_lease`
for real task cancellation and lease expiry during work and final readback.
Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_continuous.py::test_continuous_budget_cancellation_and_paused_memory`
to check per-assignment evidence, budget refusal and paused accounting
across a continuous journal restart.

The operator broker logs the lease, verified revision, workload UID, passing
acceptance test, whether a failing baseline was required, and authenticated
pause of the exact sibling. The pause log includes the lease, sandbox ID
and whether the broker received final confirmation. A pending containment
warning requires reconciliation. The private archive and journal stay on
the broker. The worker's existing trace stages carry the
job ID and execution outcome. An executor startup failure records the auth
probe outcome and a bounded launcher status when available. These fields
exclude raw subprocess output. Broker output cannot report PR publication.

Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_broker.py tests/test_opensandbox_issue.py`
for the broker's package checks, authenticated pause, restart reconciliation
and accepted versus diagnostic retention, plus the
production dispatch, runner, and mounted Issue detail with a synthetic socket
peer. `test_verified_codex_start_reaches_the_issue_runner_and_github` replays
the production Issue runner and broker with fake external transports. It
checks that the shared GitHub notice arrives before the turn completes and
that both execution events show the same verified model and invocation ID.
It also covers an ID-only start that completes without the notice or the shared
stage.
The replay `tests/test_opensandbox_issue.py::test_terminal_outcome_from_app_server_through_issue_job`
runs the app-server stdio and authenticated broker protocol against the
production Issue runner. It checks exact terminal success, refusal with or
without tentative edits, multiline output with and without credential redaction,
a blank final after a phase-less summary, no-change settlement without
publication, failed acceptance on unchanged files, a required failing baseline
that passes, missing output, failed turn and transport loss.
The live verification procedure is in the
[development OpenSandbox feature](client-features/opensandbox-issue-implementation.md).

An opted-in [prepared dependency image](client-features/opensandbox-dependency-stock.md)
uses the existing broker preparation stage. An inventory or runtime mismatch
stops before model entry and follows the existing failed execution path.
The image manifest stays private and no stage or event schema changes.
Run `bash scripts/test.sh --ci-tests-only tests/test_outliner_stock.py tests/test_opensandbox_issue.py::test_broker_failure_cannot_publish_or_fall_back`
for the admission and failure boundaries.

### Continuous development assignments (#3514)

The configured OpenSandbox backend reuses the Issue dispatch, handoff and isolated
execution stages above. Inspect each Issue detail separately. Match the
durable job and pinned source in `issue.opensandbox` to the corresponding
`issue.dispatch.local-job`. A failed final source or adoption check cannot
produce a successful handoff. The first correction uses the existing PR
continuation stages below. A broker startup, a pause or an unrelated
Issue's successful publication cannot establish this Issue's outcome.
The authenticated assignment digest, operator receipts and native session
history stay off the dashboard. Continuous network reservation refusal
prevents creation. A contradictory peer projection prevents data-plane
entry and follows the existing failed execution and containment paths.
Neither a host reservation nor a paused topology check indicates a model
turn. The broker keeps network and peer identities out of the trace.

Losing the worker selector leaves the original PR ownership intact.
Merge-conflict deferral happens before any local offer or Cloud send.
Expect no new provider execution or accepted handoff. A controller release
change leaves the journal readable. Executor mismatch still fails before
a native turn. The existing outcomes and trace fields are unchanged.

Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_continuous.py tests/test_opensandbox_session_publication.py`.
The production worker test mounts both details, forces overlapping turns
through the Unix listener and checks each assignment's verified model start,
terminal result and reverse-order publication. These
offline tests use controlled host and GitHub boundaries. See the
[development integration procedure](client-features/opensandbox-continuous.md).

### OpenSandbox exact development CI continuation (#3502)

The ordinary CI repair admission emits `pr.repair-delegation` with the existing
`local-pr-repair-admission` effect and backend `codex-opensandbox`. The admitted
runner records the existing `llm.local-execution` stage in continuation mode.
Its completion reports a verified execution handoff. The independent repair
publisher remains responsible for the commit, exact-head push and new-head wake.
The Issue finalizer records the private binding as an `opensandbox_session`
effect. An unavailable binding leaves publication settlement pending. Native
thread and turn identifiers stay in the private broker journal and do not
enter dashboard events. The existing generic renderer can display the backend,
invocation mode and outcome without schema changes.

`tests/test_opensandbox_session_publication.py` drives the production Issue
finalizer, CI job admission, CI runner and PR repair finalizer with real
disposable Git repositories and synthetic GitHub and broker boundaries. It
checks the initial head, verified direct formatter advance in CI and review,
ambiguous or stale inputs, interrupted execution and exact repair publication.
Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_session_publication.py`.
The direct advance changes the Git source of the existing continuation.
The admission and invocation events still describe the same PR repair job.
A refused source cannot report successful publication. The original head,
native comparison and private lease association require no new dashboard fields. See the
[operator trial](client-features/opensandbox-issue-implementation.md#integrated-development-ci-continuation)
for independent live verification.

The queued CI runner uses its existing provider-entry refusal and leaves the
job pending when a confirmed product role has missing or mismatched provider
evidence. This refusal happens before workspace preparation and produces no
provider invocation event. Run `bash scripts/test.sh --ci-tests-only tests/test_ci_controller_route.py::test_controller_ci_route_checks_exact_product_role_before_preparation`.

The Cloud and OpenSandbox #6338 replays assert the shared diagnostic packet
at the simulated provider command and broker request. The runner assembles the
packet for prompt delivery. The dashboard's repair fields come from admission
and provider invocation events. Run
`bash scripts/test.sh --ci-tests-only tests/test_opensandbox_ci_diagnostics.py tests/test_cloud_pr_followup.py tests/test_gh_cache_attempt_logs.py`
for these provider and transport boundaries.

For the selected development PR, the ordinary scoped review correction also
uses `codex-opensandbox` and emits `llm.local-execution` in continuation mode.
The existing review publication and independent validation own subsequent
review outcomes. CI and review share the same private broker continuation
claim and verified terminal response. Their existing local refusal handling
consumes `CANNOT_FIX` without publication even when the broker verifies and
hands off tentative edits. The broker records `cannot_fix` in its private
terminal evidence and skips post-edit acceptance for these refusals.
An explicit empty CI `NO_CHANGE` records `no_change` in private broker
evidence. An empty CI summary settles as `cannot_fix`. Both retain the
verified terminal text and same-head history for the existing continuation
checks. The execution trace records completion separately from publication.

An empty completed review correction (#3589) also emits completed
`llm.local-execution` in continuation mode. The response and same-head broker
receipt stay in private artifacts. Ordinary scoped review verification at the
unchanged head reports `pr.repair-delegation` with
`effect=local-validation-scoped`, `outcome=blocked` and an unverified target.
The unchanged head suppresses reviewer entry. Failed collection, missing
completion or unconfirmed review or CI retention emits a failed continuation.
Readback of an accepted lease after receipt loss preserves the completed
continuation outcome. The exact-head CI gate reports consumed evidence as a
deferred repair delegation before job reservation. This also applies when
ordinary processing sees failure evidence from a settled OpenSandbox
`NO_CHANGE` operator turn. A distinct operator request
with fresh authority can continue after an accepted no-change review.

Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_session_publication.py tests/test_local_review_validation.py`.
The tests exercise the broker and worker frames, no-change settlement and
same-head verification, tentative refusal edits, changed publication and
failure paths. The scoped verification tests also exercise the existing
mounted detail trace.

The broker journals accepted retention after the final acknowledgment
and authenticated pause. An uncertain reactivation leaves the lease active.
The existing execution stage reports a failed handoff if the broker refuses
a continuation. A missing repair receipt leaves CI publication pending or
review publication unconfirmed. Canonical delivery stays final if the
separate cleanup handoff fails. The controller logs pending reconciliation
and the broker keeps the cleanup intent and quarantine state in its private
journal. These records, private bridge attestations and executor capabilities
are outside dashboard events. No event schema changes.

### OpenSandbox merge-conflict repair (#3565)

Ordinary PR processing records `pr.repair-delegation` with
`repair_kind=merge_conflict` and `backend=codex-opensandbox` when it admits
the retained owner. The worker records a PR-scoped `llm.local-execution`
in continuation mode for the broker handoff. Authority loss during source
export produces a failed execution before broker entry. The existing PR
repair publisher owns the merge commit, exact-head push and new-head wake.
A controller-verified clean merge records a broker association after exact
head readback and before the existing new-head wake. This path emits no
provider execution stage. The broker uses the association when confirming
the exact merged head for cleanup.

`tests/test_opensandbox_conflict_repair.py` replays admission, the original
session handoff and publication against a live local base ref. It also
exercises base drift after export and controller-only clean completion.
The continuous replay in tests/test_opensandbox_continuous.py exercises
the same stages with two persisted assignments, the broker socket and
cleanup after restart. The event schema and dashboard projection are shared.
Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_conflict_repair.py tests/test_opensandbox_continuous.py::test_ordinary_continuous_conflicts_publish_exact_owner_and_clean_up`.

A queued local merge-conflict repair whose alias is reassigned to OpenSandbox
uses the existing runner authorization deferral. The job remains pending
without an LLM execution stage. Restoring the alias lets the original job
reach its local editor.
Run `bash scripts/test.sh --ci-tests-only tests/test_local_conflict_repair_job.py::test_queued_conflict_repair_waits_for_alias_to_return_from_opensandbox`.

With an empty ordinary pool, `serve` starts the same retained job runner.
Recovered work uses its existing execution identity and provider events.
The socket-free `tests/test_opensandbox_issue.py::test_empty_ordinary_pool_recovers_retained_opensandbox_job`
checks the original broker route, admission incarnation and `issue.opensandbox`
completion after reopening the stores.
For difficult Issues, the existing `issue.dispatch-route` stage selects the
high-score route. When that route needs the general prompt manager, a mixed
pool supplies only its synchronous aliases. If there is no synchronous
fallback, the worker records `issue.implementation-not-started` with
`provider_started=false`. Run `bash scripts/test.sh --ci-tests-only tests/test_unified_ordinary_backend_selector.py::test_serve_separates_the_ordinary_pool_from_synchronous_managers tests/test_ordinary_cloud_read_deferral.py::test_unavailable_ordinary_pool_does_not_start_fresh_implementation`.

```sh
bash scripts/test.sh --ci-tests-only tests/test_ci_controller_route.py tests/test_opensandbox_session_publication.py tests/test_opensandbox_broker.py tests/test_specification_product_merge.py::test_retained_delivery_requires_exact_current_native_merge_after_restart
```

### Subsequent OpenSandbox corrections (#3517)

Each independently admitted CI or scoped review job uses the same
`pr.repair-delegation` and `llm.local-execution` continuation stages. The
execution incarnation distinguishes calls. Refusal before entry produces
no model event. Lost publication receipt recovery observes the existing
candidate without another invocation. The private lease generation and
native turn history stay out of dashboard facts.

Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_session_publication.py`.
The `second` case checks the scoped production runner and mounted PR detail,
`later_revoked` and `later_wrong_role` check failed export authorization,
and `stale_ci`, `reused_ci` and `corrupt_result` check pre-entry refusal.
The lost-response cases check receipt reconciliation in both lanes.
