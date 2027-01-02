# Development OpenSandbox Issue implementation

A development worker selects OpenSandbox through the repository's effective
backend settings. Choose `codex-opensandbox` directly or use a named alias.

```toml
[backend]
order = ["isolated"]

[backends.isolated]
backend_type = "codex-opensandbox"
```

Use the existing `[backend_with_high_score_cloud]` policy for fresh difficult
Issues. The high-score order is independent of the ordinary pool for every
provider, including OpenSandbox. Explicit difficult operator retries require `codex-exec-cloud` under
the existing retry contract. Dispatch checks the effective provider again
after selection. A queued Cloud job whose alias changes providers stays
pending until its Cloud alias is restored.
The worker uses the common
adopted specification, destination, implementation slot, dispatch claim,
workspace and publication finalizer. The dispatch claim pins the provider
and alias for admitted work across configuration changes and worker restarts.
The former trial Issue and PR environment selectors have no effect.

An ordinary operator retry uses the generated implementation attempt ID in
its existing work branch. The broker and retained publication bind that
exact branch. A confirmed fixture scope exclusion before handoff lets the
next eligible supervised candidate take the retry. A worker with
`AUTO_CODER_CHANNEL` set also declines OpenSandbox before handoff using the
existing development-worker requirement. Invalid local broker settings
also decline before handoff, including a lease outside the supported range.
Before offering work, dispatch checks that the ranked OpenSandbox alias is
still enabled in the effective ordinary or independent high-score pool that
selected it. Established work continues under its recorded owner. An unavailable scope read defers dispatch before transfer, and uncertain
execution delivery keeps the existing owner.

Provision the following transport settings on a dedicated Linux development
worker with `AUTO_CODER_CHANNEL` unset. The broker independently authorizes
the fixture repository, Issue, source revision and image.

| Variable | Value |
| --- | --- |
| `AUTO_CODER_OPENSANDBOX_SOCKET` | Absolute pathname of the operator-owned Unix socket |
| `AUTO_CODER_OPENSANDBOX_BROKER_UID` | Numeric Linux UID of the trusted broker |
| `AUTO_CODER_OPENSANDBOX_IMAGE` | Operator-verified workload image reference with an immutable `@sha256:…` digest |
| `AUTO_CODER_OPENSANDBOX_JOB_SECONDS` | Optional lease length matching broker provisioning |

Synchronous review and generic PR repair continue to use their existing
backend policies. `create-feature-issues` and `fix-to-pass-tests` omit
OpenSandbox from their synchronous backend lists. Keep a synchronous
candidate in the inherited policy or use the existing dedicated synchronous
settings for those operations. A correction to a retained OpenSandbox
implementation uses its exact publication and broker-owned session.
A queued CI repair checks the confirmed local product PR role for its
original provider before workspace preparation. A provider mismatch or
unavailable provider evidence defers checkout and CI-log collection, including
while publication checkpoints are still pending. A recorded session binding
also prevents a generic CI editor from starting while the dispatch read is
unavailable. Continuation requires the original provider's authority.

The broker is a separate trust boundary. The checkout supplies both the
Auto-Coder client and the [development broker and operator runbook](opensandbox-operator-broker.md).
The operator supplies the pinned sandbox and Execd images, authenticated
OpenSandbox service, and broker-owned Codex authentication. The socket is
private to the configured worker and broker principals, who verify kernel
peer credentials before exchanging the fixture request.

## Broker protocol v6

Each Linux Unix stream connection carries one request and, on the normal
path, a provisional result, acknowledgment, completion receipt and final
confirmation. Control and file headers use a four-byte big-endian byte count
followed by UTF-8 JSON. Deploy the worker and broker from the same revision.
The broker authenticates the worker UID and accepts at most one execution per
`(job_id, execution_incarnation)`. It enforces the lease independently of the
client connection. The worker does not retry ambiguous delivery.

- Before transferring a new Issue job, the dispatcher can ask the authenticated
  broker whether its existing repository, Issue and image pins cover
  that target and whether its deployment accepts continuous assignments. The `issue_scope` query sends no prompt or source pack and
  reserves no execution. A confirmed exclusion lets the dispatcher consider
  the next configured candidate. An unavailable scope read defers the same
  attempt before provider entry.
