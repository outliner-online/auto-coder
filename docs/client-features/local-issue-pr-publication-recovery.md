# Local Issue PR publication recovery

After local implementation, a clean working tree does not imply that a pull
request has been published. If there are no new changes to commit, Auto-Coder
fetches the intended PR base from origin and checks the effective diff from that
base's merge point to HEAD. When existing committed changes remain, it pushes
the work branch through the centralized Git helper and creates the missing PR
using the normal Issue PR publication path. An existing PR is reused and retains
implementation ownership just like a newly created PR.

Failed fetches, diff inspection, or pushes never authorize PR creation. If the
branch has no effective diff, Auto-Coder reports that a PR cannot be created and
leaves the Issue open; it does not manufacture an empty PR. Implementation prose
such as "already implemented", "invalid", or "closed" never closes an Issue or
produces a fabricated close/comment action. The PR's closing directive remains
the normal completion mechanism when the implementation is merged.

The existing `issue.local-commit-push` stage reports `COMPLETED` after existing
changes are pushed, `FAILED` on publication preparation errors, and `SKIPPED`
for an empty diff. An empty diff also emits `issue.pr-publication` as `BLOCKED`
with its reason. PR creation/reuse retains the existing publication-stage
outcomes and trace schema. Regression coverage is in
`tests/test_issue_processor.py::TestKeepLabelOnPRCreation`.

Completed asynchronous Issue jobs use a stricter job-scoped finalizer. It
validates the exact result artifact, execution incarnation, retained workspace,
source commit, and work branch before committing. Commit, push, PR, and owner
association each receive a durable effect checkpoint. On restart, completed
effects are reused and only missing effects resume; the editing backend is never
invoked by this continuation.

Pushes are confirmed against the remote branch before PR publication. PR
creation is always followed by authoritative branch lookup, so a lost create
response reuses the remotely created PR rather than creating another one.
Unavailable or contradictory lookup evidence remains pending, as do failed or
ambiguous pushes. `CANNOT_FIX` and authenticated no-change results settle with
distinct dispositions and cannot manufacture a PR. Implementation ownership is
associated only after the exact closing PR is confirmed and otherwise remains
reserved for normal lifecycle recovery.

Regression coverage for the asynchronous boundary is in
`tests/test_issue_job_finalizer.py`.

For an explicitly targeted Issue the finalizer verifies the retained
destination, exact source ref, source commit and publication remote. It
permits a newer commit on the same destination branch. The work commit
must have the pinned source as its sole parent. A create-only Git lease
prevents an unrelated work head appearing after inspection from receiving
the push. The publisher computes PR history inside the job workspace and
checks the live target again immediately before sending the create.
GitHub's independent PR observation must agree with the job's bound base
and work head. A mismatch leaves the original job pending for reconciliation
without retargeting the PR or invoking the model again.

The workspace checkpoint also binds the exact implementation-owner incarnation
and generation, the controller checkout's authoritative publication remote, and
a complete filesystem identity (content, mode, and symlink state). Finalization
refuses a replacement owner or any post-checkpoint workspace drift. A commit
that completed immediately before a checkpointing crash is recovered only when
it is the clean, direct child of the pinned source and still represents that
complete filesystem identity.

PR reconciliation uses a strict all-state head-branch lookup that propagates
API failures. Once creation has been requested, a missing or unavailable lookup
cannot authorize another create request; recovery waits until the original open
or closed PR can be authoritatively identified.

Finalizing an already settled job reads its exact result artifact and completed
publication receipts, returning the confirmed terminal disposition without Git
or GitHub effects. This remains valid after workspace disposal and prevents a
competing daemon finalizer from making the waiting command report pending after
publication has completed. Missing or contradictory receipts do not authorize
success. Real-Git replay and terminal-failure coverage is in
`tests/test_issue_job_finalizer.py`.

For an [explicit Issue destination](workflow-pr-role-bindings.md#explicit-issue-destinations),
the finalizer confirms the live PR coordinates before attaching the PR to the
job or its implementation slot. A mismatch leaves the existing publication
attempt pending. Recovery can resume when the original destination and
ownership are again verifiable, without another create request.

## Inspecting an unconfirmed create

After worker exit, read the `pr_dispatch` effect for the job ID and execution
incarnation with `LocalJobStore.get_effect_strict`. Inspection does not run
finalization. When the create POST has a request outcome, the indeterminate
effect's JSON evidence records its `attempt_id`, HTTP `status`, `classification`,
`delivery` and `github_request_id`. A token mint, redirected GET or later
lookup cannot supply those fields. Unavailable status or request ID is `null`.
Retained IDs are at most 128 ASCII characters, start with a letter or digit
and contain only letters, digits, colons and hyphens. Before recording the
POST event or dispatch evidence, the controller filters credential and
request field echoes. It also omits IDs that share eight consecutive
characters with the request, source summary or Issue title, ignoring case
and surrounding text. A short title can still overlap a hexadecimal group
in a legitimate ID. The record excludes header maps, request content,
provider messages and response bodies.

For example, 422 and 502 can both be classified as `remote_error`. A response
interrupted after headers retains the observed status. A 201 response without
a usable PR number (a positive integer) records `response_processing_failure`
and leaves publication pending. A 302 followed by a failed GET
retains the POST's `redirect` evidence. A timeout before headers has no status
and retains `indeterminate_after_possible_send`. None of these
observations authorizes another create or implementation. An absent PR on
lookup leaves the dispatch evidence intact. Successful reconciliation replaces
it with the existing `reconciled:<number>` receipt.

Regression coverage is in
`tests/test_issue_job_finalizer.py::test_controller_create_evidence_survives_restart`.
