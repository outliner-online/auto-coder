# Tested source references

A successful push-triggered `Test Source for Runtime` run on `main` with
all required work performed in one attempt can publish one immutable
annotated tag named `auto-coder-tested-<full-source-SHA>`.
This workflow is independent of Docker image publication and incorporates the
quality, CLI smoke and coverage responsibilities of the retired `PR Tests`
workflow. It uses Python 3.12 and the locked `uv.lock` input, checks repository
hygiene, Black and isort without rewriting, runs Flake8 and package-wide mypy,
checks `auto-coder --help`, launches real headless Chromium, and executes the
complete pytest selection excluding only `opencode_live`.

All jobs in a pull-request run check out and validate GitHub's simulated merge
commit, `github.sha`. There is no separate PR-head test execution. Main pushes
validate the pushed commit; manual runs validate the selected event revision.
PR and manual runs provide validation evidence only and cannot publish a
tested-source reference. Publication remains restricted to successful push
runs on `main`.

The tag annotation is bounded canonical JSON with schema version, repository,
full source SHA, distribution version, lock hash, Python version, originating
workflow ID/run/attempt/path, the fixed `source-required-v1` profile, and the
successful result. A tag alone is not eligibility evidence: consumers must also
read the tag object and direct commit and verify the recorded Actions run and
both required jobs are completed successfully for that exact attempt and SHA.

When GitHub transfers a repository, historical annotations retain their original
repository identity. Uncached Git-data reads can follow one HTTP 301 from the
configured API to its numeric repository-ID route, with the same API origin,
request path suffix and query. Each send still uses the shared request boundary.
The move does not rewrite the configured repository, annotation, source identity
or recorded Actions run/attempt, and their exact readback checks remain required.
Missing or incompatible locations and further redirects remain unavailable;
Git-data mutations never follow this read-only transfer path. This permits
reading preserved historical proof after an owner transfer without relabeling
that proof or granting publication authority.

Only the completion-triggered publication workflow has `contents: write`; test
jobs have read-only contents permission. The fixed workflow repository, CLI
destination, and checked-out GitHub `origin` must all identify the same
repository before a Git-data client is created. Publication is create-only.
Existing same-SHA tags are reused only after strict tag, annotation, commit, run,
and job readback. Conflicting data is never overwritten. If a create response is
lost, only exact readback can establish success; absent or unavailable evidence
remains uncertain.

After a 201 ref creation response, the publisher reads the exact ref immediately.
Only a 404 on that ref permits another read, after one second and then two
seconds if still missing. Each wait is logged. No write or source qualification
is repeated during these checks. A visible ref must point to the created tag
object with the exact record and direct commit, followed by recorded run and
job verification. Conflicts and other read errors stop confirmation immediately.
Three missing reads leave publication uncertain.

To investigate a conflict or unavailable result, inspect the recorded Actions
run and attempt, both required job conclusions, `git/ref/tags/<name>`, and its
`git/tags/<object-id>` object through the GitHub API. Do not delete or force-move
the ref. Credentials and API response bodies are not placed in annotations or
logs. The legacy `Publish Beta` workflow is manual-only on `main`: wait for
`Publish Tested Source` to publish the proof for the selected commit before
dispatching it. It refuses missing or mismatched source evidence and checks
installed image version and source provenance before pushing, without rerunning
the complete source suite. The legacy image publication path and historical registry tags
remain available for bootstrap and operator use. Each complete source shard
prepares the locked Python-only management fixture before its assigned tests;
this is not an OpenCode live-runtime preparation or image publication.
The fixture is exported only after immutable Docker ID and installed source/version
readback match the clean checkout. Missing Docker, failed build or mismatched
provenance blocks the gate rather than skipping its readonly-bind test.
The Supervisor fresh-host workflow independently verifies the image built
from its checkout, passes the inspected immutable ID to the retained-startup
consumer through the privileged `sudo env` boundary, and refuses a stale tag.
Manual execution using the historical tag similarly resolves that local tag to
its immutable ID and verifies installed checkout/version before any assertion
container starts. A tag alone cannot authorize the target test.
The retained-startup consumer re-inspects the exact immutable Docker ID
exported by the preparer and checks installed source revision/distribution
version against the checked-out source before executing its real Docker mount
and lock tests. The consumer forbids registry pulling (`--pull never`);
missing, removed, mutable or wrong-source images fail before any success
evidence can be emitted. The real-container regression also exercises the
nonempty-WAL and writable-journal refusal cases. An isolated deliberate
mutation removing the read-only mount guard makes this same real oracle reject
the resulting false-success, without altering the required workflow selection.
Fixture source SHA, immutable image ID and version are logged in the existing
preparation/test steps, while the complete-source shard receipt and normal
Actions/pytest logs record the actual selected and executed node outcomes.
A passing fixture check alone does not prove unrelated CI or worker health.
When the consumer refuses a dirty working tree, the error includes a bounded
read-only porcelain Git status excerpt to identify modified or untracked paths.
The excerpt is diagnostic only: the checkout remains rejected, and no image or
retained-startup assertion runs on a dirty source.
The complete-source Chromium installation and fresh-host downloaded plan
are located under the runner's temporary directory, not inside the source
worktree, so their generated files cannot falsely dirty the checkout.

