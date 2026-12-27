# Development OpenSandbox Issue implementation

A development worker can select one exact ordinary Issue for the
`codex-opensandbox` route. The worker retains the normal adopted specification,
repository and destination checks, implementation slot, dispatch claim, private
Git workspace and publication finalizer. The dispatch claim pins the provider
across a worker restart. The built-in Codex backend, difficult and operator
routes, review, and Cloud continuation keep their current selection rules.

Set these variables on a dedicated Linux development worker with no
`AUTO_CODER_CHANNEL` value set in its environment.

| Variable | Value |
| --- | --- |
| `AUTO_CODER_OPENSANDBOX_ISSUE` | Exact canonical `owner/repo#number` for one fresh ordinary implementation |
| `AUTO_CODER_OPENSANDBOX_SOCKET` | Absolute pathname of the operator-owned Unix socket |
| `AUTO_CODER_OPENSANDBOX_BROKER_UID` | Numeric Linux UID of the trusted broker |
| `AUTO_CODER_OPENSANDBOX_IMAGE` | Operator-verified workload image reference with an immutable `@sha256:…` digest |

The broker is a separate trust boundary. The checkout supplies both the
Auto-Coder client and the [development broker and operator runbook](opensandbox-operator-broker.md).
The operator supplies the pinned sandbox and Execd images, authenticated
OpenSandbox service, and broker-owned Codex authentication. The socket is
private to the configured worker and broker principals, who verify kernel
peer credentials before exchanging the fixture request.

## Broker protocol v2

There is one request and at most one response per Unix stream connection. Each
frame is an unsigned four-byte big-endian byte count followed by a UTF-8 JSON
object. Deploy the worker and broker from the same candidate revision. The
request frame is limited to 86 MiB. The worker does not retry after disconnect, timeout, or ambiguous
delivery. The broker must accept at most one execution per
`(job_id, execution_incarnation)` and enforce the lease independently of the
client connection.

- The request carries `protocol` (integer 2), `job_id`,
  `execution_incarnation`, `repository`, `issue_number`, `source_commit`,
  `work_branch`, `image`, `lease_seconds` (900), `prompt` (up to 256 KiB), and
  `source_pack`. The worker uses objects from its fresh workspace fetch and
  packs only the pinned commit, the exact trees it references, and their
  blobs, up to 64 MiB before encoding. The pack contains no ancestor commits.
  The source is limited to 20,000 Git tree entries and 256 MiB of expanded
  blobs. No remote URL, workspace path, Git configuration, untracked files,
  or ambient credentials are sent as transfer fields.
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
  confirms both effects before setting `cleanup_confirmed: true`. On lost
  client, failure or broker restart, an independent lease and cleanup path
  must revoke access and destroy the sibling. A job response cannot attest
  its own UID, image, source verification or cleanup.
- The response echoes `protocol`, `job_id`, `execution_incarnation`,
  `source_commit` and `image` from the verified execution. Acceptance requires
  `status: "completed"`, integer Linux `uid` greater than zero,
  `cleanup_confirmed: true` and `turn_completed: true`. The broker requires
  completion of the admitted Codex turn, a nonempty verified file delta and
  the operator-selected acceptance test to pass. The worker allows up to
  8 MiB for the response and up to 30 seconds beyond the lease for cleanup
  readback.
- `changes` contains between 1 and 512 entries with at most 5 MiB of changed
  file contents in total. The broker compares bounded path, Git mode, size
  and digest metadata before retrieving only changed regular files. It checks
  their size and digest against the quiesced checkout. A regular-file addition or
  replacement is `{"path":"relative/file","data":"<base64>","executable":false}`.
  A deletion is `{"path":"relative/file","delete":true}`. The worker validates
  the whole file list before copying bytes to its private workspace. It checks
  for path traversal, Git metadata, symlinks, special files, duplicate or
  conflicting paths, malformed data and no-op edits. Ignored and disposable
  additions cannot enter a successful manifest. The first slice handles
  regular-file edits only. A rejected import can leave files in the private
  diagnostic workspace, which has no completed result for publication.
- The result enters the existing filesystem-derived manifest, source,
  incarnation, ownership and publication checks. Raw job diagnostics and prose
  do not enter publication. A generic controller summary accompanies the
  validated changes. A missing broker, failed job, missing cleanup receipt or
  invalid or empty result never starts a second provider.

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
