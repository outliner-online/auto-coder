# Selective recovery of cancelled PR CI jobs

Auto-Coder can recover native GitHub Actions `cancelled` test jobs once for each
repository, PR, exact head, workflow run and configured logical job. Manual
cancellation, runner interruption and an unavailable cause have the same
eligibility. A failed or timed-out job does not become a cancellation candidate.

## Explicit workflow configuration

Recovery is disabled unless normal PR test workflows and their exact, unique
native job names are configured. Use the existing repository-scoped `config.toml`
overrides only for a compatible workflow with stable roots and pure aggregate
reducers. The following is an illustrative configuration for such a workflow;
its repository, path and job names are placeholders:

```toml
[[repository."owner/example".ci_cancellation_recovery.workflows]]
workflow_path = ".github/workflows/example-pr-tests.yml"
root_job_names = ["Quality", "Tests (1/2)", "Tests (2/2)"]
aggregate_job_names = ["Required tests"]
multi_root_verified = false
```

The canonical source workflow,
`.github/workflows/test-source-for-runtime.yml`, has no supported automatic
selective recovery configuration. Its shard count is dynamic and its aggregate
independently verifies source evidence and combines coverage. Keep this controller
disabled for that workflow. An operator can [recover failed source jobs in the
original run](tested-source-references.md#recover-a-failed-required-source-check)
under the sealed plan, or rerun all jobs for a fresh generation. Publishing new
tested-source evidence still requires one successful main-push attempt.

A root entry declares a normal test or quality job eligible for selective
recovery. Aggregate entries declare pure required-status reducers of those roots;
they must not contain independent tests or deployment work. Exact job names,
including matrix dimensions, must remain unique across the workflow. Renamed or
ambiguous jobs require configuration correction; names are never substituted for
missing native run/attempt/job identities. Duplicate paths, duplicate names,
root/aggregate overlaps and malformed configuration are rejected.

`multi_root_verified` defaults to `false`. Keep it false until the bounded
non-production fixture establishes both selective root reruns and the final
required aggregate without reexecuting the unrelated successful shard. The
[committed fixture evidence](../ci-cancellation-fixture-evidence.md) records the
successful GitHub control for this implementation. The example does not change
any running worker's configuration or enable a production repository by itself.
Manual dispatch, push, deployment and ambiguously associated executions do not
qualify as normal PR runs.

## Notification and reconciliation path

The existing webhook ingress persists `workflow_job` run/attempt/job identity and
native conclusion, including `completed` / `cancelled` candidates, in the same
transaction as its durable CI invalidation. Deliveries may repeat or arrive out
of order; they remain wake signals, never permission to write. The runtime verifies
that both completed workflow-job and workflow-run events have actually reached
that repository's ingress before enabling recovery. A configured repository
without this evidence reports `webhook_delivery_unverified`.

The normal PR evaluator consumes the same durable CI watch. Missing individual
notifications use its existing bounded 300-second reconciliation deadline; there
is no additional open-PR scanner or per-PR polling loop. A failed workflow can
contain cancelled jobs, so recovery examines the complete exact-attempt native
job inventory rather than guessing from the overall workflow conclusion. All
reads and the selective POST use the existing repository credential and shared
GitHub request governor. Managed controller clients acquire renewable,
repository-bound Actions/PR read authority for observations and Actions write
authority for the selective POST. They never reconstruct a personal-token client
from the managed client's empty legacy token. Final POST admission remains
nonblocking: a governor refusal or a typed pre-send controller credential failure
releases the unsent claim for a fresh later evaluation; an ambiguous transport
effect remains suppressing. Cooldown/admission refusal defers an unsent operation
without switching credentials.

## Claims and current identity

The controller verifies an open, unchanged PR head, one unambiguous PR
association, the latest effective normal workflow run and its exact current
terminal attempt. It reads every job page and repeats current-identity validation
at the effect boundary. Obsolete heads, superseded attempts, active execution,
missing identity and ambiguous selectivity defer recovery.

The controller examines all current-head attempts in each configured workflow.
After job pagination and write credential selection it also reads the workflow's
PR runs on the source branch, including prior revisions. A lower-numbered run
can have a newly queued or active attempt in the same PR concurrency group.
Such a run defers that workflow even if the highest run number is terminal.
The branch filter narrows the read. Native PR associations establish identity,
so a different PR using the same branch name or commit remains independent.
Unknown associations, unknown execution states and incomplete history cannot
authorize a send. A configured workflow with a competing attempt leaves other
workflows eligible for their own checks. Push and manual dispatch history remain
independent.

The final branch catalog uses 100-run pages, a consistent native count and
unique run IDs within GitHub's 1,000-result search limit. The selected run
detail must still agree. A fresh open-PR read checks the repository, head,
source branch and pause label as the last remote operation. The transport
checks for intervening CI invalidation after nonblocking write admission.
These checks apply to App and personal credentials and to
[reviewer-requested repetitions](reviewer-requested-ci-repetitions.md).
GitHub's single-job rerun endpoint cannot condition a POST on an expected PR
head or on the absence of competing attempts. A remote change after the last
applicable read can still race the POST. The ordinary CI watch and native
readback remain responsible for reconciling results.

Native job inventories use 10 records per page because full job records include
steps and larger pages can exceed the server's response deadline. Every page is still required: the total must stay consistent,
IDs must be unique, and every job must match the admitted run, attempt and head.
Workflow-run listings keep their existing 100-record pages. A partial inventory
or read failure remains unavailable; it never becomes an empty successful result.
Final repair admission preserves the safe native-read failure reason instead of
misreporting an unavailable inventory as a disappeared configured workflow.

`CancellationRecoveryStore` retains a SQLite atomic claim before the selective
`POST /repos/{owner}/{repo}/actions/jobs/{job_id}/rerun`. It serializes possible
effects for the same run across controller processes, and keeps a logical job's
one-time claim across attempts and restart. The default database is
`~/.auto-coder/ci-cancellation-recovery.sqlite3`; deployments may set
`AUTO_CODER_CI_RECOVERY_DB` to their persistent storage location. Accepted and
ambiguous requests remain suppressing. A definitive rejection is recorded and
is not retried against an obsolete identity. Only a proven unsent operation can
release its claim for a later fresh evaluation. Store failures prevent a POST.

Each evaluation sends at most one selective request. Subsequent notifications
or the retained watch reobserve GitHub before considering another root. GitHub
can give *retained* jobs new native IDs and attempt numbers while preserving
original execution timestamps. Consequently, a newer ID/attempt alone cannot
settle a prior ambiguous effect: the claimed root must show a new terminal
execution before another root is sent. Successful unrelated shards are never
explicitly rerun; GitHub owns the selected root's necessary dependents. There is
no whole-workflow fallback.

## CI, repair and dashboard semantics

A rerun request or acceptance is not CI success. The ordinary native required,
aggregate, review, deployment and merge gates remain responsible for eventual
success. Failed, active and unknown results remain non-success.

Cancellation itself does not authorize code repair. A positive GitHub
maximum-execution-time annotation joined to the current native job is handled
by the [exact-head repair authority](fresh-exact-head-ci-repair-authority.md):
GitHub can report this job deadline as native `cancelled`. The configured
one-time selective retry still runs first, and a repeated proven deadline can
then reach repair; the native cancelled result remains non-success for merging. For configured workflows,
fresh native evidence separates interrupted roots and their pure aggregate gates
from independently failed tests. An independent failure still reaches the normal
exact-head repair authority, including durable local-job restart, Jules and Codex
Cloud routes. An unrelated optional cancellation cannot exempt an independently
failed aggregate. The immutable observation keeps every native conclusion for
merge decisions; `repair_trigger` changes only repair admission.

The `pr.ci-cancellation-recovery` trace exposes status, safe reason, run, attempt,
job, logical name and durable claim identity. Acceptance is an `accepted_handoff`;
uncertainty and refusal are `deferred`. `ci_success=false` prevents the diagnostic
from representing a passing test or completed merge. Credentials, transport
errors and signed URLs are excluded from recovery diagnostics. The existing
dashboard detail renderer displays the stage and evidence.

## Regression commands

```sh
CI=true INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only \
  tests/test_ci_cancellation_recovery.py \
  tests/test_ci_cancellation_credentials.py \
  tests/test_ci_cancelled_timeout_evidence.py \
  tests/test_ci_cancellation_repair_authority.py \
  tests/test_ci_cancellation_integration.py \
  tests/test_ci_repair_authority.py \
  tests/test_ci_webhook_intake.py
```

These tests enter the production recovery, repair and PR handler boundaries with
controlled native REST responses, real SQLite persistence, HTTP webhook ingress
and the dashboard detail projection. The separate GitHub fixture supplies the
non-mocked external proof of selective rerun behavior.
