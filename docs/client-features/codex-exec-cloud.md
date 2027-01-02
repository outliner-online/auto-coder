# Running Codex Cloud with `codex-exec-cloud`

Select `codex-exec-cloud` in the ordinary backend pool for hosted work that
returns to Auto-Coder's checkout. Ordinary requests run a fresh
`codex exec --cloud --json -` process. Explicit continuation runs
`codex exec --cloud --json resume <thread-id> -`. Both wait for the result.
Auto-Coder owns review, final publication commits and PR publication.

## Setup

Use a Codex CLI that supports `exec --cloud` (tested with 0.175.0), a ChatGPT
login and Cloud access to the repository. Check `codex login status` and
`codex exec --help` as the worker user. The ordinary supervised execution
requirements, including the non-root worker and the target test script for
edits, still apply.

For direct selection in `~/.auto-coder/llm_config.toml` use this configuration.

```toml
[backend]
order = ["codex-exec-cloud"]
```

For a named configuration, select the alias instead.

```toml
[backend]
order = ["hosted"]

[backends.hosted]
backend_type = "codex-exec-cloud"
timeout = 1800
# model = "..."                     # Optional model supported by Cloud
```

For fresh managed Issues labeled `difficult`, list the alias in the
high-score Cloud pool. This selection is independent of the ordinary order.

```toml
[backend_with_high_score_cloud]
order = ["hosted"]
```

The alias needs an enabled backend and an explicit environment in the
repository override below. Quota ranking still applies. Without an eligible
candidate, the configured pool defers before submission. A selected native
alias uses the supervised Issue job and its active execution. Queue acceptance
alone does not establish a Cloud start. This selection grants no retry authority.

For Issue implementations, the worker re-reads the durable job after the
provider-entry checkpoint. Only the entry flag may differ from the authorized
workspace record. The Cloud client checks the resulting job, execution owner,
source and workspace again before submission. A mismatch stops dispatch.

For managed staging pushes, explicitly set the environment for the admitted
backend in `~/.auto-coder/<owner>/<repo>/llm_config.toml`, for example

```toml
[backends.hosted]
environment_id = "<saved environment reference>"
```

The client checks the current repository override before preparing delivery
and passes the saved reference unchanged via `--env`. Use the complete
workspace-qualified reference from the saved environment inventory when the
inventory supplies one. A short suffix was rejected before thread start with
Codex CLI 0.179.0. Global defaults, another repository or alias, and blank or
stale bindings cannot authorize a push.

For standalone and historical patch submissions without a saved environment,
the CLI infers the GitHub project from the
caller's origin. Auto-Coder supplies a temporary Git URL rewrite inside
the supervised process because the private clone normally points at a
local path. Neither checkout's remote is changed. Use a saved environment
for origins that cannot be mapped to a GitHub project.

The legacy `codex-cloud` backend still runs `codex cloud` and requires an
older CLI. To run both during migration, leave the older `codex` on PATH
and set `AUTOCODER_CODEX_CLI` to the absolute path of the new executable for
the Auto-Coder process. This override also affects Codex prerequisite checks.
Do not copy legacy task IDs, best-of-N attempts or local sandbox flags into
the new configuration. The CLI uses its saved ChatGPT credentials. Raw CLI
option lists and multiple attempts are rejected.

## Replacement specifications

After a settled implementation and a new adoption, the ordinary worker uses
the current repository's ranked backends. For a fresh automatic successor
that reaches the legacy backend, the worker first runs
`codex cloud exec --help` on PATH without a prompt. A failed help command
leaves that candidate unsubmitted. The existing dispatch guard can then
try the next eligible configuration for the same logical attempt. With
only the unsupported legacy route, work defers. Configure
`codex-exec-cloud` and its repository environment for the hosted route.

For a difficult Issue, the automatic replacement uses the configured
high-score pool. The implementation service checks the settled predecessor
and binds the owned successor request to the new adoption. The supervised
adapter rechecks the durable request and exact active execution before
transferring the job. A manual request or a matching request name alone
cannot authorize this transfer.

A new hosted job starts in its own workspace and requests a fresh thread.
The old result stays bound to its original adoption. A failed help check
today cannot establish whether a previous submission reached Cloud.
Missing task IDs after a send and unresolved provider entries continue
to suppress replacement work.

## Results and limits

The CLI receives the prompt on stdin. Normally a successful exit, a thread identity,
a completed turn and a final assistant message are required. Intermediate
messages, command output and a thread ID alone cannot complete a job. The
thread ID identifies the accepted Cloud session. Ordinary invocations still
start fresh, including after a failed or interrupted call. A local timeout does not establish remote
cancellation. Inspect the Cloud thread before manually retrying uncertain work.

### Managed Git delivery

