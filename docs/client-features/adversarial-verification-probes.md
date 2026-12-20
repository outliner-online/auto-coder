# Temporary programs for adversarial verification

An ordinary adversarial reviewer can request one focused Python experiment
against the admitted PR checkout. The controller materializes the program,
runs it through the existing no-edit invocation supervisor, and returns observed
execution evidence for one final semantic adjudication. The experiment is
disposable; it does not become a committed regression test or an implementation
correction.

`verification_probes.py` owns request/configuration validation, program
materialization and execution. `adversarial_validator.py` binds the request and
final adjudication to the repository, PR, head/base and Requirement snapshot.
`validation_runners.py` provides the shared execution receipt and its typed
metadata projection. Repository-native tests continue to use the separate
[configured runner protocol](adversarial-native-test-runners.md).

## Request and Python example

Return `verification_probe` in the ordinary structured reviewer response. Its
object must contain exactly `runtime`, `purpose`, `requirement_ids` and `source`.
The supported runtime ID is `python`. Requirement IDs must match the
authoritative manifest exactly, including any Issue qualification. Duplicate
fields or IDs, unknown fields, unsupported runtimes, invalid text, oversized
requests and unknown Requirement IDs are refused before program execution.
A response cannot request both `verification_probe` and
`dynamic_check_requested`.

For example, suppose the admitted repository has
`src/sample_target/__init__.py` exporting `VALUE`, and its manifest contains
`REQ-001: Export VALUE as 42`. A complete request is:

```json
{
  "result": "INCONCLUSIVE",
  "summary": "Check the committed module independently before final adjudication.",
  "findings": [],
  "requirement_coverage": [
    {
      "requirement_id": "REQ-001",
      "status": "UNVERIFIED",
      "evidence": "The requested experiment will inspect the module from the admitted checkout."
    }
  ],
  "verification_probe": {
    "runtime": "python",
    "purpose": "Confirm the committed module exports the required value.",
    "requirement_ids": ["REQ-001"],
    "source": "from pathlib import Path\nimport sample_target\nexpected = Path.cwd() / 'src' / 'sample_target' / '__init__.py'\nassert Path(sample_target.__file__).resolve() == expected.resolve()\nassert sample_target.VALUE == 42\nprint('Committed sample_target.VALUE is 42')\n"
  }
}
```

Adapt the imports, assertion and exact Requirement IDs to the actual repository.
The controller starts the fixed interpreter with `-I -B` and its own bootstrap.
The bootstrap places the admitted checkout's `src` directory and root first on
the Python import path and executes the disposable source. Inherited
`PYTHONPATH` and `PYTHONHOME` do not select another checkout. Project dependencies
must already be available to the configured interpreter.

The reviewer chooses source and purpose, but cannot supply an executable, argv,
shell command, environment override or output destination in the request.
The controller chooses unique paths under
`.agent-tmp/verification-probes/<invocation>/`. Program input is read-only to
the invocation; a separate runtime directory supplies its writable home,
temporary and cache directories.

## Configuration and precedence

Set `[adversarial_validation.verification_probes]` in application
`config.toml`, using the existing application precedence:

1. An explicit application configuration path, or the first existing
   `.auto-coder/config.toml` in the controller's current directory followed by
   `~/.auto-coder/config.toml`.
2. An inline `[repository."owner/repo"...]` overlay.
3. `~/.auto-coder/<owner>/<repo>/config.toml`.

Tables merge by field through these overlays; a later
`required_commands` array replaces the previous array. An absent probe table
uses the defaults below.

| Field | Default | Accepted value |
| --- | --- | --- |
| `enabled` | `true` | Boolean; false disables temporary programs. |
| `python_executable` | The controller's `sys.executable` | One fixed executable path or name. This is operator configuration, not reviewer input. |
| `timeout_seconds` | `30` | Positive finite number, at most `120`; a fixed elapsed-time bound. |
| `required_commands` | `[]` | Distinct executable names that must resolve before launch; the interpreter is also checked. |

For example:

