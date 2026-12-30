# Submitting a standalone Issue or tracking family

An operator can submit a product Issue or a tracking Issue with its native direct
children. The submitted plan records each member's fixed Objective, complete
original title and Markdown body, native Issue ID, and submission revision.
Configure the product's [dedicated specification repository](dedicated-specification-repository-bindings.md)
before submission. Link each child directly in GitHub or list all direct
children in the tracking parent's body before applying `review-ready`.

```markdown
## Children

- [ ] #17 Save the document
- [ ] #19 Restore the document
```

Each listed child must declare the same `Parent-Issue: #12` (for parent 12).
Use one local Issue number per entry. References elsewhere do not add children.
The controller validates the whole graph, adds missing native links, and checks
both sides before synchronizing dependencies. A retry resumes from GitHub's
current links. A conflict or incomplete list prevents drafting.

A child's `Parent-Issue:` must agree with its native parent. Only direct
siblings in the same repository can be prerequisites.

For a new family, the authorized owner can apply `review-ready` to the tracking
parent after completing the child declarations. No separate `submit-work`
command or child label is needed. Auto-Coder validates the complete desired
graph for cycles and invalid references before changing any dependency.
It then [synchronizes declared dependencies](native-sibling-dependency-reconciliation.md)
and reads the family back from GitHub. Only a confirmed match allows plan
acceptance and specification drafting. An open prerequisite can be part of
the same draft.

Native intake normally groups the children together. If their original titles
and bodies alone exceed the 96 KiB prompt budget, it records a separate
specification group for each child in the same plan. This preserves the full
submitted text, the family graph and the same groups across restarts. Each
rendered prompt still has to fit the transport budget. Explicit management
group selections remain unchanged.

For the explicit management command below, establish the matching native
dependencies first. This command checks the graph without changing it.

```sh
auto-coder management submit-work --repo org/product --issue 12 --request-id release-12
```

For a standalone Issue, this opens or resumes one specification PR containing
`changes/12.md` in the recorded specification repository. For a tracking Issue,
the default group includes every direct child. The parent coordinates the work.
To request separate PRs or smaller groups, include every child exactly once.

