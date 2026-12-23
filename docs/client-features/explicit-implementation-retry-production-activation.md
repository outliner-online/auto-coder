# Explicit implementation retry production activation

`process-issues --only <issue> --force --retry` creates a distinct durable
operator request for one authoritative Issue generation. The request is
accepted only after the normal readiness, review, hierarchy, dependency,
author, shutdown, ownership, capacity, and provider gates have run. A selected
container parent is rejected with guidance to select a direct child; PR targets
and incomplete flag combinations are rejected without retry authority.

At production ownership admission the request is bound to a durable attempt and
acquires an execution through the request-aware ownership adapter. This is the
narrow exception to an existing same-generation start tombstone: ordinary
processing, `--only`, and `--only --force` remain suppressed after a completed
start. The same request and attempt are passed to the local or cloud handoff
journal, so adapter replay cannot allocate another attempt or creation.

The [stopped Cloud follow-up](codex-exec-cloud.md#operator-follow-up-for-a-stopped-managed-issue) binds one retry to its original job and refuses a second invocation. For independent retries a different CLI invocation has a new request identity even when its text is
identical.

For ordinary and difficult managed work on the same active generation, each new operator
request can start a separate job while earlier requests are pending, running
or of unknown delivery. The original generation remains owned for automatic
scheduling and force alone. Replaying a transferred request leaves its job
in charge of its execution. The operator can inspect that job for its result.

For independent ordinary retries, the worker considers supervised candidates
in the repository's configured priority and quota order. Before offering a job,
it checks the same option restrictions as the hosted client. A hosted alias
requires one attempt, no CLI option lists, and a nonblank, trimmed
`environment_id` for that alias in the repository override. A locally rejected
alias cannot have sent work. The next enabled, quota-eligible supervised
candidate in that pool can therefore receive the job. A local worker requires
its own normal installation, login, workspace, approval and entry checks.
No backend is added to the selector.

Difficult retries require `codex-exec-cloud`. An assigned high-score Cloud
order or single backend bounds this choice. Only when no such assignment
exists can an ordinary hosted alias qualify. Automatic difficult scheduling
is unchanged. See [worker setup](codex-exec-cloud.md#setup) for the CLI,
login, repository access and environment requirements.

### Continuing after an unsent selection

If the controller acquired a request but definitively deferred before any
provider handoff, its finished execution cannot be reused. Verify that the
request has no transferred job, live execution or uncertain submission.
Keep its request and the original job, start receipt and generation ownership
intact. A missing thread ID alone cannot establish non-delivery.

With explicit authorization for one new attempt and corrected repository
configuration, invoke the normal persisted controller once, using
`auto-coder --force process-issues --repo OWNER/REPO --only https://github.com/OWNER/REPO/issues/NUMBER --retry`.
The public engine entry point is
`AutomationEngine.process_single(repository, "issue", number, explicit_only=True, force=True, retry=True)`.
Each invocation creates a distinct request. Do not invoke both or replay
the finished request. The service binds the new authority to this dispatch
only. Candidate selection and job transfer both check the current adoption,
durable request and active execution. A stale lease prevents transfer.

### Reading the operator result

- `provider_unavailable` means the selector found no eligible backend.
  Check the assignment, repository environment, options and quota.
- `provider_not_started` means the supervised hosted command was refused
  before executable entry. The executor positively recorded no launch and
  no completion, with no process exit or output contradicting that record
  and a matching unobserved Cloud receipt. Check the worker's executable
  installation and supervision prerequisites before authorizing a new retry.
- `provider_unknown` means the worker could not establish the provider
  outcome. This includes a nonzero wrapper exit, timeout, missing or invalid
  lifecycle evidence and a thread start followed by failure. Inspect the
  job and any recorded Cloud thread before authorizing another request.

The last two results identify the job and backend without provider stderr.
A failed command ends this operator invocation. Remote effects can still be
unknown. Only the pre-offer configuration and eligibility checks above allow
another candidate. After handoff the job owns the request, execution and
workspace. Even a confirmed executable launch refusal is terminal for that
request. Constructor exceptions and CLI rejection text alone do not prove
non-delivery. Replaying a request cannot send it again.

Each private job uses its own checkout, `issue-<number>-attempt-<opaque ID>`
branch, execution and result. The shared numeric comment counter and the
synchronous checkout branch do not identify these jobs. Hosted staging uses
the job and execution identity. The finalizer requires the exact branch,
job publication marker and exclusive implementation role. The controller
reserves that role before creating the product work ref with an absent-ref
lease. A competing role leaves a completed result pending. An unexpected
ref requires authenticated recovery. A later result or
ref from attempt zero cannot authorize another job's publication. An operator
can see a provider failure even when the handoff succeeded.

When an ordinary legacy Codex Cloud retry encounters an existing publication
role and no private candidate qualifies, the controller still records the
retry claim. The publication fence defers the exact unchanged claim as
`definitely-not-started` before accounting or submission. Concurrent evidence
keeps an uncertain claim suppressed. The earlier role and delivery remain
intact. This differs from `provider_unavailable` when no backend qualifies.

A legacy-only remote route requires the exclusive role before submission.
Overlapping it safely would require an execution-only remote contract with
an independently addressable task, isolated output ref and a separate
controller grant for publication. Configure a supported supervised backend
to run privately under an existing reservation. Changing generations and
stopped Cloud follow-ups retain their separate admission checks.

For older jobs without an adopted specification and repository pair,
an explicit retry recovers a predecessor local Issue job stranded in
`running` or `paused` after its runner and provider writer process group have
both positively stopped. Recovery occurs after the current Issue admission
gates and durable retry authorization, before acquiring the new execution.
The exact job/incarnation, runner, writer, executor token, and continuation
frontier are compared atomically. A concurrent resume or result checkpoint
prevents replacement. Live or unknown processes, missing continuation evidence,
confirmed output, result artifacts, and publication effects remain protected.

The predecessor is settled with an explicit retry-supersession receipt and a
replaced executor token. Its files, session, task evidence, and historical
generation ownership remain intact; no provider result or successful
implementation is inferred. Only its exact execution is released. Replaying a
crash-interrupted retirement finishes the same receipt before admitting the
request's original new attempt. Ordinary processing and `--force` alone never
perform this retirement. `issue.retry-predecessor-retirement` reports
`superseded` separately from later retry authorization and provider dispatch.

Run `bash scripts/test.sh tests/test_stopped_issue_retry.py` for stopped-runner
recovery, protected live/unknown/result states, concurrent resume, durable
retirement replay, and the mounted dashboard detail projection.

A stopped Cloud follow-up reuses the original lifetime Issue slot even
at capacity. Finishing execution can leave both `admission_pending` and
`admission_established` true. The pending marker retains the hierarchy
for revalidation. The controller checks the established owner incarnation,
generation, settled job and dispatch claim, then atomically checks the
reservation again before starting the successor. An unestablished pending
intake, replacement owner, active execution, PR or provider session blocks
the follow-up. Do not clear either flag manually.
