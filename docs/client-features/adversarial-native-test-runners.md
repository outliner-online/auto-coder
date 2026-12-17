# Repository-native tests for adversarial validation

Reviewer-requested repository tests run through explicit application-configured
runner profiles. The request remains a path or `all`; reviewers cannot supply a
command or choose executable arguments. `validation_runners.py` owns the typed
profile, strict target resolution and native selection diagnostics.
`run_exact_head_dynamic_check` executes the selected command in the existing
admitted PR worktree and preserves the source and revision fences.

Ordinary local test execution still uses `TEST_SCRIPT_PATH`. These profiles
configure only the adversarial reviewer's requested checks.

## Configuration and precedence

Set `[[adversarial_validation.runner_profiles]]` in application `config.toml`,
using its existing precedence:

1. An explicit application configuration path, or the first existing
   `.auto-coder/config.toml` in the controller's current directory followed by
   `~/.auto-coder/config.toml`.
2. An inline `[repository."owner/repo"...]` overlay.
3. `~/.auto-coder/<owner>/<repo>/config.toml`.

The selected profile array replaces the previous array. It is not merged by
profile name. An absent array supplies the default `python-tests` profile:
`["bash", TEST_SCRIPT_PATH]`, target root `tests`, suffix `.py`, argument base
`.`, pytest selectors and selection diagnostics, 3600-second timeout, required
command `bash`, and `aggregate = true`. An explicit array is authoritative;
`runner_profiles = []` declares no local runner capabilities.

Runner loading rejects malformed selected configuration files, misspelled
adversarial-validation keys, unknown/missing profile fields, invalid types,
duplicate names, unsupported semantics and multiple aggregate profiles. It does
not fall through to a home config or the default Python runner after such a
failure. Existing review-limit keys in `[adversarial_validation]` remain valid.
Other application settings retain their existing loading behavior.

Each profile has these fields:

| Field | Meaning |
| --- | --- |
| `name` | Unique nonempty name using letters, digits, dot, underscore or hyphen. |
| `argv` | Nonempty fixed argument array, beginning with the executable. |
| `target_root` | Normalized repository-relative directory containing allowed targets. |
| `suffixes` | Nonempty distinct literal filename suffixes, such as `.py` or `.spec.ts`. |
| `argument_base` | Repository-relative directory used to translate the one appended target argument; it contains `target_root`. |
| `selector_kind` | `none` or `pytest`. Pytest node selectors require Python suffixes and pytest selection semantics. |
| `selection_kind` | `none`, `pytest`, or `vitest`; declares the native zero-selection protocol. |
| `timeout_seconds` | Positive integer passed to the existing command executor. This is an inactivity bound: output resets its timer, so it is not an absolute wall-clock deadline. |
| `required_commands` | Explicit distinct executable names required on `PATH`; may be empty. The `argv` executable is also checked. |
| `aggregate` | Optional Boolean, default false. At most one profile may accept `all`. |
| `prepare_argv` | Optional fixed, nonempty argument array that prepares dependencies in the bound review worktree. Requires `readiness_argv`. |
| `readiness_argv` | Optional fixed, nonempty argument array that verifies the prepared environment. Requires `prepare_argv`. |

For Outliner's isolated environment tests, a repository override can contain:

```toml
[[adversarial_validation.runner_profiles]]
name = "outliner-environment"
argv = ["bash", "scripts/run-env-tests.sh", "--isolated"]
target_root = "scripts/tests"
suffixes = [".spec.ts"]
argument_base = "scripts/tests"
selector_kind = "none"
selection_kind = "vitest"
timeout_seconds = 1800
required_commands = ["bash", "node", "npm", "docker"]
aggregate = false
prepare_argv = ["npm", "--prefix", "scripts/tests", "ci", "--include=dev"]
readiness_argv = ["scripts/tests/node_modules/.bin/vitest", "--version"]
```

A request for
`scripts/tests/env-direct-runner-os-acquisition-5921b0ad.spec.ts` becomes:

```text
bash scripts/run-env-tests.sh --isolated env-direct-runner-os-acquisition-5921b0ad.spec.ts
```

The executable still starts in the admitted repository root; the configured
script owns its native working-directory change. This Outliner script requires
an isolated target, so this example deliberately does not designate `all`.
Configure another explicitly supported aggregate profile if the repository needs
that request. Auto-Coder does not discover npm scripts, install Docker, provision
OS packages or route execution into a different checkout.

The optional preparation pair is selected by the operator in the repository's
configuration, for example `~/.auto-coder/outliner-online/outliner/config.toml`.
Both arrays must be present and nonempty; partial pairs, strings, empty elements
or control characters use the existing configuration-error path. Omitting both
preserves the existing runner behavior, including the implicit Python default
and explicitly empty runner configuration. The reviewer can select only a test
target. It cannot provide, interpolate or override either command.