Nonfatal scheduled pytest diagnostics use an owned Python thread and the synchronous
all-thread faulthandler API while holding the GIL. This avoids the demonstrated
native watchdog race with freed code metadata on the supported Python runtime.
The unified Source workflow retains its 60-second interval, nonfatal dump
behavior, complete selection, assertions, retries and hard deadlines. Native
fatal-signal handling and the original pytest descriptor/handler restoration
remain enabled.

Each timer owns a duplicate output descriptor and is cancelled and joined before
completion, interactive exceptions or debugger entry can release it. Diagnostic
errors fail visibly. Explicit disabled/default-zero settings remain unchanged.
A Python thread can be delayed while native code holds the GIL; absence of a
timely dump never proves a pass, and the existing test/CI hard failure deadlines
still apply. Diagnostic output is neither Source qualification nor runtime
recovery proof. The actual main Source/publication runs and installed worker
verification remain separate requirements.

The configured `faulthandler_exit_on_timeout=true` path delegates to pytest's
original native timeout protocol, including prompt exit while native code holds
the GIL. Only nonfatal scheduled dumps use the Python-owned timer; this change
does not replace a hard deadline with a GIL-dependent Python thread. A real
`ctypes.PyDLL` regression holds the GIL past the deadline and checks that the
process exits before the native call completes.

## Current time-budgeted complete-source partition

The complete `not opencode_live` selection is collected on the actual source
checkout by `scripts/plan_ci_shards.py`, producing one immutable
`ci-shard-plan-v1` with ordered inventory, fingerprint, semantic digest,
disjoint contiguous assignments, a 300-second estimated work budget and at
most twenty-eight nonempty shards. There is no workflow-level `max-parallel` cap;
GitHub schedules all planned shards subject to available runner capacity and
account limits. The planner's partition bound is not a scheduling throttle.
In `Test Source for Runtime`, a new main push requests cancellation of the
previous active main push. Each retained run must qualify its own SHA.
Deployment and channel mutation locks remain unchanged. New and parameterized nodes
receive labeled positive fallback estimates and cannot disappear; even an
indivisible 820-second case is not killed or skipped. Planning and execution
retain Python 3.12, locked test dependencies and required browser/fixture
inputs. Every shard prepares the verified Python-only management fixture,
installs and launches real headless Chromium, and retains native diagnostics.
The separate source-quality job runs repository hygiene, all four
Black/isort/Flake8/mypy commands and the CLI smoke check on the same event
checkout as planning, shards and aggregation.

The source context binds the actual checkout SHA to `origin.event_sha` and
records `origin.event_name` and `origin.run_head_sha`. On PR events,
`event_sha` is the tested simulated merge commit, while `run_head_sha` is the
PR branch head reported by the native Actions run. The current-attempt verifier
checks the native run's event and head against those separate origin fields;
it never treats the branch head as the tested merge commit. Push and manual
runs require checkout, event and run-head SHA to match. Native receipt creation
also checks the producing job's `GITHUB_SHA` and `GITHUB_EVENT_NAME`. Current
source qualification requires all these bindings; historical publication
readback retains its original recorded proof rules.

