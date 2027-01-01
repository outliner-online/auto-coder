# Invocation-local filesystem confinement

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

The invocation process supervisor always installs `LandlockFilesystemPolicy` before
it releases a provider executable; an explicit policy set that does not establish
filesystem enforcement is rejected. The controller supplies an immutable invocation
identity, effective mode, private result repository, owned runtime directories,
protected caller or peer paths, and optional read-only runtime inputs. All paths
are required to exist and be absolute. The installer resolves them, rejects
protected/read-only aliases, and pins approved roots with open descriptors before
the child exists, so replacing a checked symlink cannot retarget a rule.

On Linux, the child joins its invocation-owned cgroup and then installs a Landlock
ruleset with `no_new_privs` before `exec`. Editable calls may mutate only the private
result and owned runtime roots. No-edit calls can inspect the repository but cannot
mutate repository, Git, or shared scratch paths. They may write only to explicitly
provided invocation-owned runtime roots. Every supervised backend receives a private
HOME and TMPDIR for CLI startup/cache state, including OpenCode no-edit reviews;
source and Git metadata remain read-only. Shared provider configuration is copied
into the private home rather than granting writes to the controller's home.
Editable local Codex calls (including designated PR reviewers) additionally receive
the controller-selected uv package cache as a writable root. No-edit calls and
other backends retain their existing writable roots. The cache is not invocation
state and is not removed during invocation cleanup. See
[uv package cache reuse](local-codex-uv-cache-reuse.md).
OpenCode's XDG configuration, data, cache, and state paths are rebound to that
same private home for preflight and provider execution. Effective shared
configuration and authentication inputs are copied from absolute XDG paths
when set, otherwise from HOME defaults. Shared native session databases are
not copied. The OpenCode executable version probe uses disposable XDG paths,
rather than initializing directories in the shared provider home.
OpenCode's native session state lives beside its private repository and remains
available across authorized retained-root continuation. It is removed with that
workspace after all owners release it, rather than after each CLI command.
The provider and its descendants share that runtime allowance. The kernel
applies the policy to shells, interpreters, absolute
executables, Git alternate-directory options, hooks, and every descendant. Writes
through path traversal, symlinks, hard-link creation, rename/refer operations, and
newly opened descriptors are checked at the actual filesystem operation.
Invocation preparation creates the isolated Codex home even when there are no
shared credentials or configuration files to copy, so `CODEX_HOME` always names
an existing invocation-owned directory before the executable starts.

The supported x86-64 profile also starts each confined child under a
controller-owned ptrace syscall guard before the provider's first instruction.
The guard follows fork, vfork, and clone events and denies out-of-root pathname
mutations that Landlock does not mediate, including metadata changes. It resolves
existing leaf symlinks to their targets and recognizes both `openat` and `openat2`.
Every guarded denial becomes a sticky policy violation on that invocation;
ordinary read errors and failures for operations within an allowed root are not
classified as policy denials. Loss of the required exec stop fails startup rather
than producing clean enforcement evidence.

Landlock ABI 3 or newer and every policy prerequisite are checked before provider code is
submitted. Unsupported kernels, missing roots, unsafe modes, or aliasing return a
`pre-start-unavailable` result rather than launching without confinement. The
cgroup owner retains the policy for detached descendants until definitive writer
shutdown; termination uncertainty therefore retains both process and filesystem
ownership. This stage deliberately handles mutation rights without globally
allow-listing reads, so approved inference inputs do not accidentally hide the
provider executable, shared libraries, system configuration, or private repository.
Controller-selected input paths are validated as read-only aliases; a later
publication stage may compose stricter visibility without widening mutation rights.

The deterministic Linux regression suite is
`tests/test_filesystem_confinement.py`; run it with
`bash scripts/test.sh tests/test_filesystem_confinement.py`. This producer changes
no dashboard event schema or processing outcome taxonomy: it supplies the existing
local execution boundary's filesystem-enforcement fact and the supervisor's
existing `pre-start-unavailable` outcome.

An explicitly opted-in [supervised review suite](local-review-runtime-providers.md#operator-run-suite-with-short-private-scratch)
uses the same policy in its own non-root Codex launch. Its writable roots
are the separate suite checkout and one short allocated leaf. The model's
invocation retains its usual roots. The controller keeps the allocation
parent, sibling claims, launch metadata and captured results outside both
sets of writable roots.
