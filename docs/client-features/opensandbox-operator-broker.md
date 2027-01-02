# OpenSandbox operator broker for a development fixture

The [continuous development mode](opensandbox-continuous.md) uses a separate
journal and a dedicated host-authorized network and receipt directory per original lifecycle label.
The following exact-target procedure describes fixture mode.

The broker accepts worker protocol v6 on a Linux Unix socket for development
verification. It authorizes one worker UID and one fixture repository, Issue number, source SHA
and image digest. With durable sessions enabled it also accepts the bound first
correction, publication receipts and verified merge cleanup requests.
OpenSandbox owns container operations. The broker does not require a Docker
client, daemon endpoint, or host shell proxy.

## Provision the dedicated service and image

- Use the OpenSandbox **release-1.3.1 Docker backend** and digest-pin its Execd
  image from the same release. The broker uses the authenticated lifecycle API
  on a numeric IPv4 loopback port. Configure Docker bridge networking, a
  dedicated port allocation range, `publish_host = "127.0.0.1"`, and endpoint
  discovery that returns `127.0.0.1`, `localhost`, or an explicitly pinned
  IPv4 advertisement. For example, if discovery returns `172.27.0.1:43264`,
  pin `172.27.0.1` and the dedicated range while keeping the actual Docker
  publish address at `127.0.0.1`.
  Use a separate service with a required lifecycle API key, no sandbox binds,
  no host network or PID namespace, no privileged runtime, no shared volumes,
  no auth-bearing workload environment, and no auto-renewal. This route uses
  no OpenSandbox configured egress sidecar or credential proxy. The operator
  must validate Docker pause and restrict the dedicated bridge's job
  egress at the host, including access to host services, the control plane
  and private networks. The sibling needs only the inbound broker data-plane
  connections for the canary. Use the Docker configuration supported by the
  pinned release. [OpenSandbox 1.3.1 configuration](https://raw.githubusercontent.com/opensandbox-group/OpenSandbox/release-1.3.1/server/configuration.md)
- Require init authentication in the dedicated lifecycle server configuration.
  On the pinned Docker backend the operator sets it through the sandbox
  environment table. The broker's create request sends only the per-job
  `EXECD_ACCESS_TOKEN` verifier in its environment field.

  ```toml
  [docker.sandbox_env]
  EXECD_INIT_AUTH = "true"
  ```

- Supply a reviewed Linux workload image by digest. It needs trusted
  root-owned `/bin/sleep`, `/bin/bash`, `/usr/bin/env`, `/usr/bin/git`,
  `/usr/bin/python3` with Linux pidfd support, `/usr/bin/setpriv`, and native
  Codex from the official stable package at `/usr/local/bin/codex`. Include
  the fixture's test tools in the image, with no external dependency download
  during the test.
  Reserve UID and GID 1000 for workload code and provide a canonical
  `/home/node` writable by that UID. The broker creates a fresh private
  executor home and an empty `CODEX_HOME` beneath it. Checkout and test
  temporary directories stay in the sibling's private `/tmp`. Keep the
  executor's helper aliases outside the system temporary directory.
  [Codex helper home validation](https://raw.githubusercontent.com/openai/codex/rust-v0.179.0/codex-rs/arg0/src/lib.rs#L338-L357)
- Execd and the inert image
  entrypoint run as the container's control UID. The pinned image and server
  must support fixed Execd commands under UID/GID 1000 and a fixed control
  command under UID/GID 0 in the container PID namespace. The latter stops
  UID 1000 writers using pidfds and drops to UID/GID 1000 before accessing
  any model-writable path. The job initialization, source checkout, exec-server,
  model commands and tests all run under UID/GID 1000 with new privileges
  disabled. No job-selected command runs under the control UID.
- Run the broker under a distinct non-root service account. Provision an
  owner-only persistent state directory, a worker-traversable runtime
  directory owned by the broker without group or world write permissions,
  and a group shared by broker and worker for the socket. The worker must
  run under the UID as seen by the broker's Linux kernel, including any
  container UID mapping. The service account needs only that group and its
  own state, lifecycle key and Codex home. Use service-manager cgroup cleanup
  for the app-server process and its children, for example systemd
  `KillMode=control-group`. Give graceful shutdown at least 30 seconds.
  Have the service manager remove the runtime socket directory between
  instances. Preserve the private broker state directory through restarts.
- Put the lifecycle API key in a regular restricted file owned by root or the
  broker. Use the broker's private authenticated Codex home, with no enabled
  MCP servers, external tool connectors, project trust, hooks, plugins or
  custom executors. Use the matching official stable native Codex controller.
  Its clean working directory and minimal process environment are separate
  from the job. The broker disables apps, plugins, hooks and the default
  local executor. Model authentication stays with this controller.

### Codex runtime compatibility

Verify the current official stable release and both full platform package
checksums before deployment. Record the selected release and the digest of
the resulting workload image. The offline broker checks matching stable
`codex-cli X.Y.Z` diagnostics. It cannot establish freshness or package
origin from version output.

Preserve the native binary and matching `codex-code-mode-host` in the same
executable directory. An entry symlink may point to the native executable.
The broker resolves it, probes the companion with `--help` in a clean
environment without input or credentials, and uses the resolved native
path for diagnostics and launch. The standalone binary alone fails this
check. On the sibling, authenticated Execd performs the check as UID 1000.
That UID must lack write access to both executables and their parent
directories.

The controller must advertise `app-server --listen`. The sibling must
advertise `exec-server` options `--listen`, `--ws-auth` and
`--ws-token-sha256`. Authentication and remote workspace checks still
precede the model turn. There is no automatic downgrade or local fallback.

### Authenticated execution and handoff

The default transport uses loopback. The optional
[closed bridge](#closed-bridge-development-transport) uses the operator's
attested private address instead. On loopback the broker discovers port 44772 and port 8080 by separate authenticated
lifecycle calls. It validates the advertised host, the allocated port range
and the exact path for each service. Both connections use the allocated port
on numeric loopback. Execd receives a different job-scoped bearer, whose
one-way verifier is supplied at allocation. The broker retries the authenticated
probe of an absent command for up to 15 seconds. It requires the authenticated
404 and a 401 without the job bearer before any command or transfer. Execd
commands consume the pinned release's newline-delimited JSON events and
require an explicit zero exit code for foreground commands. Execd carries
fixed setup, pinned source transfer, test and collection operations. Source transfer
uses the UID/GID-scoped endpoint with the named JSON file `metadata.json`
as the first multipart part, followed by `source.pack`. The broker
keeps API credentials and model credentials outside the exec-server. Its loopback relay
connects only to the discovered host allocation for container port 8080.
The exec-server listens on the sibling interface for Docker's port mapping.
It receives only the SHA-256 verifier of a fresh job bearer. The broker
retries connection failures and early protocol closes within a 10-second
startup window. It requires an explicit 401 or 403 before starting the
app-server, which then authenticates to the job exec-server with the bearer.
The thread and turn both select that single remote environment. If the
startup probe fails, one authenticated Execd status read reports whether the
launcher is still running or exited, and includes a verified numeric exit
code when available. The broker omits command lines, tool output, and secrets
from this diagnosis.
[OpenSandbox Docker endpoint mapping](https://raw.githubusercontent.com/opensandbox-group/OpenSandbox/release-1.3.1/server/opensandbox_server/services/docker/networking.py)
[Codex exec-server 0.179.0](https://raw.githubusercontent.com/openai/codex/rust-v0.179.0/codex-rs/exec-server/README.md)

The broker journals an idempotent lease before allocation and tags the
sandbox with a discovery ID. It closes the relay and stops app-server
before collection. Collection stops remaining workload processes before
reading paths, modes and digests without executing job-local Git hooks or
config. The broker fetches only changed regular files and verifies their
size and digest against that metadata. A publishable changed result requires
a completed Codex turn, a verified sparse delta and a passing configured test.
The worker interprets the completed turn's final agent message through its
ordinary result handling. An exact `CANNOT_FIX` from Issue implementation,
CI repair, or review correction can hand off verified tentative edits or an
empty delta without post-edit acceptance. Protected harness checks and delta
verification still apply, and the worker settles the refusal without publishing.
An initial Issue turn can return a valid `ACTION_SUMMARY:` with an empty delta.
After passing the configured acceptance test and snapshot verification, the
worker uses the ordinary no-change finalizer. That path creates no commit, push
or product PR.

An admitted review correction can hand off an empty delta after verified
completion and collection. Changed review results other than `CANNOT_FIX`
still require the configured acceptance test and its post-test snapshot. The
worker retains the response and uses ordinary local correction handling once
the broker confirms accepted retention. Same-head history records the native
turn, with the PR head still at the original commit.

The acceptance driver runs the pinned repository's `bash scripts/test.sh <case>`
with the operator-selected relative regular file. Successful results require
exit 0 after the turn. Changes to the selected test file or test runner
are refused for every result.
The test process must leave the captured result unchanged. Untracked output
in the usual disposable directories is excluded, while every tracked path in
those directories is still inspected. The image must already provide the
runtime and dependencies needed by that test, including any build tools.
Repositories without this test entry point or a suitable independent case are
outside this route. `--require-failing-baseline` is for deterministic canaries.
It additionally requires a pre-edit exit 1 and a clean post-baseline scan.
The worker still validates the sparse delta independently before publication.

Protocol v6 can report a verified start and the actual model before it
sends the redacted terminal message in the provisional result
after broker verification. The worker
must fully validate and import it, including ignored-file checks, before
echoing the first challenge. The broker flushes essential evidence before
handoff and issues an authenticated, identity-bound completion receipt only
after validating that ACK. The receipt confirms the worker handoff.
The worker echoes a second one-time challenge and closes its send half.
Only this confirmation permits the broker to journal `retain-authorized`
with the original ACK. Review and CI workers wait for the broker's final
retention receipt with the original ACK and confirmed pause. After a lost final
receipt, the authenticated readback checks the same job, incarnation, source,
image, acknowledgment, and continuous admission binding against the accepted
paused lease. This readback requires exact durable acceptance. If the broker
never received the acknowledgment, the turn remains indeterminate and
ineligible as a predecessor. Issue implementation retains its earlier
completion boundary.

### Sibling retention

Use `--retain-failed-sandboxes` only with a dedicated pause-capable Docker
service verified by the operator. Creation uses `timeout: null`. Check that
the service honors it and that pause retains the filesystem. The broker
closes model access before containment. It authenticates lifecycle reads
and pause requests and checks the sandbox ID, image digest and lease label.
Only a matching `Paused` readback releases the active lease and CPU.
Memory remains booked while the sibling exists.

- A confirmed handoff becomes `accepted-retained`. Keep the sibling until
  [verified merge](opensandbox-retained-merge-evidence.md). An unpublished
  canary stays paused. Only the managed delivery controller can supply
  cleanup evidence for the exact publication.
- Failure, expiry, disconnection or an unconfirmed handoff becomes
  `retained` for investigation. Preserve the sibling and broker state.
- On unresolved creation, pause or readback, the active journal entry blocks
  admission while the broker retries containment. Reconcile a missing or
  ambiguous sibling through the operator. Restart honors a durable ACK,
  including a previous revision's pending deletion intent, only for retention.
  Never roll back to a deleting broker with unresolved leases.

Fresh allocation and discovery reject previously bound sandbox IDs.
Only a [currently authorized correction](opensandbox-issue-implementation.md#subsequent-ci-and-review-corrections)
can reattach to the accepted sibling. Use a dedicated private state
directory for that assignment. It holds the Execd capability, native
session identity and publication receipts. Keep it outside the worker
and sibling. Consult the journal and authenticated readback separately
for handoff, pause, publication and cleanup.

Do not use harness traps that delete lifecycle resources or discard the
private state directory on failure. Per-lease operator-only JSONL evidence
records redacted public assistant messages and separate terminal records.
Completed assistant messages are written as received. In-flight public
deltas spool to an anonymous file in the broker's private scratch and are
redacted and copied in chunks when the app-server unwinds. Abrupt broker
death can lose the unfinished message still in scratch. Prompts, hidden
reasoning, tool events, and raw protocol are excluded. Known bearer values
and common credential patterns are stripped. Treat the file as sensitive
model-authored text because pattern redaction cannot recognize arbitrary
secret formats.

Public evidence is flushed before the broker offers a provisional artifact.
Any write, flush, or close error on that path fails the job before ACK or
accepted retention. There is no aggregate assistant-text cutoff. The
existing per-RPC framing, event count and lease remain finite. Size the
broker state volume and sibling storage for accumulated evidence and
paused jobs. Monitor free space. A full evidence volume prevents handoff.

## Workload resources and host capacity

Each broker needs explicit positive whole CPUs and GiB for its trusted
repository and image. Fixture mode pins an Issue and revision. Continuous
mode uses the same profile for every admitted assignment in that journal.
Choose the profile from measured
peak demand with headroom for overlapping builds, emulators and browsers.
For example, two independent prepared workloads each reached the old
2 GiB ceiling with three OOM kills each. In historical 6 GiB runs, A and
C each passed three basic cases without new OOM events or kills. B passed
two caret cases and failed Empty Text separately. Those runs establish
neither a minimum allocation nor live qualification of this broker.

Provision **one persistent budget per physical host** for all participating
brokers under the same trusted service UID. While the host is quiescent,
use a new private directory (0700) on local storage with reliable SQLite
locking. As the broker user, for example, on a host with sufficient capacity:

```sh
"$CHECKOUT_VENV_PYTHON" -m auto_coder.opensandbox_resources \
  /var/lib/ac-resources/host.sqlite --cpu 4 --memory-gib 12 --reserve-gib 4
```

This creates a new database once. Preserve it alongside the separate broker
journals. Use the same canonical absolute path for every assignment.
`--cpu` and `--memory-gib` are the combined sandbox budgets. Set them
within the CPU and memory actually dedicated to the service after allowing
for the host, controllers, existing workloads and any stricter parent
cgroup or VM limits. `--reserve-gib` is additional minimum host headroom.
The broker must run on the Linux Docker host with accurate host
`/proc/meminfo` and CPU affinity. The operator or independent host scheduler
must guarantee this allocation, including accounting for legacy siblings,
unrelated services, swap policy and other consumers outside this pool.
An instantaneous available-memory reading cannot guarantee future capacity.
Separate databases on the same host do not coordinate.

For assignment, pass the selected CPU and memory limits and shared database
to the broker as in the example below. The trusted interface is
`ResourceProfile.load(cpu, memory_gib, pool)`. The job protocol,
repository files, prompt and model have no resource overrides. The journal
pins both limits and the pool path, identity and budget in
`broker_scope.resources`. Startup and booking transactions check this
field alongside the exact service identity. The independently qualified #3515 host watcher
continues to hash only `broker_scope.identity` as registered. The resource
pool and the root-only network allocator have distinct owners and paths.
A missing, changed or incompatible configuration blocks use. Pre-profile journals cannot be
relabelled with new limits. Finish or reconcile those exact sessions under
their original isolated deployment before a new admission. Never reset a
journal or replace a pool to free capacity.

A fixture journal allows one active lease. A continuous journal allows
one per Issue, with separate assignment and bridge authority. All journals
sharing the pool serialize the short booking transactions. The workloads
can run concurrently. Active CPU must fit the CPU budget. All sibling memory limits,
including paused siblings, must fit the memory budget. Active memory limits
must also fit current Linux MemAvailable minus the reserve, rounded down to
GiB. This last check conservatively counts active limits even if some pages
are already resident. With the example budget and sufficient headroom, two
2 CPU, 6 GiB jobs fit. A third is refused even if both are paused.
Worker slots, host network allocations and resource admission must each
be available. The budget does not increase dispatch concurrency.

### Recovery of resource reservations

Keep both databases and their SQLite recovery files on durable local storage
accessible to the broker UID. The broker uses [SQLite attached database
transactions](https://www.sqlite.org/lang_attach.html) with DELETE rollback
journals and FULL synchronization. WAL on either database blocks these
transactions. Preserve both stores together through restart.

- A `claimed` lease owns no capacity. A fresh booking commits with
  `create-ready` in fixture mode or `reserved` in continuous mode.
  Continuous mode reserves the native session with the original claim
  and requests a bridge only after booking. The broker rechecks the
  booking and commits `pending` with the initial network phase for the
  assigned bridge or with the fixture's requested session slot. Recovery
  retires unsent claims and releases only the exact unsent booking.
  Empty discovery after send intent cannot release capacity.
- A repair changes the original paused booking to active in the same
  transaction that records the original sandbox, its lifecycle label
  and `resume-ready` (fixture) or `resume-check` (continuous). Before
  resuming, the broker rechecks the booking and commits `resume-pending`.
  Recovery before that checkpoint requires exact
  authenticated Paused readback. It returns CPU, retains memory and restores
  the most recent accepted lease for the same assignment. An ambiguous resume stays charged even if
  the sibling currently reads Paused.
- After ordinary authenticated pause, CPU release and retirement commit
  together. Verified merge cleanup releases memory with the deleted
  checkpoint after authenticated absence. A failed write leaves the
  previous checkpoint intact. The next sweep retries without resending
  a quarantined deletion. No timeout frees a reservation.

For diagnostic siblings or older records without evidence of an unsent
operation, quiesce the pool and reconcile the exact original lifecycle
label, journal and service. Preserve evidence and confirm final absence
with no outstanding create before operator removal of that booking. Never
delete a booking for a paused sibling.

The pinned [OpenSandbox 1.3.1 server](https://pypi.org/project/opensandbox-server/1.3.1/)
maps `resourceLimits.cpu` and `resourceLimits.memory` to Docker NanoCPUs
and a byte limit. Docker ignores `resourceRequests`. Require a private
cgroup v2 namespace with readable `cpu.max`, `memory.max` and
`memory.events`. Through authenticated Execd the broker checks exact
limits before checkout and again before handoff. Per-lease JSONL contains
`resource_request`, numeric `cgroup` samples and a safe reason for
`resource_unavailable`. New OOM counts invalidate success. Historical
counters on a resumed sibling are compared by change. After workload
failure the second sample is best effort.

A cancelled workload records a local `cgroup_unavailable` entry for the
`after` phase before containment. Cancellation during a read records the
interrupted phase. The broker issues no further sampling command on
cancellation. Both direct cancellation and lease expiry use reason
`cancelled`. The terminal outcome distinguishes `interrupted` from
`timeout`. Failed or invalid reads use `readback_failed` or
`invalid_readback`. These entries contain no counters. A failed archive
write logs a warning and leaves cancellation and cleanup in effect.

Without both numeric readings the OOM change is unknown. Inspect the
retained sibling and host counters directly. A browser crash alone does
not establish OOM. No interruption authorizes a smaller profile or a
replacement.

Before dispatch, qualify the exact immutable stock and revision on two
independent isolated siblings under the intended concurrent load. Retain
host and per-sibling peak memory, limits and before/after OOM counters.
Run the normal builds, type checks, protected tests, emulators and real
headless browser cases, including basic and caret. Require passing test
results and no new OOM events or kills. Verify admission refusal beyond
the budget and inspect containment. Offline tests do not establish this
live result or authorize rollout.

## Start the candidate and verify the unpublished handoff

After reviewing the source, start the broker as its service account under the
dedicated service manager. From the root operator shell, substitute the broker
user, group, checkout virtual-environment Python, and fixture values below.
The key file argument contains a path only.

```sh
systemd-run --unit=ac-3499-broker --uid="$BROKER_USER" \
  --property="SupplementaryGroups=$WORKER_SOCKET_GROUP" \
  --property=RuntimeDirectory=ac-3499 --property=RuntimeDirectoryMode=0755 \
  --property=StateDirectory=ac-3499 --property=StateDirectoryMode=0700 \
  --property=KillMode=control-group --property=TimeoutStopSec=35s \
  "$CHECKOUT_VENV_PYTHON" -m auto_coder.opensandbox_broker \
  --socket /run/ac-3499/broker.sock --socket-gid "$WORKER_SOCKET_GID" \
  --worker-uid "$WORKER_UID" --state-dir /var/lib/ac-3499 \
  --opensandbox-origin http://127.0.0.1:8090 \
  --api-key-file "$LIFECYCLE_KEY_FILE" \
  --port-min 40000 --port-max 60000 \
  --advertised-endpoint-host "${EXECD_ADVERTISED_HOST:-localhost}" \
  --resource-pool /var/lib/ac-resources/host.sqlite --sandbox-cpu 2 --sandbox-memory-gib 6 \
  --image "$FIXTURE_IMAGE_DIGEST" --repository "$FIXTURE_REPOSITORY" \
  --issue "$FIXTURE_ISSUE" --revision "$FIXTURE_SHA" \
  --codex "$NATIVE_CODEX_BIN" --codex-home "$BROKER_CODEX_HOME" \
  --model gpt-6.2-sol --test-case tests/test_fixture.py --require-failing-baseline --job-seconds 180 --retain-failed-sandboxes
```

For this short fixture, set `AUTO_CODER_OPENSANDBOX_JOB_SECONDS=180` on the exact-target worker.

Use the four worker variables in the
[development Issue feature](opensandbox-issue-implementation.md) and its
target-scoped runner procedure. Do not run the daemon or invoke the explicit
CLI finalization path for the canary. Check the broker's logged verified
revision, UID 1000, pre/post test exits, and sandbox ID with authenticated
pause, accepted retention and archived output. Independently check the
final job manifest against the admitted SHA and expected one-file edit.
Confirm the fixture reference and
PR set remain unchanged. Use separately authorized synthetic fixture Issues
for missing endpoint, invalid result, and disconnect/lease cleanup checks.

A completed implementation or repair `CANNOT_FIX` appears as
`cannot_fix` in the broker's private terminal and cleanup records. It still
uses the normal acknowledgment and authenticated pause. The worker records
the job as a refusal without publication.

Run the offline protocol regressions from the existing project environment.

```sh
bash scripts/test.sh --ci-tests-only tests/test_opensandbox_broker.py tests/test_opensandbox_issue.py
```

## Recorded Outliner-tree development canary

On December 27, 2026, the scaled protocol v2 candidate completed an
unpublished canary on a synthetic Issue and adopted specification built from
Outliner snapshot `c18a1de06a771ff597cec9aa6319e4fdd1209fb2`. The base
archive was 28,078,080 bytes. The synthetic checkout contained 3,473 tracked
files at admitted revision `59fde07d3274630efd779e6b72c89809290e9b44`.

Ordinary Issue admission ran in a network-disabled UID 65534 development
worker with a separate authenticated UID 1000 broker. Codex 0.179.0 ran a real
GPT-6.2 Sol turn using the UID 1000 sibling for commands. The independent
fixture test exited 1 before the edit and 0 afterward. The ordinary handoff
manifest contained only `fixture_calc.sh`. The operator verified authenticated
deletion and absence of the sibling. The run stopped at the unpublished
handoff, with finalization disabled and no new remote refs or PRs. The operator
also recorded 168 passing relevant regression tests. The evidence covers
the unpublished synthetic fixture in the isolated development environment.

This historical result predates streaming and the current retention policy.
Repeat the unpublished fixture with worker and broker from the same protocol
revision to verify the scoped multipart upload, sparse result stream,
ordinary manifest, redacted archive and authenticated pause.

### Unpublished large-result variant

Use a copy of the operator's unpublished Outliner-scale harness. Keep its
separate worker UID, exact admitted revision, one-shot broker, and disabled
finalization. Replace its single-file fixture and adopted specification with
the following contract.

- The admitted tree has an empty output namespace (no tracked paths under
  `fixture-generated/`) and no `scripts/fixture_generate.py`. The adopted document
  asks the model to write that generator and invoke it once in its sibling.
  For each integer from 0 through 519, the generator must write exactly 640
  repetitions of the raw SHA-256 digest of the ASCII decimal representation
  of that integer to `fixture-generated/NNNN.bin`, where `NNNN` is zero padded
  to four places. Use regular files with mode 0644. The only permitted edits
  are the generator and these 520 outputs. The output files alone total
  10,649,600 bytes.
- Before admitting the fixture, seed a tracked acceptance case that requires
  the generator, checks the complete generated directory, names, modes and
  bytes, and leaves the working tree untouched. Enable the baseline-failure
  check. Ask the model to implement and invoke the generator, then run the
  existing test wrapper with the configured case. The acceptance oracle
  uses the filesystem and exit status.
- After handoff, require the exact manifest path set of 521 files and the
  admitted source SHA. Build an expected Git tree in a disposable verifier
  repository with the admitted commit available and a private
  `GIT_INDEX_FILE`. Initialize the index with `git read-tree <admitted-sha>`.
  Compute each expected blob outside the generator using
  `hashlib.sha256(str(i).encode("ascii")).digest() * 640`, pipe it to
  `git hash-object -w --stdin`, and insert the resulting object with
  `git update-index --add --cacheinfo 100644,<oid>,fixture-generated/NNNN.bin`.
  Separately inspect the returned generator, hash those reviewed bytes and
  insert them at mode 100644. Record `git write-tree` as the expected tree.
  Reset the private index to the same admitted commit, hash the actual
  returned files and insert their actual modes. Require its `git write-tree`
  to equal the expected tree. Also compare the handoff manifest digests
  against the returned files. Never run the returned generator on the host.
- Record the baseline and post-turn test exits, manifest count and byte count,
  both tree IDs, archived output and confirmed pause. Keep the fixture
  unpublished and remove the verifier scratch. Allow enough lease time for
  per-file Execd reads on the isolated host.

The operator ran this variant with real GPT-6.2 Sol on synthetic source
`c9685edb231f117f2d07692cdfae4fb97583f144`. The result contained exactly 521
changes and 10,649,600 generated bytes. The independently expected and
imported Git trees both had ID `c252a6b04967f4d86b79c2948e055ef8503be95e`.
That earlier candidate confirmed deletion and absence. The run stayed
unpublished. The same prepared-profile candidate passed 206 regressions
before the image test environment change below.

### Targeted Outliner #6224 publication rehearsal

Use the reviewed #3500 checkout and a dedicated development repository worker
with its own persistent job store, workspace, and repository-pair settings.
Configure `codex-opensandbox` in the applicable backend pool and pin the
broker fixture to `outliner-online/outliner#6224`.
Enable the existing label-disable option and disable auto-merge. Scope the
worker to the explicit canonical Issue URL and use one execution slot. Keep
GitHub publication credentials on the trusted publisher and model
authentication on the broker. Give neither the worker nor sibling a Docker
socket. Use no production service credentials, database, or workspace mounts.

1. Immediately before dispatch, refresh the Issue, adopted specification,
   completed blockers, current attempt and destination. Compare the adopted
   `outliner-spec` main blob for `changes/6224.md` with
   `33adf355a2363fee0631ae6057d35c0d4018eef7` and check the destination against
   the last observed main `f8b7df6a5c255ff80ef29c523d233387f201cdb4`. Stop for
   any drift until it is reconciled. Check existing jobs, dispatch and slot
   ownership, remote attempt branch, and open or previously published PRs
   for the attempt. Use the existing attempt ID and retain its job ID and
   execution incarnation. Use no force, Retry, or Cloud continuation.
2. Pin the broker revision and image digest to the admitted source and
   verified workload. Build and check the image separately using pinned
   Execd, matching stable Codex packages, Outliner's Node 22 workflow and
   its lockfiles.
   Prestage locked root, client and server dependencies and native runtime
   prerequisites for job-private materialization. A dependency layer alone
   is insufficient if the checkout cannot resolve it. Check installation and
   test entry points in a disposable isolated copy with only synthetic
   services and test configuration. Use the prepared test profile below
   because the pinned Outliner `scripts/test.sh` selects client tests.
   Verify the actual selected server cases and time them before dispatch.
3. For a pre-publication pause, use the targeted development harness with
   ordinary explicit admission and `IssueJobRuntime.new_runner` scoped to
   the retained job ID. Separate the runner from its finalizer as in the
   unpublished harness. The normal one-shot CLI can finalize while waiting
   for the job, so do not use it for a workflow requiring this pause. Confirm
   a validated result, test evidence, exact source, and authenticated
   pause with accepted retention of the exact sibling.
4. Immediately before publication, repeat the adopted-spec, destination,
   active-job, branch and duplicate PR checks. Confirm the retained attempt,
   job and incarnation still own the result. Call the same runtime's
   `finalize(job_id=..., origin=...)` once through the normal publication
   ports. Let the finalizer perform its own current authority and duplicate
   checks. Record the resulting PR URL and head. Stop at publication.

The minimal fixture image and prior synthetic evidence do not establish
that the Outliner dependency and test environment is ready. This recipe
requires operator validation against the freshly admitted checkout.

#### Prepared tracked test profile

The broker's default stays `bash scripts/test.sh <test-case>` with a 45-second
test timeout. To opt in, set `--test-script` to a tracked Bash entry point,
`--test-case` to the first tracked test and repeat `--test-arg` for additional
tracked files. Arguments are absolute paths inside the verified checkout, so
wrappers may change directory. Use `--test-protect` for each controlling
tracked fixture, loader, configuration or lockfile used by the selected cases.
The broker compares these protected paths with the original snapshot. Set
`--test-seconds` to a measured value up to 180 seconds within the job lease.
The lease also covers preparation, the model turn, tests and collection.

For the pinned #6224 source, start with this profile and validate it in the
prepared image before dispatch.

```sh
--test-script scripts/run-server-test-command.sh
--test-case server/tests/mcp-events-protocol-http.test.ts
--test-arg server/tests/mcp-events-lifecycle-races.test.ts
--test-arg server/tests/mcp-events-observer-delivery.test.ts
--test-arg server/tests/mcp-events-live-currentness.test.ts
--test-protect server/tests/mcp-events-fixture.ts
--test-protect server/tests/mcp-events-prepared-fixture.ts
--test-protect server/tests/server-create-table-fixture.ts
--test-protect server/tests/loaders/pin-server-deps.mjs
--test-protect server/package.json
--test-protect server/package-lock.json
--test-protect server/tsconfig.json
--server-test-files-only
--image-test-setup
--test-seconds 120
```

`--image-test-setup` runs the fixed image-owned executable
`/opt/auto-coder/prepare-tests` under the job UID with no new privileges, a
fresh temporary home, and the verified checkout as its working directory.
It runs before baseline and model entry and again after model writers have
been stopped, before acceptance. Bake dependencies from the admitted
lockfiles into the digest-pinned image. The helper must re-create only
job-local disposable dependencies from immutable image data and replace
model-writable dependency state before acceptance. Implement and review
its cleanup with no-follow containment, including when disposable paths
already exist. It must exit within 45 seconds and leave tracked and
non-disposable files untouched. Use offline dependencies and synthetic
configuration. The operator owns image construction and validation.

The existing MCP Events cases measure real HTTP protocol handling, lifecycle
races, observer delivery, and currentness. If the adopted contract requires
new #6224 cases, review them independently and make them part of the pinned
acceptance authority before relying on them. Model-authored tests can be
returned as changes, but they cannot replace these protected cases or supply
the independent acceptance decision.


Prepared tests set `NODE_ENV=test`. For optional synthetic settings, bake a
root-owned, non-writable-to-workload JSON object at
`/opt/auto-coder/test-env.json` into the pinned image. Repeat
`--image-test-env NAME` for each exact entry in that file. The test process
receives those literal values only. Launcher, loader, credential and config
override keys are rejected. The setup helper, model executor and original
default test path do not receive these entries. Do not include service secrets
or production endpoints in the image.

The pinned Node 22.23.3 offline rehearsal exited 0 with **15 passing tests**
in about 9 seconds under synthetic configuration. For the Outliner server
profile, include `OAUTH_ISSUER` with the synthetic issuer expected by the cases,
and the public dummy Firebase Web settings `VITE_FIREBASE_API_KEY`,
`VITE_FIREBASE_AUTH_DOMAIN`, `VITE_FIREBASE_PROJECT_ID`, and
`VITE_FIREBASE_APP_ID` when the selected handler requires them. Use the exact
synthetic values verified in the rehearsal. Use a `dummy-` or `synthetic-`
placeholder for an API key. Re-pin the image after baking the file and repeat
the test through the broker before relying on the profile for publication.

The broker lists every immutable profile path and the offline test invocation
before the model turn. Add new contract tests in new files. The independent
acceptance run still compares all protected paths against the pinned snapshot.
For a harness mutation, the broker logs `reason=protected_harness_changed`
with the lease, affected count and a bounded sample
of tracked paths. This log is local to the trusted broker. The job still
returns a failed result header without an artifact. Use the rejection and
confirmed pause evidence when reconciling the attempt before considering
fresh admission.

### Two-hour development Issue profile

The OpenSandbox worker transport and dedicated broker both default to a
7,200-second execution budget, including preparation and acceptance. For
Outliner #6224 either use both defaults or set `--job-seconds 7200` on the
broker and `AUTO_CODER_OPENSANDBOX_JOB_SECONDS=7200` on the exact-target
development worker. Select the backend through the existing high-score
Cloud pool for this difficult Issue. Use matching durations, such as 180
seconds on both sides, for a short fixture.
The broker rejects a mismatched handoff before accepting the pack or
creating the sibling.

The default handoff is 7,260 seconds plus a separate 30-second worker socket
allowance. The broker independently enforces 7,200 seconds for execution,
requests authenticated pause and transmits a 7,250,000-millisecond
background command timeout. Containment has its own
25-second deadline and recovery sweep. The targeted local-job runner has
no separate shorter wait. Configure the outer supervisor or Docker wrapper
for at least 130 minutes from dispatch, with time for startup and orderly
cleanup. A mismatch, timeout, or ambiguous result authorizes no automatic
resubmission.

The pinned release documents a configurable lifecycle create cap through
`server.max_sandbox_timeout_seconds` with no default cap. The pinned Execd
request schema declares a millisecond int64 timeout and specifies no maximum.
Verify local service settings and the actual image before dispatch.
[OpenSandbox 1.3.1 lifecycle configuration](https://raw.githubusercontent.com/opensandbox-group/OpenSandbox/release-1.3.1/server/configuration.md)
[OpenSandbox 1.3.1 Execd schema](https://raw.githubusercontent.com/opensandbox-group/OpenSandbox/release-1.3.1/specs/execd-api.yaml)

For a short live preflight, have the operator create a disposable sibling
with the exact pinned image, normal authentication and isolation settings,
and `timeout: null`. Read back the sandbox ID, image and absent expiry. Through the
authenticated Execd endpoint, submit background argv
`["/bin/sleep", "5"]` as UID/GID 1000 with timeout 7250000. Confirm the
startup receipt and successful command exit. Also verify authenticated pause
and Paused readback on a synthetic failure sibling. Manually delete the probe siblings
using authenticated lifecycle requests and confirm absence. This checks
request acceptance without a model turn and does not measure enforcement
over two hours. Keep the source export, independent test and publication
guards and the separate relay budget in force.

For the pinned #6224 profile, the operator can declare the four verified
untracked test outputs with these exact broker options:

```text
--disposable-test-log client/logs/test-browser.log
--disposable-test-log client/logs/test-telemetry.log
--disposable-test-log server/logs/log-service.log
--disposable-test-log server/logs/test-mcp-diagnostics.log
```

These options require a prepared test profile. They accept exact names in
the reviewed `client/logs/` and `server/logs/` namespaces for `test-*.log`
and `log-service.log`. The wildcard here describes allowed names only.
No directory or pattern is excluded. The broker refuses declarations
overlapping the pinned source tree. At each quiesced collection, any declared
file must have real directory parents and be a non-executable regular file
with a single link. These files stay in the sibling and are omitted from the
result. Undeclared paths still undergo the ordinary snapshot comparison,
which logs a bounded list of affected paths on acceptance mismatch. Worker
ignored-file and publication checks still apply to the returned delta.

### Closed-bridge development transport

The ordinary broker can opt into one isolated job with
`--closed-bridge-receipts`, `--closed-bridge-network` and
`--closed-bridge-subnet`, together with the existing durable-session option.
The receipt directory and its parents must be root-owned and protected
against group and other writes. Use an independently inspected private
IPv4 subnet and the exact full network ID. Preserve the ordinary
authenticated lifecycle client and worker peer checks.

After the broker creates its fresh inert sandbox, the trusted operator
producer must independently correlate that assigned ID, lease, image and
creation timestamp with the full Docker object. It must establish that the
job has only the intended isolated attachment, with no published ports,
host binds, or job credentials and with the intended egress restrictions.
Only then may it atomically deliver `attachment.json`, containing
`sandbox`, `label`, `image`, `created_at`, `container`, `network`,
`ip` and `isolated`. The last field is the operator's containment
attestation, not a replacement fence. A real producer is required.
Ordinary lifecycle readback alone cannot produce this receipt.

The broker admits one exact receipt durably, and rechecks it against
authenticated state for Execd requests and new executor relay connections.
Execd uses its native port and per-job credential. The native executor uses
its own bearer via the broker's loopback relay. The job receives neither
the lifecycle credential nor access to the operator receipt. A closed-bridge
pause records its send intent before invocation and uses readback to
reconcile it. An ambiguous send is never repeated. Canonical merge evidence
and exact paused attachment are required before sending cleanup. Existing
execution, handoff and containment logs retain their schemas.

The host-side receipt producer is a separate operator responsibility
(#3515). Neither worker nor broker needs Docker access. The broker writes
the initial request to its private `closed-bridge-request.jsonl`.

For retained closed-bridge repair, the broker confirms authenticated Running
state after lifecycle resume and appends a request to its private
`closed-bridge-repair-request.jsonl`. The request includes the original
attachment fields and digest, the active repair lease, and a fresh random
generation. It grants no operator authority. Before any Execd probe,
executor connection, or repair payload, the broker waits within the
existing job deadline for a separate root-owned
`repair-<repair_generation>.json`. It must match the request fields
exactly and add `"loopback_checks_passed": true`. Preserve the initial
receipt bytes. Install the phase receipt atomically without replacing a
previous receipt. The broker durably pins its digest to that active
repair lease and checks both receipts and authenticated Running state
again for guarded data-plane operations. Missing or contradictory evidence
blocks the repair and leaves ordinary pause reconciliation in charge.

The authorized host operator must independently correlate native Running
readback to the same unpaused Running Docker object, creation identity,
image and lease. Recheck the exact isolated bridge ID, membership and IP,
and the existing mount, privilege and credential conditions. Validate
the two release-assigned localhost bindings, their labels and explicit
non-published effective entries using the operator's dormant-binding
checks. If configured, attempt one bounded TCP connection to each exact
assigned localhost port from the daemon host while the job is Running.
Require explicit refusal for both and recheck identity and network before
issuing the phase receipt. A timeout or ambiguous result cannot supply
authority. The phase receipt attests observation and is not a replacement
fence. The operator's live verification remains separate from offline
fixtures. Product repair checkout selection is unchanged.

The wait uses the existing broker lifecycle timeout and failure outcomes.
The request stays broker-private, and existing execution and containment
events retain their schemas. No dashboard consumer reads this receipt.

## Upgrade before the first repair

This procedure requires an existing journal with the same pinned resource
profile. See [host capacity](#workload-resources-and-host-capacity) for older deployments.

Quiesce the selected worker and verify there is no active lease, unresolved
lifecycle operation or merge cleanup. The original session must be unspent,
unexpired and bound to its accepted paused sibling. Stop the idle broker
gracefully. Preserve its private state directory, journal and archives,
Codex home with the original rollout, lifecycle service, physical sibling,
executor capability, instance marker and original attachment bytes. Keep
the same service identity, protected paths, image, model, test profile,
stock, resource profile, shared budget database, bridge configuration and
original Issue `--revision`. Use the updated
broker and worker together. Changing the broker revision to the PR head
would conflict with the journal scope.

On open, the journal adds an empty `repair_head` column to old leases.
New repair claims pin their own input SHA. Startup does not rebind the
original session, renew its 24-hour deadline, recreate the sandbox or
reissue receipts. Verify the same accepted lease and original publication
before enabling a normal authorized correction. Closed-bridge reactivation
still needs a fresh operator attestation for the new generation. A missing
rollout, missing capability, changed physical identity, ambiguous state or
expired session requires operator inspection. Do not reset or replay it.


## Upgrade after a published repair

Quiesce the worker and broker as above. Preserve the exact resource
profile, pool and original assignment. A completed repair must have
its own accepted lease, native turn and matching publication receipt.
The matching broker migrates those fields in one transaction. Reopen the
same journal with the matching worker and host validator. Check the
original binding and all receipts before ordinary processing resumes.
Never populate missing resource or publication evidence by hand.