Collection and execution both use the explicit arguments
`-m 'not opencode_live' --cov=src/auto_coder --cov-report=`, and the context
records the same exact arguments. Coverage instrumentation therefore belongs
to the validated configuration fingerprint. It is not injected through
`PYTEST_ADDOPTS` into nested pytest invocations. Coverage databases are written
outside the worktree under each job's temporary directory, alongside the
shard's receipt and diagnostics; the collection-only database is not a test
coverage result.

### Recover a failed required source check

1. Open the original **Test Source for Runtime** run in Actions. Choose
   **Re-run failed jobs**. This is an operator action. There is no automatic
   retry. GitHub schedules the failed matrix jobs and their dependent
   aggregate. It retains successful jobs, including quality and planning when
   they passed. Every rerun shard executes its full original assignment,
   including previously passing tests in that shard.
2. Read the **Complete source tests with Chromium** summary. It distinguishes
   the planning attempt, the evaluating attempt and each shard's actual
   producing attempt, job ID and artifact ID. For example, if only B fails
   among A, B and C, attempt 2 can qualify A from 1, B from 2 and C from 1.
   The required coverage artifact `source-coverage-<run>-<attempt>` contains
   `qualification.json` with the run, tested SHA, workflow, plan and inventory
   digests, native conclusions, invocation IDs and exact artifact digests.
3. If evidence is unavailable, expired, ambiguous or incompatible, use
   **Re-run all jobs**. This creates a fresh plan generation with its own
   complete inventory and mandatory work. Use this path after rollback,
   for a run using the old producer, or if a cancelled, skipped, incomplete
   or receipt-less shard was not rerun. A run that predates this workflow
   cannot adopt selective recovery. A different run always starts over.
4. For **new tested-source publication**, use one full successful main-push
   attempt. A required check recovered across attempts can satisfy its CI
   check but cannot publish a ref. On the original main push, choose
   **Re-run all jobs** and wait for **Publish Tested Source**. A PR or manual
   run cannot substitute for a main push.

### Source execution evidence

The planner seals the ordered, disjoint assignment and complete inventory
before the matrix starts. Its outputs retain the planning attempt, native
upload artifact ID and SHA-256 of the entire ZIP, including origin fields.
Shards fetch by ID, verify the digest and require the actual clean
`github.sha` checkout, repository ID, workflow ref and revision, tracked
harness, selector, lock, profile and event bindings. Changing a duration
profile cannot rebalance a retained plan. A newly executed planner starts a
new generation even if the assignment happens to be identical.

GitHub can report a run as queued while some matrix jobs have already
started. A running shard can still read the verified plan for that exact
attempt or its retained planner. A queued run cannot qualify the aggregate.
Qualification requires an in-progress run and its active aggregate check.

The native `source-ci-shard-receipt-v2` includes collected, assigned,
selected and executed nodes in order, setup/call/teardown outcomes, exit
status, invocation and check-run identity, times and coverage digest. Native
skips and xfails retain their original meaning. Before executing tests, each
shard records its Ubuntu version and runner image, CPU architecture, kernel,
Python and uv versions, installed distributions, launched headless Chromium
version and verified management fixture configuration. The fixture's
installed package set and interpreter are compared across executions.
The physical runner and immutable image ID are recorded for provenance.
Individual host names, temporary paths and invocation timestamps do not
have to match across attempts. The assigned tests determine each shard's probe
profile. Input and ownership shards record the installed bubblewrap version.
Ownership shards also record the systemd version. The aggregator checks
this profile against the original assignment before accepting a result.

The aggregate requires successful quality, plan and matrix dependencies.
It reads each attempt's complete native job inventory and the run's paginated
artifact inventory with read-only Actions permission. GitHub can return a
retained job with a new API ID. Its original execution timestamps, runner,
steps and result must match the preceding actual execution. A later actual
failure, cancellation, skip, unfinished job or incomplete upload blocks
qualification even when a prior PASS exists.

During aggregate verification and the final check after coverage upload, an
empty artifact page before the advertised total or a change in the total
between pages can trigger a fresh read. For each history check the aggregate
waits one second before the first retry and two seconds before the last.
It logs the count discrepancy, discards the partial inventory and rereads the
same run, attempts and jobs before listing artifacts again from page one.
These uncached reads never rerun a job or combine results from different
listings. Persistent inconsistency, unavailable reads, malformed pages,
duplicate IDs and missing required uploads still block qualification.
The final check must match the previously verified history and qualification
digest. Job pagination and tested-source publication have no such retry.

