# Structured PR processing outcomes

Automatic collection checks bot authors after native ingress and before shared-branch
closure, empty-diff cleanup or priority scheduling. Unattended workers check before
adjudication and repeat the check on the refreshed PR before reserved cleanup.
These checks apply even when dependency filters are disabled. They accept
the exact Dependabot account, verified publication origins and confirmed
managed implementation roles. Earlier Claude Routine PRs can also use a direct
PR binding or a unique accepted run recording that PR number with consistent
publication coordinates. Issue references and session links cannot supply
that association. The local controller route requires both
the authenticated login and numeric account ID to match the native author
alongside local implementation signals. A copied marker or task link alone
cannot admit a bot. Ordinary human PRs retain the author allowlist and
standard review gates.

The dependency-bot processing policy (`IGNORE_DEPENDABOT_PRS`,
`AUTO_MERGE_DEPENDABOT_PRS`) is enforced by one shared decision
(`evaluate_dependency_bot_admission` in `src/auto_coder/pr_processor.py`) at
the common PR-processing boundary in
`AutomationEngine._process_single_candidate_unified_impl`, immediately after
the PR author-allowlist check and before any implementation reservation,
execution, or admission-related PR membership is created. This applies to
every PR-processing origin -- startup-discovered and webhook-invalidated
PRs, synchronous `run()` candidates, explicit single-target processing, and
pending-work/merge-operation resumption -- not only the optional prefilter
retained in `AutomationEngine._get_candidates` for priority scheduling. When
`AUTO_MERGE_DEPENDABOT_PRS` is enabled, the common gate re-fetches
cache-bypassing PR metadata and same-HEAD CI evidence for the current
evaluation and reconfirms the PR's open/mergeable/HEAD facts again after
that CI read, rather than reusing whatever the collector or an earlier
evaluation already decided; a policy refusal is `SKIPPED` with a specific
reason, while unavailable/incomplete evidence is retryable `DEFERRED`, and
neither outcome disturbs an already-retained implementation owner.

PRs authored by GitHub's actual `dependabot[bot]` account pass those same
admission gates but do not reserve, borrow, settle, or reclaim ordinary feature
implementation slots. The exemption is exact-author based; Renovate, other bot
accounts, branch names and dependency-themed titles retain ordinary accounting.
The common path refreshes the authoritative PR identity and repeats dependency
policy under the existing nonblocking cross-process PR mutation lock. It holds
that lock through ordinary PR processing, including explicit `--only --force`
entry. A busy lock or retained implementation/provider/local-repair ownership
defers processing rather than overlapping another worker. Existing scheduler
concurrency, graceful drain, exact-head CI, independent approval and merge
operation receipts remain controlling. The exemption does not migrate or release
old feature owners.

Temporary slotless admission holds (a busy PR/logical-owner lock, retained local
execution/repair, or unavailable authoritative metadata/readiness) carry a
60-second retry deadline into the existing durable PR invalidation scheduler.
The first event remains unfinished even when no CI watch has been installed;
the deadline survives restart, respects existing longer bounds, and resumes
through fresh ordinary admission without another webhook or a free feature
slot. Confirmed policy refusal and changed author/identity do not create timed
retry loops.

Stored provider-session membership is ownership evidence, not a liveness signal.
Membership alone remains an observable deferral with no timed retry or deletion.
Generic PR reconciliation retains an open PR and only retires its owner after
authoritative terminal evidence. Consequently, old PR provider membership can
continue blocking admission pending independently authorized lifecycle settlement
and a later reevaluation. This change neither polls providers nor guesses that
stored sessions are stale.

An actual `dependabot[bot]` PR with an authoritative current terminal CI failure
may instead be adopted into ordinary compatibility repair when automatic repair
is enabled. Adoption is stored before feature-capacity reservation, is scoped to
the repository and PR, and survives restarts and later heads. Participating PRs
use ordinary capacity, durable local jobs, exact-head publication, review and
thread gates; they retain their real bot authorship. An unreadable participation
store defers routing rather than silently restoring the dependency-only shortcut.
The initial red CI fact authorizes diagnosis, not an assertion that the dependency
update caused the failure. Both settings of `AUTO_MERGE_DEPENDABOT_PRS`
permit this repair. The agent receives the admitted base-to-head diff (bounded
by the configured PR diff limit) and CI diagnostics. It must retain the update,
required behavior and checks, migrating versioned patches as necessary.
A green head arriving before job admission still uses ordinary capacity and
review gates. Without a linked specification, the controller does not invent
an adversarial review verdict.

Healthy, never-adopted Dependabot updates remain on the slotless path even when
ordinary feature capacity is full. `IGNORE_DEPENDABOT_PRS` takes precedence and
requires no participation storage. Other authors keep their existing policy.
If the required store cannot open, collection withholds the affected PR and
common admission defers it for retry. An empty store still permits the green
slotless route. Participation, capacity waiting, durable-job acceptance and
publication continue to use their existing structured stages and effect receipts;
`pr.dependabot-repair-participation` records only durable route adoption, never a
successful repair or merge.

