# Nonblocking explicit-local PR corrections

The daemon's correction runner is bound to its repository as well as the PR
correction job kind. Shared-store discovery, recovery, and completion wakes
cannot change jobs owned by another repository's controller.

Eligible `LOCAL_REQUIRED` PR review corrections are transferred to the durable
local-job store after the exact head, same-repository branch, canonical feedback
identities, bounded prompt, selected local backend, repair-store incarnation,
and repair-allowance generation are captured. The PR worker returns a deferred
`pending` result as soon as that transaction commits; it does not wait for the
model, workspace, commit, push, or validation.

The independent local runner re-reads uncached PR routing metadata, actionable
review-thread identities, and the original repair and allowance ownership both
before preparation and again after detached-worktree preparation at the actual
model-entry boundary. A closed PR, changed route or cloud owner, addressed
feedback, changed head/ref/repository, or changed allowance prevents entry
without charging invocation. Backend construction occurs during pre-entry
authorization, while the second authority read fences changes that happen
during construction or workspace preparation. Confirmed unavailable backends
and definitely unstarted preparation failures return the same durable job for
retry without replacing its repair incarnation or allowance generation.
Accepted and running jobs retain both ownership identities, so replayed PR
processing cannot dispatch the same attempt again. Runner instances restrict
both invocation and downstream notification to registered job kinds,
preserving the separate Issue implementation owner.

The final entry and recovery authority checks also exclude adjudication
envelopes after normalizing terminal review-guidance role markers, including
repeated annotations. Changing the body of an already selected native comment
into such an envelope cannot retain ordinary correction authority merely because
its comment ID is unchanged. The adjudication owner remains independent.

Execution continues through the existing detached exact-head correction path,
including invocation-time allowance charging, commit/push lease protection,
publication recovery, `CANNOT_FIX`, no-change, and awaiting-validation states.
If the process stops after the controller checkpoints `publication_pending`
but before the runner writes its result artifact, restart recovery uses that
domain checkpoint to resume publication without another editing-model call.
Completion durably invalidates the PR for current-head processing; the runner
result itself never resolves findings or grants merge approval.

Regression coverage is in `tests/test_pr_correction_job.py` and the production
route assertions in `tests/test_local_review_repair.py`.

## Retained review correction after a Git identity failure

Durable corrective commits use the [PR repair publication identity](local-pr-repair-publication.md).
The controller verifies the repository's Controller App and checks both Git
roles for the individual commit. An invalid override or unavailable required
identity leaves the staged worktree and diagnostic in place. The controller
does not change Git defaults or ask an editor to repair a failed commit.

For a same-thread Cloud correction, the next ordinary pass can recover a
settled failed job on the same head. The original failure artifact must match
the repair diagnostic and prove an identity failure before publication.
The controller checks the job incarnation, allowance generation, current
feedback, route, repository, head and base. It verifies the confirmed native
turn against the saved request digest and compares the reserved staging
commit's single parent and tree with the detached worktree and index.
Unstaged changes, conflicting evidence or a possible prior push block retry.

Recovery reserves the existing attempt before committing and checkpoints
the candidate before entering the single leased push. An interrupted
reservation requires reconciliation. The original failure artifact remains
unchanged. Successful publication leaves the allowance pending independent
validation. Fresh CI and review still govern the new head.
