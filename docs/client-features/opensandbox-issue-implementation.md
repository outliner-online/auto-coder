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
path, a provisional result, acknowledgment, completion receipt and final
confirmation. Control and file headers use a four-byte big-endian byte count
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
  environment explicitly in `thread/start` and `turn/start`. Verify matching
  official stable [Codex packages](opensandbox-operator-broker.md#codex-runtime-compatibility)
  on both sides and disable controller command fallback with
  `CODEX_EXEC_SERVER_URL=none`. Any relay must be bounded to that job's
  exec-server and authenticate with a fresh job-scoped bearer. Keep lifecycle,
  GitHub and model authentication on the trusted side. No host command proxy or
  ambient command fallback is part of this protocol.
- The trusted broker checks model completion, source identity at return, and
  the end of all command writers before collecting the sparse set of changes.
  It revokes the job transport and preserves redacted public Codex output
  outside the sibling. On success, failure, expiry or disconnect, the broker
  requests an authenticated pause and verifies the exact sibling's identity
  and `Paused` state. Unresolved containment blocks further admission across
  restart. A job cannot attest its own UID, image, source or containment.
- The response echoes `protocol`, `job_id`, `execution_incarnation`,
  `source_commit` and `image` from the verified execution. Acceptance requires
  a provisional header with a non-root Linux `uid` and verified turn completion,
  followed by a matching `status: "completed"` receipt. The broker requires
  completion of the admitted Codex turn, a nonempty verified file delta and
  the operator-selected acceptance test to pass. Socket I/O is bounded by
  the worker lease plus a 30-second allowance. The broker bounds upload
  intake, execution, authenticated pause, and result delivery.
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
  receipt's second challenge followed by EOF lets the broker record an
  accepted handoff. Essential evidence is already durable at that point.
  The broker records `accepted-retained` only after confirming pause.
  Failed and unconfirmed handoffs stay `retained` for investigation after
  pause. This development route cannot resume, reuse or delete a sibling.
  Accepted siblings await separate cleanup after verified merge.
- The result enters the existing filesystem-derived manifest, source,
  incarnation, ownership and publication checks. Raw job diagnostics and prose
  do not enter publication. A generic controller summary accompanies the
  validated changes. A missing broker, failed job, missing completion receipt or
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
   verified image digest and matching official stable Codex packages. Limit the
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
   broker invalidated its relay, preserved redacted output, and recorded
   `accepted-retained` for the exact paused sibling after acknowledgment.
4. Read `LocalJobStore.get(job_id)` and its `get_result_artifact` before
   finalization. Require `DOWNSTREAM_EFFECTS_PENDING`, `COMPLETED` and a
   manifest with the verified source SHA and only the expected file change.
   Confirm the fixture remote has no new ref or PR and the shared checkout
   and channel configuration still match their pre-trial state.
5. Use independent fixture Issues for negative cases. Run one with an
   unavailable broker or failed sandbox and another with an empty result or
   an intentionally invalid synthetic response. Require a failed job and no
   completed result, no worker-local model call, and no publication. For a
   started sibling confirm pause, diagnostic retention and availability of
   any public output. Exercise lease expiry and a rejected handoff separately.
