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
