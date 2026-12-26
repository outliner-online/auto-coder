# Local PR repair publication

Completed local CI-failure and merge-conflict jobs retain an authenticated result
manifest in their private workspace. `PRRepairJobFinalizer` is the controller-owned
boundary that turns that exact artifact into a commit and publishes it to the
original same-repository PR head. It uses a per-PR process-independent lock, the
workspace checkout lock, and the retained execution identity; it does not invoke an
editor or provider.

Commit, push, and new-head invalidation are separate durable effects. The strict
commit path runs normal Git hooks but never formats, re-stages, or asks a model to
repair a failure. Before its first push, the candidate SHA is durable and the push
intent is atomically inserted only if no prior intent exists. Publication uses an
exact lease against the admitted head SHA.

For a conflict result, the publisher resolves the current base from the
designated repository's branch ref at each target check, including when
confirming the pushed candidate. Unavailable branch authority defers
finalization, and a changed base cannot authorize a commit, push or wake.

The daemon routes completed CI and conflict jobs directly through this finalizer
and calls its recovery scan during startup. Before any commit or push, the retained
workspace's effective `origin` push URL must still equal the URL captured with the
artifact. Both newly created and recovered candidates are authenticated by their
immutable committed tree as well as their parent lineage and working-file evidence.

Worktree checks require every captured permission bit to remain unchanged.
Only when comparing the authenticated result with a Git tree does the finalizer
use the owner execute bit to select regular-file mode `100644` or `100755`.
For example, an editor can replace a file under umask `0077` and publish its
`0600` contents as `100644`. Changing that file to `0644` after capture still
blocks publication. Paths, bytes, symlink types and targets must match exactly.
The same comparison applies at staging, prepared dispatch recovery, commit
verification and retained candidate reconciliation. The existing finalizer can
resume a preserved result without another editor invocation.
`tests/test_pr_repair_finalizer.py::test_private_result_publication` exercises
umasks `0022` and `0077` and interrupted publication in disposable Git repositories.

An interrupted or ambiguous push is recovered by observing the original PR ref.
Only an exact match with the retained candidate confirms publication. Seeing the
old head, a newer head, or an unavailable target never authorizes another push.
After confirmation, the finalizer durably schedules normal processing for the new
head. That wake is not evidence of CI success, review approval, or merge completion,
and settlement retires only the exact local job execution.

This boundary introduces no dashboard-facing event or outcome schema. Its wake
feeds the existing new-head processing path, so the dashboard observability contract
continues to observe the independently evaluated PR/CI lifecycle rather than an
additional publication status.

## Controller App commit identity

Before recording a new commit intent, the finalizer resolves the repository's
Controller App with Contents write access and verifies the bot account. It
checks both `GIT_AUTHOR_IDENT` and `GIT_COMMITTER_IDENT` with `git var` in the
repair workspace. The strict commit uses the same command environment.
By default both roles use the bot login and account-ID noreply address. No personal token lookup or Git
configuration change is needed. Staging and authenticated tree checks still
run before the commit.

### Repository attribution override

To change both roles for durable CI and conflict repairs, place the following
table in the controller runtime user's `~/.auto-coder/<owner>/<repo>/config.toml`.
Use the exact GitHub owner and repository and preserve other settings.

```toml
[pr-repair.git-identity]
name = "Repair Publisher"
email = "publisher@example.com"
```

The pair is atomic and repository-only. The loader ignores attribution in
the base file, checkout and environment-selected configuration. Use a regular
file without symlinks in the override path. Omitting the table selects the
verified default. A malformed table, missing or extra key, non-string value,
blank name, control character, angle bracket or invalid email defers publication.
Attribution grants no access. The same Controller App and repository checks
remain mandatory with an override. Only the local identity probes and strict
commit receive the selected values. Push authentication is unchanged.

To validate metadata without contacting GitHub, run the installed controller's
Python as its runtime user, substituting the repository and expected values.

```sh
python -c 'from auto_coder.controller_git_identity import GitCommitMetadata, load_pr_repair_git_identity as load; raise SystemExit(load("owner/repo") != GitCommitMetadata("Repair Publisher", "publisher@example.com"))'
```

Exit status zero confirms the explicit pair. This does not verify App access.

### Recovery

A pre-intent identity failure logs a deferral and returns pending. Restore the
repository's Controller App configuration, attribution override, access or local Git environment.
Ordinary pending-work recovery revalidates the retained result, current PR
and publication authority without another editor call. An existing commit
or push intent still requires reconciliation. Restoring identity never
authorizes replay of an ambiguous effect.

`tests/test_pr_repair_finalizer.py` exercises missing App configuration,
override isolation and validation, Git attribution, restart and ambiguous intent with
synthetic Git repositories. `tests/test_controller_git_identity.py` covers
the authority checks. These tests do not verify live installation access.
The existing pending outcome, scheduler identity and new-head wake are
unchanged, so this diagnostic adds no dashboard event or transition.

### Interrupted CI repair commits

For a changed CI result the controller first verifies identity, stages the
authenticated output and checks its tree. It then records a pending commit
with phase `prepared`. This phase proves the controller has never authorized
a commit child. Every launch must first durably replace that exact evidence
with the ordinary pending intent in one SQLite transaction. The transaction
checks the current job and rejects any push or CI wake row. The existing
workspace and PR locks serialize publishers, including during dispatch.
Recursive publication on the same thread is refused.

On explicit target or scheduled resumption the publisher checks the job,
execution and owner, original checkout and Git directory, retained source
and base, branch, remote, Controller App and Git attribution, authenticated
artifact, working files and staged tree. It never repairs a changed recovery
index. The initial automation guard controls entry to commit preparation.
After the second target observation and private workspace checks, recovery
checks the guard again immediately before consuming the preparation. A
pending label, durable stop or unavailable authority leaves the preparation
intact and prevents commit, push and wake. The pre-push guard still applies.
Only the matching preparation can grant the single dispatch. A crash
after consuming it, even before Git starts, leaves an ambiguous intent.
Legacy pending rows, an unchanged HEAD, missing receipts, unrelated staging
commits and Git errors cannot authorize a retry. An exact committed candidate
can still be reconciled after a lost receipt. Conflict repairs retain their
existing two-parent protocol.

The proof assumes the controller journal and serialization are intact.
Do not edit or restore effect rows to obtain a dispatch. The preparation is
private evidence inside the existing pending effect. It adds no dashboard
event, processing origin, scheduling state or wake. The explicit-target
regression in `tests/test_durable_local_pr_repair_lifecycle.py` counts Git
commands against disposable local refs and checks the original editor count.
