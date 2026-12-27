# Development OpenSandbox Issue implementation

A development worker can select one exact Issue for the
`codex-opensandbox` route. The worker retains the normal adopted specification,
repository and destination checks, implementation slot, dispatch claim, private
Git workspace and publication finalizer. The dispatch claim pins the provider
across a worker restart. A fresh difficult Issue additionally requires an
explicit single-Issue target and the same exact value in both selectors.
Default difficult selection, Retry, operator dispatch, review, and Cloud
continuation keep their current selection rules.

Set these variables on a dedicated Linux development worker with no
`AUTO_CODER_CHANNEL` value set in its environment.

| Variable | Value |
| --- | --- |
| `AUTO_CODER_OPENSANDBOX_ISSUE` | Exact canonical `owner/repo#number` for one fresh implementation |
| `AUTO_CODER_OPENSANDBOX_DIFFICULT_ISSUE` | Matching exact Issue for a fresh explicit difficult target on a development worker |
| `AUTO_CODER_OPENSANDBOX_SOCKET` | Absolute pathname of the operator-owned Unix socket |
| `AUTO_CODER_OPENSANDBOX_BROKER_UID` | Numeric Linux UID of the trusted broker |
| `AUTO_CODER_OPENSANDBOX_IMAGE` | Operator-verified workload image reference with an immutable `@sha256:…` digest |

The broker is a separate trust boundary. The checkout supplies both the
Auto-Coder client and the [development broker and operator runbook](opensandbox-operator-broker.md).
The operator supplies the pinned sandbox and Execd images, authenticated
OpenSandbox service, and broker-owned Codex authentication. The socket is
private to the configured worker and broker principals, who verify kernel
peer credentials before exchanging the fixture request.

## Broker protocol v5

Each Linux Unix stream connection carries one request and, on the normal
path, a provisional result, acknowledgment, completion receipt and deletion confirmation. Control and file headers use a four-byte big-endian byte count
followed by UTF-8 JSON. Deploy the worker and broker from the same revision.
The broker authenticates the worker UID and accepts at most one execution per
`(job_id, execution_incarnation)`. It enforces the lease independently of the
client connection. The worker does not retry ambiguous delivery.

- The request header carries `protocol` (integer 5), `job_id`,
  `execution_incarnation`, `repository`, `issue_number`, `source_commit`,
  `work_branch`, `image`, `lease_seconds` (7260 by default), `prompt` (up to 256 KiB) and
  `source_size` (positive integer). Exactly that many raw pack bytes follow.
  The worker packs only the admitted commit and its exact trees and blobs from
  its fresh workspace fetch. It stages the pack on private disk, sends it in
  chunks, and the broker stages and uploads it as a scoped multipart file.
  No ancestor commits, remote URL, workspace path, Git configuration,
  untracked files, or ambient credentials are transferred.
- The broker verifies the image against its own allowlist and resolves the
  authenticated OpenSandbox lifecycle call to that digest. It creates a fresh,
  unprivileged sibling with a non-root UID, a clean job-private `/tmp`, no host
  mounts, no Docker socket, and no reusable control or model credentials.
  It transfers the pack over the authenticated job data channel. Inside the
  sibling, Git verifies the objects and exact inventory, then checks out the
  pinned commit with a shallow boundary and verifies its clean tree. The job
  has no publication remote. Tracked symlinks are inspected without following
  them. Gitlinks preserve the submodule object ID in the tree and an empty
  placeholder in the checkout. Changes to either type are refused.
- The authenticated Codex app-server runs outside the sibling. The broker must
  register one job-private exec-server with `environment/add` and select that
  environment explicitly in `thread/start` and `turn/start`. Use the verified
  Codex 0.179.0 protocol and disable controller command fallback with
  `CODEX_EXEC_SERVER_URL=none`. Any relay must be bounded to that job's
  exec-server and authenticate with a fresh job-scoped bearer. Keep lifecycle,
  GitHub and model authentication on the trusted side. No host command proxy or
  ambient command fallback is part of this protocol.
