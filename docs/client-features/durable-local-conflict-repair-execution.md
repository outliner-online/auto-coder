# Durable local conflict-repair execution

An admitted local merge-conflict job prepares a private repository from its
retained pull-request head and base-branch tip. Admission reads the designated
base repository's exact `refs/heads/<base branch>` through the uncached GitHub
REST transport and repeats the read when confirming the offer. GitHub's PR
base SHA can describe an older commit and supplies no conflict-repair authority.
The job performs the real no-commit merge there, preserves conflict-marker
contents in stage zero for the
editor, and repeats the strict open, unmerged, exact-head, exact-base, and local
route check immediately before editor entry. Normal mergeability remediation
hands a complete local H/B snapshot to durable admission before checking out or
merging in the controller repository. Execution re-reads the branch before
private preparation and after the merge attempt. When the same open PR and
target still match and the exact ref read proves a different tip, the runner
records a superseded result without starting the editor. Ordinary finalization
settles that execution without a commit, push or new-head wake. The next PR
evaluation can admit a fresh exact claim for the observed tip. An unreadable
ref leaves the unentered job pending for retry. CI repair continues to use its
existing authority.

Both authorization points also refresh the current remediation configuration,
authoritative repair allowance, and durable exact-PR cloud ownership. Disabled
remediation, exhausted or unreadable allowance state, and a later Claude or
verified Codex binding all make the retained local job stale before editing.

The adapter never commits, pushes, merges the pull request, starts a cloud
follow-up, or mutates the controller checkout. A complete clean merge is recorded
as controller-produced evidence without claiming provider entry. Edited output is
successful only when Git observation is complete, the index has no unmerged paths,
and no changed file retains conflict markers. Missing output, `CANNOT_FIX`, Git
failures, stale authority, and incomplete inspection remain nonpublishing results.

If Git succeeds without `MERGE_HEAD` and proves the verified base tip is an
ancestor of the retained PR head, the controller records a no-change result.
Settlement rechecks the same open PR, exact head and base branch tip. This
outcome requires no editor, repair allowance consumption, commit, push or
new-head wake.

Both clean and edited results use the shared PR repair manifest. It binds the
execution incarnation, retained H/B identities, observed merge lineage, file
identities, and completion source for a later independently authorized publisher.
Focused real-Git coverage is in `tests/test_local_conflict_repair_job.py` and
`tests/test_durable_local_pr_repair_lifecycle.py`.

The real-runner regressions opt out of the suite's no-op sleep fixture. Their
bounded five-second waits yield to worker threads and run under sparse Python
thread switching, while retaining exact-manifest, stale-base refusal and
no-replay assertions. This is test scheduling coverage; production runner,
authorization, workspace and publication behavior are unchanged.
