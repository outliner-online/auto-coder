# Local review runtime providers

An operator can select a provider for an editable local ordinary or Strong PR
review. The controller stages the launcher and the selected configuration
beside the private checkout. Repositories without a provider use their existing
preparation. Configured-provider errors fail the review preparation. Remote and
read-only reviews follow their existing paths.

## Operator configuration

Point `AUTO_CODER_REVIEW_RUNTIME_PROVIDERS` at an absolute JSON file outside
review source. Map lowercase repository names to complete configurations.
The executable paths, pinned entry SHA-256 and exact invocation templates come
from the operator. Install the cleanup entry and executable tools outside and
protected from review source. Keep worker credentials out of tool configuration.
For example:

```json
{
  "owner/repository": {
    "entry": "scripts/runtime.mjs",
    "sha256": "<sha256 of the admitted entry and its installed cleanup copy>",
    "cleanup_entry": "/opt/review-providers/runtime.mjs",
    "runtime_prefix": ".review-runtime-",
    "prepare": {
      "command": "/usr/bin/node",
      "cwd": "{workspace}",
      "args": ["{entry}", "prepare"]
    },
    "release": {
      "command": "/usr/bin/node",
      "cwd": "{workspace}",
      "args": ["{cleanup_entry}", "release", "{runtime}"]
    },
    "checks": {
      "functional": {
        "command": "/usr/bin/bash",
        "reported_command": "bash",
        "cwd": "{runtime}",
        "args": ["scripts/test.sh"],
        "report": "{runtime}/report.json"
      }
    },
    "environment": ["TEST_SERVICE_ADDRESS", "TMPDIR"],
    "startup_timeout": 300,
    "check_timeout": 900
  }
}
```

### Installed providers

Repository entries remain the default. For an operator-installed adapter,
set `"entry_mode": "installed"` and `"head"` to the full admitted commit
SHA in that repository's configuration. Use absolute canonical `entry` and
`cleanup_entry` paths in the same read-only operator installation directory.
They may name one file. Both must match the configured SHA-256 and be
read-only regular files outside review sources. The configured prepare and
release executable invokes the respective adapter as its first argument.
Selection for a different admitted revision fails before launch. Use
the installed configuration only for the intended review so the usual
repository-entry configuration remains available to other reviews.

The installed adapter receives the private checkout through the operator's
invocation template. It provisions dependencies and runtime state in
allowed, disposable locations. The caller verifies the installed review's
HEAD and tracked source before launch and after checks and cleanup. Each
Git command has the operator-configured startup timeout. A timeout fails
verification and identifies the check that did not finish. The
same v1 receipt, check, environment, and release rules apply. The installed
entry does not require a provider file in the reviewed checkout.

An optional `bootstrap` invocation uses the same command, cwd and args form.
It can provision the runtime prerequisites in the private checkout within the
existing review guard. It runs with the same startup timeout. The optional
`tool_environment` contains explicitly selected, nonsecret tool settings.
Use an absolute trusted tool PATH if the tools are outside the system PATH.

## Finite provider protocol version 1

The prepare command exits zero and writes one JSON object of at most 16 KiB
to stdout. The object includes integer `version: 1`, `status: "ready"`, one
invocation per configured check, and `release`. Additional metadata such as
a project and endpoints is opaque to the launcher. Each test invocation
supplies `command`, `args`, `cwd`, `env`, and `report`. The release
description supplies only `command`, `args`, and `cwd`.

After bootstrap, a successful prepare designates its runtime through the
configured argument position in its exact release description. The target
must be a new direct child of the private checkout with the configured prefix.
The caller opens it without following a symlink and holds that directory
descriptor. Readiness and test description validation then proceed separately.
An acquired owner is released even when those later checks fail. Unrelated
directories and pre-existing bootstrap output supply no cleanup authority.

If prepare fails, times out, or supplies an ambiguous or invalid ownership
record, the caller fails and relies on provider self-cleanup. It never infers
an owner from directory names. A moved, missing, or replaced owner fails the
run and is never substituted. The cleanup command uses the configured pinned
entry and receives the held directory as a Linux `/proc/self/fd` path. It must
support that path as its release argument. The provider owns teardown of its
detached services and must preserve runtime identity through its own filesystem
cleanup. The caller verifies that the held directory was removed and that
nothing replaced the advertised path. The suite uses separate startup and
check deadlines and a bounded release call.

The version 1 receipt and release description retain their original path
format. A provider that deletes using a mutable pathname must itself guard
against concurrent pathname replacement during teardown. If strict recovery
is needed when prepare published resources without delivering a usable
receipt, add an acknowledged, provider-owned cleanup handle. Version 1 cannot
authorize a guessed release in that gap.

