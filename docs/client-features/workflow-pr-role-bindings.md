# Workflow pull-request role bindings

Controller-published workflow pull requests use a durable role ledger rather
than PR text, branch names, closing keywords, or generic Issue links as their
authority.  Before publication, the controller atomically reserves the
repository, base and head identities, publication attempt, purpose, and the
complete participating Issue set.  Implementation bindings have exactly one
owning Issue; specification bindings may contain an explicitly selected group.
Cancellation-cleanup and specification bindings never confer implementation
ownership or request Issue closure.

Confirmation attaches the reservation to the actual GitHub PR only when the
repository, target branch, and head identity agree.  Replayed reservations for
the same attempt are idempotent, while member collisions, an unavailable
ledger, a failed lookup, or contradictory PR evidence fail closed.  Thus an
unknown create outcome is reconciled against the retained reservation instead
of authorizing a second creation or an unrelated workflow binding.
An otherwise matching PR found before the attempt has durable create evidence
is not claimed; visible coordinates and Issue text alone cannot attribute a
pre-existing contributor PR to the controller's publication attempt.

Withdrawn and superseded records remain readable.  A replacement is allowed
only as an explicit successor of an authoritatively retired record, and a late
observation of the older PR cannot reactivate it or displace the successor.
Readers can resolve confirmed roles by PR or find the active binding for an
Issue and purpose; unregistered external and dependency-update PRs have no
workflow role merely because their visible metadata mentions an Issue.
