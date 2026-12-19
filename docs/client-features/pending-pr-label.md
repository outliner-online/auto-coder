# Pause Auto-Coder on a pull request

Add the `pending` label to an open pull request to pause Auto-Coder on that PR.
Remove the label to let the controller evaluate it again under its normal
capacity, review, CI and merge rules. Add the label to the PR itself. An Issue
with the same label does not pause its implementation PR. If a repository
has no `pending` label yet, create it in GitHub’s Labels settings first.

```bash
gh pr edit 3004 --repo outliner-online/auto-coder --add-label pending
gh pr edit 3004 --repo outliner-online/auto-coder --remove-label pending
```

GitHub records the pause across controller restarts and branch updates.
The controller checks current PR labels when evaluating work and at its
guarded publication boundaries. A webhook for either label change wakes the
PR for evaluation. Repeated events and explicit processing with `--force`
respect the current label. The dashboard's PR detail view shows **Paused
by user (pending label)** when the controller observes the pause.

While paused, Auto-Coder holds new reviews, repair and conflict-resolution
work, cloud continuations, pushes, approval and merge. A local job or remote
request already in flight can finish. The controller can reconcile an
already-sent effect. GitHub Actions and human activity continue independently.

A paused open PR continues to cover its linked Issue. Once the controller can
establish that its owner has no work still using capacity and its open PRs
are paused, other work can use that slot. The dashboard keeps the owner and
its memberships visible with **Slot released while paused**. When the label
is removed the owner must obtain capacity again before starting work.

A Revert or commit-budget intervention has its own acknowledgement procedure.
Removing `pending` does not acknowledge either stop. See
[PR automation intervention stops](pr-automation-intervention-stop.md).
