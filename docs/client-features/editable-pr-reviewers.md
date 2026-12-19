# Editable PR review workspaces

Ordinary PR adversarial reviewers and Strong Audit can write verification code,
temporarily modify source or tests, and run focused checks in a private workspace
starting at the admitted PR commit. The controller discards those edits when the
review ends. The implementation owner receives the review's actionable findings
and owns any changes to the PR branch.

For example, a reviewer can reproduce a failure on the submitted code, try a
one-line fix in the private workspace, and rerun the reproducer. The report
includes the input, expected and observed behavior, and the original failing
commit. A successful run with the trial fix is recorded separately. The
implementer can use that observation to choose a fix and commit regression
coverage. CI and independent review then evaluate the implementer's commit.

## Execution and findings

Designated reviews use the backend's editable `options` list. Issue/specification
reviewers and explicitly no-edit invocations use `options_for_noedit`. Ordinary
and Strong routing retain their separate backend selection. Disposable scripts,
logs and generated output belong under `.agent-tmp/` or repository-ignored
paths. The reviewer can also instrument tracked source when a hypothesis
requires it. Reviewers must leave Git HEAD and branches alone and return their
structured response to the controller. This workflow uses the project's
existing private-workspace and container boundaries.

The review records the exact admitted commit and source-file state. The
structured verdict and finding dispositions describe that commit. If the
unmodified code violates an explicit Requirement, ordinary review reports
`NEEDS_FIX`. A missing explicitly required regression also belongs there.
A qualifying material gap in what the existing tests would detect produces
`NEEDS_TESTS`. Strong Audit reports `FINDINGS` with reproducible evidence.
A test added during review can demonstrate the submitted code's behavior.
Its success cannot establish that the required regression exists in the PR.

Tests run after altering the implementation describe an experiment. The
reviewer must identify the tested input, record interrupted or unavailable
checks honestly, and restore the admitted source before final positive or closure
verification. If experimental edits remain, the controller can accept a concrete
blocking finding supported by original-commit evidence. Other outcomes from the
modified source cannot grant approval or closure.

## Existing publication records

Older releases could publish a reviewer patch and require independent review
of the resulting commit. Already-published commits remain in Git history and
continue to require their normal CI and review. During recovery, the controller
preserves a legacy record's identity and evidence. It can retire work
conclusively known to precede a send. When delivery could have started, it
can observe the original candidate on the remote. An unknown result remains
pending. Recovery never initiates or retransmits a reviewer push.

A previously confirmed publication can still admit current-head reassessment
under the existing unresolved-thread checks. That admission leaves the original
thread, normal feedback delivery, independent review and merge rules in force.
