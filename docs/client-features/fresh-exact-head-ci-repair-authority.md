# Fresh exact-head CI repair authority

Every Codex Cloud continuation and Jules feedback request triggered by CI is
admitted again at its actual provider-mutation boundary. The admission bypasses
cached PR metadata, requires the PR to remain open at the proposed head, and
uses one complete production checks-and-workflows observation whose selected
facts are settled and include a current terminal failure. Explicitly older
workflow attempts, empty or unavailable reads, pending or unknown facts, healed
CI, and changed or closed pull requests cannot start repair.

The final observation and first outbound effect share the process-local CI
authority barrier. A webhook invalidation accepted before that effect fences the
observation, while a request that already crossed the boundary is reported as a
historical delivery. Refusals are retryable/deferred and do not publish a
fix-requested receipt. Each later initiation, including resumed work, performs a
new strict read rather than inheriting an earlier failure or persisted intent.

Native `cancelled` conclusions normally remain settled interruptions. A
completed GitHub Actions job can instead carry GitHub's exact failure annotation
`The job has exceeded the maximum execution time of 30m0s` while its native
conclusion is still `cancelled`. The final repair admission recognizes this
positive deadline evidence, including equivalent positive hour/minute/second
limits, only after joining the check to the current normal PR workflow run,
attempt, exact head and native job. It rereads current PR and workflow identity
at the end; a newer same-head run, changed attempt, closed PR or changed head
refuses the entire admission even when the original snapshot also had another
failure. The original observation's webhook fence covers these additional reads.

Generic cancellation messages, elapsed time, arbitrary test output and missing
or incomplete annotations cannot establish a deadline failure. Optional
annotation outages leave independent native failures eligible. Annotation reads
are bounded to 1,000 entries per candidate check. The native `cancelled`
conclusion remains unchanged for merge gates; only the proven timeout check
becomes repair evidence. Selective cancellation recovery still runs first when
configured, so its one-time retry is retained, and a repeated proven timeout can
reach ordinary code repair after that logical retry is spent.

For explicitly configured cancellation-recovery workflows, the final
admission also reads complete native job evidence for the effective run attempt.
It resolves configured aggregate gates to exact native check IDs and excludes
interruption-derived aggregate failures. An independently failed or timed-out
non-aggregate job still admits normal repair alongside cancelled roots. Unknown
job/check identity, active execution, or changed attempt evidence defers repair.
Native job reads use complete 10-record pages to avoid maximum-page response
timeouts. Unavailable inventory retains its safe failure reason; only a successful
complete read can establish that a configured workflow disappeared.
The repair annotation preserves every native conclusion, so an interrupted or
failed aggregate remains red for merge eligibility. The original observation's
invalidation barrier still fences the joined evidence at the first effect.

## Codex continuation identity and diagnostics

A Codex CI continuation uses one durable logical request identity derived from
API origin, repository, PR number, exact head, and the sorted unique admitted
native failure identities. A new failed workflow attempt or check identity at the
same head can therefore deliver a new correction request. Equivalent evidence
keeps the same identity across process restarts, reordered facts, renamed checks,
and fresh observation cycles. Presentation changes and diagnostic text do not
create new work.

The existing native follow-up journal and owner accounting remain authoritative.
No receipt is cleared or backfilled: older generic deliveries do not prove receipt
of the new evidence, while indeterminate wildcard work still blocks overlapping
requests. The continuation cooldown, current owner, stopped-PR authorization,
repair allowance and final CI admission remain in effect. Confirming delivery may
reuse an accepted receipt; it never establishes a new provider execution, code
change, passing CI, or merge readiness.

The prompt renders only the final admitted snapshot, not the caller's older
`failed_checks` or retained diagnostic observations. It includes native failure
identities and up to 64 current failed, timed-out or cancelled diagnostic facts,
with display names and workflow paths limited to 256 characters and an explicit
omission count. The complete admitted failure set determines identity even when
diagnostic rows are omitted. Ordinary cancelled and repair-exempt facts remain diagnostic context. A
positively established cancelled-job timeout includes its GitHub deadline reason,
run, attempt and native job in feedback and contributes its exact check identity
to repair authority. Updating only cancelled context does
not create a new request when the admitted failure set is unchanged.

The provider is asked to inspect exact runs, attempts and jobs, compare prior
investigation, distinguish independent defects from dependent aggregate and
intentional negative-control results, and make only supported in-scope
corrections. Repeated timeouts or unavailable artifacts do not establish an
infrastructure cause. Reproduced failures call for bounded diagnosis of the
producer and its evidence path, rather than another turn consisting only of
reruns and polling. An unresolved blocker must identify the concrete evidence,
missing capability or decision, previous attempts and necessary next action.

`tests/test_ci_repair_feedback.py` crosses the production CI observer, authority,
continuation client, native durable journal and accounting with controlled remote
transports. It verifies same-head new failures, stable replay, stale-input
exclusion, cancellation-only refusal, unresolved ownership, and the mounted
dashboard projection. Run `bash scripts/test.sh --ci-tests-only
 tests/test_ci_repair_feedback.py tests/test_codex_cloud_pr_ci_flow.py`.

`tests/test_ci_cancelled_timeout_evidence.py` exercises the production admission
with exact timeout annotations, ordinary cancellations, missing evidence,
current-identity races and webhook invalidation. The native Codex continuation
regression in `tests/test_ci_repair_feedback.py` verifies that this evidence
reaches the provider and durable request journal without changing the native
merge conclusion.
