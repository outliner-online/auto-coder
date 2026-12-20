# Preparing private Python inputs for verification probes

The internal `probe_input_runtime.prepare_inputs` context manager implements
the `rootless-python-inputs-v1` preparation profile. Ordinary review uses it
through [classified probe admission](adversarial-verification-probes.md)
with process ownership and resource limits. It accepts an admitted local Git
repository, a full commit ID, exact UTF-8 Python bytes, a synthetic byte
fixture and a controller-approved runtime digest. Keep paths, repository
identity, invocation identity and runtime selection under controller control.

Use a clean Debian 13 or Ubuntu 24.04 x86-64 runner with the system Python 3,
its minimal and standard library packages, dpkg, libc-bin, Git and non-setuid
[bubblewrap](https://github.com/containers/bubblewrap/blob/main/bwrap.xml).
Run as an ordinary user with kernel and container permission for unprivileged
user, mount, PID, IPC, UTS and network namespaces and private procfs mounts.
Only source shards assigned launch tests provision bubblewrap. They reload
the distro's bubblewrap AppArmor profile where installed. On a restricted
ephemeral runner lacking that profile, the CI step grants user namespace
creation to the packaged /usr/bin/bwrap executable only. It preflights
namespace creation without changing the host-wide kernel setting. This
runner setup is never applied by the launcher or to a deployed worker. The real tests
build a fresh runtime from distro Python files and their shared libraries.
For a separate development fixture, choose a new directory outside the checkout.

```sh
uv run python scripts/prepare_probe_runtime.py "$HOME/probe-stdlib"
uv run pytest -q tests/test_probe_input_runtime.py
```

Pin the printed tree digest from a trusted build. Keep that credential-free
root immutable and private to the controller. The launcher copies and checks
it before a read-only mount. The supported profile excludes third-party
packages and host configuration. The controller reads committed Git blobs
without checkout filters. Symlinks and submodules are unsupported. The
snapshot at `/repo`, program and synthetic file under `/input` are read-only.
Temporary files, home and cache use a private tmpfs. Bubblewrap supplies
minimal devices and private procfs. No ambient environment or extra
descriptors are passed through.

The trusted isolated interpreter reports the invocation, repository, commit,
profile and source, snapshot, runtime and synthetic digests before importing
target code. Compare this receipt to the admitted work and pass both
the input and network receipts to the one-shot release method.
A mismatched receipt consumes the release opportunity. The
bootstrap closes the release pipe and executes the bytes it hashed.
Exit the context to abort or clean up. Missing capabilities and invalid
input preparation raise `InputsUnavailable` without a fallback.

## Invocation-local networking

The only supported network profile is `private-loopback-v1`. Every launch
uses a fresh network namespace. The controller reads the child PID from
bubblewrap's private setup descriptor and checks its parent, live namespace,
interfaces and routes in procfs. The trusted interpreter must report the
same namespace. Only loopback is allowed. The controller checks again at
release and rejects stale or substituted evidence with `NetworkUnavailable`,
a subtype of `InputsUnavailable`. There is no shared-network fallback.
The descriptor is closed before the program starts. No ports are published
and no external services or dependency installation are available inside.

The real launcher tests above exercise IPv4 and IPv6 loopback, including
two probes and a controller using the same address and port concurrently.
Use a runner with both loopback families enabled and readable child procfs.
The controller and native test and provider processes keep their existing
connectivity. Successful CI only covers that runner. Check the actual
deployment separately before relying on support in Beta or Release.
For delegated descendant settlement use the [probe owner](probe-process-ownership.md).
Require [aggregate resource limits](probe-resource-limits.md) and separate
execution admission before releasing reviewer-authored source.