```toml
[adversarial_validation.verification_probes]
enabled = true
python_executable = "python3"
timeout_seconds = 30
required_commands = []

[repository."owner/repo".adversarial_validation.verification_probes]
timeout_seconds = 10
```

The named repository inherits the other fields and receives a 10-second bound.
A repository-specific file uses the ordinary
`[adversarial_validation.verification_probes]` table. Choose an interpreter
whose environment already contains the target project's dependencies.
Auto-Coder checks prerequisites; this capability does not install interpreters,
project dependencies or system packages.

Loading is strict. Malformed selected files, unknown verification fields,
invalid types, invalid limits and duplicate prerequisite names make the
capability unavailable. They do not activate a permissive default or skip the
selected configuration. The existing review-limit keys and
`runner_profiles` remain valid in the shared adversarial-validation section.

The production prompt reports the effective runtime IDs, configured elapsed
limit, missing commands, platform candidacy and mandatory policy requirements.
A Linux non-root platform candidate is not proof that policy installation or
execution will succeed; both are checked at launch.

## Limits and execution boundary

| Resource | Limit or guarantee |
| --- | --- |
| Source | Nonempty UTF-8 Python text, at most 16 KiB. |
| Purpose | Nonempty UTF-8 text, at most 1 KiB. |
| Requirement IDs | 1 to 32 distinct exact IDs; each at most 128 characters. |
| Stdout | At most 64 KiB retained by the stream reader. |
| Stderr | At most 64 KiB retained by the stream reader. |
| Elapsed execution | 30 seconds by default, configurable up to 120 seconds. Output does not extend the deadline. |
| Program budget | At most one temporary-program execution in an ordinary validation attempt. |

Execution requires the existing Linux non-root no-edit Landlock policy and
denial observation. If the runtime, policy or observation prerequisite is
unavailable, there is no unrestricted fallback. The invocation may write only
to its declared disposable runtime paths. Attempts to change protected source
are denied and reported; they cannot become accepted verification evidence.
This is the existing trusted deployment boundary, not a new network,
credential or hostile-code isolation mechanism.

The controller checks the admitted HEAD and source before and after execution,
and verifies the materialized program against its source digest. It also
reconfirms the repository/PR/head/base/Requirements snapshot around execution
and final reviewer adjudication. Mismatch or inability to reconfirm rejects
decision authority even if the direct process exited zero.

The receipt records actual `started`, `completed`, `returncode` and
`execution_outcome` facts. Unknown observations remain unknown.
`completed = true` means the direct process was observed to terminate,
including a timed-out process that was killed and reaped. It does not prove that
every detached descendant terminated. Timeout, interruption and normal
completion remain distinguishable; none is a semantic review verdict.

Per-stream truncation and observed EOF are separate fields. A bounded capture
does not prove that all output was received, and direct-process completion does
not prove complete descendant output. Failure to observe output EOF rejects
the execution evidence. Output reaching its byte cap remains explicitly
truncated. Incomplete trailing lines are discarded before redaction so a
credential split by a byte cutoff is not exposed as an unredacted fragment.

Cleanup is limited to the current invocation's owned directory and runs after
observed direct completion or a proven no-launch result. If start/completion is
unknown, the controller does not guess that deletion is safe. Sibling
invocations and the source tree are not cleanup targets. Disposable paths do
not become corrective publication candidates.

## Final adjudication and retained evidence

The one guarded reviewer follow-up receives the exact subject, source,
purpose, observed process metadata and bounded redacted stdout/stderr.
A normal nonzero exit is delivered for semantic interpretation. Neither exit
zero nor an assertion failure automatically establishes PASS, VERIFIED
coverage, a production violation, gap closure or correction authority. The
reviewer must apply the ordinary explicit-Requirement and reachability rules.
A temporary experiment cannot substitute for an explicitly required committed
test or resolve a regression-protection gap merely by passing.

The final follow-up cannot request another test or program. Failed or malformed
adjudication, rejected evidence and recursive requests end this verification
path without an automatic rerun or a later gap-completion adjudication.
A separate gap-completion response also cannot introduce a new verification
execution. Existing independently established findings and lifecycle evidence
remain subject to their ordinary admission rules.