- The request header carries `protocol` (integer 6), `job_id`,
  `execution_incarnation`, `repository`, `issue_number`, `source_commit`,
  `work_branch`, `image`, `lease_seconds` (7260 by default), `prompt` (up to 256 KiB) and
  `source_size` (positive integer). Exactly that many raw pack bytes follow.
  The worker packs only the admitted commit and its exact trees and blobs from
  its fresh workspace fetch. It stages the pack on private disk, sends it in
  chunks, and the broker stages and uploads it as a scoped multipart file.
  No ancestor commits, remote URL, workspace path, Git configuration,
  untracked files, or ambient credentials are transferred.
- The broker verifies the image against its own allowlist and resolves the
  authenticated OpenSandbox lifecycle call to that digest. For implementation it creates a fresh,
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
- For an initial Issue implementation, the broker can send a `status: "started"`
  header before the result. It echoes the job, execution incarnation, source and
  image and carries the model confirmed by the native Codex thread. The broker
  sends it after the matching `turn/start` reply identifies an in-progress turn.
  The worker uses this evidence for the shared Issue start comment and execution
  trace. When the reply supplies a valid turn ID without in-progress evidence,
  the broker proceeds with completion checks and omits the start header.
  This frame contains no thread transcript or credentials.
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
  followed by a matching `status: "completed"` receipt. The provisional header
  carries the redacted final agent message from the admitted thread and
  completed turn. An explicit final answer takes precedence over phase-less
  messages. An empty final answer fails the handoff. Redaction masks credentials
  across line breaks and preserves those breaks for terminal validation.
  An exact terminal `CANNOT_FIX` can return an empty delta
  after the same verified collection and receipt exchange. For Issue
  implementation, CI repair, and review correction refusals, the broker checks
  protected paths and verifies any tentative edits before handing off the
  refusal without post-edit acceptance.
  A valid `ACTION_SUMMARY:` for an initial Issue implementation can accompany
  an empty delta after the configured acceptance test passes and the snapshot
  still matches. A successful summary with changes also requires passing
  acceptance. An explicit CI `NO_CHANGE` with a verified empty delta settles
  as no change. An empty CI delta without that declaration settles as
  `CANNOT_FIX`, preserving the terminal text. A completed empty review
  correction reaches the ordinary no-change handler after source, harness,
  and collection checks. Changed review results other than an exact
  `CANNOT_FIX` require acceptance and an unchanged post-test snapshot.
  Socket I/O is bounded by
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
  For review and CI correction the worker waits for the exact final retention
  receipt after sending the second challenge response. If that receipt is lost,
  the worker reconnects to read the accepted paused lease by the original
  challenge and execution identity. This read can confirm an already accepted
  turn after broker restart. A missing acknowledgment leaves the turn
  ineligible as a predecessor. An unavailable readback leaves the worker
  result indeterminate.
  Failed and unconfirmed handoffs stay `retained` for investigation after
  pause. Only the currently admitted repair can resume the accepted sibling.
  [Verified merge](opensandbox-retained-merge-evidence.md) governs deletion.
- The ordinary Issue result parser receives the terminal text. It records a
  genuine `CANNOT_FIX` as a refusal without producing a publication manifest.
  A valid `ACTION_SUMMARY:` and verified delta enter the existing
  filesystem-derived manifest, source, incarnation, ownership and publication
  checks. An empty delta enters ordinary no-change verification and settlement
  without a commit, push or product PR. The manifest records durable session
  selection separately from the summary. An invalid summary fails the ordinary
  parser. Partial agent output, commentary, tool output and broker diagnostics
  stay outside the terminal response. A failed invocation or handoff never
  starts a second provider.
- CI and review continuation share the same verified terminal response.
  Both consumers settle `CANNOT_FIX` without publication, even when the handoff
  includes verified tentative edits.
  The review job retains the terminal response in its private result artifact.
  A completed empty review correction follows ordinary local no-change
  handling. The broker retains the exact same-head turn in native history
  without a PR publication. Scoped verification reports the correction as
  unverified at the unchanged head and suppresses a repeat reviewer invocation
  there. A later head can receive independent verification under the existing
  local rules. Changed review results follow ordinary commit, publication and
  verification checks. Missing completion or a failed collection leaves an
  indeterminate correction, with no completed terminal response.