The reviewer runs `python3 -I ../review_runtime_provider.py all` or supplies
an individual check name. The launcher passes a clean environment plus
operator-selected tool settings and allowlisted nonsecret test exports
without shell sourcing. It reports actual check exit statuses and emits
bounded, newly produced native JSON reports before release. Apply the existing
review evidence requirements to their contents. Readiness supplies no test
results. The launcher runs in the existing unprivileged worker and review
execution boundary.

## Operator-run suite with short private scratch

An operator can opt an editable local Codex PR review into
`"supervised_scratch": true` in its provider configuration. For this mode
the controller runs `python3 -I ../review_runtime_provider.py all` under
the existing non-root invocation supervisor before starting the reviewer.
It uses a separate copy of the fresh private checkout so installation and
test output cannot contaminate reviewer startup or result handoff. Both
repository and installed adapters undergo the admitted HEAD and tracked
source checks. Other backends cannot run this mode. Omitting the option
keeps the reviewer-invoked launcher. Deferred tests remain deferred.

All cooperating reviews on one worker must use the same existing
`AUTO_CODER_RUNTIME_ROOT` and partition convention. The root must be
absolute, canonical, owned by the controller and free of group or public
writes. Use a dedicated runtime facility outside review sources and writable
caches. Links, unavailable roots and allocations over 48 filesystem bytes
fail closed. The root may occupy up to 31 bytes. The two separators,
seven-byte claim name and eight-byte URL-safe encoding of six random
bytes add 17 bytes. A 30-byte root gives a 47-byte scratch path, leaving
60 bytes for children on a system with a 107-byte socket path limit.
There is no fallback to a global temporary directory.

The controller claims one of 16 directories by exclusive creation and
grants the suite only a fresh mode-0700 leaf there, alongside its private
checkout. Neither the claim nor its parent is writable by the suite.
The model gets no scratch grant. The launcher validates a controller-written
grant beside the suite checkout and sets these reserved environment values
for bootstrap, prepare, checks and release.

| Variable | Meaning |
| --- | --- |
| `AUTO_CODER_REVIEW_SCRATCH` | Absolute short private leaf for owned children |
| `AUTO_CODER_REVIEW_SLOT` | Zero-based partition number |
| `AUTO_CODER_REVIEW_SLOT_COUNT` | Fixed partition count, currently 16 |

The provider must use only its partition for shared resource selection.
It owns binding, occupancy checks, any coordination within a partition,
service lifetime and removal of its scratch children. Avoid mixing
partitioned and unpartitioned providers sharing the same resources.
The v1 prepare object must also contain `"scratch": {"path": "<leaf>",
"slot": 0, "slots": 16}` with the actual assignment and integer indices.
The launcher checks this acknowledgement before reporting readiness.
It cannot replace runtime ownership or prove resource binding. The normal
test export rules, private HOME and TMPDIR, receipt checks and pinned v1
release continue to apply.

The controller removes an unused claim on proven non-start. After startup
it requires a supervised launcher exit confirming v1 release, completed
streams and removal of the same empty leaf before reusing a partition.
Unconfirmed teardown, interruption, leftover scratch or
a controller crash can leave a slot reserved. Exhaustion blocks preparation.
Drain the worker and verify service and directory ownership before operator
recovery. Never infer cleanup from a missing process, elapsed time or model
output. Direct completion does not establish descendant termination.

The supervised launcher reserves stdout for one JSON result after verified
release and final source checks. Child diagnostics go to stderr. Every
configured check must exit normally and supply its own fresh, nonempty
native JSON object, including on failure. Launcher exit 0 means all check
exits were zero. Exit 4 means at least one check exited nonzero with complete
evidence. Exit 3 means preparation or evidence failed after acquiring the
runtime but release was verified. It permits cleanup only. An incomplete
run, guard failure, inconsistent result or truncated stream blocks review.

After verifying the grant, configured checks and cleanup the controller
provides `../review-runtime-results.json` for this head, invocation and
review tier. Its `checks` map holds each native `exit` and `report`. The
top-level `exit` is the first nonzero check exit or zero, separate from
`launcher_exit`. Captured diagnostics are in `stderr`. A retained review
uses only its original evidence. Ordinary and Strong reviewers independently
assess these untrusted operator results under their existing evidence and
finding rules. No check exit supplies a verdict or authorizes a merge.

Run `bash scripts/test.sh tests/test_review_runtime_provider.py` for the
bounded controls. Set `AUTO_CODER_REQUIRE_REVIEW_GUARD=1` to require a
successful kernel-guarded fixture through BackendManager, as CI does.
The local refusal control also identifies a sandbox that prevents the
mandatory child setup. No test requests inference or a product service.
