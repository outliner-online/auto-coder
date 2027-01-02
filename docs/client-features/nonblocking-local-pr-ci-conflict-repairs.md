# Non-blocking local PR CI and conflict repairs

Eligible locally owned CI-failure and merge-conflict repairs are admitted as durable local jobs at the existing PR routing boundary. Admission returns a typed handoff containing the exact job, head/base, repair kind, and implementation execution; it does not claim that editing, tests, publication, review, or merge completed.

The ordinary PR worker releases its transient processing and checkout scopes after admission while the durable job retains the resolved logical owner's implementation execution. The repository-scoped local runner later performs model work in its private workspace, and the repair finalizer publishes exact-head artifacts, retires that execution while preserving lifetime ownership, and wakes a fresh PR evaluation. Cloud-owned work, dependency bots, and green-CI review/merge deferrals retain their existing routing. The supported explicit checked-out local override is retained in the immutable job input and revalidated by the runner instead of being flattened into ordinary local ownership.

Durable CI correction classifies the verified workspace and the explicit
terminal response together across the local, Cloud, and OpenSandbox routes.
`NO_CHANGE` requires an explicit reply and an unchanged captured workspace.
Cloud also requires its native completion and staging-ref checks. An ordinary
summary with zero edits settles as `CANNOT_FIX`. A refusal discards tentative
edits for publication purposes. An unavailable completion or a `NO_CHANGE`
claim with edits fails the attempt. Publication of actual edits and GitHub CI
remain independent of this outcome.

A missing or contradictory durable ownership read is fail-closed: the execution is retained rather than being retired while a committed handoff may exist. Repeated explicit observations, including `--force`, attach to the retained job and execution identity instead of attempting another admission, while ordinary observations use the stable current-head operation identity and cannot infer success from an offer.

Stale-process cleanup preserves execution IDs owned by any unsettled local job,
even after the accepting controller exits. If an older controller already removed
a pending PR repair's execution record, explicit processing can restore that same
ID under the existing idle lifecycle owner. Restoration requires a retained exact
PR claim, no provider entry or execution incarnation, no competing execution or
provider session, and matching standalone-PR identity or retained PR membership.
It cannot recreate a missing lifecycle owner or overwrite another owner. Unknown
entered work remains deferred for reconciliation. The runner still revalidates
the original head/base and current routing before editing; attachment is not new
repair authority or permission to publish a stale candidate.

Before explicit reattachment, a complete strict PR metadata read compares the
retained head/base repository, branch, and commit identities with the current
target. A changed identity retires only a pending, positively unentered job with
no execution incarnation or continuation. An atomic state check refuses retirement
if a runner claimed it concurrently. The controller retires that job's execution,
preserves lifetime ownership, and continues ordinary current-target admission in
the same command. Current routing, CI, and allowance gates still apply. Unavailable
or incomplete metadata and entered or uncertain work never authorize replacement.
This handles changed authoritative PR metadata. A base branch tip advancing
while PR metadata still advertises the admitted B preserves the existing job;
its workspace fetches B by SHA, as described in
[retained workspaces](pr-repair-job-workspaces.md). Pending results
include the retained preparation/authorization diagnostic in the displayed reason.
Supersession emits the existing admission stage with `admission_status=superseded`,
the retired job ID, and `provider_started=false`; it does not claim repair success.

## Ordinary CI repair supersession (#3246)

Before ordinary PR admission, the worker compares the retained head and base
repositories, refs and SHAs with a strict live read of the same open PR. The
candidate must agree with that read. A webhook worker must still hold the latest
processing generation. A changed target can retire a pending CI job or a
RUNNING job preparing its private workspace. Except for the authenticated route upgrade below,
unchanged targets, missing evidence,
ownership conflicts and entered work remain deferred. Diagnostic text and a
green check alone cannot establish supersession.

If the runner refuses entry and returns RUNNING work to PENDING just before
retirement, no provider result will wake the PR. The worker rereads the job once
under the same slot lock and webhook generation. Only the same pending job and
implementation execution can retry retirement against the original repair claim.
This lets the current head reach review on the original webhook. Provider entry
or a competing claim still prevents retirement.

