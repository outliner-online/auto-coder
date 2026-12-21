# Retained adversarial requirement observations

Ordinary PR review keeps controller-owned evidence at a smaller granularity than
the existing requirement-wide coverage verdict. Each accepted observation names
its exact Requirement, a stable behavior boundary, its outcome, evidence source,
originating head/base and specification snapshot, and any precise question that
remains open. Provider conversation continuity is not required: the next ordinary
review receives the durable PR-scoped projection assembled across reviewer
transports. Valid scoped progress from an inconclusive review is retained while
the aggregate review remains inconclusive.

The controller derives the identity of a newly reported boundary from its stable
scope anchor. Later reviews copy the retained identity, anchor, and canonical
scope exactly; a harmless paraphrase is supplied separately as
`scope_description`. Changed canonical scope text with a copied anchor cannot
prove correspondence: it retains the identity but remains undecided until the
boundary correspondence is established. A distinct sibling boundary uses its
own stable anchor. If it is submitted with a retained sibling's ID, the
controller assigns the boundary's scope-derived identity, keeping both evidence
records distinguishable. An
identity that is neither derived from the submitted new anchor nor present in
the retained record is rejected during admission.

When an accepted review carries prior evidence to different inputs, the retained
execution remains bound to its original head, base, contract, and validation
snapshot. The new review records its separate assessment inputs and must supply a
current non-impact basis before prior positive evidence is applicable. Evidence
reuse is declared explicitly with `reuses_prior_evidence`; an equal source name
does not turn a fresh current execution into historical evidence. Each accepted
execution also receives an opaque `evidence_origin_id`. When several retained
executions share a source label, carry-forward copies that exact identifier so
admission selects one original head/base/snapshot rather than guessing from the
display source. The identity includes the execution outcome, so opposing facts
with otherwise identical evidence and inputs remain independently selectable.
Legacy colliding identifiers are rejected as ambiguous rather than selecting
one fact by storage order.
Declared reuse with no matching retained execution is rejected before any
current head, base, snapshot, or manifest can be assigned as its origin.
Carry-forward reassesses whether a selected historical execution applies; it
cannot promote or rewrite that execution's outcome, evidence, remaining
question, or limiting condition. New evidence is recorded as a fresh execution.
If the submitted canonical wording cannot be correlated to the retained scope,
the current assessment stays undecided with its correspondence question even
when the historical execution itself was established.
Likewise, a current `PARTIAL`, `UNINSPECTED`, or `UNDECIDED` applicability
assessment keeps its current question and limiting condition; historical
positive evidence does not close unknown impact on new inputs. In that case the
historical execution keeps its original `evidence` and `evidence_source`, while
the partial current inspection is retained separately as `assessment_evidence`
and `assessment_evidence_source`. Its `evidence_outcome` continues to describe
what the historical execution established even though `outcome` describes the
open current assessment. An exact `evidence_origin_id` selects the
historical execution even when the current partial evidence has a different
source, so neither layer is discarded or attributed to the other's inputs.

Observation records are evidence, not approval or correction authority. Distinct
subconditions and contradictory evidence coexist, while an identical redelivery
is deduplicated. Evidence from an older head or contract remains historical until
the current review records why all implementation, test, runtime/configuration,
shared-state, ordering, and evidence dependencies are unaffected. Requirement
coverage, findings, effective verdicts, review threads, and merge gates retain
their existing ownership.

When accepted `ESTABLISHED` and `VIOLATED` observations overlap on the same
boundary and current assessment inputs, the controller retains both facts and
surfaces the disagreement. It changes a model-supplied positive coverage entry
for that requirement to `UNVERIFIED` and prevents `PASS`; observations still do
not create a finding, and any demonstrated violation admitted through the
existing finding path continues to own the corrective verdict.

Focused regressions live in `tests/test_requirement_observation_progress.py` and
exercise parsing, durable reload, duplicate delivery, conflicting evidence, and
cross-provider PR projection.

## Ordinary implementation repair after publication

A finding can name a different correction identity from its finding identity.
When one fresh demonstrated finding supplies the whole observation, the
ordinary reviewer can reference it in `requirement_observations` using exactly
four fields.

```json
{"finding_ref":"lost-write","owner_concern_id":"persist-before-ack","requirement_id":"#99/REQ-001","outcome":"VIOLATED"}
```

The controller resolves the finding and correction IDs together against the
same response's validated findings and checks the implicated requirement.
It derives the observation ID from the qualified requirement and finding
identity. The normalized finding supplies the counterexample, evidence,
source location and required behavior. The reference cannot supply any of
those fields. Independent observations retain their existing full form.

Only the controller records the source finding digest. The publisher verifies
the execution origin and assessment inputs, then records a separate alias
binding the derived observation to the attempt-specific finding during
canonical admission. Copying the label, anchor or prose into a separate
observation confers no such association.

After native confirmation, the controller checks the complete accepted finding
against the publication alias for that PR, head, base and attempt. The exact
finding and correction label pair must also identify the same open rooted
implementation blocker. A fresh VIOLATED observation in that decision can use
the correction identity when exactly one finding claims it, the requirement
belongs to that finding and no other concern or test gap claims the label.
A shared requirement or similar description cannot establish this link.

When one finding demonstrates violations of several requirements, each
requirement can have its own reference to that finding. Publication records
each unique observation separately. Ordinary repair rechecks each binding
and includes all proven scopes in one correction for the blocker. Duplicate
observation IDs cannot authorize that scope, even if one copy is stale.
Replaying the same publication or repair creates no additional delivery.

Only the copy passed to ordinary bounded repair uses the canonical owner.
While stale rollback blocks processing, repair-only intake checks the original
observation owner directly against the canonical concern. Once rollback clears,
ordinary processing can revalidate the scope alias from the retained review.
Older publications without that alias cannot use this association. Replay
never adds a missing link to an existing finding.

The original observation ID, evidence and expected outcome determine the requested correction.
The accepted result and publication history stay unchanged. Restart uses the
same checks on retained evidence. Missing or conflicting links cannot authorize
a repair through this path. Existing direct ownership, current head and manifest
checks, test-only routing and delivery checkpoints still apply.
