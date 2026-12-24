# Native sibling dependency reconciliation

GitHub Issue lifecycle, native dependency, and sub-issue deliveries now create
a durable repository-scoped reevaluation obligation before acknowledgement.
The obligation conservatively rediscovers every open Issue (including body-only
declarations), coalesces duplicate deliveries, survives restart, and feeds each
identity through normal authoritative intake. Endpoint Issue numbers are used
only when their repository identity matches the monitored repository. Startup
performs the same open-Issue reconstruction, while creation-anchored
stabilization remains the only fixed eligibility delay.

## Initial owner submission for specification review

For an explicit [Children checklist](managed-family-submission.md), Auto-Coder
reconciles missing parent links first. Without a checklist the native direct
links define membership.
An authorized owner can request review by applying `review-ready` to the
parent. For each child with a supported `Parent-Issue:`, `Blocked-By: #17, #19`
specifies the complete set of its direct prerequisites. An empty `Blocked-By:`
clears incoming sibling dependencies. Omitting the declaration preserves the
native dependencies and includes them in validation.

Before any dependency write, Auto-Coder checks the entire desired graph,
including native edges retained for children without declarations. Every
target must be a distinct sibling Issue in the same repository. A cycle,
self-reference, conflicting declaration or invalid family relationship stops
the submission without changing any edge. Incomplete observations defer it.

For a valid submission, Auto-Coder applies only the required removals and
additions using stable GitHub Issue IDs. It reads the full family back from
GitHub and checks its identity, membership and incoming dependencies against
the submitted intent before accepting a plan or drafting a specification.
A successful write response alone cannot satisfy this check. After a partial
update or lost response, a retry checks the current submission and reads
the graph again so it can apply only the remaining changes.

Ordinary observation without a valid submission cannot change dependencies.
Verification of an accepted plan and the explicit `management submit-work`
command require matching native dependencies and do not repair differences.

## Declaration and implementation rules

A standalone Issue may carry an empty `Blocked-By:` to mean no sibling
prerequisites only when its parent declaration is absent and a strict GitHub
read confirms no native parent. Nonempty/malformed declarations, invalid parent
metadata, native children without supported parent declarations, and unavailable
parent reads do not receive this exception.

Valid open direct or transitive prerequisites defer implementation while
allowing specification review. In a
[submitted specification family](managed-family-submission.md), each declared
direct prerequisite must currently be closed on GitHub. Reopening it blocks
new starts. Tracking-parent completion still requires verified product delivery
and settled specification cleanup for all children.

The earlier Issue-body workflow used native closure as dependency evidence.
Its final dispatch check reported `issue.sibling-dependency-gate` as completed
(dependency check satisfied), blocked (invalid), or deferred (waiting or
unavailable). Invalid declarations led to a reusable diagnostic and withdrawal
of readiness from the declaring child and its parent. Ambiguous or failed
GitHub operations deferred processing without withdrawing readiness.

Issue numbers do not imply precedence. Independent eligible siblings may run
concurrently; numeric ordering is used only as a deterministic presentation
tie-breaker. Authors must express required order explicitly: every generated
child should accompany `Parent-Issue: #<parent>` with `Blocked-By:` (empty for a
dependency root, or comma-separated local references such as `#12, #34`).
Dependency metadata is structural and remains outside the child's normative
`## Requirements` section. Existing unannotated families use their reconciled
native dependency edges and receive no historical number-based backfill.