This example installs the repository's locked test dependencies into
`scripts/tests/node_modules` and exercises the resulting worktree-local Vitest
executable before launching the isolated environment test. It assumes that the
deployment already supplies Node, npm, bash, Docker and the OS tools required by
the selected repository script, plus the configured package-registry access and
any required credentials. The controller does not infer a package manager or
provision those host/container capabilities. These example commands are not
controller defaults.

## Target resolution and execution

A target must be one existing regular file or directory inside both the admitted
repository and a profile's resolved target root. Both the root and argument base
must be existing directories. Resolution rejects absolute paths, traversal,
whitespace/control syntax, symlinks escaping the admitted boundary, unsupported
suffixes/selectors, option-like translated arguments and ambiguous profiles.
Exactly one matching profile is required; there is no first-match preference.

The target is translated relative to `argument_base`, with its permitted pytest
selector retained, and appended as exactly one argument. A profile's fixed
arguments are never replaced by reviewer text. `all` selects exactly one
designated aggregate profile and appends no target; it never launches a union
of profiles.

The controller checks declared runtime executables before launching the runner.
For example, an unavailable `docker` produces
`dynamic_check_capability_unavailable` with no process launch. Invalid runner
configuration produces `dynamic_check_configuration_error`. These are
nonpassing validator capability diagnostics, without fabricated findings,
Requirement violations or test-oracle gaps.

The admitted HEAD and bound review source are verified before and after local
execution. Existing editable-review refusal and interruption behavior is
preserved. The default script receives `INSIDE_TARGET_EXECUTION=true` so its
ordinary target-container routing cannot substitute another checkout.

Existing canonical/focused CI reuse remains available for the implicit default
profile configuration only. Explicit profiles always require their selected
local command: the current CI producer facts do not identify those configured
profiles or argument arrays, even when a reported target path matches.

## Opt-in environment preparation

Preparation starts only after one valid target has resolved to one explicit
profile, including a corrected target or the designated aggregate. An opted-in
profile requires the controller's live editable-review binding to identify the
same worktree root and reviewed HEAD. An unbound or different checkout is refused
before preparation or test launch. There is no fallback checkout.

Within that worktree, the controller checks the declared host prerequisites and
preparation executable, runs `prepare_argv`, runs `readiness_argv`, and checks the
test executable. The readiness and test executables may be generated by
preparation. Each command uses the profile's existing bounded command-execution
policy and `INSIDE_TARGET_EXECUTION=true`; no test target is appended to the
preparation or readiness command. The final test still receives exactly its
translated target, or no appended argument for `all`.

Source, index and HEAD fences are verified before and after each operation,
including failed operations. Target resolution is revalidated before test
launch. Tracked source edits, index changes, revision changes and unverifiable
inputs reject the result. Dependency output must stay in locations permitted by
the existing source inventory, such as ignored `node_modules`; preparation
changes are never published. These checks use the existing Docker/Git/workspace
trust boundaries and do not introduce a new hostile-code sandbox.

Both preparation and readiness require observed normal completion with exit
zero and intact current fences. Only then can the selected test run. A verified
setup may be reused within the same live bound worktree and unchanged effective
profile after a fresh readiness check. A different checkout has no such ready
state, and saved diagnostic evidence cannot restore it. Preparation neither
consumes the single target-correction budget nor retries setup in a loop.

A missing required executable, or an observed ordinary nonzero preparation or
readiness exit with intact fences and a definitely unstarted test, is confirmed
environment unavailability. Invalid configuration, unknown process completion,
timeout, interruption and source rejection remain distinct nonpassing outcomes.
None creates a test result, finding, regression gap, disposition or correction
authority. Independent findings and accepted progress remain available. If the
test actually starts, its own receipt and normal adjudication remain in force,
including a nonzero exit or the ordinary single zero-selection correction.

## Continuation after a confirmed preparation interruption

The ordinary validator also accepts a controller-admitted
`NativeRecoveryContinuation`. It contains the complete original request and an
ephemeral `NativeTestReadiness` issued by `prepare_native_recovery` after actual
fixed setup and readiness commands complete in the admitted live worktree.
Neither saved preparation metadata nor a copied readiness object can recreate
that handle. The validator checks the repository, PR, head, base, full validation
input, manifest, adoption, effective profile/configuration, target translation
and the original live source binding before execution.

The interrupted target executes before the first reviewer call. It uses the
same worktree and consumes the live handle at launch without repeating setup or
readiness. Its actual result is then delivered in a self-contained fresh
adjudication turn, even when the old provider session is gone. A real
zero-selection result can use only the unspent portion of the original single
selection correction. That corrected target uses ordinary preparation controls;
reuse of the same successful setup still requires a fresh readiness check.
Final adjudication cannot request another execution.

The fresh turn receives the current contract and source, accepted observations
with their original evidence identities, unfinished questions and independently
accepted findings. No test-target-to-requirement correspondence is inferred.
An omitted established sibling is retained, and an omitted unfinished sibling
still prevents whole-review PASS. This focused continuation does not replenish
broad exploration, gap-completion or observation-verification budgets. Native
nonzero exits survive missing, malformed or recursive adjudication; they do not
automatically create a finding. Changed current inputs suppress acceptance while
preserving an already observed execution receipt.