For each shard the aggregate requires the latest successful actual job and
its complete receipt. It authenticates the producer through native check
identity, mandatory steps and upload outputs. It verifies the actual ZIP
bytes and pre-test observation digest, comparing material conditions for
that specific shard with the original execution. A legacy receipt cannot
bootstrap recovery. Native history is rechecked during adjudication and
after the required coverage upload. The current bounds are ten attempts per
generation, 100 jobs per attempt, 2,000 artifacts in the run, 64 MiB per
archive and 512 MiB of selected shard archives. Exceeding a bound requires
a complete retry or a fresh run.

The coverage combiner reads the nonempty database from each exact producing
artifact and verifies its receipt digest. It uploads the combined database,
HTML, XML and text summary with the qualification record. Missing, stale or
invalid coverage, report failure or failed required upload blocks success.
There is no coverage-percentage threshold.

The publisher independently verifies a successful main push and every native
quality, planning, shard and aggregate job in that attempt, including the
aggregate's final same-attempt proof step. It rejects aliases and checks again
before exposing a new ref. Historical eligible unsharded and fixed-four-shard
annotations still use their original recorded job requirements, schema,
workflow ID, SHA, lock and version. The separate legacy maintenance workflow,
Beta and OCI routes, merge authority and branch protection are unchanged.

The workflow optionally restores a profile-scoped native timing snapshot from
immutable Actions cache, generates explicit per-shard JSONL batch manifests,
and saves new cache/artifacts under unique run/attempt names without tracked
file writes. The new snapshot is generated in a separate immutable output
directory, then staged into the exact `source-history` path consumed by the
planner and both cache restores before the cache save. Restore and save share
the same cache path/version and exact per-run/attempt key; a failed optional
update or staging step cannot publish an unchanged restored profile as a new
snapshot. Failed history restore, update or upload is diagnostic; missing
mandatory plan or receipt always fails. A `source-ci-metrics-v1` artifact
distinguishes queue, setup, test-step shard critical path, total runner work,
and end-to-end required-check latency (only when finished). Missing metrics
are unavailable. Rows identify the producing attempts. Current runner-work
totals and new timing batches exclude retained jobs. It reconstructs
the previous four-way `duration_based_chunks` assignments for the **same new
inventory**, using the old checked-in duration snapshot, and compares them
using the newly observed native test phases. This counterfactual excludes
queue/setup and is not a separately measured old CI run. Ten minutes is an
observational target, not a test timeout or guarantee; a complete real-source
Actions execution is required before claiming an actual speedup.

### Controlled failed-only recovery measurement

Run `bash scripts/test.sh --ci-tests-only -s -q
tests/test_source_ci_recovery.py` to repeat the comparison. The test creates
a clean six-node checkout and uses real pytest collection, the source planner,
the receipt plugin, the required aggregate commands and coverage reports.
On attempt 1 the first node in the middle two-node shard fails. Two
independent retries start from that same failed state on the same local
runner. The selective retry executes both middle nodes and records producers
`[1, 2, 1]`. The complete retry plans again and executes all six nodes,
recording `[2, 2, 2]`. Both qualify the same inventory.

One local measurement on 2026-12-20 yielded the following seconds from
starting recovery after the failed check to the green aggregate. Jobs run
serially in this experiment, so elapsed time also measures total runner work.

| Retry | Queue | Planning | Shard setup | Native tests | Aggregate and coverage | Elapsed | Runner work |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Failed jobs | 0 | <0.001 | 0.126 | 1.363 | 1.035 | 2.525 | 2.525 |
| All jobs | 0 | 3.939 | 0.463 | 4.804 | 0.943 | 10.153 | 10.153 |

The local harness supplies controlled Actions responses, job timelines,
artifact storage, quality status and hosted environment observations. Setup
includes plan verification and recording observations. Queueing, operator
delay, hosted installations, real network uploads and parallel matrix
scheduling are outside this comparison. These numbers describe the local
regression and do not predict hosted CI latency.

