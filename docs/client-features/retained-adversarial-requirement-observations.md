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
scope anchor exactly. Changed scope wording with that anchor is retained as the
current human-readable `scope_description` without changing the canonical scope
or identity. Because the canonical
scope is immutable, a sibling boundary cannot borrow the identity by copying the
anchor and relabeling the scope. The controller admits that sibling under a new
scope-derived identity, keeping both evidence records distinguishable. An
identity that is neither derived from the submitted new anchor nor present in the
retained record is rejected during admission.

When an accepted review carries prior evidence to different inputs, the retained
execution remains bound to its original head, base, contract, and validation
snapshot. The new review records its separate assessment inputs and must supply a
current non-impact basis before prior positive evidence is applicable.

Observation records are evidence, not approval or correction authority. Distinct
subconditions and contradictory evidence coexist, while an identical redelivery
is deduplicated. Evidence from an older head or contract remains historical until
the current review records why all implementation, test, runtime/configuration,
shared-state, ordering, and evidence dependencies are unaffected. Requirement
coverage, findings, effective verdicts, review threads, and merge gates retain
their existing ownership.

Focused regressions live in `tests/test_requirement_observation_progress.py` and
exercise parsing, durable reload, duplicate delivery, conflicting evidence, and
cross-provider PR projection.
