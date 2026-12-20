# Repository-owned merge-operation resumption

Each engine owns a separate merge-operation scheduler. Before serving, it binds
immutably to the repository passed to `start_automation` and installs its resume
handler. Due enumeration, next-deadline selection, interrupted-effect recovery and
bound status snapshots select only that repository. The shared SQLite database
and retained operation identities are unchanged; no migration is needed.

Ownership uses the existing pending-work repository comparison (ASCII case folding
and surrounding ASCII whitespace removal). A foreign operation is rejected again
at the production handler before a GitHub read, trace execution or candidate
processing. Matching operations use their retained repository identity for those
steps, including when another repository has the same PR number.

After a resumption returns or raises, a still-waiting, same-generation operation
whose deadline remains due receives a durable 30-second reevaluation delay. A
future deadline already set by the effect adapter or governor is preserved,
including a shorter future deadline. Completion, operational blocks, supersession,
running effects, newer generations, receipts and throttle retry counters are not
changed by this delay. A 404 or other escaping exception remains a failed execution,
not evidence that the PR merged or the operation completed. Handled strict-refresh
errors retain their deferred trace outcome.

The deadline survives scheduler reconstruction. If its persistence fails, the
failure is logged and that scheduler keeps a local 30-second floor; this fallback
cannot survive a process restart while the store is unavailable. The scheduler
does not classify unknown exceptions into permanent effect failures, invent
receipts, or create a new automatic retry budget. Explicit effect reconciliation
and existing terminal-state policy remain authoritative.

Controller-App merge mutations and dedicated reviewer-App approval mutations bind
their verified repository, App, installation, and bot identities atomically with
the durable attempt reservation. Tokens may renew without changing that binding;
a conflicting configured principal refuses a new send, while positive read-only
goal reconciliation remains available. Legacy personal merges remain unbound.

Run `bash scripts/test.sh tests/test_merge_operation_resumption_isolation.py
 tests/test_merge_operation_scheduler.py tests/test_merge_operation_state.py
 tests/test_merge_operation_adapter.py tests/test_dashboard_observability.py`
for the bounded production-resumption, state, adapter and dashboard regressions.
The run-loop regression uses a fake clock and queue barriers to observe the real
failure-completion wake, verifies no early retry, then advances to the durable
deadline. It retains a confirmed approval receipt and nonzero merge-throttle
history to check that pacing preserves existing evidence.

A strict refresh that observes a closed or merged PR ends resumption before
candidate dispatch or implementation-slot admission, including when the head
still matches the retained operation. The operation becomes superseded without
inventing a merge receipt or changing the retained approval/merge effects.
The equivalent pending PR-evaluation handler also supersedes its obligation.
Both paths retire CI watches, schedule Issue-owned reclamation, and run ordinary
slot reconciliation. A standalone PR slot can therefore be released without
being reacquired by each stale merge retry; live executions and uncertain
ownership continue to retain capacity under the existing reconciliation rules.
A changed head on a terminal PR follows this terminal path as well.

Both production resumptions emit their existing resume-refresh stage with
`SUPERSEDED` and reason `PR is terminal`; the dashboard detail view describes an
obsolete resumption rather than claiming a new merge. Run
`bash scripts/test.sh tests/test_terminal_pr_resumption.py` for same/changed-head,
closed/merged, pending/merge resumption, retained live execution, durable removal
from due work, and mounted detail projection regressions.

## Destination checks on a fresh send

For an [implementation role with an explicit Issue destination](workflow-pr-role-bindings.md#explicit-issue-destinations),
the controller checks the live PR base and work head at the final authorization
of a new approval or merge. This applies after review discovery, on fallback
attempts and after scheduler restart. A same-head change to a different branch,
missing identity or unavailable evidence leaves the operation unresolved.
A later attempt must pass the normal ownership, review and CI gates again.

GitHub can change the base after authorization. When a response is lost, the
controller can retain the native merge receipt for the exact PR and head
without sending another merge. A different base prevents successful Issue
delivery. A squash result may have a different commit ID, and subsequent
commits on the same named branch do not invalidate delivery.