Only a typed, definite preparation unavailability with intact fences and a
definitely unstarted selected test produces `native_recovery_request`. That
descriptor is complete and separate from bounded display metadata, including
the original correction allowance. Capturing it supplies no scheduling or
publication authority. The caller owns durable admission, publication
confirmation and the finite recovery opportunity described in
[native environment recovery](native-test-environment-recovery.md).

`tests/test_native_recovery_continuation.py` drives real setup/readiness/test
processes in committed temporary repositories. It verifies that a unique native
output reaches the first fresh reviewer prompt, no setup repeats, accepted
compound-requirement origins survive session reload, and unavailable reviewers,
stale inputs, transferred handles and spent selection budgets remain nonpassing.

## Reviewer protocol and observed evidence

Initial and target-correction prompts include effective profiles, roots, suffixes,
selectors, aggregate designation, declared/missing runtime commands and timeout
semantics. Pure pytest unknown-node/zero-selection and Vitest no-test-selection
results share the existing single correction budget with prelaunch protocol
errors. Collection/import failures and native summaries identifying selected
passing or failing tests are not relabeled as zero selection. A corrected target
can run locally without requiring unrelated CI evidence; a correction that
abandons execution and claims PASS still requires current equivalent CI evidence.

`DynamicCheckExecution` identifies the requested target, selected profile,
argument array, admitted execution revision and observed final revision. It also
carries `started`, `completed`, actual process `returncode`, `execution_outcome`
and the failing stage. `completed` means that direct process termination was
observed, including a killed and reaped process; it does not assert successful
verification or termination of every descendant. A timeout can therefore have
`started = true`, `completed = true`, a negative actual return code and
`execution_outcome = "timed_out"`.

`CommandExecutor` records these facts at actual launch, polling, timeout and
cleanup boundaries. Its existing synthetic error return code remains separate.
An uninstrumented producer or a supervisor result lacking sufficient facts keeps
unknown values. A supervisor's unavailable label alone does not prove that no
process was launched. Normal nonzero process exit is execution evidence for
semantic adjudication, not automatically an implementation defect.

Post-execution source/revision rejection preserves the observed process facts.
Existing source-fence and intentional interruption exceptions carry the receipt
for their controller consumer. Follow-up prompts receive a metadata-only
projection and the existing raw-output evidence separately.

For opted-in profiles, the nested `preparation` metadata is a separate
controller-owned record. It identifies the profile, full effective configuration
and request with canonical SHA-256 digests; records the original and translated
target, reviewed revision, stage and observed preparation/readiness process
facts; and preserves the source/HEAD fence results. The `started`, `completed`
and `returncode` fields on the outer verification receipt continue to describe
the test itself. A completed readiness command never makes an unstarted test
look completed. If a correction is refused after an earlier test ran, the earlier
test receipt and the new preparation refusal remain distinguishable.

Saved metadata is redacted and bounded; identity digests remain complete even
when display strings or command arguments are clipped. Raw preparation output
is not copied into the metadata. A `ready` preparation record describes only its
live workspace and grants no approval or merge authority.

## Verification and observability impact

`tests/test_validation_runners.py` exercises the production review entry point
with a real temporary committed repository and its fixed native runner script,
including exact argument translation, revision, capability refusal, explicit
profile/CI separation and the bounded correction flow. It also runs real pytest
node selection, source/HEAD mutation, timeout and launch-failure regressions.
Controlled supervisor-result tests distinguish positive process observations
from unavailable/unknown producer facts. Run the bounded native-runner regressions
with `bash scripts/test.sh tests/test_validation_runners.py`; related existing
boundaries are `tests/test_adversarial_ci_evidence.py`,
`tests/test_adversarial_dynamic_followup.py` and
`tests/test_utils_command_executor.py`.

Preparation configuration and bounded identity coverage is in
`tests/test_validation_runner_preparation_config.py`. The production-to-view
case
`tests/test_pr_adversarial_validation_evidence.py::test_native_preparation_evidence_reaches_audit_report_and_dashboard_separately`
runs actual preparation and readiness subprocesses through `_handle_pr_merge`.
It checks a readiness failure with no test launch, and successful preparation
followed by a nonzero test and failed adjudication. Saved typed preparation
records and separate report/trace facts are covered by
`tests/test_verification_metadata_roundtrip.py` and
`tests/test_verification_reporting.py`.

This change uses existing validation verdict and diagnostic presentation paths;
it adds no processing stage, business-effect event or dashboard rendering branch.
The runner receipt also reaches ordinary saved results, review summaries,
native audit records, attempt-bound evidence and existing production trace/detail
rows. Preparation adds bounded `preparation_*` facts to those existing events,
separately from `verification_*` test-process facts. It preserves actual execution
when a later adjudicator fails and does not assert publication or merge. See the
[outcome mapping](adversarial-verification-outcomes.md) and
[dashboard observability](../dashboard-observability.md) for the diagnostic path.
