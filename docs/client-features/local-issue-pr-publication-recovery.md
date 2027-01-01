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

When ordinary PR creation falls back to the implementation summary, it renders
the summary as literal text. References in the summary, such as a mention of
another PR by number, remain prose. Reference validation still applies to the
outgoing body and its Issue directive. The same rendering applies on retry.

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

## Retry only PR creation for an unresolved dispatch

Use the original worker's state, checkout, deployment and OpenSandbox settings.
With personal operator authentication and current repository push permission,
run one of these equivalent commands. The second form selects a job only when
exactly one retained Issue job has that completed push.

```sh
auto-coder pr-safety retry-issue-pr-creation --repo owner/product \
  --job JOB_ID --expected-head FULL_PUSHED_SHA
auto-coder pr-safety retry-issue-pr-creation --repo owner/product \
  --issue ISSUE_NUMBER --expected-head FULL_PUSHED_SHA
```

On a paired worker with a trusted host decision, use the public finalizer
directly. Load the current retained job from the worker's store. The host
adapter's `operator_client.issue_publication_operator_strict(repo)` authenticates
the fresh root-protected decision for that job, execution incarnation and
expected head and returns `host-operator:<digest>`. The worker needs no
personal token. Keep the worker's existing controller App client for GitHub
reads and publication. A recorded digest cannot authorize another send.

```python
from functools import partial

from auto_coder.issue_job_finalizer import IssueJobFinalizer
from auto_coder.issue_processor import publish_issue_job_pr

publisher = partial(publish_issue_job_pr, github=gh, config=config, store=store)
finalizer = IssueJobFinalizer(
    store, slots, gh.find_pr_by_head_branch_strict, publisher, github=gh
)
result = finalizer.retry_pr_creation(job, expected_head, operator_client)
```

Each invocation authorizes at most one create. The controller requires the
original completed result pending publication, unresolved PR and dispatch
checkpoints, identical completed commit and push SHAs, current implementation
owner, dispatch, reserved role, adoption, repository pair and retained workspace.
It verifies the remote work branch and checks all PR states for the branch
and PRs associated with the commit. It repeats discovery at the send boundary
and verifies GitHub's branch tip. A single open PR with the exact repositories,
refs, SHA, Issue closure and original attempt marker can reconcile without a
POST. Each page must be authenticated and preserve the original repository,
filters and page sequence. Conflicting, stale or unreadable evidence defers
publication. GitHub cannot check the expected SHA atomically with creation.
The finalizer repeats discovery and verifies the remote head before association.

The retry create request never follows redirects. A redirect leaves the POST
diagnostic available for reconciliation. If a matching PR appears during
preparation, the send guard saves `reconciled:<number>` before returning.
A failed lookup, a different PR number or a conflicting closing target in the
title or body leaves publication pending. The saved number prevents another
create even if the PR temporarily disappears from the listings.

The controller uses its configured GitHub identity, normal publication marker,
retained summary and fallback PR title. There is no model call, commit, push,
new implementation attempt or manual PR adoption. The job's `pr_create_retry`
effect records operator requests and prior dispatch evidence, including older
text diagnostics. A completed request record says nothing about delivery.
Preparation failure before the send guard leaves `pr_dispatch` intact.
Only the current `pr_dispatch` records the latest provider disposition.
Another lost response remains unresolved unless a marked PR is verified.
Restart never replays the request. A further send requires another invocation.

Exit code zero and JSON disposition `published` indicate the original job
settled with the confirmed PR and owner association. A durable OpenSandbox
implementation also requires the broker's exact session binding. Retain the
original configuration for [same-session repair](opensandbox-issue-implementation.md).
On nonzero exit inspect publication and dispatch evidence before deciding
whether to retry. An accepted PR awaiting association or session binding
continues through ordinary finalization. Never infer non-delivery from absence.

Run the offline CLI and same-session repair fixtures with

```sh
bash scripts/test.sh --ci-tests-only tests/test_issue_pr_creation_retry.py \
  'tests/test_opensandbox_session_publication.py::test_confirmed_issue_publication_controls_normal_ci_runner_and_repair_publisher[retry-False]'
```
