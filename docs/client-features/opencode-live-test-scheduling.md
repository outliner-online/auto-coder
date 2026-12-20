# OpenCode live test scheduling

The dedicated `OpenCode Live Tests` check runs the complete `opencode_live`
marker selection through `bash scripts/test.sh --ci-tests-only`. Its four pytest workers share one production image prepared from the exact
checkout.
The load scheduler uses `--maxschedchunk 1` to reduce reserved work behind long
tests. Xdist still retains its required current/next item lookahead; the option
does not guarantee that only one item is assigned to a worker.

Marker discovery, parameterized profiles, the fail-closed container-scenario
validator, native pytest exit codes, existing host retry/skip policy, pinned
Python/uv/Node/OpenCode/Codex prerequisites, and job/step timeouts are preserved.
There are no additional jobs or image builds, so the fourth worker does not
duplicate dependency installation or runtime-image preparation. The explicit test-only script mode
matches the previous workflow's direct pytest invocation, which also did not run
the script's quality provisioning stage. Ordinary local script calls retain their
complete gate.

Native setup/call/teardown durations are printed with `--durations=0`. The existing
always-uploaded `opencode-live-logs/` directory also contains `junit.xml`, alongside
image identity and fail-closed selection/results diagnostics. `-ra` exposes the
existing retry-related skip reasons without adding retries or changing outcomes.
Repository tests exercise the actual workflow command, script, collector, xdist
workers, and validator with a controlled fixture: every selected parameter/profile
and newly marked case executes exactly once, ordinary tests remain excluded, and
an actual assertion failure outside the mandatory container scenarios returns 1
even when completeness validation succeeds.

## Evidence and remaining measurement

Issue #2959 re-observed the same one-job architecture after the three-worker
change. Its qualifying run `46232971668`, job `141252685703`, queued for 17
seconds and then ran for 816 seconds: runtime-image preparation took 63 seconds
and the live-test command took 732 seconds. The pinned CLI installation took 6
seconds. The longest individual pytest call was 277.30 seconds, while the other
selected live cases provided independent work well beyond that indivisible call.
Because test-command time still dominates setup and queue time, a fourth in-job
worker redistributes that independent work while continuing to share the exact
prepared image. It does not introduce another family job, duplicate setup, alter
retry behavior, or omit any marker-selected case.

The changed pull-request run `46648926403`, job `142647515163`, queued for 3
seconds and completed the one-job family successfully in 607 seconds, from the
first family job start through completion of the existing named check. The
live-test command took 523 seconds and image preparation took 63 seconds. This
is a 209-second reduction in both family elapsed time and summed runner time
from the qualifying run's 816-second job; test-command time likewise fell by
209 seconds from 732 seconds. Both attempts used one `ubuntu-latest` runner, one
prepared image, Python 3.12, pinned uv 0.7.22, pinned OpenCode 1.18.31, and unit-
sized load-scheduling chunks. The worker count (three versus four), checkout,
queue delay, runner environment, and selected test outcomes are material run-to-
run differences. With only one family job there is no job overlap, and summed
runner time equals family job elapsed time; these representative measurements
do not guarantee a universal duration.

Issue #2911's qualifying run `45330611896`, job `138230761660`, used one runner
and two workers: workflow 717 seconds, queue 2 seconds, job 696 seconds, image preparation 63 seconds,
test step 607 seconds, and native pytest 602.92 seconds (18 passed, 9 skipped).
The native duration report identifies a 236.62-second longest indivisible test.
Seven skips exhausted three attempts inside their pytest call phases. Their
measured native call durations were 10.36, 10.10, 9.66, 9.58, 9.54, 9.36, and
6.45 seconds: **65.05 seconds of retry-bearing worker occupancy in total**.
This is deliberately reported separately from ordinary test work. The baseline
runner recorded one aggregate duration per pytest node, not an interval for each
attempt, and the skip report retained only the final exception. Consequently,
65.05 seconds is the measured retry-bearing envelope (initial plus two retry
attempts), not a fabricated retry-only estimate; the exact retry-only subset is
not recoverable from that run. The other two skips were writer-settlement
decisions and did not use those retry loops. Even treating the entire 65.05-second
envelope as non-redistributable retry overhead leaves the measured independent
ordinary and container work, including the 236.62-second case, as the dominant
worker occupancy. The third worker was therefore selected from the remaining
work distribution rather than from an assumption that retry time would improve.
One worker remained occupied by that test and its following 85.66-second case,
while the other processed the remaining independent cases; both workers were
active until the end of the session. The independent call durations total much
more than the longest indivisible test, so adding one in-job worker can
redistribute measured work while retaining the single prepared image. It does
not alter queueing, setup, retry, selection, or failure semantics.