The eighteen-shard ceiling responds to hosted runs where independent pytest
work, rather than setup, was the critical path. In the qualifying run
`45722351320` attempt 1, the slowest shard spent 639 seconds in the test-command
step, compared with 17 seconds preparing the management fixture and 11 seconds
installing Chromium; its complete job took 687 seconds after a three-second
queue. The test-command measurement includes harness and retry time, so it is
not presented as native pytest phase timing, and the run supplied no separate
retry-duration measurement. The former twelve-shard ceiling forced the planner
to raise its effective grouping capacity above the former 420-second target.
Allowing up to eighteen assignments and using the current 300-second target
rebalance independent work when the measured inventory permits it, without
changing selection, retries, failure propagation, prerequisites, receipts, or
the aggregate check. Queue capacity and duplicated per-shard setup still affect
hosted end-to-end latency and remain visible in the current-attempt metrics.

### Hosted comparison for the 300-second source target

The first fully successful hosted attempt using the 300-second source target was
[run `48342478537` attempt 1](https://github.com/outliner-online/auto-coder/actions/runs/48342478537).
The closest successful 420-second-policy baseline was the immediately preceding
`main` source run, [run `48294282514` attempt 1](https://github.com/outliner-online/auto-coder/actions/runs/48294282514).
The values below come from the immutable plan, native Actions job records, and
`source-ci-metrics-v1` artifact for each complete family. Job duration excludes
queue time; required-family elapsed time is measured from Actions run creation
through completion of `Complete source tests with Chromium`.

| Observation | Before: 420 s (`48294282514`) | After: 300 s (`48342478537`) |
| --- | ---: | ---: |
| Event / tested source | `push` / `6fba35e` | `pull_request` / merge `b4c53131` (head `da5d4e3`) |
| Selected nodes / planned shards | 16,760 / 17 | 16,762 / 18 |
| Plan target / effective capacity | 420 s / 420 s | 300 s / 565.985 s (18-shard-cap limited) |
| Duration profile used for planning | restored native profile | incompatible restored profile; checked-in fallback |
| Queue range across shards | 3–4 s | 3–4 s |
| Setup range before the test-command step | 42–55 s | 44–247 s |
| Test-command step range | 307–632 s | 165–1,097 s |
| Slowest complete shard job | 682 s | 1,162 s |
| Total shard runner work | 8,261 s | 8,472 s |
| Planning job / aggregate job | 129 s / 148 s | 96 s / 104 s |
| Required-family elapsed time | 970 s | 1,375 s |

Both attempts used GitHub-hosted `ubuntu-24.04` shard runners, Python 3.12,
the same locked dependencies and pytest selector, the management fixture, real
Chromium, and no workflow `max-parallel` throttle. All 17 or 18 assignments
were eligible concurrently subject to hosted-runner availability. Both were
first attempts and the workflow added no automatic retry. The test-command
measurement includes harness activity and any test-internal retry work; neither
attempt exposes that work as a separate retry duration. The after attempt's
247-second setup maximum includes a 181-second plan-artifact download on shard
13; its critical shard was instead shard 11, with 55 seconds of setup and a
1,097-second test-command step.

This pair is comparable operational evidence, not a controlled benchmark. The
after run tested the PR merge revision, added two selected nodes, and could not
reuse the baseline's native duration profile because the profile configuration
identity changed. It therefore used different assignments and one more runner.
The measured result does **not** demonstrate a speedup: maximum test-command
time increased by 465 seconds and required-family elapsed time increased by 405
seconds. The 300-second estimate also became ineffective once the eighteen-shard
cap forced an effective capacity of 565.985 seconds. These disclosed inventory,
profile, assignment, setup, and environment differences prevent attributing the
regression solely to the target, and no universal ten-minute result is claimed.

### Hosted comparison for the twenty-eight-shard correction

The first hosted execution of the twenty-eight-shard policy was
[run `48358129922` attempt 1](https://github.com/outliner-online/auto-coder/actions/runs/48358129922).
The table compares it with the preceding eighteen-shard candidate,
[run `48342478537` attempt 1](https://github.com/outliner-online/auto-coder/actions/runs/48342478537).
Values again come from each immutable plan, native Actions job records, and
`source-ci-metrics-v1` artifact. Required-family elapsed time runs from Actions
run creation through completion of the existing required aggregate, including
its truthful failure propagation.

| Observation | Before: 18 shards (`48342478537`) | After: 28 shards (`48358129922`) |
| --- | ---: | ---: |
| Tested merge source / run head | `b4c53131` / `da5d4e3` | `9500fa32` / `2d29575` |
| Selected nodes / planned shards | 16,762 / 18 | 16,764 / 28 |
| Plan target / effective capacity | 300 s / 565.985 s | 300 s / 364.525 s |
| Duration profile used for planning | incompatible restored profile; checked-in fallback | incompatible restored profile; checked-in fallback |
| Queue range across shards | 3–4 s | 2–4 s |
| Setup range before the test-command step | 44–247 s | 40–67 s |
| Test-command step range | 165–1,097 s | 102–685 s |
| Slowest complete shard job | 1,162 s | 759 s |
| Total shard runner work | 8,472 s | 9,761 s |
| Planning job / aggregate job | 96 s / 104 s | 95 s / 38 s |
| Required-family elapsed time | 1,375 s | 959 s |
| Native/aggregate result | success / success | one native failure / propagated failure |

Both attempts used GitHub-hosted `ubuntu-24.04` runners, Python 3.12, the same
locked dependencies and pytest selector, the management fixture, real Chromium,
and no workflow `max-parallel` throttle. All assignments were eligible
concurrently subject to hosted-runner availability. Both were first attempts;
the workflow added no automatic retry, and any test-internal retry or harness
work remains inseparable within the test-command measurement. The after run
tested a later merge revision with two additional selected nodes. Its narrower
setup range also lacks the earlier run's isolated 181-second plan-artifact
download, so setup differences are disclosed rather than attributed to the cap.

The correction reduced the observed maximum test-command time by 412 seconds,
the slowest shard job by 403 seconds, and required-family completion latency by
416 seconds. It increased total runner work by 1,289 seconds because ten more
jobs duplicated setup. The after attempt is not successful qualification:
`tests/test_management_mcp.py::test_live_sdk_http_client_calls_real_resource`
reported a native failure when its server did not start, and
`Complete source tests with Chromium` correctly remained non-successful. That
failure does not erase the measured bottleneck reduction or authorize a retry,
and no universal ten-minute result is claimed.

### Hosted comparison for the eighteen-shard ceiling

The first fully successful hosted attempt after the cap change was run
`46399551325` attempt 1. The table compares it with the fully successful
qualifying run `45722351320` attempt 1. Both measurements come from each
attempt's native Actions job records and `source-ci-metrics-v1` artifact; job
duration excludes queue time, while family elapsed time runs from the Actions
run start through completion of `Complete source tests with Chromium`.

| Observation | Before: `45722351320` | After: `46399551325` |
| --- | ---: | ---: |
| Tested source / run head | `6f885428` / `8cbc0eb4` | `8945841e` / `0029a200` |
| Selected nodes / planned shards | 15,204 / 12 | 15,625 / 13 |
| Queue range across shards | 2–5 s | 2–3 s |
| Setup range before the test-command step | 39–59 s | 38–53 s |
| Test-command step range | 335–639 s | 201–696 s |
| Slowest complete shard job | 687 s | 745 s |
| Total shard runner work | 6,239 s | 6,848 s |
| Planning job / aggregate job | 140 s / 88 s | 110 s / 95 s |
| Required-family elapsed time | 1,007 s | 1,013 s |

The environment was materially the same: GitHub-hosted `ubuntu-24.04` shard
runners, Python 3.12, locked test dependencies, the management fixture, real
Chromium, the same pytest selector, and no workflow `max-parallel` throttle.
All planned shards were eligible to run concurrently, subject to hosted-runner
availability. Both were first attempts, and the workflow added no automatic
retry. The test-command durations include harness activity and any retries
inside a test, for which neither attempt provides a separate duration.

This is representative operational evidence, not a controlled benchmark: the
after attempt tested a different merge revision, selected 421 more nodes, and
used a restored timing profile that produced 13 rather than 12 assignments.
It completed the required family six seconds slower and increased both the
observed native critical path (639 s to 696 s) and total runner work, so this
pair does **not** demonstrate an end-to-end speedup or a universal ten-minute
result. It does demonstrate that the supported plan → shard → aggregate path
completed successfully with the expanded source cap while preserving the full
selection and required aggregate. Further comparable successful attempts are
needed before attributing a latency improvement to the higher ceiling.

### Historical four-way timing evidence (before this change)

The first PR execution of the partition (run `41763251437`, attempt 1, revision
`31857c14afd18598d2b149175f39d2e4e10f1dd4`) is recorded separately from the
last successful unsharded `main` execution (run `41757750713`, revision
`06e05ed4a43fe92eba91ee6f8fee689cf24f6e76`). These are adjacent observed
revisions, not identical-runtime benchmark inputs, so the comparison describes
the measured workflow behavior without claiming a controlled speedup or a
successful source qualification: shard 1 exposed an existing timing-sensitive
test failure and the aggregate correctly failed.

| Observation | Unsharded main | Four-shard PR |
| --- | ---: | ---: |
| Queue before runner start | 3 s | 6m52s–15m03s per shard |
| Setup before pytest | 1m12s | 49s–57s per shard |
| Pytest critical path | 1h06m31s | 34m20s |
| Sum of pytest execution | 1h06m31s | 1h03m44s |
| Complete-test wall clock from job creation through constituents | 1h07m51s | 42m39s |
| Sum of constituent runner occupancy | 1h07m48s | 1h07m14s |

The after values come from the four constituent job and step timestamps; the
aggregate then failed in four seconds after the last shard completed. Queue time
is reported independently and is not counted as setup or runner work. A later
green remote execution remains necessary before calling the partition qualified.

The complete-source matrix may bootstrap its estimated shard work from the
SHA/selector/unit-verified checked-in non-native duration snapshot when there is
no compatible native profile or only partial native measurements. This affects
packing, not collected membership, native pytest outcomes or exact-run/attempt
receipt validation. Planning diagnostics distinguish snapshot estimates from
native observations, runner queue, preparation and measured critical path.

The source aggregate prepares its exact checkout, Python/uv environment and
sealed plan and available current-attempt failure diagnostics before rejecting
unsuccessful dependencies.
This keeps the existing always-run optional timing diagnostics supplied with
their required tools and inputs when a shard fails or is cancelled. The same
dependency rejection remains before qualification; failed, cancelled, skipped
or missing quality, plan or shard results cannot become a successful source
check. Preparation and required coverage failures also remain failures, and
optional timing results never replace the source outcome.


The urgent-label capacity-deferral regression waits for its synthetic worker's
durable queue decision before cancellation, rather than treating entry into
the processing callback as completion. A controlled delayed final-routing case
covers this test-harness ordering while retaining the original strict-fetch,
urgent-admission and unfinished-obligation assertions. Production worker
cancellation, invocation protection and handoff contracts are unchanged.

The separate [legacy maintenance qualification](legacy-maintenance-qualification.md)
uses a dedicated trusted-main launch and read-only reconstruction of native
evidence for `refs/heads/release-maintenance`. It creates no
main tested-source record and does not alter main/Beta eligibility or install a
worker. Its external operator-stage handoff must be completed before any switch.

## Verify a Release maintenance push

A push to a single-level `release/<id>` branch carrying this workflow runs
the normal quality, plan, complete shards and aggregate on the destination
commit. This includes a merge into that branch. The main-only publication
condition excludes maintenance pushes even for the same SHA. Verification
does not publish a tag, select an image or change a worker.

Select the exact branch and full destination SHA from the merge or push.
Find the push under Actions → Test Source for Runtime and choose a numbered
attempt. With Actions read access (set `GITHUB_TOKEN` for private repositories)
run the following from a trusted checkout, substituting the selected values.

```sh
uv run python -m auto_coder.maintenance_push "$repo" "$branch" "$sha" "$run_id" "$attempt"
```

Record the printed branch, commit and attempt URL together only on exit zero.
The verifier reads the workflow identity, pinned run attempt and its complete
job list. The attempt and both required jobs must have completed successfully.
The current source profile fits one 100-job page. An incomplete inventory,
unavailable metadata, PR or manual event, or a different branch, SHA or attempt
leaves the selection unverified. Select a retry explicitly. An earlier green
commit remains independently verifiable and cannot qualify a later commit.
An older branch without this workflow has no proof until a matching push runs.
