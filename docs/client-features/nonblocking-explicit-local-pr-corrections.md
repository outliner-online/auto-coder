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
turn against the saved request digest. If the sealed failure artifact includes
the final response, the response must match the native staging receipt's
summary. Older artifacts without a saved response use the same native receipt,
identity and workspace checks. The controller compares the reserved staging
commit's single parent and tree with the detached worktree and index.
Unstaged changes, conflicting evidence or a possible prior push block retry.

Recovery reserves the existing attempt before committing and checkpoints
the candidate before entering the single leased push. If the worker restarts
after saving the candidate and before entering the send, the next ordinary pass
reopens the retained job and revalidates the immutable failure and native
delivery evidence, current PR and allowance ownership, and the saved commit's
exact detached HEAD, parent and tree. It then sends that same candidate through
the existing lease. At send entry, one SQLite write transaction takes writer
locks on the job, allowance and repair stores, checks the retained owners and
allowance epoch, and writes the repair latch. The Git lease applies after that
transaction commits. A reservation interrupted before the candidate is saved
requires reconciliation. A changed head or base, conflicting evidence, or any
send disposition other than `not_entered` prevents a push.

Both paths preserve the original failure artifact. Successful publication
leaves the allowance pending independent validation. Fresh CI and review
still govern the new head. The restart cases in
`tests/test_review_identity_recovery.py` drive ordinary PR processing over
temporary Git repositories and reopened durable stores.

## Settled correction on ordinary reevaluation

An offer can return an existing job when the repair owner refuses a duplicate.
After the existing publication and disconnected-turn recovery paths have had
their opportunity, a settled job cannot stand for fresh acceptance. An entered,
failed invocation with an authenticated indeterminate backend result and no
publication keeps its finding open. The controller compares the current
request, backend, repair owner, allowance generation, execution and result
digest. The retained diagnostic must agree with the result. Missing or
conflicting evidence stays eligible for reconciliation. Completed publication
still requires independent validation.

For the verified failure, the Strong findings route reports a blocked evaluation
and leaves the handoff waiting for reconciliation. It omits the 60-second
retry that would repeat strict PR refresh, CI, review, contract and repair
routing work. The worker can acknowledge this invalidation. New deliveries,
explicit evaluation, startup recovery and the ordinary 300-second CI watch
remain independent. Without a comparison baseline, that watch can still
cause a full evaluation. CI alone cannot establish unchanged review evidence.
No job result grants clearance, starts a replacement invocation or resolves a
thread.

### Bounded development verification

Use the public processor entry in
`tests/test_strong_findings_repair_order.py::test_settled_strong_correction_reentry`
as the offline replay boundary. Its synthetic fixture checks scheduling and
ownership. For an affected-target check, independently capture strict PR
metadata, base and head, CI attempts, native review and unresolved discussion,
accepted Strong round, adopted scope and routing evidence. Record observation
times and complete page counts. Recheck the target after capture and stop on
drift or incomplete evidence.

Use isolated development stores and a snapshot-only GitHub reader. Supply
sanitized copies of the accepted request, repair row, allowance and job with
the exact execution result bytes and reference. Preserve all identity and
digest bindings. If sanitization breaks a binding, report the verification gap.
Do not mint replacement evidence. Disable outbound writes and provider entry.
Compare one ordinary pass and one reopened-store pass. Check the blocked
trace, unchanged job and allowance, open finding, absent retry deadline and
zero sends, reviews, pushes or merges. Separately withhold the artifact to
check conservative deferral. A snapshot replay cannot verify a native turn.
