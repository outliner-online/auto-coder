# Single-PR development review without merge

`process-issues --review-without-merge --no-auto-merge --only
https://github.com/owner/repo/pull/123` confines ordinary PR review and eligible
repair to one target and prohibits merge. The target must be exactly
one canonical GitHub PR URL bound to the authenticated selected repository.
Missing targets, Issues, bare numbers, repeated `--only` options, URL suffixes,
repository mismatches, auto-merge, force (including forced checkout cleanup),
retry and resume are rejected before target work. The capability is never
loaded from saved operator configuration and does not apply to another PR.

For the isolated Outliner developer checkout, the targeted command is:

```sh
auto-coder process-issues --repo outliner-online/outliner \
  --only https://github.com/outliner-online/outliner/pull/6107 \
  --no-auto-merge --review-without-merge
```

This command does not require publishing the development binary or waiting for
its CI. The selected product PR must still meet ordinary current CI eligibility.
Repository admission, adopted specifications, reviewer identity and approval
rules, review admission, pending-worker controls, repair ownership, receipts,
duplicate suppression and unknown-delivery reconciliation retain their authority.
Both the checkout lock and shared execution lock remain required. The mode does
not inspect or settle unrelated work on the checkout's current branch.

Ordinary `--no-auto-merge` allows eligible product PRs to go through ordinary
review and any required Strong Audit. Existing same-head review reuse rules
apply. An explicit `--force` on a selected PR can revalidate a retained native
INCONCLUSIVE verdict on the same head under the existing review safeguards.
The `disable-auto-merge` label still stops review coordination before reviewer
execution. Dependency-bot admission and repair policies still apply.

Existing review and repair stage events report progress or refusal. At the
merge boundary, both modes emit `pr.merge-gate` / `Blocked` with the examined
head and reason. The configuration path records `auto_merge=false` and the
scoped opt-in records `review_without_merge=true`. The explicit result is
Deferred at this boundary. Unknown repair delivery retains its ordinary
failure and duplicate-send controls.

The Outliner supervisor's narrower
`--review-after-ci-recovery HEAD:WORKFLOW_ID:RUN:ATTEMPT:PATH`
capability also requires this scoped mode. It rechecks fresh same-head normal
native success in the SAME configured workflow newer than its verified failed
run/attempt and admits only an
unattempted independent review. It cannot send repairs or merge; prior review
attempts, audit records and unknown publication retain their durable fences.
Claimed-addressed threads retain their ordinary independent-validation route.
Historical uncertain invocations without typed review-absence proof remain
blocked, including the supplied #6127 v1 receipt. See
[the supervisor recovery contract](outliner-development-review-supervisor.md#first-independent-review-after-native-ci-recovery).

Every merge entry is fenced before durable merge reconciliation, approval,
merge/auto-merge or post-merge Issue closure. Closed-product settlement and PR
closure recovery are also held in this mode. If the PR closes during review,
the scoped command skips the ordinary post-processing checkout and pull.

With an empty ordinary backend pool, the scoped command can still process its
selected PR and initialize a dedicated no-edit backend. It skips ordinary
backend prerequisites and uses the existing ownership and publication checks
to select any eligible retained correction.

Offline regression coverage in `tests/test_review_without_merge.py` joins the
actual CLI, strict candidate lookup, ownership admission and PR coordinator with
existing adopted-specification, CI and synthetic review fixtures. It covers
ordinary review, same-head explicit revalidation, correction delivery and receipt
suppression, passing review with merge enabled or disabled, invalid input, target
confinement, both lock layers, pending controls, pending CI and the mounted
dashboard merge-gate event.

The Python parser and callback retain the scalar `only_target` argument. Ordinary
repeated `--only` options select the last value. A Click option callback records
the occurrence count in context metadata so the opt-in can reject repeated
selections without changing the parser's parameter name or scanning argv.

Synchronous mergeability remediation carries the selected PR scope through base
update and conflict resolution. Failure still aborts the local Git merge, but
scoped conflict fallback returns before reading linked Issues, reopening them or
incrementing their attempts. Ordinary fallback and successful exact-PR conflict
repair retain their existing behavior. The real local-Git scoped/ordinary
regression is in `tests/test_base_update_execution_git.py`; it enters remediation,
base update, conflict resolution and the unmocked fallback helper. Provider
response and GitHub effects are controlled synthetic boundaries.

Scoped target discovery is read-only until the authenticated strict PR reader
identifies the requested product PR. A native 404, including a number belonging
to an Issue, reports an absent or unavailable PR without recording absence,
retiring CI watches, reclaiming ownership/checkpoints or initializing pending-work
admission. Forbidden, transport, credential and mismatched-identity failures also
leave that bookkeeping untouched. There is no fallback to Issue discovery.
Once the PR is identified, pending-work admission and all ordinary CI, ownership,
adoption and review gates still apply. Ordinary explicit/worker authenticated 404
handling retains its existing absence observation and reclamation behavior.
`tests/test_review_without_merge.py` covers both routes through the actual CLI,
strict controller reader and engine using isolated SQLite stores and mock native
HTTP, including successful review and admission/CI refusal controls.