Codex Cloud pull requests whose authoritative remote head is the shared
``work`` branch are rejected at the common merge/review boundary before CI,
adversarial validation, repair delivery, checkout, or merge work. PR metadata
is refreshed from GitHub without cache before every safety decision; a
failed or incomplete refresh fails the processing pass closed. The existing
task is asked to republish from a task-specific branch, retaining linked-Issue
ownership only when that request succeeds.

PR processing propagates a machine-readable `success`, `deferred`, or `failed`
outcome through the automation engine. Internal exceptions remain visible in the
human-readable action diagnostics and are also added to the top-level errors, so
single-item completion output cannot report a false success. Expected states such
as red CI, merge gates, and cloud-task waits remain deferred rather than failures.

Reusing an authoritative saved adversarial-validation `ERROR` for the same head
is also deferred: that evaluation observed an existing merge blocker; it did not
execute and fail validation again. The saved verdict and review history remain
unchanged. The worker acknowledges that invalidation evaluation without creating
an `operational_processing_failure` backoff or a timed validation retry. New
external invalidations still reevaluate current evidence. A changed head or another
supported explicit revalidation trigger is required to run validation again;
the saved `ERROR` never authorizes merge. A newly executed validation error or a
failure to resolve the reviewer App identity or read the authoritative saved
result remains a processing failure. This also applies to the early unresolved
review-thread gate: an identity, native-review or required legacy-fallback read
failure preserves its original diagnostic and returns failed before ordinary
provenance waiting or repair delegation. The worker retains that unfinished
evaluation through its existing operational-failure backoff rather than
acknowledging it. A successful read with unresolved provenance still defers
normally without requesting a code repair.

The required legacy fallback uses `get_pr_comments_strict`, which performs a
fresh read and preserves failures below the public comment reader. A failed
REST read cannot be interpreted as an empty legacy history. An authenticated
matching native review remains authoritative without requiring that fallback;
ordinary informational `get_pr_comments` reads retain their best-effort behavior.

Reaching `MAX_ADVERSARIAL_VALIDATIONS` does not bypass this saved-error wait.
An applicable same-head `ERROR` still enters the ordinary trigger/reuse decision
before the review-limit shortcut can grant merge eligibility. Force and eligible
changed-provenance evidence retain their existing revalidation semantics; an old
head's `ERROR` does not become an applicable current-head verdict. Other
review-limit policies remain unchanged.

The `pr.adversarial-validation` stage records this wait as `deferred` with
`effect=saved-validation-wait`, the exact `examined_head`, `saved_verdict=ERROR`,
and `reason=saved_error_requires_revalidation_trigger`. The worker also reports
deferred processing, preserving the distinction from successful PR completion.

The durable worker logs deferred PR processing explicitly, with the action
diagnostics that explain the wait. Its `Worker` trace carries `outcome=deferred`
and those actions; a deferred repair is never logged as successfully processed.

An explicit PR admission `SKIPPED` result is logged as evaluated/skipped, with
its original reason and actions, even when the legacy processing outcome is
`SUCCESS`. Other error-free PR evaluations use `outcome=evaluated` and
`effect_confirmation=not_inferred`; this generic worker diagnostic does not
certify a commit, repair dispatch, review publication or merge. Confirmed effects
remain owned by their existing effect-specific stages and receipts. Issue
reporting, eligibility, claim acknowledgement and retry behavior are unchanged.
The existing dashboard legacy-log table projects the same diagnostic message and
details. Regression: `tests/test_pr_worker_observation_status.py`.

A successful exact-head CI evaluation selects the merge route once. If its final
strong-audit gate is still pending or the merge operation does not confirm
completion, processing returns a deferred merge disposition and does not fall
through to CI-failure repair. The existing audit and durable merge-operation state
remain owned by their normal recovery paths; a later current CI evaluation may
still independently select CI repair when it establishes an actionable failure.

Codex CLI provider transport failures are classified from structured diagnostic
events (with a conservative text fallback). Exhausted reconnects defer the
current target to normal scheduling without consuming an implementation attempt,
while preserving the provider status and endpoint diagnostic for operators.

Abnormal PR histories add the distinct `blocked` processing outcome. A first
Revert or exhausted commit budget is an external-intervention state, not a
retryable repair or successful PR effect. Its durable worker evaluation is
acknowledged with an explicit blocked diagnostic and no timed repair retry.
See [PR automation intervention stops](pr-automation-intervention-stop.md).

## Ordinary review diagnostic webhooks

A signed GitHub `pull_request_review/submitted` for the controller's own
ordinary `ERROR` diagnostic does not invalidate the PR. Before submitting
the native `COMMENT`, the publisher indexes the repository, PR, reviewed
head, authenticated reviewer App bot login and exact attempt-bearing body
as a single digest in `~/.auto-coder/review_diagnostic_echo.db`. The POST
receipt or a matching signed submission binds the native review ID, whichever
arrives first. Replays use that same ID across worker restarts. The index
contains no review text and grants no authority to merge or reuse a verdict.

The publisher and webhook receiver must share this state. An unavailable index,
unsigned route, changed head, different author or review, or missing identity
evidence leaves normal intake active. Review edits, dismissals, approvals,
thread events and explicit reevaluation keep their existing behavior.
A suppressed delivery creates no worker evaluation and leaves any existing
operational failure deadline intact.
