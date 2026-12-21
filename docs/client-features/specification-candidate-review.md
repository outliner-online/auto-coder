# Reviewing a change specification in its dedicated repository

Authoring and review follow the [shared external-read policy](../prompts/auto-coder-issue-decomposition-preflight-prompt.revised.md#5c-bound-external-reads-by-the-decision).
The canonical preflight and `specification_candidate.assess` prompt require a
per-read decision map and runnable call/side-effect and independent-work oracles.
Missing material API-efficiency rules belong in specification review, within
fixed intent and the existing repair/owner-decision paths. The policy examples
are future regression targets, not runtime guarantees.

Auto-Coder supplies section 5c inline to draft, repair and independent review.
Source and editable installs read the canonical preflight above from the
Auto-Coder source root. The source distribution includes that file and the
wheel build copies it into the package as a regular file. No symlink or
manually updated digest is required. Edit the canonical document and rebuild
to ship new wording. The controller reads at most 128 KiB plus one overflow
byte and validates UTF-8, unique section boundaries and the three role
entries in order. Missing or malformed policy defers the candidate with a
controller diagnostic before model invocation. The loader never searches
the product checkout or downloads a replacement.

Product files with the same name and submitted Issue text remain evidence.
Neither can replace the policy. The guidance creates no approved requirements
or owner decisions when the work has no material external reads. The full
rendered prompt counts toward the existing transport limit. Evidence, review
authority, final checks and response fields are unchanged.

This changes request contents only. Policy failures use the existing deferred
result and diagnostic, with no new processing origin, routing, resumption
path, trace fields or dashboard projection.

For work with a recorded implementation/specification repository pair, the
candidate service can open or resume a specification PR in the designated
specification branch. A specification contains the fixed Issue Objective, numbered
Requirements, linked acceptance scenarios, scope exclusions and implementation
guidance. Each member owns `changes/<implementation Issue number>.md`. Members of
a grouped candidate must belong to the same recorded pair and tracking family.

The transitional entry point `SpecificationCandidateService.author` accepts the
sorted implementation Issue numbers and a stable publication attempt. Construct
the service with its two repository-authorized GitHub clients and two local Git
clones whose origins match the recorded pair. The service pins the product
target revision before drafting and verifies the model's cited evidence in
that tree. Retry the same attempt after a missing response. Draft, repair, and
independent review receive the same complete submitted title and Markdown body
for each selected member, labeled with repository, Issue number, native ID, and
submission identity. The saved input survives restarts and later edits.
Incomplete or mismatched evidence defers with a member or plan diagnostic.
Draft, repair, and injected prompt runners retain the 96 KiB argv safety bound.
Registered independent review resolves the configured read-only reviewer normally.
Complete review evidence above that bound can use the actual client's non-argv
transport: Codex, Claude and OpenCode supply stdin followed by EOF; Muse supplies
protocol input. The manager checks the effective client capability on every
backend attempt, including rotation after quota or timeout failures. An alias
cannot grant capability, and an unsupported fallback defers before invocation
rather than putting the large prompt in argv or choosing a different route.
Reviewer selection, dedicated configuration precedence and capability exclusions
remain authoritative. No evidence is shortened to fit.

Unavailable reviewers and delivery failures defer with a transport diagnostic;
they cannot write a ready receipt. Delivery alone never approves a candidate:
strict response parsing, checked product citations, exact family/head binding,
current-observation checks and the independent verdict still control readiness
and adoption.

Review compares the exact head with the complete original Issue, including
material constraints, exclusions, and acceptance conditions outside Requirements.
Omissions, weakening, contradictions, and expansions prevent readiness.
Equivalent wording can pass. A concrete, reproducible scenario can verify a
behavioral requirement. Review requires a particular verification method when
the submitted Issue, a binding existing contract, or an explicit owner decision
specifies it. Explicit automation, regression coverage, and CI test-selection
obligations belong in Requirements with linked acceptance scenarios. A passing
receipt binds the original evidence and the candidate head. The controller treats
the submitted Issue as data throughout authoring and review. Implementation uses
the adopted specification.

Conflicting Objectives and material alternatives retain the owner-decision path.
An authenticated intake can submit an exact choice through `choose_draft` or
`choose`; an Objective change uses the product Issue's existing Objective
preflight and confirmation commands. A reply belongs to the presented request
or candidate occurrence.

`assess` consumes a current specification observation from the controller's
registered planning-PR handoff. It checks the declared changes and each member's
artifact at that commit, then publishes the findings as a commit-pinned review
on the specification PR. A determined repair updates the same PR and requires
review of the new head. Check and review failures concern the specification
repository. Product application CI runs during product delivery.

The controller submits the merge to the recorded specification repository.
Immediately before the request it rechecks the passing review, fixed intent,
open members, approved files, planning checks and native PR head. Issue-closing
links and deferred GitHub merge routes block the request. The merge names the
reviewed head and holds every member against withdrawal while delivery is
uncertain.

For a new managed ready review, the controller verifies the family immediately
before publishing and reads each native relationship once more inside the
reserved merge attempt. That final read must agree with the earlier observation.
It checks that selected Issues are open, reloads sibling specifications and
confirms the exact reviewer, review ID, text, commit, feedback and checks on
the registered PR. It does not poll unrelated planning PRs during this step.
The same read supplies the approved file digests and the passing ticket.
A changed or unavailable input stops the send. The pre-publication evidence
lasts only for this call and cannot authorize a later attempt.

If the controller stops between reserving a native attempt and acquiring the
group's permission to send, recovery records that the original attempt can no
longer acquire permission. A fresh attempt can then make the request. An
existing attempt without the registered specification role remains pending.

After a lost response or a restart, the controller reads the original PR and
matches its native merge commit to the approved files for all members. An
incomplete or contradictory result keeps the group pending. A confirmed
integration adopts the specification and leaves the product Issues open for
implementation.

## Local authoring candidate for #3109

This operator-authorized iteration is a local candidate before independent
specification adoption; it does not record formal review or adoption.
On draft and repair, the controller builds the published Objective from each
confirmed `CandidateIntent`, which carries the previously recorded original.
The [owner's presentation decision](https://app.slack.com/archives/D0CDN4XEAUE/p1796801858776629)
is implemented by one content-only authoring response: each member's `documents`
value contains exactly four fields:

* `requirements`: a nonempty list of objects with exactly `id` (a stable
  `REQ-NNN`) and `text` (a nonempty single-line obligation).
* `acceptance_scenarios`: a nonempty list of objects with exactly
  `requirement_ids` (distinct declared IDs) and `text` (a nonempty single-line
  concrete scenario). Every declared requirement needs an explicit association.
* `non_goals`: nonempty scope-exclusion body text.
* `implementation_guidance`: nonempty, non-normative initial-plan body text,
  including meaningful false-success analysis when applicable.

The controller renders the fixed section headings, canonical single-line
requirement entries and scenario associations in a fixed order. It inserts
only the exact confirmed original Objective. The model reads confirmed intent for
reasoning but does not transcribe it or supply source annotations. There is no
Objective or authoring-notes field; extra fields or unexplained material inside
list entries are rejected. The genuine source identity remains controller
evidence. Later Issue edits and tracking parent text do not replace the submitted evidence for a member.
Missing durable anchors and unresolved owner decisions retain their existing
gates.

The author never supplies Requirements or Acceptance Markdown bodies. ID syntax,
unique requirement IDs, distinct scenario associations, declared-ID membership
and complete coverage are checked without guessing or numbering entries. Stable
historical IDs need not be consecutive; missing scenario coverage is an error,
never a reason to renumber. The rendered contract must parse with the existing
exact artifact/manifest oracle and reproduce every typed obligation unchanged,
so comments or formatting cannot silently hide or alter one. A repair still
retains continuing IDs and is reviewed against its previous documents.

Non-goals and guidance contain section bodies rather than Markdown section
structure. Paragraphs, lists, inline code and fenced examples are supported
there; real headings at any nesting level are rejected. False-success prose
belongs in guidance, not among normative entries. A freeform Requirements string
containing `Permitted false-success exposure: ...` is rejected as the wrong type;
Auto-Coder never strips that line or guesses that it can be moved. The equivalent
typed response can preserve the analysis in guidance while producing an unchanged
valid contract and acceptance case. Actual new obligations require their own IDs.
The Beta formatting rejection is not evidence that the early draft's substantive
behavior is correct. Scope, omitted obligations and false-success findings still
belong to independent review of the published bytes; rendering is not approval.

The old #3107 response shape (five single-hash headings, copied exact Objective
and an inline source-note paragraph) is no longer an authoring protocol. A
Markdown string in a `documents` value fails closed without guessing or another
model call. Bounded regressions show that equivalent content-only fields produce
the valid canonical five-section document, without the copied source note, and
that the actual runtime prompt invites only the content protocol. No second
Markdown-to-content conversion path is retained.

Review of an already-published artifact still examines its exact bytes and
enforces the confirmed Objective verbatim or its immutable source reference.
It never normalizes headings or replaces a changed Objective to approve that
artifact. Determined repair renders a new candidate from content fields and
confirmed intent, and the new head requires its own independent review phase.

Non-goals: JSON repair, extra model calls, retry or persistence changes,
configuration, rollout and other features. JSON parsing remains strict, and a
malformed draft cannot reach publication. Existing generation and publication
guards remain in place. Focused regressions live in
`tests/test_specification_candidate_assessment.py` and
`tests/test_specification_candidates.py` and use inert local fixtures.

Observability assessment: this only shapes returned authoring document bytes
before existing validation and publication. It adds no processing origin,
provider route, durable resumption path, outcome or structured trace field;
the existing candidate service still owns decisions and publication guards.
No production trace or dashboard projection change is required.


## Large registered review transport regression (#3193)

`tests/test_specification_review_transport.py` exercises the registered family
producer, actual backend manager, Codex client and CommandExecutor with local Git
histories and an inert byte-recording CLI receiver. Network connections are
disabled. The receiver never computes a review; it returns a response supplied
independently by the test. The equality oracle compares received evidence to
original Issue snapshots and committed current/sibling artifacts, including
multibyte text, literal mentions and late content. It covers legacy pre-invocation
false deferral, above/below-bound delivery, broken delivery, unsupported effective
transport (including quota rotation), missing siblings and wrong-head responses.
Run the focused checks with:

```sh
bash scripts/test.sh --ci-tests-only tests/test_specification_review_transport.py tests/test_backend_prompt_transport_budget.py tests/test_specification_candidate_assessment.py tests/test_specification_candidates.py tests/test_specification_candidate_family.py tests/test_codex_stdin_transport.py -q
```

The registered receiver cases use the production filesystem policy and require
the existing Linux supervisor facilities (including ptrace). An unavailable
child policy must defer before receiver invocation. A restricted outer sandbox
cannot establish successful delivery; do not replace that policy with a passing
test double or count its deferred outcome as an independent ready verdict.

Observability assessment: this removes an argv-only rejection before the existing
registered review invocation, without adding a provider route, processing origin,
structured event, durable resumption path or result type. Existing `deferred` and
`ready` outcomes retain their owners and exact-revision gates. This transport
capability check requires no production trace or dashboard projection change.
The regression above verifies the producer-to-receiver boundary; it does not
claim live provider approval, deployment, or production adoption.

## Reviewing a registered operator amendment

The [operator command](adopted-specification-ordering.md#submit-an-operator-amendment)
publishes a complete owner-approved document. Review and repair receive the
unchanged original submission plus a controller-generated `registered_amendment`
with the binding, publication attempt, member, prior adoption ID and commit,
prior document, initial publication commit and approved document. Only the
explicit differences supersede older details. Preserve the fixed Objective
and unrelated conditions. An approval link, copied PR text, later branch
changes and reviewer instructions cannot create this input.

The controller checks the active hold, exact registered PR and repository
pair, pinned product source and adopted member digest. It inspects up to
32 first-parent candidate commits plus one overflow marker in local snapshot
objects. The initial commit must have a single parent descended from the
adoption, the correct scope, canonical publication message and registered
document digest. Each amendment document is limited to 96 KiB. The existing
aggregate prompt transport limits still apply. A service caches one immutable
proof for identical inputs and rechecks ownership on refresh. No extra
GitHub history or comment listing is required. Restart reconstructs the proof.
Missing evidence defers or blocks review. Earlier tickets without amendment
evidence cannot authorize integration.

### Revising an amendment on the registered PR

Keep discussion, authorized author edits and determined repairs on that PR.
The initial digest proves the operator's submission. The controller pins the
initial commit per binding in the candidate store. For an older registration
without a pin it first reconstructs and verifies the original publication
using the same bounded history and retained evidence. A conflicting commit
cannot replace a pin. The review input identity includes the amendment
protocol version so a saved rejection under the old byte-equality rule
does not prevent reassessment.

The independent reviewer compares the candidate with the original submission,
prior adoption and authorized differences. For example, a repair can restore
a documentation obligation from the submitted Issue while retaining the
operator's approved behavior. The review requesting a repair, the written
repair and a passing review of revised contents must each return
`amendment_scope` with the exact binding ID, initial commit, candidate head
and a preserved-intent verdict. This is part of the controller's structured
assessment. Branch text and PR comments supply no such authority. Scope
judgment belongs to independent review. If the evidence leaves material
alternatives or a change requires additional authorization, request an owner
decision. A generic pass cannot approve a changed document.

For a registered amendment the controller compares the proposed obligations
by stable ID against the reviewed parent and immutable approved document.
It checks prior adoption for retired IDs. Direct restoration of approved
content or intact submitted requirements with their associated scenarios
needs no additional assessment. The fixed Objective and a verified link to its
immutable source identify the same objective. Scenario links count anywhere
on a line. Changes to unlinked scenario prose require an owner decision.
For a further repair on the exact authenticated successor, the approved
source handles use that successor, including its owner-approved additions.
The decision does not transfer to a different head.

An unadopted parent can contain drift. A repair may remove unsupported
requirements and their checks on that PR. Each removal requires independent
review against the immutable sources, including a citation establishing the
scope boundary and an explanation covering the removed scenarios. An ID
missing from the approved amendment alone proves nothing. Adopted, approved
and original IDs remain protected. A prior owner choice that may constrain
a deletion requires an explicit decision. For a mixed entry, keep its ID,
authorized behavior and linked coverage while removing unsupported clauses.

For changes needing semantic judgment, one read-only review examines the proposed
bytes before publication. It receives the original submission, prior adoption,
approved amendment, parent and proposed text in isolation from findings,
comments and author assertions. It must explain each changed requirement
and affected section and cite a short controller-issued source handle.
The reviewer sees the immutable passages and the allowed handles for each
change. Numbered obligations use their source and stable ID. Other entries
use numbered passages within their source. The reviewer explains the
comparison without transcribing those passages. The controller checks that
each handle exists and belongs to that specific change. The review digest
binds the source map, permitted handles and exact repair inputs. A handle
alone cannot establish semantic equivalence. Equivalent
wording can change substantially. A missing obligation may come from an
explicit instruction in submitted guidance. A reviewer preference cannot
supply that instruction. The controller checks coverage, citation provenance
and the digest binding the exact inputs and proposed document. Semantic
judgment belongs to the independent reviewer. A malformed or inconclusive
review cannot authorize publication.

The controller stores the evidence atomically with the repair and checks its
digest on publication and recovery. Recovery reuses that review only for
the same occurrence and bytes. A scope assessment confers no merge authority.

An unclassified change goes to the existing owner choice intake. The
controller stores the proposed document atomically with the choice. Retrieve
the exact text with `CandidateStore.repair_proposal(ticket)` and compare
its UTF-8 SHA-256 digest with the bounded approval option. The ticket binds
the proposal to the occurrence, source, head and registered member.
A digest alone grants no authority.

An authenticated affirmative choice promotes the saved bytes to a pending
repair in the same transaction. The ordinary publisher checks the original
offer, selected digest and current inputs again before writing. It never
asks a model to recreate the approved document. Declining blocks the repair
for that occurrence. A superseded choice cannot authorize a later occurrence.
A missing or altered proposal cannot publish. Approval permits publication
for fresh review only.

Before the expected-head write, the controller saves the planned Git tree
and a unique request marker against the authenticated selection and registered
destination. If the response or confirmation is lost, ordinary review checks
the native snapshot before advancing the selected occurrence. Only the exact
single parent, tree and complete commit message including the marker can
recover that pending publication. Recovery reads one local commit object
bounded to 96 KiB and never resends the branch update. A marker alone grants
no authority. Missing proof or a superseded selection cannot transfer approval.

After the native PR confirms publication, the controller links the selected
occurrence to the exact successor commit and registered destination. On that
head it checks the original offer, authenticated source and saved bytes again.
The independent reviewer receives a bounded `authenticated_amendment_decision`
alongside the unchanged `registered_amendment`. It identifies the parent,
successor, member, selection and source and document digests. The proposal
appears once in the current documents. Findings cannot grant this authority.
A replacement commit, even with identical text, cannot inherit it. A fresh
review must still confirm amendment scope and pass the usual adoption gates.

A repair can resume from the exact saved payload for the current ticket.
Publication uses the reviewed parent as the expected head. Every new head
requires fresh review, including after an earlier pass. Only the current
passing ticket and its exact member digests can authorize the merge. Adoption
requires the controller's native attempt, matching merge receipt and verified
document at the registered PR's merge commit. Until then the prior adoption,
hold and unrelated siblings remain unchanged.

The controlled Git and restart cases in
`tests/test_managed_specification_workflow.py` exercise this path. Review,
repair and adoption retain their existing outcomes and dashboard events.
The added evidence is internal to candidate validation and does not change
the worker route, trace schema, resumption mechanism or dashboard projection.

### Investigating a rewritten amendment

For outliner-spec #42, first inspect the current native PR, its base, head,
merge status and exact review history alongside retained #6180 work and
publication records. The reported binding is
`e6dc438dc690439591c50cd19dae574d`. Compare the original integration
`b77819b4ac9abf69ba88b0aa791ffb6b1201d67e` with initial publication
`6301ab3016f36fce60dacd9d93260c44c2096ea7`. Verify changes/6180.md blob
`188439fb8827a7cb227b1ca2ad40025871e4b1b6`, the retained attempt digest,
owner approval and the subsequent diff at
`48c931620d2175ad7b9732edc9826398899ff9a0`. Confirm the 16px horizontal
exception covers only Linux Chrome right-edge release/dwell. Keep containment,
non-overlap, initial mapping, vertical, Firefox and Windows constraints.

If still open, held and proven, correct any drift through an authorized
forward correction on that PR and obtain fresh ordinary review.
Do not reset history or merge unreviewed changes. If uncertain, preserve
the hold and reconcile native effects first. If already adopted with different
scope, obtain new approval and register a separate request against the actual
current adoption and generation. Never manufacture missing receipts.
