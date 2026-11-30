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

Native `cancelled` conclusions are settled interruptions, never code-repair
triggers. For explicitly configured cancellation-recovery workflows, the final
admission also reads complete native job evidence for the effective run attempt.
It resolves configured aggregate gates to exact native check IDs and excludes
interruption-derived aggregate failures. An independently failed or timed-out
non-aggregate job still admits normal repair alongside cancelled roots. Unknown
job/check identity, active execution, or changed attempt evidence defers repair.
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
diagnostic rows are omitted. Cancelled and repair-exempt facts remain diagnostic
context, never independent repair authority. Updating only cancelled context does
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
