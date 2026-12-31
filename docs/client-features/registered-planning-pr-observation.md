# Registered planning pull-request observation

The ordinary implementation controller periodically observes only confirmed
specification and cancellation-cleanup pull-request role bindings. Each read is
addressed by the binding's actual repository and PR number, so an equal PR
number in the implementation repository is a different subject. Repository
listing, webhook text, branch names, and Dependabot metadata cannot create a
planning role or an implementation candidate.

At startup and once per normal 60-second producer maintenance cycle, the
controller fetches current PR identity/state and complete native reviews. Check
observations returned with the authoritative PR snapshot are forwarded when
available. The snapshot includes the recorded role and implementation owner,
actual head, base repository/branch, open/closed and native merge state, and a
content revision. The controller durably accepts it into a repository-qualified,
role-specific specification/cleanup handoff inbox; producer staging is
acknowledged only after that acceptance, and the inbox retains the revision
until the role consumer acknowledges it. The normal controller owns a production
role consumer that reads that inbox, retains current specification and cleanup
work separately, and wakes the matching role lane for every new revision. A role
stage acknowledges the exact revision it accepted; superseded offers are
discarded against the consumer's durable current occurrence. Distinct returns
to identical PR content receive distinct delivery identities, so an
acknowledgement from an earlier occurrence cannot erase later work. A failed refresh
or binding-ledger enumeration leaves the prior snapshot pending for retry but
withdraws it from current role delivery. An unavailable role inbox likewise
withdraws current offers without requiring a read merely to do so; it does not
acknowledge or delete durable work. Unavailability never implies pass, closure,
merge, or publication. A successful later pass or restart refreshes the
registered identity from GitHub before delivery. Queued offers are compared by
both revision and delivery identity, so a superseded identical-content
occurrence is never returned as current work.
When one binding is unavailable during a partial refresh, only that binding's
offer is withdrawn. Its durable occurrence is offered again after a successful
refresh, including when the role stage consumed but did not acknowledge the
earlier offer; other current role work remains queued.

This observer is not a second controller. It never lists planning-repository
work, creates candidates, dispatches implementation, or consumes an
implementation slot. Retained repository-pair bindings, rather than current
operator configuration, select the ledgers to observe.

## Ordinary specification progression

Each maintenance pass enumerates the confirmed bindings once for scheduling.
Two workers share that list, processing each distinct binding once. When a
strict observation reaches the durable specification inbox, its worker can
start review and merge evaluation immediately. A slow read, review or final
check for another PR can occupy one worker while the other continues. Cleanup
observations still go only to the cleanup consumer. The next pass retains the
normal maintenance interval. No webhook or operator setting is required.

Review, repair, owner choices and final merge authorization refresh only the
selected planning binding. These reads cannot start another merge evaluation.
A later refresh of the same binding takes precedence over a late result from
an earlier pass. Unavailable evidence withdraws the current offer while
retaining durable work for retry. A restart requires fresh observation before
that work can advance.

A worker still verifies the selected family's current members, dependencies
and relevant sibling documents. Reviews of the same managed plan run in
sequence, including when periodic progression and an operator use different
processes. Independent candidates can check the same destination branch
concurrently. The durable work claim for a send excludes any other unsettled
specification or cleanup send on that branch. Once claimed, a fresh native PR
read must still identify the reviewed head and base. The next pass reconciles
an unsettled claim or rechecks a changed branch. The existing native receipt,
readback and whole-group adoption rules still apply.

Both workers can be busy, and the shared GitHub request governor still
controls in-flight requests and pacing. This scheduling change makes no
latency guarantee. Run
`bash scripts/test.sh tests/test_specification_progression_isolation.py tests/test_planning_pr_observer.py tests/test_specification_progression_requests.py`
for held-peer ordering, durable delivery and counted HTTP regressions.
