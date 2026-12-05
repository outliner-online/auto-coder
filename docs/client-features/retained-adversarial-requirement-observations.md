# Retained adversarial requirement observations

Ordinary PR review keeps controller-owned evidence at a smaller granularity than
the existing requirement-wide coverage verdict. Each accepted observation names
its exact Requirement, a stable behavior boundary, its outcome, evidence source,
originating head/base and specification snapshot, and any precise question that
remains open. Provider conversation continuity is not required: the next ordinary
review receives the durable PR-scoped projection assembled across reviewer
transports.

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
