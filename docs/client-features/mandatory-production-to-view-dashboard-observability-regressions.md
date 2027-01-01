# Mandatory production-to-view dashboard observability regressions

The [opt-in review suite](local-review-runtime-providers.md#operator-run-suite-with-short-private-scratch)
uses the existing PR Detail preparation stage. A second result marked
`supervised_scratch=true` distinguishes operator preparation from launcher
staging. A preparation failure prevents reviewer entry. A completed stage
can include a failed native check and supplies no review verdict.
The [inventory](../dashboard-observability.md) records the
producer test and its limits.

A [settled correction](nonblocking-explicit-local-pr-corrections.md#settled-correction-on-ordinary-reevaluation)
with a verified indeterminate backend failure shows a blocked Strong repair
delegation and a worker intervention reason. The finding remains open.
Unverified settlement shows `settled_unverified` and retains the retry.
The existing stage details and worker log rows carry these results.

A [recovered Cloud PR correction](codex-exec-cloud.md#ordinary-pr-corrections-on-the-implementation-thread)
uses the existing review delegation stage and generic detail fields.
After a review disconnect, ordinary processing reports the result even when
the native turn completed before the runner exited. A refusal shows `local_phase=terminal_failure` and a failed outcome.
A published edit shows `awaiting_validation` and remains deferred.
The same phases apply when an interrupted consumer resumes from its
verified receipt. Completing a missing refusal allowance write still shows
a failed terminal outcome. Neither outcome closes feedback or authorizes merge.

Ordinary processing after a restart at the
[Git-identity recovery checkpoint](nonblocking-explicit-local-pr-corrections.md#retained-review-correction-after-a-git-identity-failure)
reports deferred `awaiting_validation` in the existing repair delegation details
after the exact saved candidate is pushed. Changed authority or ambiguous send
state keeps the correction awaiting reconciliation. The existing detail
projection uses the same production stage facts.

The PR rerun guard retains the existing `pr.ci-cancellation-recovery` and
reviewer evidence stages. Competing attempts and stale final reads defer
delivery. `tests/test_ci_cancellation_integration.py` joins these native
refusals to the mounted detail, checking zero POSTs and no CI success claim.
The [verification inventory](../dashboard-observability.md#selective-cancelled-ci-recovery-issue-2888)
includes the bounded command and reviewer controls.

Exact manual Issue publication recovery and automatic remote-head deferral retain
`issue.local-publication-finalization`. The generic detail view projects actual
completed/deferred outcomes; association never implies review, CI or merge
completion. `tests/test_issue_publication_recovery.py` joins the authenticated
operator CLI and automatic runtime emissions to the mounted Issue detail view,
with permission-refusal and remote-head-conflict negative controls and independent
zero-effect assertions. The new `pending_reason` and explicit `manual_recovery`
facts and runnable bounded command are recorded in `docs/dashboard-observability.md`.
Ordinary ingress is separately exercised by
`tests/test_issue_publication_recovery_ingress.py`: its authentic moved-head
deferral reaches the mounted PR detail, while a corroborated settled recovery
permits ordinary evaluation without inventing a provider or review-completion
event.

The opt-in worker decision for required CI adds `pr.ci-readiness` to the
existing PR detail view. `tests/test_ci_ready_worker.py` follows a signed
delivery into the real handler and mounted projection and checks suppressed
and unavailable outcomes. The stage reports only local retention. Callback
acknowledgement and client confirmation remain separate. See
[`worker-ci-readiness.md`](worker-ci-readiness.md) for activation and
`docs/dashboard-observability.md` for the trace contract and bounded command.

Recovered-origin topology reuse is internal to one proof and leaves those trace
origins and outcomes unchanged. `tests/test_recovered_pr_family_validation.py`
adds native request accounting at the public PR processor: a six-node family,
reopened operator receipts and controlled quota reach the real CI/review routing
gate, while the old independent-read control emits the existing quota deferral.
Changed authority and historical retired ownership retain their fences. See the
same dashboard inventory for the bounded command and precise stage limitation.

Management-only Issue guidance backend selection retains the private correction
receipts and existing backend execution diagnostics. It creates no ordinary
Issue/PR dashboard job or completion event, including during suspended Release
maintenance. `tests/test_issue_guidance_backend.py` exercises the real config and
private route with adapter doubles, confirming that generation never publishes
without the existing digest-fenced command and failures retain FAILED. The
production/view assessment and bounded command are recorded in
`docs/dashboard-observability.md`; no trace schema or renderer change is needed.

Repository-native adversarial test profiles use the existing validation result
and generic diagnostic projection. `dynamic_check_configuration_error` and
`dynamic_check_capability_unavailable` are nonpassing controller diagnostics;
unsupported/ambiguous targets retain `dynamic_check_target_protocol_error`.
This stage adds no event kind, processing stage, dashboard row or business-effect
completion claim. The identified runner/process receipt is internal evidence
and reviewer-prompt metadata; it is not a new published-report or trace schema.
`tests/test_validation_runners.py` exercises production configuration/capability
refusal and proves no process, finding or test-oracle gap is fabricated. Existing
trace emission and generic result rendering remain unchanged. The native-runner
contract and bounded test command are documented in
`docs/client-features/adversarial-native-test-runners.md`.

Classified temporary programs add candidate facts to the same
`pr.adversarial-validation` stage. The production-to-detail regression in
`tests/test_pr_adversarial_validation_evidence.py` observes the policy refusal
without attributing a defect or execution. The same regression checks
that a used recovery turn with an unsupported answer displays an unrecovered
episode and an unused execution budget. Its delegated positive case
retains the real nonzero exit independently of the semantic outcome.
See the [probe prerequisites](adversarial-verification-probes.md) and the
trace field list in `docs/dashboard-observability.md`.

The [probe admission panel](probe-admission-metrics.md) reads the latest
retained ordinary reviews for the selected repository. Its refresh has no
processing side effects. `tests/test_dashboard_probe_admission.py` covers
in-flight and interrupted observations, recovered evidence, missing scores
and mismatched evaluation provenance through the mounted history and detail
views. `tests/test_probe_admission_metrics.py` checks that read or capture
failure cannot change ordinary review effects.

Local CI/conflict repair admission emits `pr.repair-delegation` with
`effect=local-pr-repair-admission`. A healthy first-use namespace can produce a
durable job even when ordinary Issue dispatch is cloud-only; the facts retain the
selected local backend, repair kind, admitted/deferred status, job ID, and reason.
The stage remains `DEFERRED` while the job awaits execution. Corrupt ledgers and
missing configured local capacity retain explicit refusal reasons with no job ID.
An unavailable base branch ref reports the same deferred status with the
branch-read diagnostic and no job ID.
A superseded conflict execution produces no remediation-completed stage. A
fresh exact claim uses the existing admission status and job ID fields.
`tests/test_local_pr_repair_admission_regression.py` drives the production producer,
real configuration and SQLite stores, and mounted detail projection for CI,
conflict, corrupt-storage, disabled-backend and unavailable-base-ref cases. Run
`bash scripts/test.sh tests/test_local_pr_repair_admission_regression.py`.

For an authenticated same-target upgrade, the mounted PR detail shows
`CI_ORIGIN_UPGRADED` and the superseded job ID. This event records release
before provider entry. The successor has its own admission and execution.
Run `bash scripts/test.sh --ci-tests-only 'tests/test_cloud_pr_followup.py::test_original_thread[False-upgrade]'`.

Explicit PR restart attachment uses that stage with `admission_status=retained`
and `execution_restored`, retaining the original job/backend identity and a
deferred outcome. `tests/test_local_pr_repair_recovery.py` drives the production
explicit entry through the real runner/finalizer and mounted detail view, covering
Issue and standalone owners, missing execution recovery, and `--force` without a
second offer. Refused or indeterminate recovery cannot imply publication or
merge completion. Run `bash scripts/test.sh tests/test_local_pr_repair_recovery.py`.

An explicit Issue retry can retire an unfinished local predecessor only with
positive runner and writer-group settlement. Production emits
`issue.retry-predecessor-retirement` as `superseded`, retaining request, job,
and execution identities separately from `issue.manual-retry` authorization.
`tests/test_stopped_issue_retry.py` crosses the production admission path and
mounted detail view for both running and paused predecessors, and verifies that
live/unknown writers, concurrent resume/results, and unreadable evidence cannot
authorize replacement. Run `bash scripts/test.sh tests/test_stopped_issue_retry.py`.

`tests/test_muse_retained_result.py` recovers a retained candidate through the
production Issue resume route without another editing-model call and verifies
that `llm.muse-retained-task-reconciliation` reaches the mounted Issue detail
view. Its live MSP counterpart covers writer settlement and the result checkpoint;
the mounted-view route includes 174 predecessors and a native omitted-output
marker, while the durable-positive fixture includes all 375 markers from #5629.
missing/contradictory predecessor evidence remains non-authorizing. Run
`bash scripts/test.sh tests/test_muse_retained_result.py`.

Explicit Issue session resumption emits `issue.local-session-resume` within the
requested Issue execution. `tests/test_explicit_issue_resume.py` drives the
production Muse continuation and verifies that its completion reaches the
mounted Issue detail view; refusal and publication-only replay retain their
actual outcomes without a fresh dispatch event. Run `bash scripts/test.sh
tests/test_explicit_issue_resume.py` for this boundary.

Codex retry receipt reconstruction can bind an accepted task to its pre-send
reservation before CI repair delivery. Binding does not emit success; the existing
`Codex Cloud Feedback` trace remains conditional on confirmed delivery, and
rejected identities retain deferred diagnostics. The production reconstruction
and CI delivery regressions and runnable command are recorded in
`docs/dashboard-observability.md`; no renderer or trace schema changes are needed.

CI evidence-specific Codex continuations additionally emit
`pr.ci-repair-request` with the canonical request and native failure identities.
The `ACCEPTED_HANDOFF` event confirms delivery only: `attempt_started` remains
unknown and `ci_success` remains false. `tests/test_ci_repair_feedback.py` drives
the production sender, real native journal and accounting, and mounted detail
view for accepted and refused requests. The runnable command and facts are
recorded in `docs/dashboard-observability.md`; no renderer or schema change is
needed.

Automatic submitted-parent processing emits `issue.hierarchy-admission` as
`deferred` after persisting independent open-child obligations. Its facts list
`child_issue_numbers` and `authorizes_execution=false`; it establishes queue
handoff only. `test_daemon_parent_child_handoff_reaches_mounted_detail` verifies
the real production emission through the mounted parent detail view.
Shutdown before handoff emits the same deferred hierarchy stage with its reason
and no list of handed-off children. The graceful-shutdown regression preserves
the parent's retryable obligation after joining the running validation batch.

Merge-operation resume executions retain the stored repository identity and refuse
foreign work before trace creation. Failed or deferred refreshes keep those
outcomes while retry deadlines prevent rapid repeated executions; pacing is not
merge completion. The shared-store collision and restart-pacing regression commands
are recorded in `docs/dashboard-observability.md`. The existing generic detail view
and superseded-resumption regression remain applicable without schema changes.

Accepted ordinary closure exposes GitHub thread completion separately from the
FIXED/INVALID validation evidence. The production consumer emits the existing
`pr.review-thread-closure` stage with confirmed/unfinished counts and exact failure
phases, using `effect="accepted-ordinary-closure"`. Failed effects keep closure
bookkeeping pending and appear as `BLOCKED` in the existing timeline. The
parametrized production regression and runnable command are recorded in
`docs/dashboard-observability.md`; no dashboard renderer or schema change is
required.

Canonical concern-ID delivery and unfinished ordinary thread closure are covered
by `test_canonical_concern_ids_reach_ordinary_review_and_control_merge` in
`tests/test_single_review_ordinary_closure_flow.py`. An unmatched concern ID keeps
the existing `pr.review-thread-closure` event BLOCKED with the exact thread,
independent-decision phase, and unattempted effect; a semantic PASS never emits
merge completion for that run. Matching current evidence closes the thread and
reaches merge; same-head reentry needs no additional reviewer. Scope lookup
failure uses the existing review-wait stage. No trace schema or dashboard renderer
change is required; see the runnable inventory in `docs/dashboard-observability.md`.

Local PR conflict repair uses the existing `pr.mergeability-remediation` stage:
confirmed repair publication is `COMPLETED` with `result=success`, and failed
repair is `FAILED` with `result=failed`. A staged index or leftover conflict
markers never justify completion or a degrading-merge verdict. The generic
dashboard detail projection and structured schema remain unchanged.
`tests/test_cloud_conflict_delegation.py::test_local_conflict_repair_emits_confirmed_remediation_outcome`
checks both production outcomes; the real Git/private-workspace checks and run
command are recorded in `docs/dashboard-observability.md`.

Local Issue PR recovery uses the existing commit/push and PR-publication stages.
Successful publication of existing commits is `COMPLETED`; an empty base diff
is `SKIPPED` for commit/push and `BLOCKED` for PR publication, with a reason in
the stage facts. Fetch, inspection, and push errors remain `FAILED`.
`TestKeepLabelOnPRCreation` in `tests/test_issue_processor.py` exercises these
production boundaries; see the Local Issue publication admission inventory in
`docs/dashboard-observability.md` and
`local-issue-pr-publication-recovery.md`. The missing, zero and nonnumeric PR number cases in
`tests/test_issue_job_finalizer.py::test_controller_create_evidence_survives_restart`
check that the mounted view shows a failed create and deferred finalization
when a successful HTTP status supplies no usable PR number.

The operator-only [PR creation retry](local-issue-pr-publication-recovery.md#retry-only-pr-creation-for-an-unresolved-dispatch)
uses the existing Issue finalization stage with `pr_creation_retry=true`.
`tests/test_issue_pr_creation_retry.py::test_retained_opensandbox_cli` checks
the mounted detail view for confirmed publication and a second lost response.
The latter remains deferred across restart.

The [OpenSandbox PR follow-up CLI](opensandbox-issue-implementation.md#operator-follow-up-in-the-retained-pr-session)
uses the existing repair delegation and local execution stages. The
`operator_followup-True` and `operator_repeat-True` cases in
`tests/test_opensandbox_session_publication.py` check that admission and the
provider continuation appear in one execution in the mounted PR detail.
The repeated follow-up case also checks that ordinary admission defers after
an empty operator turn and that the next manual turn joins the same session.

OpenSandbox Issue implementation uses the common dispatch and local-job
handoff stages, with the configured alias and provider in the handoff facts.
`tests/test_opensandbox_issue.py` exercises configuration switches, retained
execution, and the mounted Issue detail. `tests/test_opensandbox_session_publication.py`
checks that a retained publication still supplies the continuation route.
The difficult-Issue policy recheck in
`tests/test_unified_ordinary_backend_selector.py::test_ranked_opensandbox_alias_rechecks_high_score_eligibility_before_transfer`
asserts the existing `issue.dispatch.opensandbox-scope` skip and the alternate
handoff. `tests/test_ci_controller_route.py::test_controller_ci_route_checks_exact_product_role_before_preparation`
asserts the retained-provider refusal before workspace preparation or provider entry.

Dashboard observability is protected by deterministic tests in the ordinary PR
shards and by a documented `scripts/test.sh` invocation. The maintained coverage
inventory maps processing, validation, resumption, CI, merge, and asynchronous
origins to concrete collected tests. Joined regressions execute production entry
points, consume the real structured collector snapshot through the mounted detail
view, and independently assert business outcomes. Negative controls reject missing
emissions, scope reattribution, evidence coercion, and false completion while the
generic renderer continues to accept new or repeated stages without a node map.

Runtime owner-lock timeouts reach the mounted detail view as a deferred
implementation-admission stage and a deferred execution outcome, including the
operational reason. They do not imply implementation success or specification
rejection. `test_owner_lock_timeout_defers_and_retries_with_mounted_evidence`
holds the real owner lock, exercises the shared processing boundary, checks the
mounted view and item identity, and verifies admission after the lock is released.

Shared GitHub admission tickets remain operational capacity evidence. Queue waits
and ticket release never create a dashboard execution or imply provider progress.
The `admission_queue` refusal uses the existing typed `Deferred` result and durable
pending-work handoff. Governor process-order regressions and the production wrapped
reconciliation regression are recorded in `docs/dashboard-observability.md`; the
processing trace schema and rendered outcome meanings remain unchanged.

Parent relationship transport failures reach the mounted detail view through
`issue.parent-reconciliation` as deferred, with the original reason and delivery
certainty. `test_parent_transport_failure_reaches_mounted_detail` drives the real
reconciliation wrapper and verifies that implementation never starts and the
execution stays deferred. Indeterminate delivery remains visible as retained
operational work rather than implementation completion.

Initial implementation-clone tests emit `local.workspace-tests` before the
provider runs. The shared BackendManager dispatch emits `llm.local-execution`
immediately before calling a local client, with matching start logs and a
completed/failed result on return/error. The mounted-view regression
`test_local_llm_dispatch_reaches_mounted_detail_before_return` verifies pending
visibility, caller identity, local aliases, continuation, error pairing and cloud
exclusion. Dispatch is not a provider-liveness or implementation-success claim.
Unexpected Muse approval or user-input requests emit
`llm.muse-interactive-request` with a blocked outcome instead of remaining hidden
until the invocation timeout. The mounted detail view presents these observed
stages under the caller's execution identity. Initial-test completion never means
implementation completion; a failed test baseline and a blocked provider request
remain distinct. Raw command and approval-subject text is excluded from these
facts. `test_muse_initial_tests_and_interactive_refusal_reach_mounted_detail`
drives both real producers through an executable MSP host and checks the mounted
view, outcomes, exact identity, exit code, and absence of sensitive subject text.

Two inventory rows previously cited pre-existing tests that never actually
exercised the diagnostic trace they were listed against: validation-publication
resumption pointed at a durable-effect test that does not touch `TraceCollector`,
and asynchronous PR adversarial validation pointed at a test that mocks out
`_handle_pr_merge` (the function that emits `pr.adversarial-validation`) entirely.
`tests/test_dashboard_observability.py::TestNewOriginCoverage` now drives both
production handlers for real and reads their diagnostic trace back, and the
inventory keeps the original citations alongside the new ones since they still
cover the durable-effect/business-behavior contract. The same file's
`TestOutcomeMatrixCoverage` also adds the previously-unexercised `known_empty`,
`partial`, `throttled`, and `superseded` CI-availability values, ordinary-cloud
routing to the Claude Routine and Codex Cloud backend types, corrective work
accepted without a repair claim, and queued-vs-disabled-vs-blocked validation;
`TestJoinedProductionToView` and `TestAdditionalNegativeAndMutationControls` add
production-to-mounted-view coverage for PR/merge-operation resumption, an
accepted handoff without PR publication, a validation job as its own execution,
two concurrently processed Issues never sharing or swapping execution identity,
and unavailable CI evidence reaching the mounted view as an explicit `unknown`
outcome rather than a coerced boolean.

After a same-head Git identity retry publishes, the dashboard shows
`RECOVERED_SYNCHRONOUS` with `awaiting_validation` on the deferred repair
delegation. The earlier failed job still describes the original invocation.

Local review correction exposes the pending allowance generation through the
existing repair-delegation stage's `local_phase=awaiting_validation` fact and
continues to scoped verification of only unsettled covered targets. Its
`effect=local-validation-scoped` facts include the generation, exact head,
unverified count, and each unverified target's identity and reason. Incomplete
verification is `BLOCKED`; publication or settlement failure is `FAILED`, with
the local route, retained phase and reason visible in the generic detail table.
For externally bound corrections, the scoped verification detail also shows
`external_correction_request_id` so operators can match the result to the
retained binding. The operator command itself has no review outcome.
The local repair generation revalidation inventory in
`docs/dashboard-observability.md` records the regression commands; the trace
schema and renderer remain unchanged.
That inventory also covers already-resolved original repair roots while excluding
unrelated findings. A production-to-mounted-view regression asserts that an
omitted verification target remains pending and is visible with the same identity
and reason in both the dashboard and the GitHub native review. Completed scoped
verification remains a deferred processing result and does not imply merge approval.

Interrupted local review correction emits `pr.local-repair-recovery` with
`DEFERRED`, the attempt identity, dead owner PID, next local phase, and preserved
workspace. `test_interrupted_local_repair_recovery_reaches_mounted_detail` in
`tests/test_dashboard_observability.py` runs recovery through the production
executor and generic mounted detail projection. It checks a real exited owner,
exact event facts, and absence of a second recovery on completed replay. Recovery
is admission evidence and does not imply correction or merge success.

Local Issue workspace preparation fetches the Issue's bound remote base branch
for new attempts and retries. The `issue.dispatch.selection` event includes
the effective product branch. Concurrent default and maintenance Issues keep
independent branch facts and local job handoffs in the mounted detail view,
as exercised by `tests/test_local_issue_destination.py`. The existing local
completion and publication
finalization stages retain their origins and outcome schema. The explicit-local
completion regression now exercises stale shared HEAD, a retry attempt, and
fetch failure through the production runner and mounted detail. A failed fetch
of the ordinary base shows FAILED. A missing explicit target defers new work.
Neither path enters a provider or publishes a PR. A successful publication
is checked against the fetched remote parent commit. See the local Issue entries
in `docs/dashboard-observability.md`; no renderer change is needed.

Authenticated accepted-source release dispatch remains in the standalone management
operation journal, outside Issue/PR trace collection. Its authenticated projection
keeps workflow HEAD, selected source, verified source promotion and worker deployment
separate, including after lost replies and restart. No dashboard deployment success
is emitted. The production-boundary regression command and concrete neutrality
assessment are recorded in `docs/dashboard-observability.md` and the action schema
in `management-source-release-dispatch.md`.

Prospective original management-attempt capture is a host diagnostic origin with
no Issue/PR execution or dashboard job. Its structured Loguru boundary facts are
covered by `test_original_admission_trace_retains_boundaries_without_recovery_success`
in `tests/test_management_original_attempts.py`; the real producer preserves
`evidence_only=true`, exact history/attempt/boundary and source locations. The
production-to-view assessment in `docs/dashboard-observability.md` leaves the
view/schema unchanged: enrollment, possible grants and unavailable legacy
coverage cannot appear as recovery success. Run `bash scripts/test.sh
--ci-tests-only tests/test_management_original_attempts.py
tests/test_management_original_event_order.py`. The chronology guard refuses
before any new durable boundary emission; it introduces no success event or
dashboard schema. Required original-history Docker acceptance is mapped in
`management-original-attempt-provenance.md`, separately from these structured
trace regressions.

Confirmed Objective intake never projects an owner decision from unsigned actor
fields or a readiness timestamp. A submitted parent waiting for a member's own
Objective evidence emits the existing `issue.readiness-admission` stage as
DEFERRED with a reason, and starts no review or implementation job. The signed
family regression in `tests/test_decomposition_validation_lifecycle.py` covers
both restart dispatch with confirmed member evidence and the pending case reaching
the mounted detail; the runnable command and intake assessment are recorded in
`docs/dashboard-observability.md`. No trace schema or renderer change is required.

Explicit owner Objective scope requests use the existing signed Issue-comment
webhook. The narrow `github-objective-scope` origin records
`issue.objective-scope-decision` with pending assessment as DEFERRED and accepted
owner evidence as COMPLETED; this does not represent review or implementation
success. `tests/test_objective_scope_workflow.py::test_requested_preflight_and_accepted_decision_reach_mounted_issue_detail`
exercises both producers and the mounted detail. The preflight, expiry, selected
revision and predecessor are durable, while these trace events retain the existing
process-local retention. The generic renderer and schema remain sufficient.

Managed families emit `issue.sibling-dependency-gate` for a child's admission
and `issue.container-parent-completion` for the tracking parent's closure.
`test_managed_family_wait_reaches_mounted_detail` exercises each decision in
the real worker and renders its outcome in the mounted Issue detail view. The
record includes the native decision's reason and the family plan ID when known.

Managed Codex PR reevaluation displays the temporary source Issue HTTP status
and requested retry time in dashboard detail evidence. The production worker
regression in `tests/test_managed_codex_app_pr_attribution.py` checks the rendered
deferred outcome and the pending invalidation, then restores the source read
and observes ordinary eligibility on the same PR.
`test_native_worker_revalidation_without_retired_history` in that file also
drives native Issue HTTP responses through the real worker and author allowlist
on a fresh installation. Temporary 503/429/quota failures emit
`pr.codex-origin-revalidation` with their original status and deadline. Recovery
reenters ordinary admission on the same PR. Plain 401/403, unaccepted or
conflicting launches produce no retry authority.

`tests/test_native_bot_intake.py::test_bot_regular_cycles_restart_and_unrelated_human`
drives the ordinary collector and real worker through the native intake gate,
including controller reconstruction. It asserts `issue.specification-intake`
BLOCKED with the confirmed non-human reason and renders that stage in the mounted
Issue detail. Retention is bounded to five minutes, with no per-candidate list
read; existing complete scheduled evidence can renew only its exact scope.
The total-read and multi-page/multiple-Bot regressions in the same file prevent
moving strict-read work into independent paginated repository scans.
The existing schema and generic renderer carry the distinction;
unknown authors remain DEFERRED, covered by
`test_unknown_author_retries_and_recovers` in the same file.

`tests/test_native_bot_webhook_handoff.py` retains real webhook/queue custody
when optional denial cleanup fails, and fences an old Bot refusal for fresh
human work after restart even if collector data is stale. Native-delivery and
claim metadata disable negative reuse without supplying submission authority.
This reaches the existing intake stage and preserves the mounted-stage contract
above; it adds no trace schema, processing origin or success claim at webhook
receipt.

`tests/test_native_bot_polling_handoff.py` exercises the production scheduled
native-list -> durable invalidation -> cursor boundary under real isolated
SQLite authorization failures. Successful native evidence remains available for
ordinary human intake when optional denial bookkeeping fails. Primary native
collection errors and mandatory state/cursor failures retain their existing
meaning. These tests preserve the same intake facts and mounted-stage contract;
optional cache failure cannot fabricate source failure, admission or completion.

`tests/test_managed_issue_polling_overlap.py` verifies frozen-window discovery and
durable handoff through successful offset-page overlap, and the unrelated human
control asserts the existing `issue.specification-intake` facts from the real
controller. The mounted Bot and owner-wait controls continue to cover the same
generic detail renderer. Only observation coalescing and negative-refresh trust
change; no origin, stage schema, provider routing or completion meaning changes.

Registered Issue intake reports the current plan and adoption decision through
`issue.specification-intake`. `test_registered_routing_preserves_intake_trace_and_mounted_detail`
in `tests/test_managed_family_routing_observation.py` checks the exact waiting
facts and mounted detail for five children with zero native reads. The final
worker's sibling dependency and tracking-parent stages remain separate.
An eligible intake event alone grants no provider dispatch or publication.
Local [cancellation and successor registration](managed-work-settlement.md)
produce operator receipts without starting worker execution. A successor
submitted as a tracking family uses the same intake, dependency and parent
stages. The original cancellation grants no child delivery or adoption.
The same suite counts requests at the HTTP transport, verifies target-only
projection, and checks that cancellation and unrelated read failures remain
scoped to the affected lane. See [registered work](managed-family-submission.md#routing-registered-work-after-submission)
for the operation-specific checks.

Codex exec Cloud early thread receipts (#3215) are controller diagnostics,
separate from the dashboard's existing `llm.local-execution` outcome. An observed
UUID proves thread creation/attachment only, so neither that receipt nor its
absence changes stage success or admission. Existing trace emissions and view
projection need no schema change. The real subprocess and durable readback
regressions are in `tests/test_codex_exec_cloud_progress.py`; routing remains
covered by `tests/test_codex_exec_cloud_routing.py`. See the
[Cloud CLI documentation](codex-exec-cloud.md#early-thread-receipts) for reader
ownership, conclusions and host prerequisites.

Managed Cloud Issue follow-ups (#3266) use the existing explicit retry,
local execution and publication stages. The local job event adds the stopped
job ID and a boolean for pending hosted verification. Neither attachment nor
PR creation verifies the product. Run the [offline canary](codex-exec-cloud.md#operator-follow-up-for-a-stopped-managed-issue)
and the mounted local execution regression in the observability inventory.

The [synchronous disconnect check](codex-exec-cloud.md#disconnected-streams)
keeps the same local execution stage and view. A failed CLI can yield a
completed adapter result only after the original turn and answer are verified
and normal result checks succeed. The supervised patch cases in
`tests/test_codex_exec_cloud_history.py` check both outcomes and the single
invocation identity. No extra provider dispatch is represented.

An externally merged product PR in the passive evidence wait emits one deferred
`pr.merge-delivery` result at strict refresh. The generic evidence table retains
the pending reason. Unchanged local checks add no duplicate results.
`test_external_merge_passive_reads_are_bounded_across_restart` exercises this
projection and excludes completed delivery and closed-unmerged retirement.
For an older operation, the existing deferred reason remains visible when
delivery is uncertain. Superseding an unused or rejected retry does not
indicate a successful controller send.

Explicit Issue branch selection uses the existing provider dispatch stages.
`tests/test_cloud_issue_destination.py` checks the selected branch and the
mounted deferred provider stage when Claude Routine cannot select a target
or Codex Cloud loses the target before launch. The same tests count actual
CLI and HTTP entries, verify ordinary submissions and reopen durable retry
state. See [dashboard observability](../dashboard-observability.md) for the
runnable command and production events.

On scoped verification of a manually forwarded Cloud head, correlate
`external_correction_source_job` in the repair delegation facts with
`verification_source_job` in the operator preview. This identifies the
prior controller publication. The manual child has no publication receipt.

For an external request, `validation_complete` records the scoped report.
Even an `ADDRESSED` disposition leaves closure to ordinary review. The
worker emits no scoped `pr.review-thread-closure` stage for that request.

The worker records `issue.specification-successor` when a replacement
specification acquires retry ownership. The completed stage describes the
acquisition only. Look for `issue.dispatch.local-job` for a local handoff
and subsequent publication and verification events for delivery. The
[verification inventory](../dashboard-observability.md#replacement-specification-ownership)
covers the separate automatic and manual origins.

For automatic successors, a skipped `issue.dispatch.codex-cloud` stage
with a CLI availability reason means the worker stopped before submitting
that candidate. Check the next handoff for the selected backend. A hosted
job ID records queue acceptance. Cloud thread observation and the completed
turn have separate receipts.

For ordinary and difficult operator retries, follow `issue.manual-retry`
by request and attempt. Inspect `issue.dispatch-route` for the operator
route or `provider_unavailable`, then `issue.dispatch.local-job` for the
job ID. Check `issue.local-completion` separately. A completed job can
still have pending publication while an earlier attempt owns the role.

For a legacy-only retry blocked by another publication, inspect the
deferred `issue.dispatch.codex-cloud` event and its publication reason.
A stale Muse answer leaves `issue.local-completion` failed. The job
diagnostic `muse_stale_final` identifies the invalidated answer.

For mixed ordinary pools, the handoff identifies the selected alias after
local configuration validation. A rejected alias has no job or receipt.
Check the operator result for `provider_not_started` on a confirmed hosted
launch refusal or `provider_unknown` when the provider effect is unresolved.
The failed completion stage describes the operator invocation.
Do not interpret missing Cloud thread evidence as permission to resend.

The Controller Cloud failed-CI replay for #3461 covers the ordinary native
metadata refresh and final durable offer. The existing repair-delegation
stage reports the admitted job ID before provider entry. A refused final
offer reports deferred admission in the same stage. Runner authorization
refusals, including a legacy offer with unknown native actor information,
use the existing job checkpoint and leave the provider command unstarted. See the runnable replay
in the [dashboard observability inventory](../dashboard-observability.md).

## Development controller dispatch

The [development controller](development-controller.md) uses the existing
explicit Issue dispatch route and accepts only an eligible OpenSandbox
backend.
`tests/test_development_controller.py::test_native_product_entry` checks
the selected candidate, the production route event and its outcome in
mounted Issue detail. It also checks the non-start event and ordinary
resubmission on the same generation. The paired controller's PR-only retry uses the
existing local publication finalization stage and reports the confirmed
PR number on completion. See [the route contract](../dashboard-observability.md#development-opensandbox-issue-execution-3499).

Broker readiness starts no execution. The controller's `review-pr` command
uses ordinary single-PR processing.
`tests/test_review_without_merge.py::test_controller_failed_ci_requires_retained_publication`
checks deferral at publication ingress for a missing product role and at CI
repair delegation for a missing session receipt. With complete evidence, the
same regression verifies that an empty ordinary backend pool still reaches
native repair admission, records the admitted job ID and resolves the original
retained session. It checks the ordinary PR detail view for each case.
