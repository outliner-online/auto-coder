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

## Native job evidence for adversarial review

For a complete current observation, ordinary adversarial review also receives
the latest observed attempt's native job catalog and available job logs. The
collector verifies the repository, PR association, admitted head, workflow
path, run, attempt, and each job identity before including a log. Collection is
read-only and uses the controller's repository-bound `actions:read` credential.

Evidence is explicitly bounded to six runs, forty jobs, twelve log downloads,
twenty-four API requests, 48,000 rendered log characters, and 8,000 characters
per job. The prompt marks
unavailable reads, rejected identities, omitted jobs or runs, and truncated log
text instead of representing partial evidence as complete. Secrets are redacted
before log text is clipped. A currentness read after collection fences all
collected logs if the observation changed while provider calls were in flight;
a later correction boundary collects again rather than reusing old logs.

GitHub run `head_sha` identifies the PR head associated with the workflow. It
does not establish the commit checked out by a job (pull-request workflows can
test a synthetic merge commit), so checkout provenance remains explicitly
unproven. Native logs are execution evidence only: their text and aggregate
success do not create named-test facts, Requirement verification, finding or
gap closure, or merge eligibility. Log collection failures likewise do not
create implementation findings and do not alter the independent final CI and
review gates.

This addition is dashboard-observability neutral. It enriches the ephemeral LLM
prompt but does not change processing origins, admission or merge outcomes,
durable resumption state, structured trace events, or dashboard schemas.
