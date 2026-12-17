# Invocation-owned local process supervision

Local Codex now uses the permanent direct-process completion policy documented
in [Local Codex direct-process completion](codex-direct-process-completion.md).
For Codex, references below to mandatory cgroup/root-controller setup and
all-descendant settlement are superseded by non-root launch and direct-process
completion with descendant termination explicitly unproven. Filesystem/no-edit,
invocation identity, and independent continuation authorization remain required.
Non-root OpenCode no-edit turns also use direct-process completion without a
writable cgroup or worker identity switch. Their existing no-edit agent,
filesystem policy, and result validation remain mandatory. Editable and
root-controlled OpenCode turns and other backends retain their existing
completion policies.

Finite local CLI calls can be launched through `InvocationProcessSupervisor`. The
launcher creates a unique cgroup-v2 owner before executing provider code, installs
controller-supplied policies against that same owner, and places the child in the
cgroup between `fork` and `exec`. Cgroup membership follows forks, double-forks,
session changes, and reparenting, so process IDs, a working directory, and a
one-time process snapshot are not treated as ownership evidence.

The production profile is Linux with Landlock ABI 3 or newer and a unified cgroup-v2 hierarchy
and a root-owned `/sys/fs/cgroup/auto-coder` subtree. A privileged controller must
be able to create child cgroups and must configure an explicit, non-root worker UID
and GID. The launcher joins the child to its invocation cgroup and then permanently
drops its supplementary groups, GID, and UID before `exec`. The subtree must not be
writable by those worker credentials, preventing a provider from creating or
joining a sibling cgroup. `cgroup.kill` is mandatory; kernels lacking it are
rejected rather than using reusable numeric PIDs as termination identities. These
capabilities are checked before provider submission. A missing controller,
unsafe delegation or credentials, unsafe/reused invocation identity, failed policy
installation, or failed owned launch returns `pre-start-unavailable` without an
unowned fallback.

Preparation tolerates a completed peer removing its cgroup between sibling
enumeration and membership inspection. Only a positively absent sibling directory
is ignored, and the current invocation's membership control must still exist.
Other siblings are still checked; missing shared/current state, missing controls
in surviving siblings, permission errors, and worker-writable membership controls
continue to refuse startup. Deterministic unit tests emulate cgroupfs metadata to
exercise these interleavings without requiring a privileged host; they do not
replace the real cgroup runtime conformance checks.

Writer state is controller-owned and progresses from `not-started` through
`active` and `stopping` to either `positively-stopped` or `termination-unknown`.
Positive completion is emitted only after the kernel's `cgroup.events` reports
`populated 0` and the direct child is reaped. Prompt delivery and stdout/stderr
draining run concurrently with lifecycle observation, so pipe backpressure cannot
block timeout or cancellation. Timeout, cancellation, provider
failure, and writer settlement remain independent result facts. Confirmation
failure retains the invocation's original outcome, cgroup and result paths, and
cannot authorize replacement. Positive settlement likewise does not dispose of a
result directory or authorize a retry: the controller must make a separate
replacement decision.

The deterministic conformance coverage is in
`tests/test_invocation_process_supervisor.py`; run it with
`bash scripts/test.sh tests/test_invocation_process_supervisor.py`. The peer
cancellation regression uses readiness and release files to keep the peer active
until the cancelled invocation settles, then verifies that the peer completes
successfully. It does not rely on observing a short, fixed-duration active state.

The large-output drain regression still requires two MiB of exact content on
each stream within its five-second timeout and positive writer settlement.
Its assertions report only the outcome and received lengths, keeping captured
payloads out of failure diagnostics, including when pytest shows local variables.

The unread-prompt regression keeps a real child alive without reading stdin and
proves that its pipe is full and its prompt writer remains blocked. It advances
only the supervisor's execution clock, checks that the child is not stopped
before the deadline, and then verifies timeout, termination, reaping and completed
I/O threads at the deadline. A separate real-time watchdog releases the child on
test failure. This replaces a whole-call wall-time assertion that also measured
policy setup, process startup, scheduling and cleanup outside the execution budget.
The budget starts after the invocation becomes active; this unit regression is
not a subsecond scheduling guarantee or a replacement for real cgroup conformance.

Production startup compatibility can be checked by ensuring `/sys/fs/cgroup/cgroup.controllers`
and `cgroup.kill` exist, the controller runs as root, a non-root worker identity is
configured, and `/sys/fs/cgroup/auto-coder` is root-owned and not worker-writable.
The tested profile is CPython 3.12 on Linux cgroup v2 with Landlock ABI 3 or newer.
The documented channel Compose profile supplies this profile using `cgroup: host`,
a read-write `/sys/fs/cgroup` mount, privileged controller execution, and the
image's fixed non-root worker UID/GID 65532. These privileges are required for the
controller to create root-owned invocation cgroups; they are not optional provider
permissions.

When a local boundary is supplied, the launcher rejects any invocation identity,
backend type, workspace, or effective-mode mismatch before process-owner setup.
This prevents a launch from consuming another boundary's filesystem authority.

Denied filesystem operations are blocked before mutation, recorded on the bound
invocation and retained in result diagnostics, but do not override a successful
provider exit. Monitoring failures, timeout, cancellation and uncertain writer
settlement remain independent failures. Boundary authorization requires completed
observation and settlement even when denials were recorded.