New durable Issue implementations, review corrections and CI corrections use the existing GitHub connection.
The controller checks the bound repository, workspace, owner and current
source branch. An Issue's final work branch must still be absent. The agent
must create one commit directly on the supplied source and push it once,
to a new `refs/heads/auto-coder/staging/<digest>` branch.
The digest binds the job, incarnation and execution ID from the start receipt.
The controller checks absence before submission. The agent must also check
absence before pushing. These checks are advisory for concurrency. The single
push uses `--force-with-lease=<reserved-ref>:` with an empty expected value,
so the server must create the ref from absence. Only a new-ref porcelain
result qualifies for a receipt. Refuse collisions and up-to-date results
without retrying.

Controller checks authenticate acceptance of the staged result. They cannot
constrain arbitrary writes by the Cloud actor or prove which actor sent a
push. Deployment must already scope that actor's permissions appropriately.
This transport changes no permissions, credentials or branch rules.

A fresh managed Issue push uses the checkout Cloud provides as the initial
working directory. The client supplies the repository-specific environment.
The `codex exec --cloud` entry point has no verified exact-revision selector,
so the prompt requires one observed read-only shell preflight before task
work. When the platform starts the shell inside a worktree, the preflight
uses that worktree's Git root. From the standard `/workspace` parent with no
`.git` entry, it may enter only `/workspace/<owner>/<repository>` using the
admitted repository identity. The selected child must be a Git root and its
path must contain no symlink components below `/workspace`. The preflight
then verifies that both effective origin URLs equal the canonical
`https://github.com/<owner>/<repository>.git`, HEAD is the exact admitted
commit, and Git reports a clean worktree and index. The controller verifies
the authoritative source ref independently. Cloud may expose that commit on
a workspace-local branch such as `work` or on detached HEAD. Staged, unstaged
and untracked changes or status warnings stop setup. The preflight suppresses
raw Git diagnostics and uses no optional Git locks. After it passes, the
agent works directly from the verified HEAD in the same root throughout
the turn. A mismatch, unavailable checkout or denial ends the attempt with
`CANNOT_FIX`. The agent does not fetch, search for a checkout, repair the
workspace or retry setup. Other starting locations require an existing worktree.
A fresh read-only measurement should capture the completed shell command, its
exit status, and the verified root, SHA, origin and clean-state result
from that command. Record the controller's admitted source ref separately. A refusal without a tool execution leaves the Git checks
unobserved. A thread start or a successful no-op only establishes dispatch.

Same-thread Issue follow-ups, CI corrections and review corrections still
create and enter a fresh scratch directory before the first Git command. They
initialize Git there, configure only the canonical origin, fetch the named
source ref, require its tip to equal the bound SHA and verify detached HEAD
before editing. Follow-ups also require the exact tip in the joint fetch of
source and staging and in remote readback. The finalizer rechecks the bound
source before new commit, push and PR effects. A missing or changed tip blocks
new effects without clearing prior dispatch receipts. For Issue pushes, late
native history is diagnostic only and cannot authorize publication.

