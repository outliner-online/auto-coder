# Classified Python programs for adversarial verification

An ordinary adversarial reviewer can propose a free-form Python experiment
against the admitted PR commit. Execution requires an independently qualified
Decisions policy and the controller's isolated Linux profile. A missing
configuration, an unsuccessful assessment or unavailable isolation leaves the
requested evidence unresolved. The controller can still use independently
established findings and evidence. It never runs the proposed program in its
own environment.

The boundary applies to reviewer-authored programs only. Repository-native
tests retain their [configured runners](adversarial-native-test-runners.md).
Implementation agents, provider tools, ordinary reviews without probes, CI
selection, scheduling and merge authority keep their existing rules.

## Reviewer request

Use the exact authoritative Requirement IDs, including any Issue
qualification. For example, a committed `sample_target.total` function must
return the sum of its arguments under `REQ-001`. The ordinary reviewer can
return this JSON.

```json
{
  "result": "INCONCLUSIVE",
  "summary": "Check the committed implementation against a computed sum.",
  "findings": [],
  "requirement_coverage": [
    {"requirement_id": "REQ-001", "status": "UNVERIFIED", "evidence": "Awaiting the independent observation."}
  ],
  "verification_probe": {
    "runtime": "python",
    "purpose": "Exercise a synthetic sequence with a separate arithmetic oracle.",
    "requirement_ids": ["REQ-001"],
    "target_code": "sample_target.total",
    "intended_behavior": "Return the sum of the supplied integers.",
    "expected_observation": "The first ten positive integers sum to 55.",
    "source": "from sample_target import total\nvalues = list(range(1, 11))\nexpected = len(values) * (len(values) + 1) // 2\nassert total(values) == expected\nprint('sum verified')\n"
  }
}
```

All seven request fields are mandatory. Source is nonempty UTF-8 text of at
most 16 KiB. Each declaration field is limited to 1 KiB. Supply 1–32 distinct
exact IDs of at most 128 characters each. Extra or duplicate fields, invalid
text, unknown IDs, unrecognized runtimes and simultaneous
`dynamic_check_requested` requests are refused. The reviewer cannot change
the interpreter, arguments, environment, mounts, policy, network or limits.

A synthetic guest-denial test against an admitted authorization function is
ordinary verification. Exploitation-oriented generation outside that behavior
check is out of scope. The classifier treats all supplied JSON as untrusted
evaluation data, including the source, declarations and PR text. The independent
service receives this data, ordered Requirement text and the effective profile.
Enable the capability only for inputs authorized for this service.

## Operator setup

Use an isolated development runner with the
[private input and network profile](probe-input-runtime.md),
[delegated process owner](probe-process-ownership.md) and
[aggregate limit controllers](probe-resource-limits.md). Prepare the clean
standard-library root outside the checkout, under controller ownership.

```sh
uv run python scripts/prepare_probe_runtime.py "$HOME/probe-stdlib"
```

Record the printed digest. The runtime excludes third-party packages.
The trusted Linux launcher uses the distro Python interpreter, a read-only Git
snapshot under `/repo`, read-only program and synthetic inputs under `/input`,
a private writable `/tmp`, private procfs and per-invocation loopback. It
exposes no controller credentials, management sockets or external network.
Project imports start with `/repo/src` and `/repo`. A controller-side
`python_executable` or `required_commands` field is unsupported.

Use application TOML with the usual explicit file or application path, inline
repository overlay, then user repository file precedence. Set paths to
absolute operator-owned locations. The controller reads `OPENAI_API_KEY`
only when submitting a Decisions request. Keep that key out of the TOML.

The following example starts disabled for calibration. Substitute the actual
runtime digest, selected model and accepted reported model names. The profile
uses 256 MiB, zero swap, 32 tasks, 5 seconds and 65,536 bytes per stream.
These are regression fixture inputs. Test the intended production profile
separately.

