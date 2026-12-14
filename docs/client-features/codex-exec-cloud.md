# Running Codex Cloud with `codex-exec-cloud`

Select `codex-exec-cloud` in the ordinary backend pool for hosted work that
returns to Auto-Coder's checkout. Ordinary requests run a fresh
`codex exec --cloud --json -` process. Explicit continuation runs
`codex exec --cloud --json resume <thread-id> -`. Both wait for the result.
Auto-Coder owns review, commits and PR publication.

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
# environment_id = "asenvcfg_..."  # Optional saved Cloud environment for this project
# model = "..."                     # Optional model supported by Cloud
```

With no saved environment, the CLI infers the GitHub project from the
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

## Results and limits

The CLI receives the prompt on stdin. A successful exit, a thread identity,
a completed turn and a final assistant message are required. Intermediate
messages, command output and a thread ID alone cannot complete a job. The
thread ID identifies the accepted Cloud session. Ordinary invocations still
start fresh, including after a failed or interrupted call. A local timeout does not establish remote
cancellation. Inspect the Cloud thread before manually retrying uncertain work.

A Cloud checkout does not include uncommitted local files. For edits,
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

For editable continuation, the agent returns a cumulative patch against the
thread's original source commit. Auto-Coder reconstructs the desired Git
tree and compares it with the last accepted tree, importing only their
difference. Earlier edits and additions are not applied twice. An unchanged
cumulative result is a successful no-op; an empty cumulative patch restores
the original base. `CANNOT_FIX` preserves the previous accepted files. Touched
files must still match the previous accepted state; unrelated caller changes
remain untouched, and handoff preserves the caller's HEAD and index.

Use `is_noedit=True` on `continue_session` for a read-only follow-up. It
returns the answer without importing a patch or changing the last accepted
edit tree. No-edit and editable turns can alternate under the same retained
session checks. Dedicated sandboxed-review eligibility remains unchanged.

## Early thread receipts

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
session acceptance or patch import. Buffered stdout alone cannot satisfy that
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
