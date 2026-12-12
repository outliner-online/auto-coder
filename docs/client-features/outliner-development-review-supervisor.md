# Outliner development PR review supervisor

The opt-in `python -m auto_coder.development_review_supervisor` schedules only
open, non-draft PRs against `outliner-online/outliner:main`. It adapts the live
`live-single-pr-supervisor.py` operator script, without changing Beta, Release,
service installation, native review policy or CI handoff implementation (#3175).
This operator contract is for the development scheduler; it creates no owner
requirements or specification adoption authority for any product Issue.

Install the candidate with the project's locked environment (`uv sync --locked
--dev --extra test`) in a dedicated, clean source checkout. Keep a separate clean
Outliner clone with a canonical GitHub origin and a real `.git` directory.
Keep the private state directory outside both checkouts. Select
the absolute environment interpreter, preserving its virtualenv symlink path.
The source revision must be the exact installed candidate commit, and imports
must resolve to that source. This command needs the same existing GitHub auth
and reviewer bot account as native `process-issues`; do not put tokens into the
command, configuration for this scheduler, or receipts. No additional global
GitHub permissions are requested.

In the target clone's existing `.auto-coder/config.toml` (or its existing
repository-specific operator configuration), explicitly disable generated probes:

```toml
[adversarial_validation.verification_probes]
enabled = false
```

The native `AutomationConfig(repo_name=...)` must resolve both disabled probes
and no configuration error. Missing/invalid configuration, enabled defaults,
wrong source, dirty checkouts, root execution, or a missing/unexpected native
`.git/auto-coder.lock` location refuses launch. A workspace under `/tmp` is
currently rejected by the existing native LockManager; select a normal dedicated
operator clone. The scheduler is an operations tool, not a validator or sandbox;
it neither generates probes nor introduces active security testing.

For a new development installation, run under the ordinary non-root operator:

```sh
PYTHONPATH="$SOURCE/src" "$PYTHON" -B -m auto_coder.development_review_supervisor \
  --source "$SOURCE" --revision "$CANDIDATE_SHA" --python "$PYTHON" \
  --workspace "$OUTLINER_CLONE" --state "$PRIVATE_STATE" --fresh-start
```

Use `--only 6127` to pin one validated positive PR number. `--once` runs one
bounded cycle and at most one child. `--interval 150` controls the continuous
cycle interval (15–900 seconds). Each idle cycle makes one list traversal with
native REST pagination, oldest first, filtered to `main`; failures and pagination
beyond 100 pages hold the cycle. CI observation requires the latest exact-head
`CI` pull-request workflow run to have completed successfully. The native CLI
still owns complete CI eligibility and admission. The scheduler rechecks the
current PR, CI and native bot review after local preflight, before reserving work.
It never discovers Issues or infers authority from a linked Issue.

Each child uses exactly native `process-issues --repo outliner-online/outliner
--only https://github.com/outliner-online/outliner/pull/N
--review-without-merge --no-auto-merge --no-auto-merge-dependabot-prs
--skip-main-update --no-force-clean-before-checkout --disable-webhook`, with
private result/log paths. The existing native review gate, auth, lock layers,
adoption, repair ownership and unknown-delivery rules remain authoritative.
Native local CI evidence is placed beside the PR receipts; no CI implementation
is copied into the scheduler. Optional subsequent ordinary closure is deliberately
not enabled: there is at most one scheduled attempt per PR/head, including after
Strong FINDINGS or uncertain repair delivery.

## Migration from a previous single-PR supervisor

Do not run the new command during implementation or modify a running daemon.
At an authorized operator handoff, retain the old daemon root, all head folders,
and its `supervisor.lock` inode. Retain the exact prior manual run's `exit` path and recorded head SHA.
Stop the old supervisor through the existing operator procedure, preserving any
in-flight child, then replace `--fresh-start` with:

```sh
--legacy-root "$OLD_DAEMON_ROOT" --legacy-exit "$EXACT_MANUAL_RUN/exit" \
  --legacy-pr "$PREVIOUS_PR" --legacy-head "$MANUAL_RUN_HEAD"
```

Supply both paths and the previous PR number together. The new supervisor must acquire and retain
the old lock as well as the fixed per-repository lock. It waits for the old manual
exit file regardless of exit value, and for any existing native worker to end.
It skips every explicitly supplied `--legacy-head` and any head of the
previous PR whose directory exists in the retained old root (including incomplete
attempts). Keep these arguments on every restart. Do not use `--fresh-start` to
bypass migration history. Nothing reads secrets or rewrites the legacy state.

## Ownership, receipts and recovery

Linux/POSIX on the same host and PID namespace as ordinary workers is required:
`flock` and `/proc` provide the live script's process inventory. An active native
`auto-coder process-issues` or `python -m auto_coder.cli process-issues` refuses
coexistence. Inaccessible process inventory fails closed. Stopping ordinary Beta
intentionally does not stop this standalone scheduler. Native locks remain the
final concurrent-start authority; this scheduler does not install an ordinary
worker exclusion service. Do not start ordinary automation beside it.

The singleton is fixed at
`~/.auto-coder/outliner-development/supervisor.lock`, independent of `--state`.
Keep HOME and the private receipt directory stable across upgrades. Both locks
are inherited by the child so parent termination cannot admit another scheduler
while that child still runs. A different host/PID namespace or operator HOME is
outside this local exclusion contract.

Receipts live at `$PRIVATE_STATE/outliner-online/outliner/PR/HEAD/`.
`attempt.json` is fsynced before launch; merely having that head directory blocks
all future scheduling for it, including a crash between mkdir and writing.
An existing bot review for the current exact head also blocks launch.
`outcome.json` reports `native_review_observed` only with exit zero, a fresh
bound native result, an unchanged current head, and an authenticated bot review
on that head. This means an observed review, never merge, repair delivery, or
product success. Missing/malformed results, changed heads, nonzero exit,
transport loss or absent bot review remain `uncertain`. `status.json` and the
rotating supervisor log expose bounded scheduler states; native operator logs
and result files retain native redaction. Child stdout/stderr are discarded.

Never delete an uncertain receipt to retry automatically. Inspect the native
review/repair journals and current GitHub state through the ordinary operator
procedure. Keep the old receipt immutable; a new head is a new scheduling key.
`--once` returns 2 for singleton contention, 1 for a held error, and 0 for a
completed observation cycle; zero is not a successful child outcome. Inspect
`status.json` and the exact-head outcome.

Offline verification through this entry point uses fake GitHub and process
boundaries with real receipt files and locks:

```sh
bash scripts/test.sh --ci-tests-only tests/test_development_review_supervisor.py -q
```

No live GitHub review, daemon migration, provider call, deployment or CI handoff
is established by that test. Scheduler status stays local; actual reviews and
repair/refusal still emit the existing native dashboard events described in
[dashboard observability](../dashboard-observability.md).