- The trusted broker checks model completion, source identity at return, and
  the end of all command writers before collecting the sparse set of changes.
  It revokes the job transport, tears down the sibling, and independently
  confirms the deletion and absence separately from handoff success. On lost
  client, failure or broker restart, an independent lease and cleanup path
  must revoke access and confirm the exact sibling paused for inspection.
  Failed siblings have no automatic expiry or deletion. A job response cannot attest
  its own UID, image, source verification or cleanup.
- The response echoes `protocol`, `job_id`, `execution_incarnation`,
  `source_commit` and `image` from the verified execution. Acceptance requires
  a provisional header with a non-root Linux `uid` and verified turn completion,
  followed by a matching `status: "completed"` receipt. The broker requires
  completion of the admitted Codex turn, a nonempty verified file delta and
  the operator-selected acceptance test to pass. Socket I/O is bounded by
  the worker lease plus a 30-second allowance. The broker bounds upload
  intake, execution, authenticated cleanup, and result delivery.
- The broker compares path, Git mode, size and digest metadata and retrieves
  only changed regular files in slices of at most 256 KiB. It verifies each
  file's length and SHA-256 against the quiesced checkout and stages the
  stream privately and sends it provisionally over the same authenticated socket.
- A completed response header is followed by file records. A regular-file
  record carries `path`, `size`, `digest` (SHA-256) and `executable`, then
  exactly `size` raw bytes. A deletion carries `path` and `delete: true`.
  A zero-length header followed by a fresh 32-byte challenge terminates the
  provisional stream. The worker stages and validates it incrementally and
  imports it into its private workspace, including the ignored-file check,
  before echoing the challenge. It requires the broker's authenticated
  completion receipt before reporting success. An exact echo of the
  receipt's second challenge followed by EOF authorizes durable normal
  deletion. Essential evidence is already durable at that point.

- The result enters the existing filesystem-derived manifest, source,
  incarnation, ownership and publication checks. Raw job diagnostics and prose
  do not enter publication. A generic controller summary accompanies the
  validated changes. A missing broker, failed job, missing cleanup receipt or
  invalid or empty result never starts a second provider.

## Remaining capacity boundaries

The protocol has no aggregate source-pack, expanded-content, or changed-file
payload limit. Private staging needs disk on the worker and broker, and the
sibling needs storage for its pack and checkout. The configured lease and
command deadlines still apply. Git inventory and sibling snapshots use
incremental, bounded records. Only the path and identity indexes are held
in memory for exact comparison. The broker sends the scan policy as a
private scoped upload and supplies its digest to the collector. The remote
executor's separate 64 MiB per-direction relay budget still applies to model
tool traffic. Artifact bytes use the authenticated Execd data plane and worker
socket instead. OpenSandbox/Execd and any deployed HTTP proxy can impose
multipart request limits and timeouts. The ordinary publication path still
uses the existing Git remote's push and per-file policies. This change does
not alter those service limits.

## Same-thread repair investigation for Issue #3502

Outliner #6297 started an ephemeral Codex thread. The successful sibling was
deleted after handoff. That execution cannot supply a resumable thread for a
repair trial. Protocol v5 carries no thread or turn identity in its receipt.

