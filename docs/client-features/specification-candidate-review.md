# Reviewing a change specification in its dedicated repository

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
A rendered prompt over the 96 KiB transport budget defers with its operation and
member numbers. The controller sends the evidence intact when it fits.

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
