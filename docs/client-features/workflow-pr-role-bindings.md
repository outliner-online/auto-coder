# Workflow pull-request role bindings

Controller-published workflow pull requests use a durable role ledger rather
than PR text, branch names, closing keywords, or generic Issue links as their
authority.  Before publication, the controller atomically reserves the
actual PR repository, base and head identities, implementation repository,
distinct specification repository/branch pair, publication attempt, purpose,
and the complete participating Issue set. Implementation and cleanup bindings
have exactly one owning Issue; a grouped specification binding additionally
identifies one tracking family and retains authoritative per-member family
evidence proving that every selected member belongs to that family.
The grouped registration boundary accepts qualified implementation work
identities and derives both the member set and family evidence from them. It
atomically rejects mixed-family, unavailable-family, cross-repository, or
duplicate selections before a publisher can create a PR.
Cancellation-cleanup and specification bindings never confer implementation
ownership or request Issue closure.

Confirmation attaches the reservation to the actual GitHub PR only when the
repository, target branch, and head identity agree.  Replayed reservations for
the same attempt are idempotent, while member collisions, an unavailable
ledger, a failed lookup, or contradictory PR evidence fail closed.  Thus an
unknown create outcome is reconciled against the retained reservation instead
of authorizing a second creation or an unrelated workflow binding.
For managed implementation publication, confirmation also records
`implementation_adoption` from the admitted provider or job. A replay
cannot replace that adoption or fill an empty historical role using the
current adoption. See [external delivery](external-product-delivery.md) for
the independent provenance checks on older roles.

Member ownership is indexed by qualified implementation repository, Issue, and
purpose at controller scope, so choosing a different specification PR
repository cannot create a second active binding for the same work.
An otherwise matching PR found before the attempt has durable create evidence
is not claimed; visible coordinates and Issue text alone cannot attribute a
pre-existing contributor PR to the controller's publication attempt.
The explicit authenticated operator exception for one exact retained completed
Issue result is documented in [Exact manual Issue publication recovery](exact-manual-issue-publication-recovery.md).
It records separate operator authority and never fabricates provider creation
evidence or broadens automatic attribution.
The production publisher reports whether it observed a candidate before send,
received an accepted-create receipt, or lost the outcome after dispatch. The
controller persists the resulting provider disposition separately from its
pre-send checkpoint. A completed dispatch carrying affirmative provider
attribution can authorize confirmation; an indeterminate outcome cannot be
promoted merely because a PR later appears with matching visible coordinates.
The controller includes an opaque, attempt-specific marker in the create
payload, so a lost receipt may reconcile only to the PR carrying that retained
operation evidence. A pending dispatch left by interruption after provider
acceptance can also reconcile using that marker. The retained attempt prevents another create
while awaiting authoritative attribution. A merely pending pre-send checkpoint or a
publisher-observed preexisting candidate cannot authorize a binding. An
unresolved specification repository/branch pair blocks publication before PR
lookup or creation.
The publisher marks the provider create-call entry explicitly: setup failures
before that boundary are definitely unsent and remain retryable, while only a
failure after entry can become an indeterminate outcome eligible for
reconciliation.
The publisher uses a strict branch lookup before that entry. A lookup failure
blocks creation as a definitely-unsent attempt and remains retryable; only an
authoritative empty lookup can permit the provider create call.
For local work, the resolved pair is retained with the accepted durable job and
is read from that job again during normal finalization and startup replay. The
runtime never reconstructs or guesses the pair after a restart.
Codex Cloud dispatch likewise requires the resolved distinct specification pair
and successfully reserves the implementation role before submitting a task;
missing authority defers the task without creating a run claim.
This gate applies to new work, including definitively unsent retries. Recovery
of an accepted receipt or an ambiguous submission runs first, using the retained
attempt authority even when current Issue context no longer carries the pair.
Recovery neither reserves a replacement role nor submits another task; missing
ownership projections are repaired from the original receipt. Pair selection
remains outside this publication boundary: positive dispatch fixtures must
supply the resolved distinct repository and branch explicitly.
When the supplied pair is absent or invalid, the retry claim transaction itself
forbids initial creation and reacquisition. A concurrent worker changing a
retained claim to definitively unsent cannot turn reconciliation into a new
claim, allocate an attempt, reserve a role, or start dispatch.
Reservation replay is also idempotent across the member-claim and binding
ledgers: if the claim persisted but the binding write failed before any create
was sent, the same publication attempt reclaims that orphan and remains
retryable; a different attempt remains fenced.

Withdrawn and superseded records remain readable.  A replacement is allowed
only as an explicit successor of an authoritatively retired record, and a late
observation of the older PR cannot reactivate it or displace the successor.
Retirement replay is idempotent across the binding and member-claim ledgers: if
the binding was persisted as retired before claim release failed, replay
finishes that release so an explicit successor is not permanently blocked.
Readers can resolve confirmed roles by PR or find the active binding for an
implementation-repository-qualified Issue and purpose. Equal Issue numbers in
different implementation repositories remain separately addressable, while an
ambiguous unqualified lookup fails closed. Unregistered external and
dependency-update PRs have no
workflow role merely because their visible metadata mentions an Issue.
Synchronous local publication uses the same ordering boundary: the raw publisher
has no implementation-slot write authority, and the controller confirms an
accepted, attempt-specific binding before recording the PR in the Issue's slot.
If confirmation is unavailable, the PR remains outside slot membership.
It also records a durable suppressing dispatch claim before entering GitHub's
create operation. A pending or indeterminate claim cannot send again; restart
reconciliation may confirm only the PR carrying that publication attempt's
opaque marker. A definitely unsent result releases the attempt for retry.
Both durable publication checkpoints must be confirmed before the publisher is
entered. Reconciliation also reads the observed base and head repositories and
refs; a marked PR with coordinates that contradict the reservation remains
pending and cannot acquire implementation-slot membership.

## Explicit Issue destinations

An implementation reservation records whether it was made for an explicit
[Issue destination](ordinary-issue-provider-adapter-composition.md#issue-destination-admission).
This survives a restart even if the declared name was the repository default.
The controller reads the original repository and Issue binding again before
accepting the PR. A lost or contradictory binding on such a role stops
confirmation. Earlier roles without this flag still use any explicit binding
that exists. An unavailable lookup leaves the decision pending.

For targeted work, native GitHub metadata must identify the PR number, base
repository and branch, and the independently attributed work head. This applies
to a create response, a recovered local publication and a cloud handoff,
including a previously closed PR. PR prose alone cannot confer this role.
The selected product branch also governs verification, finalization and
settlement. The adopted repository pair and the specification branch stay
unchanged. Specification and cleanup PRs retain their own roles.
