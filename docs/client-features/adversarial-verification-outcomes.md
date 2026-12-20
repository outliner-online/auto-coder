# Verification outcomes in adversarial reviews

Ordinary adversarial validation keeps controller-observed execution facts
separate from the reviewer's semantic decision. A completed test or temporary
program remains completed if a later reviewer call fails. Missing infrastructure
or evidence does not create an implementation finding or regression-test gap.

The production path is `pr_processor._handle_pr_merge` →
`adversarial_validator.run_adversarial_validation` →
`verification_reporting` and the existing review publication, audit and
structured trace consumers. The execution mechanisms are documented separately
in [repository-native tests](adversarial-native-test-runners.md),
[temporary verification programs](adversarial-verification-probes.md), and
[current CI job evidence](adversarial-ci-job-evidence.md).

## Reading an outcome

The receipt's `started`, `completed`, `returncode` and `execution_outcome`
describe the observed process. `completed=true` means direct termination was
observed, including a killed/reaped timeout. It does not assert a successful
test, a correct implementation or termination of every descendant. Unknown
producer facts remain unknown; an old synthetic command-error return code does
not supply an actual process exit status.

`verification_phase` identifies the controller boundary being reported.
`adjudication_status` separately records whether semantic follow-up was not
requested, pending, completed, failed or deferred. The original process
`error_stage` is retained rather than rewritten to claim that an already
completed process failed to execute.

| Observation | Structured diagnostic meaning | Review authority |
| --- | --- | --- |
| Rejected request/target | Request or target-correction refusal; known no-launch facts remain false. | No inferred defect, new test gap or approval. |
| Temporary program admission refused | A confirmed non-start records the reason and allows one bounded alternative in the episode. | Refusal alone supplies no finding, regression gap or approval. Independent evidence keeps its existing authority. |
| Alternative adjudicated | The episode links up to two candidates to the same review attempt and records the selected alternative and consumed budgets. | Accepted evidence can establish the behavior or a counterexample. An unsupported PASS becomes INCONCLUSIVE. |
| Interrupted or ambiguous verification | Unknown start consumes the execution budget. A lost selection consumes the recovery turn. | No retained request can resume automatically. Missing adjudication leaves recovery unknown. |
| Invalid/unsupported runner, missing prerequisite | Configuration/capability diagnostic; no process is invented. | Correctness remains undecided unless independent accepted evidence decides it. |
| Native environment preparation/refusal | Separate preparation/readiness observations identify the selected profile, full configuration/request identity, stage and fences; outer process fields still describe the test. | Preparation never supplies a test verdict, defect, gap, disposition, correction or merge authority. |
| Process startup failure | Startup facts distinguish confirmed no launch from unknown observations. | No test result is invented. |
| Timeout or interruption | Actual started/completed/exit facts are retained; outcome remains timed out or interrupted. | A stopped process is not a successful check. |
| Normal exit, including nonzero | Completed process with its actual exit code, runner/target or program identity. | The reviewer interprets the evidence; a nonzero exit does not automatically establish NEEDS_FIX. |
| Revision/source mismatch | Evidence-verification rejection with completed process facts preserved when known. | The rejected evidence cannot authorize approval or closure. |
| Reviewer failure after execution | Adjudication failure/deferment, with the completed execution outcome unchanged. | No automatic execution replay and no earlier response borrowed as the final decision. |
| Unrelated failure after a returned review | Controller-phase failure with the prior receipt retained. | It is not mislabeled as source rejection or a failed test. |

Native diagnostics retain their existing verdict boundaries: target refusal uses
`dynamic_check_target_protocol_error`; configuration and missing runtime use
`dynamic_check_configuration_error` and `dynamic_check_capability_unavailable`;
observed startup/timeout/interruption use `dynamic_check_startup_failed`,
`dynamic_check_timed_out` and `dynamic_check_interrupted`. Unknown/incomplete
execution uses `dynamic_check_execution_incomplete`. Source/head rejection uses
`dynamic_check_source_rejected`, `dynamic_check_head_mismatch` or
`dynamic_check_head_unverifiable`. Post-execution review failure uses
`dynamic_check_adjudication_failed`, and another execution request uses
`dynamic_check_recursive_request`. Probe diagnostics retain their
`verification_probe_*` families; the receipt distinguishes timeout/interruption
from normal completion even when the diagnostic is `execution_incomplete`.

Opt-in preparation uses `dynamic_check_preparation_unavailable` only for a
confirmed unavailable environment with intact fences and no test launch.
`dynamic_check_preparation_configuration_error`,
`dynamic_check_preparation_incomplete`, `dynamic_check_preparation_timed_out`,
`dynamic_check_preparation_interrupted`,
`dynamic_check_preparation_source_rejected` and
`dynamic_check_preparation_target_rejected` retain their distinct causes.
Existing workspace exceptions keep their own controller handling and carry the
preparation observations. Terminal preparation failures use the `preparation`
verification phase. The earlier completed test receipt survives a later refused
correction; the preparation record identifies that later request independently.