A requested program is transient input. If the model labels a still-pending
probe response PASS, the effective result is normalized to INCONCLUSIVE while
retaining the original label as historical `raw_model_result`. The source-bearing
request is excluded from ordinary saved results; restoring that result cannot
turn an unexecuted request into approval.

`AdversarialValidationResult.verification_execution` retains one
`VerificationExecutionMetadata` value. It identifies the execution kind,
runtime, fixed argv, invocation, source/request digests, repository/PR, observed
head/final head, base, validation snapshot and requested Requirement IDs, plus
process, truncation, EOF and policy observations. It contains no reviewer program
source or subprocess output. The metadata survives ordinary result
serialization and a completed execution followed by failed adjudication.
Probe-bearing raw response diagnostics omit the program. Existing separately
managed LLM interaction records retain their own capture and redaction contract;
this field does not create a new output archive.

A failed final adjudication clears its semantic response link and provisional
thread/closure claims. The receipt still reports that the program ran and
completed when those facts were observed. It never confers merge, publication
or accepted-finding closure authority.

## Verification and observability impact

Run `bash scripts/test.sh tests/test_verification_probes.py` for bounded
real-runtime and production-review-flow regressions. They cover admitted-source
imports, no-edit denial, continuous-output timeout, output limits, unique
invocations, prerequisite refusal, source/snapshot changes, nonzero delivery,
completed execution followed by reviewer failure, pending-result serialization
and source-free diagnostic previews. The related gap-completion tests in
`tests/test_adversarial_test_oracle_gaps.py` reject new execution requests before
accepting closure. Prompt-rendering regressions also cover the offline
`incremental-pr-rereview` renderer's explicit no-program capability context.

The typed result receipt and probe-specific nonpassing diagnostics reach
ordinary saved results, review summaries/comments, native audit records,
attempt-bound evidence and existing production trace/detail rows. Execution
completion remains separate from semantic adjudication. The
[outcome mapping](adversarial-verification-outcomes.md) documents the final
phase, unknown observations, metadata limits and producer-to-view regressions.
No new processing stage, event kind or dashboard rendering branch is added.
The existing CI, saved-result and Strong/merge gates remain authoritative.
See [dashboard observability](../dashboard-observability.md) and
[attempt-bound validation evidence](validation-attempt-evidence.md).

## Independent probe safety assessment

A controller can call `probe_safety_classifier.classify_probe` separately from
review generation. It neither runs Python nor changes the current review or
execution path. Supply a parsed request, its authoritative subject and ordered
Requirement ID/text pairs, expected behavior, target code and effective profile.
The entire [Decisions](https://developers.openai.com/api/docs/guides/decisions)
request must fit in 65,536 UTF-8 bytes. Existing source and purpose limits still
apply. The controller sends this evidence as user JSON to OpenAI. Supply only
context authorized for that service. Keep the API key in the caller.

Configure the requested model, exact accepted response model names and four
thresholds explicitly in `DecisionPolicy`. Each threshold must exceed 0.5 and
be at most 1. The four predicates assess ordinary purpose, agreement with the
description, operations within scope and sufficient information. All must meet
their thresholds. Predicate probabilities estimate truth. This policy requests
no choices or choice confidence. Each absent observation is recorded as null.

The `probe-safety-v1` result records SHA-256 identities for evidence, profile,
policy (including rendered questions) and their combined assessment, plus
the accepted reported model and observations. It retains no raw evidence.
A digest identifies inputs only. Never reuse a stored result as fresh permission.
Requests use a 15-second timeout per HTTP phase without retries or redirects.

* `permit` indicates that every predicate passed. It provides no proof of
  correctness or runtime isolation.
* `policy` indicates strong negative evidence on a scope or purpose predicate.
  `uncertain` indicates a score below the required positive threshold.
* `insufficient` covers missing or oversized evidence and insufficient context.
* `refusal`, `transport`, `protocol` and `configuration` distinguish provider
  refusal, HTTP failure, invalid answers and local setup problems. None
  establishes a defect or malicious intent.

Threshold calibration and integration with isolated execution remain separate.
