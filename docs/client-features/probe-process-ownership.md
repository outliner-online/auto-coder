# Owning isolated Python probe processes

The internal `probe_process_owner.prepare_owned_probe` context manager
combines [private inputs and networking](probe-input-runtime.md) with a
dedicated, non-root Linux [cgroup-v2 delegation](https://docs.kernel.org/admin-guide/cgroup-v2.html).
Its scope is a single invocation. [Classified probe admission](adversarial-verification-probes.md)
requires this ownership proof for each temporary Python program. The provider
supervisor and repository-native test policy keep their existing roles.
Use [aggregate resource limits](probe-resource-limits.md) to require
finite memory, swap and task ceilings on the same invocation.

## Operator profile

Use a unified cgroup-v2 hierarchy mounted at `/sys/fs/cgroup` on a
Linux kernel with `cgroup.kill` (5.14 or newer). Follow the private-input
profile for the distro interpreter, bubblewrap and namespace permissions.
The operator supplies a writable, empty delegated domain below the mount
and places the non-root controller in its own immediate child leaf.
The controller needs permission to create sibling domains and migrate its
own children, including write access to the delegated parent's
`cgroup.procs`. An ordinary directory with files of those names does not work.

Pass that delegated parent as a trusted absolute `Path` in the `delegation`
argument. The launcher checks the kernel mount, the controller's real
membership, common-ancestor access, the new group's control files and the
actual child migration. It never requests root, provisions a host service,
uses Docker or changes an existing worker's delegation. An unavailable
profile raises `OwnershipUnavailable` before any generated program runs.
There is no fallback to direct execution.

## Lifecycle

Each context creates a unique sibling group and keeps an open directory
descriptor for the kernel object. An isolated Python trampoline migrates
itself and closes the membership descriptor before executing bubblewrap.
The interpreter that reports the input receipt is already waiting inside
the group. The controller checks the live membership, the private PID
reported by the interpreter, its ancestry and the exact input and network
receipts before writing the one-use release. No cgroup mount or control
descriptor is exposed to the probe.

Call `probe.execute(probe.receipt, probe.network, probe.ownership)` only
after checking all three receipts against the admitted work. A separate
status pipe reports entry into generated execution and the direct child's
exit code. The trusted parent denies access to its descriptors, stays alive
after direct exit and leaves descendant cleanup to the controller. A
nonzero exit may be meaningful evidence. Missing acknowledgement leaves
the start unknown and consumes the release opportunity.

The controller polls readiness, setup errors, lifecycle and output pipes
even when Linux assigns descriptors of 1024 or higher. The same readiness
timeout, execution deadline and stream EOF checks apply. Pipe readiness
alone supplies no evidence of membership, release or execution.

On exit, cancellation, timeout, setup failure or abandoned preparation
the controller issues `cgroup.kill`, reaps the launcher and observes
`populated 0` in `cgroup.events`. The settlement budget is three seconds.
The controller checks stream EOF and the materialized inputs separately
before accepting execution evidence. Losing the population observation
leaves the result unusable and retains the original group descriptor,
process and private inputs in this controller. Inspect
`pending_probe_cleanup()` and call `retry_probe_cleanup(identity)` for a
bounded cleanup retry. This cannot change the original result or replay
the program. Retention does not survive controller restart.

## Verification on a disposable runner

On a development runner already provisioned as above, run the following
from the controller leaf, replacing the example with its delegated parent.

```sh
export AUTO_CODER_TEST_PROBE_DELEGATION=/sys/fs/cgroup/example.service
bash scripts/test.sh --ci-tests-only -q tests/test_probe_process_owner.py
```

To check ordinary review through adjudication, run the following in the
same leaf with room for three descriptors numbered 1024 or higher.

```sh
bash scripts/test.sh --ci-tests-only -q \
  tests/test_pr_adversarial_validation_evidence.py::test_completed_verification_failed_adjudication_reaches_audit_report_and_dashboard \
  tests/test_pr_adversarial_validation_evidence.py::test_ownership_refusal_precedes_failed_adjudication
```

The high-descriptor variants duplicate the real launcher's controller-side
read ends before the handshake. Both the transport and malformed reply
cases require completed execution before adjudication fails. A separate
undelegated control requires refusal before release. On a failed start,
the test assertion includes available pipe range flags and the controller
refusal site, error category and numeric errno when known. These diagnostics
stay in the test output and exclude exception text and program output.

On GitHub-hosted Ubuntu 24.04, only source shards assigned these tests
use `scripts/run_probe_profile.sh` to start a transient systemd service
with `Delegate=yes` under the runner's original UID and GID. Its ordinary
shell creates the controller leaf before running the unchanged source
selection. The service is collected after the command completes. No
system-wide configuration is edited. Missing delegation fails the
positive tests. The suite checks an ordinary import, a synchronized
detached orphan, cancellation and timeout alongside a live peer, a lost
acknowledgement, failed settlement observation and rejected preparation.
It supplies evidence for that CI profile only. Beta and Release require
their own operator verification.
