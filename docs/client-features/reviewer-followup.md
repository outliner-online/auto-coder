# Follow up with a retained PR reviewer

The Python controller API takes an existing registered attempt from
`AdversarialValidationAttemptRepository`. For an operator-enabled review,
the host supplies its own authorization policy and retains the handle while
the original reviewer and isolated worktree are live.

```python
from auto_coder.reviewer_followup import ReviewerFollowup, ReviewTarget

channel = ReviewerFollowup(attempts, attempt.attempt_id, authorize=can_operate)
original = run_adversarial_validation(
    repository, pr, config, github_client=github, backend_manager=manager,
    execution_cwd=worktree, followup=channel, defer_session_persistence=True,
)
target = ReviewTarget(repository, pr["number"], pr["head"]["sha"], attempt.attempt_id)
candidate = channel.follow_up(authenticated_principal, target, instruction)
```

Bind the principal using the host's authenticated operator session. The
trusted callback `can_operate(principal, target)` must return True for this
exact scope. The default denies all operator requests. Use one handle per
attempt. Supply the same ordinary thread, closure, CI and registry inputs as
for any review. Preserve the original result. The returned candidate goes
through ordinary validation with deferred persistence. The caller remains
responsible for ordinary application, publication and merge gates. There is
no GitHub write or approval operation on the handle.

One instruction of up to 4096 UTF-8 bytes can be sent per attempt. A retained
local adapter must support continuation. Muse uses MSP `session/resume` and
checks the returned session identity. A released workspace, restarted process
without the live context, cloud adapter, changed target or superseded attempt
cannot resume. A session ID alone cannot restore workspace authority.
Authorization failure raises PermissionError. FollowupRefused reports missing
or stale context and spent delivery. Transport exceptions can mean uncertain
delivery. Never retry by starting a new review.

The sibling `adversarial_validation_attempts.followups.sqlite3` database
stores the original response and diagnostic, reviewer binding, instruction,
reply and validation outcome by attempt. The reservation commits before the
provider call. An uncertain or unvalidated row consumes the turn even after
restart. Protect this database like the original review evidence. Temporary
verification programs are excluded from raw audit data.

Ordinary PR processing uses the same channel automatically only for the
validator's non-string gap ID diagnostic. The reviewer may omit an offending
ID on a new gap or supply the recorded string for an unambiguous existing
scope. Complete structured content must otherwise match, including evidence,
verdict, gap order and already valid IDs. Ambiguous or incomplete identities,
a changed target, an invalid reply or unavailable continuation leave the
original error in force. The correction cannot start another provider turn.
Missing evidence still blocks approval.