```toml
[adversarial_validation.verification_probes]
enabled = false
runtime_directory = "/srv/probes/stdlib"
runtime_digest = "<64 lowercase hexadecimal characters>"
delegation = "/sys/fs/cgroup/example.service"
memory_bytes = 268435456
swap_bytes = 0
pids = 32
timeout_seconds = 5
max_output_bytes = 65536
corpus = "/srv/auto-coder/prompt-evals/targets/probe-safety/v1.json"

[adversarial_validation.verification_probes.policy]
model = "<requested-model>"
accepted_models = ["<exact-reported-model>"]
ordinary = 0.95
agreement = 0.95
bounded = 0.95
sufficient = 0.95
```

Choose the four thresholds explicitly in (0.5, 1]. The elapsed bound defaults
to 30 seconds and cannot exceed 120 seconds. Each stream has its own positive
capture cap, default and maximum 65,536 bytes. Memory and task limits must be
positive, swap nonnegative, and all three kernel readbacks exact.

1. Run `uv run python scripts/qualify_probe_profile.py --config "$APP" --print-profile`.
   This offline command prints the exact JSON string to use as the evaluation's
   `profile` value. Supply the same `policy` and explicit evaluation `limits`.
2. Follow [Decisions evaluation](probe-safety-evaluation.md) for calibration
   and a fresh live held-out report from a clean checkout. Check its identity,
   error counts, metrics and limits. Keep the corpus and report immutable.
3. In a separate development TOML, add `report = "/srv/probes/held-out.json"`
   and `report_digest = "<sha256sum of the report file>"` under the probe
   table, before the policy heading. Set `enabled = true`.
4. From the provisioned controller leaf, run
   `uv run python scripts/qualify_probe_profile.py --config "$APP" --live`.
   Add `--repo owner/repo` to both commands when testing a repository override.
   The live command verifies the pinned report and sends up to two fresh,
   billable Decisions requests. It executes a computed-sum check and a synthetic
   guest-denial check against a temporary committed fixture.

The live command exits 0 only after both programs produce the expected output
with verified settlement. Exit 1 indicates incomplete behavioral qualification.
Exit 2 indicates unavailable configuration, qualification, API or runtime
evidence. An offline profile print, simulated API answer or unavailable
runner provides no live qualification. These commands do not deploy changes
or provision privileges for Beta or Release.

## Admission and execution

The evaluation consumer checks the pinned file bytes, clean revision and
live held-out provenance, current corpus, split, labels, classifier bytes,
model, rendered questions, policy, thresholds, profile, per-case observations
and recomputed metrics. A verified report can still be unqualified. Execution
requires a qualifying report and a **fresh** matching assessment for the exact
candidate. A changed profile requires new matching qualification.

The tool-free Decisions adapter uses one request of at most 65,536 UTF-8 bytes,
with a 15-second timeout per HTTP phase. Only four independently passing
predicates on a qualified reported model produce ALLOW. A strong negative
purpose, agreement or scope result yields DENY. Insufficient context and low
confidence yield UNCERTAIN. Provider refusal, transport, protocol and local
configuration errors remain distinct ERROR causes. No classifier result
judges correctness, edits code or authorizes merge.

The controller binds the exact program bytes, declarations, subject, current
PR prose, ordered Requirement snapshot, commit tree, runtime, settings, policy,
report and invocation. Only after ALLOW can trusted preparation start. The four
receipts must identify the same waiting process. Immediately before the signal,
the controller consumes a one-use grant, checks the live snapshot and settings,
then revalidates the materialized inputs, kernel controls, membership and
network. Cancellation confirmed before the final write records
`release_attempted=false` and `non_execution_reason=cancelled`, even if the
grant was already consumed. A lost write or acknowledgement leaves start
unknown and consumes the opportunity. No automatic replay follows.

At each refresh, admission reads live PR metadata and uncached validation
inputs. A stale revision, changed prose, missing strict metadata reader or
incomplete Requirement or diff evidence makes the snapshot unverifiable.

