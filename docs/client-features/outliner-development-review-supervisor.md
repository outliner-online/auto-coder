# Outliner development PR review supervisor

The opt-in `python -m auto_coder.development_review_supervisor` schedules only
open, non-draft PRs against `outliner-online/outliner:main`. It adapts the live
`live-single-pr-supervisor.py` operator script, without changing Beta, Release,
service installation, native review policy or CI handoff implementation (#3175).
This operator contract is for the development scheduler; it creates no owner
requirements or specification adoption authority for any product Issue.

Install the candidate with the project's locked environment (`uv sync --locked
--dev --extra test`) in a dedicated, clean source checkout. Keep a separate clean
Outliner clone with a canonical GitHub origin and a real `.git` directory.
Keep the private state directory outside both checkouts. Select
the absolute environment interpreter, preserving its virtualenv symlink path.
The source revision must be the exact installed candidate commit, and imports
must resolve to that source. This command needs the same existing GitHub auth
and reviewer bot account as native `process-issues`; do not put tokens into the
command, configuration for this scheduler, or receipts. No additional global
GitHub permissions are requested.

In the target clone's existing `.auto-coder/config.toml` (or its existing
repository-specific operator configuration), explicitly disable generated probes:

```toml
[adversarial_validation.verification_probes]
enabled = false
```

The native `AutomationConfig(repo_name=...)` must resolve both disabled probes
and no configuration error. Missing/invalid configuration, enabled defaults,
wrong source, dirty checkouts, root execution, or a missing/unexpected native
`.git/auto-coder.lock` location refuses launch. A workspace under `/tmp` is
currently rejected by the existing native LockManager; select a normal dedicated
operator clone. The scheduler is an operations tool, not a validator or sandbox;
it neither generates probes nor introduces active security testing.

For a new development installation, run under the ordinary non-root operator:

```sh
PYTHONPATH="$SOURCE/src" "$PYTHON" -B -m auto_coder.development_review_supervisor \
  --source "$SOURCE" --revision "$CANDIDATE_SHA" --python "$PYTHON" \
  --workspace "$OUTLINER_CLONE" --state "$PRIVATE_STATE" --fresh-start
```

Use `--only 6127` to pin one validated positive PR number. Add
`--expected-head <40-character SHA>` with `--only` to refuse even initial
discovery of a different head. `--once` runs one
bounded cycle and at most one child. `--interval 150` controls the continuous
cycle interval (15–900 seconds). Each idle cycle makes one list traversal with
native REST pagination, oldest first, filtered to `main`; failures and pagination
beyond 100 pages hold the cycle. Primary discovery selects `CI` workflows with
event `pull_request` and the exact PR head (not push or dispatch results).
Configured native failure selection additionally examines `On-premises Compose`;
its failure cannot be hidden by a green primary. Broad discovery still requires
success. With `--only N`, a completed
`failure` or `timed_out` also admits ordinary native repair. Running, queued,
waiting, unknown, absent and cancelled results remain `required_ci`; this
scheduler does not reinterpret cancellation or infer failures from model output.
These are per-PR holds: an unsettled configured sibling leaves that PR at
`required_ci` without an attempt receipt and scanning continues to unrelated
eligible PRs in the same cycle. Missing or inconsistent target CI evidence also
withholds that PR. Authentication, transport and circuit-breaker failures still
hold the entire scan. Receipt, primary-CI and applicable prior-review fences are
checked before additional configured-workflow reads.
The newest run ID and its latest attempt shadow older results, including a
pending rerun. The selected run is read by ID and the complete selection is read
again; inconsistent identity or state refuses launch. The same run, attempt and
terminal state must survive the post-preflight read immediately before reservation.
An ordinary successful-CI claim rechecks configured siblings after preflight as
well as primary CI. A sibling that became pending, unknown, failed or inconsistent
withholds the claim at `eligibility_changed` and permits scanning the next PR;
it does not turn the ordinary claim into a repair. The native child still owns
the entire ordinary CI gate, including workflows outside the configured pair.
An existing exact-head bot review suppresses successful-CI review scheduling,
but cannot suppress a proven terminal failure on the explicit target. The native CLI
still owns complete CI eligibility and admission. The scheduler rechecks the
current PR, CI and native bot review after local preflight, before reserving work.
It never discovers Issues or infers authority from a linked Issue.

Each child uses exactly native `process-issues --repo outliner-online/outliner
--only https://github.com/outliner-online/outliner/pull/N
--review-without-merge --no-auto-merge --no-auto-merge-dependabot-prs
--skip-main-update --no-force-clean-before-checkout --disable-webhook`, with
private result/log paths. The existing native review gate, auth, lock layers,
adoption, repair ownership and unknown-delivery rules remain authoritative.
Native local CI evidence is placed beside the PR receipts; no CI implementation
is copied into the scheduler. In default mode, subsequent ordinary closure is
not enabled. Review attempts remain one-shot per PR/head, including after
Strong FINDINGS or uncertain delivery. In review-only mode a confirmed CI repair
evaluation has the separate first-review recovery described below.

## Explicit native auto-merge opt-in

The default command above remains review without merge. At an authorized startup,
append `--auto-merge` to opt this development supervisor into ordinary native
auto-merge. For the all-eligible-PR supervisor, retain the existing command's
source, interpreter, workspace, state, HOME and migration arguments, and leave
`--only` absent. Each eligible child then uses the same canonical exact-PR command
above with `--auto-merge` in place of **both** `--review-without-merge` and
`--no-auto-merge`. Auto-merge mode also adds the existing native
`--ignore-dependabot-prs` exclusion: `--no-auto-merge-dependabot-prs` alone allows
ordinary dependency-bot processing and is not a merge prohibition. It retains
`--no-auto-merge-dependabot-prs`, no-force checkout,
skip-main-update and disabled webhook. This is startup permission, not a merge
result, a general Issue worker, a new backend route or a new reviewer role.
Existing ordinary backend restrictions and probe-off preflight still apply.

Native CI, adopted specification, exact-head ordinary review, Strong Audit,
adjudication, policy, protection and durable merge-delivery gates remain the
only merge authority. No approval is inferred from a scheduler receipt, COMMENT,
exit zero or enabled configuration. In auto-merge mode, existing receipt directories and legacy
fences still suppress every same-head attempt. The separate first-review CI
recovery capability is available only in review-only mode; explicit historical
recovery cannot be combined with `--auto-merge`. There is no merge-only continuation
for previously handled heads, no automatic retry of failures/unknown writes,
and no reset or resend of prior repair. In particular, the operator-reported
old #6129 supervisor receipt is uncertain; the independent dot COMMENT does not
establish a latest native reviewer pass. Retain that receipt unchanged.

`attempt.json` and local cycle status record `auto_merge`. After a child returns,
`merge_observed` requires a fresh repository-bound GitHub PR readback showing the
admitted PR number and exact head, `main` base, closed state, `merged=true` and
a full merge commit SHA. An open PR, stale/foreign head, unknown merge state,
missing SHA or unreadable response cannot report a merge. Readback may prove
integration even after a nonzero exit or missing native result; it does not prove
which actor merged, nor replace native product verification. Other outcomes retain
their existing review/repair/uncertain meanings. `outcome.json` retains the observed
`merge_commit_sha`. Auto-merge mode never retries the child.

Rollback is an operator restart using the previous default command without
`--auto-merge`, retaining the same locks and receipt history and allowing any
in-flight child to finish through the existing handoff procedure. Removing the
flag cannot revoke an already-running child's permission or undo a merge.
Staging/installing it alone neither changes a running supervisor nor completes
any PR merge. Installation, restart and live verification are separate operator
steps; no daemon or GitHub write is part of source verification.

## Migration from a previous single-PR supervisor

Do not run the new command during implementation or modify a running daemon.
At an authorized operator handoff, retain the old daemon root, all head folders,
and its `supervisor.lock` inode. Retain the exact prior manual run's `exit` path and recorded head SHA.
Stop the old supervisor through the existing operator procedure, preserving any
in-flight child, then replace `--fresh-start` with:

```sh
--legacy-root "$OLD_DAEMON_ROOT" --legacy-exit "$EXACT_MANUAL_RUN/exit" \
  --legacy-pr "$PREVIOUS_PR" --legacy-head "$MANUAL_RUN_HEAD"
```

Supply both paths and the previous PR number together. The new supervisor must acquire and retain
the old lock as well as the fixed per-repository lock. It waits for the old manual
exit file regardless of exit value, and for any existing native worker to end.
It skips every explicitly supplied `--legacy-head` and any head of the
previous PR whose directory exists in the retained old root (including incomplete
attempts). Keep these arguments on every restart. Do not use `--fresh-start` to
bypass migration history. Nothing reads secrets or rewrites the legacy state.

## Ownership, receipts and recovery

Linux/POSIX on the same host and PID namespace as ordinary workers is required:
`flock` and `/proc` provide the live script's process inventory. An active native
`auto-coder process-issues` or `python -m auto_coder.cli process-issues` refuses
coexistence. Inaccessible process inventory fails closed. Stopping ordinary Beta
intentionally does not stop this standalone scheduler. Native locks remain the
final concurrent-start authority; this scheduler does not install an ordinary
worker exclusion service. Do not start ordinary automation beside it.

The singleton is fixed at
`~/.auto-coder/outliner-development/supervisor.lock`, independent of `--state`.
Keep HOME and the private receipt directory stable across upgrades. Both locks
are inherited by the child so parent termination cannot admit another scheduler
while that child still runs. A different host/PID namespace or operator HOME is
outside this local exclusion contract.

Receipts live at `$PRIVATE_STATE/outliner-online/outliner/PR/HEAD/`.
`attempt.json` is fsynced before launch; merely having that head directory blocks
replaying that attempt, including a crash between mkdir and writing.
An existing bot review for the current exact head also blocks successful-CI launch.
All receipt and migration fences apply equally to failed CI; selecting a failed
attempt never resets accepted or uncertain work. `attempt.json` additionally pins
the CI run ID, attempt and `native_review` or `native_repair` scheduling route.
`outcome.json` reports `native_review_observed` only with exit zero, a fresh
bound native result, an unchanged current head, and an authenticated bot review
on that head. This means an observed review, never merge, repair delivery, or
product success. Missing/malformed results, changed heads, nonzero exit,
transport loss or absent bot review remain `uncertain`. `status.json` and the
rotating supervisor log expose bounded scheduler states; native operator logs
and result files retain native redaction. Child stdout/stderr are discarded.
For failed-CI scheduling, exit zero plus a bound native success/deferred result
and unchanged head reports only `native_repair_evaluated`. It does not assert
review publication, repair acceptance, execution, code publication or CI success.
Read the native result, operator log and durable delivery journals separately.

The existing failed-CI Codex route prioritizes actionable unresolved review
threads before generic CI continuation. A newly delivered, pending, rejected or
unavailable review request stops that evaluation. Only the native receipt-only
waits (`actionable_feedback_already_delivered` and
`unclassified_same_author_reply`) may fall through to CI continuation, without
sending a no-commit checkpoint. The native owner, adoption, allowance, uncertain
delivery and fresh CI authority gates remain authoritative. This scheduler adds
no provider transport and does not override a concrete native refusal.

For an authorized single-target verification, append
`--only 6128 --expected-head 34d297c011a84c3f7173e5fd436b0bf9790ccd1e --once` to the
installation command, retaining the same private state, HOME, migration arguments
and locks. Before launch the operator must confirm the expected open non-draft
head and primary workflow run/attempt; the scheduler then pins its own fresh
observation. Never run broad discovery during that verification or substitute a
new state root to bypass a retained receipt. Root should collect the selected
run/attempt and native failed job/check evidence, both review correction IDs,
`attempt.json`, `outcome.json`, native result/log, and the existing owner's
delivery/refusal receipts. A real accepted delivery still needs separate evidence
of execution, publication, CI and independent review before ordinary merge.

Never delete an uncertain receipt to retry automatically. Inspect the native
review/repair journals and current GitHub state through the ordinary operator
procedure. Keep the old receipt immutable; a new head is a new scheduling key.
`--once` returns 2 for singleton contention, 1 for a held error, and 0 for a
completed observation cycle; zero is not a successful child outcome. Inspect
`status.json` and the exact-head outcome.

## First independent review after native CI recovery

New explicit failed-CI scheduling examines the configured native workflows `CI`
(`.github/workflows/ci.yml`) and `On-premises Compose`
(`.github/workflows/ci-onprem.yml`). It records `failure_baseline` from an actual
current failed workflow, including its native workflow ID, run, attempt and path.
An already-green primary workflow cannot stand in for a failed sibling. Broad
discovery holds configured failures; ordinary native processing still owns the
complete CI gate for every workflow/check, including those outside this pair.

In review-only mode, a retained repair attempt can release only its unstarted
independent review slot. The bound native invocation result must contain controller-produced
`independent_review={repository, number, head, state: "not_started"}` and a
confirmed pre-review repair disposition. Native processing emits this typed fact
on the failed-CI branch before repair, and records `entered` on review entry.
Entry, exit zero, deferred status, absent edits, a repair receipt and action text
are never publication proof or substitutes for this fact. The original repair
files remain immutable. A normal automatic recovery additionally requires a
`native_repair_evaluated` outcome and the recorded typed failed-workflow baseline.

For a historical all-repository receipt lacking that baseline, the operator may
select one bounded observation using all of these flags together:

```sh
--only 6127 --expected-head 63cb5e09985d841c4d366aa358b9b2f11f2fd87c --once \
--recover-workflow .github/workflows/ci-onprem.yml \
--workflow-id <verified-native-workflow-ID> --failed-run 48918899043 --failed-attempt 1
```

This selects the existing ordinary state root, not `legacy-root`. It cannot
override migration fences, missing/contradictory scope, or an uncertain prior
independent review. A historical receipt without the typed `not_started` fact
cannot recover through this mode, even when its prose mentions CI failure and
accepted repair. Do not manufacture that fact or rewrite the old receipt.
The supplied v1 #6127 historical evidence lacks it, so that receipt remains
blocked on the evidence supplied here. Native/ledger absence alone cannot prove
an arbitrary uncertain invocation never sent a review.

Fresh REST reads must validate the original failed run's exact immutable attempt,
repository, head, PR association, configured path and native workflow resource.
The current open non-draft PR must retain its head, and the latest selection for
that SAME workflow must have a newer run/attempt and completed success. Exact-run
and repeated-list reads must agree, including after preflight. Missing or stale
identity, unknown setup, pending reruns, an existing exact-head bot review, or
known/started/uncertain same-head attempt, audit, deferred-publication or retained
decision records hold recovery. Unfinished legacy reviewer output also holds,
without recovering its owner or retiring its output. An audit outage or truncated
history also holds.
Native CI and the entire ordinary CI gate are read again before review invocation
and before publication; another green workflow cannot authorize recovery.

Before launch the scheduler fsyncs `HEAD/recovered-review/attempt.json`, binding
the original failed workflow, observed success and digest of the three unchanged
historical files, then passes
`--review-after-ci-recovery HEAD:WORKFLOW_ID:FAILED_RUN:FAILED_ATTEMPT:PATH` to the
existing scoped CLI together with `--review-recovery-receipt <reserved attempt.json>`.
The CLI verifies that reservation and original proof at admission and both effect
boundaries. A baseline alone cannot bypass historical uncertainty; changed history,
missing reservation or a different success identity holds. That capability requires `--review-without-merge` and
`--no-auto-merge`. The native attempt store atomically admits only its first
attempt. Ordinary admission, ownership, specification, speculation, conflict,
closure and review-thread gates remain authoritative. Addressed/claimed threads
may reach independent review under those ordinary gates; blocking unresolved
threads cannot initiate repair here. CI/conflict repair, CI reruns, deployment
approval, adjudication effects and corrective handoffs are prohibited.

Publication uses the ordinary publisher and journals. Only a bound native result,
zero exit, unchanged head and authenticated native exact-head review establish
`native_review_observed`; its native state must be submitted and have a submission
timestamp. A pending or incomplete native review blocks admission but is not
publication proof. Every recovery launch, including unknown publication,
crash or refusal, spends the separate reservation across restarts and duplicate
or reordered notifications. A refused child does not promise a later automatic
retry. Original receipts and migration fences remain unchanged.

This does not retry Compose setup or consume `outliner.compose-ci/v1` stage JSON
as retry authority. It is separate from #3153 local verification environment
recovery, #2275 legacy Jules waiting, #3181 reviewer-requested repeat review and
#3179 confirmed CI-failure repair. Source changes in Auto-Coder do not authorize
another product review. Offline proof is in `tests/test_ci_recovered_review.py`,
which joins this scheduler to the actual public CLI using fake native evidence.
Exact live proof for Outliner #6127 at
`63cb5e09985d841c4d366aa358b9b2f11f2fd87c` can wait for natural, independently
verified normal **Compose** success newer than run `48918899043` attempt `1`, plus
provable independent-review absence and the entire ordinary CI gate. Primary `CI`
run `48918899262` attempt `1` was already successful; its replay cannot recover
this case. The failed
Chromium OS-dependency preparation (job `150452810074`, exit 100, tests unstarted)
and PR #6137's stage diagnostics alone do not authorize recovery. Operator
publication/handoff and live verification remain separate from workspace tests.

Offline verification through this entry point uses fake GitHub and process
boundaries with real receipt files and locks:

```sh
bash scripts/test.sh --ci-tests-only tests/test_development_review_supervisor.py -q
```

`tests/test_development_review_supervisor_fairness.py` drives production
`GitHub.failed_ci` and the real scan against fixture-native REST results for two
PRs. It verifies unsettled/missing/stale siblings and preflight changes withhold
only their target, genuine repository-wide errors hold the scan, and the next
eligible PR is scheduled once. The fixture does not replace CI selection with
the simplified `FakeGitHub.failed_ci` helper.

No live GitHub review, daemon migration, provider call, deployment or CI handoff
is established by that test. Scheduler status stays local; actual reviews and
repair/refusal still emit the existing native dashboard events described in
[dashboard observability](../dashboard-observability.md).
