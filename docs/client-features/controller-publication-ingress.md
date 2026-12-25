# Controller publication and ordinary PR review

A confirmed implementation role locates a local job by its publication key.
For a controller-published `codex-exec-cloud` PR, ordinary review validates the
settled job, authenticated result, commit and push, PR dispatch, PR number and
association. It also checks current dispatch ownership, slot incarnation and
generation, adoption, and the open native PR coordinates. A later head requires
native ancestry. A moved observation, missing result or contradictory receipt
defers processing before review. A supplied origin marker cannot establish
ownership. Review eligibility does not require an old competition record or a
repair conversation. A correction still requires the independently verified
repair route and history.

PR collection, dispatch, resumption and direct processing use `evaluate_pr_ingress`.
The merge path rechecks publication against its fresh PR read. Ordinary author,
capacity, CI, review, approval and merge gates continue to apply. An unrelated PR
with no managed publication evidence proceeds to those ordinary gates without
acquiring provider authority. An unavailable or conflicting publication check
emits `pr.origin-validation` with a deferred reason. A retryable managed Codex
source read retains the existing `pr.codex-origin-revalidation` deadline.

## Task references in ordinary PRs

A human PR can close an Issue and cite several accepted historical tasks
without establishing competing owners. Ordinary review and merge preflight
continue if the only conflict comes from those references. This includes
one legacy head match with a secondary reference. A single task link cannot
retarget a known publication from another branch or repository, even when
the PR closes the same Issue. This check precedes legacy attribution and
managed role confirmation. A link during an inventory outage
also supplies no authority. The Cloud resolver still reports conflict or
unavailability and selects no repair recipient.

Two launches independently claiming the same exact publication head, a
numbered association, retained origin, matching workflow role or managed head
still require reconciliation. Incomplete evidence for the current managed
publication defers processing.

## Optional history reads

A human or local PR with an identified author, head ref and SHA can reach
ordinary review and final merge preflight if only the accepted-launch list,
linked Issue history or unbound local job index is unreadable. This requires
no retained implementation binding, matching workflow reservation or other
publication claim. The failed read grants no Cloud authority. A PR-specific
origin store failure, a native read failure or uncertainty about a managed
publication still defers. This includes incomplete managed launch coordinates,
missing receipts and unavailable source Issue proof.

## Retired provider inventory

No Jules transport, timeout, automatic replacement, review fence, competition
selection, cleanup, or merge hook runs. Existing stores are left in place.
`ProviderType.JULES` decodes historical repair evidence. The adapter registry
accepts only supported providers. The reserved `stale-jules-recovery-` request
prefix distinguishes stored automatic requests from manual retry authority.
Unknown provider membership remains unverified for slot retirement. Historical
configuration examples, migration notes, negative test inputs and timing data
do not register a provider or authorize a job.

## Offline verification

Run `bash scripts/test.sh --ci-tests-only tests/test_cloud_pr_followup.py::test_controller_publication_ordinary_review_ingress tests/test_issue_publication_recovery_ingress.py`.
The first case creates an isolated Issue #6221 job and PR #6270 through the
publication finalizer, substitutes the incident SHA in native and stored fixture
evidence, then drives the ordinary processor through the review-thread read.
It also checks that the direct merge entry exits before any preflight reads
when automatic merge is disabled. The merge-enabled probe runs on a fresh
fixture snapshot and stops at the allowance read after origin validation.
Wrong association, missing result and moved head stop before both the review and
allowance reads. The second file covers independent operator recovery and the
mounted dashboard detail.

### Issue #3447 verification record

The isolated #3446 replay used head `8b37b41a687dc2e20def81d90a782be985c325f4`
and the ordinary processor after native delivery. It did not send a webhook
or contact GitHub. The verified case reached the review-thread read. Wrong PR
association, absent result and head movement deferred before that read.
No case opened a PR, submitted a correction or merged.

Across four scoped runs, 997 distinct cases passed, including the rerun of
the foreign bot identity check. Two producer cases timed out. Earlier async
worker and cross-user checks also remain unverified in this sandbox.
Black, isort and flake8 checked the changed Python files. Package-wide
mypy checked 488 source files. The historical automation report under
`reports/`, archived migration guide, requirement declaration and test timing
records remain unchanged. No stored data migration is required.