The retirement and provider-entry writes compete on the same SQLite row.
Retirement preserves the original claim, runner identity and diagnostic, and
records the prior state, execution and owner incarnation in the same transaction.
It creates no result or publication. The slot store releases only that execution
under the same lifetime owner. Startup and subsequent PR admission replay an
interrupted release by its recorded identity. Replaying an already released
execution leaves a successor untouched. The current PR then follows normal CI
and review gates. Private checkout permissions remain outside this change (#3235).

## Controller-published Cloud PR admission (#3457)

Ordinary PR ingress reconstructs Cloud publication provenance from the
confirmed product role, settled dispatch and publication receipts, current
implementation owner and adopted specification, and the current open PR.
The Cloud publication's bot author must match the repository's authenticated
Controller login and positive native account ID. The dependency-bot prefilter
and common admission gate then allow the PR to reach ordinary CI handling
without a local-origin marker. Dependabot and Renovate retain their dependency
policy, including the existing Dependabot compatibility repair.

When CI has an actionable failure, the existing Cloud route revalidates the
publication and original implementation thread before admitting a durable
repair on the current head and base. If the native metadata refresh replaces
the attributed snapshot, the failed-CI selector verifies the Controller
author against that fresh snapshot and the recovered Cloud publication. The
durable offer repeats the publication and author checks against its final
strict read. The repair targets the verified Cloud backend and original
thread. For a Controller-bot publication, the runner reads the native PR
again and independently verifies the Controller login and account ID, the
same publication route and backend, the adopted contract, and the CI
failure on the exact admitted head and base. Older offers without a captured
actor must also supply a complete native REST actor. A native User can retain
the existing advanced-head behavior through the ordinary local-origin or
explicit checkout lane. Unknown and contradictory actor metadata defer the
offer. A refusal before the entry
checkpoint leaves the job pending. The runner rechecks the route when it
claims the original thread for the send. The existing `pr.origin-validation`,
`pr.dependency-bot-admission` and `pr.repair-delegation` stages report these
decisions. Regression coverage replays Outliner #6282 in
`tests/test_cloud_pr_followup.py::test_outliner_6282_ordinary_ci_admission`.

## Same-target CI route upgrade (#3386)

An ordinary observation can replace an original CI offer captured without
`recovered_origin` when the current route authenticates the same backend and
the original implementation thread. The controller checks the active Issue
owner, publication receipts, adopted contract, native implementation request
and answer, and the current failed checks on the same open head and base.
A missing origin alone grants no authority. Changed targets follow #3246.

The existing owner and provider-entry fences protect retirement. A start for
the repair, a correction send or intent, conflicting thread history or uncertain
execution blocks this upgrade. The retirement transaction preserves the old
record and pins one successor attempt to its job, origin and branches. After
release acknowledgement, ordinary admission can use that attempt with the
same evidence identity. A restart can replay an interrupted release. The
replacement must still pass ordinary routing, CI, delivery and conditional
publication checks. No operator force or edit of the retained offer is needed.

Retained attachment emits `pr.repair-delegation` with
`effect=local-pr-repair-admission`, `admission_status=retained`, the original
backend and job ID, and `execution_restored`. Refused attachment emits `deferred`
with its operational reason and cannot fall through to a fresh editor. Coverage
and the mounted dashboard regression are in `tests/test_local_pr_repair_recovery.py`.

The production runner reconstructs CI repairs from the complete immutable offer, including the nested failed-check snapshot captured at admission. Terminal `CANNOT_FIX` and stale-target outcomes settle that exact edit claim and retire only its execution; lifetime ownership and normal retry authorization remain intact for a later independent PR evaluation.

A settled envelope for the same head/base/failure evidence is never replayed as a contradictory offer. Outside the released route upgrade, an ordinary evaluation reports a `deferred` admission naming the settled job, its outcome and diagnostic, and that a new head or `--only <PR> --force` is needed to retry. An explicit `--only <PR> --force` run admits a successor envelope with a deterministic, distinct operation identity (the evidence incarnation is unchanged), and repeated forced runs after further settled attempts receive further distinct identities. Current routing, CI, allowance, and competing-owner gates still apply to the successor. Coverage is in `tests/test_local_pr_repair_job.py`.

Standalone explicit PR processing immediately drives only its accepted job through the production local runner composition. It may wait for that exact job, but it never drains unrelated retained work. Successful H2 publication durably records a repository-scoped PR invalidation before acknowledging the wake, and the handoff remains deferred until fresh PR validation establishes the post-publication outcome.

Before CI provider entry, the runner checks the retained failure generation,
specification, open head/base target and automation guard.
Outside explicit checkout, the current REST response must identify the author
through `user.login`. Missing, malformed or contradictory author evidence stops
entry before any controller lookup. Bot accounts also need a positive `user.id`.
Explicit checkout and ordinary local PRs already accepted by the classifier
need no identity lookup. Only a potential controller bot with local origin
requires the repository's authenticated identity from the existing GitHub
client. Missing identity, a failed lookup or a login or account ID mismatch
leaves that job unentered. Dependency services remain excluded.
