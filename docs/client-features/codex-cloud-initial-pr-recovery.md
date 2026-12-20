# Codex Cloud initial PR recovery

The continuously running service recovers repository-scoped accepted Codex
Cloud runs and polls each coherent current Issue attempt independently.  A
fresh completed current-turn observation with complete negative GitHub PR
evidence starts a durable 120-second grace period.  If a fresh pre-send check
still finds no matching PR, the service sends the existing task one exact
`Create PR` message with QA mode disabled.  A crash-safe claim permits at most
one such automatic POST per task, including rejected or indeterminate sends.
The monitor uses its repository-bound controller GitHub App client to verify
the admitted Issue receipt both when establishing the production fence and
again under the owner lock before reserving the send.

For an explicitly targeted run, the last pre-reservation check under that
lock also verifies the original Issue binding, launch coordinates and current
remote branch. If the branch disappears or cannot be read, recovery waits
without spending the one allowed reminder. Restoring the same branch permits
the normal preflight on the existing task. This check applies to new sends.
Evidence of an already published PR follows the native PR checks below.

Only a verified matching GitHub PR counts as publication.  Open PRs discovered
by polling are handed to the ordinary durable PR-processing queue without a
webhook; publication remains monotonic, and accepted/indeterminate reminders
continue observation without minting a replacement task or reminder budget.
Publication attribution uses that same repository-bound controller client to
verify the admitted Issue receipt. Ordinary PR processing can also reconcile a
pending Codex publication role from its existing native PR metadata read before
applying the managed contract gate. Both paths retain the exact adopted
specification, execution incarnation, publication attempt and base/head checks;
missing authority or a mismatched role cannot establish an implementation edge.
Synthetic App-only coverage is in
`tests/test_managed_codex_app_pr_attribution.py`, including restart and replay.

Initial-publication polling ends durably once an open PR has been accepted by
the ordinary PR queue. A verified previously published closed/merged PR also
completes recovery without queueing it. Both paths retain the PR number and mark
the handoff responsibility complete for retirement accounting. Later unavailable
provider or GitHub observations cannot revive this completed recovery, including
after a daemon restart. Failed queue admission or completion persistence remains
retryable; publication alone never suppresses an unfinished open-PR handoff.
Missing or unrecognized GitHub PR lifecycle state remains unknown and cannot
establish closed/merged completion.

This monitor has no execution-trace scope of its own. Completed recovery emits
no further waiting logs or synthetic PR-processing events; ordinary queued PR
processing and capacity reclamation retain their existing dashboard traces.

Candidate enumeration does not grant ownership or make another Issue's authority
relevant. The observer reads strict PR details, then limits attribution ambiguity
to the exact Issue closing relation, native connection, retained PR association,
supported exact task URL, or expected repository/head. A generic timeline
cross-reference to an unrelated open or closed PR cannot block recovery merely
because that PR's own authority is unavailable. Relevant conflicting/unavailable
attribution, incomplete strict reads, multiple matching publications and changed
durable launch/head bindings still prevent action. Relevance never replaces the
existing adopted specification, receipt and publication-role checks. An exact
task URL with unresolved origin remains ambiguous even without a closing reference
or matching head; it does not authorize ownership of another Issue/repository.
Durable origin records remain discovery/relevance evidence after mutable PR text
changes. Publication still requires the original base/head coordinates. In this
ordinary initial-publication observer only, missing mutable closing text may be
reconciled against an already verified origin when the exact native PR still
matches the original confirmed and active implementation role, run identity,
base/head, adopted specification and current receipt. This check never establishes
a new role/origin and never overrides conflicting or unavailable attribution.
A second native PR replaying the same publication proof remains ambiguous; its
presence cannot replace the original PR's retained attribution or queue handoff.

The observer also enumerates all lifecycle states for the exact expected head
using fresh paginated REST reads. An unlinked closed PR cannot be excluded merely
because open-PR enumeration and the Issue timeline are empty. Missing or failed
pages remain unknown.

After spending the one-shot send allowance, a newer user/assistant pair is not
proof of the reminder's completion. The monitor uses complete native turn history
and the existing exact follow-up correlation: the sole `Create PR` user request
must descend from the reserved assistant baseline, and its sole completed response
must match the settled current task. Missing graph edges, sibling requests,
unrelated text, stale current turns and contradictory metadata remain unknown.
The native task-details `current_assistant_turn` must have the exact current
assistant ID, `turn_status: completed`, `pull_request_status: not_created` and
`pull_request_data: null`. Installed responses need no latest-turn display.
Task-wide fields, draft output artifacts and synthetic display metadata do not
supply this proof. An inconsistent assistant identity or non-null PR data remains
unknown. Even native `not_created` occurs on later turns of successfully published
tasks, so only its conjunction with exact continuation and native GitHub evidence
can establish confirmed absence. Unsupported or missing metadata remains unknown; narrative success does not prove publication.

After the existing grace period on that exact completed continuation, the
monitor refreshes native GitHub and exact current-run/provider evidence after
the bounded graph read before the recovery record becomes `attention_needed`.
Changed bindings, superseding attempts, new native PRs and failed refreshes
prevent terminal absence from being recorded. Its `manual_recovery_required` reason
and warning retain the repository, Issue, exact task, user/assistant turns and
expected head when available. Operators should inspect those coordinates and the
native GitHub evidence, recover the existing exportable diff manually if needed,
and independently verify publication. The underlying provider failure cause is
unknown. This outcome grants no resend, automatic push/PR creation, replacement
task or retirement permission. The diagnostic explicitly says that the automatic
send budget is exhausted and the provider publication transport failure reason
remains unknown. Uncertain evidence retains the spent budget and
an explicit `publication_unknown` reason when exact continuation or provider PR
metadata cannot be established.

Native PR observation still precedes terminal-state handling. A late matching PR
is checked against the original durable publication role and handed to the ordinary
queue once; closed/merged publication completes without queueing. Repeated polls
and restart cannot mint another send or repeat a completed handoff. Offline
transport-to-observer-to-monitor regressions for both incident shapes and these
boundaries are in `tests/test_codex_initial_publication_reconciliation.py`.

For [explicit Issue destinations](workflow-pr-role-bindings.md#explicit-issue-destinations),
the monitor refreshes the candidate from GitHub before recording the handoff.
It checks the reported open or closed state as well as both repositories and
branch names. A missing or redirected base keeps recovery pending and does
not authorize another publication request.