The changed pull-request run `45906998276`, job `140206007459`, measured workflow
679 seconds, queue 3 seconds, job 675 seconds, image preparation 71 seconds, test step 577 seconds,
and native pytest 572.97 seconds with three workers. It passed all 32 selected
cases. Compared with the qualifying run, the job was 21 seconds shorter and the
test step was 30 seconds shorter despite the intervening checkout having five
additional selected cases and producing passes rather than nine upstream-related
skips. Both measurements used one `ubuntu-latest` job, Python 3.12, pinned uv
0.7.22, pinned OpenCode 1.18.31, one prepared image, and the load scheduler with
unit-sized maximum chunks. Queue, checkout contents, selection size/outcomes,
image-preparation time, and worker count are therefore material differences; the
result is a measured run of this change, not a universal latency guarantee.
Workflow elapsed time is measured from the Actions run start to its updated
completion timestamp; it includes scheduling and is distinct from job duration.

Issue #2871's cited run `44867758076`, job `136735160868`, used one runner and two
workers: queue 2 seconds, job 750 seconds, image preparation 79 seconds, test step
646 seconds, native pytest 643.02 seconds (18 passed, 9 skipped). The test step
includes existing retries; those 643.02 seconds are session elapsed time, not a sum
of native call phases. The log shows Codex cases preceding the long container
work and a late container authentication case. This motivates reducing reserved
chunks rather than duplicating image preparation across new jobs.

A local controlled 27-case sleep workload with unequal durations and two workers
ran through `scripts/test.sh --ci-tests-only`: default load chunking took 32.83
seconds (pytest 30.73), bounded chunks took 30.43 seconds (pytest 28.74), and work
stealing took 35.77 seconds (pytest 34.97). Work stealing was rejected. These
are actual fixture invocation timings, **not live-test or CI latency measurements**.
The fixture uses scaled approximate workload weights, not measured native phase
durations. It performs no image setup or CLI work and has no Actions queue.
Local Python was 3.12.14, uv 0.12.19, and pytest-xdist 3.8.0; the cited CI used
Python 3.12.16 and pinned uv 0.7.22. The local host was Debian 13 rather than
the cited runner's Ubuntu 26.04. An isolated repeat after regression execution
finished took 32.38 seconds (pytest 30.74) with default chunks and 29.30 seconds
(pytest 28.64) with bounded chunks; both passed all 27 controlled cases.
Full marker collection through the supported script selected 27 live nodes,
with exactly the same node IDs as the cited CI log (no missing or added nodes).

The local unchanged production-image preparation failed after 15.449 seconds
because the Docker build could not reach Debian package repositories. The pinned
host OpenCode install also failed with an incompatible platform-package selection.
That earlier investigation had no live baseline or after run and dispatched no
Actions run; the subsequent measured runs are reported above.

This changes test orchestration only. Production processing origins, admission
gates, provider routing, structured trace events, and dashboard projections are
unchanged, so no dashboard observability update is required.

## Early scheduling of long container checks

For #3002, [job 156042181464](https://github.com/outliner-online/auto-coder/actions/runs/50570842683/job/156042181464)
on attempt 1 queued for 7 seconds and ran for 690 seconds. Setup occupied
94 seconds including 72 seconds preparing the image. The live command took
593 seconds. All 34 tests passed in a single job with four workers and no
workflow rerun or reported retry-exhaustion skips. Successful internal CLI
retries have no separate timestamps, so their elapsed time remains inside
the measured calls.

The runtime authentication case took 229.27 seconds and finished only
18 seconds before the final test. The controlled-provider task took
161.80 seconds. Both run in independent containers with separate local
provider instances. The first two-case experiment
([job 156046181610](https://github.com/outliner-online/auto-coder/actions/runs/50572103245/job/156046181610))
queued for 40 seconds and took 828 seconds. Setup took 92 seconds including
66 seconds for the image. The test command took 731 seconds. All 34 cases
passed. Authentication finished earlier, but the private repository
checkpoint took 138.79 seconds at the end, with two workers already idle.
These measurements did not demonstrate an overall improvement.

The revised schedule starts all three independent container checks early.
In the dedicated live profile, pytest places them at zero-based positions
0, 2 and 4 after marker selection.
The pinned load scheduler initially assigns two consecutive items to each
worker even with a maximum scheduling chunk of one. These positions start
different workers. All remaining items keep their relative order, including
new cases and parameterized profiles. The existing completeness check,
image preparation, native exits, retries and upload paths remain in force.