Deploy matching v6 worker and broker code together. Existing checkpointed v5
Issue manifests retain their session selection for publication recovery.

## Remaining capacity boundaries

The operator must supply a [workload profile and shared host budget](opensandbox-operator-broker.md#workload-resources-and-host-capacity)
for creation and retained repair. An unavailable reservation or inconsistent
effective limits fail the existing handoff. Worker job counts alone cannot
establish host capacity. Resource settings and cgroup evidence stay private
to the broker.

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

The historical standalone cold-resume probe showed that Codex could
restore a persisted rollout with a different executor. That unpublished
probe used two disposable siblings. It supplies no evidence of retained
sibling continuity. The integrated development route below requires one
physical sibling with two separate execution leases.

A broker provisioned with session retention confirms `durable_session: true`
in the provisional implementation result. The worker records the session
binding through the Issue finalizer. A repair request carries
`durable_session: true` and the exact initial publication. The broker starts a persistent thread and keeps
the rollout in its private Codex home. Before sending a correction it
verifies the remote workspace, resumes the original thread, checks its
exact completed history, sets the new executor with
`thread/settings/update`, and reads back the singleton binding. After the
turn it checks the same binding, thread and complete two-turn history.
A missing rollout, conflicting identity or ambiguous response fails the
request. The worker has no fallback provider.

### Integrated development CI continuation

The original binding and first continuation have a 24-hour admission
window. Once a repair has a verified publication, further independently
admitted CI or review corrections can resume the same assignment until merge.
An uncertain resume stays spent. Unscoped review defers for a verified retained PR owner. Ordinary [merge conflict handling](merge-conflict-handling.md)
can use the original retained session when its publication is verified.
[Continuous assignments](opensandbox-continuous.md) use the same conflict
job with the existing broker admission and native history.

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
3. On the isolated worker configure the socket, UID and image, and choose
   `codex-opensandbox` in the fixture repository's backend configuration.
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
   Check the broker's private journal for accepted retention and verify
   the original sandbox ID and paused state independently.
   A pending association or binding supplies no repair authority.
5. After the ordinary CI observation reports the fixture failure on that
   exact head, run the exact PR through normal CI processing with automatic
   CI repair enabled. The normal CI job verifies the current PR and CI failure,
   fetches the exact head into its private workspace, and hands the pack
   to the broker. The existing repair finalizer publishes the accepted
   delta. Avoid force and manual ledger edits.

   ```sh
   auto-coder process-issues --repo "$FIXTURE_REPOSITORY" \
     --only "https://github.com/$FIXTURE_REPOSITORY/pull/$FIXTURE_PR" \
     --review-without-merge --no-auto-merge --disable-webhook
   ```
6. Verify the same GitHub PR has a new head whose parent is the admitted
   repair head and whose tree contains the exact repair. Check the
   normal repair artifact, commit, push and wake records. On the broker
   verify the private `codex_session` and `leases` rows identify one thread, distinct
   completed turn IDs, identical sandbox IDs, a consumed repair and a
   matching publication receipt. Check the accepted repair lease and
   authenticated pause. Leave the sibling in place until verified merge.
   Public agent messages remain in the
   redacted per-lease archive. The worker receives no thread ID, rollout
   path, transcript or credentials from broker session storage.

Run the offline publication regression from the normal test wrapper:

```sh
bash scripts/test.sh --ci-tests-only tests/test_opensandbox_session_publication.py
```

The offline regression uses disposable Git repositories and synthetic
broker/GitHub boundaries through the Issue finalizer, CI admission and runner,
and repair finalizer. Live verification requires separate operator
evidence. The operator reported an initial Outliner #6324 publication and
a first correction at `8ec07013` on the original thread and physical sibling.
The product test still failed. That observation establishes neither product
acceptance nor merge cleanup. Outliner #6297 remains unrecoverable.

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
   for this canary. Configure the transport and choose the backend for the fixture repository. Record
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
   unavailable broker or failed sandbox and another with failing acceptance
   on unchanged files or an intentionally invalid synthetic response. Require a
   failed job without a completed result, worker-local model call or publication. For a
   started sibling confirm pause, diagnostic retention and availability of
   any public output. Exercise lease expiry and a rejected handoff separately.

### Exact CI diagnostics for the continuing session

The selected development PR uses the [shared durable CI diagnostics](ci-repair-focused-verification.md#shared-diagnostics-for-cloud-and-opensandbox).
After source export the controller rechecks effective run identities, the live
PR target, and a fresh CI observation for the same admitted failure identities.
A changed or unverifiable selection stops the broker handoff. The evidence is
delivered as one untrusted JSON record in the existing session continuation.
The sibling needs no additional network access, files or credentials.

Run the offline regressions with the repository wrapper.

```sh
bash scripts/test.sh --ci-tests-only tests/test_opensandbox_ci_diagnostics.py tests/test_gh_cache_attempt_logs.py tests/test_opensandbox_session_publication.py
```

The Outliner #6324 replay uses the recorded head, run 52705632797, job
identities and excerpts from the three native job logs. REST fields absent
from the capture and the session binding are test fixtures. The replay
inspects the serialized continuation request without running a model.
Job 163117455858 shows a click timeout on an invisible empty span.
Jobs 163126070261 and 163126070263 show aggregate failure only. This test
does not establish a successful repair or a new publication.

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

After exporting the source pack, the worker rechecks the publication,
adopted specification, open PR, head, base and selected route before sending
a repair. CI requires the same failing checks and attempts under a fresh
read. Review requires the same canonical blockers and unresolved discussion
content. A failed check leaves the broker continuation unspent.

Changing the configured default leaves an OpenSandbox Issue publication
with its original owner. Both local and Cloud conflict admission and
queued local execution check durable ownership. A local publication role
whose job evidence is missing also blocks fallback pending reconciliation.
Ownership evidence alone never authorizes resumption.

CI, review, and merge-conflict editing share the broker's atomic continuation
claim and the same [publication and repair source](#first-repair-after-a-direct-branch-advance).
For merge conflicts the controller exports the staged merge tree and
revalidates the current base branch tip after export. The broker takes its
before-edit snapshot from that tree. The shared PR repair publisher records
the exact resulting head for any completed continuation it publishes.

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

### Operator follow-up in the retained PR session

Use the latest settled PR repair job ID and the existing targeted command.
The instructions file can be replaced with `-` to read from stdin.

```sh
auto-coder --force process-issues --repo "$repository" \
  --only "https://github.com/$repository/pull/$pr" --retry --no-auto-merge --disable-webhook \
  --cloud-followup "$repair_job_id" "$instructions_file" --result-file "$receipt"
```

The PR must still be open at the repair's verified resulting head and exact
base, with fresh CI failure authority on that revision. A published review or a
completed no-change review with accepted retention can supply the settled
predecessor for this CI repair. Use ordinary
review admission for review-only findings and ordinary CI admission to evaluate
a direct-child head. An empty CI turn settles as explicit `NO_CHANGE` or
`CANNOT_FIX` and keeps its place in native history. Ordinary processing defers
the same head, base and failure evidence. An operator can reuse still-current
failure evidence after a settled empty `CANNOT_FIX`. A prior `NO_CHANGE` consumes
that failure evidence. Operator admission checks the retained history before
reservation, and provider entry repeats that check. Ordinary admission checks
for settled `NO_CHANGE` evidence in the reservation transaction, including
operator turns whose durable attempt identities differ from ordinary jobs.
A fresh Actions attempt remains eligible for ordinary admission. Publication
of file changes requires the configured acceptance tests and exact-head checks.

The recorded PR owner and original broker route determine the continuation
even after the ordinary default backend changes. An explicitly disabled
recorded backend blocks the command. The broker verifies the ordered history
and resumes the original assignment and native thread.
The operator instructions become part of one durable successor job. Repeated
delivery of the same command reports the retained attempt. A published repair
still requires fresh PR validation. This command shares admission, execution
and publication with the [Cloud PR CLI](codex-exec-cloud.md#operator-follow-up-for-a-stopped-pr-ci-repair).

## Retained sibling identity

An initial Issue publication can bind the accepted retained sibling's native
session. On an eligible ordinary review or CI repair, the broker claims a new
exclusive lease for that same lifecycle identity. It verifies paused and
running readbacks, authenticates Execd with the capability kept only in the
private broker journal, and checks the root-owned instance marker before
stopping prior workload writers. It prepares the verified PR head in a fresh
checkout subdirectory of the original sibling and registers a fresh remote
executor bearer. Native history verification still precedes the repair turn.
An uncertain lifecycle resume blocks admission until reconciled. This path
requires the dedicated Docker backend with in-place unpause semantics.
Older sibling records without the private capability or instance marker
cannot continue. There is no replacement fallback and no cross-job return.
Keep the broker available for [merge reconciliation](opensandbox-retained-merge-evidence.md),
which uses the recorded publication and session binding.
Unpublished work and diagnostic siblings remain paused for investigation.

## First repair after a direct branch advance

The original implementation job, incarnation, source revision, PR, branch
and published head remain fixed. The controller matches the completed
commit, push, association, PR and session effects to one settled Issue job
and the confirmed implementation role. It checks the same adopted contract,
native open PR, repository, head branch, base and current revision. Review
findings or failed CI must authorize that exact current revision.

A different head is eligible only for a single nonempty direct child of the
publication. The worker reads the uncached native comparison between the
two full SHAs, including counts, base, merge base, sole parent and tree.
It checks the fetched Git commit header and compares both trees locally.
A formatter's name, message or textual patch supplies no permission.
The authenticated worker sends the original binding in `repair`, the current
head in `source_commit`, and for this case the native `successor_tree` and
Git-derived `successor_paths`. The broker refuses changes to protected test
inputs. The shallow pack still carries only the admitted snapshot. The fixed
payload checks the raw parent and tree again before checkout and applies
the ordinary harness, scan and acceptance rules to that snapshot.

The worker rechecks authority after export. A stale target or changed
ownership blocks publication. The controller uses its ordinary conditional
push on the admitted head. Only after durable send entry may readback
observe the exact controller candidate on the same branch within the
development revision fence. This grants no edit or merge authority. The
broker matches the admitted head on the accepted repair lease before
recording the resulting commit. A stale predecessor, a merge commit as input,
missing evidence or a conflicting receipt cannot advance the session.

## Subsequent CI and review corrections

Each correction requires a new ordinary admission on the open PR. Use the
same broker route, state directory, Codex home and paused
sibling. Keep the selected PR revision exact. Wait for complete current CI
evidence or actionable scoped review findings, then use normal PR processing.
An earlier failing check or workflow attempt cannot authorize another CI turn.
The broker never polls CI or schedules a follow-up.

The worker reconstructs ordered `repair_history` from settled jobs for this
PR and adoption. Each entry carries the existing repair publication fields.
CI requires the exact claim, result artifact, commit parent, push and wake.
Review requires the retained attempt, entered send and published result.
The broker compares every entry with its own journal before attachment.
The latest result replaces the initial SHA only as the comparison parent.
A direct advance still needs the native comparison, raw Git object, changed
paths and protected-input checks. The `repair` binding never changes.

Each lease records the predecessor, admitted head, any successor tree,
generation spent at resume, native turn and controller publication receipt.
The private Codex rollout must contain the entire ordered completed history
before the turn and exactly one new turn afterward. Missing or additional
turns stop the assignment. A lost publication acknowledgment can reconcile
the exact same candidate after fresh authority and PR readback. This cannot
start a new turn or repeat a push. Independent validation still owns review
closure and normal CI and merge gates still apply.

On opening a journal with the exact existing resource profile, the broker
adds generation fields to the existing leases in
one transaction. A journal without the required profile remains ineligible.
A consumed first repair with matching lease, sandbox and
lifecycle label retains its original turn and receipt. Its legacy row remains
available for comparison. A spent session without complete evidence stays
blocked. Do not clear `used`, replace the journal, or start a new thread.
The `used` value counts spent native resumes, including an unresolved last
one. Deploy matching broker and worker code together.

For live qualification, first verify diagnostics and dependency stock on the
affected revision with adequate resources. Use only a genuine subsequent
failure or finding and check the full history, new parent and publication
against the native PR. The offline fixture exercises this handoff without
dispatching a model or writing to GitHub.
