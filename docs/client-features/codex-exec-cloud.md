# Running Codex Cloud with `codex-exec-cloud`

Select `codex-exec-cloud` in the ordinary backend pool for hosted work that
returns to Auto-Coder's checkout. This backend runs one fresh
`codex exec --cloud --json -` process per request. It waits for the result.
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
thread ID is diagnostic. A later invocation starts fresh, including after
a failed or interrupted call. A local timeout does not establish remote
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
hosted service performs the model work. There is no legacy CloudRun task
to poll, resume or apply.
