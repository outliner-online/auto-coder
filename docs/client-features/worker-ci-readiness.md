# Worker decisions for current required CI

The opt-in readiness decision uses the ordinary in-handler result for one
open PR in the worker repository. Its purpose is to tell a subscriber when
a particular revision merits another look. The original controller gates
retain all review, deployment, repair and merge authority.

## Evidence and request cost

A completion identifies a particular native operation. A completed check
must match its check-run ID, App ID, name and accepted conclusion. An
Actions job also needs the exact native check link, GitHub Actions publisher,
job URL and newest explicit run attempt. A successful legacy status must
match the current status ID and context. Workflow and suite names, retrieval
hints and unrelated successes cannot stand in for an applicable result.

The worker keeps the uncoerced check fields from the ordinary inventory.
Pending, empty, stale or incomplete ordinary evidence cannot start a branch
decision. On a passing ordinary result, the worker can use one branch read,
each necessary active-rule and combined-status page once, and a final strict
PR read. The last read also serves any native workflow, scanning, quality or
deployment rule. There is no additional inventory of runs, checks, jobs or
logs. Within the same batch the same current decision needs no further
GitHub reads. An unavailable decision leaves ordinary processing intact.

The effective policy combines classic checks and active branch rules.
A publisher-qualified context requires its GitHub App. Failed legacy
statuses and an unsuccessful nonempty combined status block the decision.
GitHub can report a pending aggregate for an empty legacy status list.
That empty list cannot supply a required result. A check may finish with
success, neutral or skipped under the existing check policy.

An unprotected branch or a branch without any identified required check
or status supplies no readiness verdict. Ambiguous duplicate operations,
an unrelated completion, a changed head or base, or an invalidated claim
also suppress readiness. The optional evaluator preserves the ordinary
PR route and its diagnostics. Wire-level regression coverage lives in
`tests/test_ci_ready_evaluation.py` and `tests/test_pr_ci_diagnostic_reads.py`.