The native Codex 0.179.0 experimental JSON schema exposes `ephemeral` on
`thread/start`, `threadId` and `cwd` on `thread/resume`, and
`environments` on `thread/settings/update` and `turn/start`.
`thread/resume` has no `environments` field. The pinned cold-resume handler
loads persisted history through its ordinary thread startup options. The
operator verified cold resume and remote executor rebinding after the original
executor had been removed.
[Pinned thread protocol](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/app-server-protocol/src/protocol/v2/thread.rs)
[Pinned cold-resume handler](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/app-server/src/request_processors/thread_processor.rs#L4470-L4484)

### Standalone operator probe

Run this from the reviewed development checkout as the dedicated non-root
broker account. Use the pinned OpenSandbox 1.3.1 Docker/Execd service, workload
image and access controls from the [operator runbook](opensandbox-operator-broker.md).
The workload image also needs `cmp` for the exact-byte acceptance cases.
Root must confirm the dedicated service and private state have no competing
admissions. Use a separate broker-owned `0700` state directory and a separate
broker-owned `0700` authenticated Codex home reserved for this trial. Keep its
config free of project trust, hooks, connectors and custom executors. Use a
restricted lifecycle key file and service-manager cgroup cleanup with time for
the broker's 25-second containment window. Leave `AUTO_CODER_CHANNEL` unset.

```sh
"$CHECKOUT_VENV_PYTHON" .agent-tmp/3502-cold-resume/opensandbox_cold_resume_probe.py \
  --state-dir "$PROBE_STATE_DIR" --codex-home "$PROBE_CODEX_HOME" \
  --codex "$NATIVE_CODEX_BIN" --model "$PROBE_MODEL" \
  --opensandbox-origin http://127.0.0.1:8090 \
  --api-key-file "$LIFECYCLE_KEY_FILE" --image "$FIXTURE_IMAGE_DIGEST" \
  --port-min 40000 --port-max 60000 \
  --advertised-endpoint-host "${EXECD_ADVERTISED_HOST:-localhost}" \
  --job-seconds 180 --retain-failed-sandboxes
```

The command creates its own synthetic local fixture with no Git remote. It
uses the broker's lifecycle, execution lease, Execd transport, pinned source
pack, protected baseline and acceptance tests, and sparse artifact collection.
Its in-process verifier replaces the Unix socket worker handoff for this trial.
It checks the sole changed file's path, mode, exact bytes and digest before
allowing ordinary authenticated deletion. Phase two uses the accepted first
edit as its new source revision and a separate independent acceptance case.
The probe keeps the existing app-server's local executor disabled and retains
private Codex storage outside both siblings.

The first turn uses the verified `environment/info` workspace and the
explicit single environment from `thread/start`. If the start response
reports an environment selection, the probe checks it against that workspace.
The first `thread/read` follows turn completion, when the rollout must
exist. The second phase still reads back history and the newly bound
executor before sending its turn.

Check the printed directory's `trial.jsonl` for `passed`, two distinct
`sandbox_deleted` records, the same thread ID and two distinct completed turn
IDs. The first `app_server_stopped` and `sandbox_deleted` must precede
`cold_resume_history_verified`. For phase two, that record and
`executor_verified` precede the second turn. The completed lifecycle and
sparse artifact supply the evidence for tool execution. Model prose supplies
no acceptance signal.

A failure exits nonzero and leaves the last verified stage in
`trial.jsonl`. A cold-resume or rebind refusal therefore leaves no second
completed turn. App-server RPC rejection logs include the method, numeric
code when available and a fixed classification. Public agent messages use
the broker's existing redacted per-lease archive. The broker pauses a failed sibling and records its disposition
in `leases.sqlite`. If the lease remains active, containment was unresolved.
Keep the run directory intact and have the owner reconcile the exact journaled
identity or lease label using the authenticated lifecycle API. Use a new run
only after that reconciliation. The probe has no path to reuse an existing
sibling or resume after an ambiguous run.

Run the maintained app-server regressions with the repository test entry point.
The historical probe command above requires the operator's ignored probe
bundle, which is absent from a clean product checkout.

```sh
bash scripts/test.sh --ci-tests-only \
  tests/test_opensandbox_broker.py::test_codex_rpc_uses_matching_turn_status_independently_of_model_prose \
  tests/test_opensandbox_broker.py::test_codex_cleanup_and_partial_write_do_not_mask_original_failure
```

### Integrated development CI continuation

The Linux live probe verified two distinct completed turns on the same native
Codex thread. Both independently verified one-file deltas were accepted before
normal sibling deletion. The first app-server stopped and the first sibling
was gone before the second app-server resumed. The probe had no GitHub
publication.

The integrated trial covers one ordinary CI continuation on the exact initial
published head. The broker reserves one native session before launching the
first model and permits one continuation for that binding within 24 hours.
A consumed claim remains consumed on failure, timeout or an unknown response.
A moved head, an expired binding, a conflicting publication, or a second
repair request cannot start another model. Unscoped review and merge-conflict repair
defer while the exact PR selector is active.

1. Root prepares a **separate synthetic development repository and adopted
   test Issue** with an ordinary CI check and two tracked acceptance cases.
   The initial implementation must satisfy its pinned case. The CI check
   must expose a deterministic, repairable gap in the synthetic fixture.
   The second pinned case checks that correction independently. Keep both
   cases and the runner immutable across both turns. If requiring a failing
   baseline, arrange for each case to exit 1 on its own source revision.
   Check duplicate Issue/attempt/branch/PR ownership before dispatch.
2. Provision a fresh dedicated broker service, private state and private
   authenticated Codex home following the operator runbook. Pin the broker's
   Issue, image digest and initial source SHA. Add
   `--retain-codex-session --test-case "$ISSUE_TEST_CASE" --repair-test-case "$CI_TEST_CASE"`
   to the broker invocation. Keep `--retain-failed-sandboxes`.
   If selecting shorter jobs, set `AUTO_CODER_OPENSANDBOX_JOB_SECONDS` to
   the same value as the broker's `--job-seconds`.
3. On the isolated worker set the normal OpenSandbox socket, UID, image and
   exact Issue selectors. Also set
   `AUTO_CODER_OPENSANDBOX_SESSION_ISSUE="$FIXTURE_REPOSITORY#$FIXTURE_ISSUE"`.
   Leave `AUTO_CODER_CHANNEL` unset and disable auto-merge. Start only the
   exact Issue through the usual development Issue entry point with ordinary
   publication enabled. Use a separate trusted publisher that can access
   the broker socket. Keep GitHub credentials on that publisher.

   ```sh
   auto-coder process-issues --repo "$FIXTURE_REPOSITORY" \
     --only "https://github.com/$FIXTURE_REPOSITORY/issues/$FIXTURE_ISSUE" \
     --no-auto-merge --disable-webhook
   ```
4. Wait for the ordinary Issue finalizer to settle with `pr:<number>`.
   Compare the actual GitHub repository, PR number, head ref and head SHA
   with the completed `pr`, `association`, `commit`, `push` and
   `opensandbox_session` effects for the exact Issue job incarnation.
   Check the broker's private journal and independent deletion evidence.
   A pending association or binding supplies no repair authority.
5. After the ordinary CI observation reports the fixture failure on that
   exact head, set
   `AUTO_CODER_OPENSANDBOX_SESSION_PR="$FIXTURE_REPOSITORY#$FIXTURE_PR"`
   on the same development worker. Keep both session selectors active and
   run the exact PR through normal CI processing with automatic CI repair
   enabled. The normal CI job verifies the current PR and CI failure,
   fetches the exact head into its private workspace, and hands the pack
   to the broker. The existing repair finalizer publishes the accepted
   delta. Avoid force and manual ledger edits.

   ```sh
   auto-coder process-issues --repo "$FIXTURE_REPOSITORY" \
     --only "https://github.com/$FIXTURE_REPOSITORY/pull/$FIXTURE_PR" \
     --review-without-merge --no-auto-merge --disable-webhook
   ```
6. Verify the same GitHub PR has a new head whose parent is the initial
   published head and whose tree contains the exact repair. Check the
   normal repair artifact, commit, push and wake records. On the broker
   verify the private `codex_session` row contains one thread, distinct
   completed turn and sandbox IDs, and a consumed repair. Confirm actual
   sibling deletion separately. Public agent messages remain in the
   redacted per-lease archive. The worker receives no thread ID, rollout
   path, transcript or credentials from broker session storage.

Run the offline publication regression from the normal test wrapper:

```sh
bash scripts/test.sh --ci-tests-only tests/test_opensandbox_session_publication.py
```

The offline regression uses disposable Git repositories and synthetic
broker/GitHub boundaries through the Issue finalizer, CI admission and runner,
and repair finalizer. The integrated GitHub and live model trial requires
root's separate execution. Outliner #6297 remains unrecoverable.

## Verification

The operator runbook records the admitted revision, test exits, one-file
manifest and authenticated cleanup for the
[unpublished Outliner-tree development canary](opensandbox-operator-broker.md#recorded-outliner-tree-development-canary).

Run the offline worker and protocol regression with the locked development
environment.

```sh
uv sync --locked --dev --extra test
bash scripts/test.sh --ci-tests-only tests/test_opensandbox_broker.py tests/test_opensandbox_issue.py tests/test_issue_job_workspace.py tests/test_local_issue_destination.py tests/test_codex_exec_cloud_routing.py tests/test_unified_ordinary_backend_selector.py
uv run mypy --config-file pyproject.toml -p auto_coder
```

The offline fixture uses a Unix socket, a real pinned Git pack and a private
controller workspace. Its response is synthetic. The operator-owned service is
required for every live step below.

1. On uf, provision a dedicated broker instance with OpenSandbox 1.3.1, a
   verified image digest and a private route to Codex 0.179.0. Limit the
   instance to a synthetic fixture repository, its adopted specification and
   the worker UID. Give the fixture a deterministic failing test and a
   permitted one-file fix. Enable `--require-failing-baseline` on the broker
   for this canary. Set the four variables above for that Issue. Record
   the fixture's expected source SHA and the shared development checkout's
   status. Keep Beta and Release services outside the trial.
2. Use ordinary Issue admission to obtain the `LOCAL_ACCEPTED` job ID. In the
   isolated development harness, use the repository-bound
   `IssueJobRuntime.new_runner(capacity=1, job_ids=frozenset({job_id}))`,
   call `poll()`, then `close(wait=True)`. Leave downstream publication
   disabled for this harness. The normal daemon and target CLI can finalize,
   so use the scoped runner directly for this unpublished trial.
3. Using a real model, run the fixture's `bash scripts/test.sh <case>` in the
   sibling before and after the edit. Verify the failing and passing exit
   statuses, the exact source SHA, the non-root UID, absence of host mounts
   and credentials, and the single remote exec environment. Confirm that the
   broker invalidated its relay and that the sandbox is gone.
4. Read `LocalJobStore.get(job_id)` and its `get_result_artifact` before
   finalization. Require `DOWNSTREAM_EFFECTS_PENDING`, `COMPLETED` and a
   manifest with the verified source SHA and only the expected file change.
   Confirm the fixture remote has no new ref or PR and the shared checkout
   and channel configuration still match their pre-trial state.
5. Use independent fixture Issues for negative cases. Run one with an
   unavailable broker or failed sandbox and another with an empty result or
   an intentionally invalid synthetic response. Require a failed job and no
   completed result, no worker-local model call, and no publication. For a
   started sibling confirm cleanup separately from any returned output.

### Ordinary review correction on the selected PR

The selected development PR can also enter the ordinary local review
correction lane. Admission requires the exact local publication role, the
current adopted specification and scoped canonical findings tied to native
unresolved discussions. The normal review runner rechecks the PR head and
discussion digests after checkout and again at provider entry. It passes the
retained correction prompt to the broker and imports the verified delta into
its existing detached worktree. The normal review publisher owns the commit,
push and independent validation. A native turn completion alone cannot close
a discussion or approve a PR.

CI and review share the broker's atomic continuation claim. This version
supports either lane on the exact initial published head within the session
window. A further turn requires a durable successor proof linking the
ordinary repair publication and subsequent exact GitHub head to the prior
native turn. Until that proof is implemented, a moved head stays deferred.

The first ordinary OpenSandbox review derives a fresh scope from still-open
canonical blockers and a fresh native discussion read. It binds the exact
publication role, adopted contract, base and head, and each selected comment
and blocker revision. The runner recomputes that scope before broker entry.
A previous settled review is unnecessary. A missing discussion, changed
head, or stale canonical proof defers the correction.

The broker's single active durable lease reserves the continuation during
setup. It consumes the continuation immediately before writing
`thread/resume`, after native executor workspace verification. A definite
failure before that checkpoint leaves the session eligible for a separately
admitted repair after containment is reconciled. An active unresolved lease
blocks admission. After the checkpoint even a lost resume response remains
consumed. The broker never replays the same job and incarnation. The worker
currently treats a failed handoff generically; this change does not authorize
automatic worker retry or replay of an existing repair job.

The standalone probe sources, prompt and probe-only tests are disposable
operator material under ignored `.agent-tmp/3502-cold-resume/` in the development
workspace. They are excluded from the product change. The shared native
session implementation and broker regressions remain product code.
