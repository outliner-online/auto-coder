# Historical Muse Issue review checkout

Current controllers author and review the registered specification PR in the configured specification repository. See [the specification workflow cutover](specification-workflow-cutover.md). An existing `issue_review.checkout` setting cannot reactivate Issue-body review.

The following settings describe pinned controllers draining pre-cutover work.

Operators using Muse for individual Issue specification or parent/child
decomposition review must supply an
absolute target checkout path in the existing repository-scoped application
configuration. For example, in `~/.auto-coder/OWNER/REPO/config.toml`:

```toml
[issue_review]
checkout = "/absolute/path/to/the/target-checkout"
```

The equivalent inline override in the base `config.toml` is supported:

```toml
[repository."OWNER/REPO".issue_review]
checkout = "/absolute/path/to/the/target-checkout"
```

The path must resolve to a non-bare Git worktree root with a readable committed
HEAD and exactly one origin URL identifying that exact GitHub repository. HTTPS,
GitHub SSH, and `ssh://git@github.com/` origin formats are accepted. Missing,
relative, invalid, ambiguous, and cross-repository selections fail locally before
Muse dispatch. Origin evidence comes only from the checkout's local Git config
and, when enabled, its worktree-specific config, without following includes.
Inherited system/global defaults cannot supply missing checkout metadata.
Additional inherited or included origin values are rejected, even when direct
checkout metadata matches, so they cannot redirect private-workspace cloning.
Git directory/index overrides, alternate config-file selection, and injected
command-configuration environment variables fail closed before Muse dispatch.
No checkout is inferred from the controller directory, neighboring repositories,
or the independent auto-coder update-source workspace.

The checkout resolver selects the repository recorded in the invocation and restores the previous command directory on return or exception. `tests/test_issue_review_checkout.py` verifies the origin metadata boundary and that a configured checkout cannot launch a retired Issue-body review.
