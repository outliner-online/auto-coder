# Exact-head CI evidence reuse

Adversarial validation receives the production exact-head CI observation and
uses verified `.github/workflows/test-source-for-runtime.yml` success to avoid a
redundant whole-suite check. The retired `pr-tests.yml` workflow and a matching
display name without the canonical path do not qualify. The CI observation is
bound to the current PR head; the unified PR suite tests GitHub's merge candidate
for that head and the selected base. That success is merge-candidate suite
evidence, not a claim that the standalone head checkout was executed. Main-push
runs test the exact main commit before publication.

Dynamic test targets are restricted to `all` or existing
Python files/directories under `tests/`, with optional pytest node selectors;
prose and unsafe targets never reach the test runner.
The initial review and any target-protocol correction receive the immutable CI
subject, read-cycle identity, availability, and independently identified
workflow/check facts rather than an aggregate green/red label. A missing pytest
node or zero-selection exit follows the same single bounded correction path as
a pre-launch target rejection, while collection/import failures and executed
test failures retain their distinct meanings.
The one target-correction budget spans both pre-launch validation and runtime
pytest selection. A corrected but unselectable node therefore terminates as a
protocol error rather than opening a second correction, and a PASS after that
round trip fails closed when current authoritative CI evidence is unavailable.
Focused reruns are suppressed only when a current pass-eligible canonical
workflow fact explicitly reports the exact requested target as successful;
aggregate suite success never implies that target-level fact.

Ordinary review and target correction also receive bounded native job catalogs
and execution logs, including successful output. See
[Native CI job evidence](adversarial-ci-job-evidence.md) for collection identity,
availability and limits. Those logs do not produce the optional authoritative
named-target success field.

Implementation agents give new or changed acceptance and regression tests
stable native names and expose each outcome through existing searchable CI
output or supplied structured reports. Preserve runner exit status and gates
without synthetic success messages, extra runs, calls or downloads.

Ordinary reviewers reuse current results for the exact suite or named case.
A merge checkout with independently established matching content retains its
merge attribution. Head association alone cannot establish that match. Dots
or counts can establish a suite outcome while leaving a case unconfirmed.
Missing local tools alone do not warrant replay. Inspect production reachability
and committed assertions separately. After bounded inspection, explain each
material hold by naming the requirement and subbehavior, why the inspected
assertions and CI leave it open, and the smallest useful verification.
Uncertainty alone establishes neither missing regression protection nor a
defect. This guidance leaves controller suppression and verdict rules unchanged.