An eligible definite setup interruption also retains a complete controller-owned
`native_recovery_request`, separate from the redacted display receipt. A
controller-admitted recovery consumes a live preparation handle and runs that
exact test before fresh adjudication. Rejected readiness uses
`native_recovery_admission_rejected`; current validation-input drift remains
`validation_snapshot_stale`. A nonzero native exit followed by an unavailable or
malformed adjudicator still reports the native exit and failed adjudication,
without a new recovery request. See
[native test continuation](adversarial-native-test-runners.md#continuation-after-a-confirmed-preparation-interruption).

The existing PASS, NEEDS_FIX, NEEDS_TESTS, BLOCKED, INCONCLUSIVE, ERROR and
EXHAUSTED verdicts retain their meanings. Independent demonstrated findings and
available coverage remain available, while infrastructure failure alone cannot
manufacture correction authority. EXHAUSTED still carries its existing
`retry_not_before_epoch` publication marker, including through the compact review
summary. Execution diagnostics alone do not change retry triggers or supply
authority. The separate [native environment recovery](native-test-environment-recovery.md)
path requires exact durable controller and publication bindings; CI admission,
Strong review, ordinary adjudication and final merge authority remain independent.

## CI retrieval has its own availability

A review can have a current known CI observation while some job logs are
unavailable. The typed collection history therefore retains
`observation_availability` separately from `collection_disposition`, together
with each run/attempt/head and job disposition. It contains no raw job log.

The compact report identifies each collected phase, run/attempt, collection
status and job-log disposition counts. Per-run diagnostics and omitted-job
counts distinguish an unavailable job catalog from evidence omitted by a
budget. An unknown count remains `unknown`. Trace facts expose the known omitted
count and a separate `ci_omitted_job_count_unknown` Boolean; a partial known
count does not imply that the total is known.

Collections marked `superseded` or `mismatched` remain distinct from retrieval
unavailability. Explicit budget omissions/truncation remain distinct from
failed reads. These observations describe the evidence available to review;
their absence does not establish a code defect, and their presence does not
replace the independent CI gate.

## Retention and production views

`AdversarialValidationResult.verification_execution` contains one
`VerificationExecutionMetadata` value. It includes the selected test/probe
identity, actual process facts, phase and adjudication status; probe receipts
also retain the invocation and source/request digests. The bounded CI history
is stored as `ci_review_evidence_history`. Configured credentials and token
formats are redacted before text bounds are applied. Omitted command arguments
and clipped metadata are explicit.

For a native runner with environment preparation, the nested `preparation`
record contains typed stage observations and canonical profile, effective
configuration and request digests. Display clipping does not truncate those
identity digests. Source and revision checks belong to that record, while test
launch/completion and exit remain on the outer receipt. Persisting this metadata
does not persist a usable ready handle: readiness is local to the live bound
worktree and requires a fresh check before reuse.

The same typed metadata reaches:

- The ordinary saved result and formatted review summary/comment.
- The existing normalized native review audit.
- Attempt-bound diagnostic evidence, recorded before semantic follow-up and
  retained if that follow-up fails.
- Existing `pr.adversarial-validation` stage facts emitted through
  `_record_pr_stage` and `TraceCollector`. The dashboard's `evidence_rows` renders
  the producing event's facts without turning false/unknown into success.

These additions use existing trace events and detail rows; they add no new
dashboard workflow or public validation-attempt API schema. The attempt record
keeps its existing 256 KiB total budget and collection/text caps. CI collection
history is bounded to four entries. Its capture hooks are best-effort and do
not run GitHub operations, execution or review. A failed diagnostic write cannot
alter a review verdict or exception.

Program source, subprocess stdout/stderr, full prompts and raw CI logs are not
copied into this metadata. The ordinary bounded raw-response audit preview now
redacts the complete input before clipping, so a credential spanning the preview
boundary cannot survive as a fragment. Existing separately managed LLM
interaction capture keeps its own contract.

## Regression commands

Use the repository runner with a bounded selection:

```bash
INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only \
  tests/test_verification_outcomes.py \
  tests/test_verification_metadata_roundtrip.py \
  tests/test_verification_reporting.py \
  tests/test_pr_adversarial_validation_evidence.py
```

The tests drive actual `_handle_pr_merge` orchestration, real bounded native and
probe subprocesses, controlled reviewer/GitHub I/O, durable audit capture and the
real structured trace-to-detail-row projection. Cases include completed
execution followed by transport/malformed adjudication failure, real nonzero
execution, unsupported targets, missing current CI logs, source/HEAD rejection,
unrelated post-return cleanup failure and credential-boundary redaction.
The formatter regression preserves the EXHAUSTED retry marker. See the focused
outcome/orchestration tests for independent-finding and correction semantics.

See [attempt-bound validation evidence](validation-attempt-evidence.md) and
[dashboard observability](../dashboard-observability.md) for the existing
diagnostic contracts.
