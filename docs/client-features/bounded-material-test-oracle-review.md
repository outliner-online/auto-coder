# Bounded material test-oracle review

Ordinary PR reviewers receive the [shared external-read policy](../prompts/auto-coder-issue-decomposition-preflight-prompt.revised.md#5c-bound-external-reads-by-the-decision)
inline in `pr.adversarial_validation` from Auto-Coder’s packaged preflight.
The product checkout cannot supply or override the policy. Apply the PR
reviewer guidance to material reads. Trace native calls/pages,
check a decision-specific bound, and exercise short-circuit and stale/unavailable
or concurrent-change paths, including shared quota and independent work.
Evidence still needs the classifications below; an absent API-efficiency rule
is a specification gap, not an invented requirement or automatic merge blocker.

The initial authoritative adversarial review may report a small, consolidated
set of material test-oracle gaps separately from demonstrated implementation
violations and specification gaps. Each gap is tied to an explicit Issue
requirement, an exact production boundary and invariant, a plausible incorrect
implementation that existing tests would miss, and one focused regression
scenario. An open gap produces `NEEDS_TESTS`, requests only committed regression
protection, and blocks automatic merge without claiming that current production
behavior is wrong.

A `PARTIAL`, `UNINSPECTED` or `UNDECIDED` observation leaves the implementation
question open. The review retains its label, evidence and remaining question.
For `UNVERIFIED` coverage, an independently confirmed ordinary gap can still
authorize its named regression on the current head and requirement manifest.
The gap must have a unique canonical test owner. A reviewer observation must
match that owner, while a controller-generated coverage question carries no
repair authority. The same publication and delivery checks apply on resumption.
Acknowledged requests are not sent again.

An `ESTABLISHED` observation records working behavior. A separate open gap
for that requirement can still trigger a tests-only request under either
`VERIFIED` or `UNVERIFIED` coverage. The current review must independently
establish the gap, its unique canonical blocker and a single confirmed native
root. A conflicting explicit owner, stale head or mismatched manifest blocks
delivery. The implementation observation alone grants no repair authority.

The reviewer identifies a gap's Issue requirement only by its stable manifest ID.
Unknown IDs fail closed, while human-readable requirement text used in review
comments, prompts, and persisted lifecycle state is populated deterministically
from the authoritative requirement manifest rather than copied from model output.

Gap identities and scopes persist with the PR-scoped reviewer session. Rereviews
revalidate recorded gaps and the corrective diff instead of restarting broad
test exploration. New rereview gaps are accepted only when the corrective diff
introduced a boundary, weakened protection, or required revalidation directly
exposed an entirely untested authoritative material boundary. Closed gaps cannot
be reopened for input variants or stronger assertions outside their original
boundary and invariant.
Recorded-gap responses are references to that PR-scoped registry: a reviewer may
return only the stable gap ID, lifecycle status, and terminal evidence. The parser
hydrates the requirement association and complete scope from persisted state and
ignores echoed descriptive replacements, so paraphrasing cannot change identity or
the closure oracle. Unknown IDs, cross-PR references, conflicting requirement IDs,
and conflicting duplicate updates fail closed; equivalent duplicates consolidate.
The full descriptive schema remains required for genuinely new OPEN discoveries.
Previously published gap identities reuse their existing unresolved review
threads; insufficient corrective commits do not create duplicate root threads.
An evidence-backed independent `ADDRESSED` disposition for a thread whose root
identifies the exact persisted gap and requirement closes that gap even if the
same validation payload repeats it as `OPEN`. The reconciled `RESOLVED` state is
persisted before the corresponding GitHub thread mutation and remains distinct
from unrelated non-passing findings or operational failures. A visible resolved
thread, an implementer claim, malformed disposition evidence, or an ambiguous
gap-to-requirement association never supplies this authority.
Accepted closures record the evaluated head. Unchanged-head observations reuse
that evidence despite omitted or stale `OPEN` projections, while a later head
keeps the prior evidence as historical only: explicit current `OPEN` evidence
reopens the gap and missing current protection evidence blocks without inventing
a new gap. Explicit structured closure entries must carry their stored gap ID.

The owning PR attempt defers reviewer-session persistence until its serialized
application transition has confirmed both the authoritative head and that no
newer attempt was registered. It commits an accepted exact-gap closure before
thread effects even when unrelated bounded evidence recovery leaves the overall
review inconclusive; persistence failure suppresses those effects and reports a
dedicated non-passing diagnostic.

The accepted reviewer lifecycle selected before an invocation remains the
canonical gap authority when provider-session continuation falls back to a fresh
session or another backend. The fallback remains non-resumed for conversational
and execution-evidence purposes, while response parsing, lifecycle reconciliation,
and successor checkpoints retain the selected gap identities and scopes. Thus a
compact known-gap update can be hydrated after fallback, and a malformed or
omitting response cannot replace an accepted lifecycle with an empty initial one.

The broad initial review independently traces every material requirement from a
supported production origin across the parser/configuration, model, manager,
selector, persistence, authorization, UI, or public-API boundaries that matter
to its observable behavior. Direct helper calls and tests that synthetically
construct an internal representation are not sufficient proof that the state is
production-reachable or preserved. For each material requirement, the reviewer
also considers a minimal plausible incorrect implementation that might leave the
committed tests green, including a downstream helper that accepts a Set/group
while its real upstream path flattens or never creates that representation.
Demonstrated production reachability failures produce `NEEDS_FIX`; evidence that
remains decision-critical after bounded recovery produces `INCONCLUSIVE`; and
correct production behavior lacking a material regression oracle continues to
produce `NEEDS_TESTS`. A successful initial `PASS` therefore requires valid
production-path evidence for every `VERIFIED` cross-boundary requirement. The
narrow incremental rereview policy is unchanged.

Issue implementation and adversarial-fix prompts likewise require regression
coverage to begin at a supported production origin and cross enough material
boundaries to detect information loss, flattening, reinterpretation, or bypass.
A synthetic-state helper test remains useful as additional unit coverage, but
cannot be presented as the regression oracle unless production-origin coverage
proves the same state can be created and preserved.

When an Issue requirement explicitly mandates a regression test deliverable in
its requirement text, the absence of that deliverable is tracked as an
implementation finding rather than a test-oracle gap. For runtime requirements
without an explicit test deliverable, missing regression protection is tracked
solely as a material test-oracle gap. Equivalent test techniques that assert the
required behavioral invariant across the boundary are accepted even when they
differ from illustrated Acceptance Scenarios; superficial tests that merely assert
source text or pass empty inputs without exercising the production path are rejected.

This classification is normalized after parsing as well as requested from the
reviewer. A gap-only response that demonstrates an absent affirmative test
deliverable is promoted to an implementation finding, marks its requirement
violated, and yields `NEEDS_FIX`. The former gap identity remains the correction
identity, while independently actionable test obligations under the same
requirement remain separate; requirement-ID overlap alone never deduplicates them.
