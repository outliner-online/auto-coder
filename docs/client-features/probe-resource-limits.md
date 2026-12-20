# Aggregate resource limits for verification probes

The internal `probe_resource_limits.prepare_limited_probe` boundary extends
[probe process ownership](probe-process-ownership.md) with a finite operator
profile. [Classified probe admission](adversarial-verification-probes.md)
compares the requested and effective limits before authorizing a single
release. Repository-native tests and provider supervision keep their existing
resource policies.

## Linux prerequisites

Use the delegated, non-root controller profile with the kernel's
[cgroup-v2 memory and pids controllers](https://docs.kernel.org/admin-guide/cgroup-v2.html).
The operator must enable both controllers for **children** of the empty
delegated parent. The controller stays in its separate leaf. The invocation
needs writable `memory.max`, `memory.swap.max` and `pids.max`, and readable
`memory.events`, `memory.swap.events` and `pids.events`. A kernel without
swap accounting cannot attest a zero swap limit. The launcher never enables
controllers, acquires additional privileges or changes another group.

The operator supplies a `ProbeLimits` value with positive memory bytes,
nonnegative swap bytes, a positive task count, a wall-clock budget in
seconds and a capture bound in bytes per stream. Choose byte counts the
kernel can represent exactly, usually multiples of the page size.
The elapsed budget is at most 120 seconds and output is capped at 65,536
bytes per stream. The task count includes the launcher, trusted helpers,
interpreter, child processes and threads.

## Release and interpretation

The owner creates one empty invocation group. Before even the trusted
trampoline joins it, the limit installer writes the three kernel ceilings,
reads back the effective values and records initial event counters through
the owner's open group descriptor. The returned `LimitReceipt` binds the
configured and effective profiles to the same input and ownership evidence.
Missing, unbounded, rounded or contradictory values raise `LimitsUnavailable`
before generated execution.

After authorizing the prepared input, network, ownership and limit receipts,
use `probe.execute(probe.receipt, probe.network, probe.ownership, probe.limits)`.
The one-shot release fence rechecks the actual limits, materialized inputs,
interpreter membership, network identity and cancellation after any final
controller admission callback. The controller drains both streams
while enforcing an independent monotonic deadline. Excess output is discarded
with truncation recorded. Cancellation, timeout and direct exit all use the
owner's kernel settlement operation.

The result preserves direct exit, per-stream EOF and truncation, settlement,
final limit verification and counter deltas as separate facts. Actual OOM,
swap allocation failure and task-limit denial invalidate usable execution
evidence. A memory-max event can indicate successful reclaim. Unknown final
readback or events also leave evidence unusable, even after exit code zero.
A verified nonzero exit without resource denial can be interpreted separately.

## Exercised profile

On a provisioned development runner, run the following from the controller
leaf with the actual delegated parent.

```sh
export AUTO_CODER_TEST_PROBE_DELEGATION=/sys/fs/cgroup/example.service
bash scripts/test.sh --ci-tests-only -q tests/test_probe_process_owner.py tests/test_probe_resource_limits.py
```

On disposable Ubuntu 24.04 CI runners, only the transient test domain enables
`memory` and `pids` for its children. The real fixtures use 96 MiB of memory,
zero swap, 12 tasks, 10 seconds and 4,096 bytes per output stream. They also
check 16 MiB of configured swap and a 0.5-second deadline under continuous
output. Bounded allocation, process and thread fixtures check actual kernel
events while a synchronized peer remains active. These values are test
inputs. Verify the operator's own profile and available capacity separately
on each deployment. No live Beta or Release configuration is changed.