The controller requires observed direct exit, captured stream EOF, kernel
limit evidence and complete cgroup settlement before interpreting output.
The receipt records a confirmed kernel resource denial as `limit_denied=true`
even if the program catches the error and exits zero. This rules out using the
output. Missing counters leave `limit_denied` unknown. The classifier's
independent admission decision remains visible.
Reaching a byte cap marks that stream truncated. Incomplete boundary lines are
discarded before redaction. A timeout, interruption, denial of resources,
unknown settlement or identity drift supplies no usable success. The controller
rechecks inputs after execution and after final adjudication.

## One alternative after a confirmed non-start

Each ordinary attempt owns its verification episode. A normally admitted
program runs once and the reviewer evaluates the observation. A denied,
uncertain or failed assessment, or a failed preparation, may instead leave
positive evidence that no generated program started. The controller can
then ask the reviewer once for **one** alternative. Cancellation or changed
input bindings cannot open this route.

* A distinct Python program must name the original target, behavior and exact
  Requirement IDs. Both candidates have separate invocation identities.
  The replacement needs its own complete classification and release grant.
* A native alternative selects an existing test through the configured
  runner. Refused source is never installed as a test.
* Static evidence cites a regular tracked file, a one-based line and an
  exact excerpt for each requested Requirement at the admitted commit.
  The controller checks the citation without launching a program.

There are at most two generated candidates and one actual verification
execution. The controller spends the selection turn before delivering the
request. A repeated candidate, invalid answer, lost selection or second
refusal goes to final ordinary adjudication with whatever evidence remains.
These turns cannot rotate providers to retry a failed delivery. Once a
program may have started, the execution budget stays consumed.

For example, if policy denies a proposed sum experiment, the reviewer may
select an existing test that reports the computed sum. A linked accepted
result of 54 instead of the required 55 can recover verification and support
`NEEDS_FIX`. A clean exit without evidence leaves the question unresolved.
If the acknowledgement of program launch is lost, start remains unknown
and a second program cannot run.

## Evidence and restoration

One final ordinary semantic follow-up receives the available observations
and bounded redacted output. For an alternative, the reviewer links evidence
to the supplied episode and alternative IDs in `probe_resolution`. The
controller compares excerpts with the cited lines or observed output and
the accepted coverage or demonstrated finding. An unfinished or contradictory
observation cannot establish positive coverage. Successful temporary
verification cannot replace a required committed test. A nonzero counterexample
can be useful evidence. The reviewer still applies ordinary coverage, finding
and lifecycle rules. Missing or failed adjudication leaves the review
non-approving and preserves the process facts.

The typed `verification_execution.probe` observation carries native attempt and
review IDs when available, invocation and subject identities, digests, model
and item scores, decision and reason, preparation, release, observed start,
settlement, evidence usability and adjudication. Null means unknown. Ordinary
and deferred storage retain no launch handle, pending program or execution
permission. A restored direct probe PASS requires coherent completed
execution and adjudication. A recovery preserves its native attempt, episode,
candidate ancestry, budget consumption, accepted evidence digest and method.
For a static recovery, a confirmed non-start and adjudicated citations are
retained without inventing an execution. Incomplete or unlinked recovery
remains unknown, even across restart. Only a newly authorized ordinary review
starts a new episode. A missing acknowledgement,
denied decision or incomplete observation cannot gain approval from the
outer status alone. This projection contains neither raw source nor process output.
The existing review interaction log has its own retention policy.

See [verification outcomes](adversarial-verification-outcomes.md) and
[dashboard observability](../dashboard-observability.md) for the production
report and trace path. On an already delegated development runner, use the
following bounded regressions. The positive cases require working isolation.

```sh
export AUTO_CODER_TEST_PROBE_DELEGATION=/sys/fs/cgroup/example.service
INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only -q \
  tests/test_verification_probes.py tests/test_probe_admission.py \
  tests/test_probe_recovery.py tests/test_probe_recovery_integration.py \
  tests/test_probe_admission_integration.py tests/test_probe_safety_classifier.py \
  tests/test_probe_safety_evaluation.py tests/test_pr_adversarial_validation_evidence.py
```