Issues use the admitted implementation target.
CI and review corrections use the admitted PR head. CI's combined head and
base evidence and the Issue's remote-tracking ref stay in controller storage.
The [shared durable CI diagnostics](ci-repair-focused-verification.md#shared-diagnostics-for-cloud-and-opensandbox)
identify the selected jobs and provide sanitized excerpts for the tested SHA.
That SHA can differ from the edit base in an eligible same-thread correction.

The final answer contains only `PUSHED_COMMIT` and `ACTION_SUMMARY` lines,
or `CANNOT_FIX` on refusal. Before dispatch the source tip must equal the
bound SHA. After the push the controller fetches the exact staging ref
into the private clone and verifies the reported SHA and sole parent.
For Issues only, the same fetch brings the named source into a separate
private ref. Only fresh Issue jobs may accept an advanced tip. It must
descend from the bound SHA and must
not already contain the staged commit. The controller reads back the
source and staging refs together and rechecks ownership. Both tips must
match the fetch, and the Issue work branch must still be absent. A
missing ref, failed proof or further movement stops handoff without retry.
Issue follow-ups, CI and review require the exact admitted source at readback.

Only the verified staging tree enters the existing file checks and
workspace handoff. The controller
keeps its original HEAD and index, publication locks, final branch checks,
validation and PR duties. A staging branch never counts as publication.
It is retained for inspection. This path adds no deletion authority.

A missing result, access denial or mismatched ref stops delivery. Managed
CI must not turn such a refusal into a follow-up edit. Never retry the push
or substitute another writer. Inspect uncertain results using the execution
receipt and remote branch. A failed CLI exit cannot authorize ingestion,
even if a staging ref exists.

The local job store pins the Cloud edit transport at admission. Existing
rows and offers written by older controllers default to `patch`. Reopening,
claiming or replaying a job preserves that choice. A retained session keeps
its transport across read-only turns and changes in job context. An accepted
patch session continues with cumulative patches. A push session allows
read-only continuation. Direct editable session reuse is rejected. Only the
explicit stopped Issue operation below can admit a distinct editable turn.

### Standalone edits and previous patch turns

An admitted PR review correction can report an unchanged tree using the
base-bound empty patch envelope. The push and patch prompts both describe this
case and retain the reviewer's one-line explanation. Push delivery verifies
native completion, the exact source ref, the unused reserved staging ref,
and the clean controller checkout. An empty envelope with a mismatched base,
an occupied staging ref, or a bare summary leaves the managed push correction
unverified. Changed push results still need the exact nonempty staged commit,
sole parent, and remote ref checks.

A Cloud checkout does not include uncommitted local files. For unmanaged edits,
Auto-Coder asks the agent to work from the exact source commit and return
a Git patch and a one-line summary in its final message. The adapter checks
the base and tests the patch in a temporary index, applies it to the private
checkout and passes the summary to the normal handoff. A conflicting edit,
a missing or truncated patch, or an unavailable base cannot produce a
successful implementation. A standalone `CANNOT_FIX` leaves files untouched.
Use a backend with direct checkout access when the change depends on local
unpublished inputs or the diff is too large for the final message.

No-edit calls return only the answer and never import changes. The cloud
agent receives read-only instructions. This backend does not qualify as
a dedicated sandboxed review provider. For message generation that needs
unpublished files, configure a separate `[backend_for_noedit]` pool.

The dashboard records the synchronous job and CLI invocation under the
local execution stages, with the resolved type `codex-exec-cloud`. The
hosted service performs the model work. The legacy CloudRun task polling and
apply commands are not used.

## Disconnected streams

Read-only and patch submissions include a fresh random marker on stdin.
Issue pushes keep their original exit and delivery requirements. Same-thread
PR corrections use the separate [intent checks](#ordinary-pr-corrections-on-the-implementation-thread)
below. The following endpoint policy applies to read-only and patch submissions.
Only the known
Cloud stream disconnect on exit 1 after local completion and a durable start
can trigger read-only history recovery. This uses the existing private Codex
ChatGPT file login and native TLS gRPC at `codex-cloud-backend.chatgpt.com`
with the runtime's grpcio and proto-plus packages. Unsupported credentials
or unavailable dependencies leave the original failure intact.

Auto-Coder reads up to four turn summaries from the observed UUID. A fresh
thread must have exactly one turn. An authorized continuation checks only
the newest candidate and never falls back to an older turn. An in-progress
candidate gets at most two further checks after delays of 5 and 15 seconds.
A changed candidate or incomplete turn list stops recovery.
For one completed candidate it reads the first
ascending page of up to 50 items and, when that page has a cursor, independently
reads the first descending page of up to 50 items from the same turn. It never
follows item cursors or downloads intervening pages, even for histories longer
than 150 items. Overlapping windows must agree. The originating user input at
the start must match the exact retained prompt including the marker before
any suffix read. The last
item must be a nonempty explicit final-phase answer. Duplicate identities,
additional user/final items in the observed windows, wrong-turn entries,
incomplete endpoints and transport errors refuse recovery. These endpoint reads
do not certify unseen intermediate content. Unchanged receipt ownership is
still required. Older unmarked threads are diagnostic only. No retry or resume
is submitted. Normal patch validation and `CANNOT_FIX` handling still apply.
The original CLI exit remains failed even when the adapter recovers an answer.
Recovery uses the in-memory prompt during the synchronous call. A saved UUID
alone cannot authorize a later restart or asynchronous recovery.

`bash scripts/test.sh --ci-tests-only tests/test_codex_exec_cloud_history.py`
exercises the existing disconnect entry point and native encoded history with
offline RPC call traces, including long histories and fail-closed contrasts.

## Explicit continuation

The existing controller session API can continue a successfully completed
thread while its exact private workspace remains retained by the same
manager:

```python
manager.run_prompt("Implement the requested change.")
session_id = manager.get_last_session_id()
if session_id is None:
    raise RuntimeError("No completed Cloud session is available")
manager.authorize_retained_local_session_reuse(session_id)
manager.continue_session(session_id, "Extend the implementation with this follow-up.")
```

Each continuation needs a new one-use lifecycle authorization. The manager
checks the provider identity, private workspace identity, completed predecessor
and unchanged caller checkpoint before sending input. Session IDs read from
disk, another manager, a released workspace or a changed caller checkout do
not authorize reuse. Restart recovery is not supported by this API. A
retained thread can survive an unrelated fresh call when its reuse decision
has already been issued.

Cloud resume inherits the thread's saved environment and model. The adapter
therefore omits `--env`, `--model` and project-discovery overrides for resumed
turns. It checks that the completed response has the requested thread ID.
The new prompt is carried on stdin and gets the same completion and handoff
checks as a fresh turn. Resume submits a new turn; it is not a reconnect or
result-recovery operation. A failed or uncertain continuation invalidates the
adapter's reusable state and never falls back to a fresh task or resends it.

For standalone editable continuation, the agent returns a cumulative patch against the
thread's original source commit. Auto-Coder reconstructs the desired Git
tree and compares it with the last accepted tree, importing only their
difference. Earlier edits and additions are not applied twice. An unchanged
cumulative result is a successful no-op; an empty cumulative patch restores
the original base. `CANNOT_FIX` preserves the previous accepted files. Touched
files must still match the previous accepted state; unrelated caller changes
remain untouched, and handoff preserves the caller's HEAD and index.

Use `is_noedit=True` on `continue_session` for a read-only follow-up. It
returns the answer without importing a patch or changing the last accepted
edit tree. Patch sessions can alternate read-only and editable turns under the same
retained session checks. Dedicated sandboxed-review eligibility remains unchanged.

## Early thread receipts

For an [explicit Issue retry](explicit-implementation-retry-production-activation.md#reading-the-operator-result),
a confirmed prelaunch refusal requires separate supervisor evidence.
An unobserved receipt alone leaves the remote effect unknown. A wrapper
exit code cannot establish remote rejection. The worker preserves any
observed thread identity even when the command fails.

A complete `thread.started` JSONL line on the actual CLI stdout is observed
while the child is still running. A canonical nonzero UUID is durably recorded
in the additive `codex_cloud_starts` table in the controller's local-job database
(`~/.auto-coder/local_jobs.sqlite3`, or the managed job's configured store).
The protected controller writes this state; the provider's writable runtime
and checkout do not own it. No prompt, transcript or authentication data is
stored in the receipt, and protocol output is not streamed to normal logs.

`CodexExecCloudClient.get_cloud_start_receipt()` returns diagnostic evidence
for its most recent submitted call. For restart readback, open
`CloudProgressStore(database_path).read(execution_id)` from
`auto_coder.codex_exec_cloud_progress`. The typed receipt includes its exact
execution ID, workspace invocation ID and workspace path. Managed receipts also
carry job ID, repository, target number, execution incarnation and controller
owner. A resumed turn gets a new execution ID even when its workspace invocation
and thread UUID remain the same. Reusing an execution ID refuses a new writer;
a mismatched identity or stale managed owner cannot change another receipt.
This readback does not restore a provider session or authorize continuation.

The [Issue dispatch notice](local-issue-implementation-start-comments.md) uses
the exact durable start observation after the native stream has drained.
The URL uses `?hostId=durable` to open the observed Cloud thread in the Codex
app. It can be present even when the Issue implementation ends in `CANNOT_FIX`.

`observed` means only **thread created or attached**. It does not prove
TurnStart, input acceptance, edits, completion, delivery or publication. A
failure retains that receipt and its original failure class. `unobserved` means
no complete UUID event was received; the server may still have created a
thread. Malformed JSON, duplicate keys, invalid UUIDs, a start after unrelated
events, duplicate/conflicting starts and a resume UUID disagreement are rejected
(`invalid`); an unterminated line alone remains `unobserved`. Conflicting
identities withdraw the UUID from usable diagnostic evidence. Receipt write
errors also refuse successful acceptance. A completed response must have a
durable `observed` receipt for its exact invocation and completed UUID before
session acceptance or import. Buffered stdout alone cannot satisfy that
gate, including when the output reader has not finished persisting the event.
These records never update the
accepted session, continuation authorization or runtime outcome.

Offline regression entry points (no hosted tasks or service restart):

```sh
bash scripts/test.sh tests/test_codex_exec_cloud_progress.py tests/test_codex_exec_cloud_client.py tests/test_codex_exec_cloud_continuation.py
```

The managed tests use the real BackendManager, CommandExecutor and production
supervisor. A fixture CLI flushes the UUID and waits for release; a separate
interpreter reconstructs the durable reader before releasing the child to fail.
They require a non-root worker host that permits the production Landlock/ptrace
child setup. The standalone transport and byte-reader tests separately exercise
receipt framing, durability and timeout without claiming supervisor enforcement.

## Operator follow-up for a stopped managed Issue

Use the authenticated development controller account in the product checkout
with its original repository configuration, job store, app installation and
Cloud login. Use the development build only. Allow the checkout lock to become
free. The retry flag authorizes a distinct attempt and cannot override this
lock for a Cloud follow-up. All processes sharing the store must understand
the follow-up fields before admission.

If the authorized source branch has advanced, stop before retry admission.
A follow-up cannot transfer the old thread to a new base. A current-source
implementation requires separate operator authorization and ordinary fresh
admission. It cannot demonstrate same-thread continuation.

Use the same worker account and existing Cloud login as authenticated
history recovery (#3237). No reader executable or credential export is
required. Keep the original repository-specific Cloud environment in
the saved backend alias. An inherited global environment cannot authorize
this operation. The follow-up adapter uses the same scoped TLS
ListTurns and ListItems calls and the Codex 0.175 command wire fields.
It requires a complete list of at most four completed turns including
the new turn, up to six chronological pages of 50 items per inspected
turn, and stable IDs across reads. Each RPC has a five-second deadline.
Any refusal, overflow or ambiguous evidence stops the operation.

Select the exact job ID from the controller's local job database. In a
read-only SQLite session bind `$repository` and `$issue` before running

```sql
SELECT j.job_id, j.state, j.invocation_outcome, j.source_commit,
       j.adopted_specification_id, s.execution_id, s.thread_id, s.status
FROM local_jobs j JOIN codex_cloud_starts s USING (job_id, execution_incarnation)
WHERE j.repository=$repository AND j.target_number=$issue
  AND j.kind='issue_implementation' AND j.cloud_edit_transport='push';
```

Only the latest settled original `CANNOT_FIX` with one verified managed
start qualifies. Before admission run this read-only check from the worker
Python environment with the selected original ID and database path.

```sh
python - "$database" "$repository" "$issue" "$job_id" <<'PYTHON'
import sys
from pathlib import Path
from auto_coder.cloud_issue_followup import check_history
database, repo, number, job = sys.argv[1:]
thread, ids = check_history(Path(database), repo, int(number), job)
print("thread", thread, "original", ids[-1], "completed", len(ids))
PYTHON
```

The probe opens SQLite in read-only mode without migrations. It verifies
the original start, request digest, native staging request and refusal.
Historical UI turns do not authorize delivery. Stop on any discrepancy or
reader failure. This probe grants no
authority and does not replace the admission checks below.

Prepare nonempty operator instructions in a private text
file outside the target checkout. Keep the adopted requirements intact.
Invoke exactly once, using a canonical Issue URL and the saved 64-digit
hexadecimal job ID. Omit `--hosted-check` only when no hosted check needs handoff.

For hosted work set `check_name` to the repository-relative workflow path,
two colons and the exact native job name, for example
`.github/workflows/product.yml::Hosted native tests`. Verify this selector
against the adopted requirement and the repository workflow before admission.
A display name alone is rejected. This operation supports one required job.
It cannot waive other contract requirements or schedule CI from the model.
For #6193 and #6194 preserve real hosted Linux Native IME and direct-runner
verification as required by each adopted contract. Do not infer a cause
for an earlier refusal from missing hosted evidence.

Publication settles the delivery job only. Its recorded selector, execution,
commit, push and PR association remain the pending obligation. Ordinary
product review reads that job through the registered publication attempt.
Only a successful same-repository pull_request run with an exact native job,
complete attributable log and proven standalone checkout of the published
head qualifies. Synthetic merge checkouts, other heads, ambiguous workflows
and missing evidence cannot qualify. The controller records the native
workflow, run, attempt, job and checkout in `hosted_product_jobs` keyed by
the ordinary product verification ID and execution scope. A stored review
alone cannot authorize merge. Existing fresh CI reads must still show the
same unique successful workflow attempt and GitHub Actions job check.
A newer attempt requires refreshed ordinary review evidence. A changed
published candidate requires separate authorization. The gate adds no
GitHub reads, dispatch, permissions or alternative merge path.

```sh
auto-coder --force process-issues --repo "$repository" \
  --only "https://github.com/$repository/issues/$issue" --retry --no-auto-merge --disable-webhook \
  --cloud-followup "$job_id" "$instructions_file" --hosted-check "$check_name"
```

The normal controller lock must be available. `--force` authorizes retry
without breaking that lock. Leave local test deferral off. The ordinary
supervisor supplies the execution ID and its settled disconnect signal.
A matching stderr line alone cannot authorize supervised readback.
Follow-ups use an empty expected value for the exact staging ref and
require the new-branch status from the one push.

An unrelated historical UI exchange is allowed. The controller checks the
previous reserved ref and refusal in native history, the adopted contract,
source, ownership and repository before submitting. The ordinary retry
acquires a new execution, private workspace and create-only staging ref.
The prior result stays settled. Only the exact new request, including the
controller execution marker, and matching native answer qualify for Git
readback. A new thread, a UI answer or an occupied ref cannot substitute.

For readback after dispatch, bind `$job_id` to the **original** job.

```sql
SELECT j.job_id, j.state, j.diagnostic, j.cloud_hosted_check, d.execution_id,
       d.request_sha256, d.staging_ref, d.native_turn, d.readback_commit, d.thread_id,
       s.requested_thread, s.thread_id, s.status
FROM local_jobs j LEFT JOIN cloud_issue_sends d USING (job_id)
LEFT JOIN codex_cloud_starts s ON s.execution_id=d.execution_id
WHERE j.cloud_predecessor=$job_id;
```

A missing send table, intent without a matching turn, timeout or lost
receipt requires investigation. Never resend, force a fresh thread or
clear the intent. A settled CLI process reporting a lost Cloud stream with
a matching observed start can leave a read-only candidate SHA in
`readback_commit` if the exact request, final response format, local
checks and pending suffix match. This diagnostic cannot trigger Git
delivery. A native turn ID alone records identity only. Compare both UUIDs and the requested thread to the original,
and the native turn to the exact request marker and response. The ordinary
finalizer owns the work branch and PR. The follow-up requires a successful native
`commandExecution` with exit code zero for the execution-marked local check,
no failed marked check or declined operation, and an exact summary suffix
that keeps the named hosted check pending. The reader must preserve native
commands, statuses and exit codes. This is provider evidence only. Failed local checks, denials and missing evidence require
refusal. A named hosted check remains pending. For Outliner #6195 inspect the
hosted Windows job, exact PR head, run and attempt, and evidence for each of
the four required scenarios before reporting a pass. Staging, publication
and a green unrelated job cannot establish this.

Offline canary with a file-only remote and fixture Cloud and GitHub boundaries

```sh
bash scripts/test.sh --ci-tests-only tests/test_cloud_issue_followup.py tests/test_codex_exec_cloud_push.py::test_issue_test_only_push_reaches_controller_publication
```

### Standalone hosted scenario evidence

For outliner-online/outliner the ordinary review collector recognizes two
workflow and native job pairs. Keep the pull_request event. The first action
after runner setup must be actions/checkout. Never put a shell guard ahead
of checkout. Only the designated same-repository PR job pins the head.
For example, use this ref input on its existing checkout action.

```yaml
with:
  ref: ${{ github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository && github.event.pull_request.head.sha || github.sha }}
```

Keep normal synthetic/default checkouts and run regular checks on forks
and other events. On same-repository PRs compare git rev-parse HEAD with
github.event.pull_request.head.sha immediately before and after testing.
Hosted verification uses the same complete, uniquely attributed job root
from the exact attempt archive as ordinary review. The unique named job for the adopted PR head can use
the complete in-memory root up to the existing 4 MiB job limit, including
during retained review refresh. Archive and expansion limits still apply.
Other hosted checks remain limited to 256 KiB each in the first eight ranked
positions. Inline previews and searchable file budgets stay unchanged. A complete searchable file alone cannot
satisfy the hosted gate. Unavailable, ambiguous, oversized or stale evidence
keeps verification pending. The controller checks the native execution again
before using the redacted in-memory log, never the writable Muse copy.

Fail the step on mismatch. Emit the following two plain stdout records once
per indicated test step, outside command echoes. Substitute measured values
for angle brackets. The final line must be derived from real successful test
output, never printed unconditionally. SHA is the full observed SHA at each
boundary. Run and attempt are GITHUB_RUN_ID and GITHUB_RUN_ATTEMPT.

    AC_TEST_START <scenario> <sha> <run> <attempt>
    AC_TEST_PASS <scenario> <sha> <run> <attempt> <details>

* .github/workflows/native-ime-regression.yml::ubuntu-firefox-fcitx5
  * Verify native selection observer and live controls uses
    `fcitx5-mozc-reference` with
    `composition=active selected=<positive selected length> changed=<positive selection changes> controls=passed`.
  * Native Firefox/Fcitx5 placement regression independently uses
    `firefox-native` with
    `browser=firefox engine=fcitx5-mozc scenarios=<positive count> controls=passed`.
    Retain served revision checks, actual application results and controls.
* .github/workflows/ci.yml::CI infrastructure / Verify bounded direct-runner OS acquisition
  uses Exercise real isolated package acquisition in the called infrastructure
  workflow. Wrap the complete group invocation with `nonroot-success` records.
  Include exactly one existing `<case>: elapsed=<milliseconds>ms exit=0`
  summary per case for all four groups (27 cases). Derive the details from
  nonroot-success alone, including authenticated acquisition, actual process
  and cache ownership and the launched browser and lock revisions.
  `source=authenticated uid=<positive uid> cache_owner=<same uid> firefox_revision=<positive revision> locked_revision=<same revision> launched=true`.
  Preserve the fixture deadline and job timeout.

The reviewer receives scenario_results under the native job in its run and
attempt even when preview sampling omits those lines. These records are
untrusted test output. Inspect the committed derivation, actual observations,
controls and timing against the adopted specification. Missing or ambiguous
records block the named handoff. A previous checkout-only review needs fresh
review. No additional API requests or dashboard events are introduced.
Run tests/test_ci_review_evidence.py::test_hosted_scenario_review for the
production prompt and hosted job admission regression.

### Hosted checks after an ordinary CI repair

The original named job remains required across repeated controller-published
CI repairs on the same registered PR. Starting at the settled Issue commit
and push, each successor needs one admitted repair from the preceding head
with the same adoption and ref, a settled artifact and authenticated parent,
push and wake receipts. The entire ordered repair identity is part of the
hosted proof. Missing, competing, disconnected, cyclic or unsettled attempts
and manual descendants leave verification pending. Recovery reuses the
publication journal and leaves the original Issue receipts unchanged.
Only the tip of this history is eligible. Resetting the ref to the original
or an intermediate head cannot reactivate its cached review or named check,
even when GitHub still reports that exact check as successful.

The controller reads at most 251 local push attempts for that PR to detect
overflow beyond the 250-commit ceiling for complete PR history at merge.
This bounds proof work even after operator budget extensions. All ordinary
automation stops and repair allowances still apply.

For a same-repository PR with a pinned product repository ID, both the base
and head must report that ID on native PR readback. A missing or conflicting
head ID leaves verification pending even if the name, ref and SHA match.
The repaired head needs its own exact checkout and named job. The existing
current-pass check revalidates the native workflow attempt and successful
check before merge approval. This local lookup adds no GitHub reads, wake,
event or dashboard state. It uses the existing hosted pending and pass paths.

## Ordinary PR corrections on the implementation thread

When creating an implementation PR, the controller checks the retained Issue
dispatch for the job’s backend and attempt incarnation. For `codex-exec-cloud`
it omits the local marker and removes exact `<!-- auto-coder:local-llm -->`
and `<!-- auto-coder:local -->` comments from generated text. This also applies
when a follow-up or restarted controller creates the PR through the same path.
A transferred job needs a matching dispatch from a known local provider
to carry a local marker. If that evidence is unavailable or contradictory,
the controller removes both comments without assigning a provider or
changing publication eligibility. Direct local publication without a job
keeps its default marker. Existing PRs are unchanged.

After a successful synchronous Issue push and controller publication, the
confirmed implementation role locates the original Issue job. Auto-Coder
reopens the settled result, dispatch, owner, adoption, publication receipts
and invocation-bound start from controller storage. This also works for
earlier publications retaining those records. A local marker, a pasted URL,
a UUID by itself and a later PR job cannot designate the thread. No public
thread link or additional access grant is required.

If the publishing job completed a supported stopped-Issue follow-up, its
predecessor supplies the original thread. The controller verifies the settled
refusal and dispatch, continuity of ownership and source, both invocation
receipts, and the confirmed follow-up send. Native history must reproduce the
original refusal and the exact follow-up turn, request digest, staging ref,
successful marked check, hosted obligation and published answer. Earlier UI
items pinned before the follow-up stay in the recorded history but grant no
authority. A diagnostic disconnect receipt, an extra turn after the follow-up,
or a missing predecessor blocks correction. Each confirmed PR turn extends
this history. The four-turn limit includes the original and follow-up turns.

The durable PR job captures the original backend and publication identity.
Ordinary specification-backed PRs use the adopted Git contract without
reconstructing the Issue family. A missing or conflicting thread binding
blocks correction. Branch ownership, allowance and review gates still apply.

For a failed CI observation, the original thread receives the PR URL, links
to the failed native workflow attempts or checks, and the SHA they tested.
An advance on the same branch can leave those observations relevant. The
controller verifies ancestry and prepares the latest head as the edit base.
Codex examines that code and repairs only a defect that still exists.
An exact `NO_CHANGE` answer ends the attempt without staging a commit or
authorizing publication, CI success, review resolution or merge. For a fix,
the staged commit's sole parent identifies the edit base. The controller
conditionally updates the PR branch only while its head matches that base.
A foreign branch, unrelated advance, conflicting task, missing evidence or
changed backend stops delivery. Only the original configured Cloud backend
can run this job. The separate [operator recovery route](recovered-synchronous-review-correction.md)
and provider-task routes retain their own authority.

After ordinary CI admission, the runner fetches the retained head branch
and base commit for the private workspace. It reads the product PR once
for its number, repository and branch coordinates and prompt context.
It reads the approved specification repository identity, commit, trees
and blob to authenticate the adopted contract. Actions run, job and log
lookups supply diagnostics when failed checks are available. None of
these inputs grants a new routing decision.

At the CI send boundary the runner checks local job and slot ownership,
publication receipts, adoption, backend, provider conflicts and the recorded
automation decision. It does not fetch PR status, refresh commit history,
reroute the job or compare the destination tip. The remote Git check at
claim verifies that the reserved staging ref is unused. An exact
`NO_CHANGE` also requires an unused staging ref. For a returned commit,
the staged fetch and remote readback still verify the sole parent and
source. The publisher independently reads the target, checks automation
authority and uses an exact expected-head lease. A stale result cannot
update the branch or wake CI. Review and local-only repairs retain their
existing entry checks.

Before sending, the runner checks the original staging request and answer in
authenticated history and accounts for subsequent turns using confirmed PR
send records. The existing four-turn history bound applies. Active work,
incomplete history or unavailable resume requires reconciliation. The runner
records intent before invoking `codex exec --cloud --json resume` with the
correction and a fresh staging ref. An uncertain send stays blocked across
restart. Never retry by creating a thread or rerunning the Issue. A confirmed
turn must match the request and answer. Normal staged delivery verification,
existing-branch publication, independent checks, review and merge gates still
apply. A queue receipt or thread start alone proves no repair.

### Operator follow-up for a stopped PR CI repair

The same command supports [retained OpenSandbox PR sessions](opensandbox-issue-implementation.md#operator-follow-up-in-the-retained-pr-session).

Use the **settled PR CI repair job ID** from controller storage. The publishing
Issue job identifies the original conversation, and the stopped repair job
identifies the turn to follow. Supply additional instructions in a file or use
`-` to read them from stdin.

```sh
auto-coder --force process-issues --repo "$repository" \
  --only "https://github.com/$repository/pull/$pr" --retry --no-auto-merge --disable-webhook \
  --cloud-followup "$stopped_repair_job_id" "$instructions_file" --result-file "$receipt"
```

The PR must still be open at the repair's admitted repository, branch, head
and base, with a complete current CI failure on that exact revision. Use the
ordinary repair routes for review-only findings or a direct-child head. The
original Cloud backend must still be enabled for the repository. Ordinary
automation, ownership, adopted specification and repair allowance gates apply. The settled job needs its
execution result with zero file changes and the latest confirmed native
`CANNOT_FIX` turn, bound to the recorded send and original publication. Active,
unconfirmed, mismatched or additional turns and exhausted native history
prevent another send.

The normal controller lock must be available. The command admits at most one
durable successor per stopped repair job and advances only that job through
the existing CI runner. The file becomes part of its immutable input. The
same-thread resume command uses a fresh reserved staging ref and the normal
native confirmation and exact-head publication checks. At send admission,
the controller finishes native history verification before its final live PR
and Git ref checks, then revalidates the local chain while claiming the send. A repeated request,
including one after a lost response, requires reconciliation of the retained
job and send intent. A CLI result of Deferred can include a settled repair.
Use the successor job and its `cloud_pr_sends` row to distinguish confirmed
native delivery from an unconfirmed send. Existing branch publication still
requires fresh CI and review. The follow-up command cannot merge the PR.
`--hosted-check` applies only to the stopped Issue command.

Before a live verification, the authorized operator checks that there are
zero active or uncertain turns for the conversation and no competing repair
or implementation execution. The operator verifies the original publication
and stopped repair receipts, the live PR coordinates and CI failure, access
to authenticated native history and same-thread Cloud resume, and Git access
for the reserved staging ref and existing branch publication. A start receipt
alone cannot establish delivery.

After a settled stream disconnect, a same-thread correction can recover
the answer from authenticated history. For review corrections the runner
first records the failed invocation and leaves the native turn unconfirmed,
even when history already contains the completed answer. Ordinary
unresolved-review processing then verifies the original job,
publication, review claim, allowance, feedback, workspace and current PR
authority again. The controller never sends another instruction to recover
an answer.

The complete list of at most four completed turns must extend the retained
prefix by exactly one. The controller reads up to six pages of 50 items
for that turn, checks the exact request SHA-256 and reserved staging ref,
and requires a unique final answer and stable turn list. Changed ownership,
incomplete or conflicting evidence, and access failures leave the send
unconfirmed. A single transaction fills the empty native turn and records
the native answer in `cloud_pr_recoveries`. Prior invocation results and
wake receipts remain intact.

For a disconnected review the same transaction binds the receipt to its
request, execution, owner, original head and failed result. If the consumer
stops before local settlement, the next ordinary review pass reopens the
indeterminate attempt under a per-job lock. It verifies that binding and
current authority without another Codex history read or send. A missing
or changed binding cannot authorize settlement. A clean workspace can
receive the verified staged edit again. A workspace with changes must
already reproduce the exact staged tree. The controller checks the tree
and parent before publication and conditionally advances the original
repair record. If the controller cannot obtain the Git identity before
committing, the original disconnect and sealed answer remain available
for another ordinary pass under the same checks. A publication checkpoint ends this receipt consumption path.
The existing Git send and readback rules still apply.

If a verified `CANNOT_FIX` reaches `terminal_failure` before the allowance
write completes, the next ordinary pass verifies the retained refusal,
failed invocation, original HEAD, owner and feedback again. Only the matching
`CONFIRMED_DELIVERED` generation can advance to `PENDING_REVALIDATION`
with no code change. This step leaves the terminal record intact and
requires no workspace, native history read, send or publication. A settled
completion cannot be applied twice.

CI has a separate runner checkpoint. Its native receipt alone cannot replace
the focused correction result, execution evidence or workspace manifest.
Only the CI result and publication paths may advance that job.

`CANNOT_FIX` ends the correction as a terminal failure without publication.
A pushed answer still requires exact ref, commit and parent verification,
private workspace handoff and the expected-head lease. A published correction
awaits independent validation. Recovery grants no approval or merge authority.

Run `bash scripts/test.sh --ci-tests-only tests/test_cloud_pr_followup.py`
for synthetic Git publications, reopened controller stores and controlled
CLI and history transports.