An untouched [successor of an explicitly withdrawn initial specification](managed-work-settlement.md#cancelling-a-published-initial-specification)
can serve as the tracking parent. Its registration pins the new Issue and
repository pair. The children still need the complete graph, their own
specification review and adoption. The predecessor keeps its terminal decision.

```sh
auto-coder management submit-work --repo org/product --issue 12 --request-id release-12 \
  --group 17,19 --group 23
```

The command reports the plan ID and the state of each selected group. Retry the
same request after an interrupted publication. The running controller resumes
accepted groups across restarts and reviews each registered PR. Structural
contradictions block a family. Incomplete native evidence defers it. To revise
a submitted family, explicitly submit its new membership and grouping with a
new request ID and `--expected-plan` naming the plan being replaced.

Management records the request ID before resolving the repository pair. If the
request stops before a plan accepts the original snapshot, retrying that ID
cannot take a new snapshot. Resolve the original deferral and submit the current
Issue with a new request ID. Once a plan has accepted a request, the original
request ID continues to resume that plan.

Native owner intake retains the original title and body for every member before
resolving the repository pair. If the pair is temporarily unavailable, a later
worker can resume the same owner event and use those retained bytes after a
title or context edit. Resumption requires current owner authority, an
applicable submission event, open members, the same fixed Objectives, and the
same membership and prerequisites. On pre-plan replay, the controller checks
the complete native timeline for each changed child. Closing or reopening the
root or a changed child after submission requires a fresh owner submission.
Missing or unverifiable original evidence defers admission and may require a
new owner submission.

Each child owns one file and one adopted revision. A shared candidate receives
a review of the individual documents and of the family at the same commit.
Every included document must pass before the controller adopts any member.
Specifications can be written before prerequisites are implemented.

After specification adoption, each maintenance cycle checks the implementation
queue. If a normal slot is already free, the worker can start the adopted
revision in that cycle without another webhook or label change. If slots are
full, eligible work stays queued. Once the worker records ownership of that
generation, later maintenance cycles skip it.

Independent children can use available slots concurrently. Each direct
prerequisite in the submitted plan must be a closed GitHub Issue with its
registered repository, number and native ID. Any close reason qualifies,
including `not_planned`. An open or reopened Issue blocks the dependent even
after product delivery. Missing, unreadable or contradictory evidence and
pull requests cannot authorize a start. Closure grants no delivery receipt
and leaves predecessor jobs, reservations and cleanup unchanged. The tracking
Issue completes after every intended child has successful product delivery
and its specification cleanup has settled. A cancelled child keeps that family
pending for owner disposition.

Ordinary native intake refuses a positively identified GitHub `Bot` author with
`A positively identified non-human Issue author cannot submit native work`.
This is a blocked automatic submission, even when owner policy would otherwise
allow that account. A valid repository-qualified Issue, positive native Issue
and account IDs, explicit `Bot` type, valid login and source timestamps are
required. Missing or contradictory author evidence remains deferred and can
recover on the next strict observation.

The existing specification work database retains the exact denied repository,
native Issue identity, author identity and source revision across routine wakes
and restart, with a five-minute freshness bound. An unchanged worker entry within
that bound performs no denial-related GitHub read. Expiry, malformed stored scope,
missing observation time or a clock rollback requires a targeted strict intake
read. A successful complete Bot reread starts a new bounded interval; unavailable
or unknown native evidence does not. Records from the untimed first candidate
are stale until strictly reread.

The already scheduled changed-Issue producer can renew a denial only after its
entire native paginated collection completes and the exact observed Bot scope
matches. Changed native identity, revision or author revokes it. Failed or partial
scheduled collections revoke retained repository denials for targeted reevaluation;
they never launch another collection from an individual candidate. Absence from
an incremental open list proves nothing and never renews freshness. Native Issue
and comment invalidations fence a denial through the existing durable queue's
scoped native delivery journal; webhook handoff never opens or cleans the denial
store. The denial records the scoped journal revision read before strict intake.
Each accepted distinct native delivery advances that revision, including edits
coalesced into one pending generation. Its evidence survives acknowledgement and
restart. Other Issues, PRs and unchanged scheduled specification observations do
not advance this fence. Delivery IDs cannot create or renew submission authority.
Claimed invalidations always force fresh native intake, including notifications
without delivery IDs. Authoritative close/reopen observations therefore reach normal
strict handling. If a change has no observed signal, bounded expiry supplies the
targeted recheck.

Lossy, hour-cached ordinary collector summaries are only negative hints: a changed
or incomplete state/revision/author hint revokes the denial, while matching hints
cannot renew it. When a native snapshot is already present, its complete identity
and author scope must match. The ordinary collector and scheduled changed-Issue
pages still repeat for repository discovery; there is no independent paginated
scan per denied Issue. A registered plan supersedes the automatic denial. Throttles retain their existing
handling. Labels, owner policy, specification pairs and provider policy are unchanged.

`tests/test_native_bot_intake.py` drives the real ordinary collector and worker
with deterministic native GitHub doubles and the actual work store. It counts
strict reads, native lists, planning, implementation reservation and provider
dispatch, including restart, human recovery, unrelated human admission, explicit
operator submission and authoritative close/reopen. These are local integration
regressions; they perform no GitHub/provider writes.
The 250-newer-Issue reproduction counts the total strict reads plus collection
page requests. The multiple-Bot control shares one scheduled three-page collection
and proves that six later Bot entries add zero native reads, while an unrelated
human still reaches planning. Expiry, partial pagination, absence, matching shared
renewal, source/identity changes and untimed-state migration have separate cases.
The discovery regression executes its thread offloads inline for deterministic
scheduling; it tests the real discovery/queue/store methods rather than OS thread
handoff. An unrelated
accepted tracking family does not force repeated topology reads of a denied Bot.

`tests/test_native_bot_webhook_handoff.py` enters through
`process_github_payload` and the real durable queue adapter. An injected failure
of optional denial cleanup cannot prevent a human edit from reaching the queue.
The old denial can remain physically present while its durable native-delivery
fence requires fresh evaluation after restart, even with stale collector data.
The normal claim also forces freshness without a delivery ID. An unreadable reuse
fence loses acceleration and follows strict native intake; it does not substitute
a retained refusal for current work. No queue transition, generation/coalescing
semantics or admission authority is changed. The native delivery journal has a
scoped index for this local read; no new journal or network observer is added.

All denial bookkeeping is optional acceleration. Mandatory activation, cursor and
submission-pin schema commits before a separate denial-schema transaction. A
denied optional CREATE, metadata read or migration disables reuse for that intake
instance; it cannot roll back mandatory schema or gate strict human admission.
Complete native polling still returns its authentic rows when denial SELECT,
refresh or revoke fails. The normal durable handoff and cursor update then run
unchanged. Cache maintenance is atomic across its rows: a failed later revoke
does not leave an earlier refresh committed. Actual failed/partial native
collection yields no rows and does not advance the cursor; optional cleanup
cannot mask its original exception or renew freshness. Mandatory work-state,
schema and cursor failures retain their original error semantics. The optional
journal index may also fail without preventing ordinary queue initialization.

`tests/test_native_bot_polling_handoff.py` drives the production scheduled
discovery, native list double, real durable outputs, cursor and queue adapter
under isolated SQLite authorizer failures. It includes optional schema creation,
metadata and both migration fields, cache SELECT/UPDATE/DELETE, transaction
rollback, partial collection, a real locked mandatory database, mandatory cursor
failure, optional indexing and an actual journal-read fallback to strict human
admission. These controls complement the webhook, failed optional INSERT and
zero-additional-GET regressions above.

Successful offset pages can overlap: an edit can move an already returned Issue
to a later page, and equal updated timestamps need not retain their inter-page
order. Discovery validates every returned native row, applies the frozen polling
window, then coalesces by Issue number using the last in-window observation, as
ordinary intake did before denial caching. A later post-window row cannot erase
an earlier in-window row or enter the current handoff; the existing next polling
window can observe its new revision. This adds no page requests. Failed, missing,
oversized or malformed native pages still prevent handoff and cursor advancement.

Denial refresh independently examines every observed snapshot, including those
outside the frozen window. Identical complete Bot observations can renew only
their exact in-window denial scope. Changed revisions, author evidence or native
identity, conflicting snapshots at one revision, and a native ID associated with
different numbers revoke that cached scope rather than renew it. Exact evidence
seen only outside the window cannot extend freshness. Durable invalidation fences,
expiry and restart checks remain unchanged. These are negative-cache decisions;
ordinary observations still require strict native admission before any work.

`tests/test_managed_issue_polling_overlap.py` drives actual scheduled discovery
and the durable queue/cursor with two successful pages and an edit after the
frozen cutoff. It covers same-revision overlap, both revision orders, later-window
liveness, cache revocation/renewal, unavailable authors, expiry, restart and native
invalidation, plus real page errors and malformed identity. The ordinary 103-row
movement example returns 102 distinct observations; discovery does not reconstruct
an item omitted by the server's offset movement or claim an atomic snapshot.

## Tracking parent specification adoption

Ordinary reconciliation replaces a submitted tracking parent's `review-ready`
with `spec-adopted` once every current child has a verified adoption in the
accepted plan. Separate specification PRs count only after adoption. A merge,
review approval or partial group cannot complete the transition. The controller
reads back the added label before removing the submission label and rechecks
the current family and submission history between writes. The durable label
task can resume after interruption independently of child dispatch.

This display label never submits work or admits the parent to implementation.
The parent stays open until delivery and cleanup complete. Child prerequisites
and standalone readiness continue to apply independently.

## Native implementation readiness presentation

For the specification-repository workflow, `review-ready` is an owner submission
for specification review. The existing `implementation-ready` label presents the
controller's current adopted generation after all implementation prerequisites
are satisfied. It does not authorize a submission, reserve a slot, record a start,
publish a PR or establish delivery. Eligible standalone Issues and executable
children receive it even when every implementation slot is occupied. Tracking
parents, unadopted groups and children awaiting prerequisite closure do not.
Owner-applied submission labels still enter ordinary native intake and require
specification adoption. Legacy readiness gates and independently admitted PRs
retain their own rules.

Ordinary managed family routing commits the implementation lane and durable
presentation intent only. It performs no optional label reads or writes. The
existing pending-work scheduler independently adds `implementation-ready`, reads
it back, then removes only `review-ready`. All unrelated labels survive. A label
request held pending or failing cannot delay entry into the admitted implementation
lane, including while the handler holds its projection lock. A durable projection
binds the repository's native identity, Issue identity, plan and adopted generation.
The handler revalidates the scheduled generation before binding its native writer
identity. Each write rechecks that authority, native label history, and the tracking
root's submission history for a child. Expected controller effects are recorded
before sending and matched to the writer's native account, including App bot
account resolution. Confirmed native event IDs are retained so even a personal
controller sharing the owner's account cannot mint an owner submission. A later
intentional owner label action remains distinct; an unresolved send cannot
authorize new native work. An unsent removal is never a controller receipt.
Inconsistent snapshot/timeline evidence defers presentation. Owner readiness or
lifecycle changes stop the transition; completed projections do not restore
labels an owner subsequently removes. Native controller label events are presentation,
not new owner submissions; registered work continues under its existing plan.

Failed transitions use the existing repository-scoped pending-work scheduler under
`managed-readiness-projection`. Rediscovery preserves retry deadlines, throttle
budgets and operational blocks. Authentication, forbidden, indeterminate and local
observation failures remain available for ordinary pending-work diagnosis and
explicit retry. Restart/retry reads current labels and timeline before completing
a partial transition; there is no independent polling loop or bulk migration.
Fresh, Issue-scoped snapshots and the complete uncached timeline support readback; projection does
not additionally invalidate the repository-wide Issue read cache. Existing
mutation cache fencing and ordinary family read contracts are unchanged.
`tests/test_managed_readiness_projection.py` covers native effects and withdrawal;
the producer regression in `tests/test_managed_specification_workflow.py` proves
ordinary implementation dispatch continues even when label writes fail.

The blocked-transport producer regression holds the real label client inside its
synthetic POST while the real pending scheduler runs independently. It verifies
ordinary implementation ownership of the same adoption before releasing the
POST, then confirms labels and self-event deduplication. The full-slot cases also
run the normal pending scheduler from a producer-created intent, without directly
calling the projection or manually promoting its first obligation.

Startup registers the exact repository-bound presentation handler alongside the
existing lifecycle handlers. Recovering a retained presentation obligation does
not release startup implementation admission: a stale generation produces no
label effect, foreign repository obligations remain untouched, and workers and
local implementation polling still wait for successful startup reconciliation.
The composed-startup scenarios in `tests/test_codex_retry_promotion.py` and its
`tests/test_issue_lifecycle_contract.py` alias retain their concrete failure and
release barriers. Both repository variants in
`tests/test_pending_work_resumption.py::test_production_binding_isolates_equal_issue_due_and_overlapping_recovery`
check the exact handler set and its repository/client binding.

The first scheduler observation is checked against the captured submission on the
admitted plan, including its native Issue ID and original revision. For a native
owner-label submission, the retained request identity identifies the exact
authenticated timeline event. Later readiness or lifecycle actions, including an
owner removing and reapplying `review-ready` before the first read, end or defer
only the old presentation intent. Competing actions at the admitted event's exact
timestamp remain pending when their ancestry cannot be proved. The original fixed Objective
anchor is not substituted for the current submission's ancestry.

Native intake additionally retains the held root snapshot's readiness labels,
revision and authenticated submission boundary beside its original text. This is
local durable evidence, not a new work identity, adoption, or GitHub request. A
native parent label submission covers a captured child revision strictly before
that event, including an original label whose timestamp equals the child revision.
A native opened tracking parent can supply the same boundary from its held,
authenticated opening evidence, including when the parent has no readiness label
or timeline label event. The retained opening time must equal the retained root
revision and strictly follow the captured child revision. The handler first proves
the exact current root, owner, opening request and unchanged root history; current
state alone, explicit submissions and missing or malformed opening evidence do
not establish this boundary. Later child history still supersedes presentation.
For an opened standalone, a readiness label already on the held opening snapshot
may have its initial native timeline entry timestamp after creation. Projection
requires exactly the held labels' single owner additions, with no removal,
re-addition or lifecycle change; it does not infer ancestry from a time allowance.
Missing initial timeline entries stay pending and can recover after reload when
the complete matching history becomes available.

Historical records without held admission evidence are not backfilled from
current labels. An opened record with readiness history or current readiness
labels cannot prove that they belonged to its opening and remains pending.
A historical child can recover when the exact admitted parent label event is
readable and strictly later than its retained child revision; the validated
parent timeline supplies that boundary without a new admission record. Explicit
submissions and children without that proof can establish only history strictly
preceding their retained revision; equal or later history remains pending.
Missing held opening evidence cannot be reconstructed from later observations.
There are no automatic submissions, spec changes or label writes to repair these
gaps. Dispatch continues independently. These checks use existing fresh scoped
Issue/timeline observations, add no GitHub reads to intake or producer routing,
and preserve sent/uncertain effects' durable readback and attribution rules.

The presentation handler uses the same validated repository ownership key as the
pending-work scheduler. Case variants of an accepted repository configuration
therefore consume the canonical plan's obligation; actual repository identities,
native Issue identities, adopted generations and writer checks remain mandatory.

Retiring a presentation does not settle a possible outbound add. Its persisted
`add_sent` ambiguity remains attributable after owner withdrawal, scheduler
reconstruction and presentation completion. Native intake uses the complete
already-read timeline to exclude the first compatible add's label epoch when the
controller shares the owner's account, even when that add never received a
confirmed readback. No registered implementation gate is needed for this source
event exclusion. A subsequent native removal of `implementation-ready` followed
by a strictly later owner add proves a new label epoch and remains eligible as
fresh owner input. Missing or inconsistent ancestry cannot prove that distinction
and leaves the same-actor event excluded; it does not publish or resend labels.

Direct personal-account authorship cannot distinguish an unconfirmed controller
add from an owner add in that first compatible epoch. This is conservative
ambiguity, not a claim of positive attribution. A definitely refused send does
not create ambiguity; refusal of a later retry cannot erase an earlier possible
send. Receipt classification performs only local reads over the existing scoped
journal and supplied native timeline, adding no GitHub requests or worker route.

## Routing registered work after submission

The registered plan identifies the work, including each native Issue ID and
its required prerequisites. The adopted Git revision supplies the implementation
and review requirements. Editing a product Issue title, Objective or historical
Requirements section cannot change that revision. Amend the specification to
change the contract. Missing, conflicting or unreadable adoption evidence keeps
affected work pending or blocked. Issue text cannot replace the artifact.

For ordinary Issue processing, intake checks the current plan, adoption group,
reservation and terminal decision locally. Only after those checks pass does
it read the declared prerequisites through fresh strict Issue snapshots.
A verified full family observation already contains these states.
Maintenance checks open state and priority for eligible lanes. An individual
child event refreshes that child without projecting its siblings. Queue entries
do not authorize execution. A cancellation or replacement during a native read
prevents that generation from entering the queue.

At dispatch the controller checks the target Issue identity, state, author,
exact ownership and adoption. When the registered member requires prerequisites,
it checks that member's native blocked-by links against the registered IDs.
Loss of a required link or a prerequisite reopening prevents dispatch. The separate
[ownership check](durable-direct-parent-child-implementation-exclusion.md)
still reads the target's direct relationships under the slot lock to exclude
simultaneous parent and child execution. A failed read of
an unrelated child cannot revoke other work. Native submission, specification
publication and adoption, label writes, explicit publication recovery and
tracking-parent completion retain their own validation. Native invalidations
remain available to their normal consumer.

New provider entry rechecks prerequisite closure even after routing or a
queued local handoff. This includes a new invocation in a resumed session.
Once an exact execution is pinned, recovering its result, restoring its slot,
committing its output and publishing its PR do not repeat that start check.
They still require the current adopted contract, matching execution and open
target Issue. Retained Cloud attribution and reminders also verify the open
native target against its registered owner. These operations do not fetch
prerequisite Issues. Explicit recovery that already validates the whole family
still verifies that graph independently of the start decision. Ordinary Codex
implementation-thread PR corrections use their controller publication receipts.

The isolated tests in `tests/test_managed_family_routing_observation.py` count
strict adapter calls and exercise the GitHub client with an HTTP test transport.
For the five waiting children, five independent classifications perform zero
native reads. Refreshing five stale lane rows makes five target reads. In the
two-prerequisite fixture the dispatch gate reads both prerequisite Issues.
When both are closed it also reads the target and its blocked-by links.
These counts exclude separate implementation, publication and presentation
operations.

## Closure before publication

The sweep selects active plans with nonterminal work in a group that still
needs publication. It skips groups with a bound PR or a withdrawn, rejected
or adopted operation. A held closure can resume only an outstanding unbound
operation. It cannot start an operation for another group.

A fresh, repository-qualified closed root matching the current plan and native
Issue ID ends that plan's publication authority. The controller records the
observed revision before checking children, Objectives or dependencies. It
retains the submission, roles and work history. Closure establishes no delivery
or cancellation and changes no native Issue or PR.

A registered reservation can be withdrawn only when the matching local role,
ordered work and candidate history agree, no source was pinned before publication,
and neither a native candidate branch nor PR is present. Withdrawal releases
the hold and advances the work generation. Missing evidence or possible effects
keep the plan held. Recovery can confirm an existing attributable PR without
creating a new one. Settled closures leave the publication sweep across restarts.
Product reconciliation still sees the family.

Reopening or replaying the old request does not authorize a draft. Submit the
open root again with a new request ID and the exact prior plan ID using
`--expected-plan`. Existing ownership, review and delivery checks still apply.

## Recover a tracking parent recorded before its child links existed

Use this operation only when a tracking Issue was accepted as a standalone
plan before its native links were complete. Run the management CLI with a
controller identity whose repository administrator permission GitHub can
verify. Supply a fresh request ID and the exact active plan ID.

```sh
auto-coder management submit-work --repo org/product --issue 12 \
  --expected-plan "$PLAN_ID" --request-id recover-12 --recover-tracking-parent
```

The original and live parent must each have the following three sections in
order. Begin Coordination with “Tracking only.” or “Tracking only;” and list
every child once as an unchecked item with a local Issue number and title.

```md
## Objective
Deliver the shared outcome.

## Coordination
Tracking only. Each child owns its implementation contract.

## Children
- [ ] #17 First change
- [ ] #19 Dependent change
```

Keep all members open. Each child must declare its native parent with
`Parent-Issue:`. Complete the native links and reconcile sibling prerequisites
before running the command. Recovery reads the graph without editing GitHub
relationships. An unverifiable pair, changed identity, missing candidate
database, publication evidence, active claim, or product work prevents recovery.

The controller retains the original request, plan and group history. It
replaces the empty root work entry with tracking authority and starts ordinary
specification processing for the children. Adoption and prerequisite closure
still control implementation. After acceptance, repeat the exact command to
resume interrupted publication. If acceptance never completed, check the
current plan before using a new request ID. Automatic intake and ordinary
revisions cannot perform this conversion.

The registered specification scheduler verifies the
[Controller merge attribution or independent human adoption](specification-merge-attribution.md)
before it releases the adopted revision for ordinary implementation.
When ordinary processing is paused, an operator can
[advance one registered specification PR](operator-specification-progression.md).
